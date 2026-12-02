"""Wire contract shared by the opt-in Unity Worker and the server."""

import re
from uuid import UUID

VERSION = 1
SUBPROTOCOL = "pi-unity.v1"
ASSIGN = "PI_UNITY_ASSIGN"
RESULT = "PI_UNITY_RESULT"
ROSTER = "PI_UNITY_ROSTER"
QUESTION = "PI_UNITY_QUESTION"
PROGRESS = "PI_UNITY_PROGRESS"
PI_UNITY_STOP = "PI_UNITY_STOP"
TIMEOUT_CHECKPOINTED = "timeout_checkpointed"
STOP_CHECKPOINTED = "stop_checkpointed"
STOPPED_CHECKPOINTED = "stopped_checkpointed"
ACK = "PI_UNITY_ACK"
CLEANUP = "CLEANUP_WORKTREE"
CLEANED = "WORKTREE_CLEANED"
CLEANUP_FAILED = "WORKTREE_CLEANUP_FAILED"
MAX_CLEANUP_ERROR_LEN = 500
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_ANSI = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_URL_USERINFO = re.compile(r"://[^/\s:]+:[^/\s@]+@")
_TOKEN_PARAM = re.compile(r"(?i)(^|[^A-Za-z0-9])((?:access_)?token=)[^&]*")
_X_ACCESS = re.compile(r"(?i)\bx-access-token:\S+")
_BEARER = re.compile(r"(?i)\bBearer\s+\S+")
_GITHUB_TOKEN = re.compile(r"\b(?:ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+)")


def sanitize_worker_text(value, limit=500) -> str:
    """Bound a worker diagnostic for the wire, the UI and logs.

    Strips ANSI and other control characters, redacts obvious credentials, and
    truncates. Tab and newline become spaces so a multi-line dump stays one line.
    """
    text = _ANSI.sub("", str(value))
    text = text.replace("\t", " ").replace("\r", " ").replace("\n", " ")
    text = _CONTROLS.sub("", text)
    text = _URL_USERINFO.sub("://[redacted]@", text)
    text = _TOKEN_PARAM.sub(lambda match: f"{match.group(1)}{match.group(2)}[redacted]", text)
    text = _X_ACCESS.sub("x-access-token:[redacted]", text)
    text = _BEARER.sub("Bearer [redacted]", text)
    text = _GITHUB_TOKEN.sub("[redacted]", text)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "\u2026"
    return text[:limit - 1].rstrip() + "\u2026"
TASK_BRANCH = re.compile(r"(?:Agent-Orchestrator/(?:[A-Za-z0-9]+-\d+|task-\d+)|feat/task-\d+)")

# Additive v2 worker capabilities. The Worker advertises the ones it implements
# via ``X-Pi-Worker-Capabilities``; the server only sends/accepts the matching
# message types and never enables them for legacy v1 Workers.
CAPABILITIES = frozenset({"question", "progress", TIMEOUT_CHECKPOINTED, STOP_CHECKPOINTED, "cleanup"})
# ``cleanup`` is a server-to-worker request capability, not an assignment
# capability; assignments must never advertise or require it.
ASSIGN_CAPABILITIES = CAPABILITIES - {"cleanup"}
PROGRESS_PHASES = frozenset({"prepare", "pi", "unity", "commit", "push", "question"})
MAX_QUESTIONS = 20
MAX_QUESTION_LEN = 2000
MAX_PROGRESS_MESSAGE_LEN = 2000
MAX_LINK_LEN = 500
SAFE_LINK = re.compile(r"https://github\.com/[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+/tree/[A-Za-z0-9._/-]+")


GITHUB_REPO = re.compile(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+")
GITHUB_REMOTE = re.compile(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)", re.IGNORECASE)


def github_repository(url: str) -> str | None:
    match = GITHUB_REMOTE.fullmatch(url.strip())
    if not match:
        return None
    repo = match[1].removesuffix(".git").lower()
    return repo if GITHUB_REPO.fullmatch(repo) and repo.split("/")[1] not in {".", ".."} else None


def valid_guard(guard):
    return (isinstance(guard, dict) and isinstance(guard.get("repo"), str) and GITHUB_REPO.fullmatch(guard["repo"])
            and isinstance(guard.get("base"), str) and SHA.fullmatch(guard["base"])
            and type(guard.get("branch_exists")) is bool)


def parse_capabilities(value):
    """Parse the Worker capability header into a frozenset of known tokens.

    Absent header means a legacy v1 Worker (no capabilities). Unknown tokens are
    ignored for forward compatibility, but malformed tokens fail closed.
    """
    if value is None:
        return frozenset()
    if not isinstance(value, str) or not value.strip():
        return None
    parts = [part.strip() for part in value.split(",")]
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", part) for part in parts):
        return None
    return frozenset(parts) & CAPABILITIES


def valid_accept(value):
    return (isinstance(value, list) and 1 <= len(value) <= len(ASSIGN_CAPABILITIES)
            and all(isinstance(item, str) and item in ASSIGN_CAPABILITIES for item in value)
            and len(set(value)) == len(value))


def valid_questions(value):
    return (isinstance(value, list) and 1 <= len(value) <= MAX_QUESTIONS
            and all(isinstance(question, str) and question.strip() and len(question) <= MAX_QUESTION_LEN
                    for question in value))


def valid_progress(phase, message):
    return (isinstance(phase, str) and phase in PROGRESS_PHASES
            and (message is None or (isinstance(message, str) and 0 < len(message) <= MAX_PROGRESS_MESSAGE_LEN)))


def valid_safe_link(value):
    return (isinstance(value, str) and 0 < len(value) <= MAX_LINK_LEN
            and SAFE_LINK.fullmatch(value) is not None)


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{32}", value)) and UUID(value).int != 0


def correlation(message):
    return {key: message[key] for key in ("version", "run_id", "request_id", "task_id")}


def valid_cleanup(message):
    return (
        isinstance(message, dict) and message.get("type") == CLEANUP
        and message.get("pi") is True
        and type(message.get("task_id")) is int and message["task_id"] > 0
        and isinstance(message.get("branch_name"), str) and TASK_BRANCH.fullmatch(message["branch_name"])
        and (message.get("worktree_path") is None
             or (isinstance(message["worktree_path"], str) and bool(message["worktree_path"].strip())))
        and ("head_sha" not in message or message.get("head_sha") is None
             or (isinstance(message["head_sha"], str) and SHA.fullmatch(message["head_sha"])))
    )


def valid_stop(message):
    """One server-to-worker stop for the attempt identified by the ASSIGN envelope."""
    return (
        isinstance(message, dict) and message.get("type") == PI_UNITY_STOP
        and type(message.get("version")) is int and message["version"] == VERSION
        and valid_id(message.get("run_id")) and valid_id(message.get("request_id"))
        and type(message.get("task_id")) is int and message["task_id"] > 0
    )


# A stopped terminal is exactly the standard correlation plus type and status.
# Session, proof, local paths, diagnostics and any reason — including null — stay
# out of this result. An allowlist, not a denylist: unknown fields are rejected.
_STOPPED_FIELDS = frozenset({"version", "run_id", "request_id", "task_id", "type", "status"})


def valid_stopped_result(message):
    return (
        isinstance(message, dict) and set(message) == _STOPPED_FIELDS
        and message.get("type") == RESULT and message.get("status") == STOPPED_CHECKPOINTED
        and type(message.get("version")) is int and message["version"] == VERSION
        and valid_id(message.get("run_id")) and valid_id(message.get("request_id"))
        and type(message.get("task_id")) is int and message["task_id"] > 0
    )


def valid_assignment(message):
    return (
        isinstance(message, dict) and message.get("type") == ASSIGN
        and type(message.get("version")) is int and message["version"] == VERSION
        and valid_id(message.get("run_id")) and valid_id(message.get("request_id"))
        and type(message.get("task_id")) is int and message["task_id"] > 0
        and isinstance(message.get("branch_name"), str) and TASK_BRANCH.fullmatch(message["branch_name"])
        and isinstance(message.get("approved_plan"), str) and bool(message["approved_plan"].strip())
        and isinstance(message.get("review_notes"), str)
        and ("guard" not in message or valid_guard(message["guard"]))
        and ("accept" not in message or valid_accept(message["accept"]))
        and ("prior_run" not in message or valid_id(message["prior_run"]))
        and ("prior_request_id" not in message or valid_id(message["prior_request_id"]))
        and (("prior_run" in message) == ("prior_request_id" in message))
    )
