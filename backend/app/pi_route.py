"""Durable checkpoints for the opt-in Pi workflow; no legacy stage execution."""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .config import settings
from .database import connect, dumps, now, transaction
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
    "operator": (0, "needs_human"), "done": (5, "pi_pr_ready"),
}
RUNNABLE = {"plan", "plan_review", "dispatch", "review", "pr"}


def pin(conn, task, url: str):
    repo = github_repository(url)
    if not settings.pi_enabled or not repo:
        raise ValueError("Pi mode requires ORCHESTRATOR_PI_ENABLED and a github.com repository URL")
    if any(
        row["branch_name"] == task["branch_name"] and json.loads(row["state"])["repo"] == repo
        for row in conn.execute("SELECT branch_name, state FROM pi_tasks JOIN tasks ON tasks.id=task_id")
    ):
        raise ValueError("This repository and branch already belong to a Pi task")
    conn.execute("INSERT INTO pi_tasks VALUES (?, 'plan', ?)", (task["id"], dumps(dict(repo=repo, url=url))))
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


def draft_pr(state: dict, branch: str, title: str) -> str:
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
        pr = gh("--method", "POST", endpoint, "-f", f"head={branch}", "-f", "base=main",
                "-f", f"title={title}", "-f", f"body=Reviewed commit: `{sha}`", "-F", "draft=true")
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

    def view(self, conn, task_id):
        row = conn.execute("SELECT phase,state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        state = json.loads(row["state"])
        run_id = state.get("run_id")
        return dict(phase=row["phase"], sha=state.get("sha"), approved_sha=state.get("approved_sha"),
                    run_id=run_id, questions=state.get("questions") if row["phase"] == "question" else None,
                    server_agents=self.rosters.get(task_id, []) if row["phase"] in RUNNABLE | {"submitted"} else [],
                    worker_agents=pi_worker_transport.active_agents.get(run_id, []) if row["phase"] == "submitted" else [])

    def _save(self, conn, task_id, phase, state, reason=None, pr_url=None):
        stage, status = PI_PHASES[phase]
        conn.execute("UPDATE pi_tasks SET phase=?, state=? WHERE task_id=?", (phase, dumps(state), task_id))
        conn.execute("UPDATE tasks SET status=?, current_stage=COALESCE(NULLIF(?,0), current_stage), hold_reason=?, "
                     "pr_url=COALESCE(?,pr_url), updated_at=? WHERE id=?",
                     (status, stage, reason, pr_url, now(), task_id))

    def save(self, task_id, phase, state, **kwargs):
        with transaction() as conn:
            self._save(conn, task_id, phase, state, **kwargs)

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
            rows = conn.execute("""SELECT p.task_id, p.phase FROM pi_tasks p WHERE NOT EXISTS (
                SELECT 1 FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on_task_id
                WHERE d.task_id=p.task_id AND t.merged_to_main=0) ORDER BY p.task_id""").fetchall()
        for row in rows:
            task_id, phase = row["task_id"], row["phase"]
            if task_id in self.jobs or phase not in RUNNABLE:
                continue
            if phase == "dispatch" and (not pi_worker_transport.guarded or pi_worker_transport.pending):
                continue
            self.jobs[task_id] = asyncio.create_task(self.drive(task_id))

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

    async def model(self, task_id, checkout, prompt, *, unity=None):
        from pi_adapter import PiConfig, run_pi

        try:
            tools = "run_unity_worker" if unity is not None else "read,grep,find,ls,Agent,get_subagent_result"
            cfg = PiConfig(command=(*settings.pi_command, "--tools", tools),
                           aliases={"balanced": settings.pi_model}, timeout=settings.pi_timeout)
            result = await run_pi(checkout, prompt, config=cfg, on_unity_request=unity,
                                  on_active_agents=lambda agents: self.rosters.update({task_id: [asdict(a) for a in agents]}))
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
                    state["held_from"] = row["phase"]
                    self._save(conn, task_id, "operator", state, reason=f"Pi stopped at {row['phase']}; operator reconciliation required")
        finally:
            self.rosters.pop(task_id, None)
            self.jobs.pop(task_id, None)

    async def step(self, task, state):
        task_id, phase, branch = task["id"], task["phase"], task["branch_name"]
        url = state["url"]
        if phase == "pr":
            pr_url = await asyncio.to_thread(draft_pr, state, branch, task["title"])
            self.save(task_id, "done", state, pr_url=pr_url)
            return

        if phase == "plan" or "guard" not in state:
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
        self.save(task_id, phase, state)

        with TemporaryDirectory(prefix="orchestrator-pi-") as directory:
            path = Path(directory) / "checkout"
            await asyncio.to_thread(restore_checkout, url, ref, sha, path)
            context = dumps(dict(title=task["title"], description=task["description"], sha=sha,
                                 plan=state.get("plan"), feedback=state.get("plan_feedback"), answers=state.get("answers", []),
                                 worker=state.get("worker_result")))
            if phase == "plan":
                result = await self.model(task_id, path, "Plan the Unity task. Use planner/scout subagents when available. "
                    'Do not implement. Wait for all subagents. Return raw JSON {"plan":"..."} or '
                    '{"questions":["..."]} for unresolved requirements only. Context data:\n' + context)
                if set(result) == {"questions"}:
                    await self.ask(task, state, phase, result["questions"])
                elif set(result) == {"plan"}:
                    state["plan"] = nonempty(result["plan"])
                    self.save(task_id, "plan_review", state)
                else:
                    raise ValueError("Invalid plan result")
            elif phase == "plan_review":
                digest = hashlib.sha256(state["plan"].encode()).hexdigest()
                result = await self.model(task_id, path, "Independently review this exact plan; use auditor subagents when available. "
                    "Wait for all subagents. Return raw JSON with decision approve or revise, notes string, "
                    f"and subject equal to this plan digest: {digest}. For unresolved requirements instead return "
                    '{"questions":["..."]}. Context data:\n' + context)
                if set(result) == {"questions"}:
                    await self.ask(task, state, "plan", result["questions"])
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
                diff_path = Path(directory) / "review.diff"
                diff_path.write_text(diff, encoding="utf-8")
                result = await self.model(task_id, path, f"Independently review the exact pushed SHA {sha} against "
                    f"the approved plan. Read the diff at {diff_path} and inspect this detached checkout. "
                    "Use auditor subagents when available and wait for them. Return raw JSON with decision "
                    f"approve or revise, a notes string and subject equal to {sha}. Context data:\n{context}")
                await asyncio.to_thread(require_head, url, branch, sha)
                if set(result) == {"questions"}:
                    await self.ask(task, state, "review", result["questions"])
                elif self.verdict(result, sha):
                    state["approved_sha"] = sha
                    self.save(task_id, "pr", state)
                else:
                    state["guard"] = dict(repo=state["repo"], base=sha, branch_exists=True)
                    self.revise(task_id, state, "review_notes", result["notes"], "dispatch")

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
                self.save(task_id, "operator", state, reason="Unity assignment outcome uncertain; verify Worker journal and remote")
                return "Assignment outcome uncertain. Stop; do not retry."
            if outcome["status"] != "completed" or (state.get("review_notes") and outcome["sha"] == state.get("sha")):
                state["held_from"] = "submitted"
                self.save(task_id, "operator", state, reason="Unity failed or produced no revised commit; reconcile before retrying")
                return "Worker failed. Stop; do not retry."
            state.update(sha=outcome["sha"], worker_result=outcome, approved_sha=None)
            self.save(task_id, "review", state)
            return f"Worker successfully pushed {outcome['sha']}. Stop; the host will start independent SHA review."

        await self.model(task_id, checkout, "The plan is approved. Invoke run_unity_worker exactly once now. "
                         "Do not implement, publish, open PRs, or retry. After the tool returns, stop.", unity=unity)
        if not unavailable and (outcome is None or outcome["status"] != "completed"):
            raise ValueError("Unity operation did not complete")

    async def ask(self, task, state, resume, questions):
        if not isinstance(questions, list) or not 1 <= len(questions) <= 20:
            raise ValueError("Invalid Pi questions")
        questions = [nonempty(q, 2000) for q in questions]
        if len(state.get("answers", [])) >= 10:
            raise ValueError("Pi question limit exceeded")
        issue = (task["external_issue_id"] or "").strip()
        state.update(issue=issue, questions=questions, question_id=None, resume=resume)
        self.save(task["id"], "publishing_question", state)
        if not issue:
            raise ValueError("Pi questions require a linked YouGile issue")
        state["question_id"] = await publish_questions(issue, questions)
        self.save(task["id"], "question", state)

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
