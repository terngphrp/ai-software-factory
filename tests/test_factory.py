import json
import shutil

import yaml

from tests.support import FactoryCase


class Workflow(FactoryCase):
    def test_approval(self):
        self.cli("run", "hello")
        row = self.row()
        self.assertEqual(row["status"], "waiting")
        self.cli("approve", "1", "wrong", ok=False)
        self.cli("approve", "1", row["sha"])
        self.cli("reject", "1", ok=False)
        self.assertIn("approved", self.cli("list"))
        self.assertFalse(self.git("status", "--porcelain"))
        self.git("apply", "--check", str(self.root / ".factory/1/changes.patch"))

    def test_reject(self):
        self.cli("run", "hello")
        self.cli("reject", "1")
        self.assertEqual(self.row()["status"], "rejected")

    def test_tamper(self):
        self.cli("run", "hello")
        sha = self.row()["sha"]
        (self.root / ".factory/1/changes.patch").write_text("changed")
        self.cli("approve", "1", sha, ok=False)

    def test_failed_tests(self):
        self.cli("run", "bad task", ok=False)
        self.assertEqual(self.row()["stage"], "unittest")
        self.cli("approve", "1", "anything", ok=False)

    def test_worker_failure(self):
        self.worker("exit 7")
        self.cli("run", "hello", ok=False)
        self.assertIn("exited 7", self.row()["error"])

    def test_empty_patch(self):
        self.worker("exit 0")
        self.cli("run", "hello", ok=False)
        self.assertEqual(self.row()["status"], "failed")

    def test_no_bypass(self):
        data = yaml.safe_load(self.plan.read_text())
        for index in range(3):
            self.plan.write_text(yaml.safe_dump({"stages": data["stages"][:index]
                                                 + data["stages"][index+1:]}))
            self.cli("run", "hello", ok=False)
        self.assertFalse(self.cli("list"))

    def test_dirty(self):
        (self.repo / "local").touch()
        self.cli("run", "hello", ok=False)
        self.assertFalse(self.cli("list"))

    def test_timeout(self):
        self.plan.write_text(self.plan.read_text().replace("1200", "1"))
        self.worker("sleep 30")
        self.cli("run", "hello", ok=False)
        self.assertIn("timed out", self.row()["error"])

    def test_mutating_tests(self):
        self.plan.write_text(self.plan.read_text().replace(
            "[python3, -B, -m, unittest, discover, -v]", "[touch, changed]"))
        self.cli("run", "hello", ok=False)
        self.assertIn("altered", self.row()["error"])

    def test_no_tests(self):
        (self.repo / "test_task.py").write_text("")
        self.commit()
        self.cli("run", "hello", ok=False)
        self.assertIn("No tests", self.row()["error"])

    def test_session(self):
        work = self.prepare()
        (work / "result.txt").write_text("hello")
        self.plan.unlink()
        self.cli("verify", "1")
        self.assertEqual(self.row()["status"], "waiting")
        self.cli("verify", "1", ok=False)
        self.assertFalse(self.git("status", "--porcelain"))

    def test_session_fails(self):
        work = self.prepare()
        (work / "result.txt").write_text("wrong")
        self.cli("verify", "1", ok=False)
        self.assertEqual(self.row()["status"], "failed")

    def test_ignored_worker_files_cannot_make_tests_pass(self):
        (self.repo / ".gitignore").write_text("result.txt\n")
        self.commit()
        self.worker("echo hello > result.txt; touch other")
        self.cli("run", "hello", ok=False)
        self.assertEqual(self.row()["stage"], "unittest")

    def test_stale_source(self):
        work = self.prepare()
        (work / "result.txt").write_text("hello")
        (self.repo / "more").touch()
        self.commit()
        self.cli("verify", "1", ok=False)
        self.assertIn("Source", self.row()["error"])

    def test_multiple_checks(self):
        data = yaml.safe_load(self.plan.read_text())
        data["stages"].insert(-1, dict(name="second", kind="test", command=["false"]))
        self.plan.write_text(yaml.safe_dump(data))
        self.cli("run", "hello", ok=False)
        self.assertEqual(self.row()["stage"], "second")
        self.assertEqual(self.row()["status"], "failed")

    def test_worker_contract(self):
        self.worker('test "$*" = "exec --ephemeral --sandbox workspace-write -" || exit 2\n'
                    'test -z "$(git remote)" || exit 3\ncat > result.txt')
        self.cli("run", "hello")
        self.assertIn("Task:", self.cli("show", "1"))

    def test_session_requires_worktree(self):
        work = self.prepare()
        shutil.rmtree(work / ".git")
        self.cli("verify", "1", ok=False)
        self.assertEqual(self.row()["status"], "failed")

    def test_stale_approval(self):
        self.cli("run", "hello")
        sha = self.row()["sha"]
        (self.repo / "unexpected").touch()
        self.cli("approve", "1", sha, ok=False)
        self.commit()
        self.cli("approve", "1", sha, ok=False)
        self.assertEqual(self.row()["status"], "waiting")

    def test_no_fake_success(self):
        (self.repo / "test_task.py").write_text("import os\nos._exit(0)\n")
        self.commit()
        self.cli("run", "hello", ok=False)
        self.assertEqual(self.row()["status"], "failed")

    def test_all_skipped(self):
        (self.repo / "test_task.py").write_text(
            "import unittest\nraise unittest.SkipTest('no runtime')\n")
        self.commit()
        self.cli("run", "hello", ok=False)
        self.assertEqual(self.row()["status"], "failed")

    def test_recheck_after_edit(self):
        work = self.prepare()
        (work / "result.txt").write_text("hello")
        self.cli("verify", "1")
        (work / "result.txt").write_text("later edits")
        self.assertNotIn("later edits", self.cli("show", "1"))
        self.git("apply", "--check", str(self.root / ".factory/1/changes.patch"))

    def test_cli_metrics(self):
        self.worker("cat > result.txt; printf 'tokens used\\n1,050\\n' >&2")
        self.cli("run", "hello")
        self.cli("reject", "1")
        report = json.loads(self.cli("metrics"))
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["reported_tokens"], 1050)
        self.assertEqual(report["timed_runs"], 1)
        self.assertGreater(report["mean_seconds"], 0)
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(report["approved"], 0)
        self.assertEqual(report["verified"], 1)
