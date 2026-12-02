#!/usr/bin/env python3
import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sys
import tempfile
import traceback
from contextlib import contextmanager, suppress
from dataclasses import asdict
from pathlib import Path, PureWindowsPath
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit
from uuid import uuid4

import websockets

# The worker can be started directly as a script from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.app.pi_worker_protocol import (
    ACK as PI_ACK, CLEANED as PI_CLEANED, CLEANUP as PI_CLEANUP, CLEANUP_FAILED as PI_CLEANUP_FAILED,
    MAX_CLEANUP_ERROR_LEN, MAX_QUESTIONS, MAX_QUESTION_LEN, PROGRESS as PI_PROGRESS,
    QUESTION as PI_QUESTION, RESULT as PI_RESULT, ROSTER as PI_ROSTER, SHA as PI_SHA,
    PI_UNITY_STOP as PI_STOP, STOP_CHECKPOINTED as PI_STOP_CHECKPOINTED,
    STOPPED_CHECKPOINTED as PI_STOPPED_CHECKPOINTED,
    SUBPROTOCOL as PI_SUBPROTOCOL, TIMEOUT_CHECKPOINTED as PI_TIMEOUT_CHECKPOINTED,
    VERSION as PI_VERSION, correlation, github_repository, sanitize_worker_text, valid_assignment,
    valid_cleanup, valid_id, valid_safe_link, valid_stop, valid_stopped_result,
)
from pi_adapter import PiConfig, PiError, run_pi, valid_pi_session_id
from backend.app.progress import progress_prompt
from backend.app.runner import cli_session_id, resume_command, valid_session_id
from backend.app.usage import FIELDS, extract_usage, recent_kimi_session, recent_kimi_usage, zcode_usage

RATE_LIMIT_RE = re.compile(r"rate.?limit|usage.?limit|quota exceeded|\b429\b|try again later", re.I)
# A plain text line has to read like a CLI error report before it is checked for a limit.
ERROR_LINE_RE = re.compile(
    r"^(?:\W{0,3}|\[[^\]\n]{1,40}\]\s*|\d{2}:\d{2}(?::\d{2})?\W{1,3})"
    r"(?:error|api\s*error|fatal|exception|traceback|uncaught|rate.?limit|usage.?limit|quota|too\s+many\s+requests|reconnecting|retrying)\b",
    re.I,
)
RATE_LIMIT_TAIL_LINES = 20
KIMI_NODE = Path("/mnt/c/Program Files/nodejs/node.exe")
KIMI_ENTRY = Path("/mnt/e/WSL/ZelyaKimiWindows/node_modules/@moonshot-ai/kimi-code/dist/main.mjs")
ZCODE_NODE = Path("/mnt/c/Program Files/nodejs/node.exe")
PR_DETAILS_FILE = "orchestrator-pr.json"
TASK_BRANCH = re.compile(r"(?:Agent-Orchestrator/(?:[A-Za-z0-9]+-\d+|task-\d+)|feat/task-\d+)")
PR_DETAILS_CONTRACT = (
    '{"purpose": string, "changes": string[], "implementation": string[], '
    '"before": string, "after": string, "validation": string[], "review_focus": string[]}'
)
PI_FAILURE_REASONS = frozenset({"timeout", "provider", "aborted", "unknown"})
PI_PHASE_ERROR_LIMIT = 500
log = logging.getLogger(__name__)


def configure_worker_logging() -> None:
    """Send worker logs to stderr so a nohup redirect captures them.

    The daemon is started with stdout/stderr redirected and no logging config,
    so an unconfigured logger would drop the traceback. Idempotent.
    """
    if log.handlers:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def pi_phase_failure_error(phase: str, exc: BaseException, limit: int = PI_PHASE_ERROR_LIMIT) -> str:
    """Bounded wire summary. The reason code stays sanitized; this carries the cause."""
    return sanitize_worker_text(
        f"Pi Unity phase failed: {phase}: {type(exc).__name__}: {exc}", limit,
    )


def log_pi_phase_failure(kind: str, phase: str, run_id: str, exc: BaseException) -> None:
    """ERROR log of frames and a sanitized message. Raw subprocess output stays out."""
    frames = traceback.extract_tb(exc.__traceback__)
    locations = ", ".join(f"{frame.filename}:{frame.lineno}" for frame in frames[-8:]) or "none"
    log.error(
        "Pi Unity %s failed phase=%s run_id=%s type=%s frames=%s error=%s",
        kind, phase, run_id, type(exc).__name__, locations,
        sanitize_worker_text(f"{type(exc).__name__}: {exc}"),
    )


def pi_failure_reason(*, result=None, exc=None) -> str:
    """Map a Unity Pi terminal signal to a sanitized wire reason.

    The reason is derived from the process/model signal (timeout, abort, model
    error), never from a timeout duration or local diagnostics. Anything else
    collapses to ``unknown`` so raw provider/Git/Pi text never crosses the wire.
    """
    if isinstance(exc, PiError) and exc.reason == "timeout":
        return "timeout"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if result is not None:
        if getattr(result, "stop_reason", None) == "aborted":
            return "aborted"
        if getattr(result, "error", None):
            return "provider"
    return "unknown"


def sanitize_pi_failure_reason(value) -> str:
    return value if isinstance(value, str) and value in PI_FAILURE_REASONS else "unknown"


def parse_pi_questions(text: str) -> list[str] | None:
    """Parse a Unity Pi blocking-question result into bounded, stripped strings.

    Only ``{"questions": ["..."]}`` is accepted; anything else (summary text,
    invalid JSON, wrong shape, overlong/empty items) returns ``None`` so the
    raw model output is never put on the wire.
    """
    try:
        value = json.loads(text.strip())
    except (ValueError, AttributeError):
        return None
    if not isinstance(value, dict) or set(value) != {"questions"}:
        return None
    questions = value.get("questions")
    if not isinstance(questions, list) or not 1 <= len(questions) <= MAX_QUESTIONS:
        return None
    cleaned = []
    for question in questions:
        if not isinstance(question, str) or not question.strip() or len(question) > MAX_QUESTION_LEN:
            return None
        cleaned.append(question.strip())
    return cleaned


def pi_question_contract(text: str) -> bool:
    """Whether raw Pi output claims the blocking-question contract.

    ``parse_pi_questions`` returns ``None`` both for an ordinary summary and for
    an unusable ``{"questions": ...}`` payload. The caller needs the difference:
    a recognisable-but-invalid contract must fail the run before Unity, commit or
    push instead of being published as an ordinary success.
    """
    try:
        value = json.loads(text.strip())
    except (ValueError, AttributeError):
        return False
    return isinstance(value, dict) and "questions" in value


def pi_question_link(guard, branch_name: str) -> str | None:
    """Build a safe, non-local link for a blocking question.

    The link is derived only from the validated repository guard and task
    branch; it never contains a worktree path, diff, credential or provider text.
    """
    if not isinstance(guard, dict) or not isinstance(branch_name, str):
        return None
    repo = guard.get("repo")
    link = f"https://github.com/{repo}/tree/{branch_name}"
    return link if valid_safe_link(link) else None


PI_CAPABILITY_HEADER = "X-Pi-Worker-Capabilities"
PI_CAPABILITY_TOKENS = "question,progress,timeout_checkpointed,stop_checkpointed,cleanup"
PI_SOFT_STOP_GRACE = 30.0

PI_IDS = ("version", "run_id", "request_id", "task_id")


def pi_message_ids(message) -> dict[str, Any] | None:
    """Strictly validated correlation identity of a Pi wire message.

    ``True == 1`` in Python, so equality alone would let a corrupted or replayed
    identity (``task_id=True``, ``version=True``) confirm a durable result. The
    types are checked explicitly and every field must be a valid value; anything
    else returns ``None`` so the caller fails closed.
    """
    if not isinstance(message, dict) or any(key not in message for key in PI_IDS):
        return None
    if type(message["version"]) is not int or message["version"] != PI_VERSION:
        return None
    if not valid_id(message["run_id"]) or not valid_id(message["request_id"]):
        return None
    if type(message["task_id"]) is not int or message["task_id"] <= 0:
        return None
    return {key: message[key] for key in PI_IDS}


def pi_ids_equal(stored: Any, ids: dict[str, Any]) -> bool:
    """Whether a stored journal carries exactly these identities and types."""
    if not isinstance(stored, dict):
        return False
    return all(key in stored and type(stored[key]) is type(value) and stored[key] == value
               for key, value in ids.items())


def split_nul_paths(value: str) -> list[str]:
    """Split ``git ... -z`` output into non-empty, relative repo paths."""
    return [part for part in value.split("\0") if part]


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def pi_index_digest(listing: str) -> str:
    """Stable digest of the index entries (mode, blob, stage, path) Git reports.

    The worktree fingerprint hashes file *contents*; this digest additionally
    covers what the index holds, so restaging a path or changing its mode is a
    detectable change even when the porcelain status string does not move.
    """
    return hashlib.sha256((listing or "").encode("utf-8", "surrogateescape")).hexdigest()


# Fail-closed commit path policy for a checkpointed Pi run.
#
# The trusted Pi contract (the repository/base guard) declares *where* a run may
# publish, never *which new paths* it may create. The checkpoint fingerprint is
# therefore not a permission to publish everything a run left behind: only
# paths Git already tracks at the base commit may be committed automatically.
# Every path that can reach a commit is validated against safe relative-path
# rules plus a deny list for tracker exports, credentials and local/generated
# files. Anything else stops the commit with a local operator blocker and the
# worktree, index and files are left untouched.
PI_ALLOWED_STAGED_STATUSES = frozenset({"M", "D", "T"})
PI_MAX_COMMIT_PATH_LEN = 1024
PI_LOCAL_UNTRACKED_DIRS = frozenset({
    ".idea", ".vs", "build", "builds", "library", "logs", "memorycaptures",
    "obj", "recordings", "temp", "usersettings",
})
PI_DENIED_PATH_PATTERNS = (
    re.compile(r"(?:^|/)[^/]*yougile[^/]*$", re.I),
    re.compile(r"(?:^|/)[^/]*(?:tracker|chat)[-_ ]?export[^/]*$", re.I),
    re.compile(r"(?:^|/)\.env(?:$|\.[^/]*$)", re.I),
    re.compile(r"(?:^|/)[^/]*\.(?:pem|key|pfx|p12|keystore|jks|ppk)$", re.I),
    re.compile(r"(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)[^/]*$", re.I),
    re.compile(r"(?:^|/)(?:credentials|secrets)\.(?:json|ya?ml|toml|ini|txt)$", re.I),
    re.compile(r"(?:^|/)orchestrator-pr\.json$", re.I),
    re.compile(r"(?:^|/)\.pi-runs(?:$|/)", re.I),
)


def safe_pi_path(name) -> bool:
    """True only for a relative in-repository path Git reported for a worktree."""
    if not isinstance(name, str) or not name or len(name) > PI_MAX_COMMIT_PATH_LEN:
        return False
    if name.startswith("/") or "\\" in name or ":" in name or any(ord(char) < 32 for char in name):
        return False
    return all(segment and segment not in {".", ".."} and segment.lower() != ".git"
               for segment in name.split("/"))


def pi_local_path(name: str) -> bool:
    """True for generated/local folders that must never be committed."""
    return isinstance(name, str) and name.split("/")[0].lower() in PI_LOCAL_UNTRACKED_DIRS


def pi_denied_path(name: str) -> bool:
    """True for tracker exports, credential files and worker service files."""
    return isinstance(name, str) and any(pattern.search(name) for pattern in PI_DENIED_PATH_PATTERNS)


def pi_path_violation(status: str, name: str) -> str | None:
    """Fail-closed reason a staged or untracked path must not be committed."""
    if not safe_pi_path(name):
        return "unsafe path"
    if pi_denied_path(name):
        return "denied tracker/secret/local path"
    if pi_local_path(name):
        return "local generated path"
    if status not in PI_ALLOWED_STAGED_STATUSES:
        return "not tracked at the base commit"
    return None


def pi_soft_deadline(timeout: float) -> float:
    """Deadline that leaves a short, safe window before the hard Pi timeout.

    The worker asks ``run_pi`` to stop at this boundary instead of racing the
    hard deadline, while ``PiConfig.timeout`` keeps the final process guard.
    """
    grace = min(PI_SOFT_STOP_GRACE, max(1.0, timeout * 0.05))
    return max(0.5, timeout - grace)


def read_proc_stat(path: Path) -> dict[str, Any] | None:
    """Parse ``/proc/<pid>/stat`` into state, pgrp, session and starttime.

    The command name can contain spaces and parentheses, so the fields are split
    only after the last ``)``. Field 22 of the full stat line (index 19 after the
    command name) is the process start time in clock ticks.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    right = text.rfind(")")
    if right < 0:
        return None
    fields = text[right + 1:].split()
    if len(fields) < 20:
        return None
    try:
        return {
            "state": fields[0],
            "pgrp": int(fields[2]),
            "session": int(fields[3]),
            "starttime": int(fields[19]),
        }
    except (ValueError, IndexError):
        return None


def scan_process_group(proc_root: Path, pgid: int) -> dict[int, dict[str, Any]]:
    """Return every live ``/proc`` process whose process group equals ``pgid``."""
    members: dict[int, dict[str, Any]] = {}
    if not proc_root.is_dir():
        return members
    try:
        entries = list(proc_root.iterdir())
    except FileNotFoundError:
        return members
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = read_proc_stat(entry / "stat")
        except (FileNotFoundError, ProcessLookupError):
            continue
        if stat is not None and stat["pgrp"] == pgid:
            members[int(entry.name)] = stat
    return members


async def posix_tree_proof(ident: Any, *, proc_root: Path, own_pgrp: int,
                           poll_seconds: float = 5.0, allow_kill: bool = False,
                           killpg: Any = None) -> dict[str, Any] | None:
    """Prove a recorded POSIX Pi process group has no living members.

    ``allow_kill=True`` is permitted only for the live per-attempt containment
    identity: surviving group members are sent ``SIGKILL`` and re-scanned for up
    to ``poll_seconds``. Journal-derived identities never kill a possibly reused
    process group; if a living member remains, the proof fails closed. Reused
    leader pids, the worker's own group, missing ``/proc`` and persistent
    survivors all fail closed with ``None``.
    """
    if not isinstance(ident, dict):
        return None
    pid, pgid, sid = ident.get("pid"), ident.get("pgid"), ident.get("sid")
    starttime = ident.get("starttime")
    run_id, request_id = ident.get("run_id"), ident.get("request_id")
    if type(pid) is not int or type(pgid) is not int or type(sid) is not int or type(starttime) is not int:
        return None
    if not isinstance(run_id, str) or not run_id or not isinstance(request_id, str) or not request_id:
        return None
    if pgid <= 1 or pgid == own_pgrp:
        return None
    if not proc_root.is_dir():
        return None
    try:
        leader = read_proc_stat(proc_root / str(pid) / "stat")
    except OSError:
        return None
    if leader is not None and leader["starttime"] != starttime:
        return None

    async def living() -> dict[int, dict[str, Any]]:
        members = await asyncio.to_thread(scan_process_group, proc_root, pgid)
        return {process_id: stat for process_id, stat in members.items()
                if stat["state"] != "Z"}

    async def survivors() -> dict[int, dict[str, Any]] | None:
        try:
            return await living()
        except OSError:
            return None

    proof = {"pgid": pgid, "sid": sid, "pid": pid, "starttime": starttime,
             "run_id": run_id, "request_id": request_id,
             "verified": "zero-live-processes"}
    survivors_now = await survivors()
    if survivors_now is None:
        return None
    if not survivors_now:
        return proof
    if not allow_kill:
        return None
    if killpg is None:
        killpg = getattr(os, "killpg", None)
        if killpg is None:
            return None
    with suppress(ProcessLookupError):
        killpg(pgid, getattr(signal, "SIGKILL", 9))
    deadline = asyncio.get_running_loop().time() + poll_seconds
    while True:
        survivors_now = await survivors()
        if survivors_now is None:
            return None
        if not survivors_now:
            return proof
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(0.05)


def read_pr_details(path: Path) -> dict[str, Any]:
    """Read the implementation summary that becomes the public pull request body."""
    invalid = f"Файл {path.name} не соответствует контракту {PR_DETAILS_CONTRACT}: "
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Файл {path.name} не читается как JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(invalid + "нужен JSON-объект")
    result: dict[str, Any] = {}
    for key in ("purpose", "before", "after"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(invalid + f"{key} должен быть непустой строкой")
        result[key] = value.strip()
    for key in ("changes", "implementation"):
        items = data.get(key)
        if not isinstance(items, list) or not items or not all(isinstance(item, str) and item.strip() for item in items):
            raise RuntimeError(invalid + f"{key} должен быть непустым списком строк")
        result[key] = [item.strip() for item in items]
    for key in ("validation", "review_focus"):
        items = data.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
            raise RuntimeError(invalid + f"{key} должен быть списком непустых строк")
        result[key] = [item.strip() for item in items]
    return result


def markdown_list(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def format_pr_body(
    details: dict[str, Any], task_id: int, unity_status: str, stat: str,
    external_issue_key: str = "", external_issue_url: str = "",
) -> str:
    sections = [
        f"## Цель\n\n{details['purpose']}",
        f"## Что сделано\n\n{markdown_list(details['changes'])}",
        f"## Как реализовано\n\n{markdown_list(details['implementation'])}",
        f"## Было\n\n{details['before']}",
        f"## Стало\n\n{details['after']}",
        f"## Проверка\n\n{markdown_list([unity_status, *details['validation']])}",
        f"## Область изменений\n\n```text\n{stat.strip() or 'Нет изменений относительно origin/main.'}\n```",
    ]
    if details["review_focus"]:
        sections.append(f"## На что обратить внимание при ревью\n\n{markdown_list(details['review_focus'])}")
    source = external_issue_key or "Исходная задача"
    if external_issue_url:
        source = f"[{source}]({external_issue_url})"
    elif not external_issue_key:
        source = ""
    footer = " · ".join(filter(None, [source, f"Задача оркестратора №{task_id}"]))
    sections.append(f"---\n\n{footer}")
    return "\n\n".join(sections)


def kimi_launcher() -> list[str]:
    if os.name != "nt" and KIMI_NODE.is_file() and KIMI_ENTRY.is_file():
        return [str(KIMI_NODE), windows_path(KIMI_ENTRY)]
    return [shutil.which("kimi") or "kimi"]


def windows_path(path: Path) -> str:
    text = path.as_posix()
    if text.startswith("/mnt/") and len(text) > 6 and text[6] == "/":
        return f"{text[5].upper()}:\\{text[7:].replace('/', '\\')}"
    return str(path)


def make_gitfile_portable(path: Path) -> None:
    drive = PureWindowsPath(windows_path(path)).drive
    gitfile = path / ".git"
    if os.name == "nt" or not drive or not gitfile.is_file():
        return
    prefix, _, location = gitfile.read_text(encoding="utf-8").strip().partition(": ")
    git_dir = Path(location)
    if prefix != "gitdir" or not git_dir.is_absolute() or PureWindowsPath(windows_path(git_dir)).drive != drive:
        return
    # Windows Git reads this link while WSL Git still manages the worktree via its backlink.
    relative = Path(os.path.relpath(git_dir, path)).as_posix()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path, delete=False) as temp:
        temp_path = Path(temp.name)
    try:
        temp_path.write_text(f"gitdir: {relative}\n", encoding="utf-8")
        temp_path.replace(gitfile)
    finally:
        temp_path.unlink(missing_ok=True)


WINDOWS_GIT_FALLBACKS = (
    "/mnt/c/Program Files/Git/cmd/git.exe",
    "/mnt/c/Program Files (x86)/Git/cmd/git.exe",
)


def windows_style_path(text: str) -> bool:
    """Whether Git reported a drive-letter path such as ``D:/work/pi-task-1``."""
    drive = PureWindowsPath(text).drive
    return len(drive) == 2 and drive[0].isalpha() and drive[1] == ":"


def same_worktree_path(location: str, path: Path) -> bool:
    """Whether a ``git worktree list`` location denotes the expected local path.

    Windows Git prints ``D:/...`` locations, which a WSL (POSIX) host would read
    as a relative name and never match. A drive-letter location is therefore
    compared through ``windows_path`` instead of ``Path.resolve()``. A location
    that does not convert to exactly the expected path stays a mismatch, so a
    foreign worktree is never adopted by the cleanup.
    """
    if not windows_style_path(location):
        return Path(location).resolve() == path
    if os.name == "nt":
        with suppress(OSError):
            if Path(location).resolve() == path:
                return True
    expected = windows_path(path)
    return windows_style_path(expected) and (
        PureWindowsPath(location).as_posix().casefold() == PureWindowsPath(expected).as_posix().casefold()
    )


def windows_git_executable() -> str | None:
    """Windows Git for a worktree registered by Windows Git under WSL.

    Only valid once ``git worktree list`` confirmed a drive-letter location for
    the task worktree: the WSL Git cannot read such a gitdir backlink. ``None``
    means Windows Git is unavailable and the caller has to fail closed rather
    than fall back to the WSL Git.
    """
    if os.name == "nt":
        return shutil.which("git")
    found = shutil.which("git.exe")
    if found:
        return found
    for candidate in WINDOWS_GIT_FALLBACKS:
        if Path(candidate).is_file():
            return candidate
    return None


def cleanup_needs_windows_git(windows_style: bool) -> bool:
    """A confirmed Windows-registered worktree needs Windows Git on a WSL worker."""
    return windows_style and os.name != "nt"


def rate_limited_line(text: str) -> bool:
    """Whether an output line reports a spent subscription limit.

    Only error reports count: a JSON event that carries an error, or a text line that
    reads like an error report. Agent prose and tool results may mention limits without
    hitting one.
    """
    if not RATE_LIMIT_RE.search(text):
        return False
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return ERROR_LINE_RE.match(stripped) is not None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    kind = f"{data.get('type', '')} {data.get('subtype', '')}".lower()
    return data.get("is_error") is True or "error" in kind or "failed" in kind or "error" in data


def limited_in_tail(lines: list[str]) -> bool:
    # JSON keeps its event rule even here, so a failed run that ends with a non-error
    # event quoting a document is not mistaken for a limit.
    for line in lines[-RATE_LIMIT_TAIL_LINES:]:
        if rate_limited_line(line) if line.lstrip().startswith("{") else RATE_LIMIT_RE.search(line):
            return True
    return False


def kimi_environment(config: dict[str, Any]) -> dict[str, str]:
    environment = {"CI": "1", "NO_COLOR": "1", "KIMI_CODE_NO_AUTO_UPDATE": "1"}
    effort = str(config.get("reasoning_effort") or "").strip().lower()
    if effort == "medium":
        effort = "high"
    if effort in {"low", "high", "max"}:
        environment["KIMI_MODEL_THINKING_EFFORT"] = effort
    return environment


def kimi_command(config: dict[str, Any], prompt: str) -> list[str]:
    args = [*kimi_launcher(), "--output-format", "stream-json"]
    model = str(config.get("model") or "").strip()
    if model:
        args += ["-m", model]
    args += ["-p", prompt]
    return args


def zcode_launcher() -> list[str]:
    found = shutil.which("zcode")
    if found:
        return [found]
    node = Path(r"C:\Program Files\nodejs\node.exe") if os.name == "nt" else ZCODE_NODE
    pattern = Path.home().glob("AppData/Local/Programs/ZCode/resources/glm/zcode.cjs") if os.name == "nt" else Path("/mnt/c/Users").glob("*/AppData/Local/Programs/ZCode/resources/glm/zcode.cjs")
    entries = [path for path in pattern if path.is_file()]
    if node.is_file() and entries:
        return [str(node), windows_path(max(entries, key=lambda path: path.stat().st_mtime))]
    return ["zcode"]


def zcode_command(prompt: str) -> list[str]:
    return [*zcode_launcher(), "-p", prompt, "--mode", "yolo", "--no-color"]


def zcode_environment() -> dict[str, str]:
    environment = {"CI": "1", "NO_COLOR": "1"}
    launcher = zcode_launcher()
    if len(launcher) != 2:
        return environment
    entry = Path(launcher[1])
    resources = entry.parent.parent
    environment["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = str(resources / "config" / "provider" / "zcode-builtin.json")
    environment["ZCODE_CREDENTIALS_FILE"] = str(Path.home() / ".zcode" / "cli" / "credentials.json")
    return environment


class UnityCompilationError(RuntimeError):
    pass


class PiQuestionUnavailable(RuntimeError):
    """The prior Pi question checkpoint cannot be consumed for this resume."""


class PiTimeoutUnavailable(RuntimeError):
    """The prior Pi timeout checkpoint cannot be consumed for this resume."""


class PiStopUnavailable(RuntimeError):
    """The prior operator-stop checkpoint cannot be consumed for this resume."""


class PiOperatorStop(Exception):
    """Operator Stop won the Pi window after the runner finished its own shutdown."""


class PiAttemptStop:
    """One Stop arm for the assignment currently executing on this connection.

    Permission comes from that assignment's ``accept``, not from the connection
    header. A frame has to match the attempt's full correlation. A repeat does
    not arm a second stop, and a frame for another attempt (including the same
    ``run_id`` with an older ``request_id``) is ignored. ``close`` ends the Pi
    window so a later frame cannot affect Unity, commit or push.
    """

    def __init__(self, ids: dict[str, Any], accept: Any) -> None:
        self.ids = dict(ids)
        tokens = accept if isinstance(accept, (list, tuple, set, frozenset)) else ()
        self.enabled = PI_STOP_CHECKPOINTED in tokens
        self.event = asyncio.Event()
        self.requested = False
        self.closed = False

    def request(self, message: Any) -> bool:
        if self.closed or not self.enabled or self.requested or not valid_stop(message):
            return False
        got = pi_message_ids(message)
        if got is None or not pi_ids_equal(self.ids, got):
            return False
        self.requested = True
        self.event.set()
        return True

    def close(self) -> None:
        self.closed = True


class PiPathPolicyError(RuntimeError):
    """Fail-closed blocker: the Pi change set needs an operator decision."""


class UnityWorker:
    def __init__(self, args: argparse.Namespace) -> None:
        self.server = args.server
        self.token = args.token
        self.repo = Path(args.repo).resolve()
        self.worktrees = Path(args.worktrees).resolve()
        self.unity = args.unity
        self.pi_config = getattr(args, "pi_config", None)
        self.websocket: Any = None
        self.stopping = False
        self.unity_queue = asyncio.Lock()
        self.jobs: dict[int, asyncio.Task[Any]] = {}
        self._pi_containment: dict[tuple[str, str], Any] = {}
        self._pi_attempt_stop: PiAttemptStop | None = None
        # Set only after a Stop attempt has ended containment and is emitting
        # its single terminal. connect_pi waits out that tail instead of
        # rejecting the next ASSIGN.
        self._pi_slot_free = False
        self.proc_root = Path("/proc")

    async def send(self, message: dict[str, Any]) -> None:
        if self.websocket:
            await self.websocket.send(json.dumps(message, ensure_ascii=False))

    async def log(self, task_id: int, text: str) -> None:
        print(text, end="", flush=True)
        await self.send({"type": "LOG_CHUNK", "task_id": task_id, "chunk": text, "format": "activity"})

    async def execute(self, command: list[str], cwd: Path | None = None, *, env: dict[str, str] | None = None) -> tuple[int, str]:
        process = await self.start_process(command, cwd=cwd, env=env)
        output_task = asyncio.create_task(process.communicate())
        try:
            output, _ = await asyncio.shield(output_task)
        except asyncio.CancelledError:
            await self.stop_process_tree(process)
            await self.finish_consumer(output_task)
            raise
        return process.returncode or 0, output.decode("utf-8", errors="replace")

    async def checked(self, command: list[str], cwd: Path | None = None) -> str:
        code, output = await self.execute(command, cwd)
        if code:
            raise RuntimeError(f"{' '.join(command)} завершился с кодом {code}:\n{output}")
        return output

    async def prepare_worktree(self, task_id: int, branch: str) -> Path:
        # feat/task-N is kept for tasks whose branch was created under the old naming.
        if not TASK_BRANCH.fullmatch(branch):
            raise ValueError("Некорректное имя ветки")
        path = self.worktrees / f"task-{task_id}"
        await self.checked(["git", "fetch", "origin", "main"], self.repo)
        if not path.exists():
            self.worktrees.mkdir(parents=True, exist_ok=True)
            code, _ = await self.execute(["git", "show-ref", "--verify", f"refs/heads/{branch}"], self.repo)
            if code == 0:
                await self.checked(["git", "branch", "-D", branch], self.repo)
            await self.checked(["git", "worktree", "add", "-b", branch, str(path), "origin/main"], self.repo)
        else:
            if not (path / ".git").is_file():
                raise RuntimeError(f"Каталог {path} существует без метаданных Git worktree. Файлы сохранены.")
            code, checkout = await self.execute(
                ["git", "rev-parse", "--show-toplevel", "--symbolic-full-name", "HEAD"], path,
            )
            root, _, ref = checkout.strip().partition("\n")
            if code or ref != f"refs/heads/{branch}" or Path(root.rstrip("\r")).resolve() != path:
                raise RuntimeError(f"Каталог {path} не является рабочей копией ветки {branch}. Файлы сохранены.")
        make_gitfile_portable(path)
        await self.prepare_library(path)
        return path

    async def prepare_library(self, path: Path) -> None:
        (path / "Library").mkdir(parents=True, exist_ok=True)

    @contextmanager
    def unity_mutex(self):
        lock_path = self.worktrees / ".unity.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                if not lock.read(1):
                    lock.write(b"0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(lock, fcntl.LOCK_UN)

    def unity_command(self, path: Path, log_path: Path | None = None) -> list[str]:
        return [
            self.unity, "-batchmode", "-quit", "-projectPath", windows_path(path),
            "-logFile", windows_path(log_path or path / "unity-build.log"),
        ]

    async def run_unity(self, path: Path, task_id: int) -> str:
        if not self.unity:
            return "Unity Editor не настроен; сборка не запускалась."
        async def check_project():
            async with self.unity_queue:
                with self.unity_mutex():
                    return await self.execute(self.unity_command(path))

        code, output = await check_project()
        if (code and self.unity.lower().endswith(".exe")
                and "another unity instance is running with this project open" in output.lower()):
            await self.log(task_id, f"Проект {windows_path(path)} открыт в Unity. Закрываю окно; "
                           "если появится запрос сохранения, ответьте в редакторе в течение двух минут.\n")
            script = Path(__file__).with_name("close_unity_window.ps1").read_text(encoding="ascii")
            argument = windows_path(path).replace("'", "''")
            command = f"& {{\n{script}\n}} -ProjectPath '{argument}'"
            encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
            shell = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
            close_code, _ = await self.execute([shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded])
            if close_code:
                raise RuntimeError(f"Unity не подтвердила закрытие окна {windows_path(path)}. "
                                   "Проверьте диалог сохранения и закройте окно проекта.")
            code, output = await check_project()
        if code and "scripts have compiler errors" in output.lower():
            errors = {}
            log_path = path / "unity-build.log"
            if log_path.is_file():
                with log_path.open(encoding="utf-8", errors="replace") as log:
                    for line in log:
                        if re.search(r"\berror CS\d+:", line):
                            errors[line.strip()[:1000]] = None
                            if len(errors) >= 20:
                                break
            raise UnityCompilationError("\n".join(["Unity: Scripts have compiler errors.", *errors,
                                                   f"Полный журнал: {log_path}"]))
        if code:
            raise RuntimeError(f"Unity batchmode завершился с кодом {code}: {output}")
        return "Unity batchmode завершился успешно."

    def command(self, config: dict[str, Any], prompt: str, path: Path) -> list[str]:
        cli, model, custom = config.get("cli", "custom"), config.get("model", ""), config.get("command")
        if custom:
            parts = shlex.split(custom, posix=os.name != "nt")
            parts = [part[1:-1] if os.name == "nt" and len(part) > 1 and part[0] == part[-1] == '"' else part for part in parts]
            values = {"prompt": prompt, "model": model, "artifact_dir": str(path)}
            args = [part.format_map(values) for part in parts]
            if not any("{prompt}" in part for part in parts):
                args.append(prompt)
            return args
        if cli == "claude":
            args = ["claude", "-p", prompt, "--output-format", "json"]
        elif cli == "codex":
            args = ["codex", "exec", "--json", prompt]
        elif cli == "kimi":
            return kimi_command(config, prompt)
        elif cli == "zcode":
            return zcode_command(prompt)
        elif cli == "gemini":
            args = ["gemini", "-p", prompt]
        elif cli == "aider":
            args = ["aider", "--message", prompt, "--yes-always"]
        else:
            raise ValueError("Для Custom CLI укажите command")
        if model:
            args += ["--model", model]
        effort = str(config.get("reasoning_effort") or "").strip()
        if cli == "codex" and effort:
            args += ["-c", f'model_reasoning_effort="{effort}"']
        return args

    async def terminate_process(self, process: asyncio.subprocess.Process, timeout: float = 5) -> None:
        if process.returncode is not None:
            return
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await asyncio.wait_for(process.wait(), timeout)

    async def start_process(self, command: list[str], **kwargs: Any) -> asyncio.subprocess.Process:
        launch = asyncio.create_task(asyncio.create_subprocess_exec(
            *command, **kwargs, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=os.name == "posix",
        ))
        try:
            return await asyncio.shield(launch)
        except asyncio.CancelledError:
            with suppress(OSError):
                process = await launch
                await self.stop_process_tree(process)
                await asyncio.wait_for(process.communicate(), timeout=5)
            raise

    async def stop_process_tree(self, process: asyncio.subprocess.Process) -> None:
        if os.name == "posix":
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                with suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=2)
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(process.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        await self.terminate_process(process)

    async def finish_consumer(self, consumer: asyncio.Task[Any], timeout: float = 5) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(consumer), timeout)
        except TimeoutError:
            consumer.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

    async def kimi_usage_location(self, command: list[str], path: Path, env: dict[str, str]) -> tuple[Path, PureWindowsPath | Path]:
        if os.name != "nt" and command and command[0] == str(KIMI_NODE):
            try:
                code, home = await self.execute([
                    command[0], "-p",
                    "process.env.KIMI_CODE_HOME || require('node:path').join(require('node:os').homedir(), '.kimi-code')",
                ], path, env=env)
                if code == 0 and home.strip():
                    code, mounted_home = await self.execute(["wslpath", "-u", home.strip()])
                    if code == 0 and mounted_home.strip():
                        return Path(mounted_home.strip()), PureWindowsPath(windows_path(path))
            except OSError:
                pass
        return Path(env.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code"), path

    async def run_agent(
        self, task_id: int, path: Path, config: dict[str, Any], prompt: str, timeout: int,
        run_id: int | None = None, publish_usage: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        *, resume_session_id: str | None = None,
    ) -> dict[str, Any]:
        async def publish(text: str) -> None:
            await self.log(task_id, text)

        async with progress_prompt(prompt, path, publish) as prompt:
            return await self._run_cli(task_id, path, config, prompt, timeout, run_id, publish_usage, resume_session_id)

    def save_kimi_session(self, task_id: int, run_id: int, config: dict[str, Any], session_id: str) -> None:
        self.worktrees.mkdir(parents=True, exist_ok=True)
        checkpoint = self.worktrees / f".task-{task_id}-kimi-session.json"
        temp = checkpoint.with_suffix(".tmp")
        temp.write_text(json.dumps({"run_id": run_id, "config": config, "id": session_id}), encoding="utf-8")
        temp.replace(checkpoint)

    async def _run_cli(
        self, task_id: int, path: Path, config: dict[str, Any], prompt: str, timeout: int,
        run_id: int | None, publish_usage: Callable[[dict[str, Any]], Awaitable[None]] | None,
        resume_session_id: str | None = None,
    ) -> dict[str, Any]:
        command = self.command(config, prompt, path)
        if resume_session_id:
            resume_command(command, "kimi", resume_session_id)
        env = os.environ.copy()
        is_kimi = config.get("cli") == "kimi"
        usage_cwd = path
        kimi_home = Path(env.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code")
        if is_kimi:
            env.update(kimi_environment(config))
            kimi_home, usage_cwd = await self.kimi_usage_location(command, path, env)
        if config.get("cli") == "zcode":
            env.update(zcode_environment())
        started = datetime.now(UTC)
        track_kimi_session = is_kimi and not config.get("command")
        process = await self.start_process(command, cwd=path, env=env)
        lines: list[str] = []
        limited = False

        async def handle_line(raw: bytes) -> bool:
            nonlocal limited
            text = raw.decode("utf-8", errors="replace")
            lines.append(text)
            if not limited and rate_limited_line(text):
                limited = True
                await self.terminate_process(process)
                return False
            return True

        async def consume() -> None:
            assert process.stdout
            # Read by raw chunks: one stream-json event may be a line far above the 64 KiB readline limit.
            buffer = b""
            while chunk := await process.stdout.read(65536):
                buffer += chunk
                while (end := buffer.find(b"\n")) >= 0:
                    line, buffer = buffer[: end + 1], buffer[end + 1 :]
                    if not await handle_line(line):
                        return
            if buffer:
                await handle_line(buffer)

        consumer = asyncio.create_task(consume())
        waiter = asyncio.create_task(process.wait())
        live_usage = {}
        timed_out = False
        try:
            if run_id is not None:
                await self.send({"type": "TASK_PROMPT", "task_id": task_id, "run_id": run_id, "prompt": prompt})
            try:
                async with asyncio.timeout(timeout * 60):
                    if track_kimi_session and publish_usage is not None and not resume_session_id:
                        while not (await asyncio.wait({waiter}, timeout=5))[0]:
                            usage = await asyncio.to_thread(recent_kimi_usage, kimi_home, usage_cwd, started)
                            if usage and usage != live_usage:
                                live_usage = usage
                                await publish_usage(usage)
                    else:
                        await waiter
            except TimeoutError:
                timed_out = True
                await self.terminate_process(process)
        except asyncio.CancelledError:
            await self.stop_process_tree(process)
            if track_kimi_session and run_id is not None:
                await self.finish_consumer(consumer)
                session_id = resume_session_id or cli_session_id("kimi", "".join(lines))
                if not session_id:
                    session = await asyncio.to_thread(recent_kimi_session, kimi_home, usage_cwd, started)
                    session_id = valid_session_id("kimi", session.name) if session else None
                if session_id:
                    self.save_kimi_session(task_id, run_id, config, session_id)
            raise
        finally:
            if process.returncode is None:
                await self.terminate_process(process)
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter
            await self.finish_consumer(consumer)
        output = "".join(lines)
        # A failed run is judged by the end of its output too: a text CLI may report the
        # limit on a line that does not look like an error report.
        if process.returncode == 0:
            limited = False
        elif not limited and not timed_out and limited_in_tail(lines):
            limited = True
        kimi_since = int(started.timestamp() * 1000) if resume_session_id else None
        usage = extract_usage(output, usage_cwd, kimi_home, kimi_since=kimi_since)
        if not usage and track_kimi_session and not resume_session_id:
            usage = await asyncio.to_thread(recent_kimi_usage, kimi_home, usage_cwd, started) or live_usage
        if not usage and config.get("cli") == "zcode":
            usage = zcode_usage(path, started, datetime.now(UTC))
        if track_kimi_session and run_id is not None and process.returncode == 0:
            session_id = cli_session_id("kimi", output)
            if session_id and (not resume_session_id or session_id == resume_session_id):
                self.save_kimi_session(task_id, run_id, config, session_id)
        usage = usage or {"estimated": True}
        return {"exit_code": process.returncode or 0, "output": output, "rate_limited": limited, "timed_out": timed_out, **usage}

    @staticmethod
    def config_label(config: dict[str, Any]) -> str:
        cli = str(config.get("cli") or "custom")
        model = str(config.get("model") or "").strip()
        return f"{cli} ({model})" if model else cli

    @staticmethod
    def failure_details(result: dict[str, Any], timeout: int) -> str | None:
        if result["rate_limited"]:
            return "превышен лимит запросов"
        if result["timed_out"]:
            return f"таймаут {timeout} мин"
        if result["exit_code"]:
            return f"код возврата {result['exit_code']}"
        return None

    async def run_with_fallback(self, task_id: int, path: Path, prompt: str, config: dict[str, Any], triggers: dict[str, Any], run_id: int | None = None, previous_usage: dict[str, Any] | None = None, *, paused_run_id: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        timeout = int(triggers.get("timeout_minutes", 20))
        configs = [config["primary"], *config.get("fallback", [])]
        previous_usage = previous_usage or {}
        totals = {key: previous_usage.get(key, 0) for key in FIELDS}
        partial = previous_usage.get("usage_partial", False)
        failures: list[str] = []

        async def publish_usage(usage: dict[str, Any]) -> None:
            counts = {key: totals[key] + usage.get(key, 0) for key in FIELDS}
            await self.send({"type": "TASK_USAGE", "task_id": task_id, "run_id": run_id, **counts,
                             "usage_partial": partial or usage.get("estimated", False)})

        launches = list(enumerate(configs))
        session_id = None
        checkpoint = self.worktrees / f".task-{task_id}-kimi-session.json"
        if paused_run_id is not None and checkpoint.is_file():
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            if saved["run_id"] == paused_run_id and saved["config"] in configs:
                session_id = valid_session_id("kimi", saved["id"])
                if session_id:
                    index = configs.index(saved["config"])
                    launches = [(index, configs[index])]
                    await self.log(task_id, "Продолжаю прежнюю сессию Kimi после паузы.\n")
                    prompt = "Продолжи прерванную реализацию с учётом уже сделанного.\n\n" + prompt

        for index, candidate in launches:
            label = self.config_label(candidate)
            if run_id is not None:
                await self.send({
                    "type": "TASK_MODEL", "task_id": task_id, "run_id": run_id,
                    "cli_used": candidate["cli"], "model_used": candidate.get("model", ""), "is_fallback": index > 0,
                })
            if index:
                await self.log(task_id, f"Fallback: {label} — запуск\n")
            try:
                result = await self.run_agent(task_id, path, candidate, prompt, timeout, run_id,
                                              publish_usage if run_id is not None else None,
                                              **({"resume_session_id": session_id} if session_id else {}))
            except Exception as exc:
                if session_id:
                    raise RuntimeError(f"Не удалось продолжить прежнюю сессию Kimi: {exc}") from exc
                partial = True
                failures.append(f"{label}: {exc}")
                if index == len(configs) - 1:
                    break
                next_label = self.config_label(configs[index + 1])
                await self.log(task_id, f"{label}: не удалось запустить CLI ({exc}). Переключаюсь на fallback: {next_label}\n")
                continue
            if run_id is not None:
                await publish_usage(result)
            for key in FIELDS:
                totals[key] += result.get(key, 0)
            partial |= result.get("estimated", False)
            details = self.failure_details(result, timeout)
            if session_id and (details or cli_session_id("kimi", result["output"]) != session_id):
                raise RuntimeError(f"Не удалось продолжить прежнюю сессию Kimi: {details or 'CLI не подтвердил ID сессии'}")
            if details is None:
                return candidate, {**result, **totals, "estimated": False, "usage_partial": partial}
            failures.append(f"{label}: {details}")
            if index == len(configs) - 1:
                break
            retry = (
                (result["rate_limited"] and triggers.get("rate_limit", True))
                or (result["timed_out"] and triggers.get("timeout", True))
                or (bool(result["exit_code"]) and triggers.get("exit_code", True))
            )
            if not retry:
                break
            next_label = self.config_label(configs[index + 1])
            await self.log(task_id, f"{label}: {details}. Переключаюсь на fallback: {next_label}\n")
        raise RuntimeError("CLI завершился с ошибкой — " + "; ".join(failures))

    async def upsert_pr(self, path: Path, branch: str, title: str, body: str) -> str:
        pr_url = (await self.checked(["gh", "pr", "list", "--head", branch, "--json", "url", "--jq", ".[0].url"], path)).strip()
        with tempfile.TemporaryDirectory() as temp:
            body_file = Path(temp) / "body.txt"
            if pr_url:
                url = urlsplit(pr_url)
                owner, repo, _, number = url.path.strip("/").split("/")
                body_file.write_text(json.dumps({"title": title, "body": body}), encoding="utf-8")
                await self.checked([
                    "gh", "api", "--hostname", url.netloc, "--method", "PATCH",
                    f"repos/{owner}/{repo}/pulls/{number}", "--input", str(body_file), "--silent",
                ], path)
                return pr_url
            body_file.write_text(body, encoding="utf-8")
            return (await self.checked([
                "gh", "pr", "create", "--draft", "--title", title, "--body-file", str(body_file),
            ], path)).strip()

    async def publish(self, message: dict[str, Any], path: Path, publication: dict[str, Any]) -> None:
        branch = message["branch_name"]
        branch_head = (await self.checked(["git", "rev-parse", f"refs/heads/{branch}"], path)).strip()
        if branch_head != publication["head"]:
            raise RuntimeError("Ветка задачи изменилась после проверки Unity.")
        await self.checked(["git", "push", "-u", "origin", branch], path)
        for attempt in range(3):
            try:
                pr_url = await self.upsert_pr(path, branch, publication["title"], publication["body"])
                break
            except RuntimeError as exc:
                if attempt == 2 or not re.search(r"HTTP (?:429|50[0234])\b|connection reset|i/o timeout", str(exc), re.I):
                    raise
                await self.log(message["task_id"], "Временный сбой GitHub. Повторяю публикацию PR.\n")
                await asyncio.sleep(2 ** (attempt + 1))
        await self.send({
            "type": "TASK_COMPLETED", "task_id": message["task_id"], "run_id": message["run_id"],
            "report": f'# Отчет реализации\n\nPR: {pr_url}\n\n{publication["body"]}',
            "pr_url": pr_url, "worktree_path": str(path), **publication["usage"],
        })
        await self.send({"type": "TASK_META", "task_id": message["task_id"],
                         "tokens_estimated": publication["usage"].get("estimated", False)})

    async def assign(self, message: dict[str, Any]) -> None:
        task_id, run_id = int(message["task_id"]), int(message["run_id"])
        config = message["agent_config"]
        triggers = config.get("triggers", {})
        branch = message["branch_name"]
        checkpoint = self.worktrees / f".task-{task_id}-publication.json"
        inputs = {key: value for key, value in message.items() if key not in ("run_id", "paused_run_id")}
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode("utf-8")).hexdigest()
        try:
            path = await self.prepare_worktree(task_id, branch)
            if checkpoint.is_file():
                publication = json.loads(checkpoint.read_text(encoding="utf-8"))
                if publication["fingerprint"] == fingerprint:
                    head = (await self.checked(["git", "rev-parse", "HEAD"], path)).strip()
                    dirty = await self.checked(["git", "status", "--porcelain"], path)
                    if publication["head"] == head and not dirty.strip():
                        await self.log(task_id, "Возобновляю публикацию проверенного коммита.\n")
                        await self.publish(message, path, publication)
                        checkpoint.unlink()
                        return
                checkpoint.unlink()
            docs = path / "orchestrator-tech-doc.md"
            details_path = path / PR_DETAILS_FILE
            tech_doc = message.get("tech_doc_content", "")
            if not tech_doc.strip():
                raise RuntimeError("Нет утверждённого техдокумента для реализации")
            docs.write_text(tech_doc, encoding="utf-8")
            details_path.unlink(missing_ok=True)
            title = str(message.get("task_title") or "").strip() or f"Task {task_id}"
            description = str(message.get("task_description") or "").strip()
            review = message.get("review_comments_content", "")
            prompt = f"{config.get('role_prompt', '')}\nЗадача #{task_id}: {title}\n"
            if description:
                prompt += f"Исходное описание задачи:\n{description}\n"
            prompt += f"Реализуй задачу по {docs}.\n"
            if review:
                prompt += f"Замечания прошлого ревью (comments — блокеры, исправить обязательно; notes — учесть):\n{review}\n"
            prompt += (
                "Вноси только необходимые изменения. Не выполняй git commit/push и не создавай PR: это сделает воркер.\n"
                f"После реализации обязательно создай {details_path} по контракту {PR_DETAILS_CONTRACT}.\n"
                "Кратко укажи цель, затронутые места, способ реализации и поведение до и после. "
                "В validation укажи команды реально выполненных проверок и их результаты. "
                "В review_focus укажи важные для ревью решения или ограничения. При отсутствии данных оставь соответствующий список пустым."
            )
            paused_run_id = message.get("paused_run_id")
            selected, result = await self.run_with_fallback(
                task_id, path, prompt, config, triggers, run_id,
                **({"paused_run_id": paused_run_id} if paused_run_id is not None else {}),
            )
            try:
                unity_status = await self.run_unity(path, task_id)
            except UnityCompilationError as exc:
                await self.log(task_id, f"Возвращаю исполнителю ошибки компиляции:\n{exc}\n")
                repair_prompt = (f"{prompt}\nПервая реализация уже в рабочей копии. "
                                 "Исправь ошибки компиляции ниже в этой копии и обнови резюме PR. "
                                 f"Воркер повторно запустит Unity после исправления.\n{exc}")
                selected, result = await self.run_with_fallback(
                    task_id, path, repair_prompt, config, triggers, run_id, previous_usage=result,
                )
                unity_status = await self.run_unity(path, task_id)
            details = read_pr_details(details_path)
            docs.unlink(missing_ok=True)
            details_path.unlink(missing_ok=True)
            issue_key = str(message.get("external_issue_key") or "").strip()
            issue_url = str(message.get("external_issue_url") or "").strip()
            if (await self.checked(["git", "status", "--porcelain"], path)).strip():
                subject = f"feat: implement task {task_id}"
                if issue_key or issue_url:
                    description = " ".join(details["purpose"].split())
                    subject = " ".join(filter(None, (issue_key, issue_url, description)))
                await self.checked(["git", "add", "-A"], path)
                await self.checked(["git", "commit", "-m", subject], path)
            stat = await self.checked(["git", "diff", "--stat", "origin/main...HEAD"], path)
            pr_body = format_pr_body(details, task_id, unity_status, stat, issue_key, issue_url)
            usage = {key: result[key] for key in (*FIELDS, "estimated", "usage_partial") if key in result}
            usage.update(cli_used=selected.get("cli"), model_used=selected.get("model", ""),
                         is_fallback=selected != config["primary"])
            publication = {
                "fingerprint": fingerprint,
                "head": (await self.checked(["git", "rev-parse", "HEAD"], path)).strip(),
                "title": title, "body": pr_body, "usage": usage,
            }
            temp_checkpoint = checkpoint.with_suffix(".tmp")
            temp_checkpoint.write_text(json.dumps(publication), encoding="utf-8")
            temp_checkpoint.replace(checkpoint)
            await self.publish(message, path, publication)
            checkpoint.unlink()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.send({"type": "TASK_FAILED", "task_id": task_id, "run_id": run_id, "error": str(exc)})

    async def cancel(self, task_id: int) -> None:
        job = self.jobs.get(task_id)
        if job and not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    def cleanup_pi_journals(self, task_id: int) -> None:
        """Remove all persisted Pi journals for a task after its worktree is gone."""
        directory = self.worktrees / ".pi-runs"
        if not directory.is_dir():
            return
        for journal in list(directory.glob("*.json")):
            try:
                data = json.loads(journal.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("task_id") != task_id:
                continue
            run_id = journal.stem
            for suffix in (".json", ".tmp", "-unity.log", "-blocked-paths.txt"):
                (directory / f"{run_id}{suffix}").unlink(missing_ok=True)

    async def cleanup(self, message: dict[str, Any]) -> None:
        task_id = int(message["task_id"])
        branch = message["branch_name"]
        pi = message.get("pi") is True
        path = self.worktrees / (f"pi-task-{task_id}" if pi else f"task-{task_id}")
        saved_path = message.get("worktree_path")
        if path.resolve() != path or (saved_path and Path(saved_path).resolve() != path):
            raise ValueError("Путь worktree не соответствует задаче")
        if not TASK_BRANCH.fullmatch(branch):
            raise ValueError("Некорректное имя ветки")
        if task_id in self.jobs and not self.jobs[task_id].done():
            raise RuntimeError("Задача ещё выполняется")

        branch_ref = f"refs/heads/{branch}"
        registered, git = await self.cleanup_git(path, branch_ref)

        def git_path(target: Path) -> str:
            # Windows Git receives drive-letter paths; the host Git keeps host paths.
            return windows_path(target) if git[0] != "git" else str(target)

        if path.exists():
            if not registered:
                raise ValueError("Каталог задачи не зарегистрирован как Git worktree")
            if git[0] != "git":
                # Prove the Windows Git really opened this checkout before its
                # clean status is trusted and --force removal runs.
                toplevel = (await self.checked([*git, "rev-parse", "--show-toplevel"], path)).strip()
                if not same_worktree_path(toplevel, path):
                    raise RuntimeError("Windows Git не видит ожидаемый worktree; очистка остановлена")
            status = await self.checked([*git, "status", "--porcelain", "--untracked-files=all"], path)
            if status:
                raise RuntimeError("В worktree есть незакоммиченные изменения; очистите вручную на хосте воркера")

        local_code, local_head = await self.execute([*git, "rev-parse", "--verify", "--quiet", branch_ref], self.repo)
        if local_code not in (0, 1):
            raise RuntimeError(f"Не удалось проверить локальную ветку {branch}")
        merged_head = message.get("head_sha") or local_head.strip()
        if not local_code and local_head.strip() != merged_head:
            raise RuntimeError(f"Локальная ветка {branch} изменилась после merge")
        remote_head = await self.checked([*git, "ls-remote", "--heads", "origin", branch_ref], self.repo)
        if remote_head:
            if remote_head.split()[0] != merged_head:
                raise RuntimeError(f"Удалённая ветка {branch} отличается от влитой")
            await self.checked(
                [*git, "push", f"--force-with-lease={branch_ref}:{merged_head}", "origin", "--delete", branch],
                self.repo,
            )
        if registered:
            await self.checked([*git, "worktree", "remove", "--force", git_path(path)], self.repo)
        if not local_code:
            await self.checked([*git, "branch", "-D", branch], self.repo)
        if pi:
            self.cleanup_pi_journals(task_id)
        else:
            (self.worktrees / f".task-{task_id}-publication.json").unlink(missing_ok=True)

    async def worktree_records(self, git: list[str]) -> list[tuple[str, list[str]]]:
        output = await self.checked([*git, "worktree", "list", "--porcelain", "-z"], self.repo)
        records = []
        for record in output.split("\0\0"):
            location, _, details = record.partition("\0")
            if location.startswith("worktree "):
                records.append((location.removeprefix("worktree "), details.split("\0")))
        return records

    @staticmethod
    def match_task_worktree(records: list[tuple[str, list[str]]], path: Path,
                            branch_ref: str) -> tuple[bool, bool]:
        """Apply the path/branch guards and report whether the match is Windows-style."""
        registered = windows_style = False
        for location, details in records:
            same_branch = f"branch {branch_ref}" in details
            if same_worktree_path(location, path):
                if not same_branch:
                    raise ValueError("Ветка worktree не соответствует задаче")
                registered, windows_style = True, windows_style_path(location)
            elif same_branch:
                raise ValueError("Ветка задачи используется в другом worktree")
        return registered, windows_style

    async def cleanup_git(self, path: Path, branch_ref: str) -> tuple[bool, list[str]]:
        """Pick the Git that owns the registered worktree and re-verify it there.

        A worktree registered by Windows Git carries a drive-letter gitdir
        backlink that the WSL Git cannot read, so such a worktree is cleaned up by
        Windows Git for the whole git conversation. The switch is selected only by
        a drive-letter location that resolves to the task worktree; every
        path/branch guard is then re-checked with the selected Git, and a missing
        Windows Git fails closed instead of falling back to the WSL Git.
        """
        records = await self.worktree_records(["git"])
        windows_style = any(
            windows_style_path(location) and same_worktree_path(location, path) for location, _ in records
        )
        if not cleanup_needs_windows_git(windows_style):
            registered, _ = self.match_task_worktree(records, path, branch_ref)
            return registered, ["git"]
        executable = windows_git_executable()
        if not executable:
            raise RuntimeError(
                "Worktree зарегистрирован Windows Git, а Windows Git в WSL недоступен; "
                "очистка остановлена, чтобы не оставить worktree и ветку"
            )
        git = [executable]
        registered, _ = self.match_task_worktree(await self.worktree_records(git), path, branch_ref)
        if not registered:
            raise ValueError("Windows Git не видит worktree задачи")
        return registered, git

    async def check_pi_origin(self, path: Path, guard: dict) -> None:
        for flags in (["--all"], ["--push", "--all"]):
            urls = (await self.checked(["git", "remote", "get-url", *flags, "origin"], path)).splitlines()
            if len(urls) != 1 or github_repository(urls[0]) != guard["repo"]:
                raise RuntimeError("Pi Worker origin does not match the task repository")

    async def prepare_pi_worktree(self, message: dict[str, Any]) -> tuple[Path, str]:
        branch = message["branch_name"]
        ref = f"refs/heads/{branch}"
        remote = await self.checked(["git", "ls-remote", "--heads", "origin", ref], self.repo)
        await self.checked(["git", "fetch", "origin", ref if remote.strip() else "refs/heads/main"], self.repo)
        base = (await self.checked(["git", "rev-parse", "FETCH_HEAD"], self.repo)).strip()
        guard = message.get("guard")
        if guard and (base != guard["base"] or bool(remote.strip()) != guard["branch_exists"]):
            raise RuntimeError("Pi Worker base changed before assignment")
        path = self.worktrees / f"pi-task-{message['task_id']}"
        if not path.exists():
            # Never delete/reset an existing branch to make room for a Pi run.
            await self.checked(["git", "worktree", "add", "-b", branch, str(path), base], self.repo)
        await self.check_pi_checkout(path, ref, base)
        if not (path / ".git").is_file():
            raise RuntimeError("Pi checkout is not a linked worktree")
        common_dir = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
        expected_repo = Path((await self.checked(common_dir, self.repo)).strip()).resolve()
        actual_repo = Path((await self.checked(common_dir, path)).strip()).resolve()
        if actual_repo != expected_repo:
            raise RuntimeError("Pi worktree belongs to another repository")
        if (await self.checked(["git", "status", "--porcelain"], path)).strip():
            raise RuntimeError("Pi worktree is dirty; reconcile before continuing")
        await self.prepare_library(path)
        return path, base

    async def check_pi_checkout(self, path: Path, ref: str, head: str) -> None:
        root, branch = (await self.checked(
            ["git", "rev-parse", "--show-toplevel", "--symbolic-full-name", "HEAD"], path,
        )).splitlines()
        actual = (await self.checked(["git", "rev-parse", "HEAD"], path)).strip()
        if Path(root).resolve() != path or branch != ref or actual != head:
            raise RuntimeError("Pi checkout does not match the expected branch and commit")

    async def pi_worktree_snapshot(self, path: Path) -> dict[str, Any]:
        """Verifiable index/staged/tracked/untracked fingerprint of a Pi worktree.

        Only the paths Git reports are hashed; clean tracked files are covered by
        the recorded checkout identity (ref/base/HEAD) rather than a full tree walk.
        The index digest covers mode, blob and stage of every entry, so a restaged
        or re-moded path is detected even when the porcelain status string stays
        ``MM`` and the worktree bytes are unchanged. The fingerprint proves the
        worktree did not change since the checkpoint; it is *not* an allowlist for
        the commit (see ``commit_pi_worktree``).
        """
        staged = split_nul_paths(await self.checked(["git", "diff", "--cached", "--name-only", "-z"], path))
        tracked = split_nul_paths(await self.checked(["git", "diff", "--name-only", "-z"], path))
        untracked = split_nul_paths(
            await self.checked(["git", "ls-files", "--others", "--exclude-standard", "-z"], path),
        )
        status = await self.checked(["git", "status", "--porcelain=v1", "--untracked-files=all"], path)
        index = await self.checked(["git", "ls-files", "--stage", "-z"], path)
        return {
            "status": status,
            "index": pi_index_digest(index),
            "staged": {name: file_sha256(path / name) for name in staged},
            "tracked": {name: file_sha256(path / name) for name in tracked},
            "untracked": {name: file_sha256(path / name) for name in untracked},
        }

    async def build_pi_checkpoint(self, message: dict[str, Any], path: Path, base: str, head: str,
                                  phase: str) -> dict[str, Any]:
        guard = message.get("guard")
        return {
            "phase": phase,
            "task_id": int(message["task_id"]),
            "run_id": message["run_id"],
            "request_id": message["request_id"],
            "branch_name": message["branch_name"],
            "repo": guard.get("repo") if guard else None,
            "ref": f"refs/heads/{message['branch_name']}",
            "base": base,
            "head": head,
            "worktree": str(path),
            "prior_run": message.get("prior_run"),
            "lease": {"branch_exists": guard["branch_exists"], "base": base} if guard else None,
            "fingerprint": await self.pi_worktree_snapshot(path),
        }

    async def confirm_pi_process_tree_stopped(self, path: Path, *, run_id: str | None = None,
                                              request_id: str | None = None) -> dict[str, Any] | None:
        """Prove the exact timed-out Pi attempt's tree is stopped.

        Windows proof uses the per-attempt Job Object accounting data, never a
        name scan or process ancestry. POSIX proof verifies the recorded process
        group (live containment identity or the persisted ``process`` journal
        field) has no living members, killing survivors and failing closed on
        any identity reuse or missing ``/proc``.
        """
        if os.name == "nt":
            return await self._confirm_windows_tree(path, run_id=run_id, request_id=request_id)
        return await self._confirm_posix_tree(path, run_id=run_id, request_id=request_id)

    async def _confirm_windows_tree(self, path: Path, *, run_id: str | None = None,
                                    request_id: str | None = None) -> dict[str, Any] | None:
        """Windows Job Object proof; see ``confirm_pi_process_tree_stopped``."""
        if os.name != "nt":
            return None
        from pi_adapter import win32_job

        job = None
        if run_id is not None and request_id is not None:
            job = self._pi_containment.get((run_id, request_id))
        if job is not None:
            try:
                active = job.active_processes()
                if active:
                    job.terminate()
                    for _ in range(200):
                        active = job.active_processes()
                        if active == 0:
                            break
                        await asyncio.sleep(0.05)
                if active != 0:
                    return None
                return {"job_name": job.name, "run_id": run_id, "request_id": request_id,
                        "verified": "zero-active-processes"}
            except OSError:
                return None

        # No live handle: verify the proof persisted for this exact attempt.
        if run_id is None:
            return None
        journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        checkpoint = data.get("checkpoint") if isinstance(data, dict) else None
        proof = checkpoint.get("process_tree") if isinstance(checkpoint, dict) else None
        if not isinstance(proof, dict):
            return None
        if proof.get("run_id") != run_id or (request_id is not None and proof.get("request_id") != request_id):
            return None
        job_name = proof.get("job_name")
        if not isinstance(job_name, str) or not job_name:
            return None
        # Timeout journals may still be accepted from a destroyed Job Object
        # without ``verified``. A stop journal must carry a verified proof bound
        # to this attempt before a missing job can count as stopped.
        if isinstance(data, dict) and data.get("status") == "pi_stopped":
            if not isinstance(request_id, str) or not self.saved_pi_stopped_proof_ok(data, run_id, request_id):
                return None
        try:
            opened = win32_job.PiJob.open(job_name)
        except OSError as exc:
            if getattr(exc, "winerror", None) == win32_job.ERROR_FILE_NOT_FOUND:
                return proof
            return None
        try:
            active = opened.active_processes()
            if active:
                opened.terminate()
                for _ in range(200):
                    active = opened.active_processes()
                    if active == 0:
                        break
                    await asyncio.sleep(0.05)
            return proof if active == 0 else None
        except OSError:
            return None
        finally:
            opened.close()

    async def _confirm_posix_tree(self, path: Path, *, run_id: str | None = None,
                                  request_id: str | None = None) -> dict[str, Any] | None:
        """POSIX process-group proof from the live identity or the journal.

        Only the live per-attempt identity is allowed to kill survivors. A
        journal-derived identity is verified against ``process`` (or, for older
        checkpoints, ``checkpoint.process_tree``) but never kills a possibly
        reused process group.
        """
        if os.name == "nt" or run_id is None:
            return None
        ident = None
        allow_kill = False
        if request_id is not None:
            ident = self._pi_containment.get((run_id, request_id))
            allow_kill = ident is not None
        if ident is None:
            journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
            try:
                data = json.loads(journal.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(data, dict) or data.get("run_id") != run_id:
                return None
            if request_id is not None and data.get("request_id") != request_id:
                return None
            # Older timeout journals may prove the group from ``process`` alone.
            # A stop resume must also have a consistent ``checkpoint.process_tree``;
            # the sibling process record is not a substitute.
            if data.get("status") == "pi_stopped":
                if not isinstance(request_id, str) or not self.saved_pi_stopped_proof_ok(
                        data, run_id, request_id):
                    return None
            process = data.get("process")
            if isinstance(process, dict):
                ident = {**process, "run_id": data.get("run_id"), "request_id": data.get("request_id")}
            else:
                checkpoint = data.get("checkpoint") if isinstance(data, dict) else None
                proof = checkpoint.get("process_tree") if isinstance(checkpoint, dict) else None
                if not isinstance(proof, dict):
                    return None
                if proof.get("run_id") != run_id or (request_id is not None and proof.get("request_id") != request_id):
                    return None
                ident = {"pid": proof.get("pid"), "pgid": proof.get("pgid"), "sid": proof.get("sid"),
                         "starttime": proof.get("starttime"), "run_id": run_id,
                         "request_id": data.get("request_id")}
        return await posix_tree_proof(ident, proc_root=self.proc_root, own_pgrp=os.getpgrp(),
                                      allow_kill=allow_kill)

    async def build_pi_timeout_checkpoint(self, message: dict[str, Any], path: Path, base: str,
                                          ref: str, *, phase: str = "pi_timeout") -> dict[str, Any] | None:
        """Build a resumable runner checkpoint only after the tree is provably stopped.

        ``phase`` is ``pi_timeout`` for the soft/hard deadline and ``pi_stopped`` for
        an operator Stop. Both require the same proof, checkout, lease and
        fingerprint; the caller decides which terminal that checkpoint authorizes.
        """
        proof = await self.confirm_pi_process_tree_stopped(
            path, run_id=message.get("run_id"), request_id=message.get("request_id"))
        if not proof:
            return None
        await self.check_pi_checkout(path, ref, base)
        checkpoint = await self.build_pi_checkpoint(message, path, base, base, phase)
        if isinstance(proof, dict):
            checkpoint["process_tree"] = proof
        return checkpoint

    def saved_pi_stopped_proof_ok(self, data: Any, run_id: str, request_id: str, *,
                                  platform: str | None = None) -> bool:
        """Saved operator-stop proof is verified and bound to this attempt's tree.

        Timeout journals are intentionally not checked here; they keep the older
        ``confirm_pi_process_tree_stopped`` rules. Windows requires ``verified``
        and the Job Object name. POSIX requires ``checkpoint.process_tree`` whose
        identity matches ``process`` when that field was recorded. A process
        record alone does not prove the stop. ``platform`` defaults to ``os.name``
        so tests can check the other host without changing process-wide path types.
        """
        if not isinstance(data, dict) or not isinstance(run_id, str) or not isinstance(request_id, str):
            return False
        checkpoint = data.get("checkpoint")
        proof = checkpoint.get("process_tree") if isinstance(checkpoint, dict) else None
        if not isinstance(proof, dict):
            return False
        if proof.get("run_id") != run_id or proof.get("request_id") != request_id:
            return False
        host = os.name if platform is None else platform
        if host == "nt":
            job_name = proof.get("job_name")
            return (proof.get("verified") == "zero-active-processes"
                    and isinstance(job_name, str) and bool(job_name))
        if proof.get("verified") != "zero-live-processes":
            return False
        for key in ("pid", "pgid", "sid", "starttime"):
            if type(proof.get(key)) is not int:
                return False
        process = data.get("process")
        if process is None:
            return True
        if not isinstance(process, dict):
            return False
        return all(process.get(key) == proof.get(key) for key in ("pid", "pgid", "sid", "starttime"))

    def _enabled_stop(self, ids: dict[str, Any]) -> PiAttemptStop | None:
        """Return the open Stop arm for this attempt, or None if it cannot fire."""
        stop = self._pi_attempt_stop
        if stop is None or not stop.enabled or stop.closed or not pi_ids_equal(stop.ids, ids):
            return None
        return stop

    def _record_pi_outcome(self, record: Callable[[dict[str, Any]], None], entry: dict[str, Any],
                           checkpoint: dict[str, Any] | None, outcome: dict[str, Any]) -> None:
        try:
            record({**entry, **outcome, **({"checkpoint": checkpoint} if checkpoint is not None else {})})
        except OSError:
            pass

    async def _emit_pi_terminal(self, reply: dict[str, Any], outcome: dict[str, Any],
                                sent: dict[str, bool]) -> None:
        """Send at most one terminal RESULT. A failed send is not retried as another status."""
        if sent["terminal"]:
            return
        sent["terminal"] = True
        try:
            await self.send({**reply, **outcome})
        except Exception:
            return

    async def _settle_operator_stop(self, *, message: dict[str, Any], path: Path, base: str, ref: str,
                                    reply: dict[str, Any], entry: dict[str, Any],
                                    run_state: dict[str, Any], session: str | None,
                                    record: Callable[[dict[str, Any]], None],
                                    checkpoint: dict[str, Any] | None,
                                    sent: dict[str, Any]) -> None:
        """Prove the tree and persist the journal. The caller emits the terminal.

        Proof is taken before any terminal and before containment ends. No proof
        is always ``uncertain``, even when the session is also missing. Proof
        without a session is a known non-continuable ``failed``. Proof and a
        session whose journal write fails stay ``uncertain``. The stashed
        outcome is sent only after roster cleanup and ``_end_pi_containment``.
        """
        try:
            proof = await self.confirm_pi_process_tree_stopped(
                path, run_id=message.get("run_id"), request_id=message.get("request_id"))
            if not proof:
                outcome = {"status": "uncertain", "error": "Pi Unity stop was not confirmed",
                           "reason": "unknown"}
                self._record_pi_outcome(record, entry, checkpoint, outcome)
                sent["stop_outcome"] = outcome
                return
            if valid_pi_session_id(session) is None:
                outcome = {"status": "failed", "error": "Pi Unity stop has no persisted session",
                           "reason": "unknown"}
                self._record_pi_outcome(record, entry, checkpoint, outcome)
                sent["stop_outcome"] = outcome
                return
            await self.check_pi_checkout(path, ref, base)
            stopped = await self.build_pi_checkpoint(message, path, base, base, "pi_stopped")
            if isinstance(proof, dict):
                stopped["process_tree"] = proof
            payload = {**run_state, "status": "pi_stopped", "checkpoint": stopped, "pi_session": session}
            try:
                record(payload)
            except OSError:
                sent["stop_outcome"] = {
                    "status": "uncertain",
                    "error": "Pi Unity stop checkpoint could not be saved",
                    "reason": "unknown",
                }
                return
            terminal = {**reply, "status": PI_STOPPED_CHECKPOINTED}
            if not valid_stopped_result(terminal):
                sent["stop_outcome"] = {
                    "status": "uncertain",
                    "error": "Pi Unity stop checkpoint could not be saved",
                    "reason": "unknown",
                }
                return
            sent["stop_outcome"] = {"status": PI_STOPPED_CHECKPOINTED}
        except Exception:
            outcome = {"status": "failed", "error": "Pi Unity phase failed: pi", "reason": "unknown"}
            self._record_pi_outcome(record, entry, checkpoint, outcome)
            sent["stop_outcome"] = outcome

    async def _release_pi_runner(self, publisher: asyncio.Task[Any], ids: dict[str, Any],
                                 latest: dict[str, Any], run_id: str, request_id: str, *,
                                 terminal_sent: bool) -> None:
        """Drop the roster publisher and containment. Roster errors must not mint a second terminal."""
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)
        try:
            await self.send({"type": PI_ROSTER, **ids,
                             "active_agents": [], "subagents": latest["subagents"],
                             "root": latest["root"]})
        except Exception:
            if not terminal_sent:
                self._end_pi_containment(run_id, request_id)
                raise
        self._end_pi_containment(run_id, request_id)

    async def _release_and_emit_stop(self, publisher: asyncio.Task[Any], ids: dict[str, Any],
                                     latest: dict[str, Any], run_id: str, request_id: str, *,
                                     sent: dict[str, Any], reply: dict[str, Any],
                                     attempt_stop: PiAttemptStop | None) -> None:
        """End containment, then send the one Stop terminal.

        The local slot is marked free before that send so ``connect_pi`` can
        wait out this job instead of rejecting the next ASSIGN. A roster
        cleanup error must not raise a second terminal or skip this one.
        """
        stop_outcome = sent.get("stop_outcome")
        await self._release_pi_runner(
            publisher, ids, latest, run_id, request_id,
            terminal_sent=bool(sent.get("terminal")) or isinstance(stop_outcome, dict))
        if attempt_stop is not None:
            attempt_stop.close()
        if isinstance(stop_outcome, dict):
            self._pi_slot_free = True
            await self._emit_pi_terminal(reply, stop_outcome, sent)

    async def _signal_soft_deadline(self, delay: float, event: asyncio.Event) -> None:
        await asyncio.sleep(delay)
        event.set()

    def write_pi_journal(self, run_id: str, data: dict[str, Any]) -> None:
        directory = self.worktrees / ".pi-runs"
        directory.mkdir(parents=True, exist_ok=True)
        journal = directory / f"{run_id}.json"
        temp = journal.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(journal)

    async def pi_staged_entries(self, path: Path) -> list[tuple[str, str]]:
        """Every staged path of the worktree, including paths staged beforehand."""
        raw = split_nul_paths(await self.checked(
            ["git", "diff", "--cached", "--name-status", "--no-renames", "-z"], path,
        ))
        return [(raw[index][:1].upper(), raw[index + 1]) for index in range(0, len(raw) - 1, 2)]

    def pi_change_blockers(self, entries: list[tuple[str, str]]) -> list[str]:
        blockers = []
        for status, name in entries:
            reason = pi_path_violation(status, name)
            if reason is not None:
                blockers.append(f"{name} [{reason}]")
        return blockers

    def write_pi_path_blocker(self, checkpoint: dict[str, Any], blockers: list[str]) -> None:
        """Persist the concrete blocker locally; local paths never cross the wire."""
        run_id = checkpoint.get("run_id") if isinstance(checkpoint, dict) else None
        if not isinstance(run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", run_id):
            return
        directory = self.worktrees / ".pi-runs"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{run_id}-blocked-paths.txt").write_text(
                "Pi change set needs an operator decision; nothing was committed or pushed.\n"
                + "\n".join(blockers) + "\n", encoding="utf-8")
        except OSError:
            pass

    def raise_pi_path_blocker(self, checkpoint: dict[str, Any], stage: str, blockers: list[str]) -> None:
        self.write_pi_path_blocker(checkpoint, blockers)
        shown = ", ".join(blockers[:20]) + (f" (+{len(blockers) - 20} more)" if len(blockers) > 20 else "")
        raise PiPathPolicyError(
            f"Pi change set needs an operator decision before commit ({stage}): {shown}. "
            "All files are kept; nothing was committed or pushed."
        )

    async def commit_pi_worktree(self, path: Path, checkpoint: dict[str, Any], task_id: int) -> None:
        """Commit only the fail-closed, contract-authorized part of the change set.

        The checkpoint fingerprint is not a permission to publish everything a
        run left behind. Only modifications, deletions and type changes of files
        already tracked at the base commit are staged automatically; paths staged
        beforehand, new/undeclared paths (new source files, tracker exports,
        credentials, local/generated output) stop the commit with a local
        operator blocker and keep every file. ``git add -A`` is never used for a
        Pi continuation and no untracked path is ever added.
        """
        if not (await self.checked(["git", "status", "--porcelain", "--untracked-files=all"], path)).strip():
            return
        # Paths staged by the agent are not authorized by the trusted contract.
        blockers = self.pi_change_blockers(await self.pi_staged_entries(path))
        if blockers:
            self.raise_pi_path_blocker(checkpoint, "pre-staged", blockers)
        untracked = [name for name in split_nul_paths(
            await self.checked(["git", "ls-files", "--others", "--exclude-standard", "-z"], path),
        ) if not pi_local_path(name)]
        blockers = self.pi_change_blockers([("?", name) for name in untracked])
        if blockers:
            self.raise_pi_path_blocker(checkpoint, "untracked", blockers)
        await self.checked(["git", "add", "-u"], path)
        # Re-check the final staged diff, which now also covers anything staged
        # before this call, before the commit is created.
        blockers = self.pi_change_blockers(await self.pi_staged_entries(path))
        if blockers:
            self.raise_pi_path_blocker(checkpoint, "staged", blockers)
        await self.checked(["git", "commit", "-m", f"feat: implement task {task_id}"], path)

    def _begin_pi_containment(self, run_id: str, request_id: str) -> str | None:
        """Create the per-attempt Windows Job Object.

        On POSIX this returns ``None``; the live process identity is recorded
        instead by the ``on_process_start`` callback. The Windows job disallows
        breakaway and kills its tree on last-handle close. The worker keeps the
        handle for the whole attempt so the timeout gate can verifiably
        terminate the exact tree and prove ``ActiveProcesses == 0``.
        """
        if os.name != "nt":
            return None
        from pi_adapter import win32_job

        job = win32_job.PiJob.create(f"orchestrator-pi-{uuid4().hex}")
        self._pi_containment[(run_id, request_id)] = job
        return job.name

    def _pi_process_identity(self, pid: int, pgid: int, run_id: str,
                             request_id: str) -> dict[str, Any] | None:
        """Read the live POSIX attempt identity from ``/proc``, if present."""
        stat = read_proc_stat(self.proc_root / str(pid) / "stat")
        if stat is None:
            return None
        return {"pid": pid, "pgid": pgid, "sid": stat["session"], "starttime": stat["starttime"],
                "run_id": run_id, "request_id": request_id}

    def _end_pi_containment(self, run_id: str, request_id: str) -> None:
        """Close the per-attempt handle or drop the POSIX process identity."""
        contained = self._pi_containment.pop((run_id, request_id), None)
        if contained is not None and hasattr(contained, "close"):
            contained.close()

    async def run_pi_with_soft_deadline(self, path: Path, prompt: str, *,
                                        containment_id: str | None = None,
                                        stop: PiAttemptStop | None = None,
                                        deadline: asyncio.Event | None = None,
                                        **kwargs: Any) -> Any:
        """Run Pi until it finishes, the soft deadline fires, or Stop wins.

        ``PiConfig`` is not modified. The soft deadline and an operator Stop both
        cancel only the ``run_pi`` task so its own shutdown finishes before this
        method returns; the assignment task itself is not cancelled. A runner
        that has already produced a result wins over a Stop or deadline observed
        in the same turn. ``deadline`` is an optional test injection; production
        arms the soft deadline itself.
        """
        soft = pi_soft_deadline(self.pi_config.timeout)
        if stop is None and deadline is None:
            try:
                async with asyncio.timeout(soft):
                    return await run_pi(path, prompt, config=self.pi_config,
                                        containment_id=containment_id, **kwargs)
            except asyncio.TimeoutError as exc:
                raise PiError("Pi Unity stopped before the hard deadline", reason="timeout") from exc
        return await self._run_pi_until_stop_or_deadline(
            path, prompt, soft=soft, containment_id=containment_id, stop=stop, deadline=deadline,
            **kwargs)

    async def _run_pi_until_stop_or_deadline(self, path: Path, prompt: str, *, soft: float,
                                             containment_id: str | None, stop: PiAttemptStop | None,
                                             deadline: asyncio.Event | None, **kwargs: Any) -> Any:
        run_task = asyncio.create_task(run_pi(
            path, prompt, config=self.pi_config, containment_id=containment_id, **kwargs))
        deadline_arm = None
        stop_wait = None
        deadline_wait = None
        try:
            # One scheduling turn so a runner that already finished wins before a
            # pre-set Stop or deadline cancels it.
            await asyncio.sleep(0)
            if run_task.done():
                return run_task.result()
            if deadline is None:
                deadline = asyncio.Event()
                deadline_arm = asyncio.create_task(self._signal_soft_deadline(soft, deadline))
            stop_wait = asyncio.create_task(stop.event.wait()) if stop is not None else None
            deadline_wait = asyncio.create_task(deadline.wait())
            winner = "deadline"
            while not run_task.done():
                if stop is not None and stop.event.is_set():
                    winner = "stop"
                    break
                if deadline.is_set():
                    winner = "deadline"
                    break
                waiters = {run_task, deadline_wait}
                if stop_wait is not None:
                    waiters.add(stop_wait)
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if run_task.done():
                return run_task.result()
            run_task.cancel()
            try:
                return await run_task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            if winner == "stop":
                raise PiOperatorStop("Pi Unity stopped by operator")
            raise PiError("Pi Unity stopped before the hard deadline", reason="timeout")
        finally:
            for task in (deadline_arm, stop_wait, deadline_wait):
                if task is not None and not task.done():
                    task.cancel()
            if not run_task.done():
                run_task.cancel()
            pending = [run_task, *[task for task in (deadline_arm, stop_wait, deadline_wait) if task is not None]]
            await asyncio.gather(*pending, return_exceptions=True)

    async def reconcile_pi(self, run_id: str, *, task_id: int | None = None,
                           request_id: str | None = None, expected_status: str = "pi_finished",
                           expected_phase: str | None = None) -> dict[str, Any]:
        """Verify a checkpointed Pi run without mutating the worktree.

        Fails closed on an unknown outcome, wrong identity, changed fingerprint,
        missing lease, missing worktree, or unexpected repository origin.
        """
        journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
        if not journal.is_file():
            raise RuntimeError("Pi run journal not found")
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("Pi run journal is unreadable") from exc
        if data.get("status") != expected_status:
            raise RuntimeError(f"Pi run {run_id} has no safe continuation checkpoint")
        checkpoint = data.get("checkpoint")
        if expected_phase is not None and checkpoint.get("phase") != expected_phase:
            raise RuntimeError(f"Pi checkpoint is not in the {expected_phase} phase")
        if not isinstance(checkpoint, dict):
            raise RuntimeError("Pi checkpoint is missing")
        if checkpoint.get("run_id") != run_id:
            raise RuntimeError("Pi checkpoint run identity mismatch")
        if task_id is not None and checkpoint.get("task_id") != task_id:
            raise RuntimeError("Pi checkpoint task identity mismatch")
        if request_id is not None and checkpoint.get("request_id") != request_id:
            raise RuntimeError("Pi checkpoint request identity mismatch")
        path = Path(checkpoint.get("worktree") or "")
        expected = self.worktrees / f"pi-task-{checkpoint['task_id']}"
        if path.resolve() != expected.resolve():
            raise RuntimeError("Pi checkpoint worktree mismatch")
        if not path.exists() or not (path / ".git").is_file():
            raise RuntimeError("Pi worktree is missing")
        ref = checkpoint.get("ref")
        base = checkpoint.get("base")
        if not isinstance(ref, str) or not isinstance(base, str):
            raise RuntimeError("Pi checkpoint ref/base is missing")
        if checkpoint.get("head") != base:
            raise RuntimeError("Pi checkpoint HEAD does not match the base")
        await self.check_pi_checkout(path, ref, base)
        guard = data.get("guard")
        if not isinstance(guard, dict):
            raise RuntimeError("Pi checkpoint has no repository guard")
        await self.check_pi_origin(path, guard)
        lease = checkpoint.get("lease")
        if not isinstance(lease, dict) or lease.get("base") != base or type(lease.get("branch_exists")) is not bool:
            raise RuntimeError("Pi checkpoint has no valid push lease")
        if await self.pi_worktree_snapshot(path) != checkpoint.get("fingerprint"):
            raise RuntimeError("Pi worktree fingerprint changed")
        return {"data": data, "checkpoint": checkpoint, "path": path, "ref": ref, "base": base}

    async def reconcile_pi_question(self, run_id: str, *, task_id: int | None = None,
                                    request_id: str | None = None) -> dict[str, Any]:
        return await self.reconcile_pi(run_id, task_id=task_id, request_id=request_id,
                                       expected_status="pi_question", expected_phase="pi_question")

    async def reconcile_pi_runner_checkpoint(self, run_id: str, *, kind: str,
                                              task_id: int | None = None,
                                              request_id: str | None = None) -> dict[str, Any]:
        """Reconcile a ``pi_timeout`` or ``pi_stopped`` journal without changing old rules."""
        label = "timeout" if kind == "pi_timeout" else "stop"
        plan = await self.reconcile_pi(run_id, task_id=task_id, request_id=request_id,
                                       expected_status=kind, expected_phase=kind)
        if not valid_pi_session_id(plan["data"].get("pi_session")):
            raise RuntimeError(f"Pi {label} checkpoint has no valid persisted session")
        return plan

    async def reconcile_pi_timeout(self, run_id: str, *, task_id: int | None = None,
                                   request_id: str | None = None) -> dict[str, Any]:
        return await self.reconcile_pi_runner_checkpoint(
            run_id, kind="pi_timeout", task_id=task_id, request_id=request_id)

    async def reconcile_pi_stopped(self, run_id: str, *, task_id: int | None = None,
                                   request_id: str | None = None) -> dict[str, Any]:
        return await self.reconcile_pi_runner_checkpoint(
            run_id, kind="pi_stopped", task_id=task_id, request_id=request_id)

    def consume_pi_runner_checkpoint(self, run_id: str, *, task_id: int, prior_request_id: str,
                                     resume_request_id: str, kind: str) -> dict[str, Any]:
        """Atomically consume one runner checkpoint. Timeout and Stop share the rule.

        The prior request identity may be used only once and is tagged with the
        new attempt before Pi starts. Old timeout journals keep their messages
        and ``resuming_timeout`` status; Stop uses ``resuming_stopped``.
        """
        if kind == "pi_timeout":
            unavailable: type[PiTimeoutUnavailable] | type[PiStopUnavailable] = PiTimeoutUnavailable
            label, resuming = "timeout", "resuming_timeout"
        elif kind == "pi_stopped":
            unavailable = PiStopUnavailable
            label, resuming = "stop", "resuming_stopped"
        else:
            raise PiQuestionUnavailable("Pi resume checkpoint is not available")
        journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
        if not journal.is_file():
            raise unavailable("Pi run journal not found")
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise unavailable("Pi run journal is unreadable") from exc
        if data.get("status") != kind:
            raise unavailable(f"Pi {label} checkpoint is not available for this resume")
        if not valid_pi_session_id(data.get("pi_session")):
            raise unavailable(f"Pi {label} checkpoint has no valid persisted session")
        if data.get("run_id") != run_id or data.get("task_id") != task_id:
            raise unavailable("Pi checkpoint identity mismatch")
        if data.get("request_id") != prior_request_id:
            raise unavailable("Pi checkpoint request identity mismatch")
        if resume_request_id == prior_request_id:
            raise unavailable("Pi resume requires a new request identity")
        if data.get("resume_request_id") is not None:
            raise unavailable(f"Pi {label} checkpoint was already consumed")
        data["resume_request_id"] = resume_request_id
        data["status"] = resuming
        temp = journal.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(journal)
        return data

    def consume_pi_timeout(self, run_id: str, *, task_id: int, prior_request_id: str,
                           resume_request_id: str) -> dict[str, Any]:
        """Atomically consume the prior timeout checkpoint for a new resume."""
        return self.consume_pi_runner_checkpoint(
            run_id, task_id=task_id, prior_request_id=prior_request_id,
            resume_request_id=resume_request_id, kind="pi_timeout")

    def consume_pi_stopped(self, run_id: str, *, task_id: int, prior_request_id: str,
                           resume_request_id: str) -> dict[str, Any]:
        """Atomically consume the prior operator-stop checkpoint for a new resume."""
        return self.consume_pi_runner_checkpoint(
            run_id, task_id=task_id, prior_request_id=prior_request_id,
            resume_request_id=resume_request_id, kind="pi_stopped")

    def consume_pi_question(self, run_id: str, *, task_id: int, prior_request_id: str,
                            resume_request_id: str) -> dict[str, Any]:
        """Atomically consume the prior question checkpoint for a new resume.

        The prior ``request_id`` may be used only once. The journal is moved to
        ``resuming`` and tagged with the new attempt's ``resume_request_id``
        before Pi starts, so a duplicate or replayed resume fails closed without
        launching a second Pi process or clobbering the winning attempt.
        """
        journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
        if not journal.is_file():
            raise PiQuestionUnavailable("Pi run journal not found")
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PiQuestionUnavailable("Pi run journal is unreadable") from exc
        if data.get("status") != "pi_question":
            raise PiQuestionUnavailable("Pi question checkpoint is not available for this resume")
        if data.get("run_id") != run_id or data.get("task_id") != task_id:
            raise PiQuestionUnavailable("Pi checkpoint identity mismatch")
        if data.get("request_id") != prior_request_id:
            raise PiQuestionUnavailable("Pi checkpoint request identity mismatch")
        if resume_request_id == prior_request_id:
            raise PiQuestionUnavailable("Pi resume requires a new request identity")
        if data.get("resume_request_id") is not None:
            raise PiQuestionUnavailable("Pi question checkpoint was already consumed")
        data["resume_request_id"] = resume_request_id
        data["status"] = "resuming"
        temp = journal.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(journal)
        return data

    async def resume_pi(self, run_id: str, *, task_id: int | None = None, request_id: str | None = None,
                        execute: bool = False) -> dict[str, Any]:
        """Explicitly continue a checkpointed Pi run after manual verification.

        The dry-run default only verifies identity, lease and fingerprint and
        returns the safe action. ``execute=True`` re-runs Unity and then
        commit/push through the fail-closed tracked-only commit path using the
        checkpoint's push lease.
        """
        plan = await self.reconcile_pi(run_id, task_id=task_id, request_id=request_id)
        checkpoint = plan["checkpoint"]
        action = "commit-and-push"
        if not execute:
            return {"status": "pi_finished", "action": action, "run_id": run_id,
                    "task_id": checkpoint["task_id"], "worktree": str(plan["path"])}
        path, ref, base, data = plan["path"], plan["ref"], plan["base"], plan["data"]
        if not self.unity:
            raise RuntimeError("Unity Editor is required")
        entry = {key: data[key] for key in ("version", "run_id", "request_id", "task_id", "branch_name") if key in data}
        if "guard" in data:
            entry["guard"] = data["guard"]
        log_path = self.worktrees / ".pi-runs" / f"{run_id}-unity.log"
        async with self.unity_queue:
            with self.unity_mutex():
                code, _ = await self.execute(self.unity_command(path, log_path))
        if code:
            raise UnityCompilationError("Unity batchmode failed")
        await self.check_pi_checkout(path, ref, base)
        await self.commit_pi_worktree(path, checkpoint, entry["task_id"])
        sha = (await self.checked(["git", "rev-parse", "HEAD"], path)).strip()
        if not PI_SHA.fullmatch(sha):
            raise RuntimeError("Invalid commit SHA")
        guard = data.get("guard") or {}
        if guard:
            await self.check_pi_origin(path, guard)
            if sha == base:
                raise RuntimeError("Resume did not produce a new commit")
            await self.checked(["git", "merge-base", "--is-ancestor", base, sha], path)
            if not guard.get("branch_exists"):
                main = (await self.checked(["git", "ls-remote", "--heads", "origin", "refs/heads/main"], path)).split()
                if not main or main[0] != base:
                    raise RuntimeError("Main changed during the Pi run")
        lease = [f"--force-with-lease={ref}:{base if guard.get('branch_exists') else ''}"]
        self.write_pi_journal(run_id, {**entry, "status": "pushing", "sha": sha, "checkpoint": checkpoint})
        await self.checked(["git", "push", *lease, "origin", f"{sha}:{ref}"], path)
        outcome = {"status": "completed", "sha": sha, "summary": "Resumed from Pi checkpoint.",
                   "unity": "Unity batchmode completed successfully."}
        self.write_pi_journal(run_id, {**entry, **outcome, "checkpoint": checkpoint})
        return {**outcome, "run_id": run_id, "task_id": entry["task_id"]}

    async def assign_pi(self, message: dict[str, Any]) -> None:
        if not valid_assignment(message) or self.pi_config is None:
            return
        if message.get("prior_run"):
            await self.assign_pi_resume(message)
            return
        ids = correlation(message)
        run_id, task_id = ids["run_id"], ids["task_id"]
        directory = self.worktrees / ".pi-runs"
        journal = directory / f"{run_id}.json"
        reply = {"type": PI_RESULT, **ids}
        roster: asyncio.Queue = asyncio.Queue(maxsize=1)
        latest = {"active_agents": [], "subagents": [], "root": None}

        def push_roster():
            if roster.full():
                roster.get_nowait()
            roster.put_nowait({**latest})

        def on_roster(agents):
            latest["active_agents"] = [asdict(agent) for agent in agents]
            push_roster()

        def on_subagents(agents):
            latest["subagents"] = [asdict(agent) for agent in agents]
            push_roster()

        def on_root(snapshot):
            latest["root"] = asdict(snapshot) if snapshot is not None else None
            push_roster()

        async def publish_roster():
            while True:
                await self.send({"type": PI_ROSTER, **ids, **(await roster.get())})

        def record(data):
            self.write_pi_journal(run_id, data)

        guard = message.get("guard")
        accept = set(message.get("accept") or ())
        entry = {**ids, "branch_name": message["branch_name"]}
        if guard:
            entry["guard"] = guard

        async def progress(phase: str, message: str | None = None) -> None:
            if "progress" not in accept:
                return
            payload: dict[str, Any] = {"type": PI_PROGRESS, **ids, "phase": phase}
            if message is not None:
                payload["message"] = message
            await self.send(payload)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with journal.open("x", encoding="utf-8") as stream:
                json.dump({**entry, "status": "started"}, stream)
        except OSError:
            await self.send({**reply, "status": "uncertain", "error": "Run journal exists or is unavailable"})
            return

        phase = "prepare"
        sha = None
        failure_reason = "unknown"
        checkpoint: dict[str, Any] | None = None
        session: str | None = None
        sent = {"terminal": False}
        try:
            await progress("prepare")
            if not self.unity:
                raise RuntimeError("Unity Editor is required")
            if guard:
                await self.check_pi_origin(self.repo, guard)
            path, base = await self.prepare_pi_worktree(message)
            ref = f"refs/heads/{message['branch_name']}"
            # prepare_pi_worktree/check_pi_checkout already verified HEAD == base.
            checkpoint = await self.build_pi_checkpoint(message, path, base, base, "clean_base")
            record({**entry, "status": "prepared", "checkpoint": checkpoint})
            phase = "pi"
            await progress("pi")
            prompt = (
                "Implement only the approved plan in this Unity checkout. Use the specific "
                "approved-plan and accepted-answer excerpts provided below; do not access YouGile, "
                "export chats or repository data, or read credentials/keys. If a required product "
                'decision is missing, return a blocker as raw JSON {"questions":["..."]} instead of '
                "guessing. Never include local paths, diffs, credentials or YouGile content. "
                "Address review notes. Do not commit, push, switch branches, or create a PR. "
                "Wait for all subagents. Return a short implementation summary.\n\n"
                f"Approved plan:\n{message['approved_plan']}\n\nReview notes:\n{message['review_notes']}"
            )
            run_state = {**entry, "status": "pi_running", "checkpoint": checkpoint}
            record(run_state)

            def on_session(session_id):
                nonlocal session
                session = session_id
                run_state["pi_session"] = session_id
                record({**run_state})

            def on_process_start(pid, pgid):
                if os.name != "posix" or pgid is None:
                    return
                ident = self._pi_process_identity(pid, pgid, run_id, ids["request_id"])
                if ident is None:
                    return
                self._pi_containment[(run_id, ids["request_id"])] = ident
                run_state["process"] = {key: ident[key] for key in ("pid", "pgid", "sid", "starttime")}
                record({**run_state})

            containment_id = self._begin_pi_containment(run_id, ids["request_id"])
            publisher = asyncio.create_task(publish_roster())
            attempt_stop = self._pi_attempt_stop
            if attempt_stop is not None and not pi_ids_equal(attempt_stop.ids, ids):
                attempt_stop = None
            active_stop = attempt_stop if attempt_stop is not None and attempt_stop.enabled and not attempt_stop.closed else None
            try:
                try:
                    result = await self.run_pi_with_soft_deadline(
                        path, prompt, containment_id=containment_id, stop=active_stop,
                        persist_session=True, new_session=True,
                        on_process_start=on_process_start, on_session=on_session,
                        on_active_agents=on_roster, on_subagents=on_subagents,
                        on_root_snapshot=on_root)
                    if result.root is not None:
                        latest["root"] = asdict(result.root)
                except PiOperatorStop:
                    # Shutdown has finished. Prove the tree before containment ends.
                    await self._settle_operator_stop(
                        message=message, path=path, base=base, ref=ref, reply=reply, entry=entry,
                        run_state=run_state, session=session, record=record, checkpoint=checkpoint,
                        sent=sent)
                    return
                except PiError as exc:
                    if exc.reason == "timeout" and "timeout_checkpointed" in accept:
                        if valid_pi_session_id(session) is None:
                            raise
                        timeout_checkpoint = await self.build_pi_timeout_checkpoint(
                            message, path, base, ref)
                        if timeout_checkpoint is not None:
                            record({**run_state, "status": "pi_timeout", "checkpoint": timeout_checkpoint,
                                    "pi_session": session})
                            sent["terminal"] = True
                            await self.send({**reply, "status": PI_TIMEOUT_CHECKPOINTED,
                                             "error": "Pi Unity phase timed out with a durable checkpoint",
                                             "reason": "timeout"})
                            return
                    raise
            finally:
                await self._release_and_emit_stop(
                    publisher, ids, latest, run_id, ids["request_id"],
                    sent=sent, reply=reply, attempt_stop=attempt_stop)
            if (result.disposition != "started" or result.error or result.stop_reason != "stop"
                    or result.active_agents or not result.text.strip()):
                failure_reason = pi_failure_reason(result=result)
                raise RuntimeError("Pi did not complete implementation")
            await self.check_pi_checkout(path, ref, base)
            questions = parse_pi_questions(result.text)
            if questions is None and pi_question_contract(result.text):
                failure_reason = "unknown"
                raise RuntimeError("Pi returned an invalid blocking-question payload")
            if questions is not None:
                if "question" not in accept:
                    failure_reason = "unknown"
                    raise RuntimeError("Pi asked a blocking question but the server does not accept questions")
                checkpoint = await self.build_pi_checkpoint(message, path, base, base, "pi_question")
                record({**entry, "status": "pi_question", "checkpoint": checkpoint, "questions": questions})
                phase = "question"
                await progress("question", "; ".join(questions))
                link = pi_question_link(guard, message["branch_name"])
                await self.send({**ids, "type": PI_QUESTION, "questions": questions,
                                 **({"link": link} if link else {})})
                return
            checkpoint = await self.build_pi_checkpoint(message, path, base, base, "pi_finished")
            record({**entry, "status": "pi_finished", "checkpoint": checkpoint})
            phase = "unity"
            await progress("unity")
            log_path = directory / f"{run_id}-unity.log"
            async with self.unity_queue:
                with self.unity_mutex():
                    code, _ = await self.execute(self.unity_command(path, log_path))
            if code:
                raise UnityCompilationError("Unity batchmode failed")
            await self.check_pi_checkout(path, ref, base)
            phase = "commit"
            await progress("commit")
            await self.commit_pi_worktree(path, checkpoint, task_id)
            sha = (await self.checked(["git", "rev-parse", "HEAD"], path)).strip()
            if not PI_SHA.fullmatch(sha):
                raise RuntimeError("Invalid commit SHA")
            lease = []
            if guard:
                if message["review_notes"] and sha == base:
                    raise RuntimeError("Revision did not produce a new commit")
                await self.check_pi_origin(path, guard)
                await self.checked(["git", "merge-base", "--is-ancestor", base, sha], path)
                if not guard["branch_exists"]:
                    main = (await self.checked(["git", "ls-remote", "--heads", "origin", "refs/heads/main"], path)).split()
                    if not main or main[0] != base:
                        raise RuntimeError("Main changed during the first assignment")
                lease = [f"--force-with-lease={ref}:{base if guard['branch_exists'] else ''}"]
            phase = "push"
            await progress("push")
            record({**entry, "status": "pushing", "sha": sha, "checkpoint": checkpoint})
            await self.checked(["git", "push", *lease, "origin", f"{sha}:{ref}"], path)
            outcome = {"status": "completed", "sha": sha, "summary": result.text,
                       "unity": "Unity batchmode completed successfully.",
                       "checkpoint": checkpoint}
        except Exception as exc:
            # Reason stays in the sanitized set. The error string and the log carry
            # only a redacted summary; raw subprocess output is not written out.
            log_pi_phase_failure("assignment", phase, run_id, exc)
            if sent.get("terminal"):
                return
            if failure_reason == "unknown":
                failure_reason = pi_failure_reason(exc=exc)
            outcome = {"status": "uncertain" if phase == "push" else "failed",
                       "error": pi_phase_failure_error(phase, exc),
                       "reason": sanitize_pi_failure_reason(failure_reason)}
            if phase == "push":
                outcome["sha"] = sha
        if sent.get("terminal"):
            return
        try:
            record({**entry, **outcome, **({"checkpoint": checkpoint} if checkpoint is not None else {})})
        except OSError:
            reason = outcome.get("reason")
            outcome = {"status": "uncertain", "error": "Could not persist Pi Unity outcome"}
            if reason is not None:
                outcome["reason"] = reason
        await self.send({**reply, **outcome})

    def pi_resume_kind(self, run_id: str) -> str | None:
        """Return the resumable journal kind (question, timeout or stop), or None."""
        journal = self.worktrees / ".pi-runs" / f"{run_id}.json"
        if not journal.is_file():
            return None
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        status = data.get("status")
        return status if status in ("pi_question", "pi_timeout", "pi_stopped") else None

    async def assign_pi_resume(self, message: dict[str, Any]) -> None:
        """Continue a checkpointed question, timeout or operator-stop run without a new worktree."""
        ids = correlation(message)
        run_id, task_id = ids["run_id"], ids["task_id"]
        directory = self.worktrees / ".pi-runs"
        reply = {"type": PI_RESULT, **ids}
        roster: asyncio.Queue = asyncio.Queue(maxsize=1)
        latest = {"active_agents": [], "subagents": [], "root": None}

        def push_roster():
            if roster.full():
                roster.get_nowait()
            roster.put_nowait({**latest})

        def on_roster(agents):
            latest["active_agents"] = [asdict(agent) for agent in agents]
            push_roster()

        def on_subagents(agents):
            latest["subagents"] = [asdict(agent) for agent in agents]
            push_roster()

        def on_root(snapshot):
            latest["root"] = asdict(snapshot) if snapshot is not None else None
            push_roster()

        async def publish_roster():
            while True:
                await self.send({"type": PI_ROSTER, **ids, **(await roster.get())})

        def record(data):
            self.write_pi_journal(run_id, data)

        guard = message.get("guard")
        accept = set(message.get("accept") or ())
        entry = {**ids, "branch_name": message["branch_name"],
                 "prior_run": message["prior_run"], "prior_request_id": message["prior_request_id"]}
        if guard:
            entry["guard"] = guard

        async def progress(phase: str, text: str | None = None) -> None:
            if "progress" not in accept:
                return
            payload: dict[str, Any] = {"type": PI_PROGRESS, **ids, "phase": phase}
            if text is not None:
                payload["message"] = text
            await self.send(payload)

        phase = "prepare"
        sha = None
        failure_reason = "unknown"
        checkpoint: dict[str, Any] | None = None
        session: str | None = None

        # Validate and atomically consume the prior checkpoint before any Pi
        # process starts. A pre-flight failure must not overwrite a journal that
        # belongs to another (or already consumed) attempt.
        kind = self.pi_resume_kind(run_id)
        try:
            await progress("prepare")
            if not self.unity:
                raise RuntimeError("Unity Editor is required")
            # A resume continues the *same* run from its own checkpoint and must
            # arrive as a new attempt. Reject any other pairing before the
            # checkpoint is read or consumed, so it stays available for the
            # legitimate server retry.
            if message.get("prior_run") != run_id:
                raise RuntimeError("Pi resume prior run identity mismatch")
            if message.get("request_id") == message.get("prior_request_id"):
                raise RuntimeError("Pi resume requires a new request identity")
            if kind == "pi_question":
                plan = await self.reconcile_pi_question(
                    run_id, task_id=task_id, request_id=message["prior_request_id"])
            elif kind == "pi_timeout":
                plan = await self.reconcile_pi_timeout(
                    run_id, task_id=task_id, request_id=message["prior_request_id"])
            elif kind == "pi_stopped":
                plan = await self.reconcile_pi_stopped(
                    run_id, task_id=task_id, request_id=message["prior_request_id"])
            else:
                raise PiQuestionUnavailable("Pi resume checkpoint is not available")
            path, base, ref = plan["path"], plan["base"], plan["ref"]
            if kind in ("pi_timeout", "pi_stopped"):
                session = valid_pi_session_id(plan["data"].get("pi_session"))
                if session is None:
                    unavailable = PiTimeoutUnavailable if kind == "pi_timeout" else PiStopUnavailable
                    label = "timeout" if kind == "pi_timeout" else "stop"
                    raise unavailable(f"Pi {label} checkpoint has no valid persisted session")
                entry["pi_session"] = session
                entry["resume_request_id"] = ids["request_id"]
            stored_guard = plan["data"].get("guard") or {}
            if guard and (guard.get("repo") != stored_guard.get("repo")
                          or guard.get("base") != stored_guard.get("base")
                          or guard.get("branch_exists") != stored_guard.get("branch_exists")):
                raise RuntimeError("Pi resume guard mismatch")
            # Stop Continue validates the saved proof itself. Timeout journals keep
            # the older confirm rules so a legacy ``process``-only checkpoint still resumes.
            if kind == "pi_stopped" and not self.saved_pi_stopped_proof_ok(
                    plan["data"], run_id, message["prior_request_id"]):
                raise PiStopUnavailable("Pi stop process tree proof is not valid")
            if kind in ("pi_timeout", "pi_stopped") and not await self.confirm_pi_process_tree_stopped(
                    path, run_id=run_id, request_id=message["prior_request_id"]):
                unavailable = PiTimeoutUnavailable if kind == "pi_timeout" else PiStopUnavailable
                label = "timeout" if kind == "pi_timeout" else "stop"
                raise unavailable(f"Pi {label} process tree is not confirmed stopped")
            if kind == "pi_question":
                self.consume_pi_question(
                    run_id, task_id=task_id, prior_request_id=message["prior_request_id"],
                    resume_request_id=message["request_id"])
            elif kind == "pi_timeout":
                self.consume_pi_timeout(
                    run_id, task_id=task_id, prior_request_id=message["prior_request_id"],
                    resume_request_id=message["request_id"])
            else:
                self.consume_pi_stopped(
                    run_id, task_id=task_id, prior_request_id=message["prior_request_id"],
                    resume_request_id=message["request_id"])
            checkpoint = plan["checkpoint"]
        except (PiQuestionUnavailable, PiTimeoutUnavailable, PiStopUnavailable):
            await self.send({**reply, "status": "uncertain",
                             "error": "Pi resume checkpoint is not available for this resume"})
            return
        except Exception as exc:
            failure_reason = pi_failure_reason(exc=exc)
            await self.send({**reply, "status": "failed",
                             "error": "Pi Unity resume preflight failed",
                             "reason": sanitize_pi_failure_reason(failure_reason)})
            return

        phase = "pi"
        sent = {"terminal": False}
        try:
            await progress("pi")
            if kind == "pi_timeout":
                prompt = (
                    "Continue this Unity task in the existing worktree from the exact state captured by the "
                    "previous Pi timeout checkpoint. Do not prepare a new checkout, do not access YouGile, "
                    "export chats or repository data, or read credentials/keys. The previous attempt was "
                    "interrupted by a timeout; this is a continuation of the same session. Finish the "
                    "interrupted implementation from the current worktree state. If a required product "
                    'decision is missing, return a blocker as raw JSON {"questions":["..."]}. Never include '
                    "local paths, diffs, credentials or YouGile content. Do not commit, push, switch branches, "
                    "or create a PR. Wait for all subagents. Return a short implementation summary.\n\n"
                    f"Approved plan and accepted answers:\n{message['approved_plan']}\n\nReview notes:\n{message['review_notes']}"
                )
            elif kind == "pi_stopped":
                prompt = (
                    "Continue this Unity task in the existing worktree from the exact state captured by the "
                    "previous Pi stop checkpoint. Do not prepare a new checkout, do not access YouGile, "
                    "export chats or repository data, or read credentials/keys. The previous attempt was "
                    "stopped by the operator; this is a continuation of the same session. Finish the "
                    "interrupted implementation from the current worktree state. If a required product "
                    'decision is missing, return a blocker as raw JSON {"questions":["..."]}. Never include '
                    "local paths, diffs, credentials or YouGile content. Do not commit, push, switch branches, "
                    "or create a PR. Wait for all subagents. Return a short implementation summary.\n\n"
                    f"Approved plan and accepted answers:\n{message['approved_plan']}\n\nReview notes:\n{message['review_notes']}"
                )
            else:
                prompt = (
                    "Continue this Unity task in the existing worktree from the exact state captured by the "
                    "previous Pi question checkpoint. Do not prepare a new checkout, do not access YouGile, "
                    "export chats or repository data, or read credentials/keys. Use the accepted answers below "
                    "to resolve the previously blocking decision, then finish the implementation. If another "
                    'required product decision is missing, return a blocker as raw JSON {"questions":["..."]}. '
                    "Never include local paths, diffs, credentials or YouGile content. Do not commit, push, "
                    "switch branches, or create a PR. Wait for all subagents. Return a short implementation summary.\n\n"
                    f"Approved plan and accepted answers:\n{message['approved_plan']}\n\nReview notes:\n{message['review_notes']}"
                )
            containment_id = self._begin_pi_containment(run_id, ids["request_id"])
            publisher = asyncio.create_task(publish_roster())
            attempt_stop = self._pi_attempt_stop
            if attempt_stop is not None and not pi_ids_equal(attempt_stop.ids, ids):
                attempt_stop = None
            active_stop = attempt_stop if attempt_stop is not None and attempt_stop.enabled and not attempt_stop.closed else None
            # A repeated timeout after timeout-resume must not offer another timeout
            # checkpoint. A stop-resume is a new attempt and may checkpoint its first timeout.
            runner_resume = kind in ("pi_timeout", "pi_stopped")
            # Question handling stays the same. When this attempt negotiated Stop,
            # persist a session so an operator stop can checkpoint the current attempt.
            persist_question_session = kind == "pi_question" and PI_STOP_CHECKPOINTED in accept
            run_state = {**entry, "status": "pi_running", "checkpoint": checkpoint}
            if session is not None:
                run_state["pi_session"] = session
            try:
                if runner_resume or persist_question_session:
                    record(run_state)

                    def on_process_start(pid, pgid):
                        if os.name != "posix" or pgid is None:
                            return
                        ident = self._pi_process_identity(pid, pgid, run_id, ids["request_id"])
                        if ident is None:
                            return
                        self._pi_containment[(run_id, ids["request_id"])] = ident
                        run_state["process"] = {key: ident[key] for key in ("pid", "pgid", "sid", "starttime")}
                        record({**run_state})

                    def on_session(session_id):
                        nonlocal session
                        session = session_id
                        run_state["pi_session"] = session_id
                        record({**run_state})

                try:
                    if runner_resume:
                        result = await self.run_pi_with_soft_deadline(
                            path, prompt, containment_id=containment_id, stop=active_stop,
                            session_id=session, new_session=True,
                            on_process_start=on_process_start,
                            on_active_agents=on_roster, on_subagents=on_subagents,
                            on_root_snapshot=on_root)
                    elif persist_question_session:
                        result = await self.run_pi_with_soft_deadline(
                            path, prompt, containment_id=containment_id, stop=active_stop,
                            persist_session=True, new_session=True,
                            on_process_start=on_process_start, on_session=on_session,
                            on_active_agents=on_roster, on_subagents=on_subagents,
                            on_root_snapshot=on_root)
                    else:
                        result = await self.run_pi_with_soft_deadline(
                            path, prompt, containment_id=containment_id,
                            on_active_agents=on_roster, on_subagents=on_subagents,
                            on_root_snapshot=on_root)
                    if result.root is not None:
                        latest["root"] = asdict(result.root)
                except PiOperatorStop:
                    await self._settle_operator_stop(
                        message=message, path=path, base=base, ref=ref, reply=reply, entry=entry,
                        run_state=run_state, session=session, record=record, checkpoint=checkpoint,
                        sent=sent)
                    return
                except PiError as exc:
                    # A stop-resume is a new attempt: its first timeout may still
                    # checkpoint. Only a resume that itself came from a timeout
                    # is forbidden from offering another timeout checkpoint.
                    if (kind == "pi_stopped" and exc.reason == "timeout"
                            and "timeout_checkpointed" in accept
                            and valid_pi_session_id(session) is not None):
                        timeout_checkpoint = await self.build_pi_timeout_checkpoint(
                            message, path, base, ref)
                        if timeout_checkpoint is not None:
                            record({**run_state, "status": "pi_timeout",
                                    "checkpoint": timeout_checkpoint, "pi_session": session})
                            sent["terminal"] = True
                            await self.send({**reply, "status": PI_TIMEOUT_CHECKPOINTED,
                                             "error": "Pi Unity phase timed out with a durable checkpoint",
                                             "reason": "timeout"})
                            return
                    raise
            finally:
                await self._release_and_emit_stop(
                    publisher, ids, latest, run_id, ids["request_id"],
                    sent=sent, reply=reply, attempt_stop=attempt_stop)
            if (result.disposition != "started" or result.error or result.stop_reason != "stop"
                    or result.active_agents or not result.text.strip()):
                failure_reason = pi_failure_reason(result=result)
                raise RuntimeError("Pi did not complete implementation")
            await self.check_pi_checkout(path, ref, base)
            questions = parse_pi_questions(result.text)
            if questions is None and pi_question_contract(result.text):
                failure_reason = "unknown"
                raise RuntimeError("Pi returned an invalid blocking-question payload")
            if questions is not None:
                if "question" not in accept:
                    failure_reason = "unknown"
                    raise RuntimeError("Pi asked a blocking question but the server does not accept questions")
                checkpoint = await self.build_pi_checkpoint(message, path, base, base, "pi_question")
                record({**entry, "status": "pi_question", "checkpoint": checkpoint, "questions": questions})
                phase = "question"
                await progress("question", "; ".join(questions))
                link = pi_question_link(guard, message["branch_name"])
                await self.send({**ids, "type": PI_QUESTION, "questions": questions,
                                 **({"link": link} if link else {})})
                return
            checkpoint = await self.build_pi_checkpoint(message, path, base, base, "pi_finished")
            record({**entry, "status": "pi_finished", "checkpoint": checkpoint})
            phase = "unity"
            await progress("unity")
            log_path = directory / f"{run_id}-unity.log"
            async with self.unity_queue:
                with self.unity_mutex():
                    code, _ = await self.execute(self.unity_command(path, log_path))
            if code:
                raise UnityCompilationError("Unity batchmode failed")
            await self.check_pi_checkout(path, ref, base)
            phase = "commit"
            await progress("commit")
            await self.commit_pi_worktree(path, checkpoint, task_id)
            sha = (await self.checked(["git", "rev-parse", "HEAD"], path)).strip()
            if not PI_SHA.fullmatch(sha):
                raise RuntimeError("Invalid commit SHA")
            lease = []
            if guard:
                if message["review_notes"] and sha == base:
                    raise RuntimeError("Revision did not produce a new commit")
                await self.check_pi_origin(path, guard)
                await self.checked(["git", "merge-base", "--is-ancestor", base, sha], path)
                if not guard["branch_exists"]:
                    main = (await self.checked(["git", "ls-remote", "--heads", "origin", "refs/heads/main"], path)).split()
                    if not main or main[0] != base:
                        raise RuntimeError("Main changed during the Pi resume")
                lease = [f"--force-with-lease={ref}:{base if guard['branch_exists'] else ''}"]
            phase = "push"
            await progress("push")
            record({**entry, "status": "pushing", "sha": sha, "checkpoint": checkpoint})
            await self.checked(["git", "push", *lease, "origin", f"{sha}:{ref}"], path)
            outcome = {"status": "completed", "sha": sha, "summary": result.text,
                       "unity": "Unity batchmode completed successfully.",
                       "checkpoint": checkpoint}
        except Exception as exc:
            log_pi_phase_failure("resume", phase, run_id, exc)
            if sent.get("terminal"):
                return
            if failure_reason == "unknown":
                failure_reason = pi_failure_reason(exc=exc)
            outcome = {"status": "uncertain" if phase == "push" else "failed",
                       "error": pi_phase_failure_error(phase, exc),
                       "reason": sanitize_pi_failure_reason(failure_reason)}
            if phase == "push":
                outcome["sha"] = sha
        if sent.get("terminal"):
            return
        try:
            record({**entry, **outcome, **({"checkpoint": checkpoint} if checkpoint is not None else {})})
        except OSError:
            reason = outcome.get("reason")
            outcome = {"status": "uncertain", "error": "Could not persist Pi Unity outcome"}
            if reason is not None:
                outcome["reason"] = reason
        await self.send({**reply, **outcome})

    def acknowledge_pi(self, message: dict[str, Any]) -> None:
        """Record the server's durable ACK for a terminal Pi message.

        Only an ACK whose complete correlation (``version``, ``run_id``,
        ``request_id``, ``task_id``) matches the journal by value *and* type may
        confirm a durable question result. Malformed identities are ignored, so
        a wrong or replayed ACK never marks another attempt as acknowledged.
        """
        ids = pi_message_ids(message)
        if ids is None:
            return
        journal = self.worktrees / ".pi-runs" / f"{ids['run_id']}.json"
        if not journal.is_file():
            return
        try:
            data = json.loads(journal.read_text(encoding="utf-8"))
            if data.get("status") not in ("pi_question", "pi_timeout", "pi_stopped"):
                return
            if not pi_ids_equal(data, ids):
                return
            data["acked"] = True
            temp = journal.with_suffix(".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            temp.replace(journal)
        except (OSError, ValueError):
            return

    async def connect_pi(self) -> None:
        url = self.server.rstrip("/") + "/pi-v1"
        async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {self.token}",
                                                              "X-Pi-Worker-Guard": "1",
                                                              PI_CAPABILITY_HEADER: PI_CAPABILITY_TOKENS},
                                      subprotocols=[PI_SUBPROTOCOL], ping_interval=20) as websocket:
            if websocket.subprotocol != PI_SUBPROTOCOL:
                return
            self.websocket = websocket
            job = None
            active_ids = None
            self._pi_attempt_stop = None
            self._pi_slot_free = False
            try:
                async for raw in websocket:
                    message = json.loads(raw)
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == PI_ACK:
                        self.acknowledge_pi(message)
                        continue
                    if message.get("type") == PI_STOP:
                        # Ignore frames that are not for the open attempt. A repeat
                        # or a stale request_id must not arm another stop.
                        stop = self._pi_attempt_stop
                        if stop is not None:
                            stop.request(message)
                        continue
                    if message.get("type") == PI_CLEANUP:
                        if not valid_cleanup(message):
                            continue
                        task_id = int(message["task_id"])
                        if job is not None and not job.done() and active_ids is not None and active_ids["task_id"] == task_id:
                            await self.send({**message, "type": PI_CLEANUP_FAILED,
                                             "error": "Задача ещё выполняется"})
                            continue
                        try:
                            await self.cleanup(message)
                        except (OSError, RuntimeError, ValueError) as exc:
                            await self.send({**message, "type": PI_CLEANUP_FAILED,
                                             "error": str(exc)[:MAX_CLEANUP_ERROR_LEN]})
                        else:
                            await self.send({**message, "type": PI_CLEANED})
                        continue
                    if not valid_assignment(message):
                        continue
                    ids = correlation(message)
                    if job is not None and not job.done():
                        # Stop has already freed the local slot and is only emitting
                        # its terminal. Wait for that tail; rejecting here races the
                        # backend, which may ASSIGN as soon as it accepts the terminal.
                        if self._pi_slot_free and ids != active_ids:
                            await asyncio.gather(job, return_exceptions=True)
                        elif ids != active_ids:
                            await self.send({"type": PI_RESULT, **ids, "status": "uncertain",
                                             "error": "Pi Unity Worker already has an active assignment"})
                            continue
                        else:
                            continue
                    if job is not None:
                        await asyncio.gather(job, return_exceptions=True)
                    self._pi_slot_free = False
                    active_ids = ids
                    if self._pi_attempt_stop is not None:
                        self._pi_attempt_stop.close()
                    self._pi_attempt_stop = PiAttemptStop(ids, message.get("accept"))
                    job = asyncio.create_task(self.assign_pi(message))
            finally:
                self.websocket = None
                if self._pi_attempt_stop is not None:
                    self._pi_attempt_stop.close()
                    self._pi_attempt_stop = None
                if job is not None:
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(10)
            await self.send({"type": "HEARTBEAT"})

    async def connect(self) -> None:
        async with websockets.connect(self.server, additional_headers={"Authorization": f"Bearer {self.token}"}, ping_interval=20) as websocket:
            self.websocket = websocket
            heartbeat = asyncio.create_task(self.heartbeat())

            def job_finished(job: asyncio.Task[Any], task_id: int) -> None:
                if self.jobs.get(task_id) is job:
                    self.jobs.pop(task_id)

            try:
                async for raw in websocket:
                    message = json.loads(raw)
                    if message.get("type") == "ASSIGN_TASK":
                        task_id = int(message["task_id"])
                        await self.cancel(task_id)
                        task = asyncio.create_task(self.assign(message))
                        self.jobs[task_id] = task
                        task.add_done_callback(lambda job, task_id=task_id: job_finished(job, task_id))
                    elif message.get("type") == "CANCEL_TASK":
                        await self.cancel(int(message["task_id"]))
                    elif message.get("type") == "CLEANUP_WORKTREE":
                        try:
                            await self.cleanup(message)
                        except (OSError, RuntimeError, ValueError) as exc:
                            await self.log(int(message["task_id"]), f"Не удалось очистить worktree: {exc}\n")
                        else:
                            await self.send({**message, "type": "WORKTREE_CLEANED"})
            finally:
                heartbeat.cancel()
                running = list(self.jobs.values())
                for task in running:
                    task.cancel()
                await asyncio.gather(heartbeat, *running, return_exceptions=True)
                self.websocket = None

    async def run(self) -> None:
        while not self.stopping:
            try:
                await (self.connect_pi() if self.pi_config else self.connect())
            except (OSError, websockets.WebSocketException) as exc:
                print(f"Подключение потеряно: {exc}; повтор через 5 секунд")
            if not self.stopping:
                await asyncio.sleep(5)


def main() -> None:
    configure_worker_logging()
    parser = argparse.ArgumentParser(description="Локальный Unity Worker")
    parser.add_argument("--server", default=os.getenv("ORCHESTRATOR_WS", "ws://localhost:8000/ws/worker"))
    parser.add_argument("--token", default=os.getenv("ORCHESTRATOR_WORKER_TOKEN", "change-me-worker-token"))
    parser.add_argument("--repo", default=os.getenv("UNITY_REPO", "."))
    parser.add_argument("--worktrees", default=os.getenv("UNITY_WORKTREES", "./worktrees"))
    parser.add_argument("--library", default=os.getenv("UNITY_REFERENCE_LIBRARY"))
    parser.add_argument("--unity", default=os.getenv("UNITY_EDITOR"))
    parser.add_argument("--pi-command-json", help='Enable Pi-only mode with a local JSON argv, e.g. ["pi"]')
    parser.add_argument("--pi-timeout", type=float, default=7200,
                        help="Pi Unity deadline in seconds (default: 7200)")
    parser.add_argument("--reconcile-pi", help="Dry-run: verify a Pi checkpoint and print the safe action")
    parser.add_argument("--resume-pi", help="Continue a Pi checkpoint; pass --execute to run Unity, commit and push")
    parser.add_argument("--execute", action="store_true", help="Allow --resume-pi to mutate the worktree and remote")
    args = parser.parse_args()
    if args.reconcile_pi and args.resume_pi:
        parser.error("--reconcile-pi and --resume-pi are mutually exclusive")
    if args.resume_pi and not args.execute:
        parser.error("--resume-pi requires --execute to mutate the worktree and remote")
    if args.execute and not args.resume_pi:
        parser.error("--execute requires --resume-pi")
    if args.reconcile_pi or args.resume_pi:
        worker = UnityWorker(args)
        run_id = args.reconcile_pi or args.resume_pi
        try:
            if args.reconcile_pi:
                plan = asyncio.run(worker.reconcile_pi(run_id))
                checkpoint = plan["checkpoint"]
                print(json.dumps({"status": "pi_finished", "action": "commit-and-push",
                                  "run_id": run_id, "task_id": checkpoint["task_id"],
                                  "worktree": str(plan["path"]), "ref": plan["ref"], "base": plan["base"]},
                                 ensure_ascii=False, indent=2))
            else:
                result = asyncio.run(worker.resume_pi(run_id, execute=True))
                print(json.dumps(result, ensure_ascii=False, indent=2))
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Pi checkpoint reconcile/resume failed: {exc}", file=sys.stderr)
            sys.exit(1)
        return
    if args.pi_command_json is not None:
        try:
            argv = json.loads(args.pi_command_json)
            if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
                raise ValueError
        except ValueError:
            parser.error("--pi-command-json must be a non-empty JSON array of strings")
        if not args.unity:
            parser.error("Pi mode requires --unity or UNITY_EDITOR")
        if args.pi_timeout <= 0:
            parser.error("--pi-timeout must be a positive number of seconds")
        args.pi_config = PiConfig(command=tuple(argv), timeout=args.pi_timeout)
    worker = UnityWorker(args)
    try:
        asyncio.run(worker.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
