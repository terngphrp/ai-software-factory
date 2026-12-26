"""Opt-in end-to-end test using the installed, authenticated Codex CLI."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
import unittest


PARALLEL = "--parallel" in sys.argv
if PARALLEL:
    sys.argv.remove("--parallel")


class LiveSmoke(unittest.TestCase):
    def test_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("factory", "factory.py", "parallel.py", "safeguards.py", "metrics.py", "blueprint.yaml"):
                shutil.copy(Path(__file__).parent / name, root)
            target = root / "sample"
            target.mkdir()

            def git(*args):
                return subprocess.check_output(["git", "-C", target, *args])

            git("init", "-q")
            (target / "maths.py").write_text("def twice(x):\n    return x + 1\n")
            (target / "test_maths.py").write_text(
                "import unittest, maths\nclass TestMaths(unittest.TestCase):\n"
                "    def test_twice(self): self.assertEqual(maths.twice(6), 12)\n")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            plan = root / "blueprint.yaml"
            plan.write_text(plan.read_text().replace("timeout: 1200", "timeout: 180"))
            cli = root / "factory"
            args = [cli, "run", "Fix twice(x) to double its argument in maths.py."]
            if PARALLEL:
                args.extend(["--worker", "impl=Edit maths.py only. Leave tests to checks.",
                             "--worker", "checks=Edit test_maths.py only. Add a negative input test. "
                             "It should fail until the other worker fixes maths.py."])
            result = subprocess.run(args,
                                    cwd=target, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = subprocess.check_output([cli, "show", "1"], cwd=target, text=True)
            run = json.JSONDecoder().raw_decode(output)[0]
            self.assertEqual(run["status"], "waiting")
            if PARALLEL:
                self.assertEqual({w["name"]: w["paths"] for w in run["workers"]},
                                 {"impl": "maths.py", "checks": "test_maths.py"})
            self.assertFalse(git("status", "--porcelain"))
            git("apply", str(root / ".factory/1/changes.patch"))
            subprocess.run(["python3", "-B", "-c",
                            "import maths; assert [maths.twice(x) for x in (-3,0,4)] == [-6,0,8]"],
                           cwd=target, check=True)


if __name__ == "__main__":
    unittest.main()
