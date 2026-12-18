# External agent delegation

Use DeepSeek through Pi for substantial investigation, implementation,
testing and debugging. Handle small obvious changes directly. Retain
responsibility for correctness and ask the user about material ambiguities.

- Check checkout, instructions and existing changes first. Delegate before
  investigating. Give each worker a clear goal, ownership, constraints
  and required checks. Parallelize disjoint work and serialize conflicts.
- Use pi-task from the project root for batches. See
  ~/.local/share/pi-tools/README.md for plans and direct dispatch.
  Review permissions for each action. Never grant blanket approval.
- Keep one owner through debugging. Wait for completion. Confirm exit
  before retrying transient failures after backoff. Use the same session
  for corrections and a fresh one for unrelated work.
- Independently verify expected labels, commands, coverage, source and
  diagnostics with pi-evidence. Inspect flagged lines and relevant diffs.
  For linked tasks, declare writer checks in the plan before dispatch.
  After wait, run `pi-task verify NAME`, inspect the report and record
  `pi-task decide NAME WORKER accepted|changes_requested --reason TEXT`.
  Recheck after every follow-up. Process completion alone proves no claim.
  Require an independent reference and deliberate mismatch for differential
  tests. For reproducible fixes, pin a buggy commit, implementation files,
  focused test and expected assertion in a regression check. Inspect both
  runs. Rerun affected checks and run combined checks once work settles.
  Report commands, exits, totals, warnings, gaps and evidence paths.
- Return incomplete work with specific evidence. Stop and notify the
  user if handoffs remain unreliable or require substantial duplicate work.
- Keep a compact handoff with objective, user decisions, checkout and
  existing changes, worker IDs, accepted decisions, verification, risks
  and evidence. Prefer fresh coordinator context between independent
  rounds when supported. Preserve worker sessions for corrections.
