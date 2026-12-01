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
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .config import settings
from .database import connect, dumps, now, transaction
from .dispatcher import dispatcher
from .pi_worker_protocol import SHA, github_repository
from .pi_worker_transport import PiWorkerUnavailable, pi_worker_transport
from .repo import _git
from .tracker import BOT_PREFIXES, fetch_chat_message, find_reply, publish_questions


log = logging.getLogger(__name__)
PI_PHASES = {
    "plan": (1, "pi_running"), "plan_review": (2, "pi_running"),
    "dispatch": (3, "pi_waiting_worker"), "submitted": (3, "pi_running"),
    "review": (4, "pi_running"), "pr": (4, "pi_running"),
    "publishing_question": (0, "pi_running"), "question": (0, "waiting_answer"),
    "operator": (0, "needs_human"), "stopping": (0, "needs_human"), "stopped": (0, "needs_human"),
    "done": (5, "pi_pr_ready"),
}
RUNNABLE = {"plan", "plan_review", "dispatch", "review", "pr"}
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
    "script or asset files yourself. If the allowed task is documentation that genuinely needs an "
    "executor, delegate only that concrete change to a worker subagent: worker-fast for small, fully "
    "specified local assignments and worker for complex or multi-module ones. A worker never replaces "
    "scout, planner or reviewer duties. If a delegated assignment is blocked or turns out larger than "
    "specified, take back the concrete blocker with the facts already verified instead of repeating the "
    "investigation. Do not run roles as a mandatory pass, do not implement code, do not duplicate your "
    "subagents' work, and wait for every invoked subagent. Return raw JSON in exactly one of these "
    "shapes: "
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
        self.server_run: dict[int, str] = {}
        self.stops: dict[int, str] = {}

    def view(self, conn, task_id):
        row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        state = json.loads(row["state"])
        run_id = state.get("run_id")
        saved = state.get("pi_session")
        version = route_version(state)
        published = row["phase"] == "question" or state.get("question_id") is not None
        return dict(phase=row["phase"], route_version=version, sha=state.get("sha"),
                    approved_sha=state.get("approved_sha"), run_id=run_id,
                    questions=state.get("questions") if published else None,
                    answers=state.get("answers") if published else None,
                    resume_session=row["phase"] == "operator" and isinstance(saved, dict),
                    server_agents=self.rosters.get(task_id, []) if row["phase"] in RUNNABLE | {"submitted"} else [],
                    worker_agents=pi_worker_transport.active_agents.get(run_id, []) if row["phase"] == "submitted" else [],
                    subagents=self.subagent_view(task_id, state, run_id),
                    checkpoint=self.checkpoint(row["phase"], state) if version >= 2 else None,
                    controls=self.controls(task_id, row["phase"], state) if version >= 2 else None,
                    stopping=bool(state.get("stop_requested")) if version >= 2 else None)

    @staticmethod
    def checkpoint(phase, state):
        payload = dict(phase=phase, held_from=state.get("held_from"), run_id=state.get("run_id"),
                       sha=state.get("sha"), approved_plan=state.get("approved_plan"),
                       plan=state.get("plan"), review_notes=state.get("review_notes"),
                       question_id=state.get("question_id"), answers=len(state.get("answers", [])),
                       control_version=state.get("control_version", 0))
        return hashlib.sha256(dumps(payload).encode()).hexdigest()

    def controls(self, task_id, phase, state):
        return {"stop": self._stop_capability(phase, state),
                "continue": self._continue_capability(phase, state),
                "restart": self._restart_capability(task_id, phase, state)}

    @staticmethod
    def _stop_capability(phase, state):
        if phase == "stopping" or state.get("stop_requested"):
            return dict(enabled=False, kind="deferred", reason="Stop already requested; waiting for a safe boundary")
        if phase == "plan":
            return dict(enabled=True, kind="deferred", reason="Planning will stop at the next safe boundary")
        if phase == "dispatch":
            return dict(enabled=True, kind="immediate", reason=None)
        if phase == "submitted":
            return dict(enabled=False, kind=None, reason="Unity Worker cancel is unavailable; wait for the assignment to settle")
        if phase == "pr":
            return dict(enabled=False, kind=None, reason="PR publication is in progress and cannot be stopped safely")
        return dict(enabled=False, kind=None, reason="Stop is not available for this phase")

    @staticmethod
    def _continue_capability(phase, state):
        prior = state.get("held_from")
        if phase == "operator" and prior in SESSION_PHASES and isinstance(state.get("pi_session"), dict):
            return dict(enabled=True, kind="resume", reason=None)
        if phase == "stopped" and prior == "dispatch" and not state.get("sha"):
            return dict(enabled=True, kind="resume", reason=None)
        if phase == "operator" and prior == "submitted":
            return dict(enabled=False, kind=None, reason="Reconcile the Unity outcome via the operator resume flow")
        if phase == "operator" and prior in {"plan", "plan_review", "dispatch"}:
            return dict(enabled=False, kind=None, reason="This checkpoint cannot resume the same attempt; use restart")
        if phase == "operator" and prior == "pr":
            return dict(enabled=False, kind=None, reason="PR publication cannot be continued automatically")
        if phase == "operator" and prior == "publishing_question":
            return dict(enabled=False, kind=None, reason="Confirm the YouGile message ID before continuing")
        return dict(enabled=False, kind=None, reason="Continue is not available for this phase")

    @staticmethod
    def _restart_capability(task_id, phase, state):
        prior = state.get("held_from")
        if phase in ("operator", "stopped") and prior in {"plan", "plan_review", "dispatch"} and not state.get("sha"):
            return dict(enabled=True, kind="replan", reason=None)
        if phase == "operator" and prior == "submitted":
            return dict(enabled=False, kind=None,
                        reason="Use /pi/resume with retry_worker after reconciling the Unity outcome")
        return dict(enabled=False, kind=None, reason="Restart is not available for this phase")

    def _save(self, conn, task_id, phase, state, reason=None, pr_url=None):
        stage, status = PI_PHASES[phase]
        if route_version(state) >= 2:
            state["control_version"] = state.get("control_version", 0) + 1
        conn.execute("UPDATE pi_tasks SET phase=?, state=? WHERE task_id=?", (phase, dumps(state), task_id))
        conn.execute("UPDATE tasks SET status=?, current_stage=COALESCE(NULLIF(?,0), current_stage), hold_reason=?, "
                     "pr_url=COALESCE(?,pr_url), updated_at=? WHERE id=?",
                     (status, stage, reason, pr_url, now(), task_id))

    def queue_notification(self, task_id, event, *, reason=None, link=None):
        dispatcher.queue_pi_notification(task_id, event, reason=reason, link=link)

    def hold_operator(self, task_id, state, reason, *, notify=True):
        """Persist a Pi operator checkpoint, then notify (v2 only) after the commit."""
        self.save(task_id, "operator", state, reason=reason)
        if notify and route_version(state) >= 2:
            self.queue_notification(task_id, "operator", reason=reason)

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
        if action not in ("continue", "restart", "stop"):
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
        if action == "stop":
            return await self._control_stop(task_id, phase, state, original)

        if action == "continue":
            if (phase == "operator" and prior in SESSION_PHASES
                    and isinstance(state.get("pi_session"), dict)):
                await self.resume(task_id)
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
                    self._save(conn, task_id, "plan", restarted)
                self.schedule()
            return dict(action=action, status="restarted")
        raise ValueError("Restart is not available for this checkpoint")

    async def _control_stop(self, task_id, phase, state, original):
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

    def recover(self):
        with transaction() as conn:
            for row in conn.execute("SELECT * FROM pi_tasks WHERE phase IN ('submitted','publishing_question')").fetchall():
                state = json.loads(row["state"])
                state["held_from"] = row["phase"]
                self._save(conn, row["task_id"], "operator", state,
                           reason="Interrupted side effect; reconcile the Unity journal/remote or the YouGile message")

    def schedule(self):
        if not settings.pi_enabled:
            return
        with connect() as conn:
            rows = conn.execute("""SELECT p.task_id, p.phase, p.state FROM pi_tasks p WHERE NOT EXISTS (
                SELECT 1 FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on_task_id
                WHERE d.task_id=p.task_id AND t.merged_to_main=0) ORDER BY p.task_id""").fetchall()
        for row in rows:
            task_id, phase = row["task_id"], row["phase"]
            if task_id in self.jobs or phase not in RUNNABLE:
                continue
            if phase == "dispatch" and (not pi_worker_transport.guarded or pi_worker_transport.pending):
                continue
            state = json.loads(row["state"])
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
                                  on_subagents=lambda agents: self.subagents.update({task_id: [asdict(a) for a in agents]}))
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
                if phase == "dispatch" and (not pi_worker_transport.guarded or pi_worker_transport.pending):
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
            self.subagents.pop(task_id, None)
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
                    hold_limit(exc)
                    return None
                self.record_server_subagents(task_id, state, run_id)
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
    def worker_plan(state):
        parts = []
        if state.get("sdd"):
            parts.append("# SDD\n" + state["sdd"])
        if state.get("plan"):
            parts.append("# Plan\n" + state["plan"])
        if state.get("criteria"):
            parts.append("# Acceptance criteria\n" + "\n".join(f"- {item}" for item in state["criteria"]))
        if state.get("checks"):
            parts.append("# Verification\n" + "\n".join(f"- {item}" for item in state["checks"]))
        return "\n\n".join(parts)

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
        self.save(task_id, "dispatch", state)

    async def dispatch_v2(self, task, state):
        task_id = task["id"]
        if hashlib.sha256(state["plan"].encode()).hexdigest() != state.get("approved_plan"):
            raise ValueError("Pi v2 plan is not approved")
        state["run_id"] = uuid4().hex
        self.save(task_id, "submitted", state)  # commit before the socket can send anything
        try:
            outcome = await pi_worker_transport.run(
                run_id=state["run_id"], task_id=task_id, branch_name=task["branch_name"],
                approved_plan=self.worker_plan(state), review_notes="", guard=state["guard"],
                timeout=settings.pi_worker_timeout)
        except PiWorkerUnavailable:
            self.save(task_id, "dispatch", state)
            return
        except Exception:
            state["held_from"] = "submitted"
            self.record_worker_subagents(state, state["run_id"])
            self.hold_operator(task_id, state, "Unity assignment outcome uncertain; verify Worker journal and remote")
            return
        if outcome["status"] != "completed":
            state["held_from"] = "submitted"
            self.record_worker_subagents(state, state["run_id"])
            self.hold_operator(task_id, state, "Unity failed; reconcile before retrying", notify=False)
            return
        self.record_worker_subagents(state, state["run_id"])
        state.update(sha=outcome["sha"], worker_result=outcome, approved_sha=outcome["sha"])
        self.save(task_id, "pr", state)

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
            self.save(task_id, "submitted", state)  # commit before the socket can send anything
            try:
                outcome = await pi_worker_transport.run(run_id=state["run_id"], task_id=task_id,
                    branch_name=task["branch_name"], approved_plan=state["plan"],
                    review_notes=state.get("review_notes", ""), guard=state["guard"], timeout=settings.pi_worker_timeout)
            except PiWorkerUnavailable:
                unavailable = True
                self.save(task_id, "dispatch", state)
                return "Worker unavailable; assignment was not sent. Stop."
            except Exception:
                state["held_from"] = "submitted"
                self.record_worker_subagents(state, state["run_id"])
                self.hold_operator(task_id, state, "Unity assignment outcome uncertain; verify Worker journal and remote")
                return "Assignment outcome uncertain. Stop; do not retry."
            if outcome["status"] != "completed" or (state.get("review_notes") and outcome["sha"] == state.get("sha")):
                state["held_from"] = "submitted"
                self.record_worker_subagents(state, state["run_id"])
                self.hold_operator(task_id, state, "Unity failed or produced no revised commit; reconcile before retrying")
                return "Worker failed. Stop; do not retry."
            self.record_worker_subagents(state, state["run_id"])
            state.update(sha=outcome["sha"], worker_result=outcome, approved_sha=None)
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
            return
        issue = (task["external_issue_id"] or "").strip()
        state.update(issue=issue, questions=questions, question_id=None, resume=resume)
        self.save(task["id"], "publishing_question", state)
        if not issue:
            raise ValueError("Pi questions require a linked YouGile issue")
        state["question_id"] = await publish_questions(issue, questions)
        self.save(task["id"], "question", state)
        if route_version(state) >= 2:
            self.queue_notification(task["id"], "question", link=task["external_issue_url"] or None)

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

    async def resume(self, task_id, *, run_id=None, confirmed_sha=None, question_id=None, retry_worker=False, replan=False):
        if not settings.pi_enabled or task_id in self.jobs:
            raise ValueError("Pi mode disabled or task still active")
        with connect() as conn:
            row = conn.execute("SELECT phase, state, branch_name FROM pi_tasks JOIN tasks ON task_id=id WHERE id=?", (task_id,)).fetchone()
        if not row or row["phase"] != "operator":
            raise ValueError("Task is not waiting for an operator")
        original = row["state"]
        state = json.loads(original)
        version = route_version(state)
        prior = state.pop("held_from")
        if prior == "submitted":
            if run_id != state["run_id"] or question_id is not None or replan:
                raise ValueError("Supply the matching journal run_id")
            pending = pi_worker_transport.pending
            if pending and pending.ids["run_id"] == run_id:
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
                phase = "dispatch"
            elif (not retry_worker and confirmed_sha and SHA.fullmatch(confirmed_sha)
                  and not (state.get("review_notes") and confirmed_sha == state["guard"]["base"])):
                await asyncio.to_thread(require_head, state["url"], branch, confirmed_sha)
                self.record_worker_subagents(state, state["run_id"])
                if version >= 2:
                    state.update(sha=confirmed_sha, approved_sha=confirmed_sha, worker_result={"operator_confirmed": True})
                    phase = "pr"
                else:
                    state.update(sha=confirmed_sha, approved_sha=None, worker_result={"operator_confirmed": True})
                    phase = "review"
            else:
                raise ValueError("Confirm the successful SHA or explicitly request a reconciled retry")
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
            self._save(conn, task_id, phase, state)
        self.schedule()


pi_workflow = PiWorkflow()
