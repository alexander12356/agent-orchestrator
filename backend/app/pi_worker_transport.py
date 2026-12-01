"""Server-side callable for the Pi tool; independent of legacy stages."""

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from .pi_worker_protocol import ASSIGN, RESULT, ROSTER, SHA, VERSION, correlation, valid_assignment


class PiWorkerUnavailable(RuntimeError):
    """No assignment was sent."""


class PiWorkerUncertain(RuntimeError):
    """Do not retry without reconciling the worker journal and Git refs."""


@dataclass
class Pending:
    socket: Any
    ids: dict[str, Any]
    result: asyncio.Future[dict[str, Any] | None]
    abandoned: bool = False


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


class PiWorkerTransport:
    def __init__(self):
        self.socket = None
        self.guarded = False
        self.pending: Pending | None = None
        self.active_agents: dict[str, list[dict]] = {}
        self.subagents: dict[str, list[dict]] = {}
        self.dispatched: set[str] = set()

    def attach(self, socket, *, guarded: bool = False) -> bool:
        if self.socket is not None or self.pending is not None:
            return False
        self.socket = socket
        self.guarded = guarded
        return True

    def detach(self, socket) -> None:
        if socket is self.socket:
            self.socket = None
            self.guarded = False
        pending = self.pending
        if pending and pending.socket is socket:
            self.active_agents.pop(pending.ids["run_id"], None)
            if not pending.result.done():
                pending.result.set_result(None)

    def receive(self, socket, message) -> None:
        pending = self.pending
        if not pending or socket is not pending.socket or socket is not self.socket or pending.result.done():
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
            run_id = pending.ids["run_id"]
            self.active_agents[run_id] = agents
            if subagents is not None:
                self.subagents[run_id] = subagents
        elif kind == RESULT:
            status = message.get("status")
            if status == "completed":
                if not isinstance(message.get("sha"), str) or not SHA.fullmatch(message["sha"]):
                    return
                if not all(isinstance(message.get(key), str) for key in ("summary", "unity")):
                    return
            elif status not in ("failed", "uncertain") or not isinstance(message.get("error"), str):
                return
            self.active_agents.pop(pending.ids["run_id"], None)
            pending.result.set_result(message)

    async def run(self, *, run_id: str, task_id: int, branch_name: str, approved_plan: str,
                  review_notes: str = "", guard: dict | None = None, timeout: float = 1800) -> dict[str, Any]:
        request = dict(type=ASSIGN, version=VERSION, run_id=run_id, request_id=uuid4().hex,
                       task_id=task_id, branch_name=branch_name, approved_plan=approved_plan, review_notes=review_notes)
        if guard is not None:
            request["guard"] = guard
        if not valid_assignment(request) or timeout <= 0:
            raise ValueError("Invalid Pi Unity assignment")
        if run_id in self.dispatched:
            raise PiWorkerUncertain(f"Run {run_id} was already dispatched; reconcile before starting another run")
        if self.socket is None or self.pending is not None or (guard is not None and not self.guarded):
            raise PiWorkerUnavailable("No idle Pi Unity Worker")
        socket = self.socket
        pending = self.pending = Pending(socket, correlation(request), asyncio.get_running_loop().create_future())
        self.dispatched.add(run_id)
        try:
            async with asyncio.timeout(timeout):
                await socket.send_json(request)
                result = await asyncio.shield(pending.result)
        except (TimeoutError, OSError, RuntimeError) as exc:
            raise PiWorkerUncertain(f"Reconcile run {run_id}, request {request['request_id']}") from exc
        else:
            if result is None or result["status"] == "uncertain":
                raise PiWorkerUncertain(f"Reconcile run {run_id}, request {request['request_id']}")
            return result
        finally:
            self.active_agents.pop(run_id, None)
            if pending.result.done():
                self.pending = None
            else:
                # Timeout/cancellation doesn't stop the remote job. Keep the slot
                # reserved until terminal response or actual disconnect.
                pending.abandoned = True
                pending.result.add_done_callback(lambda _: self._release(pending))

    def _release(self, pending: Pending) -> None:
        if self.pending is pending:
            self.pending = None


pi_worker_transport = PiWorkerTransport()
