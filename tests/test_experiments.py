import json

import yaml

from tests.support import ROOT, FactoryCase


class Experiments(FactoryCase):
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

    def test_login_failure_is_unavailable(self):
        self.cli("run", "hello")
        alt = self.root / "alt.yaml"
        alt.write_text(self.plan.read_text().replace("Inspect", "Carefully inspect"))
        self.worker('case "$(cat)" in *Carefully*) echo "Error: Not logged in. Run codex login" >&2; exit 1;; *) echo hello > result.txt;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt), ok=False)
        comp = self.experiment()["comparison"]
        self.assertEqual(comp["unavailable_pairs"], [1])
        self.assertEqual(comp["regressions"], [])

    def test_parallel_codex_failure_is_unavailable(self):
        self.cli("run", "hello")
        alt = ROOT / "blueprints" / "parallel.yaml"
        self.worker('case "$(cat)" in *"You are "*) echo "Rate limit" >&2; exit 1;; *) echo hello > result.txt;; esac')
        self.cli("benchmark", "--runs", "1", "--candidate", str(alt.resolve()), ok=False)
        report = self.experiment()
        self.assertEqual(report["comparison"]["unavailable_pairs"], [1])
        self.assertEqual(report["comparison"]["regressions"], [])
