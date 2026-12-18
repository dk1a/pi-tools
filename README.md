# Local delegation tools

Three command-line tools for macOS and Linux, built with Python 3.11+
and the standard library. Evidence verification and usage accounting
work offline. Dispatching workers with `pi-task` requires Pi on PATH,
credentials and network access for `opencode-go/deepseek-v4.1-flash`.
Commands run by `pi-evidence` have their own requirements and effects.

## Install for your account

From the extracted pi-tools directory, run

```sh
python3 -B -m unittest discover -v
sh install.sh
export PATH="$HOME/.local/bin:$PATH"
pi-task --help
pi-evidence --help
pi-usage --help
```

Make the PATH change persistent in your shell profile if needed. Restart
the agent client if it inherited an older environment. You can also use
`~/.local/bin/pi-evidence` directly. The installer refuses existing
destinations by default. Run `sh install.sh --upgrade` for an existing
installation with standard launchers. This backs up the previous scripts
and guides under the install directory before replacing them. Review any
local customizations first and let running workers finish. An upgrade
moves the original bundled AGENTS.md into the backup when its exact
contents match the old release. Locally edited copies remain in place.
It places owner-only shell launchers (0700) in ~/.local/bin
and scripts and documentation (0600) in ~/.local/share/pi-tools (0700).
The installer leaves global and project instructions alone. It stages the
Codex skill alongside the tools. If you link it as described below, upgrades
also update the linked skill.

Give workers read access to the guide and tools and execute access to
the launchers. The evidence runner needs write access to tmp/pi/ in the
current project and the normal permissions of the check it runs. It can
execute any command you supply. Review the command after `--` under
the same policy as running it directly. Never grant blanket elevated
approval to the runner. No sudo or full disk access is required. The
launchers use a private umask, also inherited by child processes. Keep
logs out of version control, for example by adding /tmp/pi/ to a project's
local Git exclude file where appropriate. Do not pass secrets in command
arguments or logs.

To uninstall, remove the skill link if you created it, the three installed
launchers and the ~/.local/share/pi-tools directory you installed. Remove
the delegation section from your global instructions. Saved evidence
remains in each project.

## Enable explicit Codex delegation

Run the install or upgrade above first. Use a single copy of the skill.
The following one-time setup links the installed version into your
[Codex user skills](https://learn.chatgpt.com/docs/build-skills) across projects.

```sh
mkdir -p "$HOME/.agents/skills"
ln -s "$HOME/.local/share/pi-tools/skills/pi-delegation" "$HOME/.agents/skills/"
```

If the link already exists, check its target. A link to this installation
needs no further action. Keep the entire skill directory together.
`agents/openai.yaml` disables implicit invocation.

| Installed file under `~/.local/share/pi-tools/` | Placement |
| --- | --- |
| [delegation.md](delegation.md) | Replace the old delegation section of `~/.codex/AGENTS.md` with this policy. Preserve unrelated instructions. |
| [skills/pi-delegation/](skills/pi-delegation/SKILL.md) | Use the link above, including `agents/openai.yaml`. |
| [worker.md](worker.md) | Leave in place. The launcher points writers here. |
| [godot-project.md](godot-project.md) | Optional example. Adapt the commands, limits and suites in each Godot project's own `AGENTS.md`. |

Remove any conflicting automatic delegation instructions, including in
project overrides. Keep project verification requirements independent of
the execution mode. Start a fresh Codex thread. Restart Codex if the skill
does not appear in the picker.

Codex works directly by default. To delegate, type `$`, select
`pi-delegation` and add the task in the same prompt.

```text
$pi-delegation Review src/parser.py read-only for missing error handling.
$pi-delegation Fix the parser bug in src/ and run the tests in tests/.
```

Select the skill again for each new request, including a later resume.
Mentioning Pi in prose or asking about the skill does not enable delegation.
Invoking it can send authorized context to the configured DeepSeek provider.
Specify any limits on files and actions. Normal approvals still apply.

## Dispatch a single worker

Run from the target checkout with a unique ID. Include ownership,
constraints, project rules and required verification in the brief.

```sh
pi -p --model opencode-go/deepseek-v4.1-flash --session-id fix-42 \
  'Read ~/.local/share/pi-tools/worker.md. Task ID fix-42. TASK_BRIEF'
```

For read-only work add `--no-extensions --tools read,grep,find,ls` and
omit the guide if outside permitted paths. Preserve each worker log
separately. Reuse the ID in this checkout for corrections only after
the previous process exits. Avoid `--continue`.

## Coordinate a batch with pi-task

Run from the target checkout with Pi on PATH. Give the batch a new name.
Save a plan such as `tmp/pi/plan.json`. A writer can have a `checks` list
using the [batch format](#verify-a-batch) below. Omit `task` on those
entries. The launcher validates them before dispatch and supplies the
worker's generated session ID. Review the exact commands in advance.

```json
{
  "objective": "Update the parser and its documentation",
  "decisions": ["Keep the public API stable"],
  "workers": [
    {"name": "parser", "owns": ["src", "tests"],
     "brief": "Implement the parser change with regression tests. Confirm test collection.",
     "checks": [
       {"label": "unit", "argv": ["python3", "-B", "-m", "unittest"],
        "scopes": ["src", "tests"], "suites": {"kind": "generic", "parsed": false},
        "baseline": null}
     ]},
    {"name": "docs", "owns": ["docs"], "read_only": true,
     "brief": "Identify documentation affected by the change. Return paths and proposed edits."}
  ]
}
```

```sh
pi-task start fix-42 --plan tmp/pi/plan.json
pi-task phase fix-42 supervision
pi-task status fix-42
pi-task wait fix-42
pi-task phase fix-42 acceptance
pi-task verify fix-42
pi-task report fix-42
# After inspecting the diff, collection, logs and cited sources
pi-task decide fix-42 parser accepted --reason "Reviewed the diff and unit test collection"
pi-task decide fix-42 docs accepted --reason "Checked the references against the parser API"
pi-task phase fix-42 integration
pi-task finish fix-42
pi-task report fix-42
pi-usage --task fix-42 --by-phase
```

Each worker receives a distinct session ID, also used as its pi-evidence
task ID. Plans without `checks` still support manual verification.
Ownership paths must be disjoint, project-relative and free of symlinks.
In the same checkout, `start`, `resume` and `followup` check requested writer
paths against other batches' running writers under a shared dispatch lock.
A conflict stops dispatch and names the existing task. Disjoint batches
and read-only reviews can run concurrently. This check uses declared
paths and live worker locks. It cannot enforce file access or detect
duplicate work after workers exit. Review the plan, permissions and
underlying commands before dispatch. Workers inherit the launcher's
permissions. Read-only workers use Pi's tool allowlist.

### Automatic startup checks and recovery

Before launching workers, `start`, `resume` and `followup` run one local
preflight per dispatch. It checks for an executable `pi` on PATH and
creates temporary directories or files to test Pi state, session and task
storage. Probes are removed immediately. For missing directories the
probe uses the nearest existing parent. Pi state defaults to `~/.pi/agent`.
The checks respect `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR`
and `sessionDir` in regular project or user settings files.

A failed preflight launches zero workers and records no new attempts.
Correct the reported path or permissions and retry the same command.
Preflight never elevates privileges, calls a model or tests credentials
or network connectivity. A successful check cannot guarantee startup.

Workers run detached. `wait` has no timeout and succeeds when all workers
exit zero. Review the actual work separately. After a coordinator restart,
inspect `tmp/pi/tasks/*/manifest.json` for unfinished work and run
`pi-task status NAME` from the same root before starting another batch.

Use `status`, `wait` or `report` to inspect failures and the attempt log.
Classification uses exit codes and log patterns.

| Status | Recovery |
| --- | --- |
| `startup_permission_failure` | Check Pi trust lock and session storage permissions in the launch environment. |
| `startup_failure` | Check the launcher, its interpreter and PATH. |
| `provider_failure` | Check credentials or service availability and back off before retrying. |
| `interrupted` | Confirm exit and check for partial work. A lost runner with a released lock gets exit 130. |
| `failed` | Inspect the log for other failures, including project command errors. |

After correcting the cause, inspect **all** retry targets before using
`pi-task resume NAME`. It dispatches pending workers and retries failed or
interrupted attempts with the original session IDs, preserving briefs
and logs. Never prompt the same worker independently. Local advisory locks
protect participating processes. `finish` closes the task to further dispatch.

State lives in `tmp/pi/tasks/fix-42/`. The manifest records timestamps,
phases, IDs, log paths and exits. `report` regenerates `handoff.md`
with the objective, initial and current Git status when available,
worker history and outstanding work. Record decisions, verification and
risks inside the marked editable regions. Other edits are overwritten.
Use the handoff for fresh coordinator contexts between independent rounds.

### Review a worker's result

The handoff keeps four outcomes separate. For example, `complete`,
`report=complete`, `evidence=fail`, `acceptance=pending` means Pi exited
zero and claimed success, but independent verification failed.

- **Process.** `wait` still checks process exits only. `finish` can close a
  failed task without accepting it.
- **Report.** Pi ends its response with one line as shown below. Missing,
  malformed or nonfinal reports become `unconfirmed`. The worker's labels
  are claims. Only the coordinator's frozen checks determine verification.
- **Evidence.** After all workers exit, `pi-task verify NAME` checks the
  latest archives for every declared label using the offline batch verifier.
  It never runs the commands. It saves a Markdown report and returns 0 for
  pass, 1 for failure or no declared checks, and 2 for diagnostics requiring
  review. Inspect errors separately. A generic suite needs manual collection
  review. Include source and test scopes to enable freshness checks.
- **Acceptance.** `decide` records a reason on the latest attempt. Acceptance
  requires exit 0 and a complete worker report. Writers also need declared
  checks and a current verification. For a `review` verdict, inspect the
  diagnostics and include `--ack-review` with the reason. A failed check
  cannot be overridden. Read-only workers use manual review without checks.

```text
PI_TASK_REPORT {"outcome":"complete","summary":"Fixed empty input","changed":["src/parser.py"],"labels":["unit"],"remaining":[]}
```

Use `partial` or `blocked` with a nonempty `remaining` list for unfinished
work. Keep the entire line within 8192 characters and each list within
100 nonempty single-line strings.

For corrections, keep the same session and rerun every declared check.

```sh
pi-task decide fix-42 parser changes_requested --reason "Missing empty-input case"
pi-task followup fix-42 parser --brief tmp/pi/correction.md
pi-task wait fix-42
pi-task verify fix-42
```

The bound plan lives in `tmp/pi/tasks/NAME/checks.json`. The manifest
retains its digest, each worker attempt, evidence attempts and archive
digests, and the decision history. Use matching versions of both tools.
Linked verification rejects evidence with no start time or a start before
the current dispatch. This comparison uses the local system clock. Standalone
`pi-evidence batch` still supports older archives and has no dispatch cutoff.

`status` and `wait` show the recorded snapshot. Once workers settle,
`report` rechecks current files and archives for the handoff. A changed
result makes the earlier acceptance stale. Run `verify` again and review
before accepting. Entering `phase NAME integration` rechecks the evidence
and requires current acceptance for each worker with checks. Retry if the
checkout evidence lock is busy. A retry or follow-up starts with pending
acceptance. These checks coordinate trusted local processes and cannot
authenticate a worker or stop edits after inspection.

## Record a check

Run from the project root. Choose a unique task ID and a label per
check. Use short names containing letters, digits, dots, dashes or
underscores, starting with a letter or digit. Replace example commands
with the project's own checks.

```sh
pi-evidence run fix-42 unit --require "OK" -- python3 -m unittest
pi-evidence run fix-42 lint -- npm run lint
pi-evidence verify fix-42 unit lint
```

Pass explicit expected labels to catch a check that never started.
Use the same label for retries. Verification examines the latest attempt
for each label and never reruns the command. Keep an expected failure or
negative-control run under a separate label and inspect it separately.
A successful generic command cannot establish test totals on its own.
Use meaningful completion markers, verify the collected tests and report
any gaps. Use `--log build/results.log` before `--` to require a fresh
additional log generated under the current root. Repeat `--log` or
`--require` for multiple files or literal strings.

The runner executes an argument vector with no implicit shell. Set
environment variables before the launcher. Preserve relevant build
settings in the handoff. Use a project script for complex pipelines and
propagate failures. Each attempt has its own directory under
`tmp/pi/TASK/LABEL/`. The local advisory lock covers participating
commands and snapshots from the same working directory. Unwrapped
commands, concurrent source edits, other roots and shared network
resources need separate coordination.

Inspect `evidence.json` and the cited logs when verification flags a
problem. A clean result is limited to the checks recorded. Hashes and
reparsing catch accidental corruption and inconsistent summaries. A
writer able to replace the evidence can also replace its hashes. This
is not a security boundary, proof of authorship or proof that the
latest source was tested.

Exit codes are 0 for a clean run, 1 for a failure, invalid invocation
or incomplete evidence, and 2 for a completed check with diagnostics
requiring review. Inspect the verdict and underlying command exit in
the report. The generic detector uses patterns such as WARNING:, ERROR:
and Python tracebacks. Other formats may need manual checks. The runner
buffers output and logs in memory, so use bounded, non-interactive
commands. Do not nest invocations or hold the lock across interactive
prompts.

## Prove a regression test catches a bug

For a focused bug fix, compare one named test against two implementations.
Choose a known buggy commit before dispatch. Keep the test, runner and
dependencies identical. Include them all in the scopes. Select only
implementation files for replacement. This example assumes the bug is
present at HEAD and the fix is in the working tree.

```sh
base=$(git rev-parse HEAD)
pi-evidence run fix-42 reload --profile gut \
  --scope project.godot --scope addons --scope src --scope tests --scope tools \
  --regression "$base" --implementation src/hud.gd \
  --test test_reload --failure "stale HUD value" \
  -- ./tools/run_tests_local.sh --test res://tests/test_reload.gd
pi-evidence verify fix-42 reload
```

Use a focused script that collects exactly one test. Repeat
`--implementation` for a multi-file fix. Each path must be a regular file
in the pinned commit and the current scopes. At least one must differ.
The failure literal should identify the specific incorrect behavior.

The runner copies scoped inputs, including untracked tests, into separate
temporary projects. In the first (red), it reads the selected files from
the Git commit. The second (green) uses current files. Both run the same
argv with private home, temporary and XDG directories. The runner checks
input hashes before and after, leaves the checkout and index alone, and
archives both sets of logs under one attempt. Red logs use the `red_`
prefix. Verification reparses both runs and checks the old source hashes
against the local commit. Keep that commit available.

- **GUT** requires the usual wrapper markers and a focused log with
  `* test_reload` or `test_reload`, one script and one test. Red must exit
  1 with one failing test, a `[Failed]:` line containing the literal, and
  a failure footer. Green must exit 0 and pass. Missing summaries, skips,
  unexpected diagnostics and inconsistent shard logs invalidate the pair.
- **Python unittest** uses the same options without `--profile gut`.
  Run `python3 -B -m unittest -v test_module.Case.test_method` and use
  `--test test_method`. Red must exit 1 with one named failure and the
  literal on the `AssertionError:` line. Green must report that test as
  `ok` and exit 0. Use a single-line verbose test name.

Use trusted commands with project-relative paths. These copies isolate
ordinary file writes but cannot confine arbitrary processes or external
services. The fixture skips Godot's `.godot` cache. Rebuild required
imports inside each project. Avoid scopes containing symlinks, generated
logs or unrelated private files. Paired runs do not support `--log`.
Use ordinary checks for the combined suite and historical warning review.

For `pi-task` writer checks or standalone batch expectations, include a
`regression` object alongside `argv`, `scopes`, and `baseline`. Use the
full commit ID and runner `gut` or `unittest`. For example, replace the
illustrative hash below with the selected commit.

```json
{
  "label": "reload",
  "argv": ["./tools/run_tests_local.sh", "--test", "res://tests/test_reload.gd"],
  "scopes": ["project.godot", "addons", "src", "tests", "tools"],
  "regression": {
    "base": "0123456789abcdef0123456789abcdef01234567",
    "implementation": ["src/hud.gd"],
    "runner": "gut",
    "test": "test_reload",
    "failure": "stale HUD value"
  },
  "suites": {"kind": "gut", "totals": {"tests": 1}},
  "baseline": null
}
```

The verifier rejects a green-only run or a different regression contract.
The ordinary suite fields describe green. The regression summary records
both outcomes. A historical diagnostic baseline remains an independent
comparison and cannot supply the expected failing run.

## Verify a batch

Capture the files and execution modes that matter to each check. Include
test sources, configuration and relevant untracked inputs. For example,
use the session ID supplied in the worker brief in place of `worker-42`.

```sh
CI=true pi-evidence run worker-42 unit --scope src --scope tests --env CI \
  -- python3 -B -m unittest
pi-evidence verify worker-42 unit
```

Each relative `--scope` names a file or directory in the checkout.
Fingerprints cover contents before and after the command. Verification
rechecks the current files. Changes during a run or since it ended fail
verification. Rerun affected checks after edits. Snapshots cannot detect
changes reverted between samples. Directory walks include ignored files
except Git metadata, Python bytecode, common caches and tmp/pi. Symlinks
inside directories are recorded by target without following them.
Scope roots cannot traverse symlinks. Use focused scopes to avoid build
output. `--env` records named variables only, including unset values.
**Values are saved verbatim. Keep secrets out of evidence.**

Save the expected checks in a separate file such as `tmp/pi/checks.json`.
Add an entry for every expected worker/label pair, including checks that
might never start. The example assumes `src/parser.py` exists.

```json
{
  "schema": 1,
  "checks": [
    {
      "task": "worker-42",
      "label": "unit",
      "argv": ["python3", "-B", "-m", "unittest"],
      "suites": {"kind": "generic", "parsed": false},
      "coverage": {"files": ["src/parser.py"]},
      "scopes": ["src", "tests"],
      "env": {"CI": "true"},
      "baseline": null
    }
  ]
}
```

```sh
pi-evidence batch tmp/pi/checks.json
pi-evidence batch tmp/pi/checks.json --json
```

The latest attempt must match the expected argument vector. Optional
`scopes` and `env` check recorded paths and values (null means unset).
`coverage.files` checks membership in source snapshots. It does not
measure executed lines. For parsed profiles, require exact totals with
`"suites": {"parsed": true, "totals": {"tests": 24}}` or lower bounds
with `"coverage": {"min_tests": 24, "min_scripts": 3}`.
Generic commands still need manual review of collection and totals.

Set `baseline` explicitly to null for ordinary review or to an archived
reference such as `{"task":"worker-42","label":"unit","attempt":"0001"}`.
Choose a comparable earlier run with the same argv, profile, scope paths
and recorded environment. The baseline's source may be historical.
Review normalized signatures by category, originating script, test and
message. Counts distinguish recurring, new and resolved occurrences.
Location and test extraction are heuristic. Inspect cited logs when
context is missing or the format is unfamiliar.

Batch writes a unique Markdown report under `tmp/pi/reports/`. Use
`--markdown PATH` to select a new path. Existing files are protected.
JSON includes the report path, counts, signatures and bounded context.
New occurrences, invalid evidence and expectation mismatches exit 1.
Recurring or resolved diagnostics still require review (exit 2).
Without a baseline, diagnostics remain unclassified for review.
Verification still reads archived logs into memory.

## Optional Godot wrapper profiles

Use these only with compatible trusted wrappers. They follow paths in
wrapper output to snapshot logs. Ordinary commands need no profile.
The following examples use scripts from a separate Godot project.
Supply your own wrapper paths, arguments and test names.

```sh
pi-evidence run fix-42 check --profile check -- ./tools/run_check_local.sh 12
pi-evidence run fix-42 focused --profile gut -- ./tools/run_tests_local.sh --test res://tests/unit/test_example.gd
pi-evidence run fix-42 shutdown --profile shutdown -- ./tools/run_shutdown_leak_report.sh game --fail-on-project-leaks
pi-evidence verify fix-42 check focused shutdown
```

The check and gut profiles expect EXIT: and LOG: lines. The check log
must contain a GDSCRIPT_WARNINGS count. The gut log must include GUT
summary totals and the passing marker. When it lists worker_logs: as
comma-separated paths, the helper compares the worker sums with the
parent. The shutdown profile expects the leaked instances report header
and a log: path. Review any diagnostics in context. For a different
format, use generic mode with explicit files and markers.

Within a completed `--- GDScript warnings` section, put each warning
on its own line with its source path. The closing `GDSCRIPT_WARNINGS: N`
adds only occurrences missing from the printed details. Errors and
debugger breaks remain visible even if the section is truncated.
Older archives that grouped different warnings under the first message
may fail verification when reparsed. Rerun affected checks and record
a fresh baseline before comparing them.

## Optional usage accounting

Run locally as the coordinator. Workers do not need access to your
session history. Supply just the relevant JSONL files by exact path.
Session logs may contain private messages and command output. Do not
upload them or include them in the evidence bundle.

```sh
pi-usage --codex /path/to/rollout.jsonl --pi /path/to/session.jsonl \
  --start 2026-12-17T08:27:00Z --end 2026-12-17T10:12:00Z
```

Supply one Codex rollout, and repeat --pi per worker or omit for a
direct task. Use timezone-aware timestamps. Start is inclusive, end
exclusive. Select a window containing only the intended work. The tool
uses Codex cumulative token_count events and requires a preceding
counter in the same file. It refuses missing baselines and decreasing
counters. The first delta is included in the totals and shown separately
to make potential context reloads visible. Counts may use different token
definitions. Compare similar workloads with and without delegation,
including corrections and review. These counts cannot establish money
or tokens saved without a baseline.

### Reading Pi usage

`pi.totals_basis` is `assistant`. The four token counters and any
`messages` counts cover assistant messages. When present, `other_usage`
lists standalone `usage` entries, tool results with `message.usage`,
compactions and branch summaries with `usage`. For example, 7 assistant
input tokens and 10 standalone input tokens appear as 7 in the main
counter and 10 in a separate group. A standalone-only session is valid.
Groups can overlap with a child session or another source. Avoid adding
them together without checking what the producer counted.

Each group shows its source, kind, provider, model, record count, token
totals and reported cost. Only short identifiers are shown. Missing
counters or costs make the corresponding group sum `null`. The
`total_tokens` field uses the recorded `totalTokens` directly.
`reported_cost` comes from `usage.cost.total` in the producer's units.
`cost_source` is `provider` or `catalog_estimate` for an explicit
`totalFromProvider` flag and `unknown` otherwise.

Within each file, repeated usage with the same entry ID counts once.
For tool results, the first usage-bearing result for a tool call owns
the usage. Repeats appear in `duplicates_ignored` on the original record's
interval. Conflicting counters for the same ID cause an error. Without
either ID, equal records count independently.

## Task usage and prices

```sh
pi-usage --task fix-42 --by-phase
pi-usage --task fix-42 --by-phase --prices prices.json
```

Task mode uses manifest times and worker session IDs. By default it uses
the Codex thread ID captured from CODEX_THREAD_ID. Alternatively set
`"codex": "/path/to/rollout.jsonl"` in the plan or override it with
`--codex PATH`. Lookup uses filenames under ~/.pi/agent/sessions and
~/.codex/sessions. Missing or ambiguous matches are reported. Use only
trusted manifests. An explicit path measures one rollout.

Thread lookup combines the original rollout and timestamped
`<thread_id>_<uuid>.jsonl` continuations. Each has independent counters.
A continuation created during the task starts at zero when its session
metadata confirms the thread and creation time. Earlier rollouts need a
pre-task counter. Duplicate rollout IDs remain ambiguous. Multiple files
appear in `codex.paths` with `codex.path` set to null.

For comparisons, task windows exclude planning before dispatch and work
after finish. Overlapping tasks on one thread count shared events twice
if you sum their reports. Count each event once and account separately
for Codex subagents, which have their own thread IDs.

Record boundaries explicitly with `pi-task phase NAME PHASE`. Start
records dispatch. Mark supervision, acceptance, integration and takeover
as they happen, repeating phases as needed. Usage is attributed by event
timestamp in half-open intervals. A delta spanning a boundary belongs
to the later event's phase. The first Codex delta estimates initial
context cost and may include other input. Pi usage is broken down by
worker and attempt, including retries and follow-ups. The same
`other_usage` groups appear in each applicable breakdown, including
usage outside attempts and phases.

JSON output includes elapsed seconds, totals, first and subsequent
deltas, per-worker attempts, optional phase breakdowns and diagnostics.
**Check `complete` and `diagnostics` even on exit 0.** An active task or
missing data may yield a partial report. Invalid input exits 2.

Optional example `prices.json` with illustrative rates per million tokens
in one currency follows. Supply your own rates. No defaults are assumed.
Missing rates for positive usage leave costs incomplete. Pi rates
estimate assistant usage only. With `--prices`, additional usage leaves
the combined cost `null` for the task and affected phases, marks pricing
partial and adds a diagnostic. Missing Pi sessions leave the Pi cost
`null` as well.

```json
{
  "currency": "USD",
  "codex": {"uncached_input": 2, "cached_input": 0.5, "output": 10},
  "pi": {"input": 0.25, "cache_read": 0.1, "cache_write": 0.2, "output": 1.5}
}
```
