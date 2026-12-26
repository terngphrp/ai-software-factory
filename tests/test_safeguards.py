import os
from pathlib import Path

from tests.support import FactoryCase


class Safeguards(FactoryCase):
    def test_replaced_suite_blocked(self):
        work = self.prepare()
        (work / "test_task.py").write_text(
            "import unittest\nclass Smoke(unittest.TestCase):\n"
            "    def test_ok(self): self.assertTrue(True)\n")
        self.cli("verify", "1", ok=False)
        self.assertIn("test_task.py", self.row()["error"])
        self.assertFalse((self.root / ".factory/1/1.log").exists())

    def test_weakened_assertion_blocked(self):
        work = self.prepare()
        path = work / "test_task.py"
        path.write_text(path.read_text().replace("self.assertIn", "self.assertNotIn"))
        (work / "result.txt").write_text("incorrect")
        self.cli("verify", "1", ok=False)
        self.assertIn("Protected", self.row()["error"])

    def test_duplicate_method_blocked(self):
        work = self.prepare()
        path = work / "test_task.py"
        path.write_text(path.read_text() + "\n    def test_edit(self): pass\n")
        self.cli("verify", "1", ok=False)
        self.assertIn("Protected", self.row()["error"])

    def test_additive_method_allowed(self):
        work = self.prepare()
        path = work / "test_task.py"
        path.write_text(path.read_text() + "\n    def test_more(self): self.assertEqual(4, 2+2)\n")
        (work / "result.txt").write_text("hello")
        self.cli("verify", "1")
        self.assertEqual(self.row()["status"], "waiting")

    def test_environment_is_filtered(self):
        from unittest.mock import patch
        self.worker('test "$FACTORY_TEST_MARKER" = "worker-only"\ncat > result.txt')
        (self.repo / "test_environment.py").write_text(
            "import os, unittest, pathlib\nclass Env(unittest.TestCase):\n"
            "    def test_env(self):\n"
            "        for name in ['FACTORY_TEST_MARKER','OPENAI_API_KEY','SSH_AUTH_SOCK']:\n"
            "            self.assertNotIn(name, os.environ)\n"
            "        self.assertTrue(pathlib.Path.home().is_dir())\n"
            "        self.assertNotEqual(str(pathlib.Path.home()), " + repr(str(Path.home())) + ")\n")
        self.commit()
        with patch.dict(os.environ, FACTORY_TEST_MARKER="worker-only",
                        OPENAI_API_KEY="dummy", SSH_AUTH_SOCK="dummy"):
            self.cli("run", "hello")
            self.cli("replay", "--runs", "1")

    def test_new_suite_cannot_hide_original_failure(self):
        work = self.prepare()
        (work / "test_early.py").write_text(
            "from pathlib import Path\nPath('result.txt').write_text('hello')\n")
        (work / ".gitignore").write_text("result.txt\n")
        self.cli("verify", "1", ok=False)
        self.assertIn("original-tests.log", self.row()["error"])

    def test_protected_file_deletion(self):
        work = self.prepare()
        (work / "test_task.py").rename(work / "test_new.py")
        (work / "result.txt").write_text("hello")
        self.cli("verify", "1", ok=False)
        self.assertIn("Protected test changed", self.row()["error"])
