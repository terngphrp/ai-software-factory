import shutil

from tests.support import ROOT, FactoryCase


class ParallelWorkers(FactoryCase):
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
        shutil.copy(ROOT / "blueprints" / "parallel.yaml", self.plan)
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
