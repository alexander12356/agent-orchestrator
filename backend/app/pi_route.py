"""Durable checkpoints for the opt-in Pi workflow; no legacy stage execution."""

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from subprocess import TimeoutExpired
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .config import settings
from .database import connect, dumps, now, transaction
from .dispatcher import dispatcher
from .pi_worker_protocol import (
    CLEANED, CLEANUP_FAILED, MAX_CLEANUP_ERROR_LEN, QUESTION, SHA, STOP_CHECKPOINTED, STOPPED_CHECKPOINTED,
    TIMEOUT_CHECKPOINTED, github_repository, sanitize_worker_text, valid_id,
)
from .pi_worker_transport import (
    DURABLE_SAVED, DURABLE_STALE, STOP_ALREADY_COMPLETED, STOP_SENT, STOP_UNCERTAIN, WORKER_FAILURE_REASONS,
    PiWorkerStaleTerminal, PiWorkerUnavailable, PiWorkerUncertain, pi_worker_transport,
)
from .repo import RepoError, _git
from .tracker import BOT_PREFIXES, YougileError, fetch_chat_message, find_reply, publish_questions


log = logging.getLogger(__name__)
PI_PHASES = {
    "plan": (1, "pi_running"), "plan_review": (2, "pi_running"),
    "dispatch": (3, "pi_waiting_worker"), "submitted": (3, "pi_running"),
    "review": (4, "pi_running"), "pr": (4, "pi_running"),
    "publishing_question": (0, "pi_running"), "question": (0, "waiting_answer"),
    "resolve_question": (0, "pi_running"),
    "operator": (0, "needs_human"), "stopping": (0, "needs_human"), "stopped": (0, "needs_human"),
    "done": (5, "pi_pr_ready"),
}
RUNNABLE = {"plan", "plan_review", "dispatch", "review", "pr", "resolve_question", "publishing_question"}
SESSION_PHASES = {"plan", "plan_review", "review"}
PI_ROUTE_VERSION = 2
SUPPORTED_PI_ROUTE_VERSIONS = frozenset({1, 2})
V2_PLAN_PROMPT = (
    "You are the Pi orchestrator for a Unity feature task. Act as the main coordinator: define the "
    "required result, give concrete assignments to subagents and check their results before moving on. "
    "Produce an SDD (specification) and an implementation plan with acceptance criteria and checks. "
    "Use the custom scout and planner subagents defined in this profile instead of the built-in "
    "Explore and Plan agents for their respective jobs. Use scout for facts about the current code "
    "and answer from its data. Use planner to prepare the SDD and plan: first fix the requirements "
    "and testable acceptance criteria, then link each "
    "implementation step to those criteria. Call architect only for a substantial architectural choice "
    "with real consequences for data, compatibility, migration or subsystem interaction; give it a "
    "concrete question, known options and constraints, then pass its conclusion back to planner. "
    "If blocking questions arise, ask related questions together in one message and wait for the answer; "
    "pass answers to planner before finalizing. Use the read-only reviewer subagent as a separate, "
    "optional child of this same session, decided by you from planner's structured assessment: invoke it "
    "at most once and apply at most one round of fixes; if a blocker remains after that, return it as a "
    "blocker. Keep your own output at the planning and documentation level and do not edit source, "
    "script or asset files yourself. Delegate documentation work like this. A simple, clearly "
    "understandable documentation assignment goes straight to worker-fast. A complex documentation "
    "assignment goes to the normal worker only for the verifiable skeleton it really needs: the "
    "contracts, joints and checkable structure of that documentation; then hand the isolated "
    "remaining assignments to worker-fast. Routine edits stay with worker-fast itself. If worker-fast "
    "needs a different contract or joint, it does not change it and returns a concrete blocker with "
    "path/symbol, expected/actual, evidence and the minimal change; you verify those facts, pass only "
    "the affected joint to the normal worker, and worker-fast continues with the rest. A worker never "
    "replaces scout, planner or reviewer duties. If a delegated assignment is blocked or turns out "
    "larger than specified, take back the concrete blocker with the facts already verified instead of "
    "repeating the investigation. Do not run roles as a mandatory pass, do not implement code, do not "
    "duplicate your subagents' work, and wait for every invoked subagent. Return raw JSON in exactly "
    "one of these shapes: "
    '{"sdd":"...","plan":"...","criteria":["..."],"checks":["..."]} for a runnable task, '
    '{"questions":["..."]} for unresolved product requirements, or {"blocker":"..."} when a human '
    "blocker stops planning. The planner assessment must cover affected modules, contracts, data, "
    "Unity, verified facts and assumptions, the test to run, confidence and reasons. Context data:\n"
)
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SCRATCH = re.compile(r"orchestrator-pi-[a-z0-9_]{8}")
_USAGE_LIMIT = re.compile(r"usage limit|rate limit", re.I)
_CONTINUE = (
    "The provider usage limit has been restored. Continue this same session from the interrupted turn. "
    "Do not repeat completed reads. Finish the original instruction and return the same raw JSON."
)
QUESTION_LIMIT = 500  # longest question text that may be published to YouGile
ANSWER_LIMIT = 2000  # longest accepted answer carried back as bundle data
# A question may quote logs, prompts or paths. Only a short single-line question may be published;
# anything shaped like a credential, an absolute path or a dump goes to the operator instead.
_UNSAFE_QUESTION = (
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(?:password|passwd|secret|token|api[_-]?key|private[_-]?key|access[_-]?key)\b\s*[:=]"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9]{10,}"
               r"|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"\\\\[A-Za-z0-9_.$-]+\\"),
    re.compile(r"(?<![\w.])/(?:home|root|mnt|tmp|Users|etc|var/folders)/"),
    re.compile(r"(?i)traceback \(most recent call last\)"),
    re.compile(r"(?i)\bat [\w$.]+ *\([^()]{0,80}:\d+\)"),
    re.compile(r"[A-Za-z0-9+/]{64,}={0,2}"),
    re.compile(r"\b[0-9a-f]{64,}\b"),
)


def sanitize_question(value, limit=QUESTION_LIMIT) -> str | None:
    """Return the bounded single-line form of a question, or None when it is unsafe.

    Only the question text itself is publishable: progress, journal checkpoints,
    links and dumps are never carried into the public message, and text that may
    contain private data is refused so the caller holds it for the operator.
    """
    if not isinstance(value, str):
        return None
    if any(pattern.search(value) for pattern in _UNSAFE_QUESTION):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "\u2026"
    return text


def normalized_question(value) -> str:
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def worker_failure_reason(value) -> str:
    return value if isinstance(value, str) and value in WORKER_FAILURE_REASONS else "unknown"


STOP_REQUESTED_REASON = "Остановка запрошена"
STOP_UNCONFIRMED_REASON = "Остановка не подтверждена: отправка STOP не удалась"
STOP_NO_CAPABILITY_REASON = "Остановка недоступна: воркер без capability"
STOP_NO_ATTEMPT_REASON = "Остановка недоступна: нет активной попытки"
STOP_NOT_ASSIGNED_REASON = "Остановка недоступна: назначение ещё не подтверждено"
STOP_COMPLETED_REASON = "Остановка недоступна: назначение уже завершено"
STOP_ALREADY_DONE_DETAIL = "Назначение уже завершено, обновите"
STOP_PROTECTED_CLEANUP = "Worktree подтверждённой остановки защищён для Continue"
STOP_RESTART_REASON = "Use Continue to resume the stopped stage"
STOP_UNCONFIRMED_HOLD = "Stop requested but not confirmed; reconcile the Unity journal/remote"
UNCERTAIN_HOLD = "Unity assignment outcome uncertain; verify Worker journal and remote"


def worker_checkpoint_kind(state) -> str | None:
    """Resume kind of a confirmed worker checkpoint.

    New rows store ``worker_checkpoint_kind``. A legacy
    ``worker_timeout_checkpointed`` flag is still a timeout checkpoint.
    """
    kind = state.get("worker_checkpoint_kind")
    if kind in ("stop", "timeout"):
        return kind
    if state.get("worker_timeout_checkpointed") is True:
        return "timeout"
    return None


def checkpoint_resume_kind(phase, state) -> str | None:
    kind = worker_checkpoint_kind(state)
    prior = state.get("held_from")
    if phase == "stopped" and prior == "submitted_stopped" and kind == "stop":
        return "stop"
    if phase == "operator" and prior == "submitted_timeout" and kind == "timeout":
        return "timeout"
    return None


def queued_checkpoint_resume(state) -> str | None:
    """Resume kind already committed to dispatch, or None for a fresh assignment."""
    if state.get("worker_stop_resume"):
        return "stop"
    if state.get("worker_timeout_resume"):
        return "timeout"
    return None


def checkpoint_resume_capability(kind: str) -> str:
    return STOP_CHECKPOINTED if kind == "stop" else TIMEOUT_CHECKPOINTED


def submitted_pending_reason(phase, state) -> str | None:
    if phase != "submitted" or not state.get("stop_requested"):
        return None
    if state.get("stop_uncertain"):
        return STOP_UNCONFIRMED_REASON
    return STOP_REQUESTED_REASON


def submitted_stop_block(state) -> str | None:
    """Why Stop cannot be sent for this submitted attempt, or None when it can."""
    pending = pi_worker_transport.pending
    run_id = state.get("run_id")
    request_id = state.get("request_id")
    if (pending is None or pending.ids.get("run_id") != run_id
            or pending.ids.get("request_id") != request_id):
        return STOP_NO_ATTEMPT_REASON
    if STOP_CHECKPOINTED not in pending.accept:
        return STOP_NO_CAPABILITY_REASON
    if pending.message is not None:
        return STOP_COMPLETED_REASON
    if not pending.assigned or pending.socket is not pi_worker_transport.socket:
        return STOP_NOT_ASSIGNED_REASON
    return None


def confirmed_submitted_stop(state) -> bool:
    return state.get("held_from") == "submitted_stopped" and worker_checkpoint_kind(state) == "stop"


def clear_stop_pending(state) -> None:
    state.pop("stop_requested", None)
    state.pop("stop_uncertain", None)
    state.pop("stop_reason", None)


def clear_checkpoint_markers(state) -> None:
    state.pop("worker_checkpoint_kind", None)
    state.pop("worker_timeout_checkpointed", None)
    state.pop("worker_timeout_resume", None)
    state.pop("worker_stop_resume", None)


def pi_worker_transport_timeout() -> float:
    """Transport deadline must exceed the Unity Pi deadline plus Unity/Git overhead."""
    minimum = settings.pi_unity_timeout + settings.pi_unity_overhead
    if settings.pi_worker_timeout <= minimum:
        raise ValueError(
            f"ORCHESTRATOR_PI_WORKER_TIMEOUT ({settings.pi_worker_timeout:.0f}s) must exceed "
            f"ORCHESTRATOR_PI_UNITY_TIMEOUT + ORCHESTRATOR_PI_UNITY_OVERHEAD ({minimum:.0f}s)"
        )
    return settings.pi_worker_timeout


class PiUsageLimit(Exception):
    def __init__(self, session_id: str):
        self.session_id = session_id


def route_version(state: dict) -> int:
    value = state.get("route_version", 1)
    if type(value) is not int or value not in SUPPORTED_PI_ROUTE_VERSIONS:
        raise ValueError(f"Unsupported Pi route version: {value!r}")
    return value


def _scratch_parent(path: Path) -> bool:
    try:
        return (not path.is_symlink() and _SCRATCH.fullmatch(path.name) is not None
                and path.parent.resolve() == Path(tempfile.gettempdir()).resolve())
    except OSError:
        return False


def new_scratch() -> Path:
    parent = Path(tempfile.mkdtemp(prefix="orchestrator-pi-"))
    os.chmod(parent, 0o700)
    return parent


def open_scratch(parent: Path) -> Path:
    if not _scratch_parent(parent):
        raise ValueError("Invalid Pi scratch")
    checkout = parent / "checkout"
    if checkout.is_symlink() or not checkout.is_dir():
        raise ValueError("Pi scratch checkout is missing")
    os.chmod(parent, 0o700)
    return checkout


def discard_pi_session(state: dict) -> None:
    saved = state.pop("pi_session", None)
    scratch = saved.get("scratch") if isinstance(saved, dict) else None
    if isinstance(scratch, str):
        parent = Path(scratch)
        if _scratch_parent(parent):
            shutil.rmtree(parent, ignore_errors=True)


def pin(conn, task, url: str):
    repo = github_repository(url)
    if not settings.pi_enabled or not repo:
        raise ValueError("Pi mode requires ORCHESTRATOR_PI_ENABLED and a github.com repository URL")
    if any(
        row["branch_name"] == task["branch_name"] and json.loads(row["state"])["repo"] == repo
        for row in conn.execute("SELECT branch_name, state FROM pi_tasks JOIN tasks ON tasks.id=task_id")
    ):
        raise ValueError("This repository and branch already belong to a Pi task")
    conn.execute("INSERT INTO pi_tasks VALUES (?, 'plan', ?)",
                 (task["id"], dumps(dict(repo=repo, url=url, route_version=PI_ROUTE_VERSION))))
    conn.execute("UPDATE tasks SET status='pi_queued', repository_url=?, updated_at=? WHERE id=?",
                 (url, now(), task["id"]))


def remote_head(url: str, branch: str) -> str | None:
    ref = f"refs/heads/{branch}"
    value = _git(["ls-remote", "--heads", url, ref])
    if not value:
        return None
    sha, actual_ref = value.split()
    if actual_ref != ref or not SHA.fullmatch(sha):
        raise ValueError("Invalid remote ref")
    return sha


def require_head(url: str, branch: str, sha: str):
    if remote_head(url, branch) != sha:
        raise ValueError("Remote branch no longer points to the expected SHA")


def restore_checkout(url: str, ref: str, sha: str, path: Path):
    _git(["init", str(path)])
    _git(["fetch", "--no-tags", url, "+refs/heads/main:refs/pi/main", f"+refs/heads/{ref}:refs/pi/task"], path)
    if _git(["rev-parse", "refs/pi/task"], path) != sha:
        raise ValueError("Fetched branch tip does not match the expected SHA")
    _git(["checkout", "--detach", sha], path)


def draft_pr(state: dict, branch: str, title: str, route_version: int = 1) -> str:
    """GitHub enforces one open PR for a head/base pair, even after a lost response."""
    repo, sha = state["repo"], state["approved_sha"]
    if sha != state["sha"]:
        raise ValueError("Approval does not match the latest Worker result")
    endpoint = f"repos/{repo}/pulls"

    def gh(*args):
        result = subprocess.run(["gh", "api", "--hostname", "github.com", *args],
                                timeout=60, capture_output=True, text=True, encoding="utf-8",
                                env={**os.environ, "GH_PROMPT_DISABLED": "1"})
        if result.returncode:
            raise ValueError("GitHub PR request failed; inspect GitHub before resuming")
        return json.loads(result.stdout)

    def lookup():
        rows = gh("--method", "GET", endpoint, "-f", "state=all", "-f", "base=main",
                  "-f", f"head={repo.split('/')[0]}:{branch}")
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError("Ambiguous existing PR")
        return rows[0] if rows else None

    require_head(state["url"], branch, sha)
    pr = lookup()
    if pr is None:
        # Do not issue a second create after an ambiguous response in this attempt.
        require_head(state["url"], branch, sha)
        body = f"Implemented commit: `{sha}`" if route_version >= 2 else f"Reviewed commit: `{sha}`"
        pr = gh("--method", "POST", endpoint, "-f", f"head={branch}", "-f", "base=main",
                "-f", f"title={title}", "-f", f"body={body}", "-F", "draft=true")
    head = pr.get("head", {})
    base = pr.get("base", {})
    url = pr.get("html_url", "")
    if (pr.get("draft") is not True or pr.get("state") != "open" or head.get("sha") != sha
            or head.get("ref") != branch or base.get("ref") != "main"
            or any((side.get("repo") or {}).get("full_name", "").lower() != repo for side in (head, base))
            or not url.lower().startswith(f"https://github.com/{repo}/pull/")):
        raise ValueError("PR does not match the approved head, base and draft state")
    require_head(state["url"], branch, sha)
    return url


def nonempty(value, limit=100_000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("Invalid Pi response text")
    return value.strip()


class PiWorkflow:
    def __init__(self):
        self.jobs: dict[int, asyncio.Task] = {}
        self.rosters: dict[int, list[dict]] = {}
        self.subagents: dict[int, list[dict]] = {}
        self.roots: dict[int, dict] = {}
        self.server_run: dict[int, str] = {}
        self.stops: dict[int, str] = {}
        self._dispatch_skips: dict[int, str] = {}

    def view(self, conn, task_id):
        row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        state = json.loads(row["state"])
        task = conn.execute(
            "SELECT cleanup_pending, merged_to_main FROM tasks WHERE id=?", (task_id,),
        ).fetchone()
        cleanup_pending = bool(task["cleanup_pending"]) if task is not None else False
        merged_to_main = bool(task["merged_to_main"]) if task is not None else False
        run_id = state.get("run_id")
        saved = state.get("pi_session")
        version = route_version(state)
        published = row["phase"] == "question" or state.get("question_id") is not None
        worker_question = (row["phase"] == "operator" and state.get("held_from") == "submitted_question")
        return dict(phase=row["phase"], route_version=version, sha=state.get("sha"),
                    approved_sha=state.get("approved_sha"), run_id=run_id,
                    held_from=state.get("held_from"),
                    worker_failure_reason=state.get("worker_failure_reason"),
                    worker_error=state.get("worker_error"),
                    dispatch_error=state.get("dispatch_error"),
                    questions=state.get("questions") if published else None,
                    answers=state.get("answers") if published else None,
                    worker_questions=state.get("worker_questions") if worker_question else None,
                    worker_question_link=state.get("worker_question_link") if worker_question else None,
                    worker_progress=pi_worker_transport.progress.get(run_id) if row["phase"] == "submitted" else None,
                    resume_session=row["phase"] == "operator" and isinstance(saved, dict),
                    server_agents=self.rosters.get(task_id, []) if row["phase"] in RUNNABLE | {"submitted"} else [],
                    worker_agents=pi_worker_transport.active_agents.get(run_id, []) if row["phase"] == "submitted" else [],
                    subagents=self.subagent_view(task_id, state, run_id),
                    roots=self.root_view(task_id, state, run_id,
                                         server_active=row["phase"] in SESSION_PHASES,
                                         worker_active=row["phase"] == "submitted"),
                    orchestrator_model=settings.pi_model,
                    checkpoint=self.checkpoint(row["phase"], state) if version >= 2 else None,
                    controls=self.controls(task_id, row["phase"], state, cleanup_pending=cleanup_pending,
                                           merged_to_main=merged_to_main) if version >= 2 else None,
                    stopping=(bool(state.get("stop_requested")) and not state.get("stop_uncertain"))
                    if version >= 2 else None,
                    worktree_cleaned=bool(state.get("worktree_cleaned")),
                    cleanup_pending=cleanup_pending,
                    cleanup_error=state.get("cleanup_error"))

    @staticmethod
    def checkpoint(phase, state):
        payload = dict(phase=phase, held_from=state.get("held_from"), run_id=state.get("run_id"),
                       sha=state.get("sha"), approved_plan=state.get("approved_plan"),
                       plan=state.get("plan"), review_notes=state.get("review_notes"),
                       question_id=state.get("question_id"), answers=len(state.get("answers", [])),
                       control_version=state.get("control_version", 0),
                       stop_requested=bool(state.get("stop_requested")))
        return hashlib.sha256(dumps(payload).encode()).hexdigest()

    def controls(self, task_id, phase, state, *, cleanup_pending=False, merged_to_main=False):
        return {"stop": self._stop_capability(phase, state),
                "continue": self._continue_capability(phase, state, cleanup_pending=cleanup_pending),
                "restart": self._restart_capability(task_id, phase, state, cleanup_pending=cleanup_pending),
                "cleanup": self._cleanup_capability(task_id, phase, state,
                                                    cleanup_pending=cleanup_pending,
                                                    merged_to_main=merged_to_main)}

    @staticmethod
    def _stop_capability(phase, state):
        pending_reason = submitted_pending_reason(phase, state)
        if pending_reason:
            return dict(enabled=False, kind=None, reason=pending_reason)
        if phase == "stopping" or state.get("stop_requested"):
            return dict(enabled=False, kind="deferred", reason="Stop already requested; waiting for a safe boundary")
        if phase == "plan":
            return dict(enabled=True, kind="deferred", reason="Planning will stop at the next safe boundary")
        if phase == "dispatch":
            return dict(enabled=True, kind="immediate", reason=None)
        if phase == "submitted":
            reason = submitted_stop_block(state)
            if reason:
                return dict(enabled=False, kind=None, reason=reason)
            return dict(enabled=True, kind="immediate", reason=None)
        if phase == "pr":
            return dict(enabled=False, kind=None, reason="PR publication is in progress and cannot be stopped safely")
        return dict(enabled=False, kind=None, reason="Stop is not available for this phase")

    @staticmethod
    def _continue_capability(phase, state, *, cleanup_pending=False):
        prior = state.get("held_from")
        pending_reason = submitted_pending_reason(phase, state)
        if pending_reason:
            return dict(enabled=False, kind=None, reason=pending_reason)
        if cleanup_pending:
            return dict(enabled=False, kind=None, reason="Очистка worktree в очереди")
        if state.get("worktree_cleaned"):
            return dict(enabled=False, kind=None, reason="Worktree удалён")
        if phase == "operator" and prior in SESSION_PHASES and isinstance(state.get("pi_session"), dict):
            return dict(enabled=True, kind="resume", reason=None)
        if phase == "stopped" and prior == "dispatch" and not state.get("sha"):
            return dict(enabled=True, kind="resume", reason=None)
        resume = checkpoint_resume_kind(phase, state)
        if resume:
            kind = "worker_stop_resume" if resume == "stop" else "worker_timeout_resume"
            if pi_worker_transport.active(state.get("run_id")):
                return dict(enabled=False, kind=kind, reason="Worker operation has not settled")
            return dict(enabled=True, kind=kind, reason=None)
        if phase == "operator" and prior == "submitted":
            return dict(enabled=False, kind=None, reason="Reconcile the Unity outcome via the operator resume flow")
        if phase == "operator" and prior == "submitted_question":
            return dict(enabled=False, kind=None, reason="Answer the published question in YouGile or resume the Worker explicitly")
        if phase == "operator" and prior in {"plan", "plan_review", "dispatch"}:
            return dict(enabled=False, kind=None, reason="This checkpoint cannot resume the same attempt; use restart")
        if phase == "operator" and prior == "pr":
            return dict(enabled=False, kind=None, reason="PR publication cannot be continued automatically")
        if phase == "operator" and prior == "publishing_question":
            return dict(enabled=False, kind=None, reason="Confirm the YouGile message ID before continuing")
        return dict(enabled=False, kind=None, reason="Continue is not available for this phase")

    @staticmethod
    def _restart_capability(task_id, phase, state, *, cleanup_pending=False):
        prior = state.get("held_from")
        pending_reason = submitted_pending_reason(phase, state)
        if pending_reason:
            return dict(enabled=False, kind=None, reason=pending_reason)
        if cleanup_pending:
            return dict(enabled=False, kind=None, reason="Очистка worktree в очереди")
        if phase == "stopped" and prior == "submitted_stopped":
            return dict(enabled=False, kind=None, reason=STOP_RESTART_REASON)
        if phase in ("operator", "stopped") and prior in {"plan", "plan_review", "dispatch"} and not state.get("sha"):
            return dict(enabled=True, kind="replan", reason=None)
        if phase == "operator" and prior == "submitted":
            return dict(enabled=False, kind=None,
                        reason="Use /pi/resume with retry_worker after reconciling the Unity outcome")
        if phase == "operator" and prior == "submitted_timeout":
            return dict(enabled=False, kind=None,
                        reason="Use Continue to resume the confirmed timeout checkpoint")
        if phase == "operator" and prior == "submitted_question":
            return dict(enabled=False, kind=None,
                        reason="Answer the question first; restart from scratch is unavailable for a Unity question")
        return dict(enabled=False, kind=None, reason="Restart is not available for this phase")

    def _cleanup_capability(self, task_id, phase, state, *, cleanup_pending=False, merged_to_main=False):
        run_id = state.get("run_id")
        if cleanup_pending:
            online = (pi_worker_transport.socket is not None
                      and "cleanup" in pi_worker_transport.capabilities)
            if online:
                return dict(enabled=True, kind="retry", reason=None)
            return dict(enabled=False, kind="retry",
                        reason="Pi Worker офлайн или не поддерживает cleanup")
        if phase not in ("stopped", "done", "operator"):
            return dict(enabled=False, kind=None, reason="Очистка недоступна для этой фазы")
        if phase == "stopped" and (state.get("held_from") == "submitted_stopped" or worker_checkpoint_kind(state) == "stop"):
            return dict(enabled=False, kind=None, reason=STOP_PROTECTED_CLEANUP)
        if task_id in self.jobs:
            return dict(enabled=False, kind=None, reason="Pi task is still active")
        if pi_worker_transport.active(run_id):
            return dict(enabled=False, kind=None, reason="Worker operation has not settled")
        if phase == "done" and not merged_to_main:
            return dict(enabled=False, kind=None, reason="PR не влит")
        if phase == "operator" and state.get("held_from") not in {"plan", "plan_review", "dispatch", "submitted_timeout"}:
            return dict(enabled=False, kind=None, reason="Очистка недоступна для этого операторского чекпоинта")
        if state.get("worktree_cleaned"):
            return dict(enabled=False, kind=None, reason="Worktree уже очищен")
        return dict(enabled=True, kind="immediate", reason=None)

    def worktree_cleaned(self, message):
        task_id = message.get("task_id")
        branch = message.get("branch_name")
        kind = message.get("type")
        if type(task_id) is not int or task_id <= 0 or not isinstance(branch, str) or not branch.strip():
            return
        if kind not in (CLEANED, CLEANUP_FAILED):
            return
        with transaction() as conn:
            pending = conn.execute(
                "SELECT id FROM tasks WHERE id=? AND cleanup_pending=1 AND branch_name=?",
                (task_id, branch),
            ).fetchone()
            if pending is None:
                return
            if kind == CLEANED:
                conn.execute(
                    "UPDATE tasks SET cleanup_pending=0, cleanup_head=NULL, worktree_path=NULL WHERE id=?",
                    (task_id,),
                )
                row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is not None:
                    state = json.loads(row["state"])
                    state["worktree_cleaned"] = True
                    state["cleanup_error"] = None
                    state["control_version"] = state.get("control_version", 0) + 1
                    conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(state), task_id))
            else:
                error = message.get("error")
                if not isinstance(error, str):
                    error = ""
                error = error[:MAX_CLEANUP_ERROR_LEN]
                row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is not None:
                    state = json.loads(row["state"])
                    state["worktree_cleaned"] = False
                    state["cleanup_error"] = error
                    state["control_version"] = state.get("control_version", 0) + 1
                    conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(state), task_id))

    def _save(self, conn, task_id, phase, state, reason=None, pr_url=None):
        stage, status = PI_PHASES[phase]
        if route_version(state) >= 2:
            state["control_version"] = state.get("control_version", 0) + 1
        conn.execute("UPDATE pi_tasks SET phase=?, state=? WHERE task_id=?", (phase, dumps(state), task_id))
        conn.execute("UPDATE tasks SET status=?, current_stage=COALESCE(NULLIF(?,0), current_stage), hold_reason=?, "
                     "pr_url=COALESCE(?,pr_url), updated_at=? WHERE id=?",
                     (status, stage, reason, pr_url, now(), task_id))

    def _save_new_run(self, conn, task_id, phase, state, **kwargs):
        """Persist a fresh run and clear any stale cleanup state."""
        state.pop("worktree_cleaned", None)
        state.pop("cleanup_error", None)
        conn.execute("UPDATE tasks SET cleanup_pending=0, cleanup_head=NULL WHERE id=?", (task_id,))
        self._save(conn, task_id, phase, state, **kwargs)

    def queue_notification(self, task_id, event, *, reason=None, link=None):
        dispatcher.queue_pi_notification(task_id, event, reason=reason, link=link)

    def hold_operator(self, task_id, state, reason, *, notify=True, link=None):
        """Persist a Pi operator checkpoint, then notify (v2 only) after the commit."""
        self.save(task_id, "operator", state, reason=reason)
        if notify and route_version(state) >= 2:
            self.queue_notification(task_id, "operator", reason=reason, link=link)

    def record_subagents(self, state, source, run_id, agents):
        if not run_id or not isinstance(agents, list) or not agents:
            return
        state.setdefault("pi_subagents", {})
        for agent in agents:
            if not isinstance(agent, dict) or not isinstance(agent.get("id"), str):
                continue
            child_id = agent["id"]
            state["pi_subagents"][f"{source}:{run_id}:{child_id}"] = {
                **agent, "source": source, "run_id": run_id, "child_id": child_id,
            }

    def record_server_subagents(self, task_id, state, run_id):
        self.record_subagents(state, "server", run_id, self.subagents.get(task_id))

    def record_worker_subagents(self, state, run_id):
        self.record_subagents(state, "worker", run_id, pi_worker_transport.subagents.get(run_id))

    def flush_server_subagents(self, task_id):
        run_id = self.server_run.get(task_id)
        agents = self.subagents.get(task_id)
        if not run_id or not agents:
            return
        with transaction() as conn:
            row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                return
            state = json.loads(row["state"])
            before = dict(state.get("pi_subagents", {}))
            self.record_subagents(state, "server", run_id, agents)
            if state.get("pi_subagents", {}) != before:
                conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(state), task_id))

    def record_root(self, state, source, run_id, root):
        if not run_id or not isinstance(root, dict) or root.get("status") == "running":
            return
        state.setdefault("pi_roots", {})
        state["pi_roots"][f"{source}:{run_id}"] = {**root, "source": source, "run_id": run_id}

    def record_server_root(self, task_id, state, run_id):
        self.record_root(state, "server", run_id, self.roots.get(task_id))

    def record_worker_root(self, state, run_id):
        self.record_root(state, "worker", run_id, pi_worker_transport.roots.get(run_id))

    def flush_server_root(self, task_id):
        run_id = self.server_run.get(task_id)
        root = self.roots.get(task_id)
        if not run_id or not isinstance(root, dict):
            return
        with transaction() as conn:
            row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                return
            state = json.loads(row["state"])
            before = dict(state.get("pi_roots", {}))
            self.record_root(state, "server", run_id, root)
            if state.get("pi_roots", {}) != before:
                conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(state), task_id))

    def root_view(self, task_id, state, run_id, *, server_active=False, worker_active=False):
        rows = [dict(value) for value in state.get("pi_roots", {}).values()]
        server_run = self.server_run.get(task_id)
        if server_active and server_run:
            live = self.roots.get(task_id)
            if isinstance(live, dict):
                rows = [row for row in rows
                        if not (row.get("source") == "server" and row.get("run_id") == server_run)]
                rows.append({**live, "source": "server", "run_id": server_run})
        if worker_active and run_id:
            live = pi_worker_transport.roots.get(run_id)
            if isinstance(live, dict):
                rows = [row for row in rows
                        if not (row.get("source") == "worker" and row.get("run_id") == run_id)]
                rows.append({**live, "source": "worker", "run_id": run_id})
        return rows

    def subagent_view(self, task_id, state, run_id):
        rows = [dict(value) for value in state.get("pi_subagents", {}).values()]
        server_run = self.server_run.get(task_id)
        if server_run:
            for agent in self.subagents.get(task_id, []):
                if not isinstance(agent, dict) or not isinstance(agent.get("id"), str):
                    continue
                rows = [row for row in rows
                        if not (row.get("source") == "server" and row.get("run_id") == server_run
                                and row.get("child_id") == agent["id"])]
                rows.append({**agent, "source": "server", "run_id": server_run, "child_id": agent["id"]})
        if run_id:
            for agent in pi_worker_transport.subagents.get(run_id, []):
                if not isinstance(agent, dict) or not isinstance(agent.get("id"), str):
                    continue
                rows = [row for row in rows
                        if not (row.get("source") == "worker" and row.get("run_id") == run_id
                                and row.get("child_id") == agent["id"])]
                rows.append({**agent, "source": "worker", "run_id": run_id, "child_id": agent["id"]})
        return rows

    def save(self, task_id, phase, state, **kwargs):
        with transaction() as conn:
            self._save(conn, task_id, phase, state, **kwargs)

    def _release_job(self, task_id, task):
        if self.jobs.get(task_id) is task:
            self.jobs.pop(task_id, None)

    def _start_job(self, task_id):
        job = asyncio.create_task(self.drive(task_id))
        self.jobs[task_id] = job
        job.add_done_callback(lambda done, task_id=task_id: self._release_job(task_id, done))
        return job

    def _stop_requested(self, task_id):
        reason = self.stops.get(task_id)
        if reason:
            return reason
        with connect() as conn:
            row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        persisted = json.loads(row["state"])
        if persisted.get("stop_requested"):
            return persisted.get("stop_reason") or "Stopped by operator"
        return None

    def _apply_stop(self, task_id, state, phase, reason):
        discard_pi_session(state)
        state["held_from"] = phase
        state.pop("stop_requested", None)
        state.pop("stop_reason", None)
        self.save(task_id, "stopped", state, reason=reason)
        self.stops.pop(task_id, None)

    async def control(self, task_id, action, checkpoint):
        if not settings.pi_enabled:
            raise ValueError("Pi mode disabled")
        if action not in ("continue", "restart", "stop", "cleanup"):
            raise ValueError("Unsupported Pi control action")
        with connect() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("Pi task not found")
        phase, original = row["phase"], row["state"]
        state = json.loads(original)
        if route_version(state) < 2:
            raise ValueError("Pi controls require the v2 route")
        if self.checkpoint(phase, state) != checkpoint:
            raise ValueError("Checkpoint changed; refresh the stage and try again")

        prior = state.get("held_from")
        if action in ("continue", "restart"):
            with connect() as conn:
                task_row = conn.execute("SELECT cleanup_pending FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task_row and task_row["cleanup_pending"]:
                raise ValueError("Очистка worktree в очереди")

        if action == "stop":
            return await self._control_stop(task_id, phase, state, original)

        if action == "cleanup":
            return await self._control_cleanup(task_id, phase, state, original)

        if action == "continue":
            if (phase == "operator" and prior in SESSION_PHASES
                    and isinstance(state.get("pi_session"), dict)):
                await self.resume(task_id)
                return dict(action=action, status="resumed")
            if checkpoint_resume_kind(phase, state):
                await self.continue_checkpoint(task_id)
                return dict(action=action, status="resumed")
            if phase == "stopped" and prior == "dispatch" and not state.get("sha"):
                with transaction() as conn:
                    current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                    if not current or current["phase"] != phase or current["state"] != original:
                        raise ValueError("Checkpoint changed; refresh and try again")
                    resumed = json.loads(current["state"])
                    resumed.pop("held_from", None)
                    resumed.pop("stop_requested", None)
                    resumed.pop("stop_reason", None)
                    self._save(conn, task_id, "dispatch", resumed)
                self.schedule()
                return dict(action=action, status="resumed")
            raise ValueError("Continue is not available for this checkpoint")

        if phase in ("operator", "stopped") and prior in {"plan", "plan_review", "dispatch"} and not state.get("sha"):
            if phase == "operator":
                await self.resume(task_id, replan=True)
            else:
                with transaction() as conn:
                    current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                    if not current or current["phase"] != phase or current["state"] != original:
                        raise ValueError("Checkpoint changed; refresh and try again")
                    restarted = json.loads(current["state"])
                    discard_pi_session(restarted)
                    restarted.pop("held_from", None)
                    restarted.pop("stop_requested", None)
                    restarted.pop("stop_reason", None)
                    self._save_new_run(conn, task_id, "plan", restarted)
                self.schedule()
            return dict(action=action, status="restarted")
        raise ValueError("Restart is not available for this checkpoint")

    async def _control_stop(self, task_id, phase, state, original):
        if phase == "submitted":
            return await self._control_stop_submitted(task_id, phase, state, original)
        if phase not in ("plan", "dispatch"):
            raise ValueError("Stop is not available for this phase")
        if state.get("stop_requested"):
            raise ValueError("Stop already requested")
        job = self.jobs.get(task_id)
        reason = "Stopped by operator"
        if phase == "dispatch":
            with transaction() as conn:
                current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                if not current or current["phase"] != phase or current["state"] != original:
                    raise ValueError("Checkpoint changed; refresh and try again")
                stopped = json.loads(current["state"])
                stopped["held_from"] = "dispatch"
                self._save(conn, task_id, "stopped", stopped, reason=reason)
            if job is not None:
                job.cancel()
            return dict(action="stop", status="stopped")
        with transaction() as conn:
            current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not current or current["phase"] != phase or current["state"] != original:
                raise ValueError("Checkpoint changed; refresh and try again")
            plan_state = json.loads(current["state"])
            if job is None:
                plan_state["held_from"] = "plan"
                self._save(conn, task_id, "stopped", plan_state, reason=reason)
                return dict(action="stop", status="stopped")
            plan_state["stop_requested"] = True
            plan_state["stop_reason"] = reason
            self._save(conn, task_id, "plan", plan_state, reason="Stop requested; waiting for a safe boundary")
        self.stops[task_id] = reason
        return dict(action="stop", status="deferred")

    async def _control_stop_submitted(self, task_id, phase, state, original):
        """Request Stop for the current submitted attempt without cancelling the job.

        The pending flag is durable before the frame is sent. A repeat with that
        pending checkpoint does not send again. An unconfirmed send, including
        cancellation of this task during the send, does not promise Continue and
        does not release the slot or reservation.
        """
        if state.get("stop_uncertain"):
            raise ValueError(STOP_UNCONFIRMED_REASON)
        if state.get("stop_requested"):
            return dict(action="stop", status="stop_requested")
        blocked = submitted_stop_block(state)
        if blocked:
            raise ValueError(blocked)
        run_id = state["run_id"]
        request_id = state["request_id"]
        with transaction() as conn:
            current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not current or current["phase"] != phase or current["state"] != original:
                raise ValueError("Checkpoint changed; refresh and try again")
            fresh = json.loads(current["state"])
            blocked = submitted_stop_block(fresh)
            if blocked:
                raise ValueError(blocked)
            if fresh.get("run_id") != run_id or fresh.get("request_id") != request_id:
                raise ValueError("Checkpoint changed; refresh and try again")
            fresh["stop_requested"] = True
            fresh.pop("stop_uncertain", None)
            fresh.pop("stop_reason", None)
            self._save(conn, task_id, "submitted", fresh, reason=STOP_REQUESTED_REASON)
        try:
            outcome = await pi_worker_transport.stop(run_id, request_id)
        except asyncio.CancelledError:
            # The client dropped the HTTP task while STOP was in flight. The
            # frame is not a confirmed delivery, so do not leave a bare
            # stop_requested that promises Continue. The reservation stays.
            self._mark_stop_uncertain(task_id, run_id, request_id)
            raise
        if outcome == STOP_SENT:
            return dict(action="stop", status="stop_requested")
        if outcome == STOP_ALREADY_COMPLETED:
            # A confirmed stop terminal still needs the pending flag so durable()
            # can record it. Any other already-accepted terminal owns the outcome.
            if self._pending_terminal_status(run_id, request_id) != STOPPED_CHECKPOINTED:
                self._clear_stop_pending_if_current(task_id, run_id, request_id)
            raise ValueError(STOP_ALREADY_DONE_DETAIL)
        self._mark_stop_uncertain(task_id, run_id, request_id)
        raise ValueError(STOP_UNCONFIRMED_REASON)

    @staticmethod
    def _pending_terminal_status(run_id, request_id):
        pending = pi_worker_transport.pending
        if (pending is None or pending.ids.get("run_id") != run_id
                or pending.ids.get("request_id") != request_id):
            return None
        message = pending.message
        if not isinstance(message, dict):
            return None
        return message.get("status")

    def _clear_stop_pending_if_current(self, task_id, run_id, request_id):
        with transaction() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                return
            current = json.loads(row["state"])
            if current.get("run_id") != run_id or current.get("request_id") != request_id:
                return
            if not current.get("stop_requested") and not current.get("stop_uncertain"):
                return
            clear_stop_pending(current)
            if row["phase"] == "submitted":
                self._save(conn, task_id, "submitted", current)
                return
            if route_version(current) >= 2:
                current["control_version"] = current.get("control_version", 0) + 1
            conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(current), task_id))

    def _mark_stop_uncertain(self, task_id, run_id, request_id):
        """Record an unconfirmed send without promising that the attempt stopped.

        ``stop_requested`` stays set so a later valid terminal can still confirm.
        The projection treats ``stop_uncertain`` as not stopping.
        """
        with transaction() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["phase"] != "submitted":
                return
            current = json.loads(row["state"])
            if current.get("run_id") != run_id or current.get("request_id") != request_id:
                return
            if current.get("stop_uncertain") and current.get("stop_requested"):
                return
            current["stop_requested"] = True
            current["stop_uncertain"] = True
            self._save(conn, task_id, "submitted", current, reason=STOP_UNCONFIRMED_REASON)

    async def _control_cleanup(self, task_id, phase, state, original):
        with transaction() as conn:
            current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not current or current["phase"] != phase or current["state"] != original:
                raise ValueError("Checkpoint changed; refresh and try again")
            task = conn.execute("SELECT merged_to_main, cleanup_pending FROM tasks WHERE id=?", (task_id,)).fetchone()
            if task is None:
                raise ValueError("Pi task not found")
            fresh = json.loads(current["state"])
            if phase not in ("stopped", "done", "operator"):
                raise ValueError("Cleanup is not available for this phase")
            if phase == "stopped" and (fresh.get("held_from") == "submitted_stopped"
                                        or worker_checkpoint_kind(fresh) == "stop"):
                raise ValueError(STOP_PROTECTED_CLEANUP)
            if task_id in self.jobs:
                raise ValueError("Pi task is still active")
            if pi_worker_transport.active(fresh.get("run_id")):
                raise ValueError("Worker operation has not settled")
            if phase == "done" and not task["merged_to_main"]:
                raise ValueError("PR не влит")
            if phase == "operator" and fresh.get("held_from") not in {"plan", "plan_review", "dispatch", "submitted_timeout"}:
                raise ValueError("Очистка недоступна для этого операторского чекпоинта")
            if fresh.get("worktree_cleaned"):
                raise ValueError("Worktree уже очищен")
            online = (pi_worker_transport.socket is not None
                      and "cleanup" in pi_worker_transport.capabilities)
            fresh["cleanup_error"] = None
            fresh["control_version"] = fresh.get("control_version", 0) + 1
            if task["cleanup_pending"]:
                if not online:
                    raise ValueError("Pi Worker офлайн или не поддерживает cleanup")
                conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(fresh), task_id))
            else:
                cleanup_head = fresh.get("approved_sha") if phase == "done" else None
                conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (dumps(fresh), task_id))
                conn.execute(
                    "UPDATE tasks SET cleanup_pending=1, cleanup_head=?, updated_at=? WHERE id=?",
                    (cleanup_head, now(), task_id),
                )
        await dispatcher.send_pending_cleanup(task_id)
        return dict(action="cleanup", status="requested")

    def recover(self):
        with transaction() as conn:
            for row in conn.execute("SELECT * FROM pi_tasks WHERE phase='submitted'").fetchall():
                state = json.loads(row["state"])
                pending_stop = bool(state.get("stop_requested"))
                state["held_from"] = row["phase"]
                # A restart is not proof the worker stopped. Drop the pending
                # promise so stopping does not stick, but keep the reservation.
                clear_stop_pending(state)
                reason = STOP_UNCONFIRMED_HOLD if pending_stop else (
                    "Interrupted side effect; reconcile the Unity journal/remote")
                self._save(conn, row["task_id"], "operator", state, reason=reason)
            for row in conn.execute("SELECT * FROM pi_tasks WHERE phase='publishing_question'").fetchall():
                state = json.loads(row["state"])
                if route_version(state) >= 2 and not state.get("publish_started"):
                    continue  # Publication never started; schedule will publish the durable questions.
                state["held_from"] = row["phase"]
                self._save(conn, row["task_id"], "operator", state,
                           reason="Interrupted side effect; reconcile the YouGile message")

    def schedule(self):
        if not settings.pi_enabled:
            return
        with connect() as conn:
            rows = conn.execute("""SELECT p.task_id, p.phase, p.state FROM pi_tasks p WHERE NOT EXISTS (
                SELECT 1 FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on_task_id
                WHERE d.task_id=p.task_id AND t.merged_to_main=0) ORDER BY p.task_id""").fetchall()
        seen = set()
        for row in rows:
            task_id, phase = row["task_id"], row["phase"]
            seen.add(task_id)
            if phase != "dispatch":
                self._dispatch_skips.pop(task_id, None)
            if phase == "dispatch" and task_id in self.jobs:
                self._note_dispatch_skip(task_id, "jobs")
                continue
            if task_id in self.jobs or phase not in RUNNABLE:
                continue
            state = json.loads(row["state"])
            if phase == "dispatch" and not self._dispatch_ready(task_id, state):
                self._note_dispatch_skip(task_id, self._dispatch_block_reason(task_id, state) or "not_ready")
                continue
            if phase == "dispatch":
                self._dispatch_skips.pop(task_id, None)
            if state.get("stop_requested"):
                with transaction() as conn:
                    current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                    if current is None or current["phase"] != phase:
                        continue
                    held = json.loads(current["state"])
                    if not held.get("stop_requested"):
                        continue
                    held["held_from"] = phase
                    discard_pi_session(held)
                    self._save(conn, task_id, "stopped", held,
                               reason=held.get("stop_reason") or "Stopped at a safe boundary")
                continue
            self._start_job(task_id)
        for stale in list(self._dispatch_skips):
            if stale not in seen:
                self._dispatch_skips.pop(stale, None)

    async def poll(self):
        while True:
            self.schedule()
            try:
                await self.reconcile()
            except Exception:
                log.warning("Pi: could not reconcile YouGile replies")
            await asyncio.sleep(5)

    async def shutdown(self):
        jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self.jobs.clear()
        self.rosters.clear()
        self.subagents.clear()
        self.roots.clear()
        self.server_run.clear()
        self.stops.clear()

    async def model(self, task_id, checkout, prompt, *, unity=None, session_id=None, persist_session=False):
        from pi_adapter import PiConfig, run_pi

        try:
            tools = "run_unity_worker" if unity is not None else "read,grep,find,ls,Agent,get_subagent_result"
            cfg = PiConfig(command=(*settings.pi_command, "--tools", tools),
                           aliases={"balanced": settings.pi_model}, timeout=settings.pi_timeout)
            result = await run_pi(checkout, prompt, config=cfg, on_unity_request=unity, session_id=session_id,
                                  persist_session=persist_session,
                                  on_active_agents=lambda agents: self.rosters.update({task_id: [asdict(a) for a in agents]}),
                                  on_subagents=lambda agents: self.subagents.update({task_id: [asdict(a) for a in agents]}),
                                  on_root_snapshot=lambda snapshot: self.roots.update({task_id: asdict(snapshot)}))
            if result.root is not None:
                self.roots[task_id] = asdict(result.root)
            if result.error and _USAGE_LIMIT.search(result.error):
                raise PiUsageLimit(result.session_id or "")
            if result.disposition != "started" or result.error or result.stop_reason != "stop" or result.active_agents:
                raise ValueError("Pi did not finish cleanly")
            if unity is None:
                value = json.loads(result.text)
                if not isinstance(value, dict):
                    raise ValueError("Expected a Pi JSON object")
                return value
        finally:
            self.rosters.pop(task_id, None)

    async def drive(self, task_id):
        phase = None
        try:
            while True:
                with connect() as conn:
                    row = conn.execute("SELECT tasks.*, phase, state FROM tasks JOIN pi_tasks ON task_id=id WHERE id=?",
                                       (task_id,)).fetchone()
                if row is None:
                    return
                phase, state = row["phase"], json.loads(row["state"])
                if phase not in RUNNABLE:
                    return
                if phase == "dispatch" and not self._dispatch_ready(task_id, state):
                    self._note_dispatch_skip(task_id, self._dispatch_block_reason(task_id, state) or "not_ready")
                    return
                await self.step(row, state)
                if phase == "dispatch":  # release Pi before the independent review
                    return
        except asyncio.CancelledError:
            raise  # restart consults the durable checkpoint, not the model transcript
        except Exception as exc:
            # Details from tools/models can contain credentials. Report the checkpoint, not raw diagnostics.
            log.warning("Pi task %s stopped, phase=%s error=%s", task_id, phase, type(exc).__name__)
            with transaction() as conn:
                row = conn.execute("SELECT * FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                if row and row["phase"] != "operator":
                    state = json.loads(row["state"])
                    state.pop("stop_requested", None)
                    state.pop("stop_reason", None)
                    state["held_from"] = row["phase"]
                    self._save(conn, task_id, "operator", state, reason=f"Pi stopped at {row['phase']}; operator reconciliation required")
        finally:
            self.flush_server_subagents(task_id)
            self.flush_server_root(task_id)
            self.subagents.pop(task_id, None)
            self.roots.pop(task_id, None)
            self.server_run.pop(task_id, None)
            self.rosters.pop(task_id, None)
            self.stops.pop(task_id, None)
            self.jobs.pop(task_id, None)

    async def step(self, task, state):
        task_id, phase, branch = task["id"], task["phase"], task["branch_name"]
        url = state["url"]
        version = route_version(state)
        if phase == "pr":
            if version >= 2:
                await self.pr_v2(task, state)
            else:
                pr_url = await asyncio.to_thread(draft_pr, state, branch, task["title"])
                self.save(task_id, "done", state, pr_url=pr_url)
            return
        if phase == "resolve_question":
            await self.resolve_question_v2(task, state)
            return
        if phase == "publishing_question":
            if version >= 2:
                await self.publish_question_v2(task, state)
            else:
                state["held_from"] = "publishing_question"
                self.hold_operator(task_id, state, "Interrupted side effect; reconcile the YouGile message")
            return

        saved = state.get("pi_session")
        resuming = (phase in SESSION_PHASES and isinstance(saved, dict) and saved.get("phase") == phase
                    and isinstance(saved.get("id"), str) and _SESSION_ID.fullmatch(saved["id"])
                    and isinstance(saved.get("scratch"), str))
        if not resuming and (phase == "plan" or "guard" not in state):
            tip = await asyncio.to_thread(remote_head, url, branch)
            base = tip or await asyncio.to_thread(remote_head, url, "main")
            if not base:
                raise ValueError("Repository must have a main branch")
            state["guard"] = dict(repo=state["repo"], base=base, branch_exists=bool(tip))
            state.pop("approved_plan", None)
        guard = state["guard"]
        ref = branch if guard["branch_exists"] else "main"
        sha = state["sha"] if phase == "review" else guard["base"]
        if phase == "review":
            ref = branch
        if not guard["branch_exists"] and phase != "review" and await asyncio.to_thread(remote_head, url, branch):
            raise ValueError("Branch appeared during planning")
        if version >= 2 and phase == "dispatch":
            self.save(task_id, phase, state)
            await self.dispatch_v2(task, state)
            return
        if resuming:
            parent = Path(saved["scratch"])
            path = open_scratch(parent)
            session_id = saved["id"]
        else:
            if saved:
                discard_pi_session(state)
            parent = new_scratch()
            path = parent / "checkout"
            session_id = None
        kept = False

        def stop_if_requested(current_phase):
            nonlocal kept
            reason = self._stop_requested(task_id)
            if reason is None:
                return False
            self._apply_stop(task_id, state, current_phase, reason)
            kept = False
            return True

        def hold_limit(exc: PiUsageLimit):
            nonlocal kept
            if stop_if_requested(phase):
                return
            if phase not in SESSION_PHASES or not _SESSION_ID.fullmatch(exc.session_id):
                raise ValueError("Pi usage limit did not leave a resumable session") from exc
            state["held_from"] = phase
            state["pi_session"] = {"id": exc.session_id, "scratch": str(parent), "phase": phase}
            self.hold_operator(task_id, state, (
                f"Pi usage limit reached during {phase}. Resume continues this Pi session after the limit resets."))
            kept = True

        try:
            if stop_if_requested(phase):
                return
            self.save(task_id, phase, state)
            if not resuming:
                await asyncio.to_thread(restore_checkout, url, ref, sha, path)
            if stop_if_requested(phase):
                return
            context = dumps(dict(title=task["title"], description=task["description"], sha=sha,
                                 plan=state.get("plan"), feedback=state.get("plan_feedback"), answers=state.get("answers", []),
                                 worker=state.get("worker_result")))
            persist = session_id is None and phase in SESSION_PHASES

            async def call(prompt):
                if stop_if_requested(phase):
                    return None
                run_id = uuid4().hex
                self.server_run[task_id] = run_id
                try:
                    value = await self.model(task_id, path, prompt, session_id=session_id, persist_session=persist)
                except PiUsageLimit as exc:
                    self.record_server_subagents(task_id, state, run_id)
                    self.record_server_root(task_id, state, run_id)
                    hold_limit(exc)
                    return None
                self.record_server_subagents(task_id, state, run_id)
                self.record_server_root(task_id, state, run_id)
                state.pop("pi_session", None)
                return value

            if version >= 2:
                if phase == "plan":
                    await self.plan_v2(task, state, context, call, resuming, stop=stop_if_requested)
                else:
                    raise ValueError(f"Unsupported Pi v2 phase: {phase}")
            elif phase == "plan":
                result = await call(_CONTINUE if resuming else
                    "Plan the Unity task. Use planner/scout subagents when available. "
                    'Do not implement. Wait for all subagents. Return raw JSON {"plan":"..."} or '
                    '{"questions":["..."]} for unresolved requirements only. Context data:\n' + context)
                if result is None:
                    return
                if set(result) == {"questions"}:
                    await self.ask(task, state, phase, result["questions"], stop=stop_if_requested)
                elif set(result) == {"plan"}:
                    state["plan"] = nonempty(result["plan"])
                    self.save(task_id, "plan_review", state)
                else:
                    raise ValueError("Invalid plan result")
            elif phase == "plan_review":
                digest = hashlib.sha256(state["plan"].encode()).hexdigest()
                result = await call(_CONTINUE if resuming else
                    "Independently review this exact plan; use auditor subagents when available. "
                    "Wait for all subagents. Return raw JSON with decision approve or revise, notes string, "
                    f"and subject equal to this plan digest: {digest}. For unresolved requirements instead return "
                    '{"questions":["..."]}. Context data:\n' + context)
                if result is None:
                    return
                if set(result) == {"questions"}:
                    await self.ask(task, state, "plan", result["questions"], stop=stop_if_requested)
                elif self.verdict(result, digest):
                    state["approved_plan"] = digest
                    self.save(task_id, "dispatch", state)
                else:
                    self.revise(task_id, state, "plan_feedback", result["notes"], "plan")
            elif phase == "dispatch":
                await self.dispatch(task, state, path)
            elif phase == "review":
                await asyncio.to_thread(_git, ["merge-base", "--is-ancestor", guard["base"], sha], path)
                diff = await asyncio.to_thread(_git, ["diff", "--no-ext-diff", "refs/pi/main...HEAD", "--"], path)
                diff_path = parent / "review.diff"
                diff_path.write_text(diff, encoding="utf-8")
                result = await call(_CONTINUE if resuming else
                    f"Independently review the exact pushed SHA {sha} against "
                    f"the approved plan. Read the diff at {diff_path} and inspect this detached checkout. "
                    "Use auditor subagents when available and wait for them. Return raw JSON with decision "
                    f"approve or revise, a notes string and subject equal to {sha}. Context data:\n{context}")
                if result is None:
                    return
                await asyncio.to_thread(require_head, url, branch, sha)
                if set(result) == {"questions"}:
                    await self.ask(task, state, "review", result["questions"], stop=stop_if_requested)
                elif self.verdict(result, sha):
                    state["approved_sha"] = sha
                    self.save(task_id, "pr", state)
                else:
                    state["guard"] = dict(repo=state["repo"], base=sha, branch_exists=True)
                    self.revise(task_id, state, "review_notes", result["notes"], "dispatch")
        finally:
            if not kept:
                shutil.rmtree(parent, ignore_errors=True)

    @staticmethod
    def valid_v2_plan(result):
        if set(result) != {"sdd", "plan", "criteria", "checks"}:
            return False
        if not all(isinstance(result[key], str) and result[key].strip() for key in ("sdd", "plan")):
            return False
        for key in ("criteria", "checks"):
            value = result[key]
            if not isinstance(value, list) or not 1 <= len(value) <= 50:
                return False
            if not all(isinstance(item, str) and item.strip() and len(item) <= 2000 for item in value):
                return False
        return True

    @staticmethod
    def accepted_answers(value):
        if not isinstance(value, list):
            return []
        accepted = []
        for item in value:
            if not isinstance(item, dict):
                continue
            questions = item.get("questions")
            answer = item.get("answer")
            if not isinstance(questions, list) or not questions or not all(
                isinstance(question, str) and question.strip() for question in questions
            ):
                continue
            if not isinstance(answer, str) or not answer.strip():
                continue
            question = questions[0].strip() if len(questions) == 1 else "; ".join(q.strip() for q in questions)
            accepted.append({"question": question, "answer": answer.strip()})
        return accepted

    @classmethod
    def worker_plan(cls, state):
        parts = []
        if state.get("sdd"):
            parts.append("# SDD\n" + state["sdd"])
        if state.get("plan"):
            parts.append("# Plan\n" + state["plan"])
        if state.get("criteria"):
            parts.append("# Acceptance criteria\n" + "\n".join(f"- {item}" for item in state["criteria"]))
        if state.get("checks"):
            parts.append("# Verification\n" + "\n".join(f"- {item}" for item in state["checks"]))
        accepted = cls.accepted_answers(state.get("answers"))
        if accepted:
            parts.append("# Accepted answers\n" + "\n\n".join(
                f"Q: {item['question']}\nA: {item['answer']}" for item in accepted
            ))
        return "\n\n".join(parts)

    @classmethod
    def bundle_digest(cls, state):
        return hashlib.sha256(cls.worker_plan(state).encode()).hexdigest()

    @classmethod
    def upgrade_legacy_bundle(cls, state):
        """Bind the approval anchor on a legacy Pi v2 checkpoint that predates it.

        Older v2 checkpoints carry a valid ``approved_plan`` signature but
        neither ``approved_bundle`` nor ``bundle_revision``, so a legitimate
        operator pre-push retry would pass the API and then fail dispatch.
        Only that exact legacy shape is upgraded from the current bundle, and
        only while the structured state and the old plan signature still hold
        and no question/resume checkpoint is attached. A partially signed,
        already signed or drifted checkpoint is never re-signed; v1 is skipped.
        A closed YouGile Q&A leaves its message id behind as a historical
        ``question_id`` marker, which alone must not block the retry: it is
        accepted and preserved only together with the accepted answers that
        prove the question was answered and reconciled, and only while no
        active question/resume marker is attached.
        """
        if route_version(state) < 2:
            return False
        if "approved_bundle" in state or "bundle_revision" in state:
            return False
        if any(state.get(key) for key in (
                "worker_questions", "worker_question_link", "worker_resume", "publish_started",
                "question_approved_bundle", "question_bundle_revision",
                "question_contract_digest")):
            return False
        if state.get("question_id") is not None and not cls.accepted_answers(state.get("answers")):
            return False
        if not cls.valid_v2_plan({key: state.get(key) for key in ("sdd", "plan", "criteria", "checks")}):
            return False
        if hashlib.sha256(state["plan"].encode()).hexdigest() != state.get("approved_plan"):
            return False
        state["approved_bundle"] = cls.bundle_digest(state)
        state["bundle_revision"] = 1
        return True

    @classmethod
    def contract_digest(cls, state):
        """Digest of the approved structured contract without accepted answers.

        This is the drift anchor for a Unity question resume: the SDD, plan,
        criteria and checks are the operator-approved contract and may not
        change while a question is open. Accepted answers are deliberately
        excluded so the only allowed delta is the confirmed clarification.
        """
        return hashlib.sha256(cls.worker_plan({**state, "answers": []}).encode()).hexdigest()

    @staticmethod
    def answers_digest(answers):
        return hashlib.sha256(dumps(answers).encode()).hexdigest()

    @staticmethod
    def answer_data(value):
        """Bounded single-line form of an accepted answer, carried as data only."""
        if not isinstance(value, str):
            return None
        text = " ".join(value.split())
        return text if 0 < len(text) <= ANSWER_LIMIT else None

    @classmethod
    def safe_answer(cls, value):
        """Bounded, private-data-free form of a Unity clarification, or None.

        The clarification is carried into the approved bundle, so it may not
        exceed the answer limit and may not look like a credential, a private
        path or a dump. The text itself is never logged.
        """
        data = cls.answer_data(value)
        if data is None:
            return None
        return sanitize_question(data, limit=ANSWER_LIMIT)

    @staticmethod
    def single_question_answers(value):
        """Accepted answers whose original record asked exactly one question.

        A multi-question record is shown in the bundle as one glued Q&A string,
        so that glued text must never be used as an exact-match key for a new
        question; matching always starts from the original single record.
        """
        if not isinstance(value, list):
            return
        for item in value:
            if not isinstance(item, dict):
                continue
            questions = item.get("questions")
            answer = item.get("answer")
            if (isinstance(questions, list) and len(questions) == 1
                    and isinstance(questions[0], str) and questions[0].strip()
                    and isinstance(answer, str) and answer.strip()):
                yield questions[0], answer

    @classmethod
    def correlated_answer(cls, state, questions):
        """Return the one accepted answer that verifiably matches this question.

        Only an exact normalized match against the original single-question
        record of an accepted answer counts; glued multi-question text, several
        distinct matches, a multi-part question or an unusable answer stay
        unresolved and must be published for the operator instead of guessed.
        """
        if not isinstance(questions, list) or len(questions) != 1:
            return None
        asked = normalized_question(questions[0])
        if not asked:
            return None
        matches = {answer for question, answer in cls.single_question_answers(state.get("answers"))
                   if normalized_question(question) == asked}
        if len(matches) != 1:
            return None
        return cls.safe_answer(matches.pop())

    def bind_question_checkpoint(self, state):
        """Persist the approved bundle revision this Unity question belongs to.

        The checkpoint is bound to the exact approved bundle revision and the
        non-answer contract plus the accepted answers it was dispatched with.
        A resume may advance this binding only by the confirmed clarification
        (see ``prepare_question_resume``); any other delta is drift.
        """
        state["question_bundle_revision"] = state.get("bundle_revision")
        state["question_approved_bundle"] = state.get("approved_bundle")
        state["question_contract_digest"] = self.contract_digest(state)
        state["question_answers_digest"] = self.answers_digest(state.get("answers", []))

    def prepare_question_resume(self, state):
        """Validate the resume delta against the bound question checkpoint.

        Returns ``None`` and advances the approved bundle revision only when the
        contract is unchanged and exactly one confirmed clarification was added
        to the accepted answers. Any other delta returns a drift reason and the
        caller must hold for operator reconciliation rather than dispatch.
        """
        required = ("question_bundle_revision", "question_approved_bundle",
                    "question_contract_digest", "question_answers_digest")
        missing = [key for key in required if key not in state]
        if missing:
            return "missing Unity question bundle checkpoint"
        if self.contract_digest(state) != state["question_contract_digest"]:
            return "approved plan or contract changed while the question was open"
        answers = state.get("answers", [])
        if not isinstance(answers, list) or not answers:
            return "no confirmed clarification for the Unity question"
        if self.answers_digest(answers[:-1]) != state["question_answers_digest"]:
            return "accepted answers changed outside the confirmed clarification"
        if not self.matches_recorded_question(state, answers[-1]):
            return "the confirmed clarification does not match the recorded Unity question"
        if state.get("approved_bundle") != state["question_approved_bundle"]:
            return "approved bundle changed while the question was open"
        if state.get("bundle_revision") != state["question_bundle_revision"]:
            return "approved bundle revision changed while the question was open"
        state["approved_bundle"] = self.bundle_digest(state)
        state["bundle_revision"] = state.get("bundle_revision", 0) + 1
        return None

    @staticmethod
    def matches_recorded_question(state, clarification):
        """Check that the confirmed clarification answers the recorded question.

        The accepted pair is stored with the published form of the question, so
        it is compared with the published form of ``worker_questions`` recorded
        when Unity asked. A missing or different record fails closed.
        """
        asked = state.get("worker_questions")
        answered = clarification.get("questions") if isinstance(clarification, dict) else None
        if not isinstance(asked, list) or not asked or not isinstance(answered, list):
            return False
        if len(asked) != len(answered):
            return False
        return ([normalized_question(question) for question in answered]
                == [normalized_question(sanitize_question(question)) for question in asked])

    def _pending_blocks_dispatch(self) -> bool:
        """A live assignment blocks the slot. A dropped connection with no terminal does not."""
        transport = pi_worker_transport
        pending = transport.pending
        if pending is None or pending.result.done():
            return False
        if pending.abandoned and pending.message is None and pending.socket is not transport.socket:
            return False
        return True

    def _note_dispatch_skip(self, task_id, reason: str) -> None:
        """Log a dispatch skip once per reason change so the poll loop does not flood."""
        if self._dispatch_skips.get(task_id) == reason:
            return
        self._dispatch_skips[task_id] = reason
        log.info("Pi dispatch skipped task_id=%s reason=%s", task_id, reason)

    def _dispatch_block_reason(self, task_id, state) -> str | None:
        transport = pi_worker_transport
        if not transport.guarded:
            return "guard"
        if self._pending_blocks_dispatch():
            return "pending occupied"
        kind = queued_checkpoint_resume(state)
        if kind is None:
            return None
        required = checkpoint_resume_capability(kind)
        if transport.socket is None or required not in transport.capabilities:
            return "capability"
        with connect() as conn:
            others = conn.execute("SELECT state FROM pi_tasks WHERE task_id != ?", (task_id,)).fetchall()
        if any(json.loads(row["state"]).get("durable_reserve") for row in others):
            return "durable_reserve"
        return None

    def _dispatch_ready(self, task_id, state) -> bool:
        """Whether this dispatch row may be handed to the connected Worker now.

        A fresh assignment still needs only a guarded idle socket. A checkpoint
        resume also needs that worker's negotiated capability and a slot that is
        not held by another task's durable reservation. Otherwise the row stays
        in dispatch with its prior ids. A pending slot whose connection dropped
        without a terminal does not count as occupied.
        """
        if not pi_worker_transport.guarded or self._pending_blocks_dispatch():
            return False
        kind = queued_checkpoint_resume(state)
        if kind is None:
            return True
        return self._checkpoint_resume_ready(task_id, kind)

    def _checkpoint_resume_ready(self, task_id, kind) -> bool:
        required = checkpoint_resume_capability(kind)
        transport = pi_worker_transport
        if (transport.socket is None or not transport.guarded or self._pending_blocks_dispatch()
                or required not in transport.capabilities):
            return False
        with connect() as conn:
            others = conn.execute("SELECT state FROM pi_tasks WHERE task_id != ?", (task_id,)).fetchall()
        return not any(json.loads(row["state"]).get("durable_reserve") for row in others)

    def reserve_worker(self, task_id, message):
        """Atomically persist the durable Worker reservation before dispatch.

        A fresh dispatch claims the current ``run_id`` with a brand new
        ``request_id``. A resume must still reference the exact prior durable
        request; otherwise the reservation is not advanced and dispatch fails
        closed. This survives a backend restart because the checkpoint lives in
        ``pi_tasks``, not in the in-memory transport slot.
        """
        run_id = message["run_id"]
        request_id = message["request_id"]
        prior_run = message.get("prior_run")
        prior_request_id = message.get("prior_request_id")
        with transaction() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not row or row["phase"] != "submitted":
                raise PiWorkerUncertain(f"Run {run_id} is not in a dispatchable state")
            state = json.loads(row["state"])
            if state.get("stop_requested"):
                raise PiWorkerUncertain(
                    f"Run {run_id} has an unconfirmed stop; reconcile before dispatching")
            if prior_run is None:
                if state.get("run_id") != run_id:
                    raise PiWorkerUncertain(f"Run {run_id} does not match the task reservation")
                if state.get("request_id") or state.get("durable_reserve"):
                    raise PiWorkerUncertain(f"Run {run_id} already has a durable reservation; reconcile before dispatching")
            else:
                if state.get("run_id") != prior_run or state.get("request_id") != prior_request_id:
                    raise PiWorkerUncertain(f"Pi resume checkpoint for run {prior_run} is not the current durable request")
            for other in conn.execute("SELECT task_id, state FROM pi_tasks WHERE task_id != ?", (task_id,)).fetchall():
                other_state = json.loads(other["state"])
                if other_state.get("durable_reserve"):
                    raise PiWorkerUncertain(
                        f"Run {other_state['durable_reserve']} still holds the Pi Worker reservation; reconcile it first")
            state["request_id"] = request_id
            state["durable_reserve"] = run_id
            self._save(conn, task_id, "submitted", state)

    async def plan_v2(self, task, state, context, call, resuming, stop=None):
        task_id = task["id"]
        result = await call(_CONTINUE if resuming else V2_PLAN_PROMPT + context)
        if stop is not None and stop("plan"):
            return
        if result is None:
            return
        if set(result) == {"questions"}:
            await self.ask(task, state, "plan", result["questions"], stop=stop)
            return
        if set(result) == {"blocker"}:
            state["held_from"] = "plan"
            self.hold_operator(task_id, state, nonempty(result["blocker"], 2000))
            return
        if not self.valid_v2_plan(result):
            raise ValueError("Invalid Pi v2 plan result")
        state.update(
            sdd=nonempty(result["sdd"]),
            plan=nonempty(result["plan"]),
            criteria=[nonempty(item, 2000) for item in result["criteria"]],
            checks=[nonempty(item, 2000) for item in result["checks"]],
            approved_plan=hashlib.sha256(result["plan"].encode()).hexdigest(),
        )
        state["approved_bundle"] = self.bundle_digest(state)
        state["bundle_revision"] = state.get("bundle_revision", 0) + 1
        self.save(task_id, "dispatch", state)

    def _apply_worker_terminal(self, conn, task_id, state, message, ids, resume_kind):
        """Persist one settled terminal for the attempt already checked by the caller.

        Returns an operator notification reason, or None when this outcome must
        not notify. Stop confirmation is not a timeout and does not keep the
        exclusive reservation; the prior run/request binding stays in the row.
        """
        status = message.get("status")
        stop_pending = bool(state.get("stop_requested"))
        clear_stop_pending(state)
        self.record_worker_subagents(state, ids["run_id"])
        self.record_worker_root(state, ids["run_id"])
        if status == "question":
            questions = [nonempty(question, 2000) for question in message["questions"]]
            state["worker_questions"] = questions
            link = message.get("link")
            if isinstance(link, str) and link.strip():
                state["worker_question_link"] = link.strip()
            else:
                state.pop("worker_question_link", None)
            state["held_from"] = "submitted_question"
            self.bind_question_checkpoint(state)
            state.pop("durable_reserve", None)
            clear_checkpoint_markers(state)
            state["publish_started"] = False
            self._save(conn, task_id, "publishing_question", state, reason="Unity Pi asked a blocking question")
            return None
        if status == "completed":
            state.pop("durable_reserve", None)
            clear_checkpoint_markers(state)
            checkpoint = message.get("checkpoint")
            if isinstance(checkpoint, dict) and isinstance(checkpoint.get("worktree"), str) and checkpoint["worktree"].strip():
                conn.execute(
                    "UPDATE tasks SET worktree_path=? WHERE id=? AND worktree_path IS NULL",
                    (checkpoint["worktree"], task_id),
                )
            state.update(sha=message["sha"], worker_result=message, approved_sha=message["sha"])
            state.pop("dispatch_error", None)
            self._save(conn, task_id, "pr", state)
            return None
        if status == STOPPED_CHECKPOINTED and stop_pending:
            state.pop("durable_reserve", None)
            clear_checkpoint_markers(state)
            state.pop("worker_failure_reason", None)
            state["held_from"] = "submitted_stopped"
            state["worker_checkpoint_kind"] = "stop"
            self._save(conn, task_id, "stopped", state, reason="operator_stop")
            return "operator_stop"
        state["held_from"] = "submitted"
        if status == "uncertain" or (status == STOPPED_CHECKPOINTED and not stop_pending):
            clear_checkpoint_markers(state)
            error = message.get("error")
            if isinstance(error, str) and error.strip():
                state["worker_error"] = sanitize_worker_text(error)
            else:
                state.pop("worker_error", None)
            self._save(conn, task_id, "operator", state, reason=UNCERTAIN_HOLD)
            return UNCERTAIN_HOLD
        if status == TIMEOUT_CHECKPOINTED:
            reason = worker_failure_reason(message.get("reason"))
            state["worker_failure_reason"] = reason
            if resume_kind == "timeout":
                # One explicit continuation only: a timeout inside the resumed
                # attempt is an ordinary failure, never another resumable slot.
                state.pop("durable_reserve", None)
                clear_checkpoint_markers(state)
                self._save(conn, task_id, "operator", state,
                           reason="Unity Pi timed out again during the resumed attempt; operator reconciliation required")
            else:
                clear_checkpoint_markers(state)
                state["worker_checkpoint_kind"] = "timeout"
                state["held_from"] = "submitted_timeout"
                # Keep the durable reservation bound to the prior request so the
                # timeout checkpoint can be consumed exactly once. A confirmed
                # Stop does not use this reservation.
                self._save(conn, task_id, "operator", state,
                           reason="Unity Pi timed out with a confirmed checkpoint; Continue resumes it once")
            return None
        raw_reason = message.get("reason")
        reason = worker_failure_reason(raw_reason)
        error = message.get("error")
        if isinstance(error, str) and error.strip():
            state["worker_error"] = sanitize_worker_text(error)
        else:
            state.pop("worker_error", None)
        state["worker_failure_reason"] = reason
        state.pop("durable_reserve", None)
        clear_checkpoint_markers(state)
        log.warning(
            "Pi worker failed task_id=%s run_id=%s reason=%s error=%s",
            task_id, ids.get("run_id"), reason, state.get("worker_error"),
        )
        self._save(conn, task_id, "operator", state, reason=f"Unity failed ({reason}); reconcile before retrying")
        return state.get("worker_error") or f"Unity failed ({reason}); reconcile before retrying"

    def _requeue_unsent(self, task_id, run_id, resume_kind, cause=None):
        """Put an assignment that never left the server back in dispatch."""
        with transaction() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["phase"] != "submitted":
                return
            current = json.loads(row["state"])
            if current.get("run_id") != run_id:
                return
            current.pop("held_from", None)
            clear_stop_pending(current)
            if resume_kind == "timeout":
                current["worker_timeout_resume"] = True
            elif resume_kind == "stop":
                current["worker_stop_resume"] = True
            else:
                current.pop("request_id", None)
                current.pop("durable_reserve", None)
            if cause is not None:
                current["dispatch_error"] = sanitize_worker_text(cause)
            self._save(conn, task_id, "dispatch", current)

    def _hold_uncertain_attempt(self, task_id, run_id, cause=None):
        """Hold an attempt whose outcome is unknown without dropping its reservation."""
        log.warning(
            "Pi hold uncertain task_id=%s run_id=%s cause=%s",
            task_id, run_id, sanitize_worker_text(cause) if cause is not None else None,
        )
        notify = None
        with transaction() as conn:
            row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["phase"] != "submitted":
                return
            current = json.loads(row["state"])
            if current.get("run_id") != run_id:
                return
            pending_stop = bool(current.get("stop_requested"))
            current["held_from"] = "submitted"
            clear_stop_pending(current)
            self.record_worker_subagents(current, run_id)
            self.record_worker_root(current, run_id)
            if cause is not None:
                current["dispatch_error"] = sanitize_worker_text(cause)
            reason = STOP_UNCONFIRMED_HOLD if pending_stop else UNCERTAIN_HOLD
            self._save(conn, task_id, "operator", current, reason=reason)
            if route_version(current) >= 2:
                notify = reason
        if notify:
            self.queue_notification(task_id, "operator", reason=notify)

    async def dispatch_v2(self, task, state):
        task_id = task["id"]
        if hashlib.sha256(state["plan"].encode()).hexdigest() != state.get("approved_plan"):
            raise ValueError("Pi v2 plan is not approved")
        if self.bundle_digest(state) != state.get("approved_bundle"):
            raise ValueError("Pi v2 approved bundle does not match the accepted answers")
        # A post-question resume is a reconciled pre-push retry: the persisted
        # journal and approved bundle stay bound to the task, but the old wire
        # correlation is dropped and the next assignment gets a fresh run_id.
        # A confirmed stop or timeout continues the *same* run. The prior request
        # identity is kept for the Worker's single-use consume; transport issues
        # a brand-new request_id and negotiates accept again.
        resume_kind = queued_checkpoint_resume(state)
        # Do not leave dispatch until a compatible idle worker can take this
        # resume. A later reserve failure is requeued the same way; it must not
        # become an operator hold that drops the prior ids.
        if resume_kind and not self._checkpoint_resume_ready(task_id, resume_kind):
            self._note_dispatch_skip(task_id, self._dispatch_block_reason(task_id, state) or "not_ready")
            return
        if resume_kind:
            run_id = state.get("run_id")
            prior_request_id = state.get("request_id")
            if not valid_id(run_id) or not valid_id(prior_request_id):
                raise ValueError("Invalid Pi checkpoint resume identity")
            state.pop("worker_timeout_resume", None)
            state.pop("worker_stop_resume", None)
            clear_checkpoint_markers(state)
            clear_stop_pending(state)
        else:
            state.pop("worker_resume", None)
            state.pop("request_id", None)
            state.pop("durable_reserve", None)
            clear_checkpoint_markers(state)
            clear_stop_pending(state)
            previous_run_id = state.get("run_id")
            run_id = uuid4().hex
            state["run_id"] = run_id
            prior_request_id = None
            log.info("Pi dispatch task_id=%s old_run_id=%s new_run_id=%s", task_id, previous_run_id, run_id)
        transport_timeout = pi_worker_transport_timeout()
        state.pop("dispatch_error", None)
        if resume_kind:
            self.save(task_id, "submitted", state)  # commit before the socket can send anything
        else:
            with transaction() as conn:
                self._save_new_run(conn, task_id, "submitted", state)
        superseded = False

        async def durable(message, ids):
            nonlocal superseded
            notify = None
            persisted = None
            with transaction() as conn:
                row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
                if row is None:
                    superseded = True
                    return DURABLE_STALE
                current = json.loads(row["state"])
                # A REST stop and a later resume both write this row. Apply the
                # terminal only to the attempt that produced it.
                if (row["phase"] != "submitted" or current.get("run_id") != ids.get("run_id")
                        or current.get("request_id") != ids.get("request_id")):
                    superseded = True
                    return DURABLE_STALE
                notify = self._apply_worker_terminal(conn, task_id, current, message, ids, resume_kind)
                persisted = current
            if persisted is not None:
                state.clear()
                state.update(persisted)
            if notify:
                self.queue_notification(task_id, "operator", reason=notify)
            return DURABLE_SAVED

        async def reserve(message):
            if resume_kind:
                required = checkpoint_resume_capability(resume_kind)
                if required not in set(message.get("accept") or ()):
                    raise PiWorkerUnavailable(
                        "checkpoint resume worker did not negotiate the required capability")
            try:
                self.reserve_worker(task_id, message)
            except PiWorkerUncertain as exc:
                # The assignment has not been sent. Losing the resume form here
                # would turn an occupied slot into an operator hold.
                if resume_kind:
                    raise PiWorkerUnavailable(
                        "checkpoint resume is waiting for a free Pi Worker reservation") from exc
                raise
            state["request_id"] = message["request_id"]
            state["durable_reserve"] = message["run_id"]

        try:
            outcome = await pi_worker_transport.run(
                run_id=run_id, task_id=task_id, branch_name=task["branch_name"],
                approved_plan=self.worker_plan(state), review_notes="", guard=state["guard"],
                timeout=transport_timeout,
                durable=durable, reserve=reserve,
                **({"prior_run": run_id, "prior_request_id": prior_request_id} if resume_kind else {}))
        except PiWorkerUnavailable as exc:
            log.warning(
                "Pi dispatch requeued task_id=%s run_id=%s error=%s",
                task_id, run_id, sanitize_worker_text(exc),
            )
            self._requeue_unsent(task_id, run_id, resume_kind, cause=exc)
            return
        except PiWorkerStaleTerminal:
            return
        except Exception as exc:
            log.error(
                "Pi dispatch hold task_id=%s run_id=%s error=%s",
                task_id, run_id, sanitize_worker_text(exc),
            )
            if superseded:
                return
            self._hold_uncertain_attempt(task_id, run_id, cause=exc)
            return

        if superseded:
            return
        if outcome["status"] == "question":
            questions = [nonempty(question, 2000) for question in outcome["questions"]]
            if state.get("worker_question_iterations", 0) >= 1:
                self.hold_operator(
                    task_id, state,
                    "Second blocking question from Unity; operator reconciliation required before another iteration")
                return
            answer = self.correlated_answer(state, questions)
            if answer is not None:
                resumed = {**state, "answers": [*state.get("answers", []),
                                                 dict(questions=questions, answer=answer)]}
                drift = self.prepare_question_resume(resumed)
                if drift is not None:
                    state["held_from"] = "submitted_question"
                    self.hold_operator(task_id, state, f"Pi question resume drift: {drift}")
                    return
                resumed["worker_question_iterations"] = state.get("worker_question_iterations", 0) + 1
                resumed["worker_resume"] = True
                resumed.pop("held_from", None)
                resumed.pop("worker_questions", None)
                resumed.pop("worker_question_link", None)
                resumed.pop("publish_started", None)
                self.save(task_id, "dispatch", resumed)
                return
            await self.ask(task, state, "resolve_question", questions)
            return
        # completed, failed and uncertain outcomes were durably persisted before the ACK.

    async def resolve_question_v2(self, task, state):
        task_id = task["id"]
        if not self.accepted_answers(state.get("answers")):
            raise ValueError("No accepted answer for the Unity Pi question")
        guard = state["guard"]
        branch = task["branch_name"]
        url = state["url"]
        if guard["branch_exists"]:
            if await asyncio.to_thread(remote_head, url, branch) != guard["base"]:
                raise ValueError("Remote branch changed while the Pi question was open")
        elif await asyncio.to_thread(remote_head, url, branch) is not None:
            raise ValueError("Task branch appeared while the Pi question was open")
        drift = self.prepare_question_resume(state)
        if drift is not None:
            state["held_from"] = "submitted_question"
            self.hold_operator(task_id, state, f"Pi question resume drift: {drift}")
            return
        if state.get("worker_question_iterations", 0) >= 1:
            state["held_from"] = "submitted_question"
            self.hold_operator(task_id, state,
                               "Second blocking question or too many automatic Pi question iterations; "
                               "operator reconciliation required")
            return
        state["worker_question_iterations"] = state.get("worker_question_iterations", 0) + 1
        state["worker_resume"] = True
        state.pop("held_from", None)
        state.pop("worker_questions", None)
        state.pop("worker_question_link", None)
        state.pop("publish_started", None)
        self.save(task_id, "dispatch", state)

    async def publish_question_v2(self, task, state):
        """Resume a durable Unity question that never reached YouGile publication.

        ``durable()`` stores the raw questions and marks ``publish_started``
        before the ACK. A not-started publication is safe to continue here; an
        in-flight one must never be re-published blindly and is held for the
        operator to confirm the YouGile message ID.
        """
        if state.get("publish_started"):
            state["held_from"] = "publishing_question"
            self.hold_operator(task["id"], state,
                               "Interrupted question publication; confirm the YouGile message ID")
            return
        questions = state.get("worker_questions")
        if not isinstance(questions, list) or not questions:
            state["held_from"] = "submitted_question"
            self.hold_operator(task["id"], state,
                               "Pi question checkpoint is missing; operator reconciliation required")
            return
        await self.ask(task, state, "resolve_question", questions)

    async def pr_v2(self, task, state):
        task_id, branch, url = task["id"], task["branch_name"], state["url"]
        sha = state["sha"]
        if state.get("approved_sha") != sha or not SHA.fullmatch(sha):
            raise ValueError("Worker SHA is not approved for PR")
        parent = new_scratch()
        try:
            path = parent / "checkout"
            await asyncio.to_thread(restore_checkout, url, branch, sha, path)
            await asyncio.to_thread(_git, ["merge-base", "--is-ancestor", state["guard"]["base"], sha], path)
            pr_url = await asyncio.to_thread(draft_pr, state, branch, task["title"], state.get("route_version", 1))
            self.save(task_id, "done", state, pr_url=pr_url)
            if route_version(state) >= 2:
                self.queue_notification(task_id, "pi_pr_ready", link=pr_url)
        finally:
            shutil.rmtree(parent, ignore_errors=True)

    @staticmethod
    def verdict(result, subject):
        if (set(result) != {"subject", "decision", "notes"} or result["subject"] != subject
                or result["decision"] not in ("approve", "revise") or not isinstance(result["notes"], str)
                or len(result["notes"]) > 100_000):
            raise ValueError("Invalid or stale review verdict")
        return result["decision"] == "approve"

    def revise(self, task_id, state, key, notes, phase):
        count = state.get(key + "_count", 0) + 1
        if count > settings.pi_max_revisions:
            raise ValueError("Pi revision limit exceeded")
        state.update({key: nonempty(notes), key + "_count": count})
        self.save(task_id, phase, state)

    async def dispatch(self, task, state, checkout):
        task_id = task["id"]
        if hashlib.sha256(state["plan"].encode()).hexdigest() != state.get("approved_plan"):
            raise ValueError("Plan is not approved")
        outcome = None
        unavailable = False

        async def unity():
            nonlocal outcome, unavailable
            state["run_id"] = uuid4().hex
            transport_timeout = pi_worker_transport_timeout()
            self.save(task_id, "submitted", state)  # commit before the socket can send anything
            try:
                outcome = await pi_worker_transport.run(run_id=state["run_id"], task_id=task_id,
                    branch_name=task["branch_name"], approved_plan=state["plan"],
                    review_notes=state.get("review_notes", ""), guard=state["guard"],
                    timeout=transport_timeout)
            except PiWorkerUnavailable:
                unavailable = True
                self.save(task_id, "dispatch", state)
                return "Worker unavailable; assignment was not sent. Stop."
            except Exception:
                state["held_from"] = "submitted"
                self.record_worker_subagents(state, state["run_id"])
                self.record_worker_root(state, state["run_id"])
                self.hold_operator(task_id, state, "Unity assignment outcome uncertain; verify Worker journal and remote")
                return "Assignment outcome uncertain. Stop; do not retry."
            if outcome["status"] != "completed" or (state.get("review_notes") and outcome["sha"] == state.get("sha")):
                state["held_from"] = "submitted"
                self.record_worker_subagents(state, state["run_id"])
                self.record_worker_root(state, state["run_id"])
                reason = worker_failure_reason(outcome.get("reason"))
                state["worker_failure_reason"] = reason
                self.hold_operator(task_id, state,
                                   f"Unity failed ({reason}) or produced no revised commit; reconcile before retrying")
                return "Worker failed. Stop; do not retry."
            self.record_worker_subagents(state, state["run_id"])
            self.record_worker_root(state, state["run_id"])
            state.update(sha=outcome["sha"], worker_result=outcome, approved_sha=None)
            checkpoint = outcome.get("checkpoint")
            if isinstance(checkpoint, dict) and isinstance(checkpoint.get("worktree"), str) and checkpoint["worktree"].strip():
                with connect() as conn:
                    conn.execute(
                        "UPDATE tasks SET worktree_path=? WHERE id=? AND worktree_path IS NULL",
                        (checkpoint["worktree"], task_id),
                    )
            self.save(task_id, "review", state)
            return f"Worker successfully pushed {outcome['sha']}. Stop; the host will start independent SHA review."

        await self.model(task_id, checkout, "The plan is approved. Invoke run_unity_worker exactly once now. "
                         "Do not implement, publish, open PRs, or retry. After the tool returns, stop.", unity=unity)
        if not unavailable and (outcome is None or outcome["status"] != "completed"):
            raise ValueError("Unity operation did not complete")

    async def ask(self, task, state, resume, questions, *, stop=None):
        if not isinstance(questions, list) or not 1 <= len(questions) <= 20:
            raise ValueError("Invalid Pi questions")
        questions = [nonempty(q, 2000) for q in questions]
        if len(state.get("answers", [])) >= 10:
            raise ValueError("Pi question limit exceeded")
        if stop is not None and stop(resume):
            return False
        sanitized = [sanitize_question(question) for question in questions]
        if None in sanitized:
            # Never publish what may be a secret, an absolute path or a dump, and do not
            # advance progress or the question checkpoint for it.
            state["held_from"] = state.get("held_from") or (
                "submitted_question" if resume == "resolve_question" else resume)
            self.hold_operator(task["id"], state,
                               "Pi question needs operator review: it may contain private data")
            return False
        questions = sanitized
        issue = (task["external_issue_id"] or "").strip()
        state.pop("held_from", None)
        state.update(issue=issue, questions=questions, question_id=None, resume=resume,
                     publish_started=True)
        self.save(task["id"], "publishing_question", state)
        if not issue:
            raise ValueError("Pi questions require a linked YouGile issue")
        state["question_id"] = await publish_questions(issue, questions)
        self.save(task["id"], "question", state)
        if route_version(state) >= 2:
            self.queue_notification(task["id"], "question", link=task["external_issue_url"] or None)
        return True

    def waiting(self, issue=None):
        with connect() as conn:
            rows = conn.execute("SELECT * FROM pi_tasks WHERE phase='question' ORDER BY task_id").fetchall()
        for row in rows:
            state = json.loads(row["state"])
            if issue is None or state["issue"] == issue:
                yield row["task_id"], state

    def accept_answer(self, task_id, answer, *, issue=None, reply_to=None):
        if not answer.strip() or answer.startswith(BOT_PREFIXES):
            return False
        with connect() as conn:
            row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=? AND phase='question'", (task_id,)).fetchone()
        if not row:
            return False
        state = json.loads(row["state"])
        if issue is not None and (issue, reply_to) != (state["issue"], state["question_id"]):
            return False
        if state.get("resume") == "resolve_question":
            clarification = self.safe_answer(answer)
            if clarification is None:
                # Never store or log a clarification that may carry private data or
                # exceeds the bundle budget; the operator decides what to do instead.
                state["held_from"] = "submitted_question"
                self.hold_operator(task_id, state,
                                   "Pi Unity answer needs operator review: it may contain private data "
                                   "or exceed the accepted answer size")
                return False
            answer = clarification
        with transaction() as conn:
            row = conn.execute("SELECT state FROM pi_tasks WHERE task_id=? AND phase='question'", (task_id,)).fetchone()
            if not row:
                return False
            state = json.loads(row["state"])
            if issue is not None and (issue, reply_to) != (state["issue"], state["question_id"]):
                return False
            state.setdefault("answers", []).append(dict(questions=state["questions"], answer=answer))
            self._save(conn, task_id, state["resume"], state)
        self.schedule()
        return True

    async def reconcile(self, issue=None):
        accepted = []
        for task_id, state in self.waiting(issue):
            answer = await find_reply(state["issue"], state["question_id"])
            if answer and self.accept_answer(task_id, answer, issue=state["issue"], reply_to=state["question_id"]):
                accepted.append(task_id)
        return accepted

    async def continue_checkpoint(self, task_id):
        """Resume a confirmed stop or timeout checkpoint on the same run.

        Continue keeps ``run_id`` and the confirmed ``request_id`` so the next
        assignment is a validated resume with a new request identity. Accept is
        negotiated again by transport. Two concurrent calls cannot both commit.
        """
        with connect() as conn:
            row = conn.execute(
                "SELECT phase, state, branch_name, cleanup_pending FROM pi_tasks JOIN tasks ON task_id=id WHERE id=?",
                (task_id,),
            ).fetchone()
        if not row:
            raise ValueError("Pi task not found")
        original = row["state"]
        phase = row["phase"]
        state = json.loads(original)
        kind = checkpoint_resume_kind(phase, state)
        if kind is None:
            raise ValueError("No confirmed Unity Pi checkpoint to continue")
        if row["cleanup_pending"]:
            raise ValueError("Очистка worktree в очереди")
        if state.get("worktree_cleaned"):
            raise ValueError("Worktree удалён")
        run_id = state.get("run_id")
        prior_request_id = state.get("request_id")
        if not valid_id(run_id) or not valid_id(prior_request_id):
            raise ValueError("Invalid Pi checkpoint resume identity")
        if pi_worker_transport.active(run_id):
            raise ValueError("Worker operation has not settled")
        branch = row["branch_name"]
        guard = state["guard"]
        if guard["branch_exists"]:
            await asyncio.to_thread(require_head, state["url"], branch, guard["base"])
        else:
            if await asyncio.to_thread(remote_head, state["url"], branch) is not None:
                raise ValueError("Cannot continue: task branch exists on the remote")
            await asyncio.to_thread(require_head, state["url"], "main", guard["base"])
        pi_worker_transport.release(run_id)
        with transaction() as conn:
            current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            task = conn.execute("SELECT cleanup_pending FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not current or current["phase"] != phase or current["state"] != original:
                raise ValueError("Checkpoint changed")
            if task and task["cleanup_pending"]:
                raise ValueError("Очистка worktree в очереди")
            fresh = json.loads(current["state"])
            if checkpoint_resume_kind(current["phase"], fresh) != kind:
                raise ValueError("Checkpoint changed")
            if fresh.get("worktree_cleaned"):
                raise ValueError("Worktree удалён")
            if fresh.get("run_id") != run_id or fresh.get("request_id") != prior_request_id:
                raise ValueError("Checkpoint changed")
            if pi_worker_transport.active(run_id):
                raise ValueError("Worker operation has not settled")
            fresh.pop("held_from", None)
            fresh.pop("publish_started", None)
            clear_stop_pending(fresh)
            fresh.pop("worker_timeout_resume", None)
            fresh.pop("worker_stop_resume", None)
            fresh["worker_stop_resume" if kind == "stop" else "worker_timeout_resume"] = True
            self._save(conn, task_id, "dispatch", fresh)
        self.schedule()

    async def resume(self, task_id, *, run_id=None, confirmed_sha=None, question_id=None, retry_worker=False, replan=False):
        try:
            await self._resume(task_id, run_id=run_id, confirmed_sha=confirmed_sha, question_id=question_id,
                               retry_worker=retry_worker, replan=replan)
        except (ValueError, YougileError, RepoError, TimeoutExpired) as exc:
            log.warning("Pi resume refused task_id=%s run_id=%s reason=%s", task_id, run_id, exc)
            raise

    def _release_retry_slot(self, task_id, run_id) -> None:
        if pi_worker_transport.release(run_id) or pi_worker_transport.release_settled(run_id):
            return
        pending = pi_worker_transport.pending
        if pending is None:
            return
        log.warning(
            "Pi resume task_id=%s run_id=%s reason=worker slot not released pending_run=%s abandoned=%s",
            task_id, run_id, pending.ids.get("run_id"), pending.abandoned,
        )

    def _clear_worker_retry(self, task_id, run_id, state) -> None:
        """Leave a fresh dispatch row. The gate does not need durable_reserve for that."""
        self._release_retry_slot(task_id, run_id)
        state.pop("durable_reserve", None)
        state.pop("request_id", None)
        state.pop("publish_started", None)
        state.pop("worker_failure_reason", None)
        state.pop("worker_error", None)
        state.pop("dispatch_error", None)
        clear_checkpoint_markers(state)

    async def _resume(self, task_id, *, run_id=None, confirmed_sha=None, question_id=None, retry_worker=False, replan=False):
        if not settings.pi_enabled or task_id in self.jobs:
            raise ValueError("Pi mode disabled or task still active")
        with connect() as conn:
            row = conn.execute(
                "SELECT phase, state, branch_name, cleanup_pending FROM pi_tasks JOIN tasks ON task_id=id WHERE id=?",
                (task_id,),
            ).fetchone()
        if not row or row["phase"] != "operator":
            raise ValueError("Task is not waiting for an operator")
        if row["cleanup_pending"]:
            raise ValueError("Очистка worktree в очереди")
        original = row["state"]
        state = json.loads(original)
        version = route_version(state)
        prior = state.pop("held_from")
        if prior == "submitted":
            if run_id != state["run_id"] or question_id is not None or replan:
                raise ValueError("Supply the matching journal run_id")
            if pi_worker_transport.active(run_id):
                raise ValueError("Worker operation has not settled")
            branch = row["branch_name"]
            if retry_worker and confirmed_sha is None:
                # Operator attests the old operation is stopped and the local worktree safe.
                guard = state["guard"]
                if guard["branch_exists"]:
                    await asyncio.to_thread(require_head, state["url"], branch, guard["base"])
                else:
                    if await asyncio.to_thread(remote_head, state["url"], branch) is not None:
                        raise ValueError("Cannot retry: task branch exists on the remote")
                    await asyncio.to_thread(require_head, state["url"], "main", guard["base"])
                if self.upgrade_legacy_bundle(state):
                    log.warning("Pi task %s: bound the approval anchor of a legacy v2 checkpoint", task_id)
                self._clear_worker_retry(task_id, run_id, state)
                phase = "dispatch"
            elif (not retry_worker and confirmed_sha and SHA.fullmatch(confirmed_sha)
                  and not (state.get("review_notes") and confirmed_sha == state["guard"]["base"])):
                await asyncio.to_thread(require_head, state["url"], branch, confirmed_sha)
                self.record_worker_subagents(state, state["run_id"])
                self.record_worker_root(state, state["run_id"])
                pi_worker_transport.release(run_id)
                state.pop("durable_reserve", None)
                state.pop("request_id", None)
                state.pop("publish_started", None)
                if version >= 2:
                    state.update(sha=confirmed_sha, approved_sha=confirmed_sha, worker_result={"operator_confirmed": True})
                    phase = "pr"
                else:
                    state.update(sha=confirmed_sha, approved_sha=None, worker_result={"operator_confirmed": True})
                    phase = "review"
            else:
                raise ValueError("Confirm the successful SHA or explicitly request a reconciled retry")
        elif prior == "submitted_question":
            if (run_id != state["run_id"] or not retry_worker or confirmed_sha is not None
                    or question_id is not None or replan):
                raise ValueError("Supply the matching journal run_id and retry_worker after reconciling the Worker")
            if not self.accepted_answers(state.get("answers")):
                raise ValueError("Answer the published question before retrying the Worker")
            if state.get("worker_question_iterations", 0) >= 1:
                raise ValueError("Second blocking question requires operator reconciliation before another attempt")
            if pi_worker_transport.active(run_id):
                raise ValueError("Worker operation has not settled")
            drift = self.prepare_question_resume(state)
            if drift is not None:
                raise ValueError(f"Pi question resume drift: {drift}")
            branch = row["branch_name"]
            guard = state["guard"]
            if guard["branch_exists"]:
                await asyncio.to_thread(require_head, state["url"], branch, guard["base"])
            else:
                if await asyncio.to_thread(remote_head, state["url"], branch) is not None:
                    raise ValueError("Cannot retry: task branch exists on the remote")
                await asyncio.to_thread(require_head, state["url"], "main", guard["base"])
            self._clear_worker_retry(task_id, run_id, state)
            state["worker_resume"] = True
            phase = "dispatch"
        elif prior == "publishing_question":
            if not state["issue"] or not question_id or question_id <= 0 or run_id or confirmed_sha or retry_worker or replan:
                raise ValueError("Supply the confirmed YouGile message ID for this issue")
            message = await fetch_chat_message(state["issue"], question_id)
            text = message.get("text")
            if (message.get("deleted") or not isinstance(text, str) or not text.startswith(BOT_PREFIXES)
                    or not all(q in text for q in state["questions"])):
                raise ValueError("Message does not match the pending questions")
            state["question_id"] = question_id
            phase = "question"
        elif (replan and prior in {"plan", "plan_review", "dispatch"} and not state.get("sha")
              and not any((run_id, confirmed_sha, question_id, retry_worker))):
            discard_pi_session(state)
            phase = "plan"
        elif prior in RUNNABLE and not replan and not retry_worker and run_id is None and confirmed_sha is None and question_id is None:
            phase = prior
        else:
            raise ValueError("Cannot safely resume this checkpoint")
        with transaction() as conn:
            current = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not current or current["phase"] != "operator" or current["state"] != original:
                raise ValueError("Checkpoint changed")
            if phase in ("plan", "dispatch"):
                self._save_new_run(conn, task_id, phase, state)
            else:
                self._save(conn, task_id, phase, state)
        log.info("Pi resume succeeded task_id=%s old_run_id=%s", task_id, run_id)
        self.schedule()


pi_workflow = PiWorkflow()
