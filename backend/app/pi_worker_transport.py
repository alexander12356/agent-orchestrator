"""Server-side callable for the Pi tool; independent of legacy stages."""

import asyncio
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .pi_worker_protocol import (
    ACK, ASSIGN, ASSIGN_CAPABILITIES, CAPABILITIES, PI_UNITY_STOP, PROGRESS, QUESTION, RESULT, ROSTER, SHA,
    STOP_CHECKPOINTED, STOPPED_CHECKPOINTED, TIMEOUT_CHECKPOINTED,
    VERSION, correlation, parse_capabilities, valid_assignment, valid_progress, valid_questions,
    valid_safe_link, valid_stop, valid_stopped_result,
)


WORKER_FAILURE_REASONS = frozenset({"timeout", "provider", "aborted", "unknown"})


class PiWorkerUnavailable(RuntimeError):
    """No assignment was sent."""


class PiWorkerUncertain(RuntimeError):
    """Do not retry without reconciling the worker journal and Git refs."""


class PiWorkerStaleTerminal(Exception):
    """The durable callback rejected this terminal as stale.

    The slot stays reserved and no ACK is sent. Callers must not rewrite the
    attempt from the rejected message.
    """


# Results of PiWorkerTransport.stop. A missed socket or failed send is a value, not an exception.
STOP_SENT = "sent"
STOP_ALREADY_COMPLETED = "already_completed"
STOP_UNCERTAIN = "uncertain"

# Durable-callback verdicts. Only ``DURABLE_STALE`` withholds ACK and slot release.
# A missing return (``None``) still means the outcome was accepted, so existing
# callbacks keep the ACK they have today.
DURABLE_SAVED = "saved"
DURABLE_STALE = "stale"


@dataclass
class Pending:
    socket: Any
    ids: dict[str, Any]
    result: asyncio.Future[dict[str, Any] | None]
    terminal: asyncio.Event
    abandoned: bool = False
    message: dict[str, Any] | None = None
    durable: Any = None
    release_armed: bool = False
    accept: frozenset[str] = frozenset()
    assigned: bool = False
    owner: Any = None
    stop_state: str | None = None
    assign_done: asyncio.Event = field(default_factory=asyncio.Event)
    stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def valid_subagent(agent):
    if not isinstance(agent, dict) or not isinstance(agent.get("id"), str) or not isinstance(agent.get("type"), str):
        return False
    if agent.get("parent_id") is not None and not isinstance(agent["parent_id"], str):
        return False
    usage = agent.get("usage")
    if usage is not None:
        if not isinstance(usage, dict):
            return False
        for key in ("input", "output", "cache_read", "cache_write", "total_tokens"):
            value = usage.get(key)
            if type(value) is not int or value < 0:
                return False
        source = usage.get("source")
        if source is not None and source not in ("messages", "terminal"):
            return False
    return True


def valid_root(agent):
    if agent is None:
        return True
    if not isinstance(agent, dict):
        return False
    status = agent.get("status")
    if status is not None and status not in ("running", "completed", "failed"):
        return False
    for key in ("model", "thinking", "requested_thinking"):
        value = agent.get(key)
        if value is not None and not isinstance(value, str):
            return False
    for key in ("started_at", "completed_at"):
        value = agent.get(key)
        if value is not None and (type(value) is not int or value < 0):
            return False
    usage = agent.get("usage")
    if usage is not None:
        if not isinstance(usage, dict):
            return False
        for key in ("input", "output", "cache_read", "cache_write", "total_tokens"):
            value = usage.get(key)
            if type(value) is not int or value < 0:
                return False
        source = usage.get("source")
        if source is not None and source not in ("messages", "terminal"):
            return False
    return True


class PiWorkerTransport:
    def __init__(self):
        self.socket = None
        self.guarded = False
        self.capabilities: frozenset[str] = frozenset()
        self.pending: Pending | None = None
        self.active_agents: dict[str, list[dict]] = {}
        self.subagents: dict[str, list[dict]] = {}
        self.roots: dict[str, dict] = {}
        self.progress: dict[str, dict] = {}
        self.dispatched: set[str] = set()
        self._settled: dict[str, Any] | None = None

    def attach(self, socket, *, guarded: bool = False, capabilities=None) -> bool:
        if self.socket is not None or self.pending is not None:
            return False
        parsed = parse_capabilities(capabilities)
        if parsed is None:
            return False
        self.socket = socket
        self.guarded = guarded
        self.capabilities = parsed
        return True

    def detach(self, socket) -> None:
        if socket is self.socket:
            self.socket = None
            self.guarded = False
            self.capabilities = frozenset()
        pending = self.pending
        if pending and pending.socket is socket:
            self.active_agents.pop(pending.ids["run_id"], None)
            self.progress.pop(pending.ids["run_id"], None)
            # A disconnect does not prove the Worker stopped. Mark the attempt
            # abandoned so active() is false. If no terminal arrived, also drop
            # the slot: otherwise attach() and _dispatch_ready stay false forever
            # and a later retry silently stalls. A terminal that already arrived
            # stays reserved until it is durable or the operator releases it.
            self._mark_abandoned(pending)
            if pending.message is None:
                pending.terminal.set()  # Wake the waiter now, not after the timeout.
                self._release(pending)

    def receive(self, socket, message) -> None:
        pending = self.pending
        if not pending or socket is not pending.socket or socket is not self.socket or pending.result.done():
            return
        if pending.message is not None:
            return
        if not isinstance(message, dict) or any(
            type(message.get(key)) is not type(value) or message[key] != value for key, value in pending.ids.items()
        ):
            return
        kind = message.get("type")
        if kind == ROSTER and not pending.abandoned:
            agents = message.get("active_agents")
            if not (isinstance(agents, list) and all(
                isinstance(agent, dict) and isinstance(agent.get("id"), str)
                and isinstance(agent.get("type"), str)
                and (agent.get("parent_id") is None or isinstance(agent["parent_id"], str)) for agent in agents
            )):
                return
            subagents = message.get("subagents")
            if subagents is not None and not (isinstance(subagents, list) and all(valid_subagent(agent) for agent in subagents)):
                return
            root = message.get("root")
            if not valid_root(root):
                return
            run_id = pending.ids["run_id"]
            self.active_agents[run_id] = agents
            if subagents is not None:
                self.subagents[run_id] = subagents
            if root is not None:
                self.roots[run_id] = root
        elif kind == PROGRESS and not pending.abandoned:
            if "progress" not in self.capabilities:
                return
            phase = message.get("phase")
            text = message.get("message")
            if not valid_progress(phase, text):
                return
            run_id = pending.ids["run_id"]
            self.progress[run_id] = {"phase": phase, **({"message": text} if text is not None else {})}
        elif kind == QUESTION:
            if "question" not in self.capabilities:
                return
            questions = message.get("questions")
            if not valid_questions(questions):
                return
            link = message.get("link")
            if link is not None and not valid_safe_link(link):
                return
            run_id = pending.ids["run_id"]
            self.active_agents.pop(run_id, None)
            self.progress.pop(run_id, None)
            result = {"type": QUESTION, "status": "question",
                      "questions": [question.strip() for question in questions]}
            if link is not None:
                result["link"] = link
            self._settle_terminal(pending, result)
        elif kind == RESULT:
            status = message.get("status")
            if status == STOPPED_CHECKPOINTED:
                # Accept only a Stop this attempt negotiated and actually requested,
                # and only the strict correlation+type+status shape. A list or other
                # non-string ``reason`` must be ignored here, before any membership
                # test that would hash it.
                if STOP_CHECKPOINTED not in pending.accept or pending.stop_state is None:
                    return
                if not valid_stopped_result(message):
                    return
            else:
                reason = message.get("reason")
                if reason is not None and type(reason) is not str:
                    return
                # An ordinary failure with an unfamiliar reason is still a failure.
                # Normalize it; do not drop the terminal. Checkpoint statuses keep
                # the strict reason check below.
                if status == "failed" and isinstance(reason, str) and reason not in WORKER_FAILURE_REASONS:
                    message = {**message, "reason": "unknown"}
                elif reason is not None and reason not in WORKER_FAILURE_REASONS:
                    return
                if status == "completed":
                    if not isinstance(message.get("sha"), str) or not SHA.fullmatch(message["sha"]):
                        return
                    if not all(isinstance(message.get(key), str) for key in ("summary", "unity")):
                        return
                elif status == TIMEOUT_CHECKPOINTED:
                    # A confirmed, resumable timeout is a distinct result from the
                    # ordinary ``reason="timeout"`` failure and requires the Worker
                    # to advertise the matching capability.
                    if TIMEOUT_CHECKPOINTED not in self.capabilities:
                        return
                    if not isinstance(message.get("error"), str):
                        return
                elif status not in ("failed", "uncertain") or not isinstance(message.get("error"), str):
                    return
            run_id = pending.ids["run_id"]
            self.active_agents.pop(run_id, None)
            self.progress.pop(run_id, None)
            self._settle_terminal(pending, message)

    def _mark_abandoned(self, pending: Pending) -> None:
        pending.abandoned = True
        if not pending.release_armed:
            pending.release_armed = True
            pending.result.add_done_callback(lambda _: self._release(pending))

    def active(self, run_id: str) -> bool:
        pending = self.pending
        return pending is not None and pending.ids["run_id"] == run_id and not pending.abandoned

    def _settled_attempt(self, run_id: str, request_id: str) -> bool:
        settled = self._settled
        if not settled or settled.get("run_id") not in self.dispatched:
            self._settled = None
            return False
        return settled.get("run_id") == run_id and settled.get("request_id") == request_id

    async def stop(self, run_id: str, request_id: str) -> str:
        """Send at most one PI_UNITY_STOP for the current attempt.

        The frame goes out only on that attempt's socket, after its ASSIGN send
        has returned, and only when that attempt's accept negotiated
        ``stop_checkpointed``. A repeat call does not send a second frame. An
        already accepted terminal is not stopped again. A missing capability,
        disconnect, or unconfirmed send returns ``uncertain`` and leaves the
        slot reserved. Call this from another task: awaiting it inside ``run``
        or ``reserve`` cannot be ordered after ASSIGN and returns ``uncertain``.
        """
        pending = self.pending
        if (pending is None or pending.ids.get("run_id") != run_id
                or pending.ids.get("request_id") != request_id):
            return STOP_ALREADY_COMPLETED if self._settled_attempt(run_id, request_id) else STOP_UNCERTAIN
        if pending.message is not None:
            return STOP_ALREADY_COMPLETED
        if not pending.assign_done.is_set():
            # reserve()/run() must not await stop() on this task: ASSIGN cannot
            # finish while this task is blocked, so fail closed instead.
            if asyncio.current_task() is pending.owner:
                return STOP_UNCERTAIN
            await pending.assign_done.wait()
        if self.pending is not pending:
            return STOP_ALREADY_COMPLETED if self._settled_attempt(run_id, request_id) else STOP_UNCERTAIN
        async with pending.stop_lock:
            if pending.message is not None:
                return STOP_ALREADY_COMPLETED
            if pending.stop_state is not None:
                return pending.stop_state
            if (not pending.assigned or pending.socket is not self.socket or self.socket is None
                    or pending.ids.get("run_id") != run_id or pending.ids.get("request_id") != request_id
                    or STOP_CHECKPOINTED not in pending.accept):
                return STOP_UNCERTAIN
            frame = {**pending.ids, "type": PI_UNITY_STOP}
            if not valid_stop(frame):
                return STOP_UNCERTAIN
            # Claim the single frame before the await. A cancel or a raised send
            # is unconfirmed, so a later call must not put a second frame out.
            pending.stop_state = STOP_UNCERTAIN
            try:
                await pending.socket.send_json(frame)
            except asyncio.CancelledError:
                # The HTTP task may be cancelled mid-send. Leave the claim as
                # unconfirmed and let the caller mark the row and re-raise.
                raise
            except Exception:
                return STOP_UNCERTAIN
            pending.stop_state = STOP_SENT
            return STOP_SENT

    def release(self, run_id: str) -> bool:
        pending = self.pending
        if pending and pending.ids["run_id"] == run_id and pending.abandoned:
            self._release(pending)
            return True
        return False

    def release_settled(self, run_id: str) -> bool:
        """Drop a same-run slot only after its result future has settled.

        ``abandoned`` does not prove the worker stopped, and a terminal message
        is not durable until ``result`` is done. Another run's slot is never touched.
        """
        pending = self.pending
        if pending is None or pending.ids.get("run_id") != run_id or not pending.result.done():
            return False
        self._release(pending)
        return True

    def _settle_terminal(self, pending: Pending, message: dict[str, Any]) -> None:
        pending.message = message
        self._settled = pending.ids
        pending.terminal.set()
        if pending.abandoned:
            if pending.durable is not None:
                asyncio.create_task(self._settle_abandoned(pending))
            elif not pending.result.done():
                pending.result.set_result(message)

    async def _settle_abandoned(self, pending: Pending) -> None:
        try:
            outcome = await pending.durable(pending.message, pending.ids)
        except Exception:
            # The terminal message is not durably stored; keep the slot reserved
            # until the operator reconciles or the socket disconnects.
            return
        if outcome is DURABLE_STALE:
            # A superseded terminal must not ACK or free the slot.
            return
        try:
            await pending.socket.send_json({**pending.ids, "type": ACK})
        except Exception:
            pass
        if not pending.result.done():
            pending.result.set_result(pending.message)

    async def run(self, *, run_id: str, task_id: int, branch_name: str, approved_plan: str,
                  review_notes: str = "", guard: dict | None = None, timeout: float = 1800,
                  prior_run: str | None = None, prior_request_id: str | None = None,
                  durable=None, reserve=None) -> dict[str, Any]:
        request = dict(type=ASSIGN, version=VERSION, run_id=run_id, request_id=uuid4().hex,
                       task_id=task_id, branch_name=branch_name, approved_plan=approved_plan, review_notes=review_notes)
        if guard is not None:
            request["guard"] = guard
        if prior_run is not None:
            if prior_run != run_id:
                raise ValueError("Pi Unity resume must reuse the prior run_id")
            request["prior_run"] = prior_run
            request["prior_request_id"] = prior_request_id
        accept = sorted(self.capabilities & ASSIGN_CAPABILITIES)
        if accept:
            request["accept"] = accept
        if not valid_assignment(request) or timeout <= 0:
            raise ValueError("Invalid Pi Unity assignment")
        if prior_run is None and run_id in self.dispatched:
            raise PiWorkerUncertain(f"Run {run_id} was already dispatched; reconcile before starting another run")
        if prior_run is not None and run_id not in self.dispatched and reserve is None:
            raise PiWorkerUncertain(f"Run {run_id} was never dispatched; cannot resume it")
        if self.socket is None or self.pending is not None or (guard is not None and not self.guarded):
            raise PiWorkerUnavailable("No idle Pi Unity Worker")
        socket = self.socket
        pending = Pending(socket, correlation(request), asyncio.get_running_loop().create_future(),
                          asyncio.Event(), accept=frozenset(request.get("accept") or ()))
        pending.owner = asyncio.current_task()
        pending.durable = durable
        self.pending = pending
        if reserve is not None:
            try:
                await reserve(request)
            except Exception:
                self.pending = None
                pending.assign_done.set()
                raise
        self.dispatched.add(run_id)
        try:
            async with asyncio.timeout(timeout):
                await socket.send_json(request)
                pending.assigned = True
                pending.assign_done.set()
                await pending.terminal.wait()
                if pending.message is None:
                    raise PiWorkerUncertain(f"Reconcile run {run_id}, request {request['request_id']}")
                message = pending.message
                if durable is not None:
                    # ``None`` (no explicit verdict) is accepted. Only a stale
                    # verdict withholds ACK and leaves the slot reserved.
                    if await durable(message, pending.ids) is DURABLE_STALE:
                        raise PiWorkerStaleTerminal(
                            f"Stale terminal for run {run_id}, request {request['request_id']}")
                    try:
                        await socket.send_json({**pending.ids, "type": ACK})
                    except (OSError, RuntimeError):
                        pass
                pending.result.set_result(message)
                return message
        except (TimeoutError, OSError, RuntimeError) as exc:
            raise PiWorkerUncertain(f"Reconcile run {run_id}, request {request['request_id']}") from exc
        finally:
            pending.assign_done.set()
            self.active_agents.pop(run_id, None)
            if pending.result.done():
                self.pending = None
            else:
                self._mark_abandoned(pending)
                if pending.message is None:
                    # Timeout or cancel with no terminal must not pin the slot
                    # while the socket is still up; that blocks every other task.
                    # A terminal that was not durably stored keeps the slot.
                    self._release(pending)

    def _release(self, pending: Pending) -> None:
        if self.pending is pending:
            self.pending = None


pi_worker_transport = PiWorkerTransport()
