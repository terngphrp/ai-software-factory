"""Loopback-only, read-only view of local factory history."""
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
from urllib.parse import parse_qs, urlencode, urlsplit

from jinja2 import Environment, FileSystemLoader

from . import metrics

TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
STATUSES = ("all", "running", "editing", "waiting", "approved", "rejected", "failed")
LIMIT = 15


def inspect_run(db, state, selected, tab):
    rid = selected["id"]
    row = db.execute("SELECT base,plan,error,sha,decided FROM runs WHERE id=?", (rid,)).fetchone()
    detail = dict(row)
    plan = json.loads(row["plan"])
    stages = [s["name"] for s in plan]
    if plan[0].get("workers"):
        stages.insert(1, "integrate")
    detail["stages"] = stages
    detail["workers"] = list(db.execute("""SELECT w.name,w.status,w.paths,w.error,u.tokens
        FROM workers w LEFT JOIN usage u ON w.run_id=u.run_id AND w.name=u.worker
        WHERE w.run_id=? ORDER BY w.name""", (rid,)))
    if tab == "patch":
        folder = state / str(rid)
        patch = folder / "changes.patch"
        if not folder.is_symlink() and not patch.is_symlink() and patch.is_file():
            with patch.open("rb") as stream:
                data = stream.read(128001)
            detail["diff"] = data[:128000].decode(errors="replace")
            detail["truncated"] = len(data) > 128000
    return detail


def recent_experiments(state):
    root = state / "experiments"
    if root.is_symlink():
        return
    for path in sorted(root.glob("*/report.json"), reverse=True)[:5]:
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > 4_000_000:
                continue
            report = json.loads(path.read_text())
            trials = report["trials"]
            summary = {}
            for trial in trials:
                counts = summary.setdefault(trial["variant"], [0, 0])
                counts[0] += int(trial["passed"])
                counts[1] += 1
            yield dict(name=path.parent.name, mode=report["mode"], summary=summary,
                       expected=report["expected"], count=len(trials), complete=report["complete"],
                       checked=bool(report.get("check_sha")), comparison=report.get("comparison"))
        except (OSError, ValueError, TypeError, KeyError):
            continue


def render(state, query, nonce=""):
    params = parse_qs(query, max_num_fields=20)
    def get(key, default=""):
        return params.get(key, [default])[0]

    status = get("status", "all")
    if status not in STATUSES:
        status = "all"
    search = get("q")[:160]
    live = get("live", "1") != "0"
    tab = "patch" if get("tab") == "patch" else "details"
    with closing(sqlite3.connect((state / "history.db").as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        rows = metrics.history(db)
        summary = metrics.summarize(rows)
        results = [r for r in rows if (status == "all" or status == r["status"])
                   and search.casefold() in f"#{r['id']} {r['repo']} {r['task']}".casefold()]
        pages = max(1, (len(results) + LIMIT - 1) // LIMIT)
        page = min(pages, max(1, int(get("page", "1"))))
        visible = results[(page-1)*LIMIT:page*LIMIT]
        selected = next((r for r in visible if str(r["id"]) == get("run")), None)
        if not selected and visible and not get("run"):
            selected = visible[0]
        detail = inspect_run(db, state, selected, tab) if selected else None

    def link(**changes):
        values = dict(page=page, q=search, status=status, live=int(live), tab=tab, run=get("run"))
        values.update(changes)
        return "?" + urlencode({k: v for k, v in values.items() if v != ""})

    return TEMPLATES.get_template("dashboard.html").render(
        nonce=nonce, experiments=list(recent_experiments(state)), summary=summary, rows=visible, selected=selected, detail=detail, search=search,
        status=status, statuses=STATUSES, page=page, pages=pages, count=len(results),
        tab=tab, live=live, link=link, now=datetime.now(timezone.utc).strftime("%H:%M:%S"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Host") != self.server.authority:
            self.send_error(403)
            return
        parsed = urlsplit(self.path)
        if parsed.path != self.server.route or parsed.netloc or parsed.scheme:
            self.send_error(404)
            return
        try:
            nonce = secrets.token_urlsafe(18)
            body = render(self.server.state, parsed.query, nonce).encode()
        except ValueError:
            self.send_error(400)
            return
        except (sqlite3.Error, OSError):
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         f"script-src 'nonce-{nonce}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)


def serve(state, port):
    if not 0 <= port <= 65535:
        raise ValueError("Port must be between 0 and 65535")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.state = state
        server.authority = f"127.0.0.1:{server.server_port}"
        server.route = "/" + secrets.token_urlsafe(24) + "/"
        print(f"http://{server.authority}{server.route}", flush=True)
        print("Read-only dashboard. Press Ctrl+C to stop.", flush=True)
        server.serve_forever()
