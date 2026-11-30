"""Wire contract shared by the opt-in Unity Worker and the server."""

import re
from uuid import UUID

VERSION = 1
SUBPROTOCOL = "pi-unity.v1"
ASSIGN = "PI_UNITY_ASSIGN"
RESULT = "PI_UNITY_RESULT"
ROSTER = "PI_UNITY_ROSTER"
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
TASK_BRANCH = re.compile(r"(?:Agent-Orchestrator/(?:[A-Za-z0-9]+-\d+|task-\d+)|feat/task-\d+)")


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


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{32}", value)) and UUID(value).int != 0


def correlation(message):
    return {key: message[key] for key in ("version", "run_id", "request_id", "task_id")}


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
    )
