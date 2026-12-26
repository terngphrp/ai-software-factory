"""Parallel implementation in linked worktrees owned by a disposable clone."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import re
from threading import Event

from .safeguards import InfrastructureError


def assignments(specs):
    if not isinstance(specs, list) or not 2 <= len(specs) <= 4:
        raise ValueError("Specify 2 to 4 workers")
    result = {}
    for spec in specs:
        if not isinstance(spec, str):
            raise ValueError("Worker must be name=assignment")
        name, _, task = spec.partition("=")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name in result or not task.strip():
            raise ValueError("Use distinct lowercase worker names and nonempty assignments")
        result[name] = task.strip()
    return result


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS workers(
        run_id INTEGER NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
        error TEXT, paths TEXT, PRIMARY KEY(run_id,name))""")


def setup(db, rid, stage, task, work, folder, base, git):
    prompts = {}
    for name, assignment in stage["workers"].items():
        artifact = folder / "workers" / name
        artifact.mkdir(parents=True)
        checkout = work.parent / "workers" / name / "work"
        checkout.parent.mkdir(parents=True, exist_ok=True)
        git(work, "worktree", "add", "--quiet", "--detach", str(checkout), base)
        peers = "\n".join(f"- {k}: {v}" for k, v in stage["workers"].items() if k != name)
        prompts[name] = (
            f"{stage['prompt']}\nOverall task: {task}\n"
            f"You are {name}. Implement only this assignment: {assignment}\n"
            f"Other workers own these assignments:\n{peers}\n"
            "Work only in this checkout. Do not edit files owned by other workers. "
            "Your changes will be combined and tested by the controller."
        )
        (artifact / "task.txt").write_text(prompts[name])
        db.execute("INSERT INTO workers(run_id,name,status) VALUES(?,?,'editing')", (rid, name))
        print(f"{name}: {checkout}", flush=True)
    return prompts


def dispatch(db, rid, stage, prompts, work, folder, execute):
    stop = Event()
    db.execute("UPDATE workers SET status='running' WHERE run_id=?", (rid,))
    failures = []
    unavailable = False
    with ThreadPoolExecutor(max_workers=len(prompts)) as pool:
        try:
            futures = {}
            for name, prompt in prompts.items():
                checkout = work.parent / "workers" / name / "work"
                log = folder / "workers" / name / "codex.log"
                worker = dict(stage, name=name, prompt=prompt)
                futures[pool.submit(execute, worker, checkout, log, "", stop)] = name
            for future in as_completed(futures):
                name = futures[future]
                error = future.exception()
                status = "finished"
                if error:
                    stop.set()
                    unavailable |= isinstance(error, (OSError, InfrastructureError))
                    status = "failed"
                    failures.append(f"{name}: {error}")
                db.execute("UPDATE workers SET status=?,error=? WHERE run_id=? AND name=?",
                           (status, str(error) if error else None, rid, name))
        finally:
            stop.set()
    if failures:
        error_type = InfrastructureError if unavailable else ValueError
        raise error_type("; ".join(failures))


def combine(db, rid, names, work, folder, base, git, snapshot):
    if not (work / ".git").is_dir() or work.is_symlink() or snapshot(work, base):
        raise ValueError("Integration checkout changed")
    owners = {}
    patches = []
    for name in names:
        checkout = work.parent / "workers" / name / "work"
        try:
            if checkout.resolve() != checkout or not (checkout / ".git").is_file():
                raise ValueError("Worker checkout missing or redirected")
            common = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if Path(common.decode().strip()).resolve() != work / ".git":
                raise ValueError("Unexpected Git worktree")
            patch = snapshot(checkout, base)
            if not patch:
                raise ValueError("Worker produced no changes")
            (folder / "workers" / name / "changes.patch").write_bytes(patch)
            paths = git(checkout, "diff", "--cached", "--no-renames", "--name-only", "-z", base)
            paths = paths.rstrip(b"\0").decode(errors="replace").split("\0")
            for path in paths:
                key = path.casefold()
                if key in owners:
                    raise ValueError(f"File conflict with {owners[key]}: {path}")
                owners[key] = name
            db.execute("UPDATE workers SET status='ready',paths=? WHERE run_id=? AND name=?",
                       ("\n".join(paths), rid, name))
            patches.append((name, patch))
        except (OSError, ValueError) as exc:
            db.execute("UPDATE workers SET status='failed',error=? WHERE run_id=? AND name=?",
                       (str(exc), rid, name))
            raise ValueError(f"{name}: {exc}") from exc
    for name, patch in patches:
        try:
            git(work, "apply", "--index", "--whitespace=nowarn", "-", data=patch)
        except ValueError as exc:
            raise ValueError(f"Cannot integrate {name}: {exc}") from exc
