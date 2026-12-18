---
name: pi-delegation
description: "Coordinate DeepSeek workers through Pi for an explicitly selected task, including supervision, recovery and independent verification."
---

# Pi delegation

Use only for the scope of the user's explicit skill invocation in this
prompt. This includes necessary corrections and retests for that task.
A new user request needs a fresh invocation, even to resume a batch.
Respect any parts the user reserved for Codex. Codex owns design, scope,
coordination and final acceptance. Minimize duplicate investigation.

## Prepare

- Check the checkout, applicable instructions and existing changes. Delegate
  before investigating assigned code. Keep related behavior, callers and
  retests with one owner. Parallelize disjoint work. Serialize dependencies,
  conflicting edits and checks that share resources.
- Confirm Pi and pi-tools are available. Check `pi-task --help` for `verify`
  and `decide` before using linked checks. Read the relevant section of
  `~/.local/share/pi-tools/README.md` for exact formats. If tools or access
  are missing, report the limitation. Never silently install or upgrade.
- Check authorization for external disclosure and each underlying action.
  Send only authorized inputs. Exclude secrets, private session logs and
  unrelated material. Ownership and read-only tools do not confine reads.
  Never approve a wrapper as blanket permission or bypass a denial.

## Dispatch

Work from the project root. Keep unique plans, logs and evidence private
under ignored `tmp/pi/`. Use `pi-task` for parallel, iterative or resumable
work. Follow the README's “Coordinate a batch with pi-task” example.

- Give each worker a goal, relevant findings, permitted inputs, disjoint
  owned paths, exclusions, project constraints, stop conditions and
  acceptance criteria. Include instructions the worker cannot see.
- For research without execution and all reviews set `read_only: true`.
  Omit `checks`. Put reporting requirements in the brief since reviewers
  skip `worker.md`.
  Request findings with locations, impact, uncertainty and required fixes.
- For writers declare `checks` before dispatch. Specify labels, exact argv,
  applicable profiles, source and test scopes, non-secret modes, expected
  suites, totals and explicit baselines. For reproducible fixes see “Prove
  a regression test catches a bug”. Use each generated session ID as its
  evidence ID.
- Run `pi-task start NAME --plan FILE` with a new batch name.

For a one-off direct call see “Dispatch a single worker”. Use the same
unique ID in command and brief, reference the installed worker guide when
accessible, and add `--no-extensions --tools read,grep,find,ls` for read-only
calls. Skip batch commands below and review the standalone evidence.

## Supervise and recover

Mark transitions with `pi-task phase NAME PHASE` for supervision, acceptance,
integration and Codex takeover (`takeover`). Dispatch starts automatically.
Do independent work or block on `pi-task wait NAME`. Use `pi-task status NAME`
for decisions. Confirm process ownership and a stall before interrupting.

After interruption or provider failure, confirm exit, reconcile possible
effects, back off as appropriate and inspect **all** retry targets before
`pi-task resume NAME`. Preserve checkout and session. Never use `--continue`
or prompt a session concurrently. Start fresh for unrelated work.

For long tasks run `pi-task report NAME`. Keep decisions, accepted changes,
verification and risks in the marked sections of
`tmp/pi/tasks/NAME/handoff.md`. Recover from that file and current status.

## Accept or correct

1. After workers exit, inspect reports and logs even on exit zero. For
   declared checks run `pi-task verify NAME`. Review read-only work manually.
   For standalone evidence run `pi-evidence batch CHECKS.json` against
   independent expectations or `pi-evidence verify ID LABEL ...` for simple
   checks. If unavailable, inspect unique underlying logs and flag gaps.
2. Check collection, totals, freshness, flagged excerpts and diagnostic
   origins. Compare test, message and counts with a comparable archived
   baseline. Investigate errors, breaks, assertions, warnings and leaks.
   Inspect both regression runs. Differential tests need an independent
   reference, observed counts and detection of a deliberate mismatch.
3. Review critical diffs, regressions, shared invariants, callers and failure
   paths. A complete review can still find blocking defects. Raise material
   unresolved choices with the user. Require exit zero and a complete
   worker report before `pi-task decide NAME WORKER accepted --reason TEXT`.
   Writers also need current verification. Use `--ack-review` only for
   inspected diagnostics.
4. For corrections record `changes_requested` with reasons and use
   `pi-task followup NAME WORKER --brief FILE` with specific evidence. Wait,
   require fresh worker runs for all declared checks and verify again.
   Stop and notify the user if handoffs remain unreliable or supervision
   duplicates substantial work. Preserve IDs and logs.
5. Enter integration after acceptance. Run combined checks once work settles.
   Rerun affected checks after edits and renew stale decisions. Close with
   `pi-task finish NAME` and refresh the report. For usage
   analysis inspect completeness and diagnostics from
   `pi-usage --task NAME --by-phase`. Report commands, exits, totals, failures,
   warnings, evidence paths, skipped suites and unverified criteria concisely.
