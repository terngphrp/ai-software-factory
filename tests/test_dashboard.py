from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
import json
import socket
import sqlite3
import tempfile
import unittest

from ai_factory import dashboard, metrics, parallel


class Dashboard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve()
        self.db = sqlite3.connect(self.state / "history.db", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE runs(id INTEGER PRIMARY KEY, created TEXT DEFAULT CURRENT_TIMESTAMP,
            task TEXT, repo TEXT, base TEXT, plan TEXT, status TEXT, stage TEXT,
            sha TEXT, error TEXT, decided TEXT)""")
        parallel.initialize(self.db)
        self.insert("legacy", "waiting")
        metrics.initialize(self.db)
        metrics.initialize(self.db)

    def insert(self, task, status="running"):
        plan = json.dumps([{"name": "implement"}, {"name": "test"}, {"name": "signoff"}])
        return self.db.execute("""INSERT INTO runs(task,repo,base,plan,status,stage)
            VALUES(?, '/private/sample', 'abcdef', ?, ?, 'implement')""",
                               (task, plan, status)).lastrowid

    def request(self, path="/secret/", method="GET", host="127.0.0.1:8765"):
        server = SimpleNamespace(route="/secret/", state=self.state, authority="127.0.0.1:8765")
        client, peer = socket.socketpair()
        with ThreadPoolExecutor(max_workers=1) as pool, client, peer:
            client.settimeout(5)
            peer.settimeout(5)
            client.sendall(f"{method} {path} HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            job = pool.submit(dashboard.Handler, peer, ("127.0.0.1", 12345), server)
            with HTTPResponse(client) as response:
                response.begin()
                body = response.read().decode()
                job.result()
                return response.status, response.headers, body

    def test_legacy(self):
        result = metrics.summarize(metrics.history(self.db))
        self.assertIsNone(result["reported_tokens"])
        self.assertIsNone(result["mean_seconds"])
        self.assertEqual(result["verified"], 1)

    def test_data_and_headers(self):
        self.insert("price <script>alert(1)</script>")
        status, headers, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("/private/sample", page)
        self.assertIn("setInterval", page)

    def test_access(self):
        self.assertEqual(self.request("/")[0], 404)
        self.assertEqual(self.request("/secret/../history.db")[0], 404)
        self.assertEqual(self.request(host="evil.example")[0], 403)
        self.assertEqual(self.request(method="POST")[0], 501)
        self.assertEqual(self.request("/secret/?page=nope")[0], 400)

    def test_filters(self):
        self.insert("open PR")
        _, _, page = self.request("/secret/?q=OPEN&status=running&live=0")
        self.assertNotIn("legacy", page)
        self.assertIn("open PR", page)
        self.assertNotIn("setInterval", page)
        self.assertIn("No matching", self.request("/secret/?q=missing")[2])

    def test_patch(self):
        folder = self.state / "1"
        folder.mkdir()
        path = folder / "changes.patch"
        path.write_text("+<img src=x>")
        page = self.request("/secret/?run=1&tab=patch")[2]
        self.assertIn("+&lt;img", page)
        path.unlink()
        path.symlink_to(self.state / "history.db")
        self.assertIn("No patch", self.request("/secret/?tab=patch")[2])

    def test_worker_and_usage(self):
        rid = self.insert("pair")
        self.db.execute("INSERT INTO workers VALUES(?, 'impl', 'ready', NULL, 'foo.py')", (rid,))
        stage = {"workers": {"impl": "work", "tests": "test"}}
        for worker in stage["workers"]:
            folder = self.state / "workers" / worker
            folder.mkdir(parents=True)
            (folder / "codex.log").write_text("tokens used\n1,234\n")
            metrics.capture(self.db, rid, self.state, stage)
            tokens = metrics.history(self.db)[0]["tokens"]
            self.assertEqual(tokens, None if worker == "impl" else 2468)
        page = self.request()[2]
        self.assertIn("foo.py", page)
        self.assertIn("2,468", page)

    def test_time_and_decision(self):
        rid = self.insert("verify")
        for status in ("editing", "running", "waiting", "rejected"):
            self.db.execute("UPDATE runs SET status=? WHERE id=?", (status, rid))
        self.insert("active")
        failed = self.insert("bad")
        self.db.execute("UPDATE runs SET status='failed' WHERE id=?", (failed,))
        stats = metrics.summarize(metrics.history(self.db))
        self.assertEqual(stats["timed_runs"], 2)
        self.assertEqual(stats["verification_percent"], 66.7)
        self.assertEqual(stats["waiting"], 1)
        self.assertEqual(stats["active"], 1)
        self.assertEqual(stats["failed"], 1)

    def test_pagination_and_empty_history(self):
        self.db.execute("DELETE FROM runs")
        self.assertIn("No matching", self.request()[2])
        for i in range(17):
            self.insert(f"sample-{i}")
        self.assertIn("Page 2 of 2", self.request("/secret/?page=2")[2])

    def test_experiment_history_is_separate(self):
        folder = self.state / "experiments/20261226-test"
        folder.mkdir(parents=True)
        (folder / "report.json").write_text(json.dumps({
            "mode": "benchmark", "expected": 2, "complete": True,
            "trials": [{"variant": "baseline", "passed": True},
                       {"variant": "candidate", "passed": False}],
            "comparison": {"paired_passes": 0, "regressions": [1], "gains": [],
                           "mean_seconds_delta": None, "mean_tokens_delta": None}
        }))
        page = self.request()[2]
        self.assertIn("candidate 0/1", page)
        self.assertIn("Regressions 1", page)
        self.assertEqual(metrics.summarize(metrics.history(self.db))["runs"], 1)
