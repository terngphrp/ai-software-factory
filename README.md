# AI Software Factory

Run one Codex worker by default, or assign separate parts of a task to 2–4 concurrent workers. Every run requires tests and a manual decision on one combined patch. The controller tests the patch in a separate fresh clone and leaves the source repository unchanged. It never pushes or merges.

## Project layout

| Path | Contents |
| --- | --- |
| `factory` | CLI entry point |
| [ai_factory/](ai_factory/) | Controller, workers, safeguards, metrics, experiments and dashboard |
| [ai_factory/templates/](ai_factory/templates/) | Dashboard HTML template |
| [blueprints/](blueprints/) | Default and parallel workflow definitions |
| [tests/](tests/) | Test suites, shared fixtures and opt-in live smoke test |
| [examples/](examples/) | Independent checks for sample projects |
| `.factory/` | Local SQLite history, patches, logs, worktrees and reports, excluded from Git |

The CLI uses the bundled default blueprint. For compatibility, a bare `blueprint.yaml` or `parallel.yaml` argument still resolves to the bundled file when no file of that name exists in the working directory. Explicit custom paths are resolved from the working directory.

## Local setup

Requires Python 3.10+, PyYAML 6, Jinja2 for the dashboard, Git and a signed-in Codex CLI on PATH. Run from this directory. If any Python dependencies are missing, install them in a virtual environment with `python3 -m pip install -r requirements.txt`.

```sh
./factory --help
python3 -m unittest discover -v
```

The tests create temporary Git repositories and a stand-in Codex executable. They need no model access. To check the real CLI separately, run `python3 -B live_smoke.py -v` from a signed-in terminal that can start Codex. This makes a real model request with a 180-second worker timeout. It uses a disposable sample repository, checks the waiting state and replays the patch on the fixture for extra checks. It never approves a run. The temporary history is removed on exit.

## Dashboard and metrics

```sh
./factory dashboard
```

Open the complete URL printed in the terminal. It includes a random path that changes each time the process starts. The dashboard binds only to 127.0.0.1. Keep this address private because tasks, worker errors and source diffs may contain sensitive information. Stop it with Ctrl+C. Use `./factory dashboard --port 0` for a free local port or specify a number instead of 0. A terminal with local socket access is required.

- The monitor reads SQLite, refreshes every five seconds and offers pause, search, status filters, pagination and a review queue. Totals are for the entire history. Search narrows the list only.
- Select a run to inspect stages, worker paths and decision state. Patch previews pause refresh and display up to 128,000 bytes. Review the full patch in the CLI. The dashboard has no write actions.
- `./factory metrics` prints aggregate JSON without a server. Verified means the run reached signoff. Its denominator is all verified plus failed runs, including failures before tests. Approval and rejection are separate counts.
- Mean elapsed time covers runs recorded since timing was installed, from insertion until failure or arrival at signoff, including manual editing time in prepare mode. It excludes the wait for approval. Legacy times remain unknown.
- Token totals are best effort. An automatic run counts only when every worker has a recognizable trailing `tokens used` summary in its local CLI output. Missing summaries, older runs and interactive sessions contribute no observations. No monetary cost is inferred. Coverage counts and null values distinguish unavailable data from measured zeroes.
- Run `python3 -m unittest tests.test_dashboard -v` to exercise the HTTP handler using local socket pairs without opening a TCP listener.

## Evaluate changes on historical tasks

Run `./factory list` and choose completed run IDs from trusted repositories. The examples use local demo runs 2 and 3. Substitute your own IDs and checks elsewhere. The task text is reused, and each trial fetches the original Git commit into a fresh, shallow repository. The source repository must still contain that commit. Uncommitted files, previous commits and ignored dependencies are unavailable. Models, installed dependencies and external services can change across trials.

### Replay an existing patch

```sh
./factory replay --runs 2 3 --check examples/check_prices.py
```

Replay checks the stored SHA-256 and runs the original test commands on the stored patch. It does not start Codex. Only runs with a verified patch are eligible. The optional Python check above is specific to the demo cart. It runs in another clean checkout with the same patch after the test stages pass. Provide a trusted standalone Python file of up to 64 KB, run from the repository root via Python -B -c, with a 180-second timeout. Exit nonzero on incorrect behavior. A test suite can be changed by a worker, so use an independent behavioral check for comparisons. It still executes project code with local user privileges.

### Compare two blueprints

```sh
./factory benchmark --runs 3 --candidate blueprints/parallel.yaml --check examples/check_prices.py
```

This example starts **three real Codex requests** per round, one for the default blueprint and two for the parallel candidate. Check the assignment text and usage budget first. To change only the selected model, copy `blueprints/blueprint.yaml` and add a `model` key to its codex stage with an accessible Codex model ID. Omit it for the CLI default. Both blueprints must have identical test and approval stages. The baseline defaults to `blueprints/blueprint.yaml` and can be changed with `--baseline`. Use `--repeat 2` through `--repeat 5` for more rounds. The order alternates between cases and rounds.

- Trial data, selected plans, task text, logs and patches stay under `.factory/experiments/`. Each experiment has its own report.json. Partial results are saved after each trial. A failed trial returns a nonzero exit after the remaining trials finish. Normal metrics and the approval queue are untouched.
- The dashboard displays the five most recent experiment summaries. A pass means the patch cleared the selected checks. It is not evidence of human approval, production readiness or financial savings.
- A gain means only the candidate passed. A regression means only the baseline passed. Checkout and OS errors, plus nonzero Codex CLI exits (including login, startup and rate limits), exclude the pair from gains, regressions and paired averages. They remain visible as failed attempts in the raw totals. A normal nonzero test exit still counts as a failed solution. Inspect other errors before drawing conclusions. IDs can repeat across rounds.
- Time deltas are candidate minus baseline in seconds, including checkout and verification, for pairs where both passed. Token deltas also require reported usage on both sides. Negative values indicate less time or fewer reported tokens. No comparable observations produce null. One pair is insufficient to generalize.

### Generate an improvement proposal

```sh
./factory improve --runs 1 2 3
```

This is a local rule-based review. The report groups run IDs by evidence and suggests follow-up actions. Test failures, conflicting edits, stray artifacts or empty patches can produce a candidate.yaml under `.factory/proposals/`. Only the implementation prompt changes. No code, tests, approval rules or active configuration are rewritten. Environment failures or previously included lessons produce no new prompt. Inspect the proposal, then benchmark its path with `--candidate` against the original `--baseline` on representative tasks, including tasks outside the proposal set. Selecting a different blueprint remains a human decision.

## Automatic run

Choose a trusted local Git repository with a clean working tree and at least one commit. The example assumes Python unittest and dependencies already installed in the active environment.

```sh
./factory run --repo /path/to/project 'Fix the failing parser test and add a regression case'
./factory list
./factory show 1
```

## Parallel workers

Choose independent assignments with separate files. For a Python implementation and regression tests, use the included blueprint.

```sh
./factory run --repo /path/to/project --blueprint blueprints/parallel.yaml \
  'Fix total_cents so each unit price is multiplied by its quantity'
```

Alternatively, add a repeated worker flag to a blueprint without a workers list.

```sh
./factory run --repo /path/to/project \
  --worker 'impl=Edit prices.py only. Fix total_cents. Leave tests to checks.' \
  --worker 'checks=Edit test_prices.py only. Test repeated items and zero quantity.' \
  'Compute the total price of a cart'
```

- Supply 2–4 distinct names starting with a lowercase ASCII letter, using lowercase letters, digits, underscores or hyphens (32 characters maximum). Each worker starts its own Codex process and can incur usage. The controller uses your assignments directly.
- Each worker receives the overall task, its own assignment and the other assignments. All start at the same commit in detached worktrees of a private clone. They share Git metadata. Treat assignments as instructions, not file access controls.
- A worker failure or timeout cancels remaining worker processes. Every worker must supply a nonempty change. Editing the same path twice, even on separate lines, blocks integration. Resolve this by assigning a single owner to the file and starting another run.
- The controller applies patches in assignment order, then tests the combined result in another clone. Approval covers only that combined digest. A worker marked `ready` has a captured patch. Check the overall status for the result of integration and tests.
- Inspect `./factory show ID` for worker status and paths. The run directory contains `workers/NAME/task.txt`, automatic mode logs in `workers/NAME/codex.log` and individual patches captured during integration. Automatic checkouts are temporary.
- For interactive sessions, substitute `prepare` for `run`. Edit only the printed `workers/NAME/work/` directories, keep the integration checkout untouched, then run `./factory verify ID` once all workers are done.
- To test two real Codex requests against a throwaway repository, run `python3 live_smoke.py --parallel -v` from a terminal that can start Codex. The default live smoke test still uses one worker.

## Existing Codex session

If starting a nested Codex CLI is restricted, use the same test and review pipeline with the current session. Pick this mode explicitly.

```sh
./factory prepare --repo /path/to/project 'Fix the parser and add a regression test'
# Let the current session edit only the printed work directory.
./factory verify 1
./factory show 1
```

Use the ID from prepare. The task and a detached clone are kept under `.factory/ID/task.txt` and `.factory/ID/work/`. Do not commit in the clone. Verify uses the original plan saved in SQLite, captures changes once, then runs checks against a new clone with only the saved patch applied. Changes after verification are excluded. Start another run for revisions or failed checks. The implementation timeout applies to automatic mode only. Prepared clones remain on disk for inspection.

## Review and decide

Replace 1 with the printed run ID. Inspect the diff, base commit, test command and logs in `.factory/1/`. Check for weakened tests, unexpected changes and secrets. Copy the full sha value from show to approve the reviewed patch, or reject it.

```sh
./factory approve 1 FULL_SHA256_FROM_SHOW
# alternatively
./factory reject 1
```

Approval requires the reviewed digest, the original clean source commit and a successful Git apply check. It records a local decision only. To use the patch, verify the target is still clean at the recorded base and compare `shasum -a 256 .factory/1/changes.patch` with the approved sha. Then use `git -C /path/to/project apply --check "$PWD/.factory/1/changes.patch"` before applying manually.

## Customize

Copy `blueprints/blueprint.yaml` and supply `--blueprint /path/to/custom.yaml` to run. Use a unique name for every stage. The order is codex, test(s), approval. Each command is an argument list executed directly in the clone. For example use `command: [npm, test]` for a prepared Node project. A fresh clone has no ignored dependencies, local environment files or initialized submodules. If needed, configure a trusted setup command as an extra test stage before the actual tests. Ignore generated build artifacts in the target repository. Any change to the candidate diff during testing fails the run.

Timeout values are seconds, default 300. Nonzero exits, a timeout, no patch, a changed HEAD or an absent summary, empty suite or entirely skipped suite in the bundled unittest command fail the run. Custom commands must themselves fail on missing tests. Rerun failed work as a new run. SQLite history is in `.factory/history.db` with UTC timestamps. An abrupt system shutdown can leave a running entry. Interrupted automatic runs cannot be resumed. An editing run can be verified later.

## Test safeguards

- The controller compares the staged changes with the original commit in a fresh clone before executing tests. The approval command repeats the structural check, including for waiting runs created before this feature.
- Existing Python test files may add uniquely named `test_*` functions or methods. Original code, assertion bodies, decorators and class definitions must remain structurally intact. Use a new test file when new imports, fixtures or classes are needed. Change obsolete expectations in a separate, human-reviewed commit.
- Deleting, renaming or replacing protected tests is rejected. The path rules in `ai_factory/safeguards.py` cover common test directories, Python discovery names, common test suffixes and selected test configuration files. New regular test files are allowed. For other languages, add tests in new files. Unusual naming conventions and behavior changed indirectly through application code require human review.
- When the first test command is the bundled unittest discovery command, protected paths changed and the base contains test Python files, the controller also runs the original suite against the edited application in a separate checkout. See `original-tests.log` in the run directory. Custom commands still receive the structural check. They must enforce their own discovery and coverage requirements.
- Every controller-run test, including replay and external checks, receives a temporary home and temporary directory. The environment contains only absolute PATH entries, temporary paths and fixed locale, color and Python flags. User-site packages are disabled. Install dependencies in an active virtual environment. Codex itself retains its normal authentication environment.

## Trust boundary

Use only with trusted projects, prompts and blueprints. The clone separates Git changes but provides no OS isolation. Codex is invoked with workspace-write. Before approval, test commands still execute generated code as your local user. Filtering environment variables does not restrict direct file reads, network access, other processes or tests that Codex runs itself. The structural checks cannot prove that a test is meaningful. Use a dedicated restricted account or VM without sensitive credentials for untrusted inputs. Protect local logs, task text and patches. The approval is a single-user workflow checkpoint, not identity verification or tamper-proof storage.
