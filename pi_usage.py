#!/usr/bin/env python3
"""Measure local Codex/Pi token usage from explicit JSONL files or task manifests."""

from __future__ import annotations

import argparse, json, math, os, re, sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

class UsageError(Exception):
    pass

def _parse_ts(value: object, where: str) -> datetime:
    if not isinstance(value, str):
        raise UsageError(f"invalid timestamp in {where}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise UsageError(f"invalid timestamp in {where}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise UsageError(f"timezone required in {where}")
    return parsed

def _iter_jsonl(path: str, label: str):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                where = f"{label} line {line_no}"
                try:
                    record = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise UsageError(f"malformed JSON in {where}") from exc
                if not isinstance(record, dict):
                    raise UsageError(f"invalid record in {where}")
                yield record, _parse_ts(record.get("timestamp"), where), where
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"cannot read {label} file") from exc

def _obj(value: object, where: str, name: str) -> dict:
    if not isinstance(value, dict):
        raise UsageError(f"invalid {name} in {where}")
    return value

def _count(value: object, where: str, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UsageError(f"invalid {name} in {where}")
    return value

def _parse_codex(path: str, start: datetime, end: datetime) -> dict[str, object]:
    events, baseline_seen, missing_baseline = _scan_codex(path, start, end)
    if not baseline_seen or missing_baseline:
        raise UsageError("no prior Codex counter before start")
    if not events:
        raise UsageError("no Codex usage within window")
    names = ("uncached_input_tokens", "cached_input_tokens", "output_tokens")
    totals = [sum(entry[1][index] for entry in events) for index in range(3)]
    first = events[0][1]
    result = dict(zip(names, totals))
    result["first_in_window_delta"] = dict(zip(names, first))
    return result


def _parse_pi(path: str, start: datetime, end: datetime) -> list[int]:
    totals = [0, 0, 0, 0]
    in_window = False
    for timestamp, values in _parse_pi_entries(Path(path)):
        if start <= timestamp < end:
            totals = [total + value for total, value in zip(totals, values)]
            in_window = True
    if not in_window:
        raise UsageError("empty Pi session in window")
    return totals


PHASES = ("dispatch", "supervision", "acceptance", "integration", "takeover")
ATTEMPT_KINDS = ("start", "retry", "followup")
TOKEN_NAMES = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
CODEX_NAMES = ("uncached_input_tokens", "cached_input_tokens", "output_tokens")
CODEX_COST_SPEC = (
    ("uncached_input", "uncached_input_tokens"),
    ("cached_input", "cached_input_tokens"),
    ("output", "output_tokens"),
)
PI_COST_SPEC = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("output", "output_tokens"),
)
CODEX_RATE_ALIASES = {
    "uncached_input": ("uncached_input", "uncached_input_tokens", "uncached"),
    "cached_input": ("cached_input", "cached_input_tokens", "cached"),
    "output": ("output", "output_tokens"),
}
PI_RATE_ALIASES = {
    "input": ("input", "input_tokens"),
    "cache_read": ("cache_read", "cache_read_tokens", "cacheRead"),
    "cache_write": ("cache_write", "cache_write_tokens", "cacheWrite"),
    "output": ("output", "output_tokens"),
}


def _diag(diags: list[dict[str, str]], severity: str, code: str, message: str) -> None:
    diags.append({"severity": severity, "code": code, "message": message})


def _fmt_ts(value: datetime) -> str:
    value = value.astimezone(timezone.utc)
    if value.microsecond:
        return value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _elapsed(start: datetime, end: datetime) -> int | float:
    value = (end - start).total_seconds()
    if float(value).is_integer():
        return int(value)
    return round(value, 6)


def _validate_task_name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
        raise UsageError("invalid --task name")
    return value


def _safe_component(value: object, where: str, what: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise UsageError(f"invalid {what} in {where}")
    if value in (".", ".."):
        raise UsageError(f"invalid {what} in {where}")
    if any(ord(ch) < 32 or ch in "/\\\0*?[]" for ch in value):
        raise UsageError(f"invalid {what} in {where}")
    return value


def _normalize_ts(value: object, where: str) -> datetime:
    return _parse_ts(value, where).astimezone(timezone.utc)


def _require_mapping(value: object, where: str, what: str) -> dict:
    if not isinstance(value, dict):
        raise UsageError(f"invalid {what} in {where}")
    return value


def _load_task_manifest(root: Path, task: str, now: datetime) -> dict:
    path = root / "tmp" / "pi" / "tasks" / task / "manifest.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError("cannot read task manifest") from exc
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UsageError("malformed task manifest") from exc
    data = _require_mapping(data, "task manifest", "task manifest")

    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise UsageError("invalid manifest name")
    if name != task:
        raise UsageError(f"manifest name {name!r} does not match --task {task!r}")

    started = _normalize_ts(data.get("started_at"), "manifest started_at")
    if "ended_at" not in data:
        raise UsageError("missing ended_at in manifest")
    ended_raw = data.get("ended_at")
    ended = None if ended_raw is None else _normalize_ts(ended_raw, "manifest ended_at")
    if ended is not None and ended <= started:
        raise UsageError("manifest ended_at must be after started_at")
    effective_end = ended if ended is not None else now
    if effective_end < started:
        raise UsageError("task end is before started_at")

    codex = data.get("codex")
    if codex is not None and (not isinstance(codex, str) or not codex):
        raise UsageError("invalid codex path in manifest")
    thread = data.get("codex_thread_id")
    if thread is not None:
        thread = _safe_component(thread, "manifest codex_thread_id", "codex_thread_id")

    phases_raw = data.get("phases")
    if not isinstance(phases_raw, list):
        raise UsageError("invalid phases in manifest")
    phases: list[dict[str, object]] = []
    previous_ts: datetime | None = None
    for index, item in enumerate(phases_raw):
        where = f"manifest phases[{index}]"
        item = _require_mapping(item, where, "phase")
        phase_name = item.get("name")
        if not isinstance(phase_name, str) or phase_name not in PHASES:
            raise UsageError(f"invalid phase name in {where}")
        phase_ts = _normalize_ts(item.get("started_at"), f"{where} started_at")
        if phase_ts < started:
            raise UsageError(f"phase {phase_name} starts before task started_at")
        if phase_ts > effective_end:
            raise UsageError(f"phase {phase_name} starts after task end")
        if previous_ts is not None and phase_ts < previous_ts:
            raise UsageError("phase change points must be in chronological order")
        previous_ts = phase_ts
        phases.append({"name": phase_name, "started_at": phase_ts})

    workers_raw = data.get("workers")
    if not isinstance(workers_raw, dict):
        raise UsageError("invalid workers in manifest")
    workers: list[dict[str, object]] = []
    seen_sessions: dict[str, str] = {}
    for worker_name, worker_obj in workers_raw.items():
        if not isinstance(worker_name, str) or not worker_name or any(ord(ch) < 32 for ch in worker_name):
            raise UsageError("invalid worker name in manifest")
        worker_obj = _require_mapping(worker_obj, f"worker {worker_name}", "worker")
        session_id = _safe_component(worker_obj.get("session_id"), f"worker {worker_name}", "session_id")
        if session_id in seen_sessions:
            raise UsageError(
                f"duplicate Pi session_id {session_id!r} for workers {seen_sessions[session_id]!r} and {worker_name!r}"
            )
        seen_sessions[session_id] = worker_name
        attempts_raw = worker_obj.get("attempts")
        if not isinstance(attempts_raw, list):
            raise UsageError(f"invalid attempts for worker {worker_name}")
        attempts: list[dict[str, object]] = []
        for index, attempt_obj in enumerate(attempts_raw):
            where = f"worker {worker_name} attempts[{index}]"
            attempt_obj = _require_mapping(attempt_obj, where, "attempt")
            kind = attempt_obj.get("kind")
            if not isinstance(kind, str) or kind not in ATTEMPT_KINDS:
                raise UsageError(f"invalid attempt kind in {where}")
            a_start = _normalize_ts(attempt_obj.get("started_at"), f"{where} started_at")
            a_end = _normalize_ts(attempt_obj.get("ended_at"), f"{where} ended_at")
            if a_end < a_start:
                raise UsageError(f"attempt ended_at before started_at in {where}")
            exit_code = attempt_obj.get("exit_code")
            if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
                raise UsageError(f"invalid exit_code in {where}")
            log = attempt_obj.get("log")
            if log is not None and not isinstance(log, str):
                raise UsageError(f"invalid log path in {where}")
            attempts.append({
                "kind": kind,
                "started_at": a_start,
                "ended_at": a_end,
                "exit_code": exit_code,
                "log": log,
            })
        workers.append({"name": worker_name, "session_id": session_id, "attempts": attempts})

    return {
        "name": name,
        "started_at": started,
        "ended_at": ended,
        "effective_end": effective_end,
        "codex": codex,
        "codex_thread_id": thread,
        "phases": phases,
        "workers": workers,
    }


def _iter_candidate_files(base: Path):
    if not base.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _resolve_pi_session(home: Path, session_id: str) -> list[Path]:
    base = home / ".pi" / "agent" / "sessions"
    matches = []
    for path in _iter_candidate_files(base):
        name = path.name
        if not name.endswith(".jsonl") or "_" not in name or not path.is_file():
            continue
        # Standard Pi storage is <prefix>_<session_id>.jsonl; split the first
        # underscore so a different ID that merely ends with this ID cannot match.
        prefix, rest = name[:-len(".jsonl")].split("_", 1)
        if prefix and rest == session_id:
            matches.append(path)
    return sorted(matches)


_CODEX_TIMED_NAME = re.compile(r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(?P<id>.+)\.jsonl$")


def _resolve_codex_session(home: Path, thread_id: str) -> list[Path]:
    base = home / ".codex" / "sessions"
    matches = []
    for path in _iter_candidate_files(base):
        name = path.name
        if not name.startswith("rollout-") or not name.endswith(".jsonl") or not path.is_file():
            continue
        timed = _CODEX_TIMED_NAME.match(name)
        if timed is not None:
            matched = timed.group("id") == thread_id
        else:
            exact = "rollout-" + thread_id + ".jsonl"
            suffix = "-" + thread_id + ".jsonl"
            matched = name == exact or (name.endswith(suffix) and len(name) > len(suffix))
        if matched:
            matches.append(path)
    return sorted(matches)


def _scan_codex(path: str | Path, start: datetime, end: datetime) -> tuple[list[tuple[datetime, tuple[int, int, int]]], bool, bool]:
    previous = None
    baseline_seen = False
    missing_baseline = False
    events: list[tuple[datetime, tuple[int, int, int]]] = []
    for record, timestamp, where in _iter_jsonl(str(path), "Codex"):
        if record.get("type") != "event_msg":
            continue
        payload = _obj(record.get("payload"), where, "payload")
        if payload.get("type") != "token_count":
            continue
        if "info" in payload and payload["info"] is None:
            continue
        info = _obj(payload.get("info"), where, "token info")
        usage = _obj(info.get("total_token_usage"), where, "total_token_usage")
        input_tokens = _count(usage.get("input_tokens"), where, "input_tokens")
        cached = _count(usage.get("cached_input_tokens"), where, "cached_input_tokens")
        output = _count(usage.get("output_tokens"), where, "output_tokens")
        if cached > input_tokens:
            raise UsageError(f"cached_input_tokens exceeds input_tokens in {where}")
        current = (input_tokens, cached, output, input_tokens - cached)
        if previous is not None and any(a < b for a, b in zip(current, previous)):
            raise UsageError(f"decreasing token counter in {where}")
        if timestamp < start:
            baseline_seen = True
        elif timestamp < end:
            if previous is None:
                missing_baseline = True
            else:
                delta = tuple(a - b for a, b in zip(current, previous))
                if any(value < 0 for value in delta):
                    raise UsageError(f"decreasing token counter in {where}")
                events.append((timestamp.astimezone(timezone.utc), (delta[3], delta[1], delta[2])))
        previous = current
    return events, baseline_seen, missing_baseline


def _parse_pi_entries(path: Path) -> list[tuple[datetime, tuple[int, int, int, int]]]:
    entries: list[tuple[datetime, tuple[int, int, int, int]]] = []
    for record, timestamp, where in _iter_jsonl(str(path), "Pi session"):
        if record.get("type") != "message":
            continue
        message = _obj(record.get("message"), where, "message")
        role = message.get("role")
        if not isinstance(role, str):
            raise UsageError(f"invalid message role in {where}")
        if role != "assistant":
            continue
        usage = _obj(message.get("usage"), where, "message usage")
        values = (
            _count(usage.get("input"), where, "input"),
            _count(usage.get("cacheRead"), where, "cacheRead"),
            _count(usage.get("cacheWrite"), where, "cacheWrite"),
            _count(usage.get("output"), where, "output"),
        )
        entries.append((timestamp.astimezone(timezone.utc), values))
    return entries


def _codex_delta_dict(values: tuple[int, int, int] | list[int]) -> dict[str, int]:
    return dict(zip(CODEX_NAMES, values))


def _pi_totals_dict(values: tuple[int, int, int, int] | list[int]) -> dict[str, int]:
    return dict(zip(TOKEN_NAMES, values))


def _codex_stats_from_selected(selected: list[tuple[datetime, tuple[int, int, int]]]) -> dict[str, object]:
    if not selected:
        return {
            "events": 0,
            "totals": _codex_delta_dict((0, 0, 0)),
            "first_delta": None,
            "subsequent_delta": None,
        }
    totals = [sum(entry[1][i] for entry in selected) for i in range(3)]
    first = selected[0][1]
    subsequent = [sum(entry[1][i] for entry in selected[1:]) for i in range(3)]
    return {
        "events": len(selected),
        "totals": _codex_delta_dict(totals),
        "first_delta": _codex_delta_dict(first),
        "subsequent_delta": _codex_delta_dict(subsequent),
    }


def _codex_stats(events: list[tuple[datetime, tuple[int, int, int]]], start: datetime | None = None, end: datetime | None = None) -> dict[str, object]:
    if start is None or end is None:
        selected = events
    else:
        selected = [entry for entry in events if start <= entry[0] < end]
    return _codex_stats_from_selected(selected)


def _validate_rate(value: object, where: str) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise UsageError(f"invalid price in {where}")
    return value


def _read_rate(block: dict, aliases: tuple[str, ...], where: str) -> int | float | None:
    for alias in aliases:
        if alias in block:
            return _validate_rate(block[alias], f"{where}.{alias}")
    return None


def _load_prices(path_arg: str, root: Path) -> dict:
    path = Path(path_arg)
    if not path.is_absolute():
        path = root / path
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError("cannot read prices file") from exc
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UsageError("malformed prices file") from exc
    if not isinstance(data, dict):
        raise UsageError("invalid prices file")
    currency = data.get("currency")
    if currency is not None and not isinstance(currency, str):
        raise UsageError("invalid currency in prices file")
    source = data.get("per_million", data)
    if not isinstance(source, dict):
        raise UsageError("invalid per_million in prices file")
    rates: dict[str, dict[str, int | float | None]] = {"codex": {}, "pi": {}}
    specs = (
        ("codex", ("codex", "gpt"), CODEX_RATE_ALIASES),
        ("pi", ("pi",), PI_RATE_ALIASES),
    )
    for canonical, provider_aliases, aliases_map in specs:
        block = None
        for provider_alias in provider_aliases:
            if provider_alias in source:
                block = source[provider_alias]
                break
        if block is not None:
            if not isinstance(block, dict):
                raise UsageError(f"invalid {canonical} prices")
            for rate_key, aliases in aliases_map.items():
                rates[canonical][rate_key] = _read_rate(block, aliases, f"prices.{canonical}")
        else:
            for rate_key, aliases in aliases_map.items():
                value = None
                for provider_alias in (*provider_aliases, canonical):
                    for alias in aliases:
                        flat_key = f"{provider_alias}_{alias}"
                        if flat_key in source:
                            value = _validate_rate(source[flat_key], f"prices.{flat_key}")
                            break
                    if value is not None:
                        break
                rates[canonical][rate_key] = value
    return {
        "provided": True,
        "source": str(path.resolve()),
        "currency": currency,
        "unit": "per_million_tokens",
        "rates": rates,
    }


def _provider_costs(
    totals: dict[str, int] | None,
    provider: str,
    rates: dict[str, dict[str, int | float | None]],
    diags: list[dict[str, str]] | None,
) -> dict[str, float | None] | None:
    if totals is None:
        return None
    spec = CODEX_COST_SPEC if provider == "codex" else PI_COST_SPEC
    lines: dict[str, float | None] = {}
    total = Decimal(0)
    all_known = True
    for cost_key, token_name in spec:
        tokens = totals.get(token_name)
        rate = rates.get(provider, {}).get(cost_key)
        if tokens is None:
            lines[cost_key] = None
            all_known = False
            continue
        if rate is None:
            if tokens == 0:
                lines[cost_key] = 0.0
                continue
            lines[cost_key] = None
            all_known = False
            if diags is not None:
                _diag(diags, "error", "missing_price_rate", f"no {provider} {cost_key} price per million")
            continue
        cost = Decimal(tokens) * Decimal(str(rate)) / Decimal(1_000_000)
        lines[cost_key] = float(cost)
        total += cost
    lines["total"] = float(total) if all_known else None
    return lines


def _add_four(acc: list[int], values: tuple[int, int, int, int] | list[int]) -> None:
    for index, value in enumerate(values):
        acc[index] += value


def _attempt_record(index: int, attempt: dict) -> dict[str, object]:
    return {
        "index": index,
        "kind": attempt["kind"],
        "started_at": _fmt_ts(attempt["started_at"]),
        "ended_at": _fmt_ts(attempt["ended_at"]),
        "elapsed_seconds": _elapsed(attempt["started_at"], attempt["ended_at"]),
        "exit_code": attempt["exit_code"],
        "log": attempt["log"],
    }


def _unavailable_worker_section(
    session_id: str,
    attempt_defs: list[dict],
    status: str,
    candidates: list[str] | None = None,
) -> dict[str, object]:
    attempts_out = []
    for index, attempt in enumerate(attempt_defs):
        record = _attempt_record(index, attempt)
        record.update({"status": status, "messages": None, "totals": None})
        attempts_out.append(record)
    section: dict[str, object] = {
        "session_id": session_id,
        "path": None,
        "status": status,
        "messages": None,
        "ignored_messages_outside_task": None,
        "totals": None,
        "attempts": attempts_out,
        "outside_attempts": None,
    }
    if candidates is not None:
        section["candidates"] = candidates
    return section


def _assign_attempt_usage(
    worker_name: str,
    attempt_defs: list[dict],
    in_window: list[tuple[datetime, tuple[int, int, int, int]]],
    start: datetime,
    effective_end: datetime,
    diags: list[dict[str, str]],
) -> tuple[list[str], list[dict[str, object]], int, list[int]]:
    attempt_data: list[dict[str, object]] = [
        {"tokens": [0, 0, 0, 0], "messages": 0} for _ in attempt_defs
    ]
    attempt_statuses: list[str] = []
    intervals: list[tuple[datetime, datetime, int]] = []
    for index, attempt in enumerate(attempt_defs):
        a_start: datetime = attempt["started_at"]
        a_end: datetime = attempt["ended_at"]
        if a_end <= start or a_start >= effective_end:
            attempt_statuses.append("outside_task")
            _diag(diags, "warning", "attempt_outside_task", f"attempt {index} for worker {worker_name!r} is outside the task window")
        elif a_start < start or a_end > effective_end:
            attempt_statuses.append("clipped")
            _diag(diags, "warning", "attempt_outside_task", f"attempt {index} for worker {worker_name!r} extends outside the task window and is clipped")
        else:
            attempt_statuses.append("ok")
        lo = max(a_start, start)
        hi = min(a_end, effective_end)
        if lo < hi:
            intervals.append((lo, hi, index))
    for i in range(len(intervals)):
        for j in range(i + 1, len(intervals)):
            lo1, hi1, idx1 = intervals[i]
            lo2, hi2, idx2 = intervals[j]
            if max(lo1, lo2) < min(hi1, hi2):
                _diag(
                    diags,
                    "warning",
                    "attempt_overlap",
                    f"attempts {idx1} and {idx2} for worker {worker_name!r} overlap; each message is counted once",
                )
    ordered_intervals = sorted(intervals, key=lambda item: (item[0], item[2]))
    outside_tokens = [0, 0, 0, 0]
    outside_messages = 0
    for ts, tokens in in_window:
        chosen = None
        for lo, hi, index in ordered_intervals:
            if lo <= ts < hi:
                chosen = index
                break
        if chosen is None:
            outside_messages += 1
            _add_four(outside_tokens, tokens)
        else:
            attempt_data[chosen]["messages"] += 1
            _add_four(attempt_data[chosen]["tokens"], tokens)
    return attempt_statuses, attempt_data, outside_messages, outside_tokens


def _build_worker_section(
    worker: dict,
    home: Path,
    start: datetime,
    effective_end: datetime,
    source_owners: dict[Path, str],
    diags: list[dict[str, str]],
) -> tuple[dict[str, object], list[tuple[datetime, tuple[int, int, int, int]]], int]:
    worker_name = worker["name"]
    session_id = worker["session_id"]
    attempt_defs = worker["attempts"]
    matches = _resolve_pi_session(home, session_id)
    worker_status = "ok"
    resolved_path: Path | None = None
    candidates: list[str] | None = None
    if len(matches) == 0:
        worker_status = "missing_session"
        _diag(diags, "error", "pi_session_missing", f"no Pi session file matches session_id {session_id!r} for worker {worker_name!r}")
    elif len(matches) > 1:
        worker_status = "ambiguous_session"
        candidates = [str(item) for item in matches]
        _diag(diags, "error", "pi_session_ambiguous", f"multiple Pi session files match session_id {session_id!r} for worker {worker_name!r}")
    else:
        resolved_path = matches[0].resolve()
        if resolved_path in source_owners:
            worker_status = "duplicate_source_path"
            _diag(
                diags,
                "error",
                "duplicate_source_path",
                f"Pi session for worker {worker_name!r} is already used by {source_owners[resolved_path]}",
            )
        else:
            source_owners[resolved_path] = f"worker {worker_name}"

    if worker_status != "ok":
        return _unavailable_worker_section(session_id, attempt_defs, worker_status, candidates), [], 0

    assert resolved_path is not None
    entries = _parse_pi_entries(resolved_path)
    in_window = [(ts, tokens) for ts, tokens in entries if start <= ts < effective_end]
    ignored = len(entries) - len(in_window)
    worker_totals = [0, 0, 0, 0]
    for _, tokens in in_window:
        _add_four(worker_totals, tokens)

    attempt_statuses, attempt_data, outside_messages, outside_tokens = _assign_attempt_usage(
        worker_name, attempt_defs, in_window, start, effective_end, diags
    )
    if not in_window:
        _diag(diags, "warning", "pi_worker_empty", f"worker {worker_name!r} has no assistant usage in the task window")
    if len(attempt_defs) == 0:
        _diag(diags, "warning", "worker_no_attempts", f"worker {worker_name!r} has no recorded attempts")
    if outside_messages:
        _diag(diags, "warning", "pi_usage_outside_attempts", f"worker {worker_name!r} has {outside_messages} assistant message(s) outside recorded attempts")

    attempts_out = []
    for index, attempt in enumerate(attempt_defs):
        record = _attempt_record(index, attempt)
        status = attempt_statuses[index]
        if status == "ok" and len(in_window) == 0:
            status = "empty"
        record.update({
            "status": status,
            "messages": attempt_data[index]["messages"],
            "totals": _pi_totals_dict(attempt_data[index]["tokens"]),
        })
        attempts_out.append(record)
    worker_section: dict[str, object] = {
        "session_id": session_id,
        "path": str(resolved_path),
        "status": "ok" if in_window else "empty",
        "messages": len(in_window),
        "ignored_messages_outside_task": ignored,
        "totals": _pi_totals_dict(worker_totals),
        "attempts": attempts_out,
        "outside_attempts": {
            "messages": outside_messages,
            "totals": _pi_totals_dict(outside_tokens),
        },
    }
    return worker_section, in_window, 1


def _build_pi_section(
    workers: list[dict],
    home: Path,
    start: datetime,
    effective_end: datetime,
    source_owners: dict[Path, str],
    diags: list[dict[str, str]],
) -> tuple[dict[str, object], list[tuple[str, datetime, tuple[int, int, int, int]]]]:
    by_worker: dict[str, dict[str, object]] = {}
    pi_entries_in_task: list[tuple[str, datetime, tuple[int, int, int, int]]] = []
    sessions_found = 0
    for worker in workers:
        worker_name = worker["name"]
        section, entries, found = _build_worker_section(worker, home, start, effective_end, source_owners, diags)
        by_worker[worker_name] = section
        sessions_found += found
        for ts, tokens in entries:
            pi_entries_in_task.append((worker_name, ts, tokens))

    pi_totals = [0, 0, 0, 0]
    worker_statuses = []
    for section in by_worker.values():
        worker_statuses.append(section["status"])
        totals = section["totals"]
        if isinstance(totals, dict):
            _add_four(pi_totals, [totals[name] for name in TOKEN_NAMES])
    expected_sessions = len(workers)
    if expected_sessions == 0:
        pi_status = "ok"
    elif sessions_found == 0:
        pi_status = "unavailable"
    elif all(status == "ok" for status in worker_statuses):
        pi_status = "ok"
    else:
        pi_status = "partial"
    pi_section: dict[str, object] = {
        "status": pi_status,
        "sessions": sessions_found,
        "sessions_expected": expected_sessions,
        "totals": _pi_totals_dict(pi_totals),
        "by_worker": by_worker,
    }
    return pi_section, pi_entries_in_task


def _process_codex_path(
    codex: dict[str, object],
    path: Path,
    start: datetime,
    effective_end: datetime,
    diags: list[dict[str, str]],
    source_owners: dict[Path, str],
) -> tuple[list[tuple[datetime, tuple[int, int, int]]], bool, str]:
    codex["path"] = str(path)
    source_owners[path] = "codex"
    events, baseline_seen, missing_baseline = _scan_codex(path, start, effective_end)
    if not baseline_seen or missing_baseline:
        _diag(diags, "error", "codex_missing_baseline", "no Codex token counter before task start")
        return events, False, "missing_baseline"
    if not events:
        codex.update({
            "events": 0,
            "totals": _codex_delta_dict((0, 0, 0)),
            "first_delta": None,
            "subsequent_delta": None,
        })
        _diag(diags, "warning", "codex_no_usage", "no Codex token events within task window")
        return events, True, "empty"
    stats = _codex_stats(events)
    codex.update(stats)
    return events, True, "ok"


def _build_codex_section(
    manifest: dict,
    cli_codex: str | None,
    root: Path,
    home: Path,
    start: datetime,
    effective_end: datetime,
    diags: list[dict[str, str]],
    source_owners: dict[Path, str],
) -> tuple[dict[str, object], list[tuple[datetime, tuple[int, int, int]]], bool]:
    thread_id = manifest["codex_thread_id"]
    codex_path_raw = manifest["codex"]
    codex: dict[str, object] = {
        "status": "missing_reference",
        "path": None,
        "thread_id": thread_id,
        "resolved_from": None,
        "events": None,
        "totals": None,
        "first_delta": None,
        "subsequent_delta": None,
    }
    resolved_path: Path | None = None
    status = "missing_reference"
    if cli_codex or codex_path_raw:
        raw = cli_codex or codex_path_raw
        assert isinstance(raw, str)
        codex["resolved_from"] = "cli" if cli_codex else "manifest"
        path = Path(raw)
        if not path.is_absolute():
            path = root / path
        path = path.resolve()
        if path.is_file():
            resolved_path = path
        else:
            status = "missing_file"
            codex["path"] = str(path)
            _diag(diags, "error", "codex_missing_file", f"Codex rollout file not found: {path}")
    elif thread_id:
        codex["resolved_from"] = "thread_id"
        matches = _resolve_codex_session(home, thread_id)
        if len(matches) == 1:
            resolved_path = matches[0].resolve()
        elif len(matches) == 0:
            status = "missing_file"
            _diag(diags, "error", "codex_missing_file", f"no Codex rollout matches thread id {thread_id!r}")
        else:
            status = "ambiguous"
            codex["candidates"] = [str(item) for item in matches]
            _diag(diags, "error", "codex_ambiguous", f"multiple Codex rollouts match thread id {thread_id!r}")
    else:
        _diag(diags, "error", "codex_missing_reference", "manifest has neither codex path nor codex_thread_id")

    events: list[tuple[datetime, tuple[int, int, int]]] = []
    available = False
    if resolved_path is not None:
        events, available, status = _process_codex_path(
            codex, resolved_path, start, effective_end, diags, source_owners
        )
    codex["status"] = status
    return codex, events, available


def _phase_pi_stats(
    entries: list[tuple[str, datetime, tuple[int, int, int, int]]],
    phase_start: datetime,
    phase_end: datetime,
) -> tuple[int, list[int], dict[str, dict[str, object]]]:
    totals = [0, 0, 0, 0]
    messages = 0
    by_worker: dict[str, dict[str, object]] = {}
    for worker_name, ts, tokens in entries:
        if phase_start <= ts < phase_end:
            messages += 1
            _add_four(totals, tokens)
            bucket = by_worker.setdefault(worker_name, {"messages": 0, "tokens": [0, 0, 0, 0]})
            bucket["messages"] += 1
            _add_four(bucket["tokens"], tokens)
    return messages, totals, by_worker


def _build_phase_sections(
    phases: list[dict[str, object]],
    effective_end: datetime,
    codex: dict[str, object],
    codex_events: list[tuple[datetime, tuple[int, int, int]]],
    codex_available: bool,
    pi_section: dict[str, object],
    pi_entries_in_task: list[tuple[str, datetime, tuple[int, int, int, int]]],
    diags: list[dict[str, str]],
) -> list[dict[str, object]]:
    phase_sections: list[dict[str, object]] = []
    if not phases:
        _diag(diags, "warning", "phases_empty", "manifest phases list is empty")
    for index, phase in enumerate(phases):
        phase_name = phase["name"]
        phase_start: datetime = phase["started_at"]
        phase_end: datetime = phases[index + 1]["started_at"] if index + 1 < len(phases) else effective_end
        if codex_available:
            phase_codex_stats = _codex_stats(codex_events, phase_start, phase_end)
            phase_codex = {
                "status": "ok" if phase_codex_stats["events"] else "empty",
                **phase_codex_stats,
            }
        else:
            phase_codex = {
                "status": codex["status"],
                "events": None,
                "totals": None,
                "first_delta": None,
                "subsequent_delta": None,
            }
        phase_messages, phase_pi_totals, phase_workers = _phase_pi_stats(
            pi_entries_in_task, phase_start, phase_end
        )
        phase_pi = {
            "status": pi_section["status"],
            "messages": phase_messages,
            "totals": _pi_totals_dict(phase_pi_totals),
            "by_worker": {
                name: {
                    "messages": bucket["messages"],
                    "totals": _pi_totals_dict(bucket["tokens"]),
                }
                for name, bucket in sorted(phase_workers.items())
            },
        }
        phase_sections.append({
            "name": phase_name,
            "started_at": _fmt_ts(phase_start),
            "ended_at": _fmt_ts(phase_end),
            "elapsed_seconds": _elapsed(phase_start, phase_end),
            "codex": phase_codex,
            "pi": phase_pi,
        })

    if phases:
        phase_intervals = [
            (phases[i]["started_at"], phases[i + 1]["started_at"] if i + 1 < len(phases) else effective_end)
            for i in range(len(phases))
        ]
    else:
        phase_intervals = []
    if codex_available:
        unphased_events = [
            entry for entry in codex_events
            if not any(lo <= entry[0] < hi for lo, hi in phase_intervals)
        ]
        if unphased_events:
            codex["unphased"] = _codex_stats_from_selected(unphased_events)
            _diag(diags, "warning", "codex_usage_outside_phases", f"{len(unphased_events)} Codex token event(s) fall outside manifest phases")
    unphased_pi = [0, 0, 0, 0]
    unphased_messages = 0
    for _, ts, tokens in pi_entries_in_task:
        if not any(lo <= ts < hi for lo, hi in phase_intervals):
            unphased_messages += 1
            _add_four(unphased_pi, tokens)
    if unphased_messages:
        pi_section["unphased"] = {
            "messages": unphased_messages,
            "totals": _pi_totals_dict(unphased_pi),
        }
        _diag(diags, "warning", "pi_usage_outside_phases", f"{unphased_messages} Pi assistant message(s) fall outside manifest phases")
    return phase_sections


def _combined_cost(codex_costs: dict[str, float | None] | None, pi_costs: dict[str, float | None] | None) -> float | None:
    if (
        codex_costs is not None
        and pi_costs is not None
        and codex_costs["total"] is not None
        and pi_costs["total"] is not None
    ):
        return codex_costs["total"] + pi_costs["total"]
    return None


def _apply_pricing(
    pricing: dict,
    prices_rates: dict[str, dict[str, int | float | None]],
    output: dict[str, object],
    codex: dict[str, object],
    pi_section: dict[str, object],
    diags: list[dict[str, str]],
    by_phase: bool,
) -> None:
    codex_totals = codex.get("totals") if isinstance(codex.get("totals"), dict) else None
    pi_totals = pi_section.get("totals") if isinstance(pi_section.get("totals"), dict) else None
    codex_costs = _provider_costs(codex_totals, "codex", prices_rates, diags)
    pi_costs = _provider_costs(pi_totals, "pi", prices_rates, diags)
    overall_cost = _combined_cost(codex_costs, pi_costs)
    pricing["costs"] = {
        "codex": codex_costs,
        "pi": pi_costs,
        "total": overall_cost,
    }
    pricing_ok = overall_cost is not None
    if by_phase:
        for phase_section in output.get("phases", []):
            assert isinstance(phase_section, dict)
            phase_codex = phase_section.get("codex")
            phase_pi = phase_section.get("pi")
            phase_codex_totals = phase_codex.get("totals") if isinstance(phase_codex, dict) else None
            phase_pi_totals = phase_pi.get("totals") if isinstance(phase_pi, dict) else None
            c_cost = _provider_costs(phase_codex_totals if isinstance(phase_codex_totals, dict) else None, "codex", prices_rates, None)
            p_cost = _provider_costs(phase_pi_totals if isinstance(phase_pi_totals, dict) else None, "pi", prices_rates, None)
            t_cost = _combined_cost(c_cost, p_cost)
            phase_section["costs"] = {"codex": c_cost, "pi": p_cost, "total": t_cost}
            if t_cost is None:
                pricing_ok = False
    pricing["status"] = "ok" if pricing_ok else "partial"
    output["pricing"] = pricing


def _task_report(args: argparse.Namespace) -> dict:
    root = Path.cwd()
    task = _validate_task_name(args.task)
    now = datetime.now(timezone.utc)
    manifest = _load_task_manifest(root, task, now)
    start: datetime = manifest["started_at"]
    ended: datetime | None = manifest["ended_at"]
    effective_end: datetime = manifest["effective_end"]
    phases: list[dict[str, object]] = manifest["phases"]
    diags: list[dict[str, str]] = []

    if ended is None:
        _diag(
            diags,
            "warning",
            "task_not_finished",
            f"manifest ended_at is null; usage and elapsed time are evaluated through {_fmt_ts(now)}",
        )

    pricing = {"provided": False}
    prices_rates: dict[str, dict[str, int | float | None]] | None = None
    if args.prices is not None:
        pricing = _load_prices(args.prices, root)
        prices_rates = pricing["rates"]

    home = Path.home()
    source_owners: dict[Path, str] = {}
    cli_codex = args.codex[0] if args.codex else None
    codex, codex_events, codex_available = _build_codex_section(
        manifest, cli_codex, root, home, start, effective_end, diags, source_owners
    )
    pi_section, pi_entries_in_task = _build_pi_section(
        manifest["workers"], home, start, effective_end, source_owners, diags
    )
    output: dict[str, object] = {
        "task": task,
        "manifest": f"tmp/pi/tasks/{task}/manifest.json",
        "started_at": _fmt_ts(start),
        "ended_at": None if ended is None else _fmt_ts(ended),
        "elapsed_seconds": _elapsed(start, effective_end),
        "complete": False,
        "diagnostics": diags,
        "codex": codex,
        "pi": pi_section,
    }
    if args.by_phase:
        output["phases"] = _build_phase_sections(
            phases,
            effective_end,
            codex,
            codex_events,
            codex_available,
            pi_section,
            pi_entries_in_task,
            diags,
        )
    if prices_rates is not None:
        _apply_pricing(pricing, prices_rates, output, codex, pi_section, diags, args.by_phase)
    else:
        output["pricing"] = pricing
    output["complete"] = not any(diag["severity"] in ("error", "warning") for diag in diags)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", metavar="NAME")
    parser.add_argument("--by-phase", action="store_true")
    parser.add_argument("--prices", metavar="JSONFILE")
    parser.add_argument("--codex", action="append", metavar="PATH")
    parser.add_argument("--pi", action="append", default=[], metavar="PATH")
    parser.add_argument("--start", metavar="ISO8601")
    parser.add_argument("--end", metavar="ISO8601")
    args = parser.parse_args(argv)
    try:
        if args.task is not None:
            if args.pi:
                raise UsageError("--pi cannot be used with --task")
            if args.start is not None or args.end is not None:
                raise UsageError("--start and --end cannot be used with --task")
            if args.codex is not None and len(args.codex) > 1:
                raise UsageError("at most one --codex path is allowed with --task")
            output = _task_report(args)
        else:
            if args.by_phase:
                raise UsageError("--by-phase requires --task")
            if args.prices is not None:
                raise UsageError("--prices requires --task")
            if args.codex is None or len(args.codex) != 1:
                raise UsageError("exactly one --codex path is required")
            if args.start is None or args.end is None:
                raise UsageError("--start and --end are required")
            resolved = [Path(item).resolve() for item in [*args.codex, *args.pi]]
            if len(set(resolved)) != len(resolved):
                raise UsageError("duplicate input path")
            start = _parse_ts(args.start, "--start")
            end = _parse_ts(args.end, "--end")
            if start >= end:
                raise UsageError("--start must be before --end")
            codex = _parse_codex(args.codex[0], start, end)
            pi_totals = [0, 0, 0, 0]
            for path in args.pi:
                pi_totals = [a + b for a, b in zip(pi_totals, _parse_pi(path, start, end))]
            output = {"codex": codex, "pi": {
                "sessions": len(args.pi), "input_tokens": pi_totals[0],
                "cache_read_tokens": pi_totals[1], "cache_write_tokens": pi_totals[2],
                "output_tokens": pi_totals[3],
            }}
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
