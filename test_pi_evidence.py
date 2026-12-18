#!/usr/bin/env python3
"""Portable tests for the standalone pi_evidence helper."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("pi_evidence.py")

WRAPPER_BODY = """\
import sys
from pathlib import Path
log = Path({log_rel!r})
log.parent.mkdir(parents=True, exist_ok=True)
log.write_text({log_text!r}, encoding="utf-8")
if {report_text!r}:
    sys.stdout.write({report_text!r})
if {emit_exit}:
    print(f"EXIT:{{{exit_marker}}}")
if {emit_log}:
    print(f"{marker_word}:{{log.resolve()}}")
sys.exit({exit_code})
"""


def totals_block(
    scripts: int,
    tests: int,
    asserts: int,
    *,
    passing: int | None = None,
    failing: int = 0,
    risky: int = 0,
    marker: str | None = "---- All tests passed! ----",
) -> str:
    if passing is None:
        passing = tests - failing - risky
    lines = [
        "Engine v-test",
        "= Run Summary",
        "Totals",
        "------",
        f"Scripts               {scripts}",
        f"Tests                 {tests}",
        f"Passing Tests         {passing}",
    ]
    if failing:
        lines.append(f"Failing Tests         {failing}")
    if risky:
        lines.append(f"Risky/Pending         {risky}")
    lines.append(f"Asserts               {asserts}")
    lines.append("Time                  1.000s")
    if marker is not None:
        lines.extend(["", "", marker])
    return "\n".join(lines) + "\n"


class EvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="pi-evidence-test-")
        self.tmp = Path(self.td.name).resolve()

    def tearDown(self) -> None:
        self.td.cleanup()

    def write(self, name: str, source: str) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def run_cli(self, *args: str, timeout: int = 30,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=self.tmp,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )

    def profile_wrapper(
        self,
        *,
        log_rel: str,
        log_text: str,
        exit_code: int = 0,
        exit_marker: int | None = None,
        emit_exit: bool = True,
        emit_log: bool = True,
        marker_word: str = "LOG",
        report_text: str = "",
    ) -> list[str]:
        marker = exit_code if exit_marker is None else exit_marker
        source = WRAPPER_BODY.format(
            log_rel=log_rel,
            log_text=log_text,
            report_text=report_text,
            emit_exit=emit_exit,
            exit_marker=marker,
            emit_log=emit_log,
            marker_word=marker_word,
            exit_code=exit_code,
        )
        self.write("wrapper.py", source)
        return [sys.executable, "wrapper.py"]

    def attempt(self, task: str = "task", label: str = "label", number: int = 1) -> Path:
        return self.tmp / "tmp" / "pi" / task / label / f"{number:04d}"

    def evidence(self, task: str = "task", label: str = "label", number: int = 1) -> dict:
        return json.loads((self.attempt(task, label, number) / "evidence.json").read_text(encoding="utf-8"))

    def regression_fixture(self) -> str:
        def git(*args: str) -> str:
            return subprocess.check_output(["git", "-c", "user.name=fixture", "-c", "user.email=a@example.org",
                                            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
                                            *args], cwd=self.tmp, text=True).strip()
        git("init", "-q")
        self.write("app.py", "value = 1\n")
        git("add", "app.py")
        git("commit", "-qm", "old")
        self.write("app.py", "value = 2\n")
        self.write("test_app.py", """\
            import unittest
            from pathlib import Path
            import app
            class Case(unittest.TestCase):
                def test_value(self):
                    self.assertFalse(Path("generated").exists())
                    Path("generated").touch()
                    self.assertEqual(app.value, 2, "stale value")
        """)
        return git("rev-parse", "HEAD")

    def regression_args(self, base: str, failure: str = "stale value") -> list[str]:
        return ["run", "task", "label", "--regression", base, "--implementation", "app.py",
                "--scope", "app.py", "--scope", "test_app.py", "--test", "test_value",
                "--failure", failure, "--", sys.executable, "-B", "-m", "unittest", "-v", "test_app"]

    def test_real_regression_isolated_and_pinned(self) -> None:
        base = self.regression_fixture()
        index = (self.tmp / ".git/index").read_bytes()
        args = self.regression_args(base)
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("red exit=1 (1/1 failed), green (0/1 failed)", result.stdout)
        self.assertEqual((self.tmp / ".git/index").read_bytes(), index)
        self.assertEqual((self.tmp / "app.py").read_text(), "value = 2\n")
        self.assertFalse((self.tmp / "generated").exists())
        self.assertEqual(self.run_cli("verify", "task", "label").returncode, 0)
        red = self.attempt() / "red_command.log"
        self.assertIn("AssertionError: 1 != 2", red.read_text())
        self.assertIn("OK", (self.attempt() / "command.log").read_text())
        check = dict(task="task", label="label", scopes=["app.py", "test_app.py"], baseline=None,
                     argv=args[args.index("--") + 1:], suites={"kind": "unittest", "totals": {"tests": 1}},
                     regression=dict(runner="unittest", implementation=["app.py"], base=base,
                                     test="test_value", failure="stale value"))
        def batch() -> subprocess.CompletedProcess[str]:
            self.write("checks.json", json.dumps({"schema": 1, "checks": [check]}))
            return self.run_cli("batch", "checks.json")
        self.assertEqual(batch().returncode, 0)
        check["regression"]["failure"] = "other"
        self.assertIn("regression specification mismatch", batch().stdout)
        evidence = self.evidence()
        path = self.attempt() / "evidence.json"
        path.write_text(json.dumps(dict(evidence, red_sources={"app.py": "0" * 64})))
        self.assertIn("differ from pinned Git base", self.run_cli("verify", "task", "label").stdout)
        # Even with matching log hashes, the verifier must reparse the assertion.
        red.write_text(red.read_text().replace("stale value", "other"))
        evidence["manifest"][red.name] = hashlib.sha256(red.read_bytes()).hexdigest()
        evidence["logs"][-1]["sha256"] = evidence["manifest"][red.name]
        path.write_text(json.dumps(evidence))
        verify = self.run_cli("verify", "task", "label")
        self.assertEqual(verify.returncode, 1)
        self.assertIn("expected the named unittest assertion", verify.stdout)

    def test_regression_false_positives(self) -> None:
        base = self.regression_fixture()
        args = self.regression_args(base)
        for test_body in ("pass", "import nonexistent_dependency", "self.skipTest('no')",
                          "self.assertEqual(app.value, 2, 'other')", "self.fail('stale value')"):
            self.write("test_app.py", "import unittest, app\nclass T(unittest.TestCase):\n"
                       f"    def test_value(self): {test_body}\n")
            result = self.run_cli(*args)
            self.assertEqual(result.returncode, 1, (test_body, result.stdout, result.stderr))
            self.assertIn("FAIL", result.stdout)
        self.write("test_app.py", "import unittest\n")
        self.assertIn("expected one verbose unittest", self.run_cli(*args).stdout)
        self.write("app.py", "value = 1\n")
        self.assertIn("unchanged from base", self.run_cli(*args).stderr)
        self.assertEqual(self.run_cli("verify", "task", "label").returncode, 1)

    def test_regression_refuses_unsafe_inputs(self) -> None:
        base = self.regression_fixture()
        args = self.regression_args(base)
        for option, value in (("--implementation", "../escape"), ("--implementation", "outside.py"),
                              ("--regression", "HEAD"), ("--failure", "")):
            bad = list(args)
            bad[bad.index(option) + 1] = value
            self.assertEqual(self.run_cli(*bad).returncode, 1)
        (self.tmp / "link").symlink_to(self.tmp / "app.py")
        self.assertIn("unsafe regression input", self.run_cli(*args[:3], "--scope", ".", *args[3:]).stderr)
        self.write("test_app.py", "from pathlib import Path\nPath('app.py').write_text('changed')\n")
        self.assertIn("fixture input changed", self.run_cli(*args).stderr)
        self.assertEqual((self.tmp / "app.py").read_text(), "value = 2\n")

    def test_gut_regression_rejects_wrong_cause_and_inconsistent_shards(self) -> None:
        base = self.regression_fixture()
        red = "* test_value\n[Failed]: stale value\n" + totals_block(1, 1, 1, failing=1,
                                                                    marker="---- 1 tests failed ----")
        green = "* test_value\n" + totals_block(1, 1, 1)
        args = self.regression_args(base)
        args = args[:args.index("--")] + ["--profile", "gut", "--", sys.executable, "test_app.py"]
        def pair(before: str, after: str, shard: str | None = None) -> subprocess.CompletedProcess[str]:
            self.write("test_app.py", f"""\
                from pathlib import Path
                import app
                old = app.value == 1
                code = int(old)
                log = {before!r} if old else {after!r}
                Path("out.log").write_text(log + "worker_logs: shard.log\\n")
                Path("shard.log").write_text(({shard!r} or log) if old else log)
                print("EXIT:", code)
                print("LOG:", Path("out.log").resolve())
                raise SystemExit(code)
            """)
            return self.run_cli(*args)
        valid = pair(red, green)
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)
        self.assertEqual(self.run_cli("verify", "task", "label").returncode, 0)
        self.assertFalse((self.tmp / "out.log").exists())
        for before, after, shard in (
            (red.replace("test_value", "test_other"), green, None),
            (red.replace("stale value", "unrelated"), green, None),
            ("SCRIPT ERROR: Parse Error: bad\n" + red, green, None),
            (red, green.replace("test_value", "test_other"), None),
            (red, green + green, None),
            (red, green, green),
            (red, "* test_value\n" + totals_block(1, 0, 0), None),
        ):
            result = pair(before, after, shard)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertEqual(self.run_cli("verify", "task", "label").returncode, 1)

    def test_generic_clean_verify_newest_and_no_suite_claim(self) -> None:
        cmd = [sys.executable, "-c", "print('hello')"]
        result = self.run_cli("run", "task", "label", "--", *cmd)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS", result.stdout)
        self.assertIn("summary: generic (no parsed suite totals)", result.stdout)
        self.assertNotIn("totals:", result.stdout)
        self.assertIn("diagnostics: none", result.stdout)
        evidence = self.evidence()
        self.assertEqual(evidence["command"], cmd)
        self.assertEqual(evidence["exit"], 0)
        self.assertIsNone(evidence["totals"])
        self.assertEqual(evidence["summary"], {"kind": "generic", "parsed": False})
        self.assertIn("command.log", evidence["manifest"])
        self.assertEqual(
            hashlib.sha256((self.attempt() / "command.log").read_bytes()).hexdigest(),
            evidence["manifest"]["command.log"],
        )
        first_bytes = (self.attempt() / "evidence.json").read_bytes()
        verify = self.run_cli("verify", "task", "label")
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)
        again = self.run_cli("run", "task", "label", "--", *cmd)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertTrue((self.attempt(number=2) / "evidence.json").is_file())
        self.assertEqual(first_bytes, (self.attempt() / "evidence.json").read_bytes())
        newest = self.run_cli("verify", "task", "label")
        self.assertEqual(newest.returncode, 0, newest.stdout)
        self.assertIn("0002", newest.stdout)
        all_labels = self.run_cli("verify", "task")
        self.assertEqual(all_labels.returncode, 0, all_labels.stdout)

        # Generic output containing a GUT-looking summary still reports generic.
        mixed = self.run_cli(
            "run",
            "mixed",
            "label",
            "--",
            sys.executable,
            "-c",
            f"print({totals_block(1, 3, 10)!r})",
        )
        self.assertEqual(mixed.returncode, 0, mixed.stderr)
        self.assertIn("summary: generic (no parsed suite totals)", mixed.stdout)
        self.assertNotIn("totals:", mixed.stdout)
        mixed_evidence = self.evidence("mixed")
        self.assertIsNone(mixed_evidence["totals"])
        self.assertFalse(mixed_evidence["summary"]["parsed"])

    def test_generic_failure_review_and_untrusted_markers_ignored(self) -> None:
        failed = self.run_cli(
            "run", "fail", "label", "--", sys.executable, "-c", "import sys; sys.exit(3)"
        )
        self.assertEqual(failed.returncode, 1, failed.stdout)
        self.assertIn("FAIL", failed.stdout)
        self.assertEqual(self.run_cli("verify", "fail", "label").returncode, 1)

        diagnostic = (
            "ERROR: expected error\n"
            "  at: f (src/file.gd:12)\n"
            "WARNING: careful\n"
            "  at: f (src/w.gd:3)\n"
            "SCRIPT ERROR: Assertion failed\n"
            "  at: f (src/z.gd:9)\n"
            "Debugger Break, Reason: parse error\n"
            "*Frame 0 - src/frame.gd:44 in function\n"
            "Leaked instance: Node:1 - Reference count: 1\n"
        )
        review = self.run_cli(
            "run",
            "review",
            "label",
            "--",
            sys.executable,
            "-c",
            f"print({diagnostic!r})",
        )
        self.assertEqual(review.returncode, 2, review.stdout + review.stderr)
        for token in (
            "REVIEW",
            "error=1",
            "warning=1",
            "script_error=1",
            "assertion=1",
            "debugger_break=1",
            "leak=1",
            "src/file.gd:12",
            "src/w.gd:3",
            "src/z.gd:9",
            "src/frame.gd:44",
        ):
            self.assertIn(token, review.stdout)
        self.assertEqual(self.run_cli("verify", "review", "label").returncode, 2)

        ignored = self.run_cli(
            "run",
            "markers",
            "label",
            "--",
            sys.executable,
            "-c",
            "print('LOG: /etc/passwd'); print('log: /etc/passwd'); print('worker_logs: /etc/passwd')",
        )
        self.assertEqual(ignored.returncode, 0, ignored.stdout + ignored.stderr)
        markers = self.evidence("markers")
        self.assertEqual(list(markers["manifest"]), ["command.log"])
        self.assertEqual([entry["kind"] for entry in markers["logs"]], ["command"])
        self.assertEqual(self.run_cli("verify", "markers", "label").returncode, 0)

    def test_generic_explicit_log_freshness_and_require(self) -> None:
        create = self.write("create.py", "from pathlib import Path\nPath('out.log').write_text('DONE\\n', encoding='utf-8')\n")
        result = self.run_cli(
            "run",
            "logged",
            "label",
            "--log",
            "out.log",
            "--require",
            "DONE",
            "--",
            sys.executable,
            str(create.relative_to(self.tmp)),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = self.evidence("logged")
        self.assertIn("log_000.log", evidence["manifest"])
        explicit = [entry for entry in evidence["logs"] if entry["kind"] == "explicit"]
        self.assertEqual(len(explicit), 1)
        self.assertEqual(explicit[0]["source"], "out.log")
        self.assertEqual(self.run_cli("verify", "logged", "label").returncode, 0)

        # New or updated is required: an untouched pre-existing log fails.
        self.write("stale.log", "old\n")
        stale = self.run_cli(
            "run", "stale", "label", "--log", "stale.log", "--", sys.executable, "-c", "pass"
        )
        self.assertEqual(stale.returncode, 1, stale.stdout)
        self.assertIn("not new or updated", stale.stdout)
        self.assertEqual(self.run_cli("verify", "stale", "label").returncode, 1)

        update = self.write("update.py", "from pathlib import Path\nPath('upd.log').write_text('new\\n', encoding='utf-8')\n")
        self.write("upd.log", "old\n")
        updated = self.run_cli(
            "run", "updated", "label", "--log", "upd.log", "--", sys.executable, str(update.relative_to(self.tmp))
        )
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)

        missing = self.run_cli(
            "run", "reqmiss", "label", "--require", "NEEDLE", "--", sys.executable, "-c", "print('other')"
        )
        self.assertEqual(missing.returncode, 1, missing.stdout)
        self.assertIn("required text not found: NEEDLE", missing.stdout)
        self.assertEqual(self.run_cli("verify", "reqmiss", "label").returncode, 1)
        found = self.run_cli(
            "run", "reqok", "label", "--require", "NEEDLE", "--", sys.executable, "-c", "print('NEEDLE')"
        )
        self.assertEqual(found.returncode, 0, found.stdout)

        outside_dir = Path(tempfile.mkdtemp(prefix="pi-evidence-outside-"))
        self.addCleanup(shutil.rmtree, outside_dir, True)
        outside = outside_dir / "outside.log"
        outside.write_text("outside\n", encoding="utf-8")
        escape = self.run_cli(
            "run", "escape", "label", "--log", str(outside), "--", sys.executable, "-c", "pass"
        )
        self.assertEqual(escape.returncode, 1)
        link = self.tmp / "link.log"
        link.symlink_to(outside)
        linked = self.run_cli(
            "run", "linked", "label", "--log", "link.log", "--", sys.executable, "-c", "pass"
        )
        self.assertEqual(linked.returncode, 1)
        self.assertFalse(any(self.attempt("escape").glob("**/*")) if self.attempt("escape").exists() else False)

    def test_profiles_check_and_shutdown(self) -> None:
        clean = self.profile_wrapper(log_rel="tmp/check.log", log_text="GDSCRIPT_WARNINGS: 0\n")
        check = self.run_cli("run", "check", "label", "--profile", "check", "--", *clean)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("summary: check (no parsed suite totals)", check.stdout)
        evidence = self.evidence("check")
        self.assertIsNone(evidence["totals"])
        self.assertEqual([entry["kind"] for entry in evidence["logs"]], ["command", "profile"])
        self.assertEqual(self.run_cli("verify", "check", "label").returncode, 0)

        noisy = self.profile_wrapper(
            log_rel="tmp/noisy.log",
            log_text="ERROR: boom\n  at: f (src/a.gd:4)\nGDSCRIPT_WARNINGS: 0\n",
        )
        review = self.run_cli("run", "check_noisy", "label", "--profile", "check", "--", *noisy)
        self.assertEqual(review.returncode, 2, review.stdout)
        self.assertIn("error=1", review.stdout)
        self.assertIn("src/a.gd:4", review.stdout)

        no_marker = self.profile_wrapper(log_rel="tmp/nomark.log", log_text="Engine only\n")
        self.assertEqual(
            self.run_cli("run", "check_nomarker", "label", "--profile", "check", "--", *no_marker).returncode,
            1,
        )
        bad_exit = self.profile_wrapper(
            log_rel="tmp/badexit.log", log_text="GDSCRIPT_WARNINGS: 0\n", exit_marker=2
        )
        self.assertEqual(
            self.run_cli("run", "check_badexit", "label", "--profile", "check", "--", *bad_exit).returncode,
            1,
        )

        shutdown_clean = self.profile_wrapper(
            log_rel="tmp/shut.log",
            log_text="Engine output\n",
            marker_word="log",
            report_text="=== Leaked instances (by class) ===\n",
        )
        shut = self.run_cli("run", "shut", "label", "--profile", "shutdown", "--", *shutdown_clean)
        self.assertEqual(shut.returncode, 0, shut.stdout + shut.stderr)
        self.assertEqual(self.run_cli("verify", "shut", "label").returncode, 0)

        leaky = self.profile_wrapper(
            log_rel="tmp/leak.log",
            log_text="Leaked instance: Node:1\nERROR: 2 RID allocations of type 'X' were leaked at exit.\n",
            marker_word="log",
            report_text="=== Leaked instances (by class) ===\n",
        )
        leak_review = self.run_cli("run", "shut_leak", "label", "--profile", "shutdown", "--", *leaky)
        self.assertEqual(leak_review.returncode, 2, leak_review.stdout)
        self.assertIn("leak=2", leak_review.stdout)

        no_report = self.profile_wrapper(
            log_rel="tmp/noreport.log",
            log_text="Engine output\n",
            marker_word="log",
            report_text="",
        )
        self.assertEqual(
            self.run_cli("run", "shut_header", "label", "--profile", "shutdown", "--", *no_report).returncode,
            1,
        )
        self.assertEqual(self.run_cli("verify", "shut_header", "label").returncode, 1)

    def test_profile_gut_single_and_workers(self) -> None:
        clean = self.profile_wrapper(log_rel="tmp/gut.log", log_text=totals_block(1, 5, 20))
        result = self.run_cli("run", "gut", "label", "--profile", "gut", "--", *clean)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("summary: gut (parsed totals)", result.stdout)
        self.assertIn("tests=5", result.stdout)
        evidence = self.evidence("gut")
        self.assertEqual(evidence["totals"]["tests"], 5)
        self.assertEqual(evidence["summary"], {"kind": "gut", "parsed": True})
        self.assertEqual(evidence["worker_totals"], [])
        self.assertEqual(self.run_cli("verify", "gut", "label").returncode, 0)

        for label, log_text, exit_code in (
            ("zero", totals_block(1, 0, 0), 0),
            ("nomarker", totals_block(1, 2, 4, marker=None), 0),
            ("failing", totals_block(1, 2, 4, failing=1), 0),
            ("nonzero", totals_block(1, 2, 4), 3),
        ):
            wrapper = self.profile_wrapper(
                log_rel=f"tmp/{label}.log", log_text=log_text, exit_code=exit_code
            )
            run = self.run_cli("run", f"gut_{label}", "label", "--profile", "gut", "--", *wrapper)
            self.assertEqual(run.returncode, 1, (label, run.stdout))
            self.assertEqual(self.run_cli("verify", f"gut_{label}", "label").returncode, 1)

        w0 = self.tmp / "tmp" / "w0.log"
        w1 = self.tmp / "tmp" / "w1.log"
        w0.parent.mkdir(parents=True, exist_ok=True)
        w0.write_text(totals_block(1, 3, 10), encoding="utf-8")
        w1.write_text(totals_block(1, 4, 20), encoding="utf-8")
        combined = totals_block(2, 7, 30) + f"worker_logs: {w0}, {w1}\n"
        wrapper = self.profile_wrapper(log_rel="tmp/workers_main.log", log_text=combined)
        workers = self.run_cli("run", "workers", "label", "--profile", "gut", "--", *wrapper)
        self.assertEqual(workers.returncode, 0, workers.stdout + workers.stderr)
        worker_evidence = self.evidence("workers")
        self.assertEqual(len(worker_evidence["worker_totals"]), 2)
        self.assertIn("worker_000.log", worker_evidence["manifest"])
        self.assertIn("worker_001.log", worker_evidence["manifest"])
        self.assertEqual(self.run_cli("verify", "workers", "label").returncode, 0)
        (self.attempt("workers") / "worker_001.log").write_text(totals_block(1, 4, 99), encoding="utf-8")
        corrupt = self.run_cli("verify", "workers", "label")
        self.assertEqual(corrupt.returncode, 1, corrupt.stdout)
        self.assertIn("sha256 mismatch: worker_001.log", corrupt.stdout)

        mismatched = totals_block(1, 4, 10) + f"worker_logs: {w0}\n"
        wrapper = self.profile_wrapper(log_rel="tmp/sum.log", log_text=mismatched)
        sum_result = self.run_cli("run", "sum", "label", "--profile", "gut", "--", *wrapper)
        self.assertEqual(sum_result.returncode, 1, sum_result.stdout)
        self.assertIn("worker totals sum does not match combined totals", sum_result.stdout)
        self.assertEqual(self.run_cli("verify", "sum", "label").returncode, 1)

        missing = totals_block(1, 3, 10) + f"worker_logs: {self.tmp / 'tmp' / 'missing_worker.log'}\n"
        wrapper = self.profile_wrapper(log_rel="tmp/missing_main.log", log_text=missing)
        missing_result = self.run_cli("run", "workermissing", "label", "--profile", "gut", "--", *wrapper)
        self.assertEqual(missing_result.returncode, 1, missing_result.stdout)
        self.assertEqual(self.run_cli("verify", "workermissing", "label").returncode, 1)

        bad_worker = self.tmp / "tmp" / "bad.log"
        bad_worker.write_text(totals_block(1, 3, 10, marker=None), encoding="utf-8")
        bad_main = totals_block(1, 3, 10) + f"worker_logs: {bad_worker}\n"
        wrapper = self.profile_wrapper(log_rel="tmp/badmain.log", log_text=bad_main)
        bad_result = self.run_cli("run", "workerbad", "label", "--profile", "gut", "--", *wrapper)
        self.assertEqual(bad_result.returncode, 1, bad_result.stdout)
        self.assertIn("worker 0 GUT success marker missing", bad_result.stdout)

    def test_corruption_truncation_and_failed_newest_no_fallback(self) -> None:
        cmd = [sys.executable, "-c", "print('ok')"]
        self.assertEqual(self.run_cli("run", "c", "label", "--", *cmd).returncode, 0)
        self.assertEqual(self.run_cli("run", "c", "label", "--", *cmd).returncode, 0)
        attempt = self.attempt("c", number=2)
        evidence_path = attempt / "evidence.json"
        original_evidence = evidence_path.read_bytes()
        original_command = (attempt / "command.log").read_bytes()

        (attempt / "command.log").write_bytes(original_command + b"tamper\n")
        verify = self.run_cli("verify", "c", "label")
        self.assertEqual(verify.returncode, 1, verify.stdout)
        self.assertIn("sha256 mismatch: command.log", verify.stdout)
        (attempt / "command.log").write_bytes(original_command)
        evidence_path.write_bytes(original_evidence)

        tampered = json.loads(original_evidence.decode("utf-8"))
        tampered["totals"] = {"tests": 5}
        evidence_path.write_text(json.dumps(tampered), encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        tampered = json.loads(original_evidence.decode("utf-8"))
        tampered["exit"] = 1
        evidence_path.write_text(json.dumps(tampered), encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        tampered = json.loads(original_evidence.decode("utf-8"))
        tampered["manifest"]["command.log"] = "0" * 64
        evidence_path.write_text(json.dumps(tampered), encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        evidence_path.write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        evidence_path.write_bytes(original_evidence)

        (attempt / "extra.txt").write_text("unexpected", encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        (attempt / "extra.txt").unlink()
        (attempt / "command.log").unlink()
        (attempt / "command.log").symlink_to(self.tmp / "tmp" / "w0.log")
        self.assertEqual(self.run_cli("verify", "c", "label").returncode, 1)
        (attempt / "command.log").unlink()
        (attempt / "command.log").write_bytes(original_command)

        # Newest missing evidence must not fall back to older 0001 pass.
        evidence_path.unlink()
        fallback = self.run_cli("verify", "c", "label")
        self.assertEqual(fallback.returncode, 1, fallback.stdout)
        self.assertIn("0002", fallback.stdout)

        # Failed newest attempt must not fall back either.
        self.assertEqual(self.run_cli("run", "nf", "label", "--", *cmd).returncode, 0)
        self.assertEqual(
            self.run_cli("run", "nf", "label", "--", sys.executable, "-c", "raise SystemExit(1)").returncode, 1
        )
        self.assertEqual(self.run_cli("verify", "nf", "label").returncode, 1)

    def test_lock_serialization_argv_and_no_shell(self) -> None:
        lock_script = self.write(
            "lock_cmd.py",
            """\
            import fcntl
            import os
            import sys
            import time
            from pathlib import Path

            tmp = Path.cwd() / "tmp"
            locked = False
            try:
                fd = os.open(tmp / "pi" / ".lock", os.O_RDWR)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    locked = True
                finally:
                    os.close(fd)
            except OSError:
                locked = False
            with (tmp / "probe.txt").open("a", encoding="utf-8") as fh:
                fh.write(("locked" if locked else "unlocked") + "\\n")
            tag = sys.argv[1]
            with (tmp / "serial.txt").open("a", encoding="utf-8") as fh:
                fh.write(f"START {tag}\\n")
            time.sleep(0.4)
            with (tmp / "serial.txt").open("a", encoding="utf-8") as fh:
                fh.write(f"END {tag}\\n")
            """,
        )
        procs = []
        for task, label, tag in (("lock_a", "label", "A"), ("lock_b", "label2", "B")):
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        str(SCRIPT),
                        "run",
                        task,
                        label,
                        "--",
                        sys.executable,
                        str(lock_script.relative_to(self.tmp)),
                        tag,
                    ],
                    cwd=self.tmp,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        results = [proc.communicate(timeout=30) for proc in procs]
        for proc, (_stdout, stderr) in zip(procs, results):
            self.assertEqual(proc.returncode, 0, stderr)
        lines = (self.tmp / "tmp" / "serial.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertTrue(lines[0].startswith("START "))
        first = lines[0].split()[1]
        self.assertEqual(lines[1], f"END {first}")
        self.assertTrue(lines[2].startswith("START "))
        second = lines[2].split()[1]
        self.assertEqual(lines[3], f"END {second}")
        self.assertEqual({first, second}, {"A", "B"})
        probes = (self.tmp / "tmp" / "probe.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(probes, ["locked", "locked"])

        args = ["a b; touch hacked", "$(echo hi)"]
        no_shell = self.run_cli(
            "run",
            "argv",
            "label",
            "--",
            sys.executable,
            "-c",
            "import json, sys; print(json.dumps(sys.argv[1:]))",
            *args,
        )
        self.assertEqual(no_shell.returncode, 0, no_shell.stderr)
        self.assertFalse((self.tmp / "hacked").exists())
        evidence = self.evidence("argv")
        self.assertEqual(evidence["command"][-2:], args)
        output = (self.attempt("argv") / "command.log").read_text(encoding="utf-8")
        self.assertEqual(json.loads(output), args)

    def test_verify_all_labels_negative_cli_and_unrelated_scratch(self) -> None:
        self.assertEqual(
            self.run_cli("run", "all", "clean", "--", sys.executable, "-c", "print('ok')").returncode, 0
        )
        self.assertEqual(
            self.run_cli(
                "run",
                "all",
                "review",
                "--",
                sys.executable,
                "-c",
                "print('ERROR: expected\\n  at: f (src/x.gd:1)')",
            ).returncode,
            2,
        )
        result = self.run_cli("verify", "all")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("all/clean/0001", result.stdout)
        self.assertIn("all/review/0001", result.stdout)
        missing = self.run_cli("verify", "all", "absent")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("absent", missing.stdout + missing.stderr)

        for args in (
            (),
            ("run",),
            ("run", "task", "label"),
            ("run", "task", "label", "--profile", "bad", "--", sys.executable, "-c", "pass"),
            ("run", "task", "label", "--unknown", "--", sys.executable, "-c", "pass"),
            ("run", "../escape", "label", "--", sys.executable, "-c", "pass"),
            ("run", "task", "a/b", "--", sys.executable, "-c", "pass"),
            ("verify",),
            ("bogus",),
        ):
            self.assertEqual(self.run_cli(*args).returncode, 1, args)
        self.assertEqual(self.run_cli("--help").returncode, 0)

        # Script lives outside this unrelated scratch cwd; evidence root is cwd.
        scratch = Path(tempfile.mkdtemp(prefix="pi-evidence-scratch-"))
        self.addCleanup(shutil.rmtree, scratch, True)
        self.assertNotEqual(SCRIPT.parent, scratch)
        scratch_result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "run",
                "scratch",
                "label",
                "--",
                sys.executable,
                "-c",
                "print('scratch')",
            ],
            cwd=scratch,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(scratch_result.returncode, 0, scratch_result.stdout + scratch_result.stderr)
        self.assertTrue((scratch / "tmp" / "pi" / "scratch" / "label" / "0001" / "evidence.json").is_file())
        self.assertFalse((self.tmp / "tmp" / "pi" / "scratch").exists())
        scratch_verify = subprocess.run(
            [sys.executable, str(SCRIPT), "verify", "scratch", "label"],
            cwd=scratch,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(scratch_verify.returncode, 0, scratch_verify.stdout + scratch_verify.stderr)

    def test_scope_fingerprints_untracked_exclusions_symlinks_and_stale(self) -> None:
        self.write("src/a.py", "a = 1\n")
        self.write("src/nested/b.py", "b = 2\n")
        self.write(".git/config", "git\n")
        self.write("__pycache__/ignored.pyc", "cache\n")
        self.write("tracked_like.txt", "x\n")
        outside = Path(tempfile.mkdtemp(prefix="pi-evidence-scope-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        self.write("src/link.py", "placeholder\n")
        (self.tmp / "src" / "link.py").unlink()
        (self.tmp / "src" / "link.py").symlink_to(outside / "outside-target")
        (self.tmp / "linkdir").symlink_to(outside)

        result = self.run_cli(
            "run", "scope", "all", "--scope", "src", "--scope", "src/a.py", "--scope", ".",
            "--", sys.executable, "-c", "print('ok')",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = self.evidence("scope", "all")
        scopes = {item["path"]: item for item in evidence["scopes"]}
        self.assertEqual(set(scopes), {"src", "src/a.py", "."})
        for item in evidence["scopes"]:
            self.assertEqual(item["before"]["digest"], item["after"]["digest"])
            self.assertIsNone(item["error"])
        self.assertIn("src/link.py", scopes["src"]["before"]["entries"])
        self.assertTrue(scopes["src"]["before"]["entries"]["src/link.py"].startswith("l:"))
        root_entries = scopes["."]["before"]["entries"]
        self.assertIn("src/a.py", root_entries)
        self.assertIn("tracked_like.txt", root_entries)
        self.assertNotIn(".git/config", root_entries)
        self.assertNotIn("__pycache__/ignored.pyc", root_entries)
        self.assertFalse(any(key.startswith("tmp/pi/") for key in root_entries))
        self.assertEqual(self.run_cli("verify", "scope", "all").returncode, 0)

        # Evidence, git and cache changes are excluded from scopes.
        self.write(".git/config", "changed\n")
        self.write("__pycache__/ignored.pyc", "changed\n")
        (self.tmp / "tmp" / "pi" / "scratch.txt").write_text("ignored\n", encoding="utf-8")
        self.assertEqual(self.run_cli("verify", "scope", "all").returncode, 0)

        # Untracked addition, modification and deletion are all detected.
        self.write("src/untracked.py", "new = True\n")
        stale = self.run_cli("verify", "scope", "all")
        self.assertEqual(stale.returncode, 1, stale.stdout)
        self.assertIn("stale source: scope src changed since run", stale.stdout)
        self.assertIn("new=[src/untracked.py]", stale.stdout)
        (self.tmp / "src" / "untracked.py").unlink()
        self.write("src/a.py", "a = 999\n")
        changed = self.run_cli("verify", "scope", "all")
        self.assertEqual(changed.returncode, 1, changed.stdout)
        self.assertIn("changed=[src/a.py]", changed.stdout)
        (self.tmp / "src" / "a.py").unlink()
        missing = self.run_cli("verify", "scope", "all")
        self.assertEqual(missing.returncode, 1, missing.stdout)
        self.assertIn("missing=[src/a.py]", missing.stdout)
        self.write("src/a.py", "a = 1\n")
        self.assertEqual(self.run_cli("verify", "scope", "all").returncode, 0)

        # A scope mutated by the command is flagged at run time and verify time.
        mutate = self.write(
            "mutate.py",
            "from pathlib import Path\nPath('src/a.py').write_text('mutated\\n', encoding='utf-8')\n",
        )
        changed_run = self.run_cli(
            "run", "scope", "mutating", "--scope", "src", "--", sys.executable,
            str(mutate.relative_to(self.tmp)),
        )
        self.assertEqual(changed_run.returncode, 1, changed_run.stdout)
        self.assertIn("scope changed during run: src", changed_run.stdout)
        self.assertEqual(self.run_cli("verify", "scope", "mutating").returncode, 1)

        for bad in ("../outside", str(outside), "linkdir", "tmp/pi", "missing-dir"):
            rejected = self.run_cli(
                "run", "scope", "bad", "--scope", bad,
                "--", sys.executable, "-c", "pass",
            )
            self.assertEqual(rejected.returncode, 1, (bad, rejected.stdout, rejected.stderr))
            self.assertFalse(self.attempt("scope", "bad").exists())

    def test_env_allowlist_and_old_evidence_compatibility(self) -> None:
        env = {**os.environ, "PI_EVIDENCE_TEST_VAR": "value 123", "PI_EVIDENCE_EMPTY": ""}
        env.pop("PI_EVIDENCE_ABSENT", None)
        result = self.run_cli(
            "run", "env", "unit", "--env", "PI_EVIDENCE_TEST_VAR",
            "--env", "PI_EVIDENCE_EMPTY", "--env", "PI_EVIDENCE_ABSENT",
            "--", sys.executable, "-c", "pass", env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = self.evidence("env", "unit")
        self.assertEqual(evidence["env"], [
            {"name": "PI_EVIDENCE_TEST_VAR", "present": True, "value": "value 123"},
            {"name": "PI_EVIDENCE_EMPTY", "present": True, "value": ""},
            {"name": "PI_EVIDENCE_ABSENT", "present": False, "value": None},
        ])
        self.assertEqual(self.run_cli("verify", "env", "unit").returncode, 0)
        self.assertEqual(
            self.run_cli("run", "env", "bad", "--env", "1INVALID", "--", sys.executable, "-c", "pass").returncode,
            1,
        )
        self.assertEqual(
            self.run_cli("run", "env", "dup", "--env", "A", "--env", "A",
                         "--", sys.executable, "-c", "pass").returncode,
            1,
        )

        # Evidence archived before scopes/env existed still verifies.
        evidence_path = self.attempt("env", "unit") / "evidence.json"
        legacy = json.loads(evidence_path.read_text(encoding="utf-8"))
        legacy.pop("scopes", None)
        legacy.pop("env", None)
        evidence_path.write_text(json.dumps(legacy), encoding="utf-8")
        old = self.run_cli("verify", "env", "unit")
        self.assertEqual(old.returncode, 0, old.stdout + old.stderr)

        # Malformed env metadata is rejected by verification.
        tampered = json.loads(json.dumps(legacy))
        tampered["env"] = [{"name": "A", "present": "yes", "value": 2}]
        evidence_path.write_text(json.dumps(tampered), encoding="utf-8")
        bad_env = self.run_cli("verify", "env", "unit")
        self.assertEqual(bad_env.returncode, 1, bad_env.stdout)
        self.assertIn("evidence problems mismatch archived logs", bad_env.stdout)

    def test_batch_pass_validation_markdown_and_json(self) -> None:
        self.write("src/a.py", "a = 1\n")
        env = {**os.environ, "KEEP_VAR": "keep"}
        cmd = [sys.executable, "-c", "print('clean')"]
        for _ in range(2):
            run = self.run_cli(
                "run", "worker-a", "unit", "--scope", "src", "--env", "KEEP_VAR",
                "--", *cmd, env=env,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        plan = {
            "schema": 1,
            "checks": [{
                "task": "worker-a",
                "label": "unit",
                "argv": cmd,
                "suites": {"kind": "generic", "parsed": False},
                "coverage": {"files": ["src/a.py"], "require_parsed": False},
                "scopes": ["src"],
                "env": {"KEEP_VAR": "keep"},
                "baseline": {"task": "worker-a", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        report = self.tmp / "tmp" / "pi" / "batch-report.md"
        batch = self.run_cli("batch", "plan.json", "--markdown", "tmp/pi/batch-report.md")
        self.assertEqual(batch.returncode, 0, batch.stdout + batch.stderr)
        self.assertIn("status: PASS", batch.stdout)
        self.assertIn("worker-a/unit/0002", batch.stdout)
        self.assertIn("markdown: tmp/pi/batch-report.md", batch.stdout)
        markdown = report.read_text(encoding="utf-8")
        self.assertIn("# Evidence batch report", markdown)
        self.assertIn("worker-a/unit/0002", markdown)
        self.assertIn("Baseline: `worker-a/unit/0001` comparable=True", markdown)
        self.assertEqual(self.run_cli("verify", "worker-a", "unit").returncode, 0)

        as_json = self.run_cli("batch", "plan.json", "--json")
        self.assertEqual(as_json.returncode, 0, as_json.stderr)
        data = json.loads(as_json.stdout)
        self.assertEqual(data["status"], "pass")
        self.assertEqual(data["totals"], {"checks": 1, "pass": 1, "review": 0, "fail": 0})
        check = data["checks"][0]
        self.assertTrue(check["argv_match"])
        self.assertEqual(check["suites"]["status"], "ok")
        self.assertEqual(check["coverage"]["status"], "ok")
        self.assertEqual(check["scopes"]["status"], "fresh")
        self.assertEqual(check["env"]["status"], "ok")
        self.assertTrue(check["baseline"]["comparable"])
        self.assertEqual(check["diagnostics"]["counts"]["new"], 0)

    def test_batch_flags_mismatches_stale_invalid_coverage_and_baseline(self) -> None:
        self.write("src/a.py", "a = 1\n")
        self.write("other.txt", "other\n")
        env = {**os.environ, "KEEP_VAR": "keep"}
        cmd = [sys.executable, "-c", "print('clean')"]
        for _ in range(2):
            result = self.run_cli(
                "run", "w", "unit", "--scope", "src", "--env", "KEEP_VAR",
                "--", *cmd, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        base_check = {
            "task": "w", "label": "unit", "argv": cmd,
            "suites": {"kind": "generic", "parsed": False},
            "coverage": {"files": ["src/a.py"], "require_parsed": False},
            "scopes": ["src"], "env": {"KEEP_VAR": "keep"},
            "baseline": {"task": "w", "label": "unit", "attempt": "0001"},
        }

        def plan_for(mutator=None) -> Path:
            check = json.loads(json.dumps(base_check))
            if mutator is not None:
                mutator(check)
            path = self.tmp / "plan.json"
            path.write_text(json.dumps({"schema": 1, "checks": [check]}), encoding="utf-8")
            return path

        def expect_fail(fragment: str) -> None:
            result = self.run_cli("batch", "plan.json")
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn(fragment, result.stdout + result.stderr)

        plan_for(lambda c: c.__setitem__("argv", [*cmd, "extra"]))
        expect_fail("argv mismatch")

        plan_for(lambda c: c.__setitem__("suites", {"kind": "gut", "parsed": True}))
        expect_fail("suite mismatch")

        plan_for(lambda c: c.__setitem__("coverage", {"files": ["missing.py"]}))
        expect_fail("invalid coverage: missing.py unavailable")

        plan_for(lambda c: c.__setitem__("coverage", {"min_tests": 1}))
        expect_fail("invalid coverage: suite totals unavailable")

        plan_for(lambda c: c.__setitem__("scopes", ["src", "other.txt"]))
        expect_fail("scope mismatch: expected scope not recorded: other.txt")

        plan_for(lambda c: c.__setitem__("env", {"KEEP_VAR": "wrong"}))
        expect_fail("env mismatch: KEEP_VAR")

        plan_for(lambda c: c.__setitem__("env", {}))
        expect_fail("env mismatch: unexpected recorded env: KEEP_VAR")

        plan_for(lambda c: c.__setitem__("baseline", {"task": "w", "label": "unit", "attempt": "0009"}))
        expect_fail("baseline unavailable")

        plan_for(lambda c: c.__setitem__("baseline", {"task": "w", "label": "unit", "attempt": "0002"}))
        expect_fail("baseline equals current attempt")

        # A source change after the recorded run is stale even when argv matches.
        plan_for()
        self.assertEqual(self.run_cli("batch", "plan.json").returncode, 0)
        self.write("src/a.py", "a = 2\n")
        stale = self.run_cli("batch", "plan.json")
        self.assertEqual(stale.returncode, 1, stale.stdout)
        self.assertIn("stale source: scope src changed since run", stale.stdout)
        self.write("src/a.py", "a = 1\n")

        # Archive tampering in an explicit baseline is rejected.
        plan_for()
        (self.attempt("w", "unit", 1) / "command.log").write_text("tampered\n", encoding="utf-8")
        tampered = self.run_cli("batch", "plan.json")
        self.assertEqual(tampered.returncode, 1, tampered.stdout)
        self.assertIn("baseline invalid: sha256 mismatch: command.log", tampered.stdout)

        # Malformed plans, schema and unknown keys are rejected, never skipped.
        bad_plan = self.tmp / "bad.json"
        base_check_no_baseline = {"task": "w", "label": "unit", "argv": cmd}
        for document, fragment in (
            ({"checks": [base_check_no_baseline]}, "plan missing schema"),
            ({"schema": 2, "checks": [base_check_no_baseline]}, "unsupported plan schema"),
            ({"schema": 1, "checks": [base_check_no_baseline], "extra": 1}, "unknown keys"),
            ({"schema": 1, "checks": [{**base_check_no_baseline, "arg": ["typo"]}]}, "unknown keys"),
            ({"schema": 1, "checks": [base_check_no_baseline]}, "missing explicit baseline"),
        ):
            bad_plan.write_text(json.dumps(document), encoding="utf-8")
            result = self.run_cli("batch", "bad.json")
            self.assertEqual(result.returncode, 1, (document, result.stdout, result.stderr))
            self.assertIn(fragment, result.stderr)
        bad_plan.write_text("{", encoding="utf-8")
        self.assertEqual(self.run_cli("batch", "bad.json").returncode, 1)
        self.assertEqual(self.run_cli("batch", "plan.json", "--unknown").returncode, 1)

    def test_batch_markdown_automatic_unique_exclusive_and_private(self) -> None:
        self.write("src/a.py", "a = 1\n")
        env = {**os.environ, "KEEP_VAR": "keep"}
        cmd = [sys.executable, "-c", "print('clean')"]
        for _ in range(2):
            run = self.run_cli(
                "run", "w", "unit", "--scope", "src", "--env", "KEEP_VAR",
                "--", *cmd, env=env,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        plan = {
            "schema": 1,
            "checks": [{
                "task": "w", "label": "unit", "argv": cmd,
                "scopes": ["src"], "env": {"KEEP_VAR": "keep"},
                "baseline": {"task": "w", "label": "unit", "attempt": "0001"},
            }],
        }
        plan_path = self.tmp / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        plan_bytes = plan_path.read_bytes()

        first = self.run_cli("batch", "plan.json", "--json")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        first_data = json.loads(first.stdout)
        first_md = first_data["markdown"]
        self.assertTrue(first_md.startswith("tmp/pi/reports/"), first_md)
        self.assertTrue(first_md.endswith(".md"))
        first_path = self.tmp / first_md
        self.assertTrue(first_path.is_file())
        self.assertEqual(stat.S_IMODE(first_path.stat().st_mode) & 0o077, 0)
        self.assertIn("# Evidence batch report", first_path.read_text(encoding="utf-8"))

        second = self.run_cli("batch", "plan.json", "--json")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        second_md = json.loads(second.stdout)["markdown"]
        self.assertNotEqual(first_md, second_md)
        self.assertTrue((self.tmp / second_md).is_file())
        self.assertTrue(first_path.is_file())

        text_run = self.run_cli("batch", "plan.json")
        self.assertEqual(text_run.returncode, 0, text_run.stdout + text_run.stderr)
        markdown_lines = [line.split("markdown: ", 1)[1] for line in text_run.stdout.splitlines()
                          if line.startswith("markdown: ")]
        self.assertEqual(len(markdown_lines), 1)
        self.assertTrue(markdown_lines[0].startswith("tmp/pi/reports/"))
        self.assertTrue((self.tmp / markdown_lines[0]).is_file())

        existing = self.tmp / "existing-report.md"
        existing.write_text("keep me\n", encoding="utf-8")
        overwrite = self.run_cli("batch", "plan.json", "--markdown", "existing-report.md")
        self.assertEqual(overwrite.returncode, 1, overwrite.stdout + overwrite.stderr)
        self.assertIn("refusing to overwrite", overwrite.stderr)
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me\n")

        direct_plan = self.run_cli("batch", "plan.json", "--markdown", "plan.json")
        self.assertEqual(direct_plan.returncode, 1, direct_plan.stdout + direct_plan.stderr)
        self.assertEqual(plan_path.read_bytes(), plan_bytes)

        hardlink = self.tmp / "plan-hardlink.md"
        os.link(plan_path, hardlink)
        hard_run = self.run_cli("batch", "plan.json", "--markdown", "plan-hardlink.md")
        self.assertEqual(hard_run.returncode, 1, hard_run.stdout + hard_run.stderr)
        self.assertEqual(plan_path.read_bytes(), plan_bytes)
        self.assertEqual(hardlink.read_bytes(), plan_bytes)

        evidence_rel = "tmp/pi/w/unit/0001/evidence.json"
        evidence_bytes = (self.tmp / evidence_rel).read_bytes()
        evidence_run = self.run_cli("batch", "plan.json", "--markdown", evidence_rel)
        self.assertEqual(evidence_run.returncode, 1, evidence_run.stdout + evidence_run.stderr)
        self.assertEqual((self.tmp / evidence_rel).read_bytes(), evidence_bytes)
        self.assertEqual(self.run_cli("verify", "w", "unit").returncode, 0)

        explicit_rel = "tmp/pi/reports/explicit-report.md"
        explicit = self.run_cli("batch", "plan.json", "--markdown", explicit_rel, "--json")
        self.assertEqual(explicit.returncode, 0, explicit.stdout + explicit.stderr)
        self.assertEqual(json.loads(explicit.stdout)["markdown"], explicit_rel)
        explicit_path = self.tmp / explicit_rel
        explicit_bytes = explicit_path.read_bytes()
        self.assertEqual(stat.S_IMODE(explicit_path.stat().st_mode) & 0o077, 0)
        again = self.run_cli("batch", "plan.json", "--markdown", explicit_rel)
        self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
        self.assertEqual(explicit_path.read_bytes(), explicit_bytes)

    def test_batch_failed_baseline_and_env_scope_presence(self) -> None:
        self.write("src/a.py", "a = 1\n")
        env = {**os.environ, "KEEP_VAR": "keep"}
        cmd = [sys.executable, "-c", "print('clean')"]
        self.write(
            "exit_from_file.py",
            "import sys\nfrom pathlib import Path\nsys.exit(int(Path('status.txt').read_text().strip()))\n",
        )
        status = self.tmp / "status.txt"
        status.write_text("1", encoding="utf-8")
        failed_cmd = [sys.executable, "exit_from_file.py"]
        self.assertEqual(self.run_cli("run", "failbase", "unit", "--", *failed_cmd).returncode, 1)
        status.write_text("0", encoding="utf-8")
        self.assertEqual(self.run_cli("run", "failbase", "unit", "--", *failed_cmd).returncode, 0)
        fail_plan = {
            "schema": 1,
            "checks": [{
                "task": "failbase", "label": "unit", "argv": failed_cmd,
                "baseline": {"task": "failbase", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "failbase.json").write_text(json.dumps(fail_plan), encoding="utf-8")
        failed = self.run_cli("batch", "failbase.json", "--json")
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        failed_data = json.loads(failed.stdout)
        self.assertFalse(failed_data["checks"][0]["baseline"]["comparable"])
        self.assertIn("baseline failed verification",
                      "\n".join(failed_data["checks"][0]["issues"]))

        # A plan list expects the variable to be present, not merely recorded unset.
        env_absent = {**os.environ}
        env_absent.pop("KEEP_VAR", None)
        self.assertEqual(
            self.run_cli("run", "pres", "unit", "--env", "KEEP_VAR", "--", *cmd,
                         env=env_absent).returncode,
            0,
        )
        pres_plan = {
            "schema": 1,
            "checks": [{"task": "pres", "label": "unit", "argv": cmd,
                        "env": ["KEEP_VAR"], "baseline": None}],
        }
        (self.tmp / "pres.json").write_text(json.dumps(pres_plan), encoding="utf-8")
        pres = self.run_cli("batch", "pres.json", "--json")
        self.assertEqual(pres.returncode, 1, pres.stdout + pres.stderr)
        self.assertIn("env mismatch: KEEP_VAR is not present",
                      "\n".join(json.loads(pres.stdout)["checks"][0]["issues"]))

        # Missing scope/env metadata is distinct from explicitly empty metadata.
        self.assertEqual(self.run_cli("run", "legacy", "unit", "--", *cmd).returncode, 0)
        legacy_path = self.attempt("legacy", "unit") / "evidence.json"
        legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
        legacy.pop("scopes", None)
        legacy.pop("env", None)
        legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
        legacy_plan = {
            "schema": 1,
            "checks": [{"task": "legacy", "label": "unit", "argv": cmd,
                        "scopes": [], "env": {}, "baseline": None}],
        }
        (self.tmp / "legacy.json").write_text(json.dumps(legacy_plan), encoding="utf-8")
        legacy_run = self.run_cli("batch", "legacy.json", "--json")
        self.assertEqual(legacy_run.returncode, 1, legacy_run.stdout + legacy_run.stderr)
        legacy_issues = "\n".join(json.loads(legacy_run.stdout)["checks"][0]["issues"])
        self.assertIn("scope mismatch: evidence missing scope metadata", legacy_issues)
        self.assertIn("env mismatch: evidence missing env metadata", legacy_issues)

        # Current metadata present but baseline metadata missing is not comparable.
        for _ in range(2):
            self.assertEqual(
                self.run_cli("run", "bp", "unit", "--scope", "src", "--env", "KEEP_VAR",
                             "--", *cmd, env=env).returncode,
                0,
            )
        bp_baseline = self.attempt("bp", "unit", 1) / "evidence.json"
        bp = json.loads(bp_baseline.read_text(encoding="utf-8"))
        bp.pop("scopes", None)
        bp.pop("env", None)
        bp_baseline.write_text(json.dumps(bp), encoding="utf-8")
        bp_plan = {
            "schema": 1,
            "checks": [{
                "task": "bp", "label": "unit", "argv": cmd,
                "scopes": ["src"], "env": {"KEEP_VAR": "keep"},
                "baseline": {"task": "bp", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "bp.json").write_text(json.dumps(bp_plan), encoding="utf-8")
        bp_run = self.run_cli("batch", "bp.json", "--json")
        self.assertEqual(bp_run.returncode, 1, bp_run.stdout + bp_run.stderr)
        bp_issues = "\n".join(json.loads(bp_run.stdout)["checks"][0]["issues"])
        self.assertIn("baseline not comparable: scope metadata presence differs", bp_issues)
        self.assertIn("baseline not comparable: env metadata presence differs", bp_issues)

    def test_gdscript_section_never_swallows_diagnostics(self) -> None:
        header = "--- GDScript warnings ---"
        errors = "ERROR: broken\nSCRIPT ERROR: bad script\nDebugger Break, Reason: stopped"
        for i, suffix in enumerate(("", "\nGDSCRIPT_WARNINGS: 0", "\n" + header + "\nGDSCRIPT_WARNINGS: 0")):
            text = header + "\n" + errors + suffix
            result = self.run_cli("run", "task", "label", "--", sys.executable, "-c", f"print({text!r})")
            self.assertEqual(result.returncode, 2, result.stdout)
            counts = self.evidence(number=i + 1)["diagnostics"]["counts"]
            self.assertEqual(counts, {"error": 1, "script_error": 1, "debugger_break": 1})

    def test_gdscript_warning_identity_and_count(self) -> None:
        for i, message in enumerate(("old", "new")):
            log = ("--- GDScript warnings (informational) ---\n"
                   "res://src/a.gd:8 unchanged\n"
                   f"res://src/b.gd:9 {message}\nGDSCRIPT_WARNINGS: 2\n")
            cmd = self.profile_wrapper(log_rel="tmp/check.log", log_text=log)
            run = self.run_cli("run", "task", "label", "--profile", "check", "--", *cmd)
            self.assertEqual(run.returncode, 2, run.stdout)
            diag = self.evidence(number=i + 1)["diagnostics"]
            self.assertEqual(diag["counts"], {"gdscript_warning": 2})
            self.assertEqual([x["line"] for x in diag["samples"]], [2, 3])
        self.write("plan.json", json.dumps({"schema": 1, "checks": [{
            "task": "task", "label": "label", "argv": cmd, "baseline": "task/label/0001"
        }]}))
        batch = self.run_cli("batch", "plan.json", "--json")
        self.assertEqual(batch.returncode, 1, batch.stdout)
        comparison = json.loads(batch.stdout)["checks"][0]["diagnostics"]
        self.assertEqual(comparison["counts"], {
            "baseline": 2, "current": 2, "recurring": 1, "new": 1, "resolved": 1})
        self.assertEqual({(s["script"], s["status"]) for s in comparison["signatures"]},
                         {("src/a.gd", "recurring"), ("src/b.gd", "new"), ("src/b.gd", "resolved")})

    def test_warning_summary_does_not_duplicate_or_invent_details(self) -> None:
        log = ("--- GDScript warnings ---\nWARNING: one\nERROR: unexpected\nWARNING: two\n"
               "  GDSCRIPT_WARNINGS: 3\nWARNING: outside\n")
        result = self.run_cli("run", "task", "label", "--", sys.executable, "-c", f"print({log!r})")
        self.assertEqual(result.returncode, 2)
        diag = self.evidence()["diagnostics"]
        self.assertEqual(diag["counts"], {"gdscript_warning": 3, "warning": 1, "error": 1})
        self.assertEqual([s["message"] for s in diag["samples"] if s["category"] == "gdscript_warning"],
                         ["WARNING: one", "WARNING: two", "GDSCRIPT_WARNINGS: 3"])

    def test_batch_diagnostic_signatures_counts_excerpts_and_origin(self) -> None:
        events = self.write(
            "emit_events.py",
            """\
            import json
            from pathlib import Path
            items = json.loads(Path('events.json').read_text(encoding='utf-8'))
            for item in items:
                print("before context sentinel")
                print(f"* {item['test']}")
                print(f"ERROR: {item['message']}")
                print(f"  at: f ({item['script']}:1)")
                print("after context sentinel")
            """,
        )
        cmd = [sys.executable, str(events.relative_to(self.tmp))]

        def set_events(items: list[dict[str, str]]) -> None:
            (self.tmp / "events.json").write_text(json.dumps(items), encoding="utf-8")

        # Baseline: A x2, B x1. Current: A x3, C x1 => recurring 2, new 2, resolved 1.
        a = {"test": "test_alpha", "script": "src/a.gd", "message": "boom same"}
        b = {"test": "test_beta", "script": "src/b.gd", "message": "old only"}
        c = {"test": "test_gamma", "script": "src/c.gd", "message": "new only " + "x" * 300}
        set_events([a, a, b])
        self.assertEqual(self.run_cli("run", "diag", "unit", "--", *cmd).returncode, 2)
        set_events([a, a, a, c])
        self.assertEqual(self.run_cli("run", "diag", "unit", "--", *cmd).returncode, 2)
        plan = {
            "schema": 1,
            "checks": [{
                "task": "diag", "label": "unit", "argv": cmd,
                "baseline": {"task": "diag", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        result = self.run_cli("batch", "plan.json", "--json")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        data = json.loads(result.stdout)
        diagnostics = data["checks"][0]["diagnostics"]
        self.assertEqual(diagnostics["counts"], {
            "baseline": 3, "current": 4, "recurring": 2, "new": 2, "resolved": 1,
        })
        self.assertEqual(diagnostics["signature_counts"], {"recurring": 1, "new": 1, "resolved": 1})
        sigs = {(s["script"], s["test"], s["status"]): s for s in diagnostics["signatures"]}
        self.assertEqual(sigs[("src/a.gd", "test_alpha", "recurring")]["baseline"], 2)
        self.assertEqual(sigs[("src/a.gd", "test_alpha", "recurring")]["current"], 3)
        self.assertEqual(sigs[("src/b.gd", "test_beta", "resolved")]["baseline"], 1)
        self.assertEqual(sigs[("src/c.gd", "test_gamma", "new")]["current"], 1)
        for sig in diagnostics["signatures"]:
            self.assertLessEqual(len(sig["excerpts"]), 3)
            for excerpt in sig["excerpts"]:
                self.assertLessEqual(len(excerpt["text"]), 240)
                self.assertIn("source", excerpt)
                self.assertIn("context", excerpt)
                self.assertLessEqual(len(excerpt["context"]), 4)
                for line in excerpt["context"]:
                    self.assertLessEqual(len(line["text"]), 240)
                context_text = "\n".join(line["text"] for line in excerpt["context"])
                self.assertIn("sentinel", context_text)
        self.assertIn("diagnostic difference: recurring=2 new=2 resolved=1", data["checks"][0]["issues"])

        # Same category counts but different script/test/message must be detected.
        set_events([{"test": "test_one", "script": "src/one.gd", "message": "first"}])
        self.assertEqual(self.run_cli("run", "origin", "unit", "--", *cmd).returncode, 2)
        set_events([{"test": "test_two", "script": "src/two.gd", "message": "second"}])
        self.assertEqual(self.run_cli("run", "origin", "unit", "--", *cmd).returncode, 2)
        origin_plan = {
            "schema": 1,
            "checks": [{
                "task": "origin", "label": "unit", "argv": cmd,
                "baseline": {"task": "origin", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "origin.json").write_text(json.dumps(origin_plan), encoding="utf-8")
        origin = self.run_cli("batch", "origin.json", "--json")
        self.assertEqual(origin.returncode, 1, origin.stdout + origin.stderr)
        origin_diag = json.loads(origin.stdout)["checks"][0]["diagnostics"]
        self.assertEqual(origin_diag["counts"]["recurring"], 0)
        self.assertEqual(origin_diag["counts"]["new"], 1)
        self.assertEqual(origin_diag["counts"]["resolved"], 1)
        statuses = sorted((s["script"], s["test"], s["status"]) for s in origin_diag["signatures"])
        self.assertEqual(statuses, [
            ("src/one.gd", "test_one", "resolved"),
            ("src/two.gd", "test_two", "new"),
        ])

        # Identical diagnostics recur with zero new/resolved and stay review-only.
        set_events([a])
        self.assertEqual(self.run_cli("run", "recur", "unit", "--", *cmd).returncode, 2)
        self.assertEqual(self.run_cli("run", "recur", "unit", "--", *cmd).returncode, 2)
        recur_plan = {
            "schema": 1,
            "checks": [{
                "task": "recur", "label": "unit", "argv": cmd,
                "baseline": {"task": "recur", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "recur.json").write_text(json.dumps(recur_plan), encoding="utf-8")
        recur = self.run_cli("batch", "recur.json", "--json")
        self.assertEqual(recur.returncode, 2, recur.stdout + recur.stderr)
        recur_data = json.loads(recur.stdout)
        self.assertEqual(recur_data["status"], "review")
        recur_counts = recur_data["checks"][0]["diagnostics"]["counts"]
        self.assertEqual(recur_counts, {"baseline": 1, "current": 1, "recurring": 1,
                                        "new": 0, "resolved": 0})

        # Messages differing only after the displayed bound still mismatch.
        late_a = {"test": "test_late", "script": "src/late.gd", "message": "same-prefix-" + "x" * 320 + "-A"}
        late_b = {"test": "test_late", "script": "src/late.gd", "message": "same-prefix-" + "x" * 320 + "-B"}
        set_events([late_a])
        self.assertEqual(self.run_cli("run", "late", "unit", "--", *cmd).returncode, 2)
        set_events([late_b])
        self.assertEqual(self.run_cli("run", "late", "unit", "--", *cmd).returncode, 2)
        late_plan = {
            "schema": 1,
            "checks": [{
                "task": "late", "label": "unit", "argv": cmd,
                "baseline": {"task": "late", "label": "unit", "attempt": "0001"},
            }],
        }
        (self.tmp / "late.json").write_text(json.dumps(late_plan), encoding="utf-8")
        late = self.run_cli("batch", "late.json", "--json")
        self.assertEqual(late.returncode, 1, late.stdout + late.stderr)
        late_diag = json.loads(late.stdout)["checks"][0]["diagnostics"]
        self.assertEqual(late_diag["counts"]["new"], 1)
        self.assertEqual(late_diag["counts"]["resolved"], 1)
        late_sigs = late_diag["signatures"]
        self.assertEqual(len(late_sigs), 2)
        self.assertEqual(sorted(s["status"] for s in late_sigs), ["new", "resolved"])
        self.assertEqual(len({s["message_sha256"] for s in late_sigs}), 2)
        for sig in late_sigs:
            self.assertLessEqual(len(sig["message"]), 300)
            self.assertTrue(sig["message_truncated"])

        # Baseline null keeps a diagnostic check in normal review, not new-vs-none.
        set_events([a])
        self.assertEqual(self.run_cli("run", "nobase", "unit", "--", *cmd).returncode, 2)
        nobase_plan = {
            "schema": 1,
            "checks": [{"task": "nobase", "label": "unit", "argv": cmd, "baseline": None}],
        }
        (self.tmp / "nobase.json").write_text(json.dumps(nobase_plan), encoding="utf-8")
        nobase = self.run_cli("batch", "nobase.json", "--json")
        self.assertEqual(nobase.returncode, 2, nobase.stdout + nobase.stderr)
        nobase_data = json.loads(nobase.stdout)
        self.assertEqual(nobase_data["status"], "review")
        self.assertIsNone(nobase_data["checks"][0]["baseline"])
        nobase_diag = nobase_data["checks"][0]["diagnostics"]
        self.assertFalse(nobase_diag["compared"])
        self.assertEqual(nobase_diag["counts"], {"baseline": 0, "current": 1, "recurring": 0,
                                                 "new": 0, "resolved": 0})
        self.assertEqual([s["status"] for s in nobase_diag["signatures"]], ["uncompared"])
        self.assertFalse(any("diagnostic difference" in issue for issue in nobase_data["checks"][0]["issues"]))
        self.assertTrue((self.tmp / nobase_data["markdown"]).is_file())


if __name__ == "__main__":
    unittest.main()
