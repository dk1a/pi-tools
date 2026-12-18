#!/usr/bin/env python3
"""Unit tests for pi_usage.py using synthetic JSONL fixtures only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("pi_usage.py")

START = "2026-12-17T08:27:00Z"
END = "2026-12-17T10:12:00Z"


def codex_row(ts: str, inp: int, cached: int, out: int) -> dict:
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "output_tokens": out,
                }
            },
        },
    }


def pi_usage(inp: int, cache_read: int, cache_write: int, out: int) -> dict:
    return {
        "input": inp,
        "cacheRead": cache_read,
        "cacheWrite": cache_write,
        "output": out,
    }


def pi_msg(ts: str, usage: dict | None = None, role: str = "assistant", content: str | None = None) -> dict:
    message: dict[str, object] = {"role": role}
    if usage is not None:
        message["usage"] = usage
    if content is not None:
        message["content"] = content
    return {"timestamp": ts, "type": "message", "message": message}


def standalone(ts: str, usage: dict) -> dict:
    return {"type": "usage", "timestamp": ts, "kind": "summary",
            "provider": "example", "model": "demo/v1", "usage": usage}


class PiUsageCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_rows(self, name: str, rows: list[dict | str]) -> str:
        path = self.dir / name
        text = "".join(
            (row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows
        )
        path.write_text(text, encoding="utf-8")
        return str(path)

    def run_cli(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def ok(self, args: list[str]) -> dict:
        result = self.run_cli(args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        parsed = json.loads(result.stdout)
        self.assertEqual(
            result.stdout.strip(), json.dumps(parsed, separators=(",", ":"))
        )
        return parsed

    def assert_cli_error(self, args: list[str], sentinel: str | None = None) -> str:
        result = self.run_cli(args)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())
        if sentinel is not None:
            combined = result.stdout + result.stderr
            self.assertNotIn(sentinel, combined)
        return result.stderr

    def test_happy_path_and_half_open_boundaries(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                {"timestamp": "2026-12-17T08:00:00Z", "type": "session_meta"},
                {"timestamp": "2026-12-17T08:00:00Z", "type": "event_msg",
                 "payload": {"type": "token_count", "info": None}},
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T08:26:59Z", 120, 90, 15),
                codex_row(START, 170, 130, 25),
                codex_row("2026-12-17T10:11:59Z", 190, 140, 30),
                codex_row(END, 220, 160, 40),
            ],
        )
        pi_one = self.write_rows(
            "pi1.jsonl",
            [
                pi_msg("2026-12-17T08:00:00Z", pi_usage(50, 50, 50, 50)),
                pi_msg("2026-12-17T08:26:59Z", pi_usage(40, 40, 40, 40)),
                pi_msg(START, pi_usage(5, 2, 1, 3)),
                pi_msg("2026-12-17T09:00:00Z", role="user", content="SECRET_USER"),
                pi_msg(END, pi_usage(100, 100, 100, 100)),
            ],
        )
        pi_two = self.write_rows(
            "pi2.jsonl",
            [pi_msg("2026-12-17T11:11:59+01:00", pi_usage(7, 8, 9, 10))],
        )
        parsed = self.ok(
            [
                "--codex", codex,
                "--pi", pi_one,
                "--pi", pi_two,
                "--start", START,
                "--end", END,
            ]
        )
        self.assertEqual(
            parsed,
            {
                "codex": {
                    "uncached_input_tokens": 20,
                    "cached_input_tokens": 50,
                    "output_tokens": 15,
                    "first_in_window_delta": {
                        "uncached_input_tokens": 10,
                        "cached_input_tokens": 40,
                        "output_tokens": 10,
                    },
                },
                "pi": {
                    "totals_basis": "assistant",
                    "sessions": 2,
                    "input_tokens": 12,
                    "cache_read_tokens": 10,
                    "cache_write_tokens": 10,
                    "output_tokens": 13,
                },
            },
        )

    def test_zero_pi_sessions_and_zero_baseline(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 0, 0, 0),
                codex_row("2026-12-17T09:00:00Z", 10, 4, 2),
            ],
        )
        parsed = self.ok(["--codex", codex, "--start", START, "--end", END])
        self.assertEqual(
            parsed,
            {
                "codex": {
                    "uncached_input_tokens": 6,
                    "cached_input_tokens": 4,
                    "output_tokens": 2,
                    "first_in_window_delta": {
                        "uncached_input_tokens": 6,
                        "cached_input_tokens": 4,
                        "output_tokens": 2,
                    },
                },
                "pi": {
                    "totals_basis": "assistant",
                    "sessions": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                },
            },
        )

    def usage_args(self, *sessions: list[dict]) -> list[str]:
        codex = self.write_rows("codex.jsonl", [
            codex_row("2026-12-17T08:00:00Z", 0, 0, 0), codex_row(START, 1, 0, 1),
        ])
        args = ["--codex", codex, "--start", START, "--end", END]
        for index, rows in enumerate(sessions):
            args.extend(["--pi", self.write_rows(f"pi-{index}.jsonl", rows)])
        return args

    def test_standalone_only_and_unknown_fields(self) -> None:
        row = standalone(START, {"totalTokens": 10})
        pi = self.ok(self.usage_args([row, standalone(END, {"totalTokens": 99})]))["pi"]
        self.assertEqual(pi["input_tokens"], 0)
        self.assertEqual(pi["totals_basis"], "assistant")
        group, = pi["other_usage"]
        self.assertEqual(group["source"], "usage")
        self.assertEqual(group["kind"], "summary")
        self.assertEqual(group["provider"], "example")
        self.assertEqual(group["model"], "demo/v1")
        self.assertEqual(group["records"], 1)
        self.assertEqual(group["totals"]["total_tokens"], 10)
        self.assertIsNone(group["totals"]["input_tokens"])
        self.assertIsNone(group["reported_cost"])

    def test_mixed_usage_separates_sources_and_cost_provenance(self) -> None:
        usage = pi_usage(10, 2, 3, 1)
        tool = pi_msg(START, usage, "toolResult", "SECRET")
        tool["message"]["toolCallId"] = "SECRET"
        before = pi_msg(START, role="toolResult")
        before["message"]["toolCallId"] = "SECRET"
        rows = [
            pi_msg(START, pi_usage(7, 0, 0, 0)), before, tool, dict(tool, id="next"),
            standalone(START, usage), standalone(START, usage),
            standalone(START, dict(usage, cost={"total": 0, "totalFromProvider": True})),
            standalone(START, dict(usage, cost={"total": 0.05, "totalFromProvider": False})),
            {"type": "compaction", "timestamp": START, "usage": usage, "summary": "SECRET"},
            {"type": "branch_summary", "timestamp": START, "usage": usage},
            {"type": "custom", "timestamp": START, "details": {"usage": usage}},
            pi_msg(START, usage, "user"),
        ]
        pi = self.ok(self.usage_args(rows))["pi"]
        self.assertNotIn("SECRET", json.dumps(pi))
        self.assertEqual(pi["input_tokens"], 7)
        self.assertEqual(pi["duplicates_ignored"], 1)
        groups = {(g["source"], g["cost_source"]): g for g in pi["other_usage"]}
        self.assertEqual(len(groups), 6)
        for source in ("compaction", "branch_summary", "toolResult"):
            self.assertEqual(groups[source, "unknown"]["records"], 1)
        self.assertEqual(groups["usage", "unknown"]["totals"]["input_tokens"], 20)
        self.assertEqual(groups["usage", "provider"]["reported_cost"], 0)
        self.assertEqual(groups["usage", "catalog_estimate"]["reported_cost"], 0.05)

    def test_duplicates_are_session_local_and_conflicts_fail_privately(self) -> None:
        entry = dict(standalone(START, pi_usage(10, 0, 0, 0)), id="SECRET")
        assistant = dict(pi_msg(START, pi_usage(7, 0, 0, 0)), id="a")
        pi = self.ok(self.usage_args([entry, entry, assistant, assistant], [entry]))["pi"]
        self.assertEqual(pi["input_tokens"], 7)
        self.assertEqual(pi["duplicates_ignored"], 2)
        self.assertEqual(pi["other_usage"][0]["records"], 2)
        for change in ({"usage": {"input": 11}}, {"timestamp": END}, {"model": "other"}):
            error = self.assert_cli_error(self.usage_args([entry, {**entry, **change}]), "SECRET")
            self.assertIn("conflicting", error)

    def test_bad_other_usage_fails_privately(self) -> None:
        for usage in ({}, {"input": -1}, {"totalTokens": True}, {"input": "SECRET"},
                      {"input": 1, "cost": {"total": -1}}):
            row = dict(standalone(START, usage), details="SECRET")
            self.assert_cli_error(self.usage_args([pi_msg(START, pi_usage(1, 0, 0, 0)), row]), "SECRET")

    def test_duplicate_input_paths_rejected(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 1, 0, 1),
                codex_row("2026-12-17T09:00:00Z", 2, 1, 2),
            ],
        )
        pi = self.write_rows("pi.jsonl", [pi_msg(START, pi_usage(1, 2, 3, 4))])
        self.assert_cli_error(["--codex", codex, "--codex", codex, "--start", START, "--end", END])
        self.assert_cli_error(["--codex", codex, "--pi", pi, "--pi", pi, "--start", START, "--end", END])
        self.assert_cli_error(["--codex", codex, "--pi", codex, "--start", START, "--end", END])

    def test_codex_requires_prior_counter_and_window_data(self) -> None:
        cases = [
            [codex_row(START, 10, 0, 1)],
            [codex_row("2026-12-17T08:00:00Z", 1, 0, 1), codex_row(END, 2, 0, 2)],
            [codex_row("2026-12-17T08:00:00Z", 1, 0, 1)],
            [],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                path = self.write_rows(f"codex_bad_{index}.jsonl", rows)
                self.assert_cli_error(["--codex", path, "--start", START, "--end", END])

    def test_codex_rejects_decreasing_and_invalid_counters(self) -> None:
        cases = [
            [
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T09:00:00Z", 90, 80, 10),
            ],
            [
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T09:00:00Z", 120, 90, 10),
                codex_row("2026-12-17T09:30:00Z", 115, 90, 10),
            ],
            [
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T09:00:00Z", 110, 70, 10),
            ],
            [
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T09:00:00Z", 120, 110, 10),
            ],
            [
                codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
                codex_row("2026-12-17T09:00:00Z", 110, 109, 10),
            ],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                path = self.write_rows(f"codex_dec_{index}.jsonl", rows)
                self.assert_cli_error(["--codex", path, "--start", START, "--end", END])

    def test_codex_rejects_malformed_records_without_echo(self) -> None:
        malformed = self.write_rows(
            "bad.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 1, 0, 1),
                '{"timestamp":"2026-12-17T08:10:00Z","secret":"SECRET_CODEX"',
            ],
        )
        self.assert_cli_error(["--codex", malformed, "--start", START, "--end", END], "SECRET_CODEX")
        cases = [
            [codex_row("2026-12-17T08:00:00", 1, 0, 1)],
            [{"timestamp": "2026-12-17T08:00:00Z", "type": "event_msg", "payload": []}],
            [
                {
                    "timestamp": "2026-12-17T08:00:00Z",
                    "type": "event_msg",
                    "payload": {"type": "token_count", "info": {}},
                }
            ],
            [codex_row("2026-12-17T08:00:00Z", -1, 0, 1)],
            [codex_row("2026-12-17T08:00:00Z", 1, True, 1)],
            ["[1, 2]"],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                path = self.write_rows(f"codex_malformed_{index}.jsonl", rows)
                self.assert_cli_error(["--codex", path, "--start", START, "--end", END])

    def test_pi_rejects_empty_or_out_of_window_sessions(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 1, 0, 1),
                codex_row("2026-12-17T09:00:00Z", 2, 1, 2),
            ],
        )
        cases = [
            [],
            [pi_msg("2026-12-17T09:00:00Z", role="user", content="x")],
            [pi_msg("2026-12-17T08:26:59Z", pi_usage(1, 2, 3, 4))],
            [pi_msg(END, pi_usage(1, 2, 3, 4))],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                path = self.write_rows(f"pi_empty_{index}.jsonl", rows)
                self.assert_cli_error(
                    ["--codex", codex, "--pi", path, "--start", START, "--end", END]
                )

    def test_pi_rejects_malformed_usage_without_echo(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 1, 0, 1),
                codex_row("2026-12-17T09:00:00Z", 2, 1, 2),
            ],
        )
        bad_usage = {
            "input": 1,
            "cacheRead": 2,
            "cacheWrite": 3,
        }
        cases = [
            [pi_msg(START, bad_usage, content="SECRET_PI")],
            [pi_msg(START, pi_usage(1, -1, 3, 4), content="SECRET_PI")],
            [pi_msg(START, pi_usage(1, True, 3, 4), content="SECRET_PI")],
            [pi_msg("2026-12-17T08:27:00", pi_usage(1, 2, 3, 4), content="SECRET_PI")],
            [
                {
                    "timestamp": START,
                    "type": "message",
                    "message": {"role": 7, "content": "SECRET_PI"},
                }
            ],
            ['{"timestamp":"2026-12-17T08:27:00Z","secret":"SECRET_PI"'],
        ]
        for index, rows in enumerate(cases):
            with self.subTest(index=index):
                path = self.write_rows(f"pi_bad_{index}.jsonl", rows)
                self.assert_cli_error(
                    ["--codex", codex, "--pi", path, "--start", START, "--end", END],
                    "SECRET_PI",
                )

    def test_argument_validation_and_naive_times(self) -> None:
        codex = self.write_rows(
            "codex.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 1, 0, 1),
                codex_row("2026-12-17T09:00:00Z", 2, 1, 2),
            ],
        )
        self.assert_cli_error(["--start", START, "--end", END])
        self.assert_cli_error(["--codex", SCRIPT, "--codex", SCRIPT, "--start", START, "--end", END])
        self.assert_cli_error(
            [
                "--codex", codex,
                "--start", "2026-12-17T08:27:00",
                "--end", END,
            ]
        )
        self.assert_cli_error(["--codex", codex, "--start", START, "--end", START])
        self.assert_cli_error(["--codex", codex, "--start", END, "--end", START])
        self.assert_cli_error(["--codex", str(self.dir / "missing.jsonl"), "--start", START, "--end", END])
        self.assert_cli_error(["--codex", codex, "--start", START])



TASK = "demo-task"
T_START = "2026-12-17T08:27:00Z"
T_END = "2026-12-17T10:12:00Z"


def manifest_doc(
    workers: dict,
    *,
    phases: list[dict] | None = None,
    name: str = TASK,
    started_at: str = T_START,
    ended_at: str | None = T_END,
    codex: str | None = None,
    codex_thread_id: str | None = "thread-one",
) -> dict:
    return {
        "name": name,
        "started_at": started_at,
        "ended_at": ended_at,
        "codex": codex,
        "codex_thread_id": codex_thread_id,
        "phases": phases if phases is not None else [{"name": "dispatch", "started_at": started_at}],
        "workers": workers,
    }


def attempt(kind: str, start: str, end: str, exit_code: int = 0, log: str | None = None) -> dict:
    return {
        "kind": kind,
        "started_at": start,
        "ended_at": end,
        "exit_code": exit_code,
        "log": log,
    }


class TaskUsageCliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "home"
        self.project = self.base / "project"
        self.home.mkdir()
        self.project.mkdir()
        self.task_dir = self.project / "tmp" / "pi" / "tasks" / TASK
        self.task_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_json(self, path: Path, data: object) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def write_rows(self, path: Path, rows: list[dict | str]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows)
        path.write_text(text, encoding="utf-8")
        return path

    def write_manifest(self, data: dict) -> Path:
        path = self.task_dir / "manifest.json"
        self.write_json(path, data)
        return path

    def pi_session(
        self,
        session_id: str,
        rows: list[dict | str],
        *,
        project: str = "project-a",
        filename: str | None = None,
    ) -> Path:
        name = filename or f"2026-12-17T08-00-00_{session_id}.jsonl"
        return self.write_rows(self.home / ".pi" / "agent" / "sessions" / project / name, rows)

    def codex_session(
        self,
        thread_id: str,
        rows: list[dict | str],
        *,
        subdir: str = "2026/12/17",
        filename: str | None = None,
    ) -> Path:
        name = filename or f"rollout-2026-12-17T08-00-00-{thread_id}.jsonl"
        return self.write_rows(self.home / ".codex" / "sessions" / subdir / name, rows)

    def run_cli(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def ok(self, args: list[str]) -> dict:
        result = self.run_cli(args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        parsed = json.loads(result.stdout)
        self.assertEqual(result.stdout.strip(), json.dumps(parsed, separators=(",", ":")))
        return parsed

    def cli_error(self, args: list[str]) -> str:
        result = self.run_cli(args)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr.strip())
        return result.stderr

    def test_resumed_thread_uses_independent_counters_and_phase_times(self) -> None:
        self.write_manifest(manifest_doc({}, phases=[
            {"name": "dispatch", "started_at": T_START},
            {"name": "integration", "started_at": "2026-12-17T09:00:00Z"},
        ]))
        original = self.codex_session("thread-one", [
            codex_row("2026-12-17T08:20:00Z", 100, 80, 10),
            codex_row(T_START, 120, 90, 15),
        ])
        suffix = "_01a28829-32b8-7a10-9014-c201529c6890"
        self.codex_session("thread-one" + suffix, [
            {"timestamp": "2026-12-17T08:59:00Z", "type": "session_meta",
             "payload": {"id": "thread-one", "timestamp": "2026-12-17T08:59:00Z"}},
            codex_row("2026-12-17T09:00:00Z", 8, 2, 3),
            codex_row("2026-12-17T09:30:00Z", 10, 3, 4),
            codex_row(T_END, 99, 5, 7),
        ])
        self.codex_session("thread-one_other", ["not json"])
        args = ["--task", TASK, "--by-phase"]
        result = self.ok(args)
        self.assertTrue(result["complete"], result["diagnostics"])
        self.assertEqual(result["codex"]["totals"], {
            "uncached_input_tokens": 17, "cached_input_tokens": 13, "output_tokens": 9})
        self.assertEqual([p["codex"]["events"] for p in result["phases"]], [1, 2])
        self.assertEqual(self.ok(args + ["--codex", str(original)])["codex"]["events"], 1)
        self.codex_session("thread-one" + suffix, [], subdir="duplicate")
        self.assertEqual(self.ok(args)["codex"]["status"], "ambiguous")

    def test_resumed_alias_cannot_double_count_original(self) -> None:
        self.write_manifest(manifest_doc({}))
        original = self.codex_session("thread-one", [
            codex_row("2026-12-17T08:20:00Z", 100, 80, 10),
            codex_row(T_START, 120, 90, 15),
        ])
        alias = original.with_name(original.stem + "_01a28829-32b8-7a10-9014-c201529c6890.jsonl")
        alias.symlink_to(original)
        self.assertEqual(self.ok(["--task", TASK])["codex"]["status"], "ambiguous")

    def test_resumed_only_requires_baseline_for_existing_session(self) -> None:
        self.write_manifest(manifest_doc({}))
        self.codex_session("thread-one_01a28829-32b8-7a10-9014-c201529c6890", [
            codex_row(T_START, 10, 0, 5)])
        result = self.ok(["--task", TASK])
        self.assertEqual(result["codex"]["status"], "missing_baseline")

    def test_task_happy_path_workers_attempts_phases_and_takeover(self) -> None:
        thread_id = "thread-one"
        codex_rows = [
            {"timestamp": "2026-12-17T08:00:00Z", "type": "session_meta"},
            codex_row("2026-12-17T08:00:00Z", 100, 80, 10),
            codex_row("2026-12-17T08:26:00Z", 120, 90, 15),
            codex_row("2026-12-17T08:30:00Z", 150, 110, 25),
            codex_row("2026-12-17T09:00:00Z", 180, 130, 35),
            codex_row("2026-12-17T09:40:00Z", 220, 160, 45),
            codex_row("2026-12-17T10:00:00Z", 250, 180, 55),
            codex_row("2026-12-17T10:09:00Z", 290, 210, 70),
            codex_row(T_END, 350, 250, 90),
        ]
        codex_path = self.codex_session(thread_id, codex_rows)
        # Unrelated malformed/unrelated files must not be read during exact lookup.
        self.write_rows(codex_path.parent / "rollout-2026-12-17T08-00-00-other.jsonl", ["not json"])
        self.write_rows(codex_path.parent / "rollout-2026-12-17T08-00-00-other-thread-one.jsonl", ["not json"])
        self.write_rows(codex_path.parent / "notes.txt", ["not json"])

        alpha_rows = [
            pi_msg("2026-12-17T08:20:00Z", pi_usage(100, 100, 100, 100)),
            pi_msg("2026-12-17T08:30:00Z", pi_usage(10, 20, 30, 40)),
            pi_msg("2026-12-17T08:50:00Z", pi_usage(5, 6, 7, 8)),
            pi_msg("2026-12-17T09:00:00Z", role="user", content="SECRET_USER"),
            pi_msg("2026-12-17T09:35:00Z", pi_usage(1, 2, 3, 4)),
            pi_msg("2026-12-17T10:00:00Z", pi_usage(2, 3, 4, 5)),
            pi_msg("2026-12-17T10:10:00Z", pi_usage(3, 4, 5, 6)),
            pi_msg("2026-12-17T10:15:00Z", pi_usage(100, 100, 100, 100)),
        ]
        self.pi_session("sess-alpha", alpha_rows)
        self.pi_session(
            "sess-beta",
            [
                pi_msg("2026-12-17T08:32:00Z", pi_usage(7, 8, 9, 10)),
                pi_msg("2026-12-17T10:09:00Z", pi_usage(1, 1, 1, 1)),
            ],
            project="project-b",
        )
        self.write_rows(
            self.home / ".pi" / "agent" / "sessions" / "project-a" / "unrelated_sess-alpha-extra.jsonl",
            ["not json"],
        )
        self.write_rows(
            self.home / ".pi" / "agent" / "sessions" / "project-a" / "2026-12-17T08-00-00_other_sess-alpha.jsonl",
            ["not json"],
        )
        self.write_manifest(manifest_doc(
            {
                "alpha": {
                    "session_id": "sess-alpha",
                    "attempts": [
                        attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T08:45:00Z", 0, "tmp/a-start.log"),
                        attempt("retry", "2026-12-17T08:45:00Z", "2026-12-17T09:10:00Z", 0, "tmp/a-retry.log"),
                        attempt("followup", "2026-12-17T09:30:00Z", "2026-12-17T10:12:00Z", 0, "tmp/a-followup.log"),
                    ],
                },
                "beta": {
                    "session_id": "sess-beta",
                    "attempts": [
                        attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T08:40:00Z", 1, "tmp/b-start.log"),
                        attempt("followup", "2026-12-17T10:08:00Z", "2026-12-17T10:12:00Z", 0, "tmp/b-followup.log"),
                    ],
                },
            },
            phases=[
                {"name": "dispatch", "started_at": "2026-12-17T08:27:00Z"},
                {"name": "supervision", "started_at": "2026-12-17T08:57:00Z"},
                {"name": "acceptance", "started_at": "2026-12-17T09:27:00Z"},
                {"name": "integration", "started_at": "2026-12-17T09:57:00Z"},
                {"name": "takeover", "started_at": "2026-12-17T10:07:00Z"},
            ],
            codex_thread_id=thread_id,
        ))

        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertTrue(parsed["complete"])
        self.assertEqual(parsed["diagnostics"], [])
        self.assertEqual(parsed["elapsed_seconds"], 6300)
        self.assertEqual(parsed["ended_at"], T_END)
        self.assertEqual(parsed["pricing"], {"provided": False})

        codex = parsed["codex"]
        self.assertEqual(codex["status"], "ok")
        self.assertEqual(codex["resolved_from"], "thread_id")
        self.assertEqual(codex["path"], str(codex_path.resolve()))
        self.assertEqual(codex["totals"], {
            "uncached_input_tokens": 50,
            "cached_input_tokens": 120,
            "output_tokens": 55,
        })
        self.assertEqual(codex["first_delta"], {
            "uncached_input_tokens": 10,
            "cached_input_tokens": 20,
            "output_tokens": 10,
        })
        self.assertEqual(codex["subsequent_delta"], {
            "uncached_input_tokens": 40,
            "cached_input_tokens": 100,
            "output_tokens": 45,
        })
        self.assertEqual(codex["events"], 5)

        pi = parsed["pi"]
        self.assertEqual(pi["status"], "ok")
        self.assertEqual(pi["sessions"], 2)
        self.assertEqual(pi["sessions_expected"], 2)
        self.assertEqual(pi["totals"], {
            "input_tokens": 29,
            "cache_read_tokens": 44,
            "cache_write_tokens": 59,
            "output_tokens": 74,
        })
        alpha = pi["by_worker"]["alpha"]
        self.assertEqual(alpha["status"], "ok")
        self.assertEqual(alpha["messages"], 5)
        self.assertEqual(alpha["ignored_messages_outside_task"], 2)
        self.assertEqual(alpha["totals"], {
            "input_tokens": 21,
            "cache_read_tokens": 35,
            "cache_write_tokens": 49,
            "output_tokens": 63,
        })
        self.assertEqual([item["kind"] for item in alpha["attempts"]], ["start", "retry", "followup"])
        self.assertEqual(alpha["attempts"][0]["totals"], {
            "input_tokens": 10,
            "cache_read_tokens": 20,
            "cache_write_tokens": 30,
            "output_tokens": 40,
        })
        self.assertEqual(alpha["attempts"][1]["totals"], {
            "input_tokens": 5,
            "cache_read_tokens": 6,
            "cache_write_tokens": 7,
            "output_tokens": 8,
        })
        self.assertEqual(alpha["attempts"][2]["totals"], {
            "input_tokens": 6,
            "cache_read_tokens": 9,
            "cache_write_tokens": 12,
            "output_tokens": 15,
        })
        self.assertEqual(alpha["attempts"][2]["elapsed_seconds"], 2520)
        self.assertEqual(alpha["attempts"][2]["messages"], 3)
        self.assertEqual(alpha["outside_attempts"], {
            "messages": 0,
            "totals": {
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
            },
        })
        beta = pi["by_worker"]["beta"]
        self.assertEqual([item["kind"] for item in beta["attempts"]], ["start", "followup"])
        self.assertEqual(beta["attempts"][0]["exit_code"], 1)
        self.assertEqual(beta["totals"], {
            "input_tokens": 8,
            "cache_read_tokens": 9,
            "cache_write_tokens": 10,
            "output_tokens": 11,
        })

        phases = parsed["phases"]
        self.assertEqual([item["name"] for item in phases], [
            "dispatch", "supervision", "acceptance", "integration", "takeover",
        ])
        self.assertEqual([item["elapsed_seconds"] for item in phases], [1800, 1800, 1800, 600, 300])
        takeover = phases[-1]
        self.assertEqual(takeover["codex"]["events"], 1)
        self.assertEqual(takeover["codex"]["totals"], {
            "uncached_input_tokens": 10,
            "cached_input_tokens": 30,
            "output_tokens": 15,
        })
        self.assertEqual(takeover["pi"]["messages"], 2)
        self.assertEqual(takeover["pi"]["totals"], {
            "input_tokens": 4,
            "cache_read_tokens": 5,
            "cache_write_tokens": 6,
            "output_tokens": 7,
        })
        self.assertEqual(phases[3]["pi"]["totals"], {
            "input_tokens": 2,
            "cache_read_tokens": 3,
            "cache_write_tokens": 4,
            "output_tokens": 5,
        })
        for key in ("uncached_input_tokens", "cached_input_tokens", "output_tokens"):
            self.assertEqual(sum(phase["codex"]["totals"][key] for phase in phases), codex["totals"][key])
        for key in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
            self.assertEqual(sum(phase["pi"]["totals"][key] for phase in phases), pi["totals"][key])

    def test_explicit_codex_manifest_path_and_cli_override(self) -> None:
        manifest_codex = self.task_dir / "plan-rollout.jsonl"
        self.write_rows(manifest_codex, [
            codex_row("2026-12-17T08:00:00Z", 10, 5, 1),
            codex_row("2026-12-17T09:00:00Z", 20, 10, 4),
        ])
        override = self.base / "override.jsonl"
        self.write_rows(override, [
            codex_row("2026-12-17T08:00:00Z", 100, 50, 10),
            codex_row("2026-12-17T09:00:00Z", 130, 70, 25),
        ])
        self.write_manifest(manifest_doc(
            {},
            codex="tmp/pi/tasks/demo-task/plan-rollout.jsonl",
            codex_thread_id="thread-one",
        ))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertEqual(parsed["codex"]["resolved_from"], "manifest")
        self.assertEqual(parsed["codex"]["path"], str(manifest_codex.resolve()))
        self.assertEqual(parsed["codex"]["totals"]["uncached_input_tokens"], 5)
        self.assertEqual(parsed["pricing"], {"provided": False})

        parsed_override = self.ok(["--task", TASK, "--by-phase", "--codex", str(override)])
        self.assertEqual(parsed_override["codex"]["resolved_from"], "cli")
        self.assertEqual(parsed_override["codex"]["path"], str(override.resolve()))
        self.assertEqual(parsed_override["codex"]["totals"], {
            "uncached_input_tokens": 10,
            "cached_input_tokens": 20,
            "output_tokens": 15,
        })

    def test_other_usage_at_retry_and_phase_boundaries(self) -> None:
        boundary = "2026-12-17T09:00:00Z"
        self.codex_session("thread-one", [
            codex_row("2026-12-17T08:00:00Z", 0, 0, 0), codex_row(T_START, 1, 0, 1),
        ])
        row = dict(standalone(boundary, pi_usage(10, 1, 2, 3)), id="summary")
        self.pi_session("sess-retry", [
            row, pi_msg(T_START, pi_usage(7, 0, 0, 0)), row,
            standalone(T_END, pi_usage(99, 0, 0, 0)),
        ])
        self.write_manifest(manifest_doc({
            "worker": {"session_id": "sess-retry", "attempts": [
                attempt("start", T_START, boundary, 1), attempt("retry", boundary, T_END),
            ]},
        }, phases=[{"name": "dispatch", "started_at": T_START},
                   {"name": "supervision", "started_at": boundary}]))
        args = ["--task", TASK, "--by-phase"]
        report = self.ok(args)
        self.assertTrue(report["complete"], report["diagnostics"])
        pi = report["pi"]
        self.assertEqual(pi["totals_basis"], "assistant")
        worker = pi["by_worker"]["worker"]
        first, retry = worker["attempts"]
        early, late = [phase["pi"] for phase in report["phases"]]
        self.assertEqual(worker["ignored_messages_outside_task"], 0)
        self.assertEqual(retry["status"], "ok")
        for section in (first, early):
            self.assertNotIn("other_usage", section)
            self.assertEqual(section["totals"]["input_tokens"], 7)
        for section in (pi, worker, retry, late, late["by_worker"]["worker"]):
            self.assertEqual(section["duplicates_ignored"], 1)
            group, = section["other_usage"]
            self.assertEqual(group["records"], 1)
            self.assertEqual(group["totals"]["input_tokens"], 10)
        self.assertEqual(late["messages"], 0)
        self.assertEqual(retry["totals"]["input_tokens"], 0)
        prices = self.base / "prices.json"
        self.write_json(prices, {"codex": {"uncached_input": 1, "output": 1}, "pi": {"input": 1}})
        priced = self.ok([*args, "--prices", str(prices)])
        self.assertFalse(priced["complete"])
        self.assertIn("pi_other_usage_unpriced", [d["code"] for d in priced["diagnostics"]])
        self.assertEqual(priced["pricing"]["status"], "partial")
        self.assertAlmostEqual(priced["pricing"]["costs"]["pi"]["total"], 7e-6)
        self.assertIsNone(priced["pricing"]["costs"]["total"])
        self.assertAlmostEqual(priced["phases"][0]["costs"]["total"], 9e-6)
        self.assertIsNone(priced["phases"][1]["costs"]["total"])

    def test_standalone_only_in_gaps_and_overlapping_attempts(self) -> None:
        boundary = "2026-12-17T09:00:00Z"
        self.codex_session("thread-one", [
            codex_row("2026-12-17T08:00:00Z", 0, 0, 0), codex_row(boundary, 1, 0, 1),
        ])
        self.pi_session("sess-other", [
            standalone(T_START, {"totalTokens": 3}), standalone(boundary, {"totalTokens": 4}),
        ])
        self.write_manifest(manifest_doc({
            "worker": {"session_id": "sess-other", "attempts": [
                attempt("start", boundary, T_END), attempt("followup", boundary, T_END),
            ]},
        }, phases=[{"name": "dispatch", "started_at": boundary}]))
        report = self.ok(["--task", TASK, "--by-phase"])
        self.assertEqual({d["code"] for d in report["diagnostics"]},
                         {"pi_usage_outside_attempts", "pi_usage_outside_phases", "attempt_overlap"})
        pi = report["pi"]
        worker = pi["by_worker"]["worker"]
        self.assertEqual(worker["status"], "ok")
        self.assertEqual(worker["messages"], 0)
        self.assertEqual(pi["other_usage"][0]["totals"]["total_tokens"], 7)
        for section in (pi["unphased"], worker["outside_attempts"]):
            self.assertEqual(section["other_usage"][0]["totals"]["total_tokens"], 3)
        first, second = worker["attempts"]
        self.assertEqual(first["other_usage"][0]["totals"]["total_tokens"], 4)
        self.assertNotIn("other_usage", second)
        self.assertEqual(second["status"], "empty")

    def test_prices_per_million_and_missing_rate_without_defaults(self) -> None:
        self.write_rows(
            self.home / ".codex" / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T08-00-00-thread-one.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 0, 0, 0),
                codex_row("2026-12-17T09:00:00Z", 2_000_000, 1_000_000, 500_000),
            ],
        )
        self.pi_session("sess-price", [
            pi_msg("2026-12-17T09:10:00Z", pi_usage(1_000_000, 2_000_000, 500_000, 3_000_000)),
        ])
        self.write_manifest(manifest_doc({
            "price-worker": {
                "session_id": "sess-price",
                "attempts": [attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T10:00:00Z")],
            },
        }, phases=[
            {"name": "dispatch", "started_at": "2026-12-17T08:27:00Z"},
            {"name": "takeover", "started_at": "2026-12-17T09:00:00Z"},
        ]))
        prices_path = self.base / "prices.json"
        self.write_json(prices_path, {
            "currency": "USD",
            "codex": {"uncached_input": 2.0, "cached_input": 0.5, "output": 10.0},
            "pi": {"input": 0.25, "cache_read": 0.1, "cache_write": 0.2, "output": 1.5},
        })
        parsed = self.ok(["--task", TASK, "--by-phase", "--prices", str(prices_path)])
        self.assertTrue(parsed["complete"])
        pricing = parsed["pricing"]
        self.assertEqual(pricing["provided"], True)
        self.assertEqual(pricing["status"], "ok")
        self.assertEqual(pricing["unit"], "per_million_tokens")
        self.assertAlmostEqual(pricing["costs"]["codex"]["uncached_input"], 2.0)
        self.assertAlmostEqual(pricing["costs"]["codex"]["cached_input"], 0.5)
        self.assertAlmostEqual(pricing["costs"]["codex"]["output"], 5.0)
        self.assertAlmostEqual(pricing["costs"]["codex"]["total"], 7.5)
        self.assertAlmostEqual(pricing["costs"]["pi"]["input"], 0.25)
        self.assertAlmostEqual(pricing["costs"]["pi"]["cache_read"], 0.2)
        self.assertAlmostEqual(pricing["costs"]["pi"]["cache_write"], 0.1)
        self.assertAlmostEqual(pricing["costs"]["pi"]["output"], 4.5)
        self.assertAlmostEqual(pricing["costs"]["pi"]["total"], 5.05)
        self.assertAlmostEqual(pricing["costs"]["total"], 12.55)
        self.assertAlmostEqual(parsed["phases"][1]["costs"]["total"], 12.55)

        partial_prices = self.base / "prices-partial.json"
        self.write_json(partial_prices, {
            "per_million": {
                "codex": {"uncached_input_tokens": 2.0, "cached_input_tokens": 0.5, "output_tokens": 10.0},
                "pi": {"input_tokens": 0.25, "cache_read_tokens": 0.1, "output_tokens": 1.5},
            },
        })
        parsed_partial = self.ok(["--task", TASK, "--by-phase", "--prices", str(partial_prices)])
        self.assertFalse(parsed_partial["complete"])
        self.assertEqual(parsed_partial["pricing"]["status"], "partial")
        self.assertIsNone(parsed_partial["pricing"]["costs"]["pi"]["cache_write"])
        self.assertIsNone(parsed_partial["pricing"]["costs"]["pi"]["total"])
        self.assertIsNone(parsed_partial["pricing"]["costs"]["total"])
        self.assertAlmostEqual(parsed_partial["pricing"]["costs"]["codex"]["total"], 7.5)
        self.assertIn("missing_price_rate", [diag["code"] for diag in parsed_partial["diagnostics"]])

        bad_prices = self.base / "bad-prices.json"
        self.write_json(bad_prices, {"codex": {"uncached_input": -1}})
        self.cli_error(["--task", TASK, "--prices", str(bad_prices)])

    def test_missing_and_ambiguous_sessions_report_partial_data(self) -> None:
        self.write_manifest(manifest_doc({
            "ghost": {
                "session_id": "missing-session",
                "attempts": [attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T08:40:00Z")],
            },
            "twins": {
                "session_id": "twin-session",
                "attempts": [attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T08:40:00Z")],
            },
        }, phases=[
            {"name": "dispatch", "started_at": "2026-12-17T08:27:00Z"},
            {"name": "takeover", "started_at": "2026-12-17T09:30:00Z"},
        ], codex="missing-rollout.jsonl"))
        self.pi_session("twin-session", [pi_msg("2026-12-17T08:30:00Z", pi_usage(1, 2, 3, 4))], project="p1")
        self.pi_session("twin-session", [pi_msg("2026-12-17T08:31:00Z", pi_usage(1, 2, 3, 4))], project="p2")
        self.pi_session("missing-session-extra", [pi_msg("2026-12-17T08:30:00Z", pi_usage(9, 9, 9, 9))])
        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertFalse(parsed["complete"])
        codes = {diag["code"] for diag in parsed["diagnostics"]}
        self.assertIn("codex_missing_file", codes)
        self.assertIn("pi_session_missing", codes)
        self.assertIn("pi_session_ambiguous", codes)
        self.assertEqual(parsed["codex"]["status"], "missing_file")
        self.assertIsNone(parsed["codex"]["totals"])
        self.assertEqual(parsed["pi"]["status"], "unavailable")
        self.assertEqual(parsed["pi"]["sessions"], 0)
        self.assertEqual(parsed["pi"]["totals"], {
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
        })
        ghost = parsed["pi"]["by_worker"]["ghost"]
        self.assertEqual(ghost["status"], "missing_session")
        self.assertIsNone(ghost["totals"])
        self.assertEqual(ghost["attempts"][0]["status"], "missing_session")
        self.assertIsNone(ghost["attempts"][0]["totals"])
        twins = parsed["pi"]["by_worker"]["twins"]
        self.assertEqual(twins["status"], "ambiguous_session")
        self.assertEqual(len(twins["candidates"]), 2)
        self.assertEqual(parsed["phases"][0]["codex"]["status"], "missing_file")
        self.assertIsNone(parsed["phases"][0]["codex"]["totals"])
        prices = self.base / "prices.json"
        self.write_json(prices, {"pi": {"input": 2}})
        priced = self.ok(["--task", TASK, "--by-phase", "--prices", str(prices)])
        self.assertIsNone(priced["pricing"]["costs"]["pi"])
        self.assertIsNone(priced["phases"][0]["costs"]["pi"])

    def test_codex_missing_baseline_and_malformed_counter(self) -> None:
        no_baseline = self.base / "codex-no-baseline.jsonl"
        self.write_rows(no_baseline, [codex_row("2026-12-17T09:00:00Z", 10, 5, 1)])
        self.write_manifest(manifest_doc({}, codex=str(no_baseline)))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertFalse(parsed["complete"])
        self.assertEqual(parsed["codex"]["status"], "missing_baseline")
        self.assertIsNone(parsed["codex"]["totals"])
        self.assertIn("codex_missing_baseline", [diag["code"] for diag in parsed["diagnostics"]])

        decreasing = self.base / "codex-decreasing.jsonl"
        self.write_rows(decreasing, [
            codex_row("2026-12-17T08:00:00Z", 100, 50, 10),
            codex_row("2026-12-17T09:00:00Z", 90, 50, 10),
        ])
        self.write_manifest(manifest_doc({}, codex=str(decreasing)))
        self.cli_error(["--task", TASK, "--by-phase"])

    def test_overlapping_attempts_and_outside_usage_not_double_counted(self) -> None:
        self.write_rows(
            self.home / ".codex" / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T08-00-00-thread-one.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 0, 0, 0),
                codex_row("2026-12-17T09:00:00Z", 10, 4, 2),
            ],
        )
        self.pi_session("sess-overlap", [
            pi_msg("2026-12-17T08:40:00Z", pi_usage(1, 1, 1, 1)),
            pi_msg("2026-12-17T08:55:00Z", pi_usage(2, 2, 2, 2)),
            pi_msg("2026-12-17T09:10:00Z", pi_usage(3, 3, 3, 3)),
            pi_msg("2026-12-17T09:30:00Z", pi_usage(4, 4, 4, 4)),
        ])
        self.write_manifest(manifest_doc({
            "worker": {
                "session_id": "sess-overlap",
                "attempts": [
                    attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T09:00:00Z"),
                    attempt("retry", "2026-12-17T08:50:00Z", "2026-12-17T09:20:00Z"),
                    attempt("followup", "2026-12-17T09:20:00Z", "2026-12-17T09:25:00Z"),
                ],
            },
        }))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        codes = [diag["code"] for diag in parsed["diagnostics"]]
        self.assertIn("attempt_overlap", codes)
        self.assertIn("pi_usage_outside_attempts", codes)
        self.assertFalse(parsed["complete"])
        worker = parsed["pi"]["by_worker"]["worker"]
        self.assertEqual(worker["totals"], {
            "input_tokens": 10,
            "cache_read_tokens": 10,
            "cache_write_tokens": 10,
            "output_tokens": 10,
        })
        self.assertEqual(worker["attempts"][0]["totals"]["input_tokens"], 3)
        self.assertEqual(worker["attempts"][1]["totals"]["input_tokens"], 3)
        self.assertEqual(worker["attempts"][2]["messages"], 0)
        self.assertEqual(worker["outside_attempts"]["totals"]["input_tokens"], 4)
        attempt_sum = sum(item["totals"]["input_tokens"] for item in worker["attempts"])
        self.assertEqual(attempt_sum + worker["outside_attempts"]["totals"]["input_tokens"], 10)
        self.assertEqual(parsed["pi"]["totals"]["input_tokens"], 10)

    def test_repeated_phases_and_zero_duration_adjacent_phase(self) -> None:
        self.write_rows(
            self.home / ".codex" / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T08-00-00-thread-one.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 0, 0, 0),
                codex_row("2026-12-17T08:30:00Z", 10, 4, 2),
                codex_row("2026-12-17T08:45:00Z", 20, 8, 4),
                codex_row("2026-12-17T08:55:00Z", 30, 12, 6),
                codex_row("2026-12-17T09:00:00Z", 40, 16, 8),
            ],
        )
        self.pi_session("sess-repeat", [
            pi_msg("2026-12-17T08:30:00Z", pi_usage(1, 1, 1, 1)),
            pi_msg("2026-12-17T08:45:00Z", pi_usage(2, 2, 2, 2)),
            pi_msg("2026-12-17T08:55:00Z", pi_usage(3, 3, 3, 3)),
            pi_msg("2026-12-17T09:00:00Z", pi_usage(4, 4, 4, 4)),
            pi_msg("2026-12-17T09:30:00Z", pi_usage(5, 5, 5, 5)),
        ])
        self.write_manifest(manifest_doc({
            "worker": {
                "session_id": "sess-repeat",
                "attempts": [attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T10:00:00Z")],
            },
        }, phases=[
            {"name": "dispatch", "started_at": "2026-12-17T08:27:00Z"},
            {"name": "acceptance", "started_at": "2026-12-17T08:40:00Z"},
            {"name": "supervision", "started_at": "2026-12-17T08:50:00Z"},
            {"name": "takeover", "started_at": "2026-12-17T09:00:00Z"},
            {"name": "acceptance", "started_at": "2026-12-17T09:00:00Z"},
        ]))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertTrue(parsed["complete"])
        self.assertEqual(parsed["diagnostics"], [])
        phases = parsed["phases"]
        self.assertEqual([phase["name"] for phase in phases], [
            "dispatch", "acceptance", "supervision", "takeover", "acceptance",
        ])
        self.assertEqual([phase["elapsed_seconds"] for phase in phases], [780, 600, 600, 0, 4320])
        self.assertEqual([phase["codex"]["events"] for phase in phases], [1, 1, 1, 0, 1])
        self.assertEqual([phase["pi"]["totals"]["input_tokens"] for phase in phases], [1, 2, 3, 0, 9])
        self.assertEqual(phases[1]["codex"]["totals"], {
            "uncached_input_tokens": 6,
            "cached_input_tokens": 4,
            "output_tokens": 2,
        })
        self.assertEqual(phases[4]["codex"]["totals"], {
            "uncached_input_tokens": 6,
            "cached_input_tokens": 4,
            "output_tokens": 2,
        })
        self.assertEqual(phases[3]["codex"]["totals"], {
            "uncached_input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
        })
        self.assertEqual(phases[3]["pi"]["totals"]["input_tokens"], 0)
        acceptance_codex = sum(
            phase["codex"]["totals"]["uncached_input_tokens"]
            for phase in phases
            if phase["name"] == "acceptance"
        )
        self.assertEqual(acceptance_codex, 12)
        acceptance_pi = sum(
            phase["pi"]["totals"]["input_tokens"]
            for phase in phases
            if phase["name"] == "acceptance"
        )
        self.assertEqual(acceptance_pi, 11)
        for key in ("uncached_input_tokens", "cached_input_tokens", "output_tokens"):
            self.assertEqual(sum(phase["codex"]["totals"][key] for phase in phases), parsed["codex"]["totals"][key])
        for key in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"):
            self.assertEqual(sum(phase["pi"]["totals"][key] for phase in phases), parsed["pi"]["totals"][key])
        self.assertEqual(parsed["codex"]["totals"], {
            "uncached_input_tokens": 24,
            "cached_input_tokens": 16,
            "output_tokens": 8,
        })
        self.assertEqual(parsed["pi"]["totals"]["input_tokens"], 15)

    def test_usage_before_first_phase_is_unphased(self) -> None:
        self.write_rows(
            self.home / ".codex" / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T08-00-00-thread-one.jsonl",
            [
                codex_row("2026-12-17T08:00:00Z", 0, 0, 0),
                codex_row("2026-12-17T08:28:00Z", 10, 4, 2),
                codex_row("2026-12-17T09:00:00Z", 20, 8, 4),
            ],
        )
        self.pi_session("sess-unphased", [
            pi_msg("2026-12-17T08:28:00Z", pi_usage(1, 1, 1, 1)),
            pi_msg("2026-12-17T09:00:00Z", pi_usage(2, 2, 2, 2)),
        ])
        self.write_manifest(manifest_doc({
            "worker": {
                "session_id": "sess-unphased",
                "attempts": [attempt("start", "2026-12-17T08:27:00Z", "2026-12-17T09:10:00Z")],
            },
        }, phases=[
            {"name": "dispatch", "started_at": "2026-12-17T08:30:00Z"},
            {"name": "takeover", "started_at": "2026-12-17T09:00:00Z"},
        ]))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        codes = [diag["code"] for diag in parsed["diagnostics"]]
        self.assertIn("codex_usage_outside_phases", codes)
        self.assertIn("pi_usage_outside_phases", codes)
        self.assertEqual(parsed["codex"]["totals"]["uncached_input_tokens"], 12)
        self.assertEqual(parsed["codex"]["unphased"]["totals"]["uncached_input_tokens"], 6)
        self.assertEqual(parsed["pi"]["totals"]["input_tokens"], 3)
        self.assertEqual(parsed["pi"]["unphased"]["totals"]["input_tokens"], 1)
        self.assertEqual(parsed["phases"][0]["pi"]["totals"]["input_tokens"], 0)
        self.assertEqual(parsed["phases"][1]["pi"]["totals"]["input_tokens"], 2)

    def test_null_ended_at_is_incomplete_but_supported(self) -> None:
        self.write_rows(
            self.home / ".codex" / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T08-00-00-thread-one.jsonl",
            [
                codex_row("2019-12-31T23:00:00Z", 0, 0, 0),
                codex_row("2020-01-01T00:00:05Z", 10, 4, 2),
            ],
        )
        self.pi_session("sess-live", [pi_msg("2020-01-01T00:00:10Z", pi_usage(1, 2, 3, 4))])
        self.write_manifest(manifest_doc({
            "live": {
                "session_id": "sess-live",
                "attempts": [attempt("start", "2020-01-01T00:00:00Z", "2020-01-01T00:00:20Z")],
            },
        }, started_at="2020-01-01T00:00:00Z", ended_at=None, phases=[
            {"name": "dispatch", "started_at": "2020-01-01T00:00:00Z"},
        ]))
        parsed = self.ok(["--task", TASK, "--by-phase"])
        self.assertIsNone(parsed["ended_at"])
        self.assertFalse(parsed["complete"])
        self.assertGreater(parsed["elapsed_seconds"], 0)
        self.assertIn("task_not_finished", [diag["code"] for diag in parsed["diagnostics"]])
        self.assertEqual(parsed["codex"]["totals"]["uncached_input_tokens"], 6)
        self.assertEqual(parsed["pi"]["totals"]["input_tokens"], 1)

    def test_manifest_mismatches_and_duplicate_session_ids_rejected(self) -> None:
        self.write_manifest(manifest_doc({}, name="other-task"))
        self.cli_error(["--task", TASK, "--by-phase"])
        self.write_manifest(manifest_doc({}, phases=[
            {"name": "supervision", "started_at": "2026-12-17T08:30:00Z"},
            {"name": "dispatch", "started_at": "2026-12-17T08:27:00Z"},
        ]))
        self.cli_error(["--task", TASK, "--by-phase"])
        self.write_manifest(manifest_doc({}, phases=[
            {"name": "unknown", "started_at": "2026-12-17T08:27:00Z"},
        ]))
        self.cli_error(["--task", TASK, "--by-phase"])
        self.write_manifest(manifest_doc({
            "one": {"session_id": "same-id", "attempts": []},
            "two": {"session_id": "same-id", "attempts": []},
        }))
        self.cli_error(["--task", TASK, "--by-phase"])
        self.cli_error(["--task", "../escape", "--by-phase"])
        self.cli_error(["--by-phase"])
        self.cli_error(["--task", TASK, "--start", T_START, "--end", T_END])
        self.cli_error(["--task", TASK, "--pi", str(SCRIPT)])

if __name__ == "__main__":
    unittest.main()
