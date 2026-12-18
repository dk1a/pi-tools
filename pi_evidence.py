#!/usr/bin/env python3
"""Run commands and keep verifiable immutable evidence in the current directory.

Usage:
  pi_evidence.py run TASK LABEL [--profile P] [--log PATH]... [--require TEXT]...
                 [--scope PATH]... [--env NAME]...
                 [--regression COMMIT --implementation FILE ... --test NAME --failure TEXT]
                 -- COMMAND [ARG...]
  pi_evidence.py verify TASK [LABEL ...]
  pi_evidence.py batch PLAN.json [--json] [--markdown PATH]
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import posixpath
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, TextIO

SCHEMA = 2
PROFILES = ("gut", "check", "shutdown")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ATTEMPT_RE = re.compile(r"^[0-9]+$")
ARCHIVE_RE = re.compile(r"^(?:red_)?(?:command|log_[0-9]{3}|worker_[0-9]{3})\.log$")
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
TOTAL_ROW_RE = re.compile(r"^(Scripts|Tests|Passing Tests|Failing Tests|Risky/Pending|Asserts|"
                          r"Orphans|Errors|Warnings|Deprecated|Time)\s+(.+)$")
EXIT_RE = re.compile(r"^\s*EXIT:\s*(-?[0-9]+)\s*$")
LOG_RE = re.compile(r"^\s*(?:LOG|log):\s*(.+?)\s*$")
GDSCRIPT_WARNINGS_RE = re.compile(r"^GDSCRIPT_WARNINGS:\s*([0-9]+)\s*$")
AT_RE = re.compile(r"\(([^()\s]+):([0-9]+)\)")
PATH_RE = re.compile(r"([A-Za-z0-9_./-]+\.(?:gd|cpp|mm|c|h|py|tscn|tres|json)):([0-9]+)")
TOTALS_KEYS = ("scripts", "tests", "passing_tests", "failing_tests", "risky_pending",
               "asserts_passing", "asserts_total", "orphans", "errors", "warnings", "deprecated")
ALL_PASSED = "---- All tests passed! ----"
CATEGORY_ORDER = ("debugger_break", "script_error", "assertion", "error", "warning",
                  "gdscript_warning", "leak", "traceback", "gut_error", "gut_warning", "orphan", "deprecated")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EXCLUDED_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".cache"})
EXCLUDED_FILE_SUFFIXES = (".pyc", ".pyo")
FIXTURE_DIRS = ("HOME", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
MAX_SIGNATURE_EXCERPTS = 3
MAX_EXCERPT_CHARS = 240
MAX_DISPLAY_MESSAGE = 300
MAX_CONTEXT_LINES = 4
MAX_DIFF_FILES = 5
_UNSET = object()
DIAG_PATTERNS = (
    ("debugger_break", re.compile("Debugger Break")),
    ("script_error", re.compile("SCRIPT ERROR:")),
    ("assertion", re.compile("Assertion failed")),
    ("error", re.compile(r"^\s*(?:(?:USER\s+)?ERROR:|error:\s)")),
    ("warning", re.compile(r"^\s*(?:(?:USER\s+)?WARNING:|warning:\s)")),
    ("leak", re.compile(r"Leaked instance:|Resource still in use:|RID allocations of type|"
                        r"Pages in use exist at exit in PagedAllocator")),
    ("traceback", re.compile(r"Traceback \(most recent call last\):|^\s*[A-Za-z_][A-Za-z0-9_.]*Error:")),
)
MAX_SAMPLES = 3


class EvidenceError(Exception):
    pass


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_name(value: str, what: str) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise EvidenceError(f"invalid {what}: {value!r}")
    return value


def _walk_dir(root: Path, parts: tuple[str, ...], *, create: bool) -> Path:
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise EvidenceError(f"symlink path component not allowed: {cur}")
        if create and not cur.exists():
            try:
                cur.mkdir()
            except FileExistsError:
                pass
        if cur.is_symlink() or not cur.is_dir():
            raise EvidenceError(f"missing or unsafe directory: {cur}")
    if not cur.resolve(strict=True).is_relative_to(root):
        raise EvidenceError(f"path escapes cwd: {cur}")
    return cur


def _resolve_inside(root: Path, raw: str, *, kind: str, must_exist: bool) -> Path:
    text = raw.strip()
    if not text:
        raise EvidenceError(f"empty {kind} path")
    candidate = Path(text)
    candidate = candidate if candidate.is_absolute() else root / candidate
    if candidate.is_symlink():
        raise EvidenceError(f"{kind} path uses symlink: {raw}")
    try:
        resolved = candidate.resolve(strict=must_exist)
    except OSError as exc:
        raise EvidenceError(f"{kind} path not found: {raw}") from exc
    if not resolved.is_relative_to(root):
        raise EvidenceError(f"{kind} path escapes cwd: {raw}")
    if (resolved.exists() or must_exist) and not resolved.is_file():
        raise EvidenceError(f"{kind} path is not a regular file: {raw}")
    return resolved


def _normalize_rel_path(raw: str, what: str) -> str:
    if not isinstance(raw, str):
        raise EvidenceError(f"invalid {what} path: {raw!r}")
    text = raw.strip()
    if not text:
        raise EvidenceError(f"empty {what} path")
    if text.startswith("/") or Path(text).is_absolute():
        raise EvidenceError(f"{what} path must be relative: {raw}")
    if any(part == ".." for part in text.split("/")):
        raise EvidenceError(f"{what} path escapes cwd: {raw}")
    normalized = posixpath.normpath(text)
    if normalized in ("", "."):
        return "."
    if normalized == ".." or normalized.startswith("../"):
        raise EvidenceError(f"{what} path escapes cwd: {raw}")
    return normalized


def _resolve_scope(root: Path, raw: str) -> tuple[str, Path, str]:
    rel = _normalize_rel_path(raw, "scope")
    if rel == "tmp/pi" or rel.startswith("tmp/pi/"):
        raise EvidenceError(f"scope may not include evidence directory: {raw}")
    cur = root
    if rel != ".":
        for part in rel.split("/"):
            cur = cur / part
            if cur.is_symlink():
                raise EvidenceError(f"scope path uses symlink: {raw}")
    if cur.is_symlink():
        raise EvidenceError(f"scope path uses symlink: {raw}")
    try:
        resolved = cur.resolve(strict=True)
    except OSError as exc:
        raise EvidenceError(f"scope path not found: {raw}") from exc
    if not resolved.is_relative_to(root):
        raise EvidenceError(f"scope path escapes cwd: {raw}")
    if resolved.is_dir():
        kind = "dir"
    elif resolved.is_file():
        kind = "file"
    else:
        raise EvidenceError(f"scope path is not a file or directory: {raw}")
    return rel, cur, kind


def _hash_regular_file(path: Path) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise EvidenceError(f"cannot read scope file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise EvidenceError(f"scope file is not regular: {path}")
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size
    except OSError as exc:
        raise EvidenceError(f"cannot read scope file {path}: {exc}") from exc
    finally:
        os.close(fd)


def _entries_digest(entries: dict[str, str]) -> str:
    canonical = json.dumps(sorted(entries.items()), ensure_ascii=True, separators=(",", ":"))
    return _sha256(canonical.encode("utf-8"))


def _snapshot_scope(root: Path, raw: str) -> dict[str, Any]:
    rel, path, kind = _resolve_scope(root, raw)
    entries: dict[str, str] = {}

    def walk(directory: Path, prefix: tuple[str, ...]) -> None:
        try:
            children = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError as exc:
            raise EvidenceError(f"cannot list scope directory {directory}: {exc}") from exc
        for entry in children:
            name = entry.name
            if name in EXCLUDED_DIRS:
                continue
            if name.endswith(EXCLUDED_FILE_SUFFIXES):
                continue
            parts = prefix + (name,)
            if parts[:2] == ("tmp", "pi"):
                continue
            key = "/".join(parts)
            if entry.is_symlink():
                try:
                    entries[key] = "l:" + os.readlink(entry.path)
                except OSError as exc:
                    raise EvidenceError(f"cannot read scope symlink {entry.path}: {exc}") from exc
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise EvidenceError(f"cannot stat scope entry {entry.path}: {exc}") from exc
            if stat.S_ISDIR(st.st_mode):
                walk(Path(entry.path), parts)
            elif stat.S_ISREG(st.st_mode):
                digest, size = _hash_regular_file(Path(entry.path))
                entries[key] = f"f:{digest}:{size}"
            else:
                entries[key] = f"x:{st.st_mode:o}"

    if kind == "file":
        digest, size = _hash_regular_file(path)
        entries[rel] = f"f:{digest}:{size}"
    else:
        prefix = () if rel == "." else tuple(rel.split("/"))
        walk(path, prefix)
    return {"kind": kind, "digest": _entries_digest(entries), "entries": entries}


def _valid_fingerprint(value: Any) -> bool:
    if not isinstance(value, dict) or value.get("kind") not in ("file", "dir"):
        return False
    entries = value.get("entries")
    if not isinstance(entries, dict):
        return False
    if any(not isinstance(k, str) or not isinstance(v, str) for k, v in entries.items()):
        return False
    return value.get("digest") == _entries_digest(entries)


def _entry_diff(old: dict[str, str], new: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    old_keys, new_keys = set(old), set(new)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    changed = sorted(key for key in old_keys & new_keys if old[key] != new[key])
    return added, removed, changed


def _bounded(items: list[str], limit: int = MAX_DIFF_FILES) -> str:
    if not items:
        return "[]"
    shown = ", ".join(items[:limit])
    if len(items) > limit:
        shown += f", ... (+{len(items) - limit} more)"
    return "[" + shown + "]"


def _validate_scope_metadata(evidence: dict[str, Any], problems: list[str]) -> None:
    if "scopes" not in evidence:
        return
    scopes = evidence["scopes"]
    if not isinstance(scopes, list):
        problems.append("invalid scopes metadata")
        return
    seen: set[str] = set()
    for index, record in enumerate(scopes):
        if not isinstance(record, dict):
            problems.append(f"invalid scope entry {index}")
            continue
        raw_path = record.get("path")
        try:
            rel = _normalize_rel_path(raw_path if isinstance(raw_path, str) else "", "scope")
        except EvidenceError as exc:
            problems.append(f"invalid scope entry {index}: {exc}")
            continue
        if rel == "tmp/pi" or rel.startswith("tmp/pi/"):
            problems.append(f"invalid scope entry {index}: evidence directory not allowed")
            continue
        if rel in seen:
            problems.append(f"duplicate scope entry: {rel}")
            continue
        seen.add(rel)
        before, after = record.get("before"), record.get("after")
        if not _valid_fingerprint(before):
            problems.append(f"invalid before fingerprint for scope: {rel}")
        if after is None:
            detail = record.get("error") or "missing after fingerprint"
            problems.append(f"scope fingerprint failed: {rel}: {detail}")
        elif not _valid_fingerprint(after):
            problems.append(f"invalid after fingerprint for scope: {rel}")
        elif _valid_fingerprint(before):
            if before["kind"] != after["kind"]:
                problems.append(f"scope changed during run: {rel}")
            elif before["digest"] != after["digest"]:
                added, removed, changed = _entry_diff(before["entries"], after["entries"])
                problems.append(f"scope changed during run: {rel} "
                                f"(new={_bounded(added)} changed={_bounded(changed)} missing={_bounded(removed)})")


def _validate_env_metadata(evidence: dict[str, Any], problems: list[str]) -> None:
    if "env" not in evidence:
        return
    env = evidence["env"]
    if not isinstance(env, list):
        problems.append("invalid env metadata")
        return
    seen: set[str] = set()
    for index, item in enumerate(env):
        if not isinstance(item, dict):
            problems.append(f"invalid env entry {index}")
            continue
        name = item.get("name")
        if not isinstance(name, str) or not ENV_RE.fullmatch(name):
            problems.append(f"invalid env name in entry {index}")
            continue
        if name in seen:
            problems.append(f"duplicate env entry: {name}")
            continue
        seen.add(name)
        present, value = item.get("present"), item.get("value")
        if not isinstance(present, bool):
            problems.append(f"invalid env present flag: {name}")
        elif present and not isinstance(value, str):
            problems.append(f"invalid env value: {name}")
        elif not present and value is not None:
            problems.append(f"invalid env value for absent variable: {name}")


def _capture_env(names: list[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str) or not ENV_RE.fullmatch(name):
            raise EvidenceError(f"invalid env name: {name!r}")
        if name in seen:
            raise EvidenceError(f"duplicate env name: {name}")
        seen.add(name)
        present = name in os.environ
        records.append({"name": name, "present": present,
                        "value": os.environ.get(name) if present else None})
    return records


def _check_scopes_current(root: Path, evidence: dict[str, Any]) -> list[str]:
    if "scopes" not in evidence:
        return []
    scopes = evidence["scopes"]
    if not isinstance(scopes, list):
        return ["invalid scopes metadata"]
    issues: list[str] = []
    seen: set[str] = set()
    for index, record in enumerate(scopes):
        if not isinstance(record, dict):
            issues.append(f"invalid scope entry {index}")
            continue
        raw_path = record.get("path")
        try:
            rel = _normalize_rel_path(raw_path if isinstance(raw_path, str) else "", "scope")
        except EvidenceError as exc:
            issues.append(f"invalid scope entry {index}: {exc}")
            continue
        if rel in seen:
            issues.append(f"duplicate scope entry: {rel}")
            continue
        seen.add(rel)
        after = record.get("after")
        if after is None:
            issues.append(f"stale source: scope {rel} has no after fingerprint")
            continue
        if not _valid_fingerprint(after):
            issues.append(f"invalid after fingerprint for scope: {rel}")
            continue
        try:
            current = _snapshot_scope(root, rel)
        except EvidenceError as exc:
            issues.append(f"stale source: scope {rel} unavailable: {exc}")
            continue
        if current["kind"] != after["kind"] or current["digest"] != after["digest"]:
            added, removed, changed = _entry_diff(after["entries"], current["entries"])
            issues.append(f"stale source: scope {rel} changed since run "
                          f"(new={_bounded(added)} changed={_bounded(changed)} missing={_bounded(removed)})")
    return issues


@contextmanager
def _checkout_lock(root: Path, *, blocking: bool = True):
    lock_path = _walk_dir(root, ("tmp", "pi"), create=True) / ".lock"
    if lock_path.is_symlink():
        raise EvidenceError(f"symlink lock path not allowed: {lock_path}")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise EvidenceError("evidence checkout busy, retry after checks finish") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _write_exclusive(path: Path, data: bytes) -> None:
    if path.is_symlink() or path.exists():
        raise EvidenceError(f"refusing to overwrite: {path}")
    with path.open("xb") as handle:
        handle.write(data)


def _read_regular(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise EvidenceError(f"missing regular file: {path}")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise EvidenceError(f"unreadable regular file: {path}: {exc}") from exc


def _log_signature(path: Path) -> tuple[int, int, int, int, str]:
    stat = path.stat()
    return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, _sha256(_read_regular(path)))


def _parse_markers(text: str, profile: str) -> dict[str, Any]:
    exits, logs = [], []
    for line in (strip_ansi(line) for line in text.splitlines()):
        if (match := EXIT_RE.match(line)) is not None:
            exits.append(int(match.group(1)))
        if (match := LOG_RE.match(line)) is not None:
            logs.append(match.group(1))
    log_marker = (logs[-1] if profile == "shutdown" else logs[0]) if logs else None
    return {"exit_marker": exits[0] if exits else None, "log_marker": log_marker}


def _parse_gut_summary(text: str) -> dict[str, Any]:
    plain = [strip_ansi(line) for line in text.splitlines()]
    result: dict[str, Any] = {"found": False, "complete": False, "totals": None,
                              "final_marker": None, "row_lines": {}, "parse_errors": []}
    header = next((i for i in range(len(plain) - 1, -1, -1) if plain[i].strip() == "= Run Summary"), None)
    if header is None:
        return result
    totals_idx = next((i for i in range(header + 1, len(plain)) if plain[i].strip() == "Totals"), None)
    if totals_idx is None:
        return result
    final_idx, final_marker = None, None
    for i in range(totals_idx, len(plain)):
        stripped = plain[i].strip()
        if stripped.startswith("---- ") and stripped.endswith(" ----"):
            final_idx, final_marker = i, stripped
    totals = {key: 0 for key in TOTALS_KEYS}
    row_lines, parse_errors = {}, []
    field_map = {"Scripts": "scripts", "Tests": "tests", "Passing Tests": "passing_tests",
                 "Failing Tests": "failing_tests", "Risky/Pending": "risky_pending", "Orphans": "orphans",
                 "Errors": "errors", "Warnings": "warnings", "Deprecated": "deprecated"}
    for i in range(totals_idx + 1, final_idx if final_idx is not None else len(plain)):
        match = TOTAL_ROW_RE.match(plain[i].strip())
        if match is None:
            continue
        label, value = match.group(1), match.group(2).strip()
        if label == "Time":
            continue
        if value == "none":
            if label == "Tests":
                row_lines[label] = i + 1
            continue
        try:
            if label == "Asserts":
                if "/" in value:
                    left, right = value.split("/", 1)
                    totals["asserts_passing"], totals["asserts_total"] = int(left), int(right)
                else:
                    totals["asserts_passing"] = totals["asserts_total"] = int(value)
            else:
                totals[field_map[label]] = int(value)
        except (KeyError, ValueError):
            parse_errors.append(f"line {i + 1}: invalid {label} value {value!r}")
            continue
        row_lines[label] = i + 1
    return {"found": True, "complete": "Tests" in row_lines, "totals": totals,
            "final_marker": final_marker, "row_lines": row_lines, "parse_errors": parse_errors}


class _Diagnostics:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.samples: dict[str, list[dict[str, Any]]] = {}

    def add(self, category: str, location: str, message: str, *, log: str, line: int, count: int = 1) -> None:
        if count <= 0:
            return
        self.counts[category] = self.counts.get(category, 0) + count
        bucket = self.samples.setdefault(category, [])
        if len(bucket) < MAX_SAMPLES:
            bucket.append({"category": category, "location": location, "message": message[:300], "log": log, "line": line})

    def to_dict(self) -> dict[str, Any]:
        counts = {c: self.counts[c] for c in CATEGORY_ORDER if self.counts.get(c, 0) > 0}
        for category in sorted(self.counts):
            if category not in counts and self.counts[category] > 0:
                counts[category] = self.counts[category]
        return {"counts": counts, "total": sum(counts.values()),
                "samples": [s for c in counts for s in self.samples.get(c, [])]}


def _categories(line: str) -> list[str]:
    return [category for category, pattern in DIAG_PATTERNS if pattern.search(line)]


def _location(plain: list[str], index: int, log_name: str) -> str:
    match = AT_RE.search(plain[index]) or PATH_RE.search(plain[index])
    if match is not None:
        return f"{match.group(1)}:{match.group(2)}"
    for candidate in plain[index + 1 : index + 7]:
        if _categories(candidate):
            break
        match = AT_RE.search(candidate)
        if match is None and candidate.strip().startswith(("at:", "*Frame")):
            match = PATH_RE.search(candidate)
        if match is not None:
            return f"{match.group(1)}:{match.group(2)}"
    return f"{log_name}:{index + 1}"


def _diagnostic_events(text: str, log_name: str) -> Iterator[dict[str, Any]]:
    plain = [strip_ansi(line) for line in text.splitlines()]
    # Only a terminated section owns its detail lines. A partial wrapper
    # log must still pass through the ordinary diagnostic scanner.
    sections: dict[int, int] = {}
    start = None
    for index, line in enumerate(plain):
        if line.strip().startswith("--- GDScript warnings"):
            start = index
        elif start is not None and GDSCRIPT_WARNINGS_RE.match(line.strip()):
            sections[start] = index
            start = None

    end = -1
    details = 0
    for index, line in enumerate(plain):
        stripped = line.strip()
        if index in sections:
            end = sections[index]
            details = 0
            continue
        warning_match = GDSCRIPT_WARNINGS_RE.match(stripped)
        if warning_match is not None:
            # Some wrappers only print a count or a subset of the details.
            remaining = int(warning_match.group(1)) - (details if index == end else 0)
            if remaining > 0:
                yield {"category": "gdscript_warning", "location": f"{log_name}:{index + 1}",
                       "message": stripped, "log": log_name, "line": index + 1, "count": remaining}
            continue
        categories = _categories(line)
        if index < end and stripped:
            # Preserve independent errors, debugger breaks and other signals.
            # A WARNING line is one detail, not a second generic warning.
            if not categories or "warning" in categories:
                match = re.search(r"res://\S+|\S+/\S+|\S+\.gd(?::\d+)?", stripped)
                location = match.group() if match else f"{log_name}:{index + 1}"
                yield {"category": "gdscript_warning", "location": location, "message": stripped,
                       "log": log_name, "line": index + 1, "count": 1}
                categories = [category for category in categories if category != "warning"]
                details += 1
        if categories:
            location = _location(plain, index, log_name)
            for category in categories:
                yield {"category": category, "location": location, "message": stripped,
                       "log": log_name, "line": index + 1, "count": 1}


def _collect_diagnostics(text: str, log_name: str, collector: _Diagnostics) -> None:
    for event in _diagnostic_events(text, log_name):
        collector.add(event["category"], event["location"], event["message"],
                      log=event["log"], line=event["line"], count=event["count"])


def _gut_summary_events(summary: dict[str, Any], log_name: str) -> Iterator[dict[str, Any]]:
    totals = summary.get("totals")
    if not isinstance(totals, dict):
        return
    rows = summary.get("row_lines", {})
    for key, category, label in (("errors", "gut_error", "Errors"), ("warnings", "gut_warning", "Warnings"),
                                 ("orphans", "orphan", "Orphans"), ("deprecated", "deprecated", "Deprecated")):
        count = int(totals.get(key, 0))
        if count <= 0:
            continue
        line = rows.get(label)
        line_no = line if isinstance(line, int) else 0
        yield {"category": category, "location": f"{log_name}:{line_no}",
               "message": f"GUT summary {label}: {count}", "log": log_name, "line": line_no, "count": count}


def _add_gut_diagnostics(collector: _Diagnostics, summary: dict[str, Any], log_name: str) -> None:
    for event in _gut_summary_events(summary, log_name):
        collector.add(event["category"], event["location"], event["message"],
                      log=event["log"], line=event["line"], count=event["count"])


def _archived_text(attempt_dir: Path, name: Any) -> str | None:
    if not isinstance(name, str) or not ARCHIVE_RE.fullmatch(name):
        return None
    try:
        data = _read_regular(attempt_dir / name)
    except EvidenceError:
        return None
    return data.decode("utf-8", errors="replace")


def _check_gut_summary(summary: dict[str, Any], label: str, log_name: str,
                       collector: _Diagnostics, problems: list[str]) -> dict[str, int] | None:
    if not summary["found"] or not summary["complete"]:
        problems.append(f"{label} missing complete GUT Run Summary/Totals")
    problems.extend(f"{label} GUT summary parse error: {e}" for e in summary["parse_errors"])
    if not summary["found"]:
        return None
    totals = summary["totals"]
    if summary["final_marker"] != ALL_PASSED:
        problems.append(f"{label} GUT success marker missing (got {summary['final_marker']!r})")
    if totals["tests"] <= 0:
        problems.append(f"{label} GUT reported zero tests")
    if totals["failing_tests"] != 0 or totals["risky_pending"] != 0 or totals["passing_tests"] != totals["tests"]:
        problems.append(f"{label} GUT totals do not show all tests passing")
    if totals["asserts_total"] > 0 and totals["asserts_passing"] != totals["asserts_total"]:
        problems.append(f"{label} GUT failing asserts")
    _add_gut_diagnostics(collector, summary, log_name)
    return totals


def _unittest_result(text: str, spec: dict[str, Any], red: bool, problems: list[str]) -> dict[str, int] | None:
    side = "red" if red else "green"
    test = re.escape(spec["test"])
    end = "FAILED (failures=1)" if red else "OK"
    status = "FAIL" if red else "ok"
    events = re.findall(r"(?m)^(test\w+) \([^\n]+\) \.\.\. (.*)$", text)
    if (re.findall(r"(?m)^Ran (\d+) tests? in ", text) != ["1"]
            or not text.rstrip().endswith("\n" + end) or events != [(spec["test"], status)]):
        problems.append(f"{side}: expected one verbose unittest {spec['test']} with result {status}")
        return None
    if red:
        failures = re.findall(r"(?m)^AssertionError: (.*)$", text)
        if (len(failures) != 1 or spec["failure"] not in failures[0]
                or not re.search(rf"(?m)^FAIL: {test} \(", text)
                or text.count("Traceback (most recent call last):") != 1):
            problems.append("red: expected the named unittest assertion failure")
    if (re.search(r"(?m)^(?:ERROR:|(?:Import|ModuleNotFound|Syntax|Indentation)Error:)", text)
            or (not red and re.search(r"(?m)^(?:FAIL:|Traceback |AssertionError:)", text))):
        problems.append(f"{side}: unittest setup or execution error")
    return {"tests": 1, "passing_tests": int(not red), "failing_tests": int(red)}


def _gut_regression(text: str, spec: dict[str, Any], red: bool, problems: list[str]) -> dict[str, int] | None:
    side = "red" if red else "green"
    summary = _parse_gut_summary(text)
    totals = summary["totals"]
    lines = [s.strip() for s in text.splitlines()]
    rows = [m[1] for line in lines if (m := TOTAL_ROW_RE.match(line))]
    if (lines.count("= Run Summary") != 1 or not summary["complete"] or summary["parse_errors"]
            or len(rows) != len(set(rows))
            or not totals or totals["tests"] != 1 or totals["scripts"] != 1
            or totals["passing_tests"] != int(not red) or totals["failing_tests"] != int(red)
            or totals["errors"] or totals["risky_pending"]):
        problems.append(f"{side}: expected one GUT test with consistent totals and no errors or skips")
    events = text.partition("= Run Summary")[0]
    tests = re.findall(r"(?m)^\s*(?:\*\s+)?(test\w+)\s*$", events)
    if tests != [spec["test"]]:
        problems.append(f"{side}: expected only GUT test {spec['test']}")
    failures = re.findall(r"(?im)^[ \t]*\[failed\]:?[ \t]*(.*)$", events)
    if red:
        if (len(failures) != 1 or spec["failure"] not in failures[0]
                or events.find(spec["test"]) > events.lower().find("[failed]")
                or "fail" not in (summary["final_marker"] or "").lower()):
            problems.append("red: missing expected GUT assertion or failure marker")
    elif failures or summary["final_marker"] != ALL_PASSED:
        problems.append("green: expected GUT success without failures")
    return totals


def _check_regression(evidence: dict[str, Any], entries: list[tuple[str, dict[str, Any], str | None]],
                      problems: list[str]) -> dict[str, Any] | None:
    try:
        records = evidence.get("scopes")
        if not isinstance(records, list) or any(not isinstance(r, dict) or
                not _valid_fingerprint(r.get("before")) or not isinstance(r.get("path"), str) for r in records):
            raise EvidenceError("invalid regression scopes")
        spec = _regression_spec(evidence["regression"], [r["path"] for r in records])
        inputs = _fixture_inputs(records)
    except EvidenceError as exc:
        problems.append(str(exc))
        return None
    old = evidence.get("red_sources")
    if (not isinstance(old, dict) or set(old) != set(spec["implementation"])
            or not old.keys() <= inputs.keys()
            or any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in old.values())
            or all(inputs[p].startswith(f"f:{digest}:") for p, digest in old.items())):
        problems.append("missing or unchanged regression implementation")
    if (evidence.get("profile") or "unittest") != spec["runner"]:
        problems.append("regression runner mismatch")
    if type(evidence.get("red_exit")) is not int or evidence["red_exit"] != 1:
        problems.append(f"red: expected failure exit 1, got {evidence.get('red_exit')}")
    result = {"test": spec["test"], "base": spec["base"], "red_exit": evidence.get("red_exit"),
              "failure": spec["failure"]}
    for side, prefix in (("red", "red_"), ("green", "")):
        red = side == "red"
        commands = [strip_ansi(t) for k, _, t in entries if k == prefix + "command" and t]
        if len(commands) != 1:
            problems.append(f"{side}: missing or duplicate command log")
            continue
        command = commands[0]
        if spec["runner"] == "unittest":
            totals = _unittest_result(command, spec, red, problems)
        else:
            logs = [strip_ansi(t) for k, _, t in entries if k == prefix + "profile" and t]
            workers = [strip_ansi(t) for k, _, t in entries if k == prefix + "worker" and t]
            exits = [int(m[1]) for line in command.splitlines() if (m := EXIT_RE.match(line))]
            if (len(logs) != 1 or exits != [int(red)]
                    or sum(bool(LOG_RE.match(line)) for line in command.splitlines()) != 1):
                problems.append(f"{side}: invalid GUT wrapper markers or log")
                continue
            totals = _gut_regression(logs[0], spec, red, problems)
            if not workers and re.search(r"(?m)^\s*worker_logs:", command + "\n" + logs[0]):
                problems.append(f"{side}: GUT worker logs missing")
            if workers and (len(workers) != 1 or _gut_regression(workers[0], spec, red, problems) != totals):
                problems.append(f"{side}: GUT shard totals differ from parent")
            for text in [command, *logs, *workers]:
                if any(_categories(line) or "Parse Error:" in line for line in text.splitlines()):
                    problems.append(f"{side}: unexpected diagnostics in regression output")
                    break
        result[side] = totals
    return result


def _analyze(attempt_dir: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    exit_code = evidence.get("exit")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        problems.append("invalid exit value")
        exit_code = None
    profile = evidence.get("profile")
    if profile not in (None, *PROFILES):
        problems.append(f"invalid profile: {profile!r}")
    if profile not in PROFILES:
        profile = None
    requires = evidence.get("requires")
    if not isinstance(requires, list) or any(not isinstance(x, str) for x in requires):
        problems.append("invalid requires metadata")
        requires = []
    logs = evidence.get("logs")
    if not isinstance(logs, list):
        problems.append("invalid logs metadata")
        logs = []
    entries: list[tuple[str, dict[str, Any], str | None]] = []
    for index, entry in enumerate(logs):
        if not isinstance(entry, dict):
            problems.append(f"invalid log entry {index}")
            continue
        kind = str(entry.get("kind") or "log")
        archived = entry.get("archived")
        text: str | None = None
        if archived is None:
            source = entry.get("source") or f"entry {index}"
            problems.append(f"{kind} log unavailable: {source} ({entry.get('error') or 'missing'})")
        elif not isinstance(archived, str) or not ARCHIVE_RE.fullmatch(archived):
            problems.append(f"invalid archived log name: {archived!r}")
        else:
            text = _archived_text(attempt_dir, archived)
            if text is None:
                problems.append(f"missing archived log: {archived}")
        entries.append((kind, entry, text))

    command_text, command_found = "", False
    for kind, entry, text in entries:
        if kind == "command":
            command_found = True
            if entry.get("archived") != "command.log":
                problems.append("command output log is not command.log")
            if text is not None:
                command_text = text
            break
    if not command_found:
        problems.append("command output log missing")
    if exit_code is not None and exit_code != 0:
        problems.append(f"command exit {exit_code}")

    if profile is not None:
        markers = _parse_markers(command_text, profile)
        if profile in ("check", "gut"):
            if markers["exit_marker"] is None:
                problems.append("missing command EXIT marker")
            elif markers["exit_marker"] != exit_code:
                problems.append(f"EXIT marker {markers['exit_marker']} != exit {exit_code}")
        elif markers["exit_marker"] is not None and markers["exit_marker"] != exit_code:
            problems.append(f"EXIT marker {markers['exit_marker']} != exit {exit_code}")
        if markers["log_marker"] is None:
            problems.append("missing command LOG/log marker")
        if profile == "shutdown" and "=== Leaked instances (by class) ===" not in strip_ansi(command_text):
            problems.append("shutdown report header missing")

    profile_items = [(entry, text) for kind, entry, text in entries if kind == "profile"]
    profile_entry, profile_text = profile_items[0] if profile_items else (None, None)
    if profile_text == "":
        problems.append("profile log empty")
    explicit_items = [(entry, text) for kind, entry, text in entries if kind == "explicit" and text is not None]
    worker_items = [(entry, text) for kind, entry, text in entries if kind == "worker"]
    all_texts = [text for kind, _, text in entries if text is not None and not kind.startswith("red_")]
    for requirement in requires:
        if not any(requirement in text for text in all_texts if text):
            problems.append(f"required text not found: {requirement}")

    collector = _Diagnostics()
    sources = [(text, str(entry.get("archived") or "log")) for entry, text in explicit_items]
    if profile_text is not None:
        sources.append((profile_text, str((profile_entry or {}).get("archived") or "log")))
        if profile == "gut":
            sources.extend((text, str(entry.get("archived") or "worker.log"))
                           for entry, text in worker_items if text is not None)
    else:
        sources.append((command_text, "command.log"))
        if profile == "gut":
            sources.extend((text, str(entry.get("archived") or "worker.log"))
                           for entry, text in worker_items if text is not None)
    for text, log_name in sources:
        _collect_diagnostics(text, log_name, collector)

    totals: dict[str, int] | None = None
    worker_totals: list[dict[str, int] | None] | None = None
    if profile == "gut":
        worker_totals = []
        if profile_text is not None:
            primary = str((profile_entry or {}).get("archived") or "log")
            totals = _check_gut_summary(_parse_gut_summary(profile_text), "main", primary, collector, problems)
        for index, (entry, text) in enumerate(worker_items):
            name = str(entry.get("archived") or f"worker_{index:03d}.log")
            worker_totals.append(None if text is None else _check_gut_summary(
                _parse_gut_summary(text), f"worker {index}", name, collector, problems))
        if worker_items:
            if totals is None:
                problems.append("main GUT summary missing; cannot verify worker sum")
            elif len(worker_totals) != len(worker_items) or any(item is None for item in worker_totals):
                problems.append("worker totals incomplete; cannot verify worker sum")
            elif _combine_totals(worker_totals) != totals:
                problems.append("worker totals sum does not match combined totals")
    elif profile == "check" and profile_text is not None:
        if not any(GDSCRIPT_WARNINGS_RE.match(strip_ansi(line).strip()) for line in profile_text.splitlines()):
            problems.append("check log missing GDSCRIPT_WARNINGS completion marker")

    _validate_scope_metadata(evidence, problems)
    _validate_env_metadata(evidence, problems)

    paired = None
    if "regression" in evidence:
        paired = _check_regression(evidence, entries, problems)
        if paired and profile is None:
            totals = paired.get("green")
    elif any(k.startswith("red_") for k, _, _ in entries):
        problems.append("unexpected regression logs")
    summary = {"kind": profile or "generic", "parsed": profile == "gut" and totals is not None}
    if paired:
        summary.update(kind=profile or "unittest", parsed=totals is not None, regression=paired)
    diagnostics = collector.to_dict()
    return {
        "totals": totals, "worker_totals": worker_totals, "diagnostics": diagnostics,
        "problems": problems,
        "verdict": "fail" if problems else ("review" if diagnostics["total"] > 0 else "pass"),
        "summary": summary,
    }


def _combine_totals(items: list[Any]) -> dict[str, int]:
    return {key: sum(int(item.get(key, 0)) for item in items if item is not None) for key in TOTALS_KEYS}


def _attempt_numbers(label_dir: Path) -> list[int]:
    numbers: list[int] = []
    for entry in label_dir.iterdir():
        if not ATTEMPT_RE.fullmatch(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir():
            raise EvidenceError(f"unsafe attempt entry: {entry}")
        numbers.append(int(entry.name))
    if len(numbers) != len(set(numbers)):
        raise EvidenceError(f"duplicate attempt numbers in {label_dir}")
    return sorted(numbers)


def _run_process(command: list[str], root: Path, *, env: dict[str, str] | None = None) -> tuple[int, bytes]:
    try:
        completed = subprocess.run(command, cwd=str(root), env=env, shell=False, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, check=False)
        return int(completed.returncode), completed.stdout or b""
    except OSError as exc:
        return 127, f"pi_evidence: failed to launch command: {exc}\n".encode("utf-8")


def _print_report(stream: TextIO, *, task: str, label: str, attempt: str, verdict: str,
                  exit_code: int | None, analysis: dict[str, Any] | None,
                  extra_problems: list[str] | None = None) -> None:
    print(f"{task}/{label}/{attempt}: {verdict.upper()}", file=stream)
    if exit_code is not None:
        print(f"  exit: {exit_code}", file=stream)
    if analysis is not None:
        summary = analysis.get("summary") or {"kind": "generic", "parsed": False}
        suffix = "(parsed totals)" if summary.get("parsed") else "(no parsed suite totals)"
        print(f"  summary: {summary.get('kind')} {suffix}", file=stream)
        if summary.get("regression"):
            print("  regression: " + format_regression(summary["regression"]), file=stream)
        totals = analysis.get("totals")
        if isinstance(totals, dict):
            print("  totals: " + " ".join(f"{k}={v}" for k, v in totals.items()), file=stream)
        diagnostics = analysis.get("diagnostics") or {}
        counts = diagnostics.get("counts") or {}
        print("  diagnostics: " + (", ".join(f"{k}={v}" for k, v in counts.items()) if counts else "none"), file=stream)
        for sample in diagnostics.get("samples", []):
            print(f"    {sample['category']} {sample['location']}: {sample['message']}", file=stream)
    problems = list((analysis or {}).get("problems", []))
    for problem in extra_problems or []:
        if problem not in problems:
            problems.append(problem)
    for problem in problems:
        print(f"  problem: {problem}", file=stream)


def _copy_log(root: Path, attempt_dir: Path, manifest: dict[str, str], archive: str,
              source: str, kind: str, precheck: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"kind": kind, "source": source.strip()[:300], "archived": None, "sha256": None, "error": None}
    try:
        resolved = _resolve_inside(root, source, kind=f"{kind} log", must_exist=True)
        if precheck is not None:
            precheck(resolved)
        data = _read_regular(resolved)
        _write_exclusive(attempt_dir / archive, data)
        digest = _sha256(data)
        manifest[archive] = digest
        relative = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else str(resolved)
        entry.update(source=relative, archived=archive, sha256=digest)
    except EvidenceError as exc:
        entry["error"] = str(exc)
    return entry


def _regression_spec(raw: Any, scopes: list[str] | None) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) != {"base", "implementation", "test", "failure", "runner"}:
        raise EvidenceError("regression requires base, implementation, test, failure and runner")
    if not isinstance(raw["base"], str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", raw["base"]):
        raise EvidenceError("regression base must be a full Git commit ID")
    if raw["runner"] not in ("gut", "unittest"):
        raise EvidenceError("regression runner must be gut or unittest")
    if not isinstance(raw["test"], str) or not re.fullmatch(r"test[_a-zA-Z0-9]+", raw["test"]):
        raise EvidenceError("regression needs a single test method name")
    failure = raw["failure"]
    if not isinstance(failure, str) or not failure.strip() or not failure.isprintable():
        raise EvidenceError("regression needs a nonempty single-line failure literal")
    files = raw["implementation"]
    if not isinstance(files, list) or not files or not scopes:
        raise EvidenceError("regression requires implementation files and input scopes")
    for path in files:
        if (_normalize_rel_path(path, "implementation") != path or path == "."
                or not path.isprintable() or files.count(path) != 1):
            raise EvidenceError(f"invalid or duplicate implementation file: {path}")
        if not any(s == "." or s == path or path.startswith(s + "/") for s in scopes):
            raise EvidenceError(f"implementation outside regression scopes: {path}")
    return raw


def _old_sources(root: Path, spec: dict[str, Any]) -> dict[str, bytes]:
    def git(*args: str) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_NO_LAZY_FETCH"] = "1"
        result = subprocess.run(["git", "--no-replace-objects", "--literal-pathspecs", *args],
                                cwd=root, capture_output=True, env=env)
        if result.returncode:
            raise EvidenceError(f"cannot read local Git base: {result.stderr.decode(errors='replace')[:240]}")
        return result.stdout

    base = spec["base"]
    if git("cat-file", "-t", base).strip() != b"commit":
        raise EvidenceError("regression base must identify a commit")
    old = {}
    for path in spec["implementation"]:
        entry = git("ls-tree", "-z", base, "--", path)
        header, _, name = entry.partition(b"\t")
        if not header.startswith((b"100644 blob ", b"100755 blob ")) or name != os.fsencode(path) + b"\0":
            raise EvidenceError(f"missing or non-regular implementation at base: {path}")
        old[path] = git("cat-file", "blob", header.split()[2].decode("ascii"))
    return old


def _fixture_inputs(records: list[dict[str, Any]]) -> dict[str, str]:
    inputs = {}
    for record in records:
        for path, fingerprint in record["before"]["entries"].items():
            parts = path.split("/")
            if ".godot" in parts:
                continue  # each fixture rebuilds its own imports
            if not fingerprint.startswith("f:") or ".git" in parts:
                raise EvidenceError(f"unsafe regression input (expected regular file): {path}")
            inputs[path] = fingerprint
    return inputs


def _check_fixture_files(project: Path, expected: dict[str, str]) -> None:
    for path, fingerprint in expected.items():
        _, source, kind = _resolve_scope(project, path)
        if kind != "file":
            raise EvidenceError(f"fixture input is no longer a file: {path}")
        digest, size = _hash_regular_file(source)
        if f"f:{digest}:{size}" != fingerprint:
            raise EvidenceError(f"regression fixture input changed: {path}")


def _fixture_run(root: Path, attempt_dir: Path, command: list[str], profile: str | None,
                 inputs: dict[str, str], overlay: dict[str, bytes], prefix: str) -> dict[str, Any]:
    """Copy only snapshotted regular files. Do not reuse outputs, caches or hard links."""
    with tempfile.TemporaryDirectory(prefix="pi-regression-") as folder:
        scratch = Path(folder).resolve()
        if scratch.is_relative_to(root):
            raise EvidenceError("regression temporary directory must be outside the checkout")
        project = scratch / "project"
        project.mkdir()
        expected = {}
        for path, fingerprint in inputs.items():
            dst = project / path
            dst.parent.mkdir(parents=True, exist_ok=True)
            if path in overlay:
                data = overlay[path]
                dst.write_bytes(data)
                fingerprint = f"f:{_sha256(data)}:{len(data)}"
            else:
                shutil.copyfile(root / path, dst, follow_symlinks=False)
            if dst.is_symlink():
                raise EvidenceError(f"regression input changed to a symlink: {path}")
            dst.chmod(0o700 if (root / path).stat().st_mode & 0o111 else 0o600)
            expected[path] = fingerprint
        _check_fixture_files(project, expected)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "PYTHONPATH"}
        env["PWD"] = str(project)
        for key in FIXTURE_DIRS:
            (scratch / key).mkdir()
            env[key] = str(scratch / key)
        result = _capture_run(project, attempt_dir, command, profile, [], prefix=prefix, env=env)
        _check_fixture_files(project, expected)
        for log in result["logs"]:
            if log["source"] in inputs:
                raise EvidenceError(f"regression log was a pre-existing input: {log['source']}")
        return result


def _capture_run(root: Path, attempt_dir: Path, command: list[str], profile: str | None,
                 baselines: list[tuple[str, Any]], *, prefix: str = "",
                 env: dict[str, str] | None = None) -> dict[str, Any]:
    exit_code, command_bytes = _run_process(command, root, env=env)
    archive = prefix + "command.log"
    _write_exclusive(attempt_dir / archive, command_bytes)
    manifest = {archive: _sha256(command_bytes)}
    command_text = command_bytes.decode("utf-8", errors="replace")
    logs: list[dict[str, Any]] = [{"kind": "command", "source": None, "archived": archive,
                                   "sha256": manifest[archive], "error": None}]
    log_counter = 0
    for raw, baseline in baselines:
        def fresh(resolved: Path, expected: Any = baseline) -> None:
            if expected is not None and _log_signature(resolved) == expected:
                raise EvidenceError("log was not new or updated")
        entry = _copy_log(root, attempt_dir, manifest, f"{prefix}log_{log_counter:03d}.log", raw, "explicit", fresh)
        log_counter += int(entry["archived"] is not None)
        logs.append(entry)
    profile_text: str | None = None
    if profile is not None:
        log_marker = _parse_markers(command_text, profile)["log_marker"]
        if log_marker is not None:
            entry = _copy_log(root, attempt_dir, manifest, f"{prefix}log_{log_counter:03d}.log", log_marker, "profile")
            if entry["archived"] is not None:
                log_counter += 1
                profile_text = _archived_text(attempt_dir, entry["archived"])
            logs.append(entry)
    if profile == "gut":
        worker_raws: list[str] = []
        for scan in (command_text, profile_text or ""):
            for line in strip_ansi(scan).splitlines():
                match = re.match(r"^\s*worker_logs:\s*(.+?)\s*$", line)
                if match is not None:
                    for raw in (item.strip() for item in match.group(1).split(",")):
                        if raw and raw not in worker_raws:
                            worker_raws.append(raw)
        for worker_index, raw in enumerate(worker_raws):
            logs.append(_copy_log(root, attempt_dir, manifest, f"{prefix}worker_{worker_index:03d}.log", raw, "worker"))
    for log in logs:
        log["kind"] = prefix + log["kind"]
    return {"manifest": manifest, "logs": logs, "exit": exit_code}


def run_command(root: Path, task: str, label: str, option_logs: list[str], profile: str | None,
                requires: list[str], command: list[str], *, scopes: list[str] | None = None,
                env_names: list[str] | None = None, regression: dict[str, Any] | None = None,
                out: TextIO = sys.stdout) -> int:
    root = root.resolve(strict=True)
    _validate_name(task, "task")
    _validate_name(label, "label")
    for raw in option_logs:
        _resolve_inside(root, raw, kind="log", must_exist=False)
    scope_paths: list[str] = []
    for raw in scopes or []:
        rel = _normalize_rel_path(raw, "scope")
        _resolve_scope(root, rel)
        if rel in scope_paths:
            raise EvidenceError(f"duplicate scope: {raw}")
        scope_paths.append(rel)
    if regression is not None:
        _regression_spec(regression, scope_paths)
        if option_logs or profile not in (None, "gut") or (profile or "unittest") != regression["runner"]:
            raise EvidenceError("regression supports unittest or --profile gut without --log")
        if any(str(root) in arg for arg in command):
            raise EvidenceError("use fixture-relative argv instead of absolute checkout paths")
        for key in env_names or []:
            if key in (*FIXTURE_DIRS, "PWD", "PYTHONPATH") or key.startswith("GIT_"):
                raise EvidenceError(f"cannot record fixture-managed environment variable: {key}")
    env_records = _capture_env(list(env_names or []))
    with _checkout_lock(root):
        baselines = [(raw, _log_signature(path) if path.exists() else None)
                     for raw in option_logs
                     for path in [_resolve_inside(root, raw, kind="log", must_exist=False)]]
        scope_records: list[dict[str, Any]] = []
        for rel in scope_paths:
            scope_records.append({"path": rel, "before": _snapshot_scope(root, rel),
                                  "after": None, "error": None})
        _walk_dir(root, ("tmp", "pi", task), create=True)
        label_dir = _walk_dir(root, ("tmp", "pi", task, label), create=True)
        numbers = _attempt_numbers(label_dir)
        attempt_name = f"{(max(numbers) + 1) if numbers else 1:04d}"
        attempt_dir = label_dir / attempt_name
        attempt_dir.mkdir(exist_ok=False)
        started_ns = time.time_ns()
        if regression is None:
            captured = _capture_run(root, attempt_dir, command, profile, baselines)
        else:
            try:
                inputs = _fixture_inputs(scope_records)
                old = _old_sources(root, regression)
                if not old.keys() <= inputs.keys():
                    raise EvidenceError("regression implementation missing from current input files")
                if all(inputs[k] == f"f:{_sha256(v)}:{len(v)}" for k, v in old.items()):
                    raise EvidenceError("regression implementation unchanged from base")
                red = _fixture_run(root, attempt_dir, command, profile, inputs, old, "red_")
                captured = _fixture_run(root, attempt_dir, command, profile, inputs, {}, "")
            except OSError as exc:
                raise EvidenceError(f"cannot prepare regression fixtures: {exc}") from exc
            captured["logs"].extend(red["logs"])
            captured["manifest"].update(red["manifest"])
            captured["regression"] = regression
            captured["red_exit"] = red["exit"]
            captured["red_sources"] = {k: _sha256(v) for k, v in old.items()}
        exit_code = captured["exit"]
        for record in scope_records:
            try:
                record["after"] = _snapshot_scope(root, record["path"])
            except EvidenceError as exc:
                record["error"] = str(exc)
        draft = {"schema": SCHEMA, "task": task, "label": label, "attempt": attempt_name,
                 "started_ns": started_ns,
                 "command": list(command), "profile": profile,
                 "requires": list(requires), "scopes": scope_records, "env": env_records,
                 **captured}
        analysis = _analyze(attempt_dir, draft)
        _write_exclusive(attempt_dir / "evidence.json", (json.dumps({**draft, **analysis}, indent=2) + "\n").encode("utf-8"))
    _print_report(out, task=task, label=label, attempt=attempt_name, verdict=analysis["verdict"],
                  exit_code=exit_code, analysis=analysis)
    print(f"  evidence: tmp/pi/{task}/{label}/{attempt_name}/evidence.json", file=out)
    return {"pass": 0, "review": 2, "fail": 1}[analysis["verdict"]]


def _normalize_attempt(raw: Any, what: str = "attempt") -> str:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise EvidenceError(f"invalid {what}: {raw!r}")
    text = str(raw)
    if not ATTEMPT_RE.fullmatch(text):
        raise EvidenceError(f"invalid {what}: {raw!r}")
    return f"{int(text):04d}"


def _normalize_baseline(raw: Any, where: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        parts = raw.split("/")
        if len(parts) != 3:
            raise EvidenceError(f"plan {where}: baseline must be task/label/attempt")
        task, label, attempt = parts
    elif isinstance(raw, dict):
        unknown = set(raw) - {"task", "label", "attempt"}
        if unknown:
            raise EvidenceError(f"plan {where}: unknown baseline keys: {sorted(unknown)}")
        task, label, attempt = raw.get("task"), raw.get("label"), raw.get("attempt")
    else:
        raise EvidenceError(f"plan {where}: invalid baseline")
    if not isinstance(task, str) or not isinstance(label, str):
        raise EvidenceError(f"plan {where}: baseline task and label must be strings")
    _validate_name(task, "baseline task")
    _validate_name(label, "baseline label")
    return {"task": task, "label": label, "attempt": _normalize_attempt(attempt, "baseline attempt")}


def _normalize_suite_dict(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvidenceError(f"plan {where}: suite spec must be an object")
    unknown = set(raw) - {"kind", "parsed", "totals"}
    if unknown:
        raise EvidenceError(f"plan {where}: unknown suite keys: {sorted(unknown)}")
    kind = raw.get("kind")
    if kind is not None and (not isinstance(kind, str) or not kind):
        raise EvidenceError(f"plan {where}: suite kind must be a non-empty string")
    parsed = raw.get("parsed")
    if parsed is not None and not isinstance(parsed, bool):
        raise EvidenceError(f"plan {where}: suite parsed must be a boolean")
    totals = raw.get("totals")
    clean_totals = None
    if totals is not None:
        if not isinstance(totals, dict):
            raise EvidenceError(f"plan {where}: suite totals must be an object")
        clean_totals = {}
        for key, value in totals.items():
            if key not in TOTALS_KEYS:
                raise EvidenceError(f"plan {where}: unknown suite total: {key!r}")
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise EvidenceError(f"plan {where}: invalid suite total {key}={value!r}")
            clean_totals[key] = value
    if kind is None and parsed is None and clean_totals is None:
        raise EvidenceError(f"plan {where}: empty suite spec")
    return {"kinds": [kind] if kind is not None else None, "parsed": parsed, "totals": clean_totals}


def _normalize_suites(raw: Any, where: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        if not raw:
            raise EvidenceError(f"plan {where}: suite kind must not be empty")
        return {"kinds": [raw], "parsed": None, "totals": None}
    if isinstance(raw, list):
        if not raw:
            raise EvidenceError(f"plan {where}: suites must not be empty")
        if all(isinstance(item, str) for item in raw):
            if any(not item for item in raw):
                raise EvidenceError(f"plan {where}: suite kind must not be empty")
            return {"kinds": list(raw), "parsed": None, "totals": None}
        if all(isinstance(item, dict) for item in raw):
            if len(raw) != 1:
                raise EvidenceError(f"plan {where}: one check supports one suite summary")
            return _normalize_suite_dict(raw[0], where)
        raise EvidenceError(f"plan {where}: invalid suites list")
    if isinstance(raw, dict):
        return _normalize_suite_dict(raw, where)
    raise EvidenceError(f"plan {where}: invalid suites value")


def _normalize_coverage(raw: Any, where: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = {"files": [raw]}
    elif isinstance(raw, list):
        raw = {"files": raw}
    if not isinstance(raw, dict):
        raise EvidenceError(f"plan {where}: invalid coverage value")
    allowed = {"files", "paths", "min_tests", "max_tests", "min_scripts", "require_parsed"}
    unknown = set(raw) - allowed
    if unknown:
        raise EvidenceError(f"plan {where}: unknown coverage keys: {sorted(unknown)}")
    if "files" in raw and "paths" in raw:
        raise EvidenceError(f"plan {where}: use only one of files or paths")
    clean: dict[str, Any] = {}
    raw_files = raw.get("files", raw.get("paths"))
    if raw_files is not None:
        if not isinstance(raw_files, list) or any(not isinstance(item, str) for item in raw_files):
            raise EvidenceError(f"plan {where}: coverage files must be a list of strings")
        files: list[str] = []
        for item in raw_files:
            rel = _normalize_rel_path(item, "coverage")
            if rel == ".":
                raise EvidenceError(f"plan {where}: coverage file must name a file: {item}")
            if rel in files:
                raise EvidenceError(f"plan {where}: duplicate coverage file: {rel}")
            files.append(rel)
        clean["files"] = files
    for key in ("min_tests", "max_tests", "min_scripts"):
        value = raw.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise EvidenceError(f"plan {where}: {key} must be a non-negative integer")
            clean[key] = value
    if "require_parsed" in raw:
        if not isinstance(raw["require_parsed"], bool):
            raise EvidenceError(f"plan {where}: require_parsed must be a boolean")
        clean["require_parsed"] = raw["require_parsed"]
    if not clean:
        raise EvidenceError(f"plan {where}: empty coverage spec")
    return clean


def _normalize_plan_scopes(raw: Any, where: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise EvidenceError(f"plan {where}: scopes must be a list of relative paths")
    result: list[str] = []
    for item in raw:
        rel = _normalize_rel_path(item, "scope")
        if rel == "tmp/pi" or rel.startswith("tmp/pi/"):
            raise EvidenceError(f"plan {where}: scope may not include evidence directory: {item}")
        if rel in result:
            raise EvidenceError(f"plan {where}: duplicate scope: {item}")
        result.append(rel)
    return result


def _normalize_plan_env(raw: Any, where: str) -> dict[str, Any]:
    if raw is None:
        return {}
    mapping: dict[str, Any] = {}
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                name, value = item, _UNSET
            elif isinstance(item, dict):
                unknown = set(item) - {"name", "value"}
                if unknown:
                    raise EvidenceError(f"plan {where}: unknown env keys: {sorted(unknown)}")
                name = item.get("name")
                value = item.get("value", _UNSET)
                if value is not None and not isinstance(value, str) and value is not _UNSET:
                    raise EvidenceError(f"plan {where}: env value must be a string or null")
            else:
                raise EvidenceError(f"plan {where}: invalid env list entry")
            if not isinstance(name, str) or not ENV_RE.fullmatch(name):
                raise EvidenceError(f"plan {where}: invalid env name: {name!r}")
            if name in mapping:
                raise EvidenceError(f"plan {where}: duplicate env name: {name}")
            mapping[name] = value
        return mapping
    if isinstance(raw, dict):
        for name, value in raw.items():
            if not isinstance(name, str) or not ENV_RE.fullmatch(name):
                raise EvidenceError(f"plan {where}: invalid env name: {name!r}")
            if value is not None and not isinstance(value, str):
                raise EvidenceError(f"plan {where}: env value for {name} must be a string or null")
            mapping[name] = value
        return mapping
    raise EvidenceError(f"plan {where}: invalid env value")


PLAN_TOP_KEYS = {"schema", "checks"}
PLAN_CHECK_KEYS = {"task", "label", "labels", "argv", "suites", "coverage", "scopes", "env", "baseline", "regression"}
PLAN_OVERRIDE_KEYS = PLAN_CHECK_KEYS - {"task", "labels"}


def _normalize_check(task: str, label: str, entry: dict[str, Any]) -> dict[str, Any]:
    where = f"{task}/{label}"
    argv = entry.get("argv")
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) for arg in argv):
        raise EvidenceError(f"plan {where}: argv must be a non-empty list of strings")
    if "baseline" not in entry:
        raise EvidenceError(f"plan {where}: missing explicit baseline (use null for none)")
    scopes = _normalize_plan_scopes(entry["scopes"], where) if "scopes" in entry else None
    return {
        "task": task,
        "label": label,
        "argv": list(argv),
        "suites": _normalize_suites(entry.get("suites"), where) if "suites" in entry else None,
        "coverage": _normalize_coverage(entry.get("coverage"), where) if "coverage" in entry else None,
        "scopes": scopes,
        "regression": _regression_spec(entry["regression"], scopes) if "regression" in entry else None,
        "env": _normalize_plan_env(entry["env"], where) if "env" in entry else None,
        "baseline": _normalize_baseline(entry["baseline"], where),
    }


def _reject_unknown_keys(mapping: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise EvidenceError(f"plan {where}: unknown keys: {unknown}")


def expand_batch_checks(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, dict):
        raise EvidenceError("plan must be a JSON object with schema and checks")
    _reject_unknown_keys(raw, PLAN_TOP_KEYS, "plan")
    if "schema" not in raw:
        raise EvidenceError("plan missing schema")
    schema = raw.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != 1:
        raise EvidenceError(f"unsupported plan schema: {schema!r}")
    entries = raw.get("checks")
    if not isinstance(entries, list):
        raise EvidenceError("plan checks must be a list")
    expanded: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        where = f"checks[{index}]"
        if not isinstance(entry, dict):
            raise EvidenceError(f"plan {where} must be an object")
        _reject_unknown_keys(entry, PLAN_CHECK_KEYS, where)
        task = entry.get("task")
        if not isinstance(task, str):
            raise EvidenceError(f"plan {where} missing task id")
        _validate_name(task, "plan task")
        if "label" in entry and "labels" in entry:
            raise EvidenceError(f"plan {where}: use only one of label or labels")
        label_items: list[tuple[str, dict[str, Any]]] = []
        if "label" in entry:
            if not isinstance(entry["label"], str):
                raise EvidenceError(f"plan {where}: label must be a string")
            label_items.append((entry["label"], {}))
        elif "labels" in entry:
            spec = entry["labels"]
            if isinstance(spec, str):
                label_items.append((spec, {}))
            elif isinstance(spec, list):
                for item in spec:
                    if isinstance(item, str):
                        label_items.append((item, {}))
                    elif isinstance(item, dict) and isinstance(item.get("label"), str):
                        _reject_unknown_keys(item, PLAN_OVERRIDE_KEYS, f"{where} labels")
                        label_items.append((item["label"], {k: v for k, v in item.items() if k != "label"}))
                    else:
                        raise EvidenceError(f"plan {where}: labels list must contain labels or objects")
            elif isinstance(spec, dict):
                for label, overrides in spec.items():
                    if overrides is None:
                        overrides = {}
                    if not isinstance(label, str) or not isinstance(overrides, dict):
                        raise EvidenceError(f"plan {where}: labels mapping must map labels to objects")
                    _reject_unknown_keys(overrides, PLAN_OVERRIDE_KEYS - {"label"}, f"{where} labels")
                    label_items.append((label, overrides))
            else:
                raise EvidenceError(f"plan {where}: labels must be a string, list or object")
        else:
            raise EvidenceError(f"plan {where}: missing label")
        if not label_items:
            raise EvidenceError(f"plan {where}: no labels specified")
        for label, overrides in label_items:
            _validate_name(label, "plan label")
            merged = {k: v for k, v in entry.items() if k not in ("label", "labels")}
            merged.update(overrides)
            check = _normalize_check(task, label, merged)
            pair = (task, label)
            if pair in seen_pairs:
                raise EvidenceError(f"plan duplicate check: {task}/{label}")
            seen_pairs.add(pair)
            expanded.append(check)
    if not expanded:
        raise EvidenceError("plan has no expected checks")
    return expanded


def _extract_script(event: dict[str, Any], around: list[str], context_before: list[str]) -> str:
    location = str(event.get("location") or "")
    log_name = str(event.get("log") or "")
    script = ""
    loc = location
    if "::" in loc:
        loc = loc.split("::", 1)[0]
    if ":" in loc:
        path, maybe_line = loc.rsplit(":", 1)
        if maybe_line.isdigit():
            if path != log_name:
                script = path
        else:
            script = loc
    elif loc and loc != log_name:
        script = loc
    if not script:
        match = PATH_RE.search(str(event.get("message") or ""))
        if match is not None:
            script = match.group(1)
    if not script:
        for line in around:
            match = PATH_RE.search(line)
            if match is not None:
                script = match.group(1)
                break
    if not script:
        pattern = re.compile(r"(?:File\s+\"|at:\s*|^\s*)([A-Za-z0-9_./-]+\.(?:gd|cpp|mm|c|h|py|tscn|tres|json))")
        for line in [str(event.get("message") or ""), *context_before, *around]:
            match = pattern.search(line)
            if match is not None:
                script = match.group(1)
                break
    script = strip_ansi(script).strip().replace("\\", "/")
    while script.startswith("./"):
        script = script[2:]
    if script.startswith("res://"):
        script = script[6:]
    script = re.sub(r":[0-9]+(?::[0-9]+)?$", "", script)
    return script


def _extract_test(event: dict[str, Any], context_before: list[str]) -> str:
    message = strip_ansi(str(event.get("message") or ""))
    for pattern in (r"\b(test_[A-Za-z0-9_.-]+)\b", r"\b(Test[A-Za-z0-9_]+)\b"):
        match = re.search(pattern, message)
        if match is not None:
            return match.group(1)
    for line in reversed(context_before[-12:]):
        stripped = line.strip()
        match = re.match(r"^\*\s+([A-Za-z0-9_./-]+)$", stripped)
        if match is not None and not stripped.startswith("*Frame"):
            return match.group(1)
        match = re.match(r"^(?:TEST|test|Running test|RUN)\s*[:=]\s*(\S+)", stripped)
        if match is not None:
            return match.group(1)
        match = re.search(r"\b(test_[A-Za-z0-9_.-]+)\b", stripped)
        if match is not None:
            return match.group(1)
    return ""


def _normalize_signature_message(message: str) -> str:
    text = re.sub(r"\s+", " ", strip_ansi(str(message))).strip()
    text = re.sub(r"^GUT summary ([A-Za-z]+):\s*[0-9]+$", r"GUT summary \1", text)
    text = re.sub(r"\b0x[0-9a-fA-F]+\b", "<hex>", text)
    text = re.sub(r"([A-Za-z0-9_./-]+\.(?:gd|cpp|mm|c|h|py|tscn|tres|json)):[0-9]+(?::[0-9]+)?",
                  r"\1:<line>", text)
    text = re.sub(r"\bline [0-9]+\b", "line <n>", text)
    text = re.sub(r"\b(Node|Object|Resource|RID):[0-9]+\b", r"\1:<id>", text)
    return text


def _archived_entries(attempt_dir: Path, evidence: dict[str, Any]) -> list[tuple[str, dict[str, Any], str | None]]:
    result: list[tuple[str, dict[str, Any], str | None]] = []
    logs = evidence.get("logs")
    if not isinstance(logs, list):
        return result
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "log")
        text = _archived_text(attempt_dir, entry.get("archived"))
        result.append((kind, entry, text))
    return result


def _signature_sources(attempt_dir: Path, evidence: dict[str, Any]) -> list[tuple[str, str]]:
    entries = _archived_entries(attempt_dir, evidence)
    command_text = ""
    for kind, _entry, text in entries:
        if kind == "command":
            command_text = text or ""
            break
    profile_items = [(entry, text) for kind, entry, text in entries if kind == "profile"]
    profile_entry, profile_text = profile_items[0] if profile_items else (None, None)
    explicit_items = [(entry, text) for kind, entry, text in entries if kind == "explicit" and text is not None]
    worker_items = [(entry, text) for kind, entry, text in entries if kind == "worker"]
    profile = evidence.get("profile") if evidence.get("profile") in PROFILES else None
    sources: list[tuple[str, str]] = []
    for entry, text in explicit_items:
        if text is not None:
            sources.append((text, str(entry.get("archived") or "log")))
    if profile_text is not None:
        sources.append((profile_text, str((profile_entry or {}).get("archived") or "log")))
        if profile == "gut":
            sources.extend((text, str(entry.get("archived") or "worker.log"))
                           for entry, text in worker_items if text is not None)
    else:
        sources.append((command_text, "command.log"))
        if profile == "gut":
            sources.extend((text, str(entry.get("archived") or "worker.log"))
                           for entry, text in worker_items if text is not None)
    return sources


def _iter_signature_events(attempt_dir: Path, evidence: dict[str, Any]) -> Iterator[tuple[dict[str, Any], list[str], list[str], list[str]]]:
    for text, log_name in _signature_sources(attempt_dir, evidence):
        plain = [strip_ansi(line) for line in text.splitlines()]
        for event in _diagnostic_events(text, log_name):
            index = max(0, min(len(plain), int(event.get("line", 1)) - 1))
            before = plain[max(0, index - 12):index]
            around = plain[max(0, index - 10):min(len(plain), index + 5)]
            yield event, before, around, plain
    profile = evidence.get("profile")
    if profile == "gut":
        entries = _archived_entries(attempt_dir, evidence)
        profile_items = [(entry, text) for kind, entry, text in entries if kind == "profile" and text is not None]
        worker_items = [(entry, text) for kind, entry, text in entries if kind == "worker" and text is not None]
        if profile_items:
            entry, text = profile_items[0]
            for event in _gut_summary_events(_parse_gut_summary(text), str(entry.get("archived") or "log")):
                yield event, [], [], []
        for index, (entry, text) in enumerate(worker_items):
            name = str(entry.get("archived") or f"worker_{index:03d}.log")
            for event in _gut_summary_events(_parse_gut_summary(text), name):
                yield event, [], [], []


def _context_lines(plain: list[str], index: int) -> list[dict[str, Any]]:
    context: list[dict[str, Any]] = []
    for offset in (-2, -1, 1, 2):
        position = index + offset
        if not 0 <= position < len(plain):
            continue
        text = plain[position].strip()
        if not text:
            continue
        context.append({"line": position + 1, "text": text[:MAX_EXCERPT_CHARS]})
        if len(context) >= MAX_CONTEXT_LINES:
            break
    return context


def _extract_signatures(attempt_dir: Path, evidence: dict[str, Any]) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    signatures: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for event, before, around, plain in _iter_signature_events(attempt_dir, evidence):
        count = int(event.get("count", 1))
        if count <= 0:
            continue
        script = _extract_script(event, around, before)
        test = _extract_test(event, before)
        message = _normalize_signature_message(str(event.get("message") or ""))
        category = str(event.get("category") or "error")
        key = (category, script, test, message)
        info = signatures.setdefault(key, {"category": category, "script": script, "test": test,
                                             "message": message, "count": 0, "excerpts": []})
        info["count"] += count
        if len(info["excerpts"]) < MAX_SIGNATURE_EXCERPTS:
            line_number = int(event.get("line") or 0)
            index = max(0, min(len(plain), line_number - 1)) if plain else 0
            info["excerpts"].append({"log": str(event.get("log") or "log"),
                                     "line": line_number,
                                     "text": strip_ansi(str(event.get("message") or ""))[:MAX_EXCERPT_CHARS],
                                     "context": _context_lines(plain, index) if plain else []})
    return signatures


def _signature_entry(key: tuple[str, str, str, str], base_count: int, cur_count: int,
                     status: str, new_occ: int, resolved_occ: int,
                     excerpts: list[dict[str, Any]]) -> dict[str, Any]:
    category, script, test, message = key
    truncated = len(message) > MAX_DISPLAY_MESSAGE
    return {"category": category, "script": script, "test": test,
            "message": message[:MAX_DISPLAY_MESSAGE], "message_truncated": truncated,
            "message_sha256": _sha256(message.encode("utf-8")),
            "baseline": base_count, "current": cur_count, "status": status,
            "new_occurrences": new_occ, "resolved_occurrences": resolved_occ,
            "excerpts": excerpts[:MAX_SIGNATURE_EXCERPTS]}


def _compare_signatures(current: dict[tuple[str, str, str, str], dict[str, Any]],
                        baseline: dict[tuple[str, str, str, str], dict[str, Any]]) -> dict[str, Any]:
    keys = sorted(set(current) | set(baseline))
    entries: list[dict[str, Any]] = []
    counts = {"baseline": 0, "current": 0, "recurring": 0, "new": 0, "resolved": 0}
    signature_counts = {"recurring": 0, "new": 0, "resolved": 0}
    for key in keys:
        cur_info, base_info = current.get(key), baseline.get(key)
        cur_count = int(cur_info["count"]) if cur_info else 0
        base_count = int(base_info["count"]) if base_info else 0
        counts["current"] += cur_count
        counts["baseline"] += base_count
        recurring_occ = min(cur_count, base_count)
        new_occ = max(cur_count - base_count, 0)
        resolved_occ = max(base_count - cur_count, 0)
        counts["recurring"] += recurring_occ
        counts["new"] += new_occ
        counts["resolved"] += resolved_occ
        if base_count == 0:
            status = "new"
        elif cur_count == 0:
            status = "resolved"
        else:
            status = "recurring"
        signature_counts[status] += 1
        excerpts: list[dict[str, Any]] = []
        if cur_info:
            for item in cur_info["excerpts"][:2]:
                excerpts.append({"source": "current", **item})
        if base_info and len(excerpts) < MAX_SIGNATURE_EXCERPTS:
            for item in base_info["excerpts"][:MAX_SIGNATURE_EXCERPTS - len(excerpts)]:
                excerpts.append({"source": "baseline", **item})
        entries.append(_signature_entry(key, base_count, cur_count, status,
                                        new_occ, resolved_occ, excerpts))
    return {"compared": True, "counts": counts, "signature_counts": signature_counts,
            "signatures": entries}


def _current_only_diagnostics(current: dict[tuple[str, str, str, str], dict[str, Any]]) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    total = 0
    for key in sorted(current):
        info = current[key]
        count = int(info["count"])
        total += count
        excerpts = [{"source": "current", **item} for item in info["excerpts"][:MAX_SIGNATURE_EXCERPTS]]
        entries.append(_signature_entry(key, 0, count, "uncompared", 0, 0, excerpts))
    return {"compared": False,
            "counts": {"baseline": 0, "current": total, "recurring": 0, "new": 0, "resolved": 0},
            "signature_counts": {"recurring": 0, "new": 0, "resolved": 0},
            "signatures": entries}


def _validate_suites(analysis: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    summary = analysis.get("summary") or {}
    totals = analysis.get("totals")
    kind, parsed = summary.get("kind"), bool(summary.get("parsed"))
    kinds = spec.get("kinds")
    if kinds is not None and kind not in kinds:
        issues.append(f"suite mismatch: expected kind {kinds!r}, got {kind!r}")
    if spec.get("parsed") is not None and parsed != spec["parsed"]:
        issues.append(f"suite mismatch: expected parsed={spec['parsed']}, got {parsed}")
    elif spec.get("parsed") is None and kinds is not None and kind != "generic" and not parsed:
        issues.append(f"invalid coverage: suite {kind!r} has no parsed totals")
    expected_totals = spec.get("totals")
    if expected_totals is not None:
        if not isinstance(totals, dict):
            issues.append("invalid coverage: expected suite totals but none were parsed")
        else:
            for key, value in expected_totals.items():
                if totals.get(key) != value:
                    issues.append(f"suite mismatch: total {key} expected {value}, got {totals.get(key)!r}")
    if parsed and isinstance(totals, dict) and int(totals.get("tests", 0)) <= 0:
        issues.append("invalid coverage: parsed suite reports zero tests")
    return issues


def _validate_coverage(root: Path, evidence: dict[str, Any], analysis: dict[str, Any],
                       spec: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    scopes = evidence.get("scopes") if isinstance(evidence.get("scopes"), list) else []
    scope_records = [record for record in scopes if isinstance(record, dict)
                     and isinstance(record.get("path"), str)]
    entries: dict[str, str] = {}
    for record in scope_records:
        after = record.get("after")
        if isinstance(after, dict) and isinstance(after.get("entries"), dict):
            entries.update(after["entries"])
    for rel in spec.get("files", []):
        try:
            _rel, _path, kind = _resolve_scope(root, rel)
        except EvidenceError as exc:
            issues.append(f"invalid coverage: {rel} unavailable: {exc}")
            continue
        if kind != "file":
            issues.append(f"invalid coverage: {rel} is not a file")
            continue
        covering = [record["path"] for record in scope_records
                    if record["path"] == "." or rel == record["path"]
                    or rel.startswith(record["path"].rstrip("/") + "/")]
        if not covering:
            issues.append(f"invalid coverage: {rel} not covered by recorded scopes")
        elif rel not in entries:
            issues.append(f"invalid coverage: {rel} absent from scope fingerprint")
    totals = analysis.get("totals")
    summary = analysis.get("summary") or {}
    if spec.get("require_parsed") and not summary.get("parsed"):
        issues.append("invalid coverage: parsed suite totals required")
    numeric = [key for key in ("min_tests", "max_tests", "min_scripts") if key in spec]
    if numeric:
        if not isinstance(totals, dict):
            issues.append("invalid coverage: suite totals unavailable for thresholds")
        else:
            if "min_tests" in spec:
                tests = totals.get("tests")
                if not isinstance(tests, int) or tests < spec["min_tests"]:
                    issues.append(f"invalid coverage: tests {tests!r} below minimum {spec['min_tests']}")
            if "max_tests" in spec:
                tests = totals.get("tests")
                if not isinstance(tests, int) or tests > spec["max_tests"]:
                    issues.append(f"invalid coverage: tests {tests!r} above maximum {spec['max_tests']}")
            if "min_scripts" in spec:
                scripts = totals.get("scripts")
                if not isinstance(scripts, int) or scripts < spec["min_scripts"]:
                    issues.append(f"invalid coverage: scripts {scripts!r} below minimum {spec['min_scripts']}")
    return issues


def _validate_scope_plan(evidence: dict[str, Any], expected: list[str] | None) -> list[str]:
    if expected is None:
        return []
    if "scopes" not in evidence:
        return ["scope mismatch: evidence missing scope metadata"]
    raw_scopes = evidence.get("scopes")
    if not isinstance(raw_scopes, list):
        return ["scope mismatch: invalid scope metadata"]
    recorded: list[str] = []
    for record in raw_scopes:
        if isinstance(record, dict) and isinstance(record.get("path"), str):
            recorded.append(record["path"])
    issues: list[str] = []
    expected_set, recorded_set = set(expected), set(recorded)
    for rel in expected:
        if rel not in recorded_set:
            issues.append(f"scope mismatch: expected scope not recorded: {rel}")
    for rel in sorted(recorded_set - expected_set):
        issues.append(f"scope mismatch: unexpected recorded scope: {rel}")
    return issues


def _validate_env_plan(evidence: dict[str, Any], expected: dict[str, Any] | None) -> list[str]:
    if expected is None:
        return []
    if "env" not in evidence:
        return ["env mismatch: evidence missing env metadata"]
    raw_env = evidence.get("env")
    if not isinstance(raw_env, list):
        return ["env mismatch: invalid env metadata"]
    recorded: dict[str, dict[str, Any]] = {}
    for item in raw_env:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            recorded[item["name"]] = item
    issues: list[str] = []
    for name, expected_value in expected.items():
        record = recorded.get(name)
        if record is None:
            issues.append(f"env mismatch: expected env not recorded: {name}")
            continue
        if expected_value is _UNSET:
            if record.get("present") is not True:
                issues.append(f"env mismatch: {name} is not present")
            continue
        if expected_value is None:
            if record.get("present") is not False:
                issues.append(f"env mismatch: {name} expected unset, got {record.get('value')!r}")
        elif record.get("present") is not True or record.get("value") != expected_value:
            issues.append(f"env mismatch: {name} expected {expected_value!r}, got "
                          f"present={record.get('present')!r} value={record.get('value')!r}")
    for name in sorted(set(recorded) - set(expected)):
        issues.append(f"env mismatch: unexpected recorded env: {name}")
    return issues


def _compare_baseline(current_evidence: dict[str, Any], current_analysis: dict[str, Any],
                      baseline_evidence: dict[str, Any], baseline_analysis: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if current_evidence.get("profile") != baseline_evidence.get("profile"):
        issues.append(f"profile differs: {baseline_evidence.get('profile')!r} != {current_evidence.get('profile')!r}")
    csum, bsum = current_analysis.get("summary") or {}, baseline_analysis.get("summary") or {}
    if csum.get("kind") != bsum.get("kind"):
        issues.append(f"suite kind differs: {bsum.get('kind')!r} != {csum.get('kind')!r}")
    if bool(csum.get("parsed")) != bool(bsum.get("parsed")):
        issues.append(f"parsed state differs: {bool(bsum.get('parsed'))} != {bool(csum.get('parsed'))}")
    if current_evidence.get("command") != baseline_evidence.get("command"):
        issues.append("command differs")
    if current_evidence.get("regression") != baseline_evidence.get("regression"):
        issues.append("regression specification differs")
    if ("scopes" in current_evidence) != ("scopes" in baseline_evidence):
        issues.append("scope metadata presence differs")
    c_scopes, b_scopes = current_evidence.get("scopes"), baseline_evidence.get("scopes")
    if isinstance(c_scopes, list) and isinstance(b_scopes, list):
        cpaths = sorted(r["path"] for r in c_scopes if isinstance(r, dict) and isinstance(r.get("path"), str))
        bpaths = sorted(r["path"] for r in b_scopes if isinstance(r, dict) and isinstance(r.get("path"), str))
        if cpaths != bpaths:
            issues.append(f"scope paths differ: {bpaths!r} != {cpaths!r}")
    elif "scopes" in current_evidence and "scopes" in baseline_evidence:
        issues.append("scope metadata types differ")
    if ("env" in current_evidence) != ("env" in baseline_evidence):
        issues.append("env metadata presence differs")
    if isinstance(current_evidence.get("env"), list) and isinstance(baseline_evidence.get("env"), list):
        def env_map(records: list[Any]) -> dict[str, Any]:
            return {item.get("name"): (item.get("present"), item.get("value"))
                    for item in records if isinstance(item, dict) and isinstance(item.get("name"), str)}
        if env_map(current_evidence["env"]) != env_map(baseline_evidence["env"]):
            issues.append("env values differ")
    elif "env" in current_evidence and "env" in baseline_evidence:
        issues.append("env metadata types differ")
    return issues


def _latest_attempt(root: Path, task: str, label: str) -> tuple[str, Path] | None:
    label_dir = _walk_dir(root, ("tmp", "pi", task, label), create=False)
    numbers = _attempt_numbers(label_dir)
    if not numbers:
        return None
    name = f"{max(numbers):04d}"
    return name, _walk_dir(root, ("tmp", "pi", task, label, name), create=False)


def _batch_check(root: Path, check: dict[str, Any], *, since_ns: int | None = None) -> dict[str, Any]:
    task, label = check["task"], check["label"]
    payload: dict[str, Any] = {
        "task": task, "label": label, "attempt": None, "evidence": None,
        "status": "fail", "verdict": None, "exit": None, "command": None,
        "summary": None, "totals": None, "argv_match": False,
        "suites": {"status": "unchecked"}, "coverage": {"status": "unchecked"},
        "scopes": {"status": "unchecked", "expected": check["scopes"], "recorded": []},
        "env": {"status": "unchecked"}, "baseline": None,
        "diagnostics": {"compared": False,
                        "counts": {"baseline": 0, "current": 0, "recurring": 0, "new": 0, "resolved": 0},
                        "signature_counts": {"recurring": 0, "new": 0, "resolved": 0}, "signatures": []},
        "issues": [],
    }
    fail_issues: list[str] = []
    review_issues: list[str] = []
    try:
        latest = _latest_attempt(root, task, label)
    except EvidenceError as exc:
        payload["issues"].append(f"evidence unavailable: {exc}")
        return payload
    if latest is None:
        payload["issues"].append("no attempts")
        return payload
    attempt_name, attempt_dir = latest
    payload["attempt"] = attempt_name
    payload["evidence"] = f"tmp/pi/{task}/{label}/{attempt_name}/evidence.json"
    try:
        result = _inspect_attempt(root, task, label, attempt_name, attempt_dir, check_current_scopes=True)
    except EvidenceError as exc:
        payload["issues"].append(str(exc))
        return payload
    evidence, analysis = result["evidence"], result["analysis"]
    if evidence.get("regression") != check["regression"]:
        fail_issues.append("regression specification mismatch")
    if since_ns is not None:
        started = evidence.get("started_ns")
        if type(started) is not int or started < since_ns:
            fail_issues.append("missing start time or evidence predates this worker attempt")
        payload["sha256"] = result["sha256"]
    payload["verdict"] = result["verdict"]
    payload["exit"] = result["exit"]
    payload["command"] = evidence.get("command")
    payload["summary"] = analysis.get("summary")
    payload["totals"] = analysis.get("totals")
    issues: list[str] = list(analysis.get("problems", []))
    for problem in result["extra_problems"]:
        if problem not in issues:
            issues.append(problem)
    if result["verdict"] == "fail":
        fail_issues.extend(issues or ["verification failed"])
    elif result["verdict"] == "review":
        review_issues.append("diagnostics require review")
    if evidence.get("command") != check["argv"]:
        fail_issues.append(f"argv mismatch: expected {json.dumps(check['argv'])[:300]} "
                          f"got {json.dumps(evidence.get('command'))[:300]}")
    else:
        payload["argv_match"] = True

    suite_issues = _validate_suites(analysis, check["suites"]) if check["suites"] is not None else []
    if check["suites"] is not None:
        payload["suites"] = {"status": "invalid" if suite_issues else "ok"}
    fail_issues.extend(suite_issues)

    coverage_issues = (_validate_coverage(root, evidence, analysis, check["coverage"])
                       if check["coverage"] is not None else [])
    if check["coverage"] is not None:
        payload["coverage"] = {"status": "invalid" if coverage_issues else "ok",
                              "spec": check["coverage"]}
    fail_issues.extend(coverage_issues)

    scope_plan_issues = _validate_scope_plan(evidence, check["scopes"])
    recorded_scopes = [r.get("path") for r in evidence.get("scopes", [])
                       if isinstance(r, dict) and isinstance(r.get("path"), str)] if isinstance(evidence.get("scopes"), list) else []
    scope_current = list(result.get("scope_issues", []))
    if scope_current:
        scope_status = "stale"
    elif scope_plan_issues:
        scope_status = "mismatch"
    elif recorded_scopes:
        scope_status = "fresh"
    elif check["scopes"] is not None:
        scope_status = "none"
    else:
        scope_status = "unchecked"
    payload["scopes"] = {"status": scope_status, "expected": check["scopes"],
                         "recorded": recorded_scopes, "current_issues": scope_current}
    fail_issues.extend(scope_plan_issues)

    env_issues = _validate_env_plan(evidence, check["env"])
    if check["env"] is not None:
        payload["env"] = {"status": "mismatch" if env_issues else "ok",
                          "expected": {k: ("<any>" if v is _UNSET else v)
                                       for k, v in check["env"].items()},
                          "recorded_present": {item.get("name"): item.get("present")
                                               for item in evidence.get("env", [])
                                               if isinstance(item, dict) and isinstance(item.get("name"), str)}
                          if isinstance(evidence.get("env"), list) else {},
                          "recorded": {item.get("name"): item.get("value")
                                       for item in evidence.get("env", [])
                                       if isinstance(item, dict) and isinstance(item.get("name"), str)}
                          if isinstance(evidence.get("env"), list) else {}}
    fail_issues.extend(env_issues)

    current_sigs = _extract_signatures(attempt_dir, evidence)
    baseline_sigs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    if check["baseline"] is not None:
        target = check["baseline"]
        btask, blabel, battempt = target["task"], target["label"], target["attempt"]
        bpath_rel = f"tmp/pi/{btask}/{blabel}/{battempt}/evidence.json"
        bpayload: dict[str, Any] = {"task": btask, "label": blabel, "attempt": battempt,
                                    "evidence": bpath_rel, "verdict": None, "comparable": True, "issues": []}
        payload["baseline"] = bpayload
        if (btask, blabel, battempt) == (task, label, attempt_name):
            bpayload["comparable"] = False
            bpayload["issues"].append("baseline equals current attempt")
            fail_issues.append("baseline equals current attempt")
        else:
            try:
                bdir = _walk_dir(root, ("tmp", "pi", btask, blabel, battempt), create=False)
                bresult = _inspect_attempt(root, btask, blabel, battempt, bdir, check_current_scopes=False)
            except EvidenceError as exc:
                bpayload["comparable"] = False
                bpayload["issues"].append(f"unavailable: {exc}")
                fail_issues.append(f"baseline unavailable: {exc}")
            else:
                be, ba = bresult["evidence"], bresult["analysis"]
                if since_ns is not None:
                    bpayload["sha256"] = bresult["sha256"]
                bpayload["verdict"] = bresult["verdict"]
                if bresult["extra_problems"]:
                    bpayload["comparable"] = False
                    for problem in bresult["extra_problems"]:
                        bpayload["issues"].append(problem)
                        fail_issues.append(f"baseline invalid: {problem}")
                if bresult["verdict"] == "fail":
                    bpayload["comparable"] = False
                    bpayload["verdict"] = "fail"
                    reasons = [*bresult["analysis"].get("problems", []), *bresult["extra_problems"]]
                    detail = f": {'; '.join(reasons)[:240]}" if reasons else ""
                    message = f"baseline failed verification{detail}"
                    bpayload["issues"].append(message)
                    fail_issues.append(message)
                comparability = _compare_baseline(evidence, analysis, be, ba)
                if comparability:
                    bpayload["comparable"] = False
                    for problem in comparability:
                        bpayload["issues"].append(problem)
                        fail_issues.append(f"baseline not comparable: {problem}")
                baseline_sigs = _extract_signatures(bdir, be)
        diagnostics = _compare_signatures(current_sigs, baseline_sigs)
    else:
        diagnostics = _current_only_diagnostics(current_sigs)
    payload["diagnostics"] = diagnostics
    dcounts = diagnostics["counts"]
    if diagnostics.get("compared", True) and (dcounts["new"] > 0 or dcounts["resolved"] > 0):
        message = (f"diagnostic difference: recurring={dcounts['recurring']} "
                   f"new={dcounts['new']} resolved={dcounts['resolved']}")
        fail_issues.append(message) if dcounts["new"] > 0 else review_issues.append(message)
    if fail_issues:
        payload["status"] = "fail"
    elif review_issues or result["verdict"] == "review":
        payload["status"] = "review"
    else:
        payload["status"] = "pass"
    all_issues: list[str] = []
    for issue in [*issues, *fail_issues, *review_issues]:
        if issue not in all_issues:
            all_issues.append(issue)
    payload["issues"] = all_issues
    return payload


def _short_value(value: Any, limit: int = 120) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[: limit - 3] + "..."


def format_regression(pair: dict[str, Any]) -> str:
    def count(side: str) -> str:
        totals = pair.get(side) or {}
        return f"{totals.get('failing_tests', '?')}/{totals.get('tests', '?')} failed"
    return (f"{pair['test']} base={pair['base']} red exit={pair['red_exit']} "
            f"({count('red')}), green ({count('green')})")


def _batch_markdown(result: dict[str, Any]) -> str:
    lines = ["# Evidence batch report", "", f"Plan: `{result['plan']}`",
             f"Status: **{result['status'].upper()}**", "",
             f"Checks: {result['totals']['checks']} total, {result['totals']['pass']} pass, "
             f"{result['totals']['review']} review, {result['totals']['fail']} fail", "",
             "## Summary", "",
             "| Check | Status | Exit | Suite | Coverage | Scopes | Env | Diagnostics (base/current recur/new/resolved) |",
             "|---|---|---|---|---|---|---|---|"]
    for check in result["checks"]:
        counts = check["diagnostics"]["counts"]
        dtext = (f"{counts['baseline']}/{counts['current']} "
                 f"{counts['recurring']}/{counts['new']}/{counts['resolved']}")
        suite = (check.get("summary") or {}).get("kind") or "-"
        if not (check.get("summary") or {}).get("parsed"):
            suite += " (unparsed)"
        lines.append(f"| {check['task']}/{check['label']}/{check.get('attempt') or '-'} | "
                     f"{check['status'].upper()} | {check.get('exit')} | {suite} | "
                     f"{check['coverage']['status']} | {check['scopes']['status']} | "
                     f"{check['env']['status']} | {dtext} |")
    lines.extend(["", "## Details"])
    for check in result["checks"]:
        title = f"{check['task']}/{check['label']}/{check.get('attempt') or '-'}"
        lines.extend(["", f"### {title} — {check['status'].upper()}", "",
                      f"- Evidence: `{check.get('evidence') or '-'}`",
                      f"- Verdict: {check.get('verdict') or '-'}, exit: {check.get('exit')}",
                      f"- Command: `{_short_value(check.get('command'), 240)}` (argv match: {check['argv_match']})"])
        if check.get("summary"):
            lines.append(f"- Suite: `{check['summary'].get('kind')}` parsed={check['summary'].get('parsed')}")
            if check["summary"].get("regression"):
                lines.append("- Regression: " + format_regression(check["summary"]["regression"]))
        if isinstance(check.get("totals"), dict):
            lines.append("- Totals: " + ", ".join(f"{k}={v}" for k, v in check["totals"].items()))
        baseline = check.get("baseline")
        if baseline:
            lines.append(f"- Baseline: `{baseline['task']}/{baseline['label']}/{baseline['attempt']}` "
                         f"comparable={baseline['comparable']} verdict={baseline.get('verdict')}")
        else:
            lines.append("- Baseline: none (explicit)")
        lines.append(f"- Scopes: {check['scopes']['status']} recorded={check['scopes'].get('recorded')}")
        lines.append(f"- Coverage: {check['coverage']['status']}; Env: {check['env']['status']}")
        if check["issues"]:
            lines.extend(["", "Issues:"])
            for issue in check["issues"]:
                lines.append(f"- {_short_value(issue, 300)}")
        signatures = check["diagnostics"].get("signatures", [])
        if signatures:
            lines.extend(["", "Diagnostics:", "",
                          "| Status | Baseline | Current | Category | Script | Test | Message |",
                          "|---|---|---|---|---|---|---|"])
            shown = 0
            for sig in signatures:
                if shown >= 50:
                    lines.append(f"| ... | | | | | | +{len(signatures) - shown} more signatures |")
                    break
                lines.append(f"| {sig['status']} | {sig['baseline']} | {sig['current']} | {sig['category']} | "
                             f"{sig['script'] or '-'} | {sig['test'] or '-'} | "
                             f"{_short_value(sig['message'], 160).replace('|', '\\|')} |")
                shown += 1
            excerpt_lines: list[str] = []
            for sig in signatures:
                for excerpt in sig.get("excerpts", []):
                    if len(excerpt_lines) >= 20:
                        break
                    excerpt_lines.append(f"- {sig['status']} {sig['category']} "
                                         f"`{excerpt.get('log')}:{excerpt.get('line')}` "
                                         f"({excerpt.get('source')}): `{_short_value(excerpt.get('text'), 200)}`")
                    for item in excerpt.get("context", []):
                        if len(excerpt_lines) >= 20:
                            break
                        excerpt_lines.append(f"  context line {item.get('line')}: "
                                             f"`{_short_value(item.get('text'), 200)}`")
                if len(excerpt_lines) >= 20:
                    break
            if excerpt_lines:
                lines.extend(["", "Bounded excerpts:", *excerpt_lines])
    lines.append("")
    return "\n".join(lines)


def _prepare_markdown_path(root: Path, raw: str, plan_resolved: Path) -> Path:
    text = raw.strip()
    if not text:
        raise EvidenceError("empty markdown path")
    candidate = Path(text)
    candidate = candidate if candidate.is_absolute() else root / candidate
    if candidate.is_symlink():
        raise EvidenceError(f"markdown path uses symlink: {raw}")
    if ".." in candidate.parts:
        raise EvidenceError(f"markdown path escapes cwd: {raw}")
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise EvidenceError(f"invalid markdown path: {raw}") from exc
    if not resolved.is_relative_to(root):
        raise EvidenceError(f"markdown path escapes cwd: {raw}")
    if resolved == plan_resolved:
        raise EvidenceError(f"refusing to overwrite plan file with markdown report: {raw}")
    rel = resolved.relative_to(root)
    if rel.parts[:2] == ("tmp", "pi"):
        if len(rel.parts) >= 5 or (len(rel.parts) == 4 and rel.parts[2] != "reports"):
            raise EvidenceError(f"markdown path may not be inside evidence task/label dirs: {raw}")
    if candidate.is_symlink() or os.path.lexists(candidate) or os.path.lexists(resolved):
        raise EvidenceError(f"refusing to overwrite existing markdown path: {raw}")
    return resolved


def _write_markdown_exclusive(path: Path, content: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise EvidenceError(f"refusing to overwrite existing markdown path: {path}") from exc
    except OSError as exc:
        raise EvidenceError(f"cannot write markdown report {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        try:
            path.unlink()
        except OSError:
            pass
        raise EvidenceError(f"cannot write markdown report {path}: {exc}") from exc


def _write_unique_markdown(root: Path, plan_stem: str, content: str) -> Path:
    reports = _walk_dir(root, ("tmp", "pi", "reports"), create=True)
    try:
        os.chmod(reports, 0o700)
    except OSError:
        pass
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", plan_stem).strip("._") or "batch"
    stem = stem[:40]
    for _ in range(20):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        candidate = reports / f"{stem}-{stamp}-{secrets.token_hex(4)}.md"
        if os.path.lexists(candidate):
            continue
        try:
            _write_markdown_exclusive(candidate, content)
        except EvidenceError as exc:
            if "refusing to overwrite" in str(exc):
                continue
            raise
        return candidate
    raise EvidenceError("cannot allocate unique markdown report path")


def print_batch_summary(stream: TextIO, result: dict[str, Any]) -> None:
    print(f"plan: {result['plan']}", file=stream)
    totals = result["totals"]
    print(f"checks: {totals['checks']} total, {totals['pass']} pass, {totals['review']} review, "
          f"{totals['fail']} fail", file=stream)
    print(f"status: {result['status'].upper()}", file=stream)
    for check in result["checks"]:
        counts = check["diagnostics"]["counts"]
        suite = (check.get("summary") or {}).get("kind") or "-"
        print(f"{check['status'].upper()} {check['task']}/{check['label']}/{check.get('attempt') or '-'} "
              f"exit={check.get('exit')} suite={suite} "
              f"scopes={check['scopes']['status']} coverage={check['coverage']['status']} "
              f"env={check['env']['status']} diagnostics="
              f"base={counts['baseline']}/current={counts['current']}/"
              f"recurring={counts['recurring']}/new={counts['new']}/resolved={counts['resolved']}", file=stream)
        if check.get("evidence"):
            print(f"  evidence: {check['evidence']}", file=stream)
        if (check.get("summary") or {}).get("regression"):
            print("  regression: " + format_regression(check["summary"]["regression"]), file=stream)
        if check.get("baseline"):
            baseline = check["baseline"]
            print(f"  baseline: {baseline['task']}/{baseline['label']}/{baseline['attempt']} "
                  f"comparable={baseline['comparable']} verdict={baseline.get('verdict')}", file=stream)
        for issue in check["issues"]:
            print(f"  issue: {_short_value(issue, 240)}", file=stream)
        new_signatures = [sig for sig in check["diagnostics"]["signatures"]
                          if sig["status"] != "recurring"]
        for sig in new_signatures[:5]:
            print(f"  {sig['status']} diagnostic: {sig['category']} "
                  f"{sig['script'] or '-'} {sig['test'] or '-'}: "
                  f"{_short_value(sig['message'], 120)} (base={sig['baseline']} current={sig['current']})", file=stream)
        if len(new_signatures) > 5:
            print(f"  ... (+{len(new_signatures) - 5} more non-recurring signatures)", file=stream)


def run_batch(root: Path, plan_path: str, *, as_json: bool = False, markdown_path: str | None = None,
              out: TextIO = sys.stdout) -> int:
    root = root.resolve(strict=True)
    resolved = _resolve_inside(root, plan_path, kind="plan", must_exist=True)
    explicit_target = (_prepare_markdown_path(root, markdown_path, resolved)
                       if markdown_path is not None else None)
    try:
        raw = json.loads(_read_regular(resolved).decode("utf-8"))
    except (EvidenceError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"invalid plan: {exc}") from exc
    result = evaluate_batch(root, raw, plan_path, explicit_target=explicit_target)
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=False), file=out)
    else:
        print_batch_summary(out, result)
        print(f"markdown: {result['markdown']}", file=out)
    return {"fail": 1, "review": 2, "pass": 0}[result["status"]]


def evaluate_batch(root: Path, raw: dict[str, Any], plan_path: str, *,
                   explicit_target: Path | None = None, save: bool = True,
                   since: dict[str, int] | None = None) -> dict[str, Any]:
    """Verify a batch offline. Task callers hold a state lock, so never wait on a check."""
    checks = expand_batch_checks(raw)
    with _checkout_lock(root, blocking=since is None):
        results = [_batch_check(root, check, since_ns=since[check["task"]] if since is not None else None)
                   for check in checks]
        statuses = [item["status"] for item in results]
        overall = "fail" if "fail" in statuses else ("review" if "review" in statuses else "pass")
        result = {"schema": 1, "plan": plan_path,
                  "root": ".", "status": overall,
                  "totals": {"checks": len(results),
                             "pass": statuses.count("pass"),
                             "review": statuses.count("review"),
                             "fail": statuses.count("fail")},
                  "checks": results}
        if not save:
            return result
        markdown = _batch_markdown(result)
        if explicit_target is not None:
            _write_markdown_exclusive(explicit_target, markdown)
            target = explicit_target
        else:
            target = _write_unique_markdown(root, Path(plan_path).stem, markdown)
        result["markdown"] = target.relative_to(root).as_posix()
    return result


def _flag(extra: list[str], condition: bool, message: str) -> None:
    if condition:
        extra.append(message)


def _inspect_attempt(root: Path, task: str, label: str, attempt_name: str, attempt_dir: Path,
                     *, check_current_scopes: bool = True) -> dict[str, Any]:
    try:
        raw = _read_regular(attempt_dir / "evidence.json")
        evidence = json.loads(raw.decode("utf-8"))
        if not isinstance(evidence, dict):
            raise EvidenceError("evidence.json must contain a JSON object")
    except (EvidenceError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceError(f"unreadable evidence.json: {exc}") from exc

    extra: list[str] = []
    _flag(extra, evidence.get("task") != task or evidence.get("label") != label,
          "evidence task/label does not match path")
    _flag(extra, evidence.get("attempt") != attempt_name, "evidence attempt does not match path")
    exit_value = evidence.get("exit")
    exit_code = exit_value if isinstance(exit_value, int) and not isinstance(exit_value, bool) else None
    _flag(extra, exit_code is None, "evidence exit is not an integer")
    command = evidence.get("command")
    _flag(extra, not isinstance(command, list) or not command or any(not isinstance(x, str) for x in command),
          "evidence command is invalid")
    _flag(extra, evidence.get("profile") not in (None, *PROFILES), "evidence profile is invalid")
    requires = evidence.get("requires")
    _flag(extra, not isinstance(requires, list) or any(not isinstance(x, str) for x in requires),
          "evidence requires is invalid")

    manifest = evidence.get("manifest")
    valid_manifest: dict[str, str] = {}
    if not isinstance(manifest, dict):
        extra.append("evidence manifest is missing or invalid")
        manifest = {}
    else:
        for name, digest in manifest.items():
            if not isinstance(name, str) or not ARCHIVE_RE.fullmatch(name):
                extra.append(f"unsafe archived filename in manifest: {name!r}")
                continue
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                extra.append(f"invalid sha256 in manifest for {name}")
                continue
            try:
                actual = _sha256(_read_regular(attempt_dir / name))
            except EvidenceError:
                extra.append(f"missing archived file: {name}")
                continue
            _flag(extra, actual != digest, f"sha256 mismatch: {name}")
            valid_manifest[name] = digest
        _flag(extra, "command.log" not in manifest, "manifest missing command.log")
        try:
            on_disk = {entry.name for entry in attempt_dir.iterdir()}
        except OSError as exc:
            on_disk = set()
            extra.append(f"cannot list attempt directory: {exc}")
        for name in sorted(on_disk - {"evidence.json", *manifest.keys()}):
            extra.append(f"unexpected file in attempt: {name}")

    logs = evidence.get("logs")
    expected_archived: set[str] = set()
    if not isinstance(logs, list):
        extra.append("evidence logs is missing or invalid")
    else:
        worker_index = {"": 0, "red_": 0}
        for index, entry in enumerate(logs):
            if not isinstance(entry, dict):
                extra.append(f"log entry {index} is invalid")
                continue
            kind = entry.get("kind")
            prefix = "red_" if isinstance(kind, str) and kind.startswith("red_") else ""
            if prefix:
                kind = kind.removeprefix(prefix)
                _flag(extra, "regression" not in evidence or kind == "explicit", "unexpected red log")
            _flag(extra, kind not in ("command", "explicit", "profile", "worker"), f"log entry {index} has invalid kind")
            archived = entry.get("archived")
            if archived is not None:
                if not isinstance(archived, str) or not ARCHIVE_RE.fullmatch(archived):
                    extra.append(f"log entry {index} has invalid archived name")
                    continue
                _flag(extra, archived in expected_archived, f"duplicate archived log entry: {archived}")
                expected_archived.add(archived)
                _flag(extra, archived not in manifest, f"manifest missing archived log entry: {archived}")
                _flag(extra, entry.get("sha256") != valid_manifest.get(archived),
                      f"log entry {index} sha256 does not match manifest")
                if kind == "worker" and archived != f"{prefix}worker_{worker_index[prefix]:03d}.log":
                    extra.append(f"worker log {worker_index[prefix]} archived filename mismatch")
                elif kind == "command" and archived != prefix + "command.log":
                    extra.append("command log must be command.log")
                elif kind in ("explicit", "profile") and not archived.startswith(prefix + "log_"):
                    extra.append(f"log entry {index} archived filename mismatch")
            elif kind == "command":
                extra.append("command output log entry is missing archived file")
            if kind == "worker":
                worker_index[prefix] += 1
        _flag(extra, set(manifest.keys()) != expected_archived, "manifest entries do not match archived log entries")

    analysis = _analyze(attempt_dir, evidence)
    if analysis["summary"].get("regression") and not analysis["problems"]:
        try:
            old = _old_sources(root, evidence["regression"])
            if evidence["red_sources"] != {path: _sha256(data) for path, data in old.items()}:
                extra.append("regression source hashes differ from pinned Git base")
        except (OSError, EvidenceError) as exc:
            extra.append(f"cannot verify regression base: {exc}")
    for key in ("totals", "worker_totals", "diagnostics", "problems", "verdict", "summary"):
        if evidence.get(key) != analysis[key]:
            extra.append(f"evidence {key} mismatch archived logs")
    scope_issues = _check_scopes_current(root, evidence) if check_current_scopes else []
    for issue in scope_issues:
        if issue not in extra:
            extra.append(issue)
    verdict = "fail" if extra else analysis["verdict"]
    return {"evidence": evidence, "analysis": analysis, "sha256": _sha256(raw), "extra_problems": extra,
            "scope_issues": scope_issues, "verdict": verdict, "exit": exit_code,
            "attempt": attempt_name, "attempt_dir": attempt_dir}


def _verify_one(root: Path, task: str, label: str, out: TextIO) -> int:
    label_dir = _walk_dir(root, ("tmp", "pi", task, label), create=False)
    numbers = _attempt_numbers(label_dir)
    if not numbers:
        print(f"{task}/{label}: FAIL", file=out)
        print("  problem: no attempts", file=out)
        return 1
    attempt_name = f"{max(numbers):04d}"
    attempt_dir = _walk_dir(root, ("tmp", "pi", task, label, attempt_name), create=False)
    try:
        result = _inspect_attempt(root, task, label, attempt_name, attempt_dir)
    except EvidenceError as exc:
        print(f"{task}/{label}/{attempt_name}: FAIL", file=out)
        print(f"  problem: {exc}", file=out)
        return 1
    _print_report(out, task=task, label=label, attempt=attempt_name, verdict=result["verdict"],
                  exit_code=result["exit"], analysis=result["analysis"],
                  extra_problems=result["extra_problems"])
    return 1 if result["verdict"] == "fail" else (2 if result["verdict"] == "review" else 0)


def verify_task(root: Path, task: str, labels: list[str], *, out: TextIO = sys.stdout) -> int:
    root = root.resolve(strict=True)
    _validate_name(task, "task")
    for label in labels:
        _validate_name(label, "label")
    with _checkout_lock(root):
        if not labels:
            task_dir = _walk_dir(root, ("tmp", "pi", task), create=False)
            entries = list(task_dir.iterdir())
            if any(entry.is_symlink() for entry in entries):
                raise EvidenceError(f"symlink label directory not allowed: {task_dir}")
            labels = sorted(entry.name for entry in entries if entry.is_dir())
            if not labels:
                print(f"{task}: FAIL", file=out)
                print("  problem: no labels found", file=out)
                return 1
            for label in labels:
                _validate_name(label, "label")
        worst = 0
        for label in labels:
            try:
                code = _verify_one(root, task, label, out)
            except EvidenceError as exc:
                print(f"{task}/{label}: FAIL", file=out)
                print(f"  problem: {exc}", file=out)
                code = 1
            worst = 1 if code == 1 else (2 if code == 2 and worst == 0 else worst)
        return worst


def main(argv: list[str] | None = None, *, out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print("usage:\n  pi_evidence.py run TASK LABEL [--profile P] [--log PATH]... "
              "[--require TEXT]... [--scope PATH]... [--env NAME]... "
              "[--regression COMMIT --implementation FILE ... --test NAME --failure TEXT] -- COMMAND [ARG...]\n"
              "  pi_evidence.py verify TASK [LABEL ...]\n"
              "  pi_evidence.py batch PLAN.json [--json] [--markdown PATH]",
              file=out if args else err)
        return 0 if args else 1
    root = Path.cwd().resolve(strict=True)
    if args[0] == "run":
        if len(args) < 5:
            print("error: usage: run TASK LABEL [options] -- COMMAND [ARG...]", file=err)
            return 1
        task, label, index = args[1], args[2], 3
        profile, logs, requires, scopes, envs = None, [], [], [], []
        pair_options = {"--regression": "base", "--test": "test", "--failure": "failure"}
        pair: dict[str, Any] = {}
        option_names = ("--profile", "--log", "--require", "--scope", "--env", "--implementation", *pair_options)
        while index < len(args) and args[index] != "--":
            token = args[index]
            if token in option_names:
                if index + 1 >= len(args):
                    print(f"error: missing value for {token}", file=err)
                    return 1
                option, value, index = token, args[index + 1], index + 2
            elif "=" in token and token.split("=", 1)[0] in option_names:
                option, value = token.split("=", 1)
                index += 1
            else:
                print(f"error: unknown option: {token}", file=err)
                return 1
            if option == "--profile":
                profile = value
            elif option == "--implementation":
                pair.setdefault("implementation", []).append(value)
            elif option in pair_options:
                if pair_options[option] in pair:
                    print(f"error: duplicate {option}", file=err)
                    return 1
                pair[pair_options[option]] = value
            elif option == "--log":
                logs.append(value)
            elif option == "--scope":
                if not value:
                    print("error: --scope value must not be empty", file=err)
                    return 1
                scopes.append(value)
            elif option == "--env":
                if not value or not ENV_RE.fullmatch(value):
                    print(f"error: invalid env name: {value!r}", file=err)
                    return 1
                envs.append(value)
            elif not value:
                print("error: --require value must not be empty", file=err)
                return 1
            else:
                requires.append(value)
        if index >= len(args) or args[index] != "--":
            print("error: missing -- before command", file=err)
            return 1
        command = args[index + 1 :]
        if not command:
            print("error: missing command after --", file=err)
            return 1
        if profile is not None and profile not in PROFILES:
            print(f"error: invalid profile: {profile}", file=err)
            return 1
        try:
            if pair:
                pair["runner"] = profile or "unittest"
            return run_command(root, task, label, logs, profile, requires, command,
                               scopes=scopes, env_names=envs, regression=pair or None, out=out)
        except EvidenceError as exc:
            print(f"error: {exc}", file=err)
            return 1
    if args[0] == "verify":
        if len(args) < 2:
            print("error: usage: verify TASK [LABEL ...]", file=err)
            return 1
        try:
            return verify_task(root, args[1], args[2:], out=out)
        except EvidenceError as exc:
            print(f"error: {exc}", file=err)
            return 1
    if args[0] == "batch":
        plan_path, as_json, markdown_path = None, False, None
        index = 1
        while index < len(args):
            token = args[index]
            if token == "--json":
                as_json, index = True, index + 1
            elif token == "--markdown":
                if index + 1 >= len(args):
                    print("error: missing value for --markdown", file=err)
                    return 1
                markdown_path, index = args[index + 1], index + 2
            elif token.startswith("--markdown="):
                markdown_path, index = token.split("=", 1)[1], index + 1
            elif token.startswith("-"):
                print(f"error: unknown option: {token}", file=err)
                return 1
            elif plan_path is None:
                plan_path, index = token, index + 1
            else:
                print(f"error: unexpected argument: {token}", file=err)
                return 1
        if plan_path is None:
            print("error: usage: batch PLAN.json [--json] [--markdown PATH]", file=err)
            return 1
        if markdown_path is not None and not markdown_path.strip():
            print("error: --markdown path must not be empty", file=err)
            return 1
        try:
            return run_batch(root, plan_path, as_json=as_json, markdown_path=markdown_path, out=out)
        except EvidenceError as exc:
            print(f"error: {exc}", file=err)
            return 1
    print(f"error: unknown command: {args[0]}", file=err)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
