## Godot verification

<!-- Example only. Adapt the commands, limits and suite names to this
     checkout before merging this section into the project AGENTS.md. -->

Run from the project root. Preserve existing edits and generated resources.
Serialize commands that share import state, test output or a writable
user data directory. Use the project's configured parallelism limit.

| Change | Required check | Expected result |
| --- | --- | --- |
| GDScript | `./tools/run_check_local.sh 12` | Clean exit and no new script errors or warnings |
| Behavior | `./tools/run_tests_local.sh --test res://tests/unit/test_example.gd` | The targeted GUT cases are collected and pass |
| Shared code | `./tools/run_tests_local.sh` | All affected suites run and match the expected collection |
| Scene or resource lifetime | `./tools/run_shutdown_leak_report.sh game --fail-on-project-leaks` | No new project leaks |

For fixes, demonstrate the relevant failure before the change and a pass
afterwards where reproducible. Check underlying logs for debugger breaks,
assertions, warnings and leaks even on zero exit. Compare known diagnostics
against a comparable saved baseline by script, test, message and count.
Report actual totals, skipped suites, unexplained changes and log paths.
