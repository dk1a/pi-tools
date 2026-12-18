#!/usr/bin/env python3
"""Coordinate detached parallel Pi workers with persistent task state.

Usage:
  pi_task.py start NAME --plan FILE
  pi_task.py status NAME
  pi_task.py wait NAME
  pi_task.py verify NAME
  pi_task.py decide NAME WORKER accepted|changes_requested --reason TEXT
  pi_task.py report NAME
  pi_task.py followup NAME WORKER --brief FILE
  pi_task.py resume NAME
  pi_task.py phase NAME PHASE
  pi_task.py finish NAME
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PHASES = ("dispatch", "supervision", "acceptance", "integration", "takeover")
KINDS = ("start", "retry", "followup")
MODEL = "opencode-go/deepseek-v4.1-flash"
GUIDE_REL = (".local", "share", "pi-tools", "worker.md")
PROVIDER_RE = re.compile(
    r"(?i)(provider|api[ _-]?error|rate[ _-]?limit|too many requests|"
    r"\b(?:401|403|429|500|502|503|529)\b|overloaded|unauthorized|"
    r"authentication|invalid api key|quota|billing|econnrefused|etimedout|"
    r"connection (?:refused|reset|error)|network error|fetch failed|"
    r"model not found|upstream)"
)
REGION_RE = re.compile(
    r"<!-- pi-task:([a-z0-9-]+):begin -->\n?(.*?)<!-- pi-task:\1:end -->", re.DOTALL
)


class TaskError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@cache
def _evidence():
    # The installed launcher uses python -I. Load only the trusted sibling, never cwd.
    path = Path(__file__).resolve().with_name("pi_evidence.py")
    spec = importlib.util.spec_from_file_location("pi_evidence", path)
    if spec is None or spec.loader is None:
        raise TaskError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (OSError, ImportError) as exc:
        raise TaskError(f"cannot load {path}: {exc}") from exc
    return module


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate_name(value: object, what: str) -> str:
    if not isinstance(value, str) or NAME_RE.fullmatch(value) is None:
        raise TaskError(f"invalid {what}: {value!r}")
    return value


def _child_dir(parent: Path, name: str, *, create: bool) -> Path:
    cur = parent / name
    if cur.is_symlink():
        raise TaskError(f"symlink path component not allowed: {cur}")
    if create:
        try:
            cur.mkdir(mode=0o700)
            cur.chmod(0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise TaskError(f"cannot create directory: {cur}: {exc}") from exc
    if cur.is_symlink() or not cur.is_dir():
        raise TaskError(f"missing or unsafe directory: {cur}")
    return cur


def _tasks_dir(root: Path, *, create: bool) -> Path:
    cur = root
    for part in ("tmp", "pi", "tasks"):
        cur = _child_dir(cur, part, create=create)
    return cur


def _task_dir(root: Path, name: str, *, create: bool) -> Path:
    name = _validate_name(name, "task")
    parent = _tasks_dir(root, create=create)
    if create:
        target = parent / name
        if target.is_symlink():
            raise TaskError(f"symlink task path not allowed: {target}")
        try:
            target.mkdir(mode=0o700)
        except FileExistsError as exc:
            raise TaskError(f"task already exists: {name}") from exc
        except OSError as exc:
            raise TaskError(f"cannot create task directory: {exc}") from exc
        try:
            target.chmod(0o700)
        except OSError:
            pass
        return target
    target = parent / name
    if target.is_symlink() or not target.is_dir():
        raise TaskError(f"unknown task: {name}")
    return target


def _ensure_layout(task_dir: Path) -> None:
    for part in (".locks", "logs", "briefs", "runs"):
        _child_dir(task_dir, part, create=True)


def _safe_join(base: Path, raw: object, what: str) -> Path:
    if not isinstance(raw, str) or not raw:
        raise TaskError(f"invalid {what} path")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or any(part == ".." for part in rel.parts):
        raise TaskError(f"unsafe {what} path: {raw!r}")
    candidate = base.joinpath(*rel.parts)
    try:
        resolved = candidate.resolve(strict=False)
        base_resolved = base.resolve(strict=True)
    except OSError as exc:
        raise TaskError(f"invalid {what} path: {raw!r}") from exc
    if not resolved.is_relative_to(base_resolved):
        raise TaskError(f"{what} path escapes base: {raw!r}")
    return candidate


def _read_json(path: Path, what: str) -> Any:
    if path.is_symlink() or not path.is_file():
        raise TaskError(f"missing regular {what} file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaskError(f"cannot read {what} {path}: {exc}") from exc


def _atomic_write(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise TaskError(f"symlink output path not allowed: {path}")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
        except OSError:
            dir_fd = -1
        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_json(path: Path, value: object) -> None:
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    _atomic_write(path, text.encode("utf-8"))


def _write_exclusive(path: Path, text: str) -> None:
    if path.is_symlink():
        raise TaskError(f"symlink output path not allowed: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise TaskError(f"refusing to overwrite existing file: {path}") from exc
    except OSError as exc:
        raise TaskError(f"cannot create file {path}: {exc}") from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _unlock_fd(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def _state_lock(task_dir: Path) -> Iterator[None]:
    path = task_dir / ".state.lock"
    if path.is_symlink():
        raise TaskError(f"symlink lock path not allowed: {path}")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise TaskError(f"cannot open task storage lock {path}: {exc.strerror}. "
                        "Check task storage permissions.", code=1) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        _unlock_fd(fd)


def _try_lock_fd(path: Path) -> int | None:
    if path.is_symlink():
        raise TaskError(f"symlink lock path not allowed: {path}")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        raise
    return fd


def _worker_lock_path(task_dir: Path, worker: str) -> Path:
    return task_dir / ".locks" / f"{worker}.lock"


def _lock_held(path: Path) -> bool:
    fd = _try_lock_fd(path)
    if fd is None:
        return True
    _unlock_fd(fd)
    return False


def _load_manifest(task_dir: Path) -> dict[str, Any]:
    data = _read_json(task_dir / "manifest.json", "manifest")
    if not isinstance(data, dict):
        raise TaskError("corrupt manifest: expected object")
    if not isinstance(data.get("workers"), dict) or not isinstance(data.get("phases"), list):
        raise TaskError("corrupt manifest: missing workers or phases")
    for worker, info in data["workers"].items():
        if not isinstance(worker, str) or not isinstance(info, dict):
            raise TaskError("corrupt manifest: invalid worker entry")
        if not isinstance(info.get("session_id"), str) or not isinstance(info.get("attempts"), list):
            raise TaskError(f"corrupt manifest: invalid worker {worker!r}")
    return data


def _load_plan_snapshot(task_dir: Path) -> dict[str, Any]:
    data = _read_json(task_dir / "plan.json", "plan snapshot")
    if not isinstance(data, dict) or not isinstance(data.get("objective"), str):
        raise TaskError("corrupt plan snapshot")
    if not isinstance(data.get("workers"), list):
        raise TaskError("corrupt plan snapshot")
    return data


def _normalize_owns(raw: object, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise TaskError(f"invalid ownership path in {where}")
    text = raw.strip()
    path = PurePosixPath(text)
    if path.is_absolute():
        raise TaskError(f"ownership path must be relative in {where}: {raw!r}")
    parts = [part for part in path.parts if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise TaskError(f"ownership path escapes checkout in {where}: {raw!r}")
    if not parts:
        return "."
    return "/".join(parts)


def _paths_overlap(left: str, right: str) -> bool:
    if left == right or left == "." or right == ".":
        return True
    return left.startswith(right + "/") or right.startswith(left + "/")


def _validate_owned_path(root: Path, normalized: str, where: str) -> None:
    parts = [] if normalized == "." else normalized.split("/")
    cur = root
    for index, part in enumerate(parts):
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise TaskError(f"cannot inspect ownership path in {where}: {normalized!r}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise TaskError(f"ownership symlink alias/escape not allowed in {where}: {normalized!r}")
        if index < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            raise TaskError(f"ownership path component is not a directory in {where}: {normalized!r}")
    try:
        resolved = root.joinpath(*parts).resolve(strict=False)
    except OSError as exc:
        raise TaskError(f"cannot resolve ownership path in {where}: {normalized!r}") from exc
    if not resolved.is_relative_to(root):
        raise TaskError(f"ownership path escapes checkout in {where}: {normalized!r}")


def _case_insensitive_volume(root: Path) -> bool:
    name = f".pi-task-case-probe-{uuid.uuid4().hex}"
    path = root / name
    alt = root / name.upper()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    try:
        os.close(fd)
        return alt.exists()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _load_plan(root: Path, raw_path: str) -> dict[str, Any]:
    candidate = Path(raw_path)
    path = candidate if candidate.is_absolute() else root / candidate
    raw = _read_json(path, "plan")
    if not isinstance(raw, dict):
        raise TaskError("plan must be a JSON object")
    objective = raw.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        raise TaskError("plan objective must be a non-empty string")
    codex = raw.get("codex")
    if codex is not None and (not isinstance(codex, str) or not codex.strip()):
        raise TaskError("plan codex must be a non-empty path string when present")
    decisions = raw.get("decisions")
    normalized_decisions: list[str] = []
    if decisions is not None:
        if isinstance(decisions, str):
            if decisions.strip():
                normalized_decisions = [decisions.strip()]
        elif isinstance(decisions, list) and all(isinstance(item, str) for item in decisions):
            normalized_decisions = [item for item in decisions if item.strip()]
        else:
            raise TaskError("plan decisions must be a string or list of strings")
    workers = raw.get("workers")
    if not isinstance(workers, list) or not workers:
        raise TaskError("plan workers must be a non-empty array")
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    claimed: list[tuple[str, str]] = []
    folded_claimed: list[tuple[str, str, str]] = []
    case_insensitive = _case_insensitive_volume(root)
    for index, item in enumerate(workers):
        where = f"plan workers[{index}]"
        if not isinstance(item, dict):
            raise TaskError(f"{where} must be an object")
        name = _validate_name(item.get("name"), f"worker name in {where}")
        if name in seen:
            raise TaskError(f"duplicate worker name: {name}")
        seen.add(name)
        owns_raw = item.get("owns")
        if not isinstance(owns_raw, list) or not owns_raw:
            raise TaskError(f"{where} owns must be a non-empty array of paths")
        owns: list[str] = []
        for raw_own in owns_raw:
            normalized = _normalize_owns(raw_own, where)
            _validate_owned_path(root, normalized, where)
            if normalized in owns:
                continue
            for other_worker, other_path in claimed:
                if _paths_overlap(normalized, other_path):
                    raise TaskError(
                        f"ownership overlap between {other_worker} ({other_path}) "
                        f"and {name} ({normalized})"
                    )
            if case_insensitive:
                folded = normalized.casefold()
                for other_worker, other_path, other_folded in folded_claimed:
                    if _paths_overlap(folded, other_folded):
                        raise TaskError(
                            f"case-insensitive ownership collision between {other_worker} "
                            f"({other_path}) and {name} ({normalized})"
                        )
                folded_claimed.append((name, normalized, folded))
            owns.append(normalized)
            claimed.append((name, normalized))
        brief = item.get("brief")
        if not isinstance(brief, str) or not brief.strip():
            raise TaskError(f"{where} brief must be a non-empty string")
        read_only = item.get("read_only", False)
        if not isinstance(read_only, bool):
            raise TaskError(f"{where} read_only must be a boolean")
        worker = {"name": name, "owns": owns, "brief": brief, "read_only": read_only}
        if "checks" in item:
            checks = item["checks"]
            if read_only:
                raise TaskError(f"{where}: read-only workers cannot run checks")
            if not isinstance(checks, list) or not checks or any(
                not isinstance(check, dict) or "task" in check for check in checks
            ):
                raise TaskError(f"{where}: checks must be a nonempty list of batch checks without task")
            worker["checks"] = checks
        parsed.append(worker)
    if "checks" in raw:
        raise TaskError("declare checks on individual workers")
    plan: dict[str, Any] = {"objective": objective.strip(), "workers": parsed}
    if codex is not None:
        plan["codex"] = codex.strip()
    if normalized_decisions:
        plan["decisions"] = normalized_decisions
    return plan


def _bound_checks(plan: dict[str, Any], workers: dict[str, Any]) -> dict[str, Any]:
    return {"schema": 1, "checks": [
        dict(check, task=workers[worker["name"]]["session_id"])
        for worker in plan["workers"] for check in worker.get("checks", [])
    ]}


def _guide_installed() -> bool:
    path = Path.home().joinpath(*GUIDE_REL)
    try:
        return path.is_file() and not path.is_symlink()
    except OSError:
        return False


def _build_prompt(
    task: str,
    worker: dict[str, Any],
    session_id: str,
    kind: str,
    objective: str,
    brief_text: str,
    *,
    decisions: list[str] | None = None,
    heading: str = "Worker brief",
) -> str:
    lines = [
        "# Pi task worker brief",
        "",
        f"Session ID: {session_id}",
        f"Task: {task}",
        f"Worker: {worker['name']}",
        f"Dispatch kind: {kind}",
        "",
        f"Use this session ID for all work on this worker: {session_id}.",
        f"Use this session ID as the pi-evidence task ID: "
        f"pi-evidence run {session_id} <label> -- <command>.",
    ]
    if not worker.get("read_only") and _guide_installed():
        lines.append(f"Read ~/.local/share/pi-tools/worker.md. Task ID {session_id}.")
    lines.extend([
        "",
        "## Objective",
        objective,
        "",
        "## Plan decisions",
        *([f"- {item}" for item in decisions] if decisions else ["- None recorded."]),
        "",
        "## Ownership",
        *[f"- {path}" for path in worker["owns"]],
        "Respect ownership: only create or modify files under your assigned paths.",
        f"Read-only: {'yes; do not modify files' if worker.get('read_only') else 'no'}",
        "",
        f"## {heading}",
        brief_text.strip(),
    ])
    if worker.get("checks"):
        lines.extend([
            "", "## Expected evidence",
            "Run these authorized checks afresh for this attempt using pi-evidence run with "
            "your session ID, the exact argv and applicable profile, scopes and non-secret env.",
            json.dumps(worker["checks"]),
        ])
        if any("regression" in check or "labels" in check for check in worker["checks"]):
            lines.append("For a regression specification use --regression BASE --implementation FILE "
                         "(repeat per file) --test NAME --failure TEXT, adding --profile gut for GUT. "
                         "Both fixtures use only the declared scopes. Use the new test in both.")
    lines.extend([
        "", "End with exactly one final line (no code fence, at most 8192 characters):",
        'PI_TASK_REPORT {"outcome":"complete","summary":"result","changed":[],"labels":[],"remaining":[]}',
        "Use complete, partial or blocked. List changed paths, evidence labels run and remaining "
        "work as arrays of strings. Include remaining work for partial or blocked only.",
    ])
    return "\n".join(lines) + "\n"


def _parse_worker_report(tail: str) -> dict[str, Any]:
    """Only the last nonblank line can be a claim. Never infer success from prose."""
    line = tail.rstrip(" \t\r\n").rsplit("\n", 1)[-1].strip(" \t\r")
    marker = "PI_TASK_REPORT "
    if not line.startswith(marker):
        return {"outcome": "unconfirmed", "reason": "missing report"}

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate field")
        return obj

    def text(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip()) and value.isprintable()

    invalid = {"outcome": "unconfirmed", "reason": "invalid report"}
    if len(line) > 8192:
        return invalid
    try:
        report = json.loads(line[len(marker):], object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return invalid
    lists = ("changed", "labels", "remaining")
    if not isinstance(report, dict) or set(report) != {"outcome", "summary", *lists}:
        return invalid
    if report["outcome"] not in ("complete", "partial", "blocked") or not text(report["summary"]):
        return invalid
    for key in lists:
        items = report[key]
        if not isinstance(items, list) or len(items) > 100 or not all(text(s) for s in items):
            return invalid
    if bool(report["remaining"]) != (report["outcome"] != "complete"):
        return invalid
    return report


def _unique_session_id(used: set[str]) -> str:
    while True:
        candidate = f"pt-{uuid.uuid4().hex[:16]}"
        if candidate not in used:
            used.add(candidate)
            return candidate


def _append_log_marker(root: Path, log_rel: object, text: str) -> None:
    try:
        log_path = _safe_join(root, log_rel, "log")
    except TaskError:
        return
    if log_path.is_symlink():
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(
            log_path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass


def _log_tail(root: Path, log_rel: object, limit: int = 65536) -> str:
    try:
        path = _safe_join(root, log_rel, "log")
    except TaskError:
        return ""
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > limit:
                handle.seek(size - limit)
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _pi_permission_error(log_text: str) -> bool:
    # An arbitrary EPERM in a project's test output is not a Pi startup error.
    match = re.search(
        r"""(?m)^Error: (?:EPERM|EACCES): [^\n]*?, (?:mkdir|open) ['"](.+)['"]$""",
        log_text,
    )
    if not match:
        return False
    path = match.group(1)
    if re.search(r"/\.pi/agent/(?:trust\.json(?:\.lock)?|sessions(?:/.*)?)$", path):
        return True
    # A custom agent directory lacks the default prefix. Require Pi's stack.
    return path.endswith("/trust.json.lock") and "@earendil-works/pi-coding-agent/" in log_text


def _classify_attempt(root: Path, attempt: dict[str, Any] | None) -> tuple[str, str | None, int | None]:
    if attempt is None:
        return "pending", None, None
    if not isinstance(attempt, dict):
        return "failed", "invalid attempt record", None
    if attempt.get("ended_at") is None:
        return "running", None, None
    exit_code = attempt.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return "failed", "invalid exit code", None
    if exit_code == 0:
        return "complete", None, 0
    if exit_code < 0 or 128 <= exit_code <= 159:
        return "interrupted", "process was interrupted", exit_code
    log_text = _log_tail(root, attempt.get("log"))
    if exit_code == 127 and re.search(r"(?m)^\[pi-task\] failed to launch (?:pi|runner):", log_text):
        return "startup_failure", "check Pi, its interpreter and PATH before resume", exit_code
    if _pi_permission_error(log_text):
        return ("startup_permission_failure",
                "check Pi state and session permissions before resume", exit_code)
    if PROVIDER_RE.search(log_text):
        return "provider_failure", "check provider availability and back off before resume", exit_code
    return "failed", None, exit_code


def _repair_stale_locked(root: Path, task_dir: Path, manifest: dict[str, Any]) -> bool:
    changed = False
    for worker, info in manifest["workers"].items():
        attempts = info.get("attempts", [])
        for index, attempt in enumerate(attempts):
            if not isinstance(attempt, dict) or attempt.get("ended_at") is not None:
                continue
            lock_path = _worker_lock_path(task_dir, worker)
            if _lock_held(lock_path):
                continue
            fd = _try_lock_fd(lock_path)
            if fd is None:
                continue
            try:
                attempt["ended_at"] = _now()
                attempt["exit_code"] = 130
                _append_log_marker(
                    root,
                    attempt.get("log"),
                    f"[pi-task] runner not active; marked interrupted (attempt {index + 1})\n",
                )
                changed = True
            finally:
                _unlock_fd(fd)
    if changed:
        _write_json(task_dir / "manifest.json", manifest)
    return changed


def _acceptance(attempt: dict[str, Any]) -> str:
    decisions = attempt.get("decisions", [])
    if not decisions:
        return "pending"
    last = decisions[-1]
    if last["decision"] == "accepted" and last["verification"] != attempt.get("verification", {}).get("digest"):
        return "stale"
    return last["decision"]


def _refresh_checks(root: Path, task_dir: Path, manifest: dict[str, Any],
                    plan: dict[str, Any], *, save: bool = False) -> dict[str, Any]:
    """Caller holds the task lock. Bind results to the latest dispatch, never to worker claims."""
    workers = manifest["workers"]
    checks = _read_json(task_dir / "checks.json", "frozen checks")
    if _digest(checks) != manifest.get("checks_sha256") or checks != _bound_checks(plan, workers):
        raise TaskError("frozen checks no longer match the task", code=1)
    since: dict[str, int] = {}
    for info in workers.values():
        if not info["attempts"] or info["attempts"][-1]["ended_at"] is None:
            raise TaskError("wait for all workers before verifying evidence", code=1)
        started = info["attempts"][-1].get("started_ns")
        if type(started) is not int or started <= 0:
            raise TaskError("missing worker attempt start time", code=1)
        since[info["session_id"]] = started
    evidence = _evidence()
    try:
        result = evidence.evaluate_batch(root, checks, str((task_dir / "checks.json").relative_to(root)),
                                         save=save, since=since)
    except (evidence.EvidenceError, OSError) as exc:
        raise TaskError(f"cannot verify evidence: {exc}", code=1) from exc
    for info in workers.values():
        rows = [row for row in result["checks"] if row["task"] == info["session_id"]]
        if not rows:
            continue
        attempt = info["attempts"][-1]
        digest = _digest([manifest["checks_sha256"], len(info["attempts"]), rows])
        previous = attempt.get("verification", {})
        if not save and digest == previous.get("digest"):
            continue
        statuses = {row["status"] for row in rows}
        attempt["verification"] = {
            "status": "fail" if "fail" in statuses else "review" if "review" in statuses else "pass",
            "at": _now(), "digest": digest, "markdown": result.get("markdown"),
            "checks": [
                {"issues": [issue[:240] for issue in row["issues"][:3]],
                 "scopes": row["scopes"]["status"],
                 "regression": (row.get("summary") or {}).get("regression"),
                 **{key: row.get(key) for key in
                    ("label", "attempt", "status", "exit", "sha256", "evidence", "totals")}}
                for row in rows
            ],
        }
    return result


def _snapshot(root: Path, name: str, *, repair: bool = True, refresh: bool = False) -> dict[str, Any]:
    task_dir = _task_dir(root, name, create=False)
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        if repair:
            _repair_stale_locked(root, task_dir, manifest)
        plan = _load_plan_snapshot(task_dir)
        if refresh and manifest.get("checks_sha256") and all(
            info["attempts"] and info["attempts"][-1]["ended_at"] is not None
            for info in manifest["workers"].values()
        ):
            _refresh_checks(root, task_dir, manifest, plan)
        plan_workers = {
            item.get("name"): item
            for item in plan.get("workers", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        workers: list[dict[str, Any]] = []
        for worker, info in manifest["workers"].items():
            attempts = info["attempts"]
            last = attempts[-1] if attempts else None
            status, reason, exit_code = _classify_attempt(root, last)
            spec = plan_workers.get(worker, {})
            workers.append({
                "name": worker,
                "session_id": info["session_id"],
                "attempts": attempts,
                "last": last,
                "status": status,
                "reason": reason,
                "exit_code": exit_code,
                "owns": spec.get("owns", []),
                "read_only": bool(spec.get("read_only", False)),
                "expects_checks": bool(spec.get("checks")),
            })
        return {
            "name": name,
            "task_dir": task_dir,
            "manifest": manifest,
            "plan": plan,
            "workers": workers,
            "active": any(item["status"] == "running" for item in workers),
            "outstanding": [item for item in workers if item["status"] != "complete"],
        }


def _format_status(snapshot: dict[str, Any]) -> list[str]:
    manifest = snapshot["manifest"]
    name = snapshot["name"]
    ended = manifest.get("ended_at")
    lines = [
        f"task {name}: {'finished' if ended else 'active'} "
        f"started={manifest.get('started_at')} ended={ended or 'active'}"
    ]
    if manifest.get("codex"):
        lines.append(f"codex: {manifest['codex']}")
    if manifest.get("codex_thread_id"):
        lines.append(f"codex_thread_id: {manifest['codex_thread_id']}")
    phases = manifest.get("phases", [])
    if phases and isinstance(phases[-1], dict):
        lines.append(f"phase: {phases[-1].get('name')} since {phases[-1].get('started_at')}")
    workers = snapshot["workers"]
    counts: dict[str, int] = {}
    for item in workers:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    summary = ", ".join(f"{key}={counts[key]}" for key in sorted(counts)) or "none"
    lines.append(f"workers: {len(workers)} ({summary})")
    for item in workers:
        last = item["last"]
        detail = (
            f"worker {item['name']}: {item['status']} session_id={item['session_id']} "
            f"attempts={len(item['attempts'])}"
        )
        if item["owns"]:
            detail += f" owns={','.join(item['owns'])}"
        if item["read_only"]:
            detail += " read_only=true"
        if last is not None:
            detail += f" exit={last.get('exit_code')} log={last.get('log')}"
            claim = last.get("worker_report", {}).get("outcome", "unconfirmed")
            verification = last.get("verification", {})
            state = verification.get("status", "unchecked" if item["expects_checks"] else "not_declared")
            detail += f" report={claim} evidence={state} acceptance={_acceptance(last)}"
            if verification:
                detail += f" checked_at={verification['at']}"
        if item["reason"]:
            detail += f" reason={item['reason']}"
        lines.append(detail)
    outstanding = snapshot["outstanding"]
    if outstanding:
        lines.append(
            "outstanding: " + ", ".join(f"{item['name']} ({item['status']})" for item in outstanding)
        )
    else:
        lines.append("outstanding: none")
    return lines


def _record_attempt_result(
    task_dir: Path, worker: str, attempt_no: int, exit_code: int, expected_started: str | None,
    report: dict[str, Any],
) -> bool:
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        info = manifest["workers"].get(worker)
        if info is None:
            raise TaskError(f"worker disappeared from manifest: {worker}")
        attempts = info["attempts"]
        index = attempt_no - 1
        if index < 0 or index >= len(attempts):
            raise TaskError(f"attempt disappeared from manifest: {worker} #{attempt_no}")
        if index != len(attempts) - 1:
            return False
        attempt = attempts[index]
        if not isinstance(attempt, dict) or attempt.get("ended_at") is not None:
            return False
        if expected_started is not None and attempt.get("started_at") != expected_started:
            return False
        attempt["ended_at"] = _now()
        attempt["exit_code"] = exit_code
        attempt["worker_report"] = report
        _write_json(task_dir / "manifest.json", manifest)
        return True


def _schedule(
    root: Path,
    task_dir: Path,
    worker_name: str,
    kind: str,
    *,
    followup_brief: str | None = None,
) -> tuple[bool, Any]:
    if kind not in KINDS:
        raise TaskError(f"invalid attempt kind: {kind}")
    _ensure_layout(task_dir)
    lock_path = _worker_lock_path(task_dir, worker_name)
    lock_fd = _try_lock_fd(lock_path)
    if lock_fd is None:
        return False, f"worker {worker_name} is busy: another session prompt is active"
    try:
        with _state_lock(task_dir):
            manifest = _load_manifest(task_dir)
            if manifest.get("ended_at") is not None:
                return False, "task is finished"
            plan = _load_plan_snapshot(task_dir)
            plan_workers = {
                item.get("name"): item
                for item in plan.get("workers", [])
                if isinstance(item, dict)
            }
            worker_spec = plan_workers.get(worker_name)
            if worker_spec is None or worker_name not in manifest["workers"]:
                return False, f"unknown worker: {worker_name}"
            info = manifest["workers"][worker_name]
            attempts = info["attempts"]
            if attempts and isinstance(attempts[-1], dict) and attempts[-1].get("ended_at") is None:
                attempts[-1]["ended_at"] = _now()
                attempts[-1]["exit_code"] = 130
                _append_log_marker(
                    root,
                    attempts[-1].get("log"),
                    f"[pi-task] runner not active; marked interrupted (attempt {len(attempts)})\n",
                )
            session_id = info["session_id"]

            def build_prompt(
                prompt_kind: str, brief_text: str, heading: str = "Worker brief"
            ) -> str:
                return _build_prompt(
                    manifest["name"],
                    worker_spec,
                    session_id,
                    prompt_kind,
                    plan.get("objective", ""),
                    brief_text,
                    decisions=plan.get("decisions", []),
                    heading=heading,
                )

            if followup_brief is not None:
                prompt = build_prompt("followup", followup_brief, "Follow-up brief")
            elif attempts:
                last_prompt = task_dir / "briefs" / f"{worker_name}-{len(attempts):03d}.md"
                if last_prompt.is_file() and not last_prompt.is_symlink():
                    try:
                        prompt = last_prompt.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError) as exc:
                        return False, f"cannot read previous brief: {exc}"
                else:
                    prompt = build_prompt(kind, worker_spec.get("brief", ""))
            else:
                prompt = build_prompt(kind, worker_spec.get("brief", ""))
            attempt_no = len(attempts) + 1
            prompt_path = task_dir / "briefs" / f"{worker_name}-{attempt_no:03d}.md"
            log_rel = f"tmp/pi/tasks/{manifest['name']}/logs/{worker_name}-{attempt_no:03d}.log"
            try:
                _write_exclusive(prompt_path, prompt)
            except TaskError as exc:
                return False, str(exc)
            attempt = {
                "kind": kind,
                "started_ns": time.time_ns(),
                "started_at": _now(),
                "ended_at": None,
                "exit_code": None,
                "log": log_rel,
            }
            attempts.append(attempt)
            _write_json(task_dir / "manifest.json", manifest)
            spec_path = task_dir / "runs" / f"{worker_name}-{attempt_no:03d}.json"
            spec = {
                "name": manifest["name"],
                "worker": worker_name,
                "attempt": attempt_no,
                "session_id": session_id,
                "prompt_file": f"briefs/{worker_name}-{attempt_no:03d}.md",
                "read_only": bool(worker_spec.get("read_only", False)),
                "log": log_rel,
                "started_at": attempt["started_at"],
                "kind": kind,
            }
            _write_json(spec_path, spec)
            cmd = [
                sys.executable,
                "-I",
                str(Path(__file__).resolve()),
                "__run",
                manifest["name"],
                worker_name,
                str(attempt_no),
                str(lock_fd),
            ]
            try:
                subprocess.Popen(
                    cmd,
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    pass_fds=(lock_fd,),
                    close_fds=True,
                )
            except OSError as exc:
                message = f"[pi-task] failed to launch runner: {exc}\n"
                try:
                    _write_exclusive(root / log_rel, message)
                except TaskError:
                    pass
                attempt["ended_at"] = _now()
                attempt["exit_code"] = 127
                _write_json(task_dir / "manifest.json", manifest)
                return False, f"failed to launch runner for {worker_name}: {exc}"
            return True, {
                "attempt": attempt_no,
                "log": log_rel,
                "session_id": session_id,
            }
    finally:
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _validate_inherited_lock(task_dir: Path, worker: str, lock_fd: int) -> None:
    if not isinstance(lock_fd, int) or isinstance(lock_fd, bool) or lock_fd <= 2:
        raise TaskError("invalid inherited lock FD")
    lock_path = _worker_lock_path(task_dir, worker)
    if lock_path.is_symlink() or not lock_path.is_file():
        raise TaskError("missing worker lock file")
    try:
        fd_stat = os.fstat(lock_fd)
        path_stat = os.stat(lock_path)
    except OSError as exc:
        raise TaskError(f"invalid inherited lock FD: {exc}") from exc
    if not stat.S_ISREG(fd_stat.st_mode) or (fd_stat.st_dev, fd_stat.st_ino) != (
        path_stat.st_dev,
        path_stat.st_ino,
    ):
        raise TaskError("inherited lock FD does not match worker lock")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise TaskError(f"inherited lock FD is not usable: {exc}") from exc


def _validate_run_attempt(
    task_dir: Path, worker: str, attempt_no: int, spec: dict[str, Any]
) -> None:
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        info = manifest["workers"].get(worker)
        if info is None:
            raise TaskError(f"unknown worker: {worker}")
        attempts = info["attempts"]
        if attempt_no < 1 or attempt_no > len(attempts):
            raise TaskError(f"stale or missing attempt: {worker} #{attempt_no}")
        if attempt_no != len(attempts):
            raise TaskError(f"stale attempt: {worker} #{attempt_no} is not latest")
        attempt = attempts[attempt_no - 1]
        if not isinstance(attempt, dict) or attempt.get("ended_at") is not None:
            raise TaskError(f"stale attempt: {worker} #{attempt_no} already finished")
        if attempt.get("log") != spec.get("log") or attempt.get("started_at") != spec.get("started_at"):
            raise TaskError(f"stale attempt: {worker} #{attempt_no} spec does not match manifest")
        if info.get("session_id") != spec.get("session_id"):
            raise TaskError(f"stale attempt: {worker} #{attempt_no} session mismatch")


def _run_worker(root: Path, name: str, worker: str, attempt_no: int, lock_fd: int) -> int:
    try:
        task_dir = _task_dir(root, name, create=False)
        _validate_inherited_lock(task_dir, worker, lock_fd)
        spec = _read_json(task_dir / "runs" / f"{worker}-{attempt_no:03d}.json", "run spec")
        if not isinstance(spec, dict):
            raise TaskError("run spec must be an object")
        _validate_run_attempt(task_dir, worker, attempt_no, spec)
        session_id = spec.get("session_id")
        prompt_raw = spec.get("prompt_file")
        log_rel = spec.get("log")
        if not isinstance(session_id, str) or not isinstance(prompt_raw, str) or not isinstance(log_rel, str):
            raise TaskError("run spec missing session_id, prompt_file, or log")
        prompt_path = _safe_join(task_dir, prompt_raw, "brief")
        if prompt_path.is_symlink() or not prompt_path.is_file():
            raise TaskError(f"missing prompt file: {prompt_raw}")
        prompt = prompt_path.read_text(encoding="utf-8")
        log_path = _safe_join(root, log_rel, "log")
    except (TaskError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        log_fd = os.open(log_path, flags, 0o600)
    except OSError as exc:
        print(f"error: cannot create log: {exc}", file=sys.stderr)
        return 2
    exit_code = 127
    received: list[int] = []
    proc_holder: dict[str, subprocess.Popen[Any] | None] = {"proc": None}

    def write_log(text: str) -> None:
        try:
            os.write(log_fd, text.encode("utf-8"))
        except OSError:
            pass

    def handle_signal(signum: int, _frame: Any) -> None:
        received.append(signum)
        proc = proc_holder.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    try:
        write_log(
            f"[pi-task] task={name} worker={worker} attempt={attempt_no} "
            f"kind={spec.get('kind')} session_id={session_id}\n"
            f"[pi-task] started_at={_now()}\n"
        )
        # Supplying an explicit path stops exec from falling through to a
        # different Pi installation if the first has a missing interpreter.
        executable = shutil.which("pi")
        if not executable:
            write_log("[pi-task] failed to launch pi: no executable on PATH\n")
            return 0
        cmd = [os.path.abspath(executable), "-p", "--model", MODEL, "--session-id", session_id]
        if bool(spec.get("read_only")):
            cmd.extend(["--no-extensions", "--tools", "read,grep,find,ls"])
        cmd.extend(["--", prompt])
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                pass_fds=(lock_fd,),
                close_fds=True,
            )
        except OSError as exc:
            write_log(f"[pi-task] failed to launch pi: {exc}\n")
            exit_code = 127
        else:
            proc_holder["proc"] = proc
            if received and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if received:
                try:
                    returncode = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    returncode = proc.wait()
            else:
                returncode = proc.wait()
            if received:
                exit_code = 128 + received[0]
            elif returncode < 0:
                exit_code = 128 + abs(returncode)
            else:
                exit_code = returncode
    except BaseException as exc:
        exit_code = 130 if isinstance(exc, KeyboardInterrupt) else 127
        write_log(f"[pi-task] runner error: {type(exc).__name__}: {exc}\n")
    finally:
        report = _parse_worker_report(_log_tail(root, log_rel))
        write_log(f"\n[pi-task] ended_at={_now()} exit_code={exit_code}\n")
        try:
            os.close(log_fd)
        except OSError:
            pass
        expected_started = spec.get("started_at") if isinstance(spec.get("started_at"), str) else None
        try:
            _record_attempt_result(task_dir, worker, attempt_no, exit_code, expected_started, report)
        except Exception:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass
    return 0


def _pi_path(root: Path, value: str) -> Path:
    if "\x00" in value:
        raise TaskError("startup preflight failed: invalid Pi directory. 0 workers launched.", code=1)
    if value == "~" or value.startswith("~/"):
        return Path(value).expanduser()
    return root / value


def _session_dir(root: Path, agent: Path) -> Path:
    override = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    if override:
        return _pi_path(root, override)
    for settings in (root / ".pi/settings.json", agent / "settings.json"):
        if settings.is_symlink() or not settings.is_file():
            continue
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # Leave settings validation to Pi.
        location = data.get("sessionDir") if isinstance(data, dict) else None
        if isinstance(location, str) and location:
            return _pi_path(root, location)
    # Pi groups default sessions by the absolute working directory.
    key = re.sub(r"[/\\:]", "-", str(root).lstrip("/"))
    return agent / "sessions" / f"--{key}--"


def _probe_storage(directory: Path, label: str, *, need_directory: bool = False) -> None:
    # For a fresh home, exercise mkdir in the nearest existing parent.
    # Never create Pi's real lock or leave empty session directories behind.
    parent = directory
    try:
        while True:
            try:
                mode = parent.stat().st_mode
                break
            except FileNotFoundError:
                if parent.is_symlink() or parent == parent.parent:
                    raise
                parent = parent.parent
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory", str(parent))
        if need_directory or parent != directory:
            with tempfile.TemporaryDirectory(prefix=".pi-task-probe-", dir=parent) as probe:
                if not need_directory:
                    (Path(probe) / "test").write_bytes(b"x")
        else:
            with tempfile.NamedTemporaryFile(prefix=".pi-task-probe-", dir=parent) as handle:
                handle.write(b"x")
    except OSError as exc:
        raise TaskError(
            f"startup preflight failed for {label} at {directory}: {exc.strerror}. "
            "Check the path and write permissions, then retry this command. "
            "0 workers launched.", code=1) from exc


def _preflight(root: Path, storage: Path, *, existing: bool = False) -> None:
    if shutil.which("pi") is None:
        raise TaskError("startup preflight failed: no executable pi on PATH. "
                        "Check PATH and retry this command. 0 workers launched.", code=1)
    agent = _pi_path(root, os.environ.get("PI_CODING_AGENT_DIR") or "~/.pi/agent")
    _probe_storage(agent, "Pi state", need_directory=True)
    _probe_storage(_session_dir(root, agent), "Pi sessions")
    _probe_storage(storage, "task storage", need_directory=not existing)
    if existing:
        for name in (".locks", "briefs", "runs", "logs"):
            folder = _child_dir(storage, name, create=False)
            _probe_storage(folder, "task storage")


def _check_competing_writers(tasks: Path, name: str, workers: list[dict]) -> None:
    """Called under the checkout dispatch lock. Worker locks survive launcher exit."""
    requested = [path for worker in workers if not worker.get("read_only")
                 for path in worker["owns"]]
    if not requested:
        return
    for other in tasks.iterdir():
        if other.name == name or other.is_symlink() or not other.is_dir():
            continue
        locks = other / ".locks"
        if locks.is_symlink() or not locks.is_dir():
            continue
        running = {path.stem for path in locks.glob("*.lock")
                   if not path.is_symlink() and path.is_file() and _lock_held(path)}
        if not running:
            continue
        for worker in _load_plan_snapshot(other)["workers"]:
            if worker["name"] not in running or worker.get("read_only"):
                continue
            for owned in worker["owns"]:
                if any(_paths_overlap(owned, path) for path in requested):
                    raise TaskError(
                        f"writer {worker['name']} in task {other.name} owns {owned!r}. "
                        f"Inspect pi-task status {other.name} before dispatch", code=1)


def _cmd_start(root: Path, name: str, plan_path: str) -> int:
    name = _validate_name(name, "task")
    plan = _load_plan(root, plan_path)
    initial_git = _git_status(root)
    used: set[str] = set()
    workers: dict[str, Any] = {}
    for worker in plan["workers"]:
        workers[worker["name"]] = {"session_id": _unique_session_id(used), "attempts": []}
    checks = _bound_checks(plan, workers)
    if checks["checks"]:
        evidence = _evidence()
        try:
            evidence.expand_batch_checks(checks)
        except evidence.EvidenceError as exc:
            raise TaskError(f"invalid worker checks: {exc}") from exc
    tasks = _tasks_dir(root, create=False)
    if (tasks / name).exists():
        raise TaskError(f"task already exists: {name}")
    _check_competing_writers(tasks, name, plan["workers"])
    _preflight(root, tasks)
    task_dir = _task_dir(root, name, create=True)
    _ensure_layout(task_dir)
    started = _now()
    manifest: dict[str, Any] = {
        "name": name,
        "started_at": started,
        "ended_at": None,
        "codex_thread_id": os.environ.get("CODEX_THREAD_ID") or None,
        "phases": [{"name": "dispatch", "started_at": started}],
        "workers": workers,
    }
    if plan.get("codex"):
        manifest["codex"] = plan["codex"]
    with _state_lock(task_dir):
        if checks["checks"]:
            manifest["checks_sha256"] = _digest(checks)
            _write_json(task_dir / "checks.json", checks)
        _write_json(task_dir / "plan.json", plan)
        _write_json(task_dir / "initial-git-status.json", {
            "captured_at": _now(),
            "available": initial_git is not None,
            "status": initial_git or "",
        })
        _write_json(task_dir / "manifest.json", manifest)
    failures: list[str] = []
    launched: list[str] = []
    for worker in plan["workers"]:
        worker_name = worker["name"]
        ok, result = _schedule(root, task_dir, worker_name, "start")
        if ok:
            launched.append(
                f"worker {worker_name}: session_id={result['session_id']} "
                f"log={result['log']}"
            )
        else:
            failures.append(f"worker {worker_name}: {result}")
    print(f"started {name}: {len(plan['workers'])} worker(s)")
    for line in launched:
        print(line)
    for line in failures:
        print(f"error: {line}", file=sys.stderr)
    return 1 if failures else 0


def _cmd_status(root: Path, name: str) -> int:
    snapshot = _snapshot(root, name, repair=True)
    for line in _format_status(snapshot):
        print(line)
    return 0


def _cmd_wait(root: Path, name: str) -> int:
    while True:
        snapshot = _snapshot(root, name, repair=True)
        if not snapshot["active"]:
            break
        time.sleep(0.05)
    for line in _format_status(snapshot):
        print(line)
    return 0 if snapshot["workers"] and not snapshot["outstanding"] else 1


def _cmd_verify(root: Path, name: str) -> int:
    task_dir = _task_dir(root, name, create=False)
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        if not manifest.get("checks_sha256"):
            raise TaskError("no checks declared for this task", code=1)
        result = _refresh_checks(root, task_dir, manifest, _load_plan_snapshot(task_dir), save=True)
        _write_json(task_dir / "manifest.json", manifest)
    _evidence().print_batch_summary(sys.stdout, result)
    print(f"markdown: {result['markdown']}")
    return {"pass": 0, "fail": 1, "review": 2}[result["status"]]


def _cmd_decide(root: Path, name: str, worker: str, decision: str, reason: str, ack_review: bool) -> int:
    if not reason.strip() or not reason.isprintable() or len(reason) > 2000:
        raise TaskError("provide a short, single-line decision reason")
    task_dir = _task_dir(root, name, create=False)
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        if manifest.get("ended_at"):
            raise TaskError("task is finished", code=1)
        info = manifest["workers"].get(worker)
        if not info or not info["attempts"] or info["attempts"][-1]["ended_at"] is None:
            raise TaskError("expected a worker with a finished attempt", code=1)
        attempt = info["attempts"][-1]
        if decision == "accepted":
            if attempt["exit_code"] != 0 or attempt.get("worker_report", {}).get("outcome") != "complete":
                raise TaskError("acceptance requires exit 0 and a complete worker report", code=1)
            plan = _load_plan_snapshot(task_dir)
            spec = next((item for item in plan["workers"] if item["name"] == worker), None)
            if spec is None:
                raise TaskError("worker missing from plan snapshot")
            if spec.get("checks"):
                _refresh_checks(root, task_dir, manifest, plan)
                verification = attempt["verification"]
                if verification["status"] == "fail" or not verification["markdown"]:
                    raise TaskError("failed, changed or unchecked evidence, run pi-task verify first", code=1)
                if verification["status"] == "review" and not ack_review:
                    raise TaskError("review diagnostics and pass --ack-review to accept", code=1)
            elif not spec.get("read_only"):
                raise TaskError("writer acceptance requires declared checks", code=1)
        record = {"decision": decision, "reason": reason,
                  "verification": attempt.get("verification", {}).get("digest")}
        history = attempt.setdefault("decisions", [])
        if not history or any(history[-1][key] != value for key, value in record.items()):
            history.append({**record, "at": _now(), "evidence": attempt.get("verification")})
        _write_json(task_dir / "manifest.json", manifest)
    print(f"{name}/{worker} attempt {len(info['attempts'])}: {decision}")
    return 0


def _extract_regions(text: str) -> dict[str, str]:
    return {match.group(1): match.group(2) for match in REGION_RE.finditer(text)}


def _editable(region: str, existing: dict[str, str], default: str = "") -> str:
    content = existing.get(region, default)
    if content and not content.endswith("\n"):
        content += "\n"
    return (
        f"<!-- pi-task:{region}:begin -->\n"
        f"{content}"
        f"<!-- pi-task:{region}:end -->"
    )


def _git_status(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _load_initial_git_status(task_dir: Path) -> dict[str, Any] | None:
    path = task_dir / "initial-git-status.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _checkout_block(status: str | None, unavailable: str) -> str:
    if status is None:
        return unavailable
    if not status.strip():
        return "(clean working tree reported by git status --porcelain)"
    return "```\n" + status.rstrip("\n") + "\n```"


def _render_handoff(root: Path, snapshot: dict[str, Any], existing_text: str) -> str:
    name = snapshot["name"]
    manifest = snapshot["manifest"]
    plan = snapshot["plan"]
    regions = _extract_regions(existing_text)
    decisions = plan.get("decisions")
    default_decisions = ""
    if isinstance(decisions, list) and decisions:
        default_decisions = "\n".join(f"- {item}" for item in decisions) + "\n"
    status_lines = [f"- {line}" for line in _format_status(snapshot)]
    worker_lines: list[str] = []
    for item in snapshot["workers"]:
        worker_lines.append(
            f"- {item['name']}: session_id={item['session_id']} "
            f"status={item['status']} read_only={'true' if item['read_only'] else 'false'} "
            f"owns={','.join(item['owns']) or '(none)'}"
        )
        if not item["attempts"]:
            worker_lines.append("  - no attempts yet")
        for index, attempt in enumerate(item["attempts"], 1):
            if not isinstance(attempt, dict):
                continue
            worker_lines.append(
                f"  - attempt {index} {attempt.get('kind')}: started={attempt.get('started_at')} "
                f"ended={attempt.get('ended_at')} exit={attempt.get('exit_code')} "
                f"log={attempt.get('log')}"
            )
    outcome_lines = []
    risk_lines: list[str] = []
    for item in snapshot["workers"]:
        last = item["last"]
        if last is None:
            outcome_lines.append(f"- {item['name']}: pending (no attempts)")
        else:
            outcome_lines.append(
                f"- {item['name']}: {item['status']} (exit={item['exit_code']}, "
                f"log={last.get('log')})"
            )
            claim = last.get("worker_report", {"outcome": "unconfirmed"})
            # Keep untrusted claims out of editable region markers and Markdown markup.
            outcome_lines.append("  - Worker report (unverified)")
            outcome_lines.append("")
            outcome_lines.append("        " + json.dumps(claim, ensure_ascii=False).replace("<", r"\u003c"))
            outcome_lines.append("")
            verification = last.get("verification")
            if verification:
                for check in verification["checks"]:
                    outcome_lines.append(
                        f"  - {check['label']}: {check['status']} exit={check['exit']} "
                        f"attempt={check['attempt']} scopes={check['scopes']} "
                        f"totals={check['totals']} {check['evidence'] or ''}"
                    )
                    if check.get("regression"):
                        outcome_lines.append("    - Regression: " + _evidence().format_regression(check["regression"]))
                    for issue in check["issues"]:
                        outcome_lines.append("    - " + json.dumps(issue).replace("<", r"\u003c"))
                if verification["markdown"]:
                    outcome_lines.append(f"  - Batch report: {verification['markdown']}")
            acceptance = _acceptance(last)
            outcome_lines.append(f"  - Acceptance: {acceptance}")
            if last.get("decisions"):
                decision = last["decisions"][-1]
                outcome_lines.append(f"  - Last decision ({decision['at']}): {decision['reason']}")
            if item["expects_checks"] and acceptance != "accepted":
                risk_lines.append(f"- {item['name']}: acceptance {acceptance}. Review evidence before integration.")
    if not outcome_lines:
        outcome_lines.append("- No workers recorded.")
    if manifest.get("ended_at") is None:
        risk_lines.append("- Task is not finished; usage window remains open.")
    for item in snapshot["outstanding"]:
        reason = f", {item['reason']}" if item["reason"] else ""
        risk_lines.append(
            f"- {item['name']}: {item['status']} (attempts={len(item['attempts'])}"
            f"{reason})"
        )
    if not risk_lines:
        risk_lines.append("- No outstanding or failed workers detected from task state.")
    evidence_lines = [
        f"- Manifest: tmp/pi/tasks/{name}/manifest.json",
        f"- Plan snapshot: tmp/pi/tasks/{name}/plan.json",
        f"- Handoff: tmp/pi/tasks/{name}/handoff.md",
    ]
    if manifest.get("checks_sha256"):
        evidence_lines.append(f"- Checks: tmp/pi/tasks/{name}/checks.json sha256={manifest['checks_sha256']}")
    if manifest.get("codex"):
        evidence_lines.append(f"- Codex rollout: {manifest['codex']}")
    for item in snapshot["workers"]:
        for index, attempt in enumerate(item["attempts"], 1):
            if isinstance(attempt, dict) and attempt.get("log"):
                evidence_lines.append(
                    f"- {item['name']} attempt {index} log: {attempt['log']}"
                )
    initial_git = _load_initial_git_status(snapshot["task_dir"])
    if initial_git is None:
        initial_lines = ["(initial git status was not captured)"]
    else:
        initial_lines = [f"Captured at: {initial_git.get('captured_at')}"]
        if not initial_git.get("available"):
            initial_lines.append("(git status unavailable or not a git checkout at start)")
        else:
            initial_status = initial_git.get("status")
            initial_lines.append(
                _checkout_block(
                    initial_status if isinstance(initial_status, str) else None,
                    "(git status unavailable or not a git checkout at start)",
                )
            )
    current_status = _git_status(root)
    current_lines = [
        "Observed at report time:",
        "",
        _checkout_block(current_status, "(git status unavailable or not a git checkout)"),
    ]
    lines = [
        f"# Task {name}",
        "",
        "## Objective",
        plan.get("objective", ""),
        "",
        "## Summary",
        *status_lines,
        "",
        "## User decisions",
        _editable("user-decisions", regions, default_decisions),
        "",
        "## Checkout changes",
        "### Initial checkout status (captured at start)",
        *initial_lines,
        "",
        "### Current checkout status (observed at report time)",
        *current_lines,
        "",
        "### Change notes",
        _editable("checkout-changes", regions),
        "",
        "## Workers and IDs",
        *worker_lines,
        "",
        "## Verification",
        *outcome_lines,
        "",
        "### Verification notes",
        _editable("verification", regions),
        "",
        "## Risks",
        *risk_lines,
        "",
        "### Risk notes",
        _editable("risks", regions),
        "",
        "## Evidence",
        *evidence_lines,
        "",
        "## Notes",
        _editable("notes", regions),
        "",
    ]
    return "\n".join(lines)


def _cmd_report(root: Path, name: str) -> int:
    snapshot = _snapshot(root, name, repair=True, refresh=True)
    handoff_path = snapshot["task_dir"] / "handoff.md"
    existing = ""
    try:
        if handoff_path.is_file() and not handoff_path.is_symlink():
            existing = handoff_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskError(f"cannot read existing handoff: {exc}") from exc
    rendered = _render_handoff(root, snapshot, existing)
    _atomic_write(handoff_path, rendered.encode("utf-8"))
    for line in _format_status(snapshot):
        print(line)
    print(f"handoff: tmp/pi/tasks/{name}/handoff.md")
    return 0


def _cmd_followup(root: Path, name: str, worker: str, brief_path: str) -> int:
    name = _validate_name(name, "task")
    worker = _validate_name(worker, "worker")
    task_dir = _task_dir(root, name, create=False)
    candidate = Path(brief_path)
    path = candidate if candidate.is_absolute() else root / candidate
    if path.is_symlink() or not path.is_file():
        raise TaskError(f"missing regular brief file: {brief_path}")
    try:
        brief = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaskError(f"cannot read brief file: {exc}") from exc
    if not brief.strip():
        raise TaskError("follow-up brief must be non-empty")
    workers = _load_plan_snapshot(task_dir)["workers"]
    _check_competing_writers(task_dir.parent, name, [w for w in workers if w["name"] == worker])
    _preflight(root, task_dir, existing=True)
    ok, result = _schedule(root, task_dir, worker, "followup", followup_brief=brief)
    if not ok:
        raise TaskError(str(result), code=1)
    print(
        f"followup {name} {worker}: attempt={result['attempt']} "
        f"session_id={result['session_id']} log={result['log']}"
    )
    return 0


def _cmd_resume(root: Path, name: str) -> int:
    name = _validate_name(name, "task")
    snapshot = _snapshot(root, name, repair=True)
    manifest = snapshot["manifest"]
    if manifest.get("ended_at") is not None:
        raise TaskError("task is finished", code=1)
    targets = [
        item for item in snapshot["workers"]
        if item["status"] in ("interrupted", "failed", "provider_failure", "pending",
                              "startup_failure", "startup_permission_failure")
    ]
    if not targets:
        print(f"resume {name}: nothing to resume")
        return 0
    task_dir = snapshot["task_dir"]
    names = {item["name"] for item in targets}
    workers = _load_plan_snapshot(task_dir)["workers"]
    _check_competing_writers(task_dir.parent, name, [w for w in workers if w["name"] in names])
    _preflight(root, task_dir, existing=True)
    failures = 0
    resumed = 0
    for item in targets:
        worker = item["name"]
        kind = "retry" if item["attempts"] else "start"
        ok, result = _schedule(root, task_dir, worker, kind)
        if ok:
            resumed += 1
            print(
                f"resumed {name} {worker}: kind={kind} attempt={result['attempt']} "
                f"session_id={result['session_id']} log={result['log']}"
            )
        elif isinstance(result, str) and "busy" in result:
            print(f"skipped {worker}: {result}")
        else:
            failures += 1
            print(f"error: worker {worker}: {result}", file=sys.stderr)
    if resumed == 0 and failures == 0:
        print(f"resume {name}: no workers resumed (busy)")
    return 1 if failures else 0


def _cmd_phase(root: Path, name: str, phase: str) -> int:
    name = _validate_name(name, "task")
    if phase not in PHASES:
        raise TaskError(f"invalid phase: {phase!r} (expected one of {', '.join(PHASES)})")
    task_dir = _task_dir(root, name, create=False)
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        if manifest.get("ended_at") is not None:
            raise TaskError("task is finished", code=1)
        if phase == "integration" and manifest.get("checks_sha256"):
            plan = _load_plan_snapshot(task_dir)
            _refresh_checks(root, task_dir, manifest, plan)
            pending = [spec["name"] for spec in plan["workers"] if spec.get("checks")
                       and _acceptance(manifest["workers"][spec["name"]]["attempts"][-1]) != "accepted"]
            if pending:
                raise TaskError("integration requires fresh acceptance: " + ", ".join(pending), code=1)
        phases = manifest["phases"]
        if phases and isinstance(phases[-1], dict) and phases[-1].get("name") == phase:
            print(f"phase {name}: {phase} (unchanged)")
            return 0
        phases.append({"name": phase, "started_at": _now()})
        _write_json(task_dir / "manifest.json", manifest)
    print(f"phase {name}: {phase}")
    return 0


def _cmd_finish(root: Path, name: str) -> int:
    name = _validate_name(name, "task")
    task_dir = _task_dir(root, name, create=False)
    with _state_lock(task_dir):
        manifest = _load_manifest(task_dir)
        if manifest.get("ended_at") is not None:
            raise TaskError("task already finished", code=1)
        _repair_stale_locked(root, task_dir, manifest)
        running = [
            worker
            for worker, info in manifest["workers"].items()
            if any(isinstance(a, dict) and a.get("ended_at") is None for a in info["attempts"])
        ]
        if running:
            raise TaskError(
                f"cannot finish: worker(s) still running: {', '.join(sorted(running))}",
                code=1,
            )
        manifest["ended_at"] = _now()
        _write_json(task_dir / "manifest.json", manifest)
    print(f"finished {name}")
    print(f"started_at: {manifest.get('started_at')}")
    print(f"ended_at: {manifest.get('ended_at')}")
    if manifest.get("codex"):
        print(f"codex: {manifest['codex']}")
    if manifest.get("codex_thread_id"):
        print(f"codex_thread_id: {manifest['codex_thread_id']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pi-task", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="create a task and dispatch all workers")
    start.add_argument("name")
    start.add_argument("--plan", required=True, metavar="FILE")
    for command in ("status", "wait", "report", "resume", "finish", "verify"):
        child = sub.add_parser(command)
        child.add_argument("name")
    decide = sub.add_parser("decide", help="record coordinator review of the latest worker attempt")
    decide.add_argument("name")
    decide.add_argument("worker")
    decide.add_argument("decision", choices=("accepted", "changes_requested"))
    decide.add_argument("--reason", required=True)
    decide.add_argument("--ack-review", action="store_true", help="acknowledge reviewed diagnostics")
    followup = sub.add_parser("followup", help="send a follow-up brief to a worker")
    followup.add_argument("name")
    followup.add_argument("worker")
    followup.add_argument("--brief", required=True, metavar="FILE")
    phase = sub.add_parser("phase", help="record a phase change point")
    phase.add_argument("name")
    phase.add_argument("phase")
    runner = sub.add_parser("__run")
    runner.add_argument("name")
    runner.add_argument("worker")
    runner.add_argument("attempt", type=int)
    runner.add_argument("lock_fd", type=int)
    args = parser.parse_args(argv)
    try:
        root = Path.cwd().resolve(strict=True)
        if args.command in ("start", "resume", "followup"):
            # Serialize preflight through launch, never the detached work.
            with _state_lock(_tasks_dir(root, create=args.command == "start")):
                if args.command == "start":
                    return _cmd_start(root, args.name, args.plan)
                if args.command == "followup":
                    return _cmd_followup(root, args.name, args.worker, args.brief)
                return _cmd_resume(root, args.name)
        if args.command == "status":
            return _cmd_status(root, args.name)
        if args.command == "wait":
            return _cmd_wait(root, args.name)
        if args.command == "verify":
            return _cmd_verify(root, args.name)
        if args.command == "decide":
            return _cmd_decide(root, args.name, args.worker, args.decision, args.reason, args.ack_review)
        if args.command == "report":
            return _cmd_report(root, args.name)
        if args.command == "phase":
            return _cmd_phase(root, args.name, args.phase)
        if args.command == "finish":
            return _cmd_finish(root, args.name)
        if args.command == "__run":
            return _run_worker(root, args.name, args.worker, args.attempt, args.lock_fd)
    except TaskError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
