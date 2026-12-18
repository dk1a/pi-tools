#!/usr/bin/env python3
"""Measure local Codex/Pi token usage from explicit JSONL files or task manifests."""

from __future__ import annotations

import argparse, json, math, os, re, sys
from collections.abc import Iterable
from dataclasses import dataclass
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
_ROLLOUT_SUFFIX = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _rollout_suffix(path: Path, thread_id: str) -> str:
    timed = _CODEX_TIMED_NAME.match(path.name)
    if timed:
        prefix = thread_id + "_"
        identifier = timed.group("id")
        if identifier.startswith(prefix) and _ROLLOUT_SUFFIX.fullmatch(identifier[len(prefix):]):
            return identifier[len(prefix):].lower()
    return ""


def _resolve_codex_session(home: Path, thread_id: str) -> list[Path]:
    base = home / ".codex" / "sessions"
    matches = []
    for path in _iter_candidate_files(base):
        name = path.name
        if not name.startswith("rollout-") or not name.endswith(".jsonl") or not path.is_file():
            continue
        timed = _CODEX_TIMED_NAME.match(name)
        if timed is not None:
            matched = timed.group("id") == thread_id or bool(_rollout_suffix(path, thread_id))
        else:
            exact = "rollout-" + thread_id + ".jsonl"
            suffix = "-" + thread_id + ".jsonl"
            matched = name == exact or (name.endswith(suffix) and len(name) > len(suffix))
        if matched:
            matches.append(path)
    return sorted(matches)


def _scan_codex(
    path: str | Path, start: datetime, end: datetime, *, resumed_thread: str | None = None,
) -> tuple[list[tuple[datetime, tuple[int, int, int]]], bool, bool]:
    previous = None
    baseline_seen = False
    missing_baseline = False
    events: list[tuple[datetime, tuple[int, int, int]]] = []
    for record, timestamp, where in _iter_jsonl(str(path), "Codex"):
        # A resumed rollout starts fresh counters. Only infer zero when
        # its own session metadata confirms creation within the window.
        if resumed_thread and previous is None and record.get("type") == "session_meta":
            meta = _obj(record.get("payload"), where, "payload")
            if meta.get("id") != resumed_thread:
                raise UsageError("resumed rollout thread ID mismatch")
            if meta.get("timestamp"):
                created = _parse_ts(meta["timestamp"], where)
                if created >= end:
                    return [], True, False
                if created >= start:
                    previous = (0, 0, 0, 0)
                    baseline_seen = True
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


PI_FIELDS = dict(zip(("input", "cacheRead", "cacheWrite", "output"), TOKEN_NAMES))
OTHER_FIELDS = {**PI_FIELDS, "totalTokens": "total_tokens", "reasoning": "reasoning_tokens"}


@dataclass(frozen=True)
class _Origin:
    source: str
    kind: str | None
    provider: str | None
    model: str | None
    cost_source: str


@dataclass
class _PiEntry:
    timestamp: datetime
    origin: _Origin
    tokens: dict[str, int]
    cost: Decimal | None
    tool_call: str | None
    duplicates: int = 0


def _identifier(value: object) -> str | None:
    # Only emit short identifiers, never arbitrary message text or tool details.
    if isinstance(value, str) and re.fullmatch(r"[\w][\w./:@+-]{0,127}", value):
        return value
    return None


def _pi_entry(record: dict, timestamp: datetime, where: str) -> _PiEntry | None:
    source = record.get("type")
    payload = record
    if source == "message":
        payload = _obj(record.get("message"), where, "message")
        source = payload.get("role")
        if not isinstance(source, str):
            raise UsageError(f"invalid message role in {where}")
        if source not in ("assistant", "toolResult"):
            return None
    elif source not in ("usage", "compaction", "branch_summary"):
        return None
    if source not in ("assistant", "usage") and "usage" not in payload:
        return None

    usage = _obj(payload.get("usage"), where, "usage")
    # Assistant counters are required. Other producers may only supply totalTokens.
    fields = PI_FIELDS if source == "assistant" else OTHER_FIELDS
    tokens = {
        name: _count(usage.get(field), where, field)
        for field, name in fields.items()
        if source == "assistant" or field in usage
    }
    if not tokens:
        raise UsageError(f"missing token counters in {where}")
    cost = None
    cost_source = "unknown"
    if source != "assistant" and usage.get("cost") is not None:
        block = _obj(usage["cost"], where, "cost")
        amount = _validate_rate(block.get("total"), where)
        if amount is not None:
            cost = Decimal(str(amount))
            if block.get("totalFromProvider") is True:
                cost_source = "provider"
            elif block.get("totalFromProvider") is False:
                cost_source = "catalog_estimate"
    origin = _Origin(source, _identifier(payload.get("kind")), _identifier(payload.get("provider")),
                     _identifier(payload.get("model")), cost_source)
    call = payload.get("toolCallId") if source == "toolResult" else None
    return _PiEntry(timestamp.astimezone(timezone.utc), origin, tokens, cost,
                    call if isinstance(call, str) and call else None)


def _parse_pi_entries(path: Path) -> list[_PiEntry]:
    entries = []
    ids: dict[str, _PiEntry] = {}
    calls: dict[str, _PiEntry] = {}
    for record, timestamp, where in _iter_jsonl(str(path), "Pi session"):
        entry = _pi_entry(record, timestamp, where)
        if entry is None:
            continue
        # Stable IDs are local to this file. Equal token counts alone prove nothing.
        key = record.get("id")
        if isinstance(key, str) and key:
            previous = ids.setdefault(key, entry)
            if previous.timestamp != entry.timestamp or previous.tool_call != entry.tool_call:
                raise UsageError(f"conflicting usage ID in {where}")
        else:
            previous = entry
        if entry.tool_call:
            previous = calls.setdefault(entry.tool_call, entry)
        if previous is not entry:
            if (previous.origin, previous.tokens, previous.cost) != (entry.origin, entry.tokens, entry.cost):
                raise UsageError(f"conflicting usage in {where}")
            previous.duplicates += 1
            continue
        entries.append(entry)
    return entries


def _pi_stats(entries: Iterable[_PiEntry]) -> dict:
    """Keep assistant totals comparable. Other records may overlap with each other or a child session."""
    totals = dict.fromkeys(TOKEN_NAMES, 0)
    messages = duplicates = 0
    groups: dict[_Origin, list[_PiEntry]] = {}
    for entry in entries:
        duplicates += entry.duplicates
        if entry.origin.source == "assistant":
            messages += 1
            for name in TOKEN_NAMES:
                totals[name] += entry.tokens[name]
        else:
            groups.setdefault(entry.origin, []).append(entry)

    result: dict = {"messages": messages, "totals": totals}
    if duplicates:
        result["duplicates_ignored"] = duplicates
    if groups:
        result["other_usage"] = []
        for origin, rows in groups.items():
            # A missing counter or cost in any row makes that group total unknown.
            amounts = [row.cost for row in rows if row.cost is not None]
            reported = float(sum(amounts)) if len(amounts) == len(rows) else None
            if reported is not None and not math.isfinite(reported):
                raise UsageError("Pi reported cost overflow")
            result["other_usage"].append({
                **vars(origin),
                "records": len(rows),
                "totals": {
                    name: sum(row.tokens[name] for row in rows) if all(name in row.tokens for row in rows) else None
                    for name in OTHER_FIELDS.values()
                },
                "reported_cost": reported,
            })
    return result


def _codex_delta_dict(values: tuple[int, int, int] | list[int]) -> dict[str, int]:
    return dict(zip(CODEX_NAMES, values))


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
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 0 <= value <= sys.float_info.max):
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
    in_window: list[_PiEntry],
    start: datetime,
    effective_end: datetime,
    diags: list[dict[str, str]],
) -> tuple[list[str], list[list[_PiEntry]], list[_PiEntry]]:
    attempt_data: list[list[_PiEntry]] = [[] for _ in attempt_defs]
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
                    f"attempts {idx1} and {idx2} for worker {worker_name!r} overlap; each usage record is counted once",
                )
    ordered_intervals = sorted(intervals, key=lambda item: (item[0], item[2]))
    outside = []
    for entry in in_window:
        for lo, hi, index in ordered_intervals:
            if lo <= entry.timestamp < hi:
                attempt_data[index].append(entry)
                break
        else:
            outside.append(entry)
    return attempt_statuses, attempt_data, outside


def _build_worker_section(
    worker: dict,
    home: Path,
    start: datetime,
    effective_end: datetime,
    source_owners: dict[Path, str],
    diags: list[dict[str, str]],
) -> tuple[dict[str, object], list[_PiEntry], int]:
    worker_name = worker["name"]
    session_id = worker["session_id"]
    attempt_defs = worker["attempts"]
    matches = _resolve_pi_session(home, session_id)
    worker_status = "ok"
    resolved_paths: list[Path] = []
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
    in_window = [entry for entry in entries if start <= entry.timestamp < effective_end]
    ignored = sum(entry.origin.source == "assistant" for entry in entries
                  if not start <= entry.timestamp < effective_end)
    attempt_statuses, attempt_data, outside = _assign_attempt_usage(
        worker_name, attempt_defs, in_window, start, effective_end, diags
    )
    if not in_window:
        _diag(diags, "warning", "pi_worker_empty", f"worker {worker_name!r} has no Pi usage in the task window")
    if len(attempt_defs) == 0:
        _diag(diags, "warning", "worker_no_attempts", f"worker {worker_name!r} has no recorded attempts")
    if outside:
        _diag(diags, "warning", "pi_usage_outside_attempts", f"worker {worker_name!r} has {len(outside)} usage record(s) outside recorded attempts")

    attempts_out = []
    for index, attempt in enumerate(attempt_defs):
        record = _attempt_record(index, attempt)
        status = attempt_statuses[index]
        if status == "ok" and not attempt_data[index]:
            status = "empty"
        record.update({"status": status, **_pi_stats(attempt_data[index])})
        attempts_out.append(record)
    worker_section: dict[str, object] = {
        "session_id": session_id,
        "path": str(resolved_path),
        "status": "ok" if in_window else "empty",
        "ignored_messages_outside_task": ignored,
        **_pi_stats(in_window),
        "attempts": attempts_out,
        "outside_attempts": _pi_stats(outside),
    }
    return worker_section, in_window, 1


def _build_pi_section(
    workers: list[dict],
    home: Path,
    start: datetime,
    effective_end: datetime,
    source_owners: dict[Path, str],
    diags: list[dict[str, str]],
) -> tuple[dict[str, object], list[tuple[str, _PiEntry]]]:
    by_worker: dict[str, dict[str, object]] = {}
    pi_entries_in_task: list[tuple[str, _PiEntry]] = []
    sessions_found = 0
    for worker in workers:
        worker_name = worker["name"]
        section, entries, found = _build_worker_section(worker, home, start, effective_end, source_owners, diags)
        by_worker[worker_name] = section
        sessions_found += found
        pi_entries_in_task.extend((worker_name, entry) for entry in entries)

    worker_statuses = [section["status"] for section in by_worker.values()]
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
        "totals_basis": "assistant",
        **_pi_stats(entry for _, entry in pi_entries_in_task),
        "by_worker": by_worker,
    }
    return pi_section, pi_entries_in_task


def _process_codex_paths(
    codex: dict[str, object],
    paths: list[Path],
    start: datetime,
    effective_end: datetime,
    diags: list[dict[str, str]],
    source_owners: dict[Path, str],
) -> tuple[list[tuple[datetime, tuple[int, int, int]]], bool, str]:
    events = []
    if len(paths) == 1:
        codex["path"] = str(paths[0])
    else:
        codex["paths"] = [str(path) for path in paths]
    thread = codex["thread_id"] if codex["resolved_from"] == "thread_id" else None
    for path in paths:
        source_owners[path] = "codex"
        resumed = thread if thread and _rollout_suffix(path, thread) else None
        rows, baseline_seen, missing_baseline = _scan_codex(
            path, start, effective_end, resumed_thread=resumed)
        if not baseline_seen or missing_baseline:
            _diag(diags, "error", "codex_missing_baseline", f"no Codex token counter before task start in {path}")
            return [], False, "missing_baseline"
        events.extend(rows)
    events.sort(key=lambda item: item[0])
    codex.update(_codex_stats(events))
    if not events:
        _diag(diags, "warning", "codex_no_usage", "no Codex token events within task window")
        return events, True, "empty"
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
    resolved_paths: list[Path] = []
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
            resolved_paths = [path]
        else:
            status = "missing_file"
            codex["path"] = str(path)
            _diag(diags, "error", "codex_missing_file", f"Codex rollout file not found: {path}")
    elif thread_id:
        codex["resolved_from"] = "thread_id"
        matches = _resolve_codex_session(home, thread_id)
        suffixes = {_rollout_suffix(path, thread_id) for path in matches}
        # Different names may still point to the same underlying file.
        sources = {(stat.st_dev, stat.st_ino) for stat in (path.stat() for path in matches)}
        if matches and len(suffixes) == len(sources) == len(matches):
            resolved_paths = [path.resolve() for path in matches]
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
    if resolved_paths:
        events, available, status = _process_codex_paths(
            codex, resolved_paths, start, effective_end, diags, source_owners
        )
    codex["status"] = status
    return codex, events, available


def _phase_pi_stats(
    entries: list[tuple[str, _PiEntry]],
    phase_start: datetime,
    phase_end: datetime,
) -> dict:
    by_worker: dict[str, list[_PiEntry]] = {}
    for worker_name, entry in entries:
        if phase_start <= entry.timestamp < phase_end:
            by_worker.setdefault(worker_name, []).append(entry)
    return {
        **_pi_stats(entry for rows in by_worker.values() for entry in rows),
        "by_worker": {name: _pi_stats(rows) for name, rows in sorted(by_worker.items())},
    }


def _build_phase_sections(
    phases: list[dict[str, object]],
    effective_end: datetime,
    codex: dict[str, object],
    codex_events: list[tuple[datetime, tuple[int, int, int]]],
    codex_available: bool,
    pi_section: dict[str, object],
    pi_entries_in_task: list[tuple[str, _PiEntry]],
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
        phase_pi = {
            "status": pi_section["status"],
            **_phase_pi_stats(pi_entries_in_task, phase_start, phase_end),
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
    unphased_pi = [
        entry for _, entry in pi_entries_in_task
        if not any(lo <= entry.timestamp < hi for lo, hi in phase_intervals)
    ]
    if unphased_pi:
        pi_section["unphased"] = _pi_stats(unphased_pi)
        _diag(diags, "warning", "pi_usage_outside_phases", f"{len(unphased_pi)} Pi usage record(s) fall outside manifest phases")
    return phase_sections


def _usage_costs(codex: dict, pi: dict, rates: dict, diags: list[dict[str, str]] | None) -> dict:
    codex_costs = _provider_costs(codex["totals"], "codex", rates, diags)
    pi_totals = pi["totals"] if pi["status"] == "ok" else None
    pi_costs = _provider_costs(pi_totals, "pi", rates, diags)
    total = None
    if pi.get("other_usage"):
        if diags is not None:
            _diag(diags, "warning", "pi_other_usage_unpriced",
                  "Pi rates cover assistant messages only. Other usage may overlap and is excluded from pricing.")
    elif (codex_costs and pi_costs and codex_costs["total"] is not None and pi_costs["total"] is not None):
        total = codex_costs["total"] + pi_costs["total"]
    return {"codex": codex_costs, "pi": pi_costs, "total": total}


def _apply_pricing(
    pricing: dict,
    prices_rates: dict[str, dict[str, int | float | None]],
    output: dict[str, object],
    codex: dict[str, object],
    pi_section: dict[str, object],
    diags: list[dict[str, str]],
    by_phase: bool,
) -> None:
    pricing["costs"] = _usage_costs(codex, pi_section, prices_rates, diags)
    pricing_ok = pricing["costs"]["total"] is not None
    if by_phase:
        for phase in output["phases"]:
            phase["costs"] = _usage_costs(phase["codex"], phase["pi"], prices_rates, None)
            if phase["costs"]["total"] is None:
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
            entries = []
            for path in args.pi:
                selected = [e for e in _parse_pi_entries(Path(path)) if start <= e.timestamp < end]
                if not selected:
                    raise UsageError("empty Pi session in window")
                entries.extend(selected)
            stats = _pi_stats(entries)
            totals = stats.pop("totals")
            stats.pop("messages")
            output = {"codex": codex, "pi": {
                "totals_basis": "assistant", "sessions": len(args.pi), **totals, **stats,
            }}
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(output, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
