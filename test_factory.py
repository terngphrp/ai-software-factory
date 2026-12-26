import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "target"
        self.repo.mkdir()
        for file in ("factory", "factory.py", "parallel.py", "safeguards.py", "metrics.py", "experiments.py", "blueprint.yaml"):
            shutil.copy(Path(__file__).parent / file, self.root)
        self.plan = self.root / "blueprint.yaml"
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

    def prepare(self):
        self.cli("prepare", "hello")
        self.assertEqual(self.row()["status"], "editing")
        self.cli("approve", "1", "anything", ok=False)
        return self.root / ".factory/1/work"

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

    def pair(self, action="run", ok=True):
        return self.cli(action, "hello", "--worker", "impl=write result",
                        "--worker", "checks=add coverage", ok=ok)

    def test_parallel_overlap_and_combined_patch(self):
        self.worker(f"""root='{self.root}'
test -f .git
test -z "$(git remote)"
case "$(cat)" in
    *"You are impl."*) me=impl; peer=checks; echo hello > result.txt ;;
    *"You are checks."*) me=checks; peer=impl; echo done > marker ;;
    *) exit 12 ;;
esac
touch "$root/$me"
for i in 1 2 3 4 5 6 7 8 9 10; do
    if test -e "$root/$peer"; then exit 0; fi
    sleep 0.2
done
exit 13""")
        self.pair()
        row = self.row()
        self.assertEqual(row["status"], "waiting")
        self.assertEqual({w["name"] for w in row["workers"]}, {"impl", "checks"})
        self.assertTrue(all(w["status"] == "ready" for w in row["workers"]))
        patch = self.root / ".factory/1/changes.patch"
        self.git("apply", "--check", str(patch))
        self.assertIn("b/marker", patch.read_text())
        self.assertIn("b/result.txt", patch.read_text())
        self.assertFalse(self.git("status", "--porcelain"))
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)
        self.cli("approve", "1", row["sha"])

    def test_parallel_collision(self):
        self.pair(ok=False)
        self.assertIn("result.txt", self.row()["error"])
        self.assertFalse((self.root / ".factory/1/changes.patch").exists())
        self.cli("approve", "1", "anything", ok=False)

    def test_parallel_failure(self):
        self.worker('case "$(cat)" in *"You are checks."*) exit 8;; *) echo hello > result.txt;; esac')
        self.pair(ok=False)
        self.assertIn("checks", self.row()["error"])
        self.assertEqual(self.row()["status"], "failed")

    def test_parallel_prepare(self):
        self.pair("prepare")
        folder = self.root / ".factory/1"
        (folder / "workers/impl/work/result.txt").write_text("hello")
        (folder / "workers/checks/work/marker").touch()
        self.cli("verify", "1")
        self.assertEqual(self.row()["status"], "waiting")

    def test_parallel_integration_failure(self):
        self.pair("prepare")
        folder = self.root / ".factory/1/workers"
        (folder / "impl/work/result.txt").write_text("hello")
        (folder / "checks/work/test_extra.py").write_text("raise AssertionError('incompatible')")
        self.cli("verify", "1", ok=False)
        self.assertEqual(self.row()["stage"], "unittest")
        self.assertEqual(self.row()["status"], "failed")

    def test_parallel_validation(self):
        for spec in ("../bad=x", "impl=repeat", "empty= ", "IMPL=x", "missing"):
            self.cli("run", "task", "--worker", "impl=write", "--worker", spec, ok=False)
        self.assertFalse(self.cli("list"))

    def test_parallel_yaml(self):
        shutil.copy(Path(__file__).parent / "parallel.yaml", self.plan)
        self.worker('sleep 0.6; case "$(cat)" in *"You are coverage."*) touch new_test;; *) echo hello > result.txt;; esac')
        self.cli("run", "hello")
        self.assertEqual(self.row()["status"], "waiting")
        self.cli("run", "hello", "--worker", "extra=bad", ok=False)

    def test_parallel_timeout(self):
        self.plan.write_text(self.plan.read_text().replace("1200", "1"))
        self.worker('case "$(cat)" in *"You are impl."*) sleep 8;; *) touch marker;; esac')
        self.pair(ok=False)
        self.assertIn("timed out", self.row()["error"])

    def test_parallel_empty(self):
        self.worker('case "$(cat)" in *"You are impl."*) echo hello > result.txt;; esac')
        self.pair(ok=False)
        self.assertIn("no changes", self.row()["error"])

    def test_parallel_cancel(self):
        self.worker('case "$(cat)" in *"You are impl."*) sleep 8;; *) exit 9;; esac')
        self.pair(ok=False)
        self.assertIn("Cancelled", self.row()["error"])

    def test_parallel_four_workers(self):
        self.worker('case "$(cat)" in *"You are main."*) echo hello > result.txt;; *) touch "$(basename "$(dirname "$PWD")")";; esac')
        specs = ["--worker", "main=write", "--worker", "one=first",
                 "--worker", "two=second", "--worker", "three=third"]
        self.cli("run", "hello", *specs, "--worker", "four=fourth", ok=False)
        self.cli("run", "hello", *specs)
        self.assertEqual(len(self.row()["workers"]), 4)
        self.assertEqual(self.row()["status"], "waiting")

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

    def test_replay_pins_base_and_preserves_queue(self):
        self.cli("run", "hello")
        (self.repo / "test_task.py").write_text("raise RuntimeError()")
        self.commit()
        self.worker("exit 99")
        self.cli("replay", "--runs", "1")
        report = self.experiment()
        self.assertEqual(report["mode"], "replay")
        self.assertEqual(report["trials"][0]["base"], self.row()["base"])
        self.assertTrue(report["trials"][0]["passed"])
        self.assertEqual(json.loads(self.cli("metrics"))["runs"], 1)
        self.assertEqual(self.row()["status"], "waiting")

    def experiment(self):
        path, = (self.root / ".factory/experiments").glob("*/report.json")
        return json.loads(path.read_text())

    def test_replay_rejects_tamper(self):
        self.cli("run", "hello")
        (self.root / ".factory/1/changes.patch").write_text("changed")
        self.cli("replay", "--runs", "1", ok=False)

    def test_benchmark(self):
        self.cli("run", "hello")
        alternative = self.root / "candidate.yaml"
        alternative.write_text(self.plan.read_text().replace("Inspect", "Carefully inspect"))
        self.worker('case "$(cat)" in *Carefully*) echo fail > result.txt;; *) echo hello > result.txt;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alternative), ok=False)
        result = self.experiment()
        self.assertEqual([r["passed"] for r in result["trials"]], [True, False])
        self.assertEqual(result["comparison"]["regressions"], [1])
        self.assertEqual(result["comparison"]["paired_passes"], 0)
        self.assertEqual(json.loads(self.cli("metrics"))["runs"], 1)

    def test_disallow_weaker_checks(self):
        self.cli("run", "hello")
        alt = self.root / "alt.yaml"
        alt.write_text(self.plan.read_text().replace("unittest, discover", "other, discover"))
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt), ok=False)
        self.assertFalse((self.root / ".factory/experiments").exists())

    def test_improve(self):
        self.cli("run", "bad task", ok=False)
        original = self.plan.read_text()
        self.cli("improve", "--runs", "1")
        proposal, = (self.root / ".factory/proposals").glob("*/candidate.yaml")
        data = yaml.safe_load(proposal.read_text())
        baseline = yaml.safe_load(original)
        self.assertNotEqual(data["stages"][0]["prompt"], baseline["stages"][0]["prompt"])
        self.assertEqual(data["stages"][1:], baseline["stages"][1:])
        self.assertEqual(original, self.plan.read_text())

    def test_external_check(self):
        self.cli("run", "hello")
        check = self.root / "check.py"
        check.write_text("raise AssertionError('check the actual behavior')")
        self.cli("replay", "--runs", "1", "--check", str(check), ok=False)
        report = self.experiment()
        self.assertEqual(report["trials"][0]["stage"], "external-check")
        self.assertFalse(report["trials"][0]["passed"])
        self.assertEqual(self.row()["status"], "waiting")

    def test_paired_usage_and_order(self):
        self.cli("run", "hello")
        alt = self.root / "candidate.yaml"
        alt.write_text(self.plan.read_text().replace("kind: codex", "kind: codex\n    model: trial-model"))
        self.worker('cat > result.txt; case "$*" in *"--model trial-model"*) n=250;; *) n=350;; esac; printf "tokens used\\n%s\\n" "$n"')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt), "--repeat", "2")
        report = self.experiment()
        self.assertEqual(report["comparison"]["paired_passes"], 2)
        self.assertEqual(report["comparison"]["mean_tokens_delta"], -100)
        self.assertEqual([r["variant"] for r in report["trials"]],
                         ["baseline", "candidate", "candidate", "baseline"])

    def test_environment_only(self):
        self.worker('echo "failed to initialize in-process app-server" >&2; exit 1')
        self.cli("run", "hello", ok=False)
        self.cli("improve", "--runs", "1")
        self.assertFalse(list((self.root / ".factory/proposals").glob("*/candidate.yaml")))

    def test_no_benchmark_duplicates(self):
        self.cli("run", "hello")
        self.cli("benchmark", "--runs", "1", "1", "--candidate", str(self.plan), ok=False)
        self.assertFalse((self.root / ".factory/experiments").exists())

    def test_unavailable_pair_is_not_a_gain(self):
        self.cli("run", "hello")
        alt = self.root / "candidate.yaml"
        alt.write_text(self.plan.read_text().replace("Inspect", "Carefully inspect"))
        self.worker('case "$(cat)" in *Carefully*) echo hello > result.txt;; *) echo "failed to initialize in-process app-server" >&2; exit 1;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt), ok=False)
        comparison = self.experiment()["comparison"]
        self.assertEqual(comparison["unavailable_pairs"], [1])
        self.assertFalse(comparison["gains"])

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

    def test_login_failure_is_unavailable(self):
        self.cli("run", "hello")
        alt = self.root / "alt.yaml"
        alt.write_text(self.plan.read_text().replace("Inspect", "Carefully inspect"))
        self.worker('case "$(cat)" in *Carefully*) echo "Error: Not logged in. Run codex login" >&2; exit 1;; *) echo hello > result.txt;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt), ok=False)
        comp = self.experiment()["comparison"]
        self.assertEqual(comp["unavailable_pairs"], [1])
        self.assertEqual(comp["regressions"], [])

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

    def test_parallel_codex_failure_is_unavailable(self):
        self.cli("run", "hello")
        alt = Path(__file__).parent / "parallel.yaml"
        self.worker('case "$(cat)" in *"You are "*) echo "Rate limit" >&2; exit 1;; *) echo hello > result.txt;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt.resolve()), ok=False)
        report = self.experiment()
        self.assertEqual(report["comparison"]["unavailable_pairs"], [1])
        self.assertEqual(report["comparison"]["regressions"], [])
