"""Capture timing and optional CLI-reported usage without changing Codex output."""
from pathlib import Path
import re


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS timings(
        run_id INTEGER PRIMARY KEY, started REAL, finished REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS usage(
        run_id INTEGER, worker TEXT, tokens INTEGER, PRIMARY KEY(run_id,worker))""")
    # Use the database clock so status and timing changes are committed together.
    db.execute("""CREATE TRIGGER IF NOT EXISTS clock_start AFTER INSERT ON runs
        BEGIN
          INSERT INTO timings(run_id,started) VALUES(NEW.id,julianday('now'));
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS clock_stop AFTER UPDATE OF status ON runs
        WHEN NEW.status IN ('waiting','failed') AND OLD.status='running'
        BEGIN
          UPDATE timings SET finished=julianday('now') WHERE run_id=NEW.id;
        END""")


def reported_tokens(path):
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, path.stat().st_size - 8192))
            tail = stream.read()
    except OSError:
        return None
    match = re.search(rb'(?im)^tokens used\s+([0-9][0-9,]*)\s*$', tail)
    if not match:
        return None
    digits = match[1].replace(b',', b'')
    return int(digits) if len(digits) <= 18 else None


def capture(db, rid, folder, stage):
    if stage.get("workers"):
        logs = {w: folder / "workers" / w / "codex.log" for w in stage["workers"]}
    else:
        logs = {"codex": folder / "0.log"}
    db.executemany("INSERT OR REPLACE INTO usage VALUES(?,?,?)",
                   [(rid, name, reported_tokens(path)) for name, path in logs.items()])


def history(db):
    result = []
    for row in db.execute("""SELECT r.id,r.task,r.repo,r.created,r.stage,r.status,
            ROUND(86400*(t.finished-t.started),3) AS seconds,
            CASE WHEN COUNT(u.tokens)=COUNT(u.worker) THEN SUM(u.tokens) END AS tokens
            FROM runs r LEFT JOIN timings t ON t.run_id=r.id
            LEFT JOIN usage u ON u.run_id=r.id GROUP BY r.id ORDER BY r.id DESC"""):
        item = dict(row)
        item["repo"] = Path(item["repo"]).name
        result.append(item)
    return result


def summarize(rows):
    passed = sum(r["status"] in ("waiting", "approved", "rejected") for r in rows)
    failed = sum(r["status"] == "failed" for r in rows)
    times = [r["seconds"] for r in rows if r["seconds"] is not None]
    tokens = [r["tokens"] for r in rows if r["tokens"] is not None]
    return {
        "runs": len(rows),
        "active": sum(r["status"] in ("running", "editing") for r in rows),
        "waiting": sum(r["status"] == "waiting" for r in rows),
        "failed": failed,
        "approved": sum(r["status"] == "approved" for r in rows),
        "rejected": sum(r["status"] == "rejected" for r in rows),
        "verified": passed,
        "verification_percent": round(100 * passed / (passed + failed), 1) if passed + failed else None,
        "mean_seconds": round(sum(times) / len(times), 3) if times else None,
        "timed_runs": len(times),
        "reported_tokens": sum(tokens) if tokens else None,
        "runs_with_tokens": len(tokens),
    }
