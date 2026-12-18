#!/usr/bin/env python3
"""Portable tests for the standalone pi_task helper using a fake pi."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().with_name("pi_task.py")

FAKE_PI = """\
#!{python}
import fcntl, json, os, re, signal, sys, time
from pathlib import Path

state = Path(os.environ["FAKE_PI_STATE_DIR"])
state.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
prompt = args[-1] if args else ""
sid = args[args.index("--session-id") + 1] if "--session-id" in args else ""
safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", sid)

lock = os.open(state / "counter.lock", os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(lock, fcntl.LOCK_EX)
try:
    count_path = state / ("count-" + safe_sid)
    try:
        count = int(count_path.read_text())
    except Exception:
        count = 0
    count += 1
    count_path.write_text(str(count))
    record = {{
        "argv": args, "cwd": os.getcwd(), "pid": os.getpid(), "ppid": os.getppid(),
        "session_id": sid, "call": count, "prompt": prompt, "time": time.time(),
    }}
    with open(state / "invocations.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\\n")
finally:
    fcntl.flock(lock, fcntl.LOCK_UN)
    os.close(lock)

def mode_from_prompt(default):
    match = re.search(r"fake-mode:\\s*([A-Za-z0-9_-]+)", prompt)
    return match.group(1) if match else default

mode = os.environ.get("FAKE_PI_MODE") or mode_from_prompt("success")
match = re.search(r"fake-sleep:\\s*([0-9.]+)", prompt)
delay = float(match.group(1)) if match else float(os.environ.get("FAKE_PI_SLEEP", "0.4"))
(state / ("started-" + safe_sid)).write_text(str(os.getpid()))

def finish(message, code=0, err=False):
    stream = sys.stderr if err else sys.stdout
    stream.write(message + "\\n")
    stream.flush()
    raise SystemExit(code)

if mode == "success":
    finish("fake pi success " + sid + " call " + str(count))
if mode == "report":
    finish("PI_TASK_REPORT " + json.dumps(dict(
        outcome="complete", summary="Tests passed", changed=[], labels=["unit"], remaining=[])))
if mode == "sleep":
    time.sleep(delay)
    finish("fake pi sleep done " + sid)
if mode == "barrier":
    need = int(os.environ.get("FAKE_PI_BARRIER", "2"))
    deadline = time.time() + 6
    while time.time() < deadline:
        if len(list(state.glob("started-*"))) >= need:
            break
        time.sleep(0.02)
    else:
        finish("barrier timeout", 2, err=True)
    finish("fake pi barrier done " + sid)
if mode == "permission-once" and count == 1:
    finish("Error: EPERM: operation not permitted, mkdir '/home/u/.pi/agent/trust.json.lock'", 1, err=True)
if mode == "permission-once":
    finish("startup retry success")
if mode == "project-error":
    finish("Error: EACCES: permission denied, open '/project/tests/trust.json.lock'", 1, err=True)
if mode == "provider-once":
    if count == 1:
        finish("Provider error: 503 upstream unavailable", 1, err=True)
    finish("fake pi provider retry success " + sid)
if mode == "fail":
    finish("synthetic worker failure", 3, err=True)
if mode == "hang-once":
    if count == 1:
        time.sleep(5)
    finish("fake pi hang-once done " + sid)
if mode == "signal-once":
    if count == 1:
        os.kill(os.getpid(), signal.SIGTERM)
    finish("fake pi signal-once done " + sid)
finish("unknown fake mode " + mode, 4, err=True)
"""


class PiTaskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="pi-task-test-")
        self.root = Path(self.td.name).resolve()
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        self.state = self.root / "fake-pi-state"
        self.state.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        script = self.bin / "pi"
        script.write_text(FAKE_PI.format(python=sys.executable), encoding="utf-8")
        script.chmod(0o755)
        self.env = os.environ.copy()
        self.env.pop("PI_CODING_AGENT_DIR", None)
        self.env.pop("PI_CODING_AGENT_SESSION_DIR", None)
        self.env.update({
            "HOME": str(self.home),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
            "FAKE_PI_STATE_DIR": str(self.state),
            "CODEX_THREAD_ID": "thread-test-1",
        })

    def tearDown(self) -> None:
        pids: set[int] = set()
        for record in self.invocations():
            pid = record.get("pid")
            ppid = record.get("ppid")
            if isinstance(pid, int) and pid != os.getpid():
                pids.add(pid)
            if isinstance(ppid, int) and ppid != os.getpid():
                pids.add(ppid)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.02)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.td.cleanup()

    def run_cli(
        self,
        *args: str,
        timeout: int = 15,
        env_extra: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.env.copy()
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", "-I", str(SCRIPT), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def plan(self, name: str, workers: list[dict[str, object]], **extra: object) -> Path:
        data: dict[str, object] = {"objective": "Ship feature X", "workers": workers}
        data.update(extra)
        path = self.root / f"plan-{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def brief(self, name: str, text: str) -> Path:
        path = self.root / f"brief-{name}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def manifest(self, name: str) -> dict:
        return json.loads((self.root / "tmp" / "pi" / "tasks" / name / "manifest.json").read_text())

    def invocations(self) -> list[dict]:
        path = self.state / "invocations.jsonl"
        if not path.is_file():
            return []
        records = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                records.append(json.loads(raw))
        return records

    def wait_for_invocations(self, count: int, timeout: float = 6.0) -> list[dict]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            records = self.invocations()
            if len(records) >= count:
                return records
            time.sleep(0.02)
        self.fail(f"timed out waiting for {count} fake pi invocation(s)")

    def wait_pid_gone(self, pid: int, timeout: float = 3.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.02)
        self.fail(f"process {pid} did not exit")

    def parse_ts(self, value: str) -> float:
        from datetime import datetime
        self.assertTrue(value.endswith("Z"), value)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        self.assertIsNotNone(parsed.tzinfo)
        self.assertEqual(parsed.utcoffset().total_seconds(), 0)
        return parsed.timestamp()

    def replace_region(self, text: str, name: str, body: str) -> str:
        pattern = re.compile(
            rf"(<!-- pi-task:{re.escape(name)}:begin -->\n).*?(<!-- pi-task:{re.escape(name)}:end -->)",
            re.DOTALL,
        )
        replaced, count = pattern.subn(lambda m: m.group(1) + body + "\n" + m.group(2), text)
        self.assertEqual(count, 1)
        return replaced

    def region(self, text: str, name: str) -> str:
        match = re.search(
            rf"<!-- pi-task:{re.escape(name)}:begin -->\n(.*?)<!-- pi-task:{re.escape(name)}:end -->",
            text,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        return match.group(1)

    def test_parallel_start_manifest_prompts_and_detached_execution(self) -> None:
        guide = self.home / ".local" / "share" / "pi-tools" / "worker.md"
        guide.parent.mkdir(parents=True)
        guide.write_text("SHOULD_NOT_BE_INLINED\n", encoding="utf-8")
        plan = self.plan(
            "parallel",
            [
                {"name": "alpha", "owns": ["src/a"], "brief": "fake-mode: barrier\nDo alpha work"},
                {
                    "name": "beta",
                    "owns": ["tests"],
                    "brief": "fake-mode: barrier\nDo beta work",
                    "read_only": True,
                },
            ],
            codex="rollouts/thread.jsonl",
            decisions=["Use option A"],
        )
        started = time.time()
        result = self.run_cli("start", "parallel", "--plan", str(plan))
        elapsed = time.time() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 2.0, "start should return without waiting for workers")

        waited = self.run_cli("wait", "parallel")
        self.assertEqual(waited.returncode, 0, waited.stderr + waited.stdout)
        self.assertIn("outstanding: none", waited.stdout)
        self.assertIn("worker alpha: complete", waited.stdout)
        self.assertIn("worker beta: complete", waited.stdout)

        manifest = self.manifest("parallel")
        self.assertEqual(manifest["name"], "parallel")
        self.parse_ts(manifest["started_at"])
        self.assertIsNone(manifest["ended_at"])
        self.assertEqual(manifest["codex"], "rollouts/thread.jsonl")
        self.assertEqual(manifest["codex_thread_id"], "thread-test-1")
        self.assertEqual([p["name"] for p in manifest["phases"]], ["dispatch"])
        self.parse_ts(manifest["phases"][0]["started_at"])
        session_ids = [manifest["workers"][w]["session_id"] for w in ("alpha", "beta")]
        self.assertEqual(len(set(session_ids)), 2)
        for worker in ("alpha", "beta"):
            info = manifest["workers"][worker]
            self.assertTrue(info["session_id"].startswith("pt-"))
            self.assertEqual(len(info["attempts"]), 1)
            attempt = info["attempts"][0]
            self.assertEqual(attempt["kind"], "start")
            self.parse_ts(attempt["started_at"])
            self.parse_ts(attempt["ended_at"])
            self.assertEqual(attempt["exit_code"], 0)
            self.assertTrue((self.root / attempt["log"]).is_file())
        logs = [manifest["workers"][w]["attempts"][0]["log"] for w in ("alpha", "beta")]
        self.assertEqual(len(set(logs)), 2)

        records = self.invocations()
        self.assertEqual(len(records), 2)
        by_session = {record["session_id"]: record for record in records}
        alpha = by_session[manifest["workers"]["alpha"]["session_id"]]
        beta = by_session[manifest["workers"]["beta"]["session_id"]]
        for record, writable in ((alpha, True), (beta, False)):
            argv = record["argv"]
            self.assertIn("-p", argv)
            self.assertEqual(argv[argv.index("--model") + 1], "opencode-go/deepseek-v4.1-flash")
            self.assertEqual(argv[argv.index("--session-id") + 1], record["session_id"])
            self.assertIn("--", argv)
            self.assertEqual(argv[-1], record["prompt"])
            self.assertIn(record["session_id"], record["prompt"])
            self.assertIn("Ship feature X", record["prompt"])
            self.assertIn(f"pi-evidence run {record['session_id']}", record["prompt"])
            self.assertIn("Respect ownership", record["prompt"])
            self.assertIn("## Plan decisions", record["prompt"])
            self.assertIn("Use option A", record["prompt"])
            self.assertNotIn("SHOULD_NOT_BE_INLINED", record["prompt"])
            for forbidden in (
                "--approve", "-a", "--no-approve", "--dangerously-skip-permissions",
                "--yolo", "--allow-all",
            ):
                self.assertNotIn(forbidden, argv)
            if writable:
                self.assertNotIn("--no-extensions", argv)
                self.assertNotIn("--tools", argv)
            else:
                self.assertIn("--no-extensions", argv)
                self.assertEqual(argv[argv.index("--tools") + 1], "read,grep,find,ls")
        self.assertIn("Do alpha work", alpha["prompt"])
        self.assertIn("Do beta work", beta["prompt"])
        self.assertIn(
            f"Read ~/.local/share/pi-tools/worker.md. Task ID {alpha['session_id']}.",
            alpha["prompt"],
        )
        self.assertNotIn("Read ~/.local/share/pi-tools/worker.md", beta["prompt"])

        for worker in ("alpha", "beta"):
            log_text = (self.root / manifest["workers"][worker]["attempts"][0]["log"]).read_text()
            self.assertIn("fake pi barrier done", log_text)
            self.assertIn(manifest["workers"][worker]["session_id"], log_text)

        status = self.run_cli("status", "parallel")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("task parallel: active", status.stdout)
        self.assertIn("codex_thread_id: thread-test-1", status.stdout)
        self.assertIn("workers: 2 (complete=2)", status.stdout)

    def task_cli(self, *args: str, expected: int = 0) -> str:
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, expected, (args, result.stdout, result.stderr))
        return result.stdout + result.stderr

    def start_checked(self, message: str = "ok", mode: str = "report") -> str:
        (self.root / "src").mkdir()
        (self.root / "src/example").write_text("original")
        check = {"label": "unit", "argv": ["echo", message], "scopes": ["src"],
                 "suites": {"kind": "generic", "parsed": False}, "baseline": None}
        plan = self.plan("linked", [dict(name="w", owns=["src"], brief="fake-mode: " + mode,
                                        checks=[check])])
        self.task_cli("start", "linked", "--plan", str(plan))
        plan.write_text("{}")  # Subsequent commands must use the launch snapshot.
        self.task_cli("wait", "linked")
        sid = self.manifest("linked")["workers"]["w"]["session_id"]
        checks = json.loads((self.root / "tmp/pi/tasks/linked/checks.json").read_text())
        self.assertEqual(checks, {"schema": 1, "checks": [dict(check, task=sid)]})
        self.assertIn(json.dumps([check]), self.invocations()[0]["prompt"])
        return sid

    def run_evidence(self, sid: str, message: str = "ok", expected: int = 0) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT.with_name("pi_evidence.py")), "run", sid,
             "unit", "--scope", "src", "--", "echo", message],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)

    def decide(self, expected: int = 0, *extra: str) -> str:
        return self.task_cli("decide", "linked", "w", "accepted", "--reason", "Reviewed output",
                             *extra, expected=expected)

    def test_frozen_checks_invalid_before_dispatch(self) -> None:
        check = dict(label="unit", argv=["echo", "ok"], baseline=None)
        for checks in ([], [dict(check, task="other")], [check, check], [dict(check, argv=None)],
                       [dict(label="unit", argv=["echo"])], [dict(check, scopes=["../outside"])]):
            plan = self.plan("bad", [dict(name="w", owns=["x"], brief="test", checks=checks)])
            self.task_cli("start", "bad", "--plan", str(plan), expected=2)
            self.assertFalse((self.root / "tmp/pi/tasks/bad").exists())
        self.assertEqual(self.invocations(), [])

    def test_claim_without_evidence_then_wrong_command(self) -> None:
        sid = self.start_checked()
        self.assertIn("report=complete evidence=unchecked acceptance=pending", self.task_cli("status", "linked"))
        self.task_cli("verify", "linked", expected=1)
        self.assertIn("evidence=fail", self.task_cli("wait", "linked"))
        self.run_evidence(sid, "different")
        self.assertIn("argv mismatch", self.task_cli("verify", "linked", expected=1))
        self.decide(1)
        self.task_cli("decide", "linked", "w", "changes_requested", "--reason", "Wrong command")
        self.assertIn("acceptance=changes_requested", self.task_cli("report", "linked"))
        self.task_cli("phase", "linked", "integration", expected=1)
        self.task_cli("finish", "linked")  # Closing a failed task is still allowed.

    def test_missing_handoff_does_not_hide_clean_evidence(self) -> None:
        sid = self.start_checked(mode="success")
        self.run_evidence(sid)
        self.task_cli("verify", "linked")
        self.assertIn("report=unconfirmed evidence=pass acceptance=pending", self.task_cli("status", "linked"))
        self.assertIn("complete worker report", self.decide(1))

    def test_followup_cannot_inherit_acceptance_or_reuse_checks(self) -> None:
        sid = self.start_checked()
        self.run_evidence(sid)
        self.task_cli("verify", "linked")
        self.decide()
        self.decide()
        brief = self.brief("correction", "fake-mode: report")
        self.task_cli("followup", "linked", "w", "--brief", str(brief))
        self.assertIn("evidence=unchecked acceptance=pending", self.task_cli("wait", "linked"))
        self.assertIn("predates", self.task_cli("verify", "linked", expected=1))
        self.decide(1)
        self.run_evidence(sid)
        self.task_cli("verify", "linked")
        self.decide()
        history = self.manifest("linked")["workers"]["w"]["attempts"]
        self.assertEqual([len(a["decisions"]) for a in history], [1, 1])
        self.assertEqual([a["verification"]["checks"][0]["attempt"] for a in history], ["0001", "0002"])
        self.assertNotEqual(history[0]["verification"]["digest"], history[1]["verification"]["digest"])

    def test_live_recheck_prevents_stale_acceptance(self) -> None:
        sid = self.start_checked()
        self.run_evidence(sid)
        self.task_cli("verify", "linked")
        self.decide()
        self.run_evidence(sid)
        self.assertIn("evidence=pass acceptance=stale", self.task_cli("report", "linked"))
        self.decide(1)
        self.task_cli("verify", "linked")
        self.decide()
        self.task_cli("phase", "linked", "integration")
        (self.root / "src/example").write_text("changed")
        self.assertIn("evidence=fail acceptance=stale", self.task_cli("report", "linked"))
        self.task_cli("phase", "linked", "integration", expected=1)
        self.assertIn("stale source", self.task_cli("verify", "linked", expected=1))
        self.decide(1)
        (self.root / "tmp/pi/tasks/linked/checks.json").write_text("{}")
        self.assertIn("frozen checks", self.task_cli("verify", "linked", expected=1))

    def test_review_requires_acknowledgement(self) -> None:
        warning = "WARNING: inspect this"
        sid = self.start_checked(warning)
        self.run_evidence(sid, warning, expected=2)
        self.assertIn("status: REVIEW", self.task_cli("verify", "linked", expected=2))
        self.assertIn("--ack-review", self.decide(1))
        self.decide(0, "--ack-review")
        self.assertIn("evidence=review acceptance=accepted", self.task_cli("report", "linked"))

    def test_godot_claims_checked_against_wrapper_logs(self) -> None:
        from test_pi_evidence import totals_block
        (self.root / "src").mkdir()
        (self.root / "wrapper.py").write_text(
            "from pathlib import Path\n"
            "print(Path('report.txt').read_text())\n"
            "print('EXIT: 0')\n"
            "print('LOG: result.log')\n"
        )
        profiles = ("gut", "check", "shutdown")
        argv = [sys.executable, "wrapper.py"]
        checks = [dict(label=p, argv=argv, scopes=["src"], suites={"kind": p, "parsed": p == "gut"},
                       baseline="reference/check/0001" if p == "check" else None) for p in profiles]
        plan = self.plan("linked", [dict(name="w", owns=["src"], brief="fake-mode: report", checks=checks)])

        def record(task: str, profile: str, altered: bool, expected: int) -> None:
            report, log = "", "engine output\n"
            if profile == "gut":
                log = totals_block(1, 2, 2) + "worker_logs: shard.log\n"
                (self.root / "shard.log").write_text(totals_block(1, 1 if altered else 2, 2))
            if profile == "check":
                origin = "b" if altered else "a"
                log = ("--- GDScript warnings ---\n"
                       f"res://src/{origin}.gd:9 same warning\nGDSCRIPT_WARNINGS: 1\n")
            if profile == "shutdown" and not altered:
                report = "=== Leaked instances (by class) ==="
            (self.root / "report.txt").write_text(report)
            (self.root / "result.log").write_text(log)
            output = subprocess.run(
                [sys.executable, "-I", str(SCRIPT.with_name("pi_evidence.py")), "run", task, profile,
                 "--profile", profile, "--scope", "src", "--", *argv],
                cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(output.returncode, expected, output.stdout + output.stderr)

        record("reference", "check", False, 2)
        self.task_cli("start", "linked", "--plan", str(plan))
        self.task_cli("wait", "linked")
        sid = self.manifest("linked")["workers"]["w"]["session_id"]
        for profile in profiles:
            record(sid, profile, True, 2 if profile == "check" else 1)
        output = self.task_cli("verify", "linked", expected=1)
        for detail in ("3 fail", "worker totals sum", "new=1 resolved=1", "shutdown report header missing"):
            self.assertIn(detail, output)
        self.assertIn("report=complete evidence=fail", self.task_cli("report", "linked"))
        self.decide(1, "--ack-review")
        for profile in profiles:
            record(sid, profile, False, 2 if profile == "check" else 0)
        self.assertIn("2 pass, 1 review, 0 fail", self.task_cli("verify", "linked", expected=2))
        self.decide(0, "--ack-review")

    def test_same_label_isolated_by_worker_and_checkout_lock(self) -> None:
        (self.root / "src").mkdir()
        check = dict(labels=["unit"], argv=["echo", "ok"], scopes=["src"], baseline=None)
        plan = self.plan("linked", [dict(name=name, owns=[name], brief="fake-mode: report", checks=[check])
                                    for name in ("w", "second")])
        self.task_cli("start", "linked", "--plan", str(plan))
        self.task_cli("wait", "linked")
        workers = self.manifest("linked")["workers"]
        self.run_evidence(workers["w"]["session_id"])
        with (self.root / "tmp/pi/.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("busy", self.task_cli("verify", "linked", expected=1))
        self.assertIn("2 total, 1 pass, 0 review, 1 fail", self.task_cli("verify", "linked", expected=1))
        self.decide()
        self.assertIn("second", self.task_cli("phase", "linked", "integration", expected=1))
        self.run_evidence(workers["second"]["session_id"])
        self.task_cli("verify", "linked")
        self.task_cli("decide", "linked", "second", "accepted", "--reason", "Reviewed second log")
        self.task_cli("phase", "linked", "integration")
        log = self.root / "tmp/pi" / workers["second"]["session_id"] / "unit/0001/command.log"
        log.write_text("altered archive")
        self.assertIn("evidence=fail acceptance=stale", self.task_cli("report", "linked"))
        handoff = (self.root / "tmp/pi/tasks/linked/handoff.md").read_text()
        self.assertIn("sha256 mismatch", handoff)
        self.assertIn("Reviewed second log", handoff)

    def test_read_only_acceptance_and_invalid_claims(self) -> None:
        import pi_task
        marker = "PI_TASK_REPORT "
        report = dict(outcome="partial", summary="one finding", changed=[], labels=[], remaining=["check"])
        self.assertEqual(pi_task._parse_worker_report("log\n" + marker + json.dumps(report)), report)
        for raw in [json.dumps(dict(report, outcome="complete")), json.dumps(dict(report, remaining=[])),
                    json.dumps(dict(report, summary="multiple\nlines")), json.dumps(report) + "\nmore",
                    json.dumps(report)[:-1] + ',"summary":"duplicate"}', "[" * 2000, "bad", "x" * 9000]:
            self.assertEqual(pi_task._parse_worker_report(marker + raw)["outcome"], "unconfirmed")
        plan = self.plan("read", [dict(name="r", read_only=True, owns=["docs"], brief="fake-mode: report")])
        self.task_cli("start", "read", "--plan", str(plan))
        self.task_cli("wait", "read")
        self.task_cli("verify", "read", expected=1)
        self.task_cli("decide", "read", "r", "accepted", "--reason", "Checked cited lines")
        self.assertIn("evidence=not_declared acceptance=accepted", self.task_cli("report", "read"))

    def test_plan_validation_rejects_bad_plans(self) -> None:
        cases = [
            (
                "overlap-exact",
                [
                    {"name": "a", "owns": ["src"], "brief": "one"},
                    {"name": "b", "owns": ["src"], "brief": "two"},
                ],
            ),
            (
                "overlap-nested",
                [
                    {"name": "a", "owns": ["src"], "brief": "one"},
                    {"name": "b", "owns": ["src/file.py"], "brief": "two"},
                ],
            ),
            (
                "overlap-root",
                [
                    {"name": "a", "owns": ["."], "brief": "one"},
                    {"name": "b", "owns": ["src/a"], "brief": "two"},
                ],
            ),
            (
                "duplicate",
                [
                    {"name": "a", "owns": ["src"], "brief": "one"},
                    {"name": "a", "owns": ["tests"], "brief": "two"},
                ],
            ),
            ("absolute", [{"name": "a", "owns": ["/tmp/x"], "brief": "one"}]),
            ("escape", [{"name": "a", "owns": ["../x"], "brief": "one"}]),
            ("bad-readonly", [{"name": "a", "owns": ["src"], "brief": "one", "read_only": "yes"}]),
            ("empty-workers", []),
        ]
        for name, workers in cases:
            with self.subTest(name=name):
                plan = self.plan(name, workers)
                result = self.run_cli("start", name, "--plan", str(plan))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stderr)
                self.assertFalse((self.root / "tmp" / "pi" / "tasks" / name).exists())
        bad = self.root / "bad-objective.json"
        bad.write_text(json.dumps({"objective": "", "workers": [{"name": "a", "owns": ["x"], "brief": "b"}]}))
        self.assertNotEqual(self.run_cli("start", "badobj", "--plan", str(bad)).returncode, 0)
        self.assertNotEqual(self.run_cli("status", "missing").returncode, 0)

        good = self.plan("dup-start", [{"name": "a", "owns": ["src"], "brief": "fake-mode: success"}])
        self.assertEqual(self.run_cli("start", "dup-start", "--plan", str(good)).returncode, 0)
        self.assertEqual(self.run_cli("wait", "dup-start").returncode, 0)
        again = self.run_cli("start", "dup-start", "--plan", str(good))
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)

    def test_concurrent_starts_serialize_writer_checks(self) -> None:
        plan = self.plan("race", [{"name": "a", "owns": ["src"], "brief": "fake-mode: barrier"}])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda name: self.run_cli("start", name, "--plan", str(plan)),
                                    ["left", "right"]))
        self.assertEqual(sorted(r.returncode for r in results), [0, 1])
        self.wait_for_invocations(1)
        self.assertEqual(len(self.invocations()), 1)
        (self.state / "started-release").touch()
        self.task_cli("wait", "left" if results[0].returncode == 0 else "right")

    def test_cross_batch_writer_conflict(self) -> None:
        first = self.plan("first", [{"name": "one", "owns": ["src"],
                                    "brief": "fake-mode: sleep\nfake-sleep: 1.5"}])
        second = self.plan("second", [{"name": "two", "owns": ["src/file"],
                                      "brief": "fake-mode: success"}])
        retry = self.plan("retry", [{"name": "r", "owns": ["src"], "brief": "fake-mode: provider-once"}])
        self.task_cli("start", "retry", "--plan", str(retry))
        self.task_cli("wait", "retry", expected=1)
        self.task_cli("start", "first", "--plan", str(first))
        brief = self.brief("retry", "fake-mode: success")
        for command in [("resume", "retry"), ("followup", "retry", "r", "--brief", str(brief))]:
            self.assertIn("pi-task status first", self.run_cli(*command).stderr)
        conflict = self.run_cli("start", "second", "--plan", str(second))
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("pi-task status first", conflict.stderr)
        self.assertFalse((self.root / "tmp/pi/tasks/second").exists())
        for name, path, review in [("other", "src2", False), ("review", "src", True)]:
            plan = self.plan(name, [{"name": "w", "owns": [path], "read_only": review,
                                     "brief": "fake-mode: success"}])
            self.task_cli("start", name, "--plan", str(plan))
        self.task_cli("wait", "first")
        self.task_cli("start", "second", "--plan", str(second))
        self.task_cli("wait", "second")

    def test_followup_lock_unique_logs_and_stable_session_id(self) -> None:
        sleep_plan = self.plan(
            "locks",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: sleep\nfake-sleep: 0.7\nInitial work"}],
            decisions=["Keep it stable"],
        )
        started = time.time()
        result = self.run_cli("start", "locks", "--plan", str(sleep_plan))
        elapsed = time.time() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 0.6, "start must detach and return promptly")
        self.wait_for_invocations(1)

        busy_brief = self.brief("busy", "fake-mode: success\nShould not overlap")
        busy = self.run_cli("followup", "locks", "w", "--brief", str(busy_brief))
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn("busy", busy.stderr + busy.stdout)
        self.assertEqual(len(self.manifest("locks")["workers"]["w"]["attempts"]), 1)

        waited = self.run_cli("wait", "locks")
        self.assertEqual(waited.returncode, 0, waited.stderr + waited.stdout)
        sid = self.manifest("locks")["workers"]["w"]["session_id"]

        follow_brief = self.brief("follow1", "fake-mode: success\nCorrection one")
        follow = self.run_cli("followup", "locks", "w", "--brief", str(follow_brief))
        self.assertEqual(follow.returncode, 0, follow.stderr)
        self.assertEqual(self.run_cli("wait", "locks").returncode, 0)
        first_records = self.invocations()
        self.assertEqual(len(first_records), 2)
        self.assertIn("Correction one", first_records[-1]["prompt"])
        self.assertIn(sid, first_records[-1]["prompt"])
        self.assertIn("Keep it stable", first_records[-1]["prompt"])
        self.assertIn(f"pi-evidence run {sid}", first_records[-1]["prompt"])
        self.assertNotIn("Read ~/.local/share/pi-tools/worker.md", first_records[-1]["prompt"])
        self.assertNotIn("Installed guide", first_records[-1]["prompt"])

        slow_brief = self.brief("follow2", "fake-mode: sleep\nfake-sleep: 0.5\nCorrection two")
        background_env = self.env.copy()
        background = subprocess.Popen(
            [sys.executable, "-B", "-I", str(SCRIPT), "followup", "locks", "w", "--brief", str(slow_brief)],
            cwd=self.root,
            env=background_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.wait_for_invocations(3)
        race_brief = self.brief("follow3", "fake-mode: success\nMust be rejected")
        race = self.run_cli("followup", "locks", "w", "--brief", str(race_brief))
        self.assertNotEqual(race.returncode, 0)
        self.assertIn("busy", race.stderr + race.stdout)
        out, err = background.communicate(timeout=5)
        self.assertEqual(background.returncode, 0, err)
        self.assertEqual(self.run_cli("wait", "locks").returncode, 0)

        manifest = self.manifest("locks")
        info = manifest["workers"]["w"]
        self.assertEqual(info["session_id"], sid)
        self.assertEqual([a["kind"] for a in info["attempts"]], ["start", "followup", "followup"])
        logs = [a["log"] for a in info["attempts"]]
        self.assertEqual(len(set(logs)), 3)
        for log in logs:
            self.assertTrue((self.root / log).is_file())
        self.assertTrue(all(a["exit_code"] == 0 for a in info["attempts"]))
        self.assertEqual(
            len(list((self.root / "tmp" / "pi" / "tasks" / "locks" / "briefs").glob("*.md"))), 3
        )
        self.assertIn("Correction two", self.invocations()[-1]["prompt"])

        unknown = self.run_cli("followup", "locks", "nobody", "--brief", str(race_brief))
        self.assertNotEqual(unknown.returncode, 0)

    def test_provider_failure_interruption_and_resume(self) -> None:
        plan = self.plan(
            "recover",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: provider-once\nRetry me"}],
        )
        self.assertEqual(self.run_cli("start", "recover", "--plan", str(plan)).returncode, 0)
        failed = self.run_cli("wait", "recover")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("worker w: provider_failure", failed.stdout)
        self.assertIn("outstanding: w (provider_failure)", failed.stdout)
        manifest = self.manifest("recover")
        attempt = manifest["workers"]["w"]["attempts"][0]
        self.assertEqual(attempt["exit_code"], 1)
        self.parse_ts(attempt["ended_at"])
        self.assertIn("Provider error", (self.root / attempt["log"]).read_text())
        sid = manifest["workers"]["w"]["session_id"]

        resumed = self.run_cli("resume", "recover")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("kind=retry", resumed.stdout)
        self.assertEqual(self.run_cli("wait", "recover").returncode, 0)
        manifest = self.manifest("recover")
        attempts = manifest["workers"]["w"]["attempts"]
        self.assertEqual([a["kind"] for a in attempts], ["start", "retry"])
        self.assertEqual(manifest["workers"]["w"]["session_id"], sid)
        self.assertEqual(len({a["log"] for a in attempts}), 2)
        self.assertEqual([a["exit_code"] for a in attempts], [1, 0])
        self.assertIn("provider retry success", (self.root / attempts[1]["log"]).read_text())
        self.assertEqual(len(self.invocations()), 2)
        self.assertEqual(self.invocations()[1]["session_id"], sid)
        self.assertIn("Retry me", self.invocations()[1]["prompt"])
        nothing = self.run_cli("resume", "recover")
        self.assertEqual(nothing.returncode, 0)
        self.assertIn("nothing to resume", nothing.stdout)

        signal_plan = self.plan(
            "interrupted",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: signal-once\nRetry signal"}],
        )
        self.assertEqual(self.run_cli("start", "interrupted", "--plan", str(signal_plan)).returncode, 0)
        interrupted = self.run_cli("wait", "interrupted")
        self.assertEqual(interrupted.returncode, 1)
        self.assertIn("worker w: interrupted", interrupted.stdout)
        manifest = self.manifest("interrupted")
        self.assertEqual(manifest["workers"]["w"]["attempts"][0]["exit_code"], 143)
        self.assertEqual(self.run_cli("resume", "interrupted").returncode, 0)
        self.assertEqual(self.run_cli("wait", "interrupted").returncode, 0)
        manifest = self.manifest("interrupted")
        self.assertEqual(
            [a["kind"] for a in manifest["workers"]["w"]["attempts"]], ["start", "retry"]
        )

        missing_plan = self.plan(
            "missing-pi",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: success\nMissing pi"}],
        )
        missing_start = self.run_cli(
            "start", "missing-pi", "--plan", str(missing_plan),
            env_extra={"PATH": str(self.root / "emptybin")},
        )
        self.assertEqual(missing_start.returncode, 1, missing_start.stderr)
        self.assertIn("preflight", missing_start.stderr)
        self.assertIn("PATH", missing_start.stderr)
        self.assertFalse((self.root / "tmp/pi/tasks/missing-pi").exists())

    def test_preflight_permission_denied_before_dispatch(self) -> None:
        import pi_task

        plan = self.plan("denied", [dict(name="w", owns=["src"], brief="fake-mode: success")])
        tasks = pi_task._tasks_dir(self.root, create=True)
        agent = self.home / ".pi/agent"
        agent.mkdir(parents=True)
        sessions = agent / "sessions"
        sessions.mkdir()
        mkdir = os.mkdir
        for blocked in (agent, sessions, tasks):
            def deny_probe(path, *args, **kwargs):
                if Path(path).parent == blocked:
                    raise PermissionError(1, "Operation not permitted")
                return mkdir(path, *args, **kwargs)

            with self.subTest(blocked=blocked), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch("os.mkdir", side_effect=deny_probe), mock.patch.object(pi_task, "_schedule") as launch:
                with self.assertRaisesRegex(pi_task.TaskError, "Operation not permitted"):
                    pi_task._cmd_start(self.root, "denied", str(plan))
                launch.assert_not_called()
                self.assertFalse((tasks / "denied").exists())
                self.assertFalse(list(self.root.rglob(".pi-task-probe-*")))

    def test_preflight_blocks_batch_and_cleans_probes(self) -> None:
        plan = self.plan("batch", [dict(name=n, owns=[n], brief="fake-mode: success")
                                   for n in ("one", "two")])
        agent = self.home / ".pi/agent"
        agent.mkdir(parents=True)
        blocked = self.root / "file"
        blocked.touch()
        for key, label in [("PI_CODING_AGENT_DIR", "state"),
                           ("PI_CODING_AGENT_SESSION_DIR", "session")]:
            result = self.run_cli("start", "batch", "--plan", str(plan),
                                  env_extra={key: str(blocked)})
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(label, result.stderr)
            self.assertIn("0 workers launched", result.stderr)
        (self.root / ".pi").mkdir()
        (self.root / ".pi/settings.json").write_text('{"sessionDir":"file"}')
        self.assertIn("session", self.task_cli("start", "batch", "--plan", str(plan), expected=1))
        self.assertFalse((self.root / "tmp/pi/tasks/batch").exists())
        self.assertEqual(self.invocations(), [])
        self.assertEqual(list(agent.iterdir()), [])
        self.env["PI_CODING_AGENT_SESSION_DIR"] = str(self.root / "missing/sessions")
        self.task_cli("start", "batch", "--plan", str(plan))
        self.task_cli("wait", "batch")
        self.assertFalse((self.root / "missing").exists())

    def test_startup_permission_recovery_and_preflight_preserve_attempts(self) -> None:
        plan = self.plan("startup", [dict(name="w", owns=["src"], brief="fake-mode: permission-once")])
        self.task_cli("start", "startup", "--plan", str(plan))
        for cmd in ("wait", "status", "report"):
            output = self.task_cli(cmd, "startup", expected=int(cmd == "wait"))
            self.assertIn("startup_permission_failure", output)
            self.assertIn("resume", output)
        before = self.manifest("startup")
        brief = self.brief("again", "fake-mode: success")
        for args in [("resume", "startup"), ("followup", "startup", "w", "--brief", str(brief))]:
            result = self.run_cli(*args, env_extra={"PI_CODING_AGENT_DIR": str(brief)})
            self.assertIn("preflight", result.stderr)
            self.assertEqual(self.manifest("startup"), before)
        self.task_cli("resume", "startup")
        self.task_cli("wait", "startup")
        self.assertEqual(len(self.invocations()), 2)
        self.assertEqual(len({r["session_id"] for r in self.invocations()}), 1)

    def test_project_permission_error_is_not_startup_failure(self) -> None:
        plan = self.plan("project", [dict(name="w", owns=["src"], brief="fake-mode: project-error")])
        self.task_cli("start", "project", "--plan", str(plan))
        self.assertIn("worker w: failed", self.task_cli("wait", "project", expected=1))

    def test_unlaunchable_pi_after_preflight(self) -> None:
        plan = self.plan("broken", [dict(name="w", owns=["src"], brief="fake-mode: success")])
        executable = self.bin / "pi"
        fallback = self.root / "fallback"
        fallback.mkdir()
        shutil.copy2(executable, fallback / "pi")
        self.env["PATH"] = os.pathsep.join([str(self.bin), str(fallback)])
        original = executable.read_text()
        executable.write_text("#!/missing-interpreter-for-pi-task-test\n")
        self.task_cli("start", "broken", "--plan", str(plan))
        self.assertIn("startup_failure", self.task_cli("wait", "broken", expected=1))
        self.assertEqual(self.invocations(), [])
        executable.write_text(original)
        self.task_cli("resume", "broken")
        self.task_cli("wait", "broken")

    def test_killed_runner_and_stale_interruption_detection(self) -> None:
        plan = self.plan(
            "stale",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: hang-once\nHang once"}],
        )
        self.assertEqual(self.run_cli("start", "stale", "--plan", str(plan)).returncode, 0)
        records = self.wait_for_invocations(1)
        runner_pid = records[0]["ppid"]
        pi_pid = records[0]["pid"]
        sid = records[0]["session_id"]
        self.assertNotEqual(runner_pid, pi_pid)

        os.kill(runner_pid, signal.SIGKILL)
        self.wait_pid_gone(runner_pid)

        # The fake pi still holds the inherited worker lock, so the attempt stays running.
        still_running = self.run_cli("status", "stale")
        self.assertEqual(still_running.returncode, 0, still_running.stderr)
        self.assertIn("worker w: running", still_running.stdout)
        self.assertIsNone(self.manifest("stale")["workers"]["w"]["attempts"][0]["ended_at"])

        os.kill(pi_pid, signal.SIGTERM)
        self.wait_pid_gone(pi_pid)
        repaired = self.run_cli("status", "stale")
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertIn("worker w: interrupted", repaired.stdout)
        manifest = self.manifest("stale")
        attempt = manifest["workers"]["w"]["attempts"][0]
        self.assertEqual(attempt["exit_code"], 130)
        self.parse_ts(attempt["ended_at"])
        log_text = (self.root / attempt["log"]).read_text()
        self.assertIn("runner not active; marked interrupted", log_text)

        resumed = self.run_cli("resume", "stale")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(self.run_cli("wait", "stale").returncode, 0)
        manifest = self.manifest("stale")
        attempts = manifest["workers"]["w"]["attempts"]
        self.assertEqual([a["kind"] for a in attempts], ["start", "retry"])
        self.assertEqual(manifest["workers"]["w"]["session_id"], sid)
        self.assertEqual([a["exit_code"] for a in attempts], [130, 0])
        self.assertIn("hang-once done", (self.root / attempts[1]["log"]).read_text())

    def test_phase_report_finish_and_preserved_notes(self) -> None:
        plan = self.plan(
            "handoff",
            [{"name": "w", "owns": ["src/a"], "brief": "fake-mode: success\nDo the work", "read_only": False}],
            codex="rollout.jsonl",
            decisions=["Approve plan A", "Keep API stable"],
        )
        self.assertEqual(self.run_cli("start", "handoff", "--plan", str(plan)).returncode, 0)
        self.assertEqual(self.run_cli("wait", "handoff").returncode, 0)
        manifest = self.manifest("handoff")
        sid = manifest["workers"]["w"]["session_id"]
        log = manifest["workers"]["w"]["attempts"][0]["log"]

        report = self.run_cli("report", "handoff")
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("handoff: tmp/pi/tasks/handoff/handoff.md", report.stdout)
        handoff = self.root / "tmp" / "pi" / "tasks" / "handoff" / "handoff.md"
        text = handoff.read_text()
        for expected in (
            "# Task handoff", "## Objective", "Ship feature X", "## User decisions",
            "- Approve plan A", "## Checkout changes", "## Workers and IDs", sid,
            "## Verification", log, "## Risks", "## Evidence",
            "tmp/pi/tasks/handoff/manifest.json", "## Notes", "rollout.jsonl",
        ):
            self.assertIn(expected, text)
        self.assertEqual(self.region(text, "notes").strip(), "")

        text = self.replace_region(text, "notes", "Manual note: keep this  \nsecond line")
        text = self.replace_region(text, "user-decisions", "- Approve plan A\n- Manual decision")
        text = self.replace_region(text, "checkout-changes", "- touched src/a")
        handoff.write_text(text)
        again = self.run_cli("report", "handoff")
        self.assertEqual(again.returncode, 0, again.stderr)
        preserved = handoff.read_text()
        self.assertIn("Manual note: keep this  \nsecond line", self.region(preserved, "notes"))
        self.assertIn("Manual decision", self.region(preserved, "user-decisions"))
        self.assertIn("touched src/a", self.region(preserved, "checkout-changes"))

        self.assertEqual(self.run_cli("phase", "handoff", "supervision").returncode, 0)
        self.assertEqual(self.run_cli("phase", "handoff", "acceptance").returncode, 0)
        unchanged = self.run_cli("phase", "handoff", "acceptance")
        self.assertEqual(unchanged.returncode, 0)
        invalid = self.run_cli("phase", "handoff", "bogus")
        self.assertNotEqual(invalid.returncode, 0)
        manifest = self.manifest("handoff")
        self.assertEqual(
            [item["name"] for item in manifest["phases"]],
            ["dispatch", "supervision", "acceptance"],
        )
        times = [self.parse_ts(item["started_at"]) for item in manifest["phases"]]
        self.assertEqual(times, sorted(times))

        finished = self.run_cli("finish", "handoff")
        self.assertEqual(finished.returncode, 0, finished.stderr)
        manifest = self.manifest("handoff")
        while_ended = manifest["ended_at"]
        self.assertIsNotNone(while_ended)
        self.parse_ts(while_ended)
        self.assertIn("started_at:", finished.stdout)
        self.assertIn("ended_at:", finished.stdout)
        self.assertNotEqual(self.run_cli("finish", "handoff").returncode, 0)
        self.assertNotEqual(self.run_cli("phase", "handoff", "integration").returncode, 0)
        after_finish = self.brief("after", "Should not start")
        self.assertNotEqual(
            self.run_cli("followup", "handoff", "w", "--brief", str(after_finish)).returncode, 0
        )
        self.assertNotEqual(self.run_cli("resume", "handoff").returncode, 0)
        final_report = self.run_cli("report", "handoff")
        self.assertEqual(final_report.returncode, 0)
        self.assertIn("task handoff: finished", final_report.stdout)
        self.assertIn(
            "Manual note: keep this", self.region(handoff.read_text(), "notes")
        )
        self.assertEqual(self.manifest("handoff")["ended_at"], while_ended)

    def test_symlink_aliases_and_escapes_rejected(self) -> None:
        real = self.root / "realdir"
        real.mkdir()
        os.symlink(real, self.root / "aliasdir")
        alias_plan = self.plan(
            "symlink-alias",
            [
                {"name": "a", "owns": ["realdir"], "brief": "one"},
                {"name": "b", "owns": ["aliasdir"], "brief": "two"},
            ],
        )
        alias = self.run_cli("start", "symlink-alias", "--plan", str(alias_plan))
        self.assertNotEqual(alias.returncode, 0)
        self.assertIn("symlink", alias.stderr)
        self.assertFalse((self.root / "tmp" / "pi" / "tasks" / "symlink-alias").exists())

        outside = tempfile.TemporaryDirectory(prefix="pi-task-outside-")
        self.addCleanup(outside.cleanup)
        os.symlink(Path(outside.name), self.root / "escape-link")
        escape_plan = self.plan(
            "symlink-escape",
            [{"name": "a", "owns": ["escape-link"], "brief": "one"}],
        )
        escape = self.run_cli("start", "symlink-escape", "--plan", str(escape_plan))
        self.assertNotEqual(escape.returncode, 0)
        self.assertIn("symlink", escape.stderr)
        self.assertFalse((self.root / "tmp" / "pi" / "tasks" / "symlink-escape").exists())

        nested_plan = self.plan(
            "symlink-nested",
            [{"name": "a", "owns": ["aliasdir/child"], "brief": "one"}],
        )
        nested = self.run_cli("start", "symlink-nested", "--plan", str(nested_plan))
        self.assertNotEqual(nested.returncode, 0)
        self.assertIn("symlink", nested.stderr)

    def test_case_collision_rejected_on_case_insensitive_volume(self) -> None:
        import pi_task

        direct_plan = self.plan(
            "case-direct",
            [
                {"name": "a", "owns": ["Src"], "brief": "one"},
                {"name": "b", "owns": ["src"], "brief": "two"},
            ],
        )
        with mock.patch.object(pi_task, "_case_insensitive_volume", return_value=True):
            with self.assertRaises(pi_task.TaskError) as ctx:
                pi_task._load_plan(self.root, str(direct_plan))
        self.assertIn("case-insensitive", str(ctx.exception))

        nested_plan = self.plan(
            "case-nested",
            [
                {"name": "a", "owns": ["Src"], "brief": "one"},
                {"name": "b", "owns": ["src/sub"], "brief": "two"},
            ],
        )
        with mock.patch.object(pi_task, "_case_insensitive_volume", return_value=True):
            with self.assertRaises(pi_task.TaskError):
                pi_task._load_plan(self.root, str(nested_plan))

        probe = self.root / "CaseProbeAbC"
        probe.write_text("x", encoding="utf-8")
        try:
            insensitive = (self.root / "CASEPROBEABC").exists()
        finally:
            probe.unlink()
        if insensitive:
            e2e_plan = self.plan(
                "case-e2e",
                [
                    {"name": "a", "owns": ["MixedCase"], "brief": "one"},
                    {"name": "b", "owns": ["mixedcase"], "brief": "two"},
                ],
            )
            result = self.run_cli("start", "case-e2e", "--plan", str(e2e_plan))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("case-insensitive", result.stderr)

    def test_private_run_rejects_bad_lock_and_stale_attempt(self) -> None:
        plan = self.plan(
            "private",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: provider-once\nRetry me"}],
        )
        self.assertEqual(self.run_cli("start", "private", "--plan", str(plan)).returncode, 0)
        self.assertEqual(self.run_cli("wait", "private").returncode, 1)
        task_dir = self.root / "tmp" / "pi" / "tasks" / "private"
        manifest_before = self.manifest("private")
        attempt = manifest_before["workers"]["w"]["attempts"][0]
        self.assertEqual(attempt["exit_code"], 1)
        log_path = self.root / attempt["log"]
        log_before = log_path.read_bytes()
        invocations_before = len(self.invocations())

        def invoke(fd: int, pass_fds: tuple[int, ...] = ()) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", "-I", str(SCRIPT), "__run", "private", "w", "1", str(fd)],
                cwd=self.root,
                env=self.env,
                capture_output=True,
                text=True,
                timeout=10,
                pass_fds=pass_fds,
            )

        missing = invoke(987)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("lock FD", missing.stderr)

        other = self.root / "other.lock"
        other.write_text("", encoding="utf-8")
        fd_other = os.open(other, os.O_RDWR)
        fcntl.flock(fd_other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            wrong = invoke(fd_other, pass_fds=(fd_other,))
        finally:
            fcntl.flock(fd_other, fcntl.LOCK_UN)
            os.close(fd_other)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("does not match", wrong.stderr)

        lock_path = task_dir / ".locks" / "w.lock"
        fd_lock = os.open(lock_path, os.O_RDWR)
        fcntl.flock(fd_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            stale = invoke(fd_lock, pass_fds=(fd_lock,))
        finally:
            fcntl.flock(fd_lock, fcntl.LOCK_UN)
            os.close(fd_lock)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("stale attempt", stale.stderr)

        self.assertEqual(self.manifest("private"), manifest_before)
        self.assertEqual(log_path.read_bytes(), log_before)
        self.assertEqual(len(self.invocations()), invocations_before)

    def test_initial_git_status_preserved_in_handoff(self) -> None:
        git = shutil.which("git")
        if git is None:
            self.skipTest("git not available")
        init = subprocess.run(
            [git, "init", "-q"], cwd=self.root, capture_output=True, text=True, check=False
        )
        if init.returncode != 0:
            self.skipTest("git init unavailable")
        (self.root / ".gitignore").write_text(
            "fakebin/\nfake-pi-state/\nhome/\ntmp/\nbrief-*\nplan-*\n", encoding="utf-8"
        )
        (self.root / "base.txt").write_text("base\n", encoding="utf-8")
        plan = self.plan(
            "gitstate",
            [{"name": "w", "owns": ["src"], "brief": "fake-mode: success"}],
        )
        self.assertEqual(self.run_cli("start", "gitstate", "--plan", str(plan)).returncode, 0)
        self.assertEqual(self.run_cli("wait", "gitstate").returncode, 0)
        task_dir = self.root / "tmp" / "pi" / "tasks" / "gitstate"
        initial_file = task_dir / "initial-git-status.json"
        self.assertTrue(initial_file.is_file())
        initial = json.loads(initial_file.read_text(encoding="utf-8"))
        self.assertTrue(initial["available"])
        self.assertIn("base.txt", initial["status"])
        self.assertIn("captured_at", initial)

        (self.root / "base.txt").unlink()
        (self.root / "later.txt").write_text("later\n", encoding="utf-8")
        self.assertEqual(self.run_cli("report", "gitstate").returncode, 0)
        handoff = task_dir / "handoff.md"
        text = handoff.read_text(encoding="utf-8")
        self.assertIn("### Initial checkout status (captured at start)", text)
        self.assertIn("### Current checkout status (observed at report time)", text)
        initial_section = text.split("### Initial checkout status (captured at start)", 1)[1].split(
            "### Current checkout status", 1
        )[0]
        current_section = text.split("### Current checkout status (observed at report time)", 1)[1].split(
            "### Change notes", 1
        )[0]
        self.assertIn("base.txt", initial_section)
        self.assertNotIn("later.txt", initial_section)
        self.assertIn("later.txt", current_section)
        self.assertNotIn("base.txt", current_section)

        (self.root / "later.txt").unlink()
        self.assertEqual(self.run_cli("report", "gitstate").returncode, 0)
        updated = handoff.read_text(encoding="utf-8")
        initial_again = updated.split(
            "### Initial checkout status (captured at start)", 1
        )[1].split("### Current checkout status", 1)[0]
        current_again = updated.split(
            "### Current checkout status (observed at report time)", 1
        )[1].split("### Change notes", 1)[0]
        self.assertIn("base.txt", initial_again)
        self.assertNotIn("later.txt", current_again)
        self.assertEqual(
            json.loads(initial_file.read_text(encoding="utf-8"))["status"],
            initial["status"],
        )


if __name__ == "__main__":
    unittest.main()
