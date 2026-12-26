"""Local patch replay, paired blueprint trials and reviewable proposals."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
from statistics import mean
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

import yaml

from . import factory, metrics
from .safeguards import InfrastructureError


def directory(kind):
    root = factory.STATE / kind
    root.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-")
    return Path(tempfile.mkdtemp(dir=root, prefix=stamp))


def save(folder, report):
    tmp = folder / "report.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(folder / "report.json")


def classify(row):
    error = row["error"] or ""
    if row["status"] == "rejected":
        return "review"
    if row["status"] != "failed":
        return "verified"
    if "Infrastructure:" in error or "could not initialize" in error:
        return "environment"
    if "Protected test changed" in error:
        return "protected"
    if "File conflict" in error:
        return "overlap"
    if "timed out" in error:
        return "timeout"
    if "no changes" in error:
        return "empty"
    if "No tests" in error or "Missing unittest" in error:
        return "discovery"
    if "Tests altered" in error:
        return "artifacts"
    if any(s["kind"] == "test" and s["name"] == row["stage"] for s in json.loads(row["plan"])):
        return "test"
    return "other"


ADVICE = {
    "protected": "Keep existing checks intact. Put additional cases in separate test files.",
    "environment": "Check Codex initialization and permissions before tuning prompts.",
    "overlap": "Assign a single owner to each shared file before rerunning parallel workers.",
    "timeout": "Split slow tasks and inspect the timed-out stage before changing limits.",
    "empty": "Check whether the task is already solved or its output was ignored by Git.",
    "discovery": "Check test discovery and required dependencies in a clean checkout.",
    "artifacts": "Keep test output in temporary directories outside the tracked tree.",
    "test": "Inspect the failing assertion or test environment and rerun on a clean clone.",
    "review": "Review the declined patch with its author. A rejection alone gives no reason.",
    "other": "Inspect the stage logs before attributing failure to the model.",
}
LESSONS = {
    "test": "Reproduce the reported failure before editing. Check boundary cases and run the relevant tests before handoff. Preserve existing assertions.",
    "overlap": "Respect file ownership. If an edit belongs to a peer, explain the dependency instead of editing their files.",
    "artifacts": "Write generated test output to a temporary directory and inspect git status for stray files before handoff.",
    "empty": "Check git diff and untracked files before handoff. If no edit is needed, explain why without manufacturing changes.",
}


def improve(rows, baseline):
    plan = factory.blueprint(baseline)
    evidence = {}
    for row in rows:
        evidence.setdefault(classify(row), []).append(row["id"])
    folder = directory("proposals")
    report = {"mode": "improve", "evidence": evidence, "advice": [], "lessons": []}
    for key, ids in evidence.items():
        if key in ADVICE:
            report["advice"].append({"runs": ids, "suggestion": ADVICE[key]})
        if key in LESSONS and LESSONS[key] not in plan[0]["prompt"]:
            report["lessons"].append(LESSONS[key])
    if report["lessons"]:
        plan[0]["prompt"] += "\n" + "\n".join(report["lessons"])
        if "workers" in plan[0]:
            plan[0]["workers"] = [f"{k}={v}" for k, v in plan[0]["workers"].items()]
        candidate = folder / "candidate.yaml"
        candidate.write_text(yaml.safe_dump({"stages": plan}, allow_unicode=True, sort_keys=False))
        factory.blueprint(candidate)
        print(f"Review proposed prompt: {candidate}")
    else:
        print("No new prompt change supported by these runs.")
    save(folder, report)
    for item in report["advice"]:
        print(f"Runs {item['runs']}: {item['suggestion']}")
    print(folder / "report.json")


def paired(trials):
    pairs = {}
    for trial in trials:
        key = (trial["run"], trial["round"])
        pairs.setdefault(key, {})[trial["variant"]] = trial
    regressions, gains, times, tokens, unavailable = [], [], [], [], []
    for (rid, _), pair in pairs.items():
        if len(pair) != 2:
            continue
        a, b = pair["baseline"], pair["candidate"]
        if a.get("unavailable") or b.get("unavailable"):
            unavailable.append(rid)
            continue
        if a["passed"] and b["passed"]:
            times.append(b["seconds"] - a["seconds"])
            if a["tokens"] is not None and b["tokens"] is not None:
                tokens.append(b["tokens"] - a["tokens"])
        elif a["passed"]:
            regressions.append(rid)
        elif b["passed"]:
            gains.append(rid)
    return {"unavailable_pairs": unavailable, "regressions": regressions, "gains": gains, "paired_passes": len(times),
            "mean_seconds_delta": round(mean(times), 3) if times else None,
            "paired_usage": len(tokens), "mean_tokens_delta": round(mean(tokens), 1) if tokens else None}


def pinned(row, target):
    # Fetch only the historical snapshot. Later fixes must not appear in the worker's history.
    factory.git(target, "init", "--quiet")
    factory.git(target, "fetch", "--quiet", "--no-tags", "--depth=1", "--",
                row["repo"], row["base"])
    factory.git(target, "checkout", "--detach", row["base"])
    if factory.clean_base(target) != row["base"]:
        raise ValueError("Cannot reproduce base commit")


def replay(row, source, folder, result):
    patch = (factory.STATE / str(row["id"]) / "changes.patch").read_bytes()
    if not row["sha"] or factory.digest(patch) != row["sha"]:
        raise ValueError("Missing or changed verified patch")
    factory.verify_candidate(source, row["base"], patch, json.loads(row["plan"]), folder,
                             row["task"], lambda name: result.update(stage=name))
    result.update(passed=True, sha=row["sha"])


def generate(row, source, folder, result, plan):
    args = SimpleNamespace(repo=source, worker=None, task=row["task"], action="run")
    with closing(factory.connect(folder)) as db:
        try:
            factory.run(db, args, state=folder, stages=plan)
        finally:
            trial = db.execute("SELECT * FROM runs WHERE id=1").fetchone()
            if trial:
                result.update(stage=trial["stage"], sha=trial["sha"],
                              tokens=metrics.history(db)[0]["tokens"])
        result["passed"] = trial["status"] == "waiting"


def external_check(row, source, folder, result, code):
    result.update(stage="external-check", passed=False)
    patch_file = (factory.STATE / str(row["id"]) if result["variant"] == "replay"
                  else folder / "1") / "changes.patch"
    patch = patch_file.read_bytes()
    if factory.digest(patch) != result["sha"]:
        raise ValueError("Patch digest changed before external check")
    stage = dict(kind="test", name="external-check", timeout=180,
                 command=[sys.executable, "-B", "-c", code])
    checks = folder / "external"
    checks.mkdir()
    factory.verify_candidate(source, row["base"], patch, [None, stage, None],
                             checks, row["task"], lambda _: None)
    result["passed"] = True


def trial(row, variant, plan, number, folder, code):
    folder.mkdir()
    result = dict(run=row["id"], base=row["base"], variant=variant, round=number,
                  stage="checkout", passed=False, tokens=None)
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="factory-case-") as temp:
            source = Path(temp).resolve()
            pinned(row, source)
            if variant == "replay":
                replay(row, source, folder, result)
            else:
                generate(row, source, folder, result, plan)
            if code is not None and result["passed"]:
                external_check(row, source, folder, result, code)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        result["error"] = str(exc)
        result["unavailable"] = (result["stage"] == "checkout" or isinstance(exc, (OSError, InfrastructureError)))
    result["seconds"] = round(time.monotonic() - start, 3)
    print(f"#{row['id']} {variant} · {result['seconds']}s · "
          + ("passed" if result["passed"] else result.get("error", "failed")))
    return result


def handle(db, args):
    if len(set(args.runs)) != len(args.runs):
        raise ValueError("Use distinct run IDs. Use --repeat for paired repetitions")
    rows = [factory.lookup(db, rid) for rid in args.runs]
    if any(r["status"] in ("editing", "running") for r in rows):
        raise ValueError("Select finished runs only")
    if args.action == "improve":
        return improve(rows, args.baseline)
    plans = {"replay": None}
    repeats = 1
    if args.action == "benchmark":
        plans = {"baseline": factory.blueprint(args.baseline),
                 "candidate": factory.blueprint(args.candidate)}
        if plans["baseline"][1:] != plans["candidate"][1:]:
            raise ValueError("Both blueprints must use identical tests and approval stages")
        repeats = args.repeat
    elif any(not r["sha"] for r in rows):
        raise ValueError("Replay needs a verified patch for every run")

    code = args.check.read_text() if args.check else None
    if code is not None:
        if not code.strip() or len(code.encode()) > 64000:
            raise ValueError("Expected a nonempty Python check up to 64 KB")
        try:
            compile(code, str(args.check), "exec")
        except SyntaxError as exc:
            raise ValueError(f"Invalid Python check: {exc}") from exc
    folder = directory("experiments")
    if code is not None:
        (folder / "check.py").write_text(code)
    if args.action == "benchmark":
        workers = sum(len(p[0].get("workers", {})) or 1 for p in plans.values())
        print(f"Planned Codex calls: {workers * len(rows) * repeats}")
    print(f"Report: {folder / 'report.json'}", flush=True)
    report = dict(mode=args.action, expected=len(rows)*len(plans)*repeats,
                  plans=plans, trials=[], complete=False,
                  cases=[dict(id=r["id"], task=r["task"], base=r["base"]) for r in rows],
                  check_sha=factory.digest(code.encode()) if code else None)
    save(folder, report)
    for i, row in enumerate(rows):
        for number in range(1, repeats + 1):
            order = list(plans)
            if (i + number) % 2 == 0:
                order.reverse()
            for variant in order:
                target = folder / f"run-{row['id']}-{number}-{variant}"
                report["trials"].append(trial(row, variant, plans[variant], number, target, code))
                save(folder, report)
    report["complete"] = True
    report["summary"] = {
        variant: {"passed": sum(t["passed"] for t in report["trials"] if t["variant"] == variant),
                  "attempted": repeats * len(rows)} for variant in plans
    }
    print(json.dumps(report["summary"]))
    if args.action == "benchmark":
        report["comparison"] = paired(report["trials"])
        print(json.dumps(report["comparison"], indent=2))
    save(folder, report)
    if not all(t["passed"] for t in report["trials"]):
        raise ValueError("Some trials failed. Inspect the saved report")
