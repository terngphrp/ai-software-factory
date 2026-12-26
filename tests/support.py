import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def copy_factory(target):
    shutil.copy(ROOT / "factory", target)
    shutil.copytree(ROOT / "ai_factory", target / "ai_factory",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (target / "blueprints").mkdir()
    for name in ("blueprint.yaml", "parallel.yaml"):
        shutil.copy(ROOT / "blueprints" / name, target / "blueprints")


class FactoryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "target"
        self.repo.mkdir()
        copy_factory(self.root)
        self.plan = self.root / "blueprints" / "blueprint.yaml"
        self.fake = self.root / "codex"
        self.worker('cat > result.txt')
        self.git("init", "-q")
        (self.repo / "test_task.py").write_text(
            "import unittest, pathlib\nclass Check(unittest.TestCase):\n"
            "    def test_edit(self):\n"
            "        self.assertIn('hello', pathlib.Path('result.txt').read_text())\n")
        self.commit()

    def worker(self, script):
        self.fake.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
        self.fake.chmod(0o700)

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args])

    def cli(self, *args, ok=True):
        result = subprocess.run([self.root / "factory", *args], cwd=self.repo,
                                env=dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}"),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout

    def row(self):
        return json.JSONDecoder().raw_decode(self.cli("show", "1"))[0]

    def prepare(self):
        self.cli("prepare", "hello")
        self.assertEqual(self.row()["status"], "editing")
        self.cli("approve", "1", "anything", ok=False)
        return self.root / ".factory/1/work"
