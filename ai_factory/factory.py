import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

import yaml

from . import metrics, parallel, safeguards

HOME = Path(__file__).resolve().parents[1]
BLUEPRINTS = HOME / "blueprints"
STATE = HOME / ".factory"
UNITTEST = ["python3", "-B", "-m", "unittest", "discover", "-v"]


def blueprint_path(value):
    path = Path(value)
    if value in {"blueprint.yaml", "parallel.yaml"} and not path.exists():
        return BLUEPRINTS / value
    return path


def blueprint(path):
    config = yaml.safe_load(path.read_text())
    if not isinstance(config, dict) or set(config) != {"stages"}:
        raise ValueError("Expected a stages mapping")
    stages = config["stages"]
    if not isinstance(stages, list) or len(stages) < 3:
        raise ValueError("Require codex, one or more tests, then approval")
    names = set()
    for i, stage in enumerate(stages):
        kind = "codex" if i == 0 else "approval" if i == len(stages)-1 else "test"
        if not isinstance(stage, dict) or stage.get("kind") != kind:
            raise ValueError(f"Stage {i+1} must be {kind}")
        name = stage.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Stage names must be unique non-empty strings")
        names.add(name)
        allowed = {"kind", "name"}
        if kind != "approval":
            allowed.add("timeout")
            timeout = stage.setdefault("timeout", 300)
            if type(timeout) is not int or not 1 <= timeout <= 86400:
                raise ValueError("Invalid timeout")
        if kind == "codex":
            allowed.update(("prompt", "workers", "model"))
            if "model" in stage and (not isinstance(stage["model"], str)
                                     or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", stage["model"])):
                raise ValueError("Invalid model identifier")
            if "workers" in stage:
                stage["workers"] = parallel.assignments(stage["workers"])
            if not isinstance(stage.get("prompt"), str) or not stage["prompt"].strip():
                raise ValueError("Missing prompt")
        if kind == "test":
            allowed.add("command")
            cmd = stage.get("command")
            if not isinstance(cmd, list) or not cmd or not all(
                isinstance(x, str) and x.strip() for x in cmd
            ):
                raise ValueError("Test command must be an argument list")
        if set(stage) - allowed:
            raise ValueError(f"Unexpected keys for {name}")
    return stages


def git(repo, *args, data=None):
    result = subprocess.run(["git", "-C", repo, *args], input=data, capture_output=True, check=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "Git failed")
    return result.stdout


def snapshot(repo, base):
    if git(repo, "rev-parse", "HEAD").decode().strip() != base:
        raise ValueError("HEAD changed during run")
    git(repo, "add", "-A")
    return git(repo, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base)


def task_prompt(stage, task):
    return stage["prompt"] + "\nTask:\n" + task


def execute(stage, repo, log, task, stop=None):
    prompt = None
    if stage["kind"] == "codex":
        cmd = ["codex", "exec", "--ephemeral", "--sandbox", "workspace-write", "-"]
        if "model" in stage:
            cmd[-1:-1] = ["--model", stage["model"]]
        prompt = (task_prompt(stage, task) if task else stage["prompt"]).encode()
    else:
        cmd = stage["command"]
    with tempfile.TemporaryDirectory(prefix="factory-env-") as home, log.open("wb") as out:
        env = dict(os.environ, NO_COLOR="1") if prompt else safeguards.test_environment(home)
        with subprocess.Popen(cmd, cwd=repo, start_new_session=True,
                              stdin=subprocess.PIPE if prompt else subprocess.DEVNULL,
                              stdout=out, stderr=subprocess.STDOUT,
                              env=env) as proc:
            try:
                deadline = time.monotonic() + stage["timeout"]
                payload = prompt
                while True:
                    if stop is not None and stop.is_set():
                        raise ValueError("Cancelled after another worker stopped")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(cmd, stage["timeout"])
                    try:
                        proc.communicate(payload, timeout=min(remaining, 0.25) if stop else remaining)
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            if proc.returncode and prompt:
                raise safeguards.codex_failure(log, stage["name"], proc.returncode)
            if proc.returncode == 5 and cmd == UNITTEST:
                raise ValueError(f"No tests discovered. See {log}")
            if proc.returncode:
                raise ValueError(f"{stage['name']} exited {proc.returncode}. See {log}")

    if cmd == UNITTEST:
        check_unittest(log)


def check_unittest(log):
    result = re.search(
        rb"(?m)^Ran (\d+) tests? in [^\n]+\n\s*OK(?: \(([^\n]*)\))?\s*\Z",
        log.read_bytes(),
    )
    if not result:
        raise ValueError(f"Missing unittest summary. See {log}")
    count = int(result[1])
    skipped = re.search(rb"skipped=(\d+)", result[2] or b"")
    if not count or (skipped and int(skipped[1]) >= count):
        raise ValueError(f"No tests discovered or all skipped. See {log}")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def clean_base(source):
    top = Path(git(source, "rev-parse", "--show-toplevel").decode().strip())
    if top.resolve() != source:
        raise ValueError("Use the repository root")
    if git(source, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("Commit or set aside local changes before running")
    return git(source, "rev-parse", "HEAD").decode().strip()


def clone(source, target, base):
    git(source, "clone", "--quiet", "--no-local", "--no-checkout", "--", str(source), str(target))
    git(target, "checkout", "--detach", base)
    git(target, "remote", "remove", "origin")


def mark_failed(db, rid, exc):
    db.execute("UPDATE runs SET status='failed',error=? WHERE id=? AND status='running'",
               (str(exc) or "Interrupted", rid))


def check_patch(db, row, work, state=STATE):
    rid, base = row["id"], row["base"]
    folder = state / str(rid)
    source = Path(row["repo"])
    stages = json.loads(row["plan"])
    if work.is_symlink() or not (work / ".git").is_dir():
        raise ValueError("Missing implementation clone")
    if clean_base(source) != base:
        raise ValueError("Source HEAD changed. Start a new run")
    if "workers" in stages[0]:
        db.execute("UPDATE runs SET stage='integrate' WHERE id=?", (rid,))
        parallel.combine(db, rid, stages[0]["workers"], work, folder, base, git, snapshot)
    patch = snapshot(work, base)
    if not patch:
        raise ValueError("Codex produced no changes")
    (folder / "changes.patch").write_bytes(patch)

    verify_candidate(source, base, patch, stages, folder, row["task"],
                     lambda name: db.execute("UPDATE runs SET stage=? WHERE id=?", (name, rid)))
    if (folder / "changes.patch").read_bytes() != patch:
        raise ValueError("Patch changed during verification")
    db.execute("UPDATE runs SET status='waiting',stage=?,sha=? WHERE id=?",
               (stages[-1]["name"], digest(patch), rid))
    if state == STATE:
        print(f"Tests passed. Review with ./factory show {rid}")


def original_suite(source, base, patch, changed, stage, folder, task):
    # Keep test additions and any import-time side effects out of this checkout.
    with tempfile.TemporaryDirectory(prefix="factory-original-") as temp:
        repo = Path(temp) / "repo"
        clone(source, repo, base)
        git(repo, "apply", "--index", "--whitespace=nowarn", "-", data=patch)
        git(repo, "--literal-pathspecs", "restore", "--staged", "--worktree",
            "--source", base, "--pathspec-from-file=-", "--pathspec-file-nul",
            data=b"\0".join(changed) + b"\0")
        execute(stage, repo, folder / "original-tests.log", task)


def verify_candidate(source, base, patch, stages, folder, task, on_stage):
    # Test only what the patch delivers, including when the worker left ignored files.
    with tempfile.TemporaryDirectory(prefix="factory-test-") as temp:
        repo = Path(temp) / "repo"
        clone(source, repo, base)
        git(repo, "apply", "--index", "--whitespace=nowarn", "-", data=patch)
        if snapshot(repo, base) != patch:
            raise ValueError("Patch did not reproduce the candidate")
        changed = safeguards.check_tests(repo, base, git)
        for i, stage in enumerate(stages[1:-1], 1):
            print(f"Running {stage['name']}", flush=True)
            on_stage(stage["name"])
            if (i == 1 and stage["command"] == UNITTEST and changed
                    and safeguards.has_original_unittests(repo, base, git)):
                original_suite(source, base, patch, changed, stage, folder, task)
            execute(stage, repo, folder / f"{i}.log", task)
            if snapshot(repo, base) != patch:
                raise ValueError("Tests altered the candidate patch")


def lookup(db, rid):
    row = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
    if not row:
        raise ValueError("Unknown run")
    return row


def verify(db, rid):
    claim = db.execute("UPDATE runs SET status='running' WHERE id=? AND status='editing'", (rid,))
    if not claim.rowcount:
        raise ValueError("Only an editing run can be verified")
    try:
        check_patch(db, lookup(db, rid), STATE / str(rid) / "work")
    except (Exception, KeyboardInterrupt) as exc:
        mark_failed(db, rid, exc)
        raise


def run(db, args, *, state=STATE, stages=None):
    if stages is None:
        stages = blueprint(args.blueprint)
    if args.worker:
        if "workers" in stages[0]:
            raise ValueError("Choose either YAML workers or --worker, not both")
        stages[0]["workers"] = parallel.assignments(args.worker)
    source = args.repo.resolve()
    if not args.task.strip():
        raise ValueError("Empty task")
    base = clean_base(source)
    rid = db.execute("""INSERT INTO runs(task,repo,base,plan,status,stage)
                        VALUES(?,?,?,?,'running',?)""",
                     (args.task, str(source), base, json.dumps(stages), stages[0]["name"])).lastrowid
    folder = state / str(rid)
    print(f"Run {rid} · {base[:10]} · {folder}", flush=True)
    try:
        folder.mkdir()
        if args.action == "prepare":
            work = folder / "work"
            clone(source, work, base)
            if "workers" in stages[0]:
                parallel.setup(db, rid, stages[0], args.task, work, folder, base, git)
                prompt = f"See {folder}/workers/NAME/task.txt. Edit only the listed worker checkouts."
            else:
                prompt = task_prompt(stages[0], args.task) + f"\nEdit only {work}"
                (folder / "task.txt").write_text(prompt)
            db.execute("UPDATE runs SET status='editing' WHERE id=?", (rid,))
            print(f"{prompt}\nThen run ./factory verify {rid}")
            return
        with tempfile.TemporaryDirectory(prefix="factory-worker-") as temp:
            work = Path(temp).resolve() / "repo"
            clone(source, work, base)
            print(f"Running {stages[0]['name']}", flush=True)
            try:
                if "workers" in stages[0]:
                    prompts = parallel.setup(db, rid, stages[0], args.task, work, folder, base, git)
                    parallel.dispatch(db, rid, stages[0], prompts, work, folder, execute)
                else:
                    execute(stages[0], work, folder / "0.log", args.task)
            finally:
                metrics.capture(db, rid, folder, stages[0])
            check_patch(db, lookup(db, rid), work, state)
    except (Exception, KeyboardInterrupt) as exc:
        mark_failed(db, rid, exc)
        raise


def decide(db, args):
    row = lookup(db, args.id)
    path = STATE / str(args.id) / "changes.patch"
    if args.action == "show":
        workers = db.execute("SELECT * FROM workers WHERE run_id=? ORDER BY name", (args.id,))
        print(json.dumps(dict(row) | {"plan": json.loads(row["plan"]),
                                     "workers": [dict(w) for w in workers]},
                         indent=2, ensure_ascii=False))
        if path.exists():
            print(path.read_text(errors="replace"))
        return
    if row["status"] != "waiting":
        raise ValueError("Only a waiting run can be decided")
    approved = args.action == "approve"
    if approved:
        patch = path.read_bytes()
        if digest(patch) != row["sha"] or args.sha != row["sha"]:
            raise ValueError("Patch digest mismatch")
        source = Path(row["repo"])
        if clean_base(source) != row["base"]:
            raise ValueError("Source HEAD changed. Start a new run")
        git(source, "apply", "--check", "-", data=patch)
        # Older waiting runs predate the test-preservation gate.
        with tempfile.TemporaryDirectory(prefix="factory-signoff-") as temp:
            review = Path(temp) / "repo"
            clone(source, review, row["base"])
            git(review, "apply", "--cached", "--whitespace=nowarn", "-", data=patch)
            safeguards.check_tests(review, row["base"], git)
    status = "approved" if approved else "rejected"
    result = db.execute("""UPDATE runs SET status=?,decided=CURRENT_TIMESTAMP
                           WHERE id=? AND status='waiting'""", (status, args.id))
    if not result.rowcount:
        raise ValueError("Run already decided")
    print(f"Run {args.id} {status}. Source unchanged.")
    if approved:
        print(path)


def connect(state):
    db = sqlite3.connect(state / "history.db", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS runs(
      id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT DEFAULT CURRENT_TIMESTAMP,
      task TEXT, repo TEXT, base TEXT, plan TEXT, status TEXT, stage TEXT,
      sha TEXT, error TEXT, decided TEXT)""")
    parallel.initialize(db)
    metrics.initialize(db)
    return db


def main():
    parser = argparse.ArgumentParser(description="Local Codex software factory")
    sub = parser.add_subparsers(dest="action", required=True)
    for action, help_text in (
        ("run", "Launch Codex CLI and test its patch"),
        ("prepare", "Create an isolated checkout for an existing Codex session"),
    ):
        start = sub.add_parser(action, help=help_text)
        start.add_argument("task")
        start.add_argument("--worker", action="append", metavar="NAME=ASSIGNMENT",
                           help="Repeat 2 to 4 times for independent worktrees")
        start.add_argument("--repo", type=Path, default=Path.cwd())
        start.add_argument("--blueprint", type=blueprint_path, default=BLUEPRINTS / "blueprint.yaml")
    view = sub.add_parser("dashboard", help="Start the read-only local dashboard")
    view.add_argument("--port", type=int, default=8765)
    sub.add_parser("metrics", help="Print aggregate metrics as JSON")
    sub.add_parser("list", help="Show run history")
    for action, help_text in (
        ("show", "Inspect a run and its patch"),
        ("approve", "Record approval of a reviewed digest without applying"),
        ("reject", "Decline a waiting patch"),
        ("verify", "Test a prepared checkout's changes in a fresh clone"),
    ):
        command = sub.add_parser(action, help=help_text)
        command.add_argument("id", type=int)
        if action == "approve":
            command.add_argument("sha", help="Reviewed patch SHA-256 from show")
    for action, help_text in (
        ("replay", "Recheck historical patches without calling Codex"),
        ("benchmark", "Run paired Codex trials on historical tasks"),
        ("improve", "Suggest a revised blueprint based on run history"),
    ):
        command = sub.add_parser(action, help=help_text)
        command.add_argument("--runs", type=int, nargs="+", required=True)
        if action != "improve":
            command.add_argument("--check", type=Path, help="Extra trusted Python check on a fresh patch clone")
        if action == "benchmark":
            command.add_argument("--candidate", type=blueprint_path, required=True)
            command.add_argument("--repeat", type=int, choices=range(1, 6), default=1)
        if action != "replay":
            command.add_argument("--baseline", type=blueprint_path, default=BLUEPRINTS / "blueprint.yaml")
    args = parser.parse_args()
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith("GIT_"):
            del os.environ[key]
    try:
        STATE.mkdir(exist_ok=True)
        db = connect(STATE)
        if args.action in ("benchmark", "improve", "replay"):
            from . import experiments
            experiments.handle(db, args)
        elif args.action == "metrics":
            print(json.dumps(metrics.summarize(metrics.history(db)), indent=2))
        elif args.action == "dashboard":
            try:
                from . import dashboard
            except ModuleNotFoundError as exc:
                if exc.name != "jinja2":
                    raise
                sys.exit("Install dashboard dependencies with python3 -m pip install -r requirements.txt")
            db.close()
            dashboard.serve(STATE, args.port)
        elif args.action in ("run", "prepare"):
            run(db, args)
        elif args.action == "verify":
            verify(db, args.id)
        elif args.action == "list":
            for row in db.execute("SELECT id,created,status,stage,task FROM runs ORDER BY id DESC"):
                print(*row, sep="  ")
        else:
            decide(db, args)
    except (OSError, ValueError, sqlite3.Error, yaml.YAMLError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"Factory error: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
