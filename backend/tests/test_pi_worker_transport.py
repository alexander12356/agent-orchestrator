import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from app import pi_route
from app.config import settings
from app.main import dispatcher
from app.pi_worker_protocol import (
    ACK, ASSIGN, PI_UNITY_STOP, PROGRESS, QUESTION, RESULT, ROSTER, STOP_CHECKPOINTED, STOPPED_CHECKPOINTED,
    SUBPROTOCOL, TIMEOUT_CHECKPOINTED, correlation, valid_stop, valid_stopped_result,
)
from app.pi_worker_transport import (
    DURABLE_STALE, STOP_ALREADY_COMPLETED, STOP_SENT, STOP_UNCERTAIN, PiWorkerStaleTerminal, PiWorkerTransport,
    PiWorkerUnavailable, PiWorkerUncertain, pi_worker_transport,
)
from app.worker_hub import hub


def args():
    return dict(run_id=uuid4().hex, task_id=31, branch_name="Agent-Orchestrator/task-31",
                approved_plan="approved", review_notes="review")


def test_pi_and_legacy_sockets_are_isolated(client, monkeypatch):
    completed = AsyncMock()
    monkeypatch.setattr(dispatcher, "worker_completed", completed)
    headers = {"Authorization": f"Bearer {settings.worker_token}"}
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/worker/pi-v1", headers=headers):
            pytest.fail("accepted an incompatible worker")
    with client.websocket_connect("/ws/worker", headers=headers) as legacy:
        with pytest.raises(PiWorkerUnavailable):
            client.portal.start_task_soon(lambda: pi_worker_transport.run(**args())).result(2)
        with client.websocket_connect("/ws/worker/pi-v1", headers=headers, subprotocols=[SUBPROTOCOL]) as pi:
            assert pi.accepted_subprotocol == SUBPROTOCOL
            call = args()
            result = client.portal.start_task_soon(lambda: pi_worker_transport.run(**call))
            request = pi.receive_json()
            assert request == {**call, "type": ASSIGN, "version": 1, "request_id": request["request_id"]}
            ids = correlation(request)
            # The Pi socket must never dispatch legacy events, even if sent with matching IDs.
            pi.send_json({**ids, "type": "TASK_COMPLETED"})
            pi.send_json({**ids, "type": RESULT, "request_id": uuid4().hex,
                          "status": "completed", "sha": "b" * 40, "summary": "wrong", "unity": "ok"})
            pi.send_json({**ids, "type": RESULT, "status": "completed", "sha": "a" * 40,
                          "summary": "done", "unity": "ok"})
            assert result.result(2)["sha"] == "a" * 40
            completed.assert_not_awaited()
            assert client.portal.call(hub.send, {"type": "ASSIGN_TASK", "task_id": 31})
            assert legacy.receive_json()["type"] == "ASSIGN_TASK"
            legacy.send_json({"type": "TASK_COMPLETED", "task_id": 31, "run_id": 1})
            legacy.send_json({"type": "HEARTBEAT"})
            assert legacy.receive_json()["type"] == "HEARTBEAT"
            completed.assert_awaited_once_with({"type": "TASK_COMPLETED", "task_id": 31, "run_id": 1})


def test_roster_disconnect_and_no_redispatch():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call, timeout=0.05))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        roster = [{"id": "agent", "type": "worker", "parent_id": None}]
        transport.receive(AsyncMock(), {**ids, "type": ROSTER, "active_agents": roster})
        assert not transport.active_agents
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": roster})
        assert transport.active_agents[call["run_id"]] == roster
        transport.detach(socket)
        with pytest.raises(PiWorkerUncertain):
            await task
        assert not transport.active_agents
        # No terminal arrived, so the slot must not block a later worker.
        assert transport.pending is None
        assert transport.active(call["run_id"]) is False
        assert transport.attach(AsyncMock())
        # The same run_id was already dispatched and must not be replayed.
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)
        socket.send_json.assert_awaited_once()

    asyncio.run(scenario())


def test_disconnect_immediately_fails_run_and_keeps_reserve():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call, timeout=5))
        await asyncio.sleep(0)
        transport.detach(socket)
        with pytest.raises(PiWorkerUncertain):
            await asyncio.wait_for(task, 0.1)
        # The disconnect wakes the waiter without proving the Worker stopped,
        # and clears the slot so a later dispatch is not blocked forever.
        assert transport.pending is None
        assert transport.active(call["run_id"]) is False
        assert transport.release(call["run_id"]) is False

    asyncio.run(scenario())


def test_roster_subagents_are_additive_and_old_worker_keeps_working():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        usage = {"input": 10, "output": 2, "cache_read": 3, "cache_write": 1, "total_tokens": 16, "source": "messages"}
        subagents = [{"id": "child", "type": "worker", "parent_id": None, "status": "running", "usage": usage}]
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": [], "subagents": subagents})
        assert transport.active_agents[call["run_id"]] == []
        assert transport.subagents[call["run_id"]] == subagents
        # An older worker sends only the active roster and must not clear metrics.
        transport.receive(socket, {**ids, "type": ROSTER,
                                   "active_agents": [{"id": "old", "type": "worker"}]})
        assert transport.active_agents[call["run_id"]] == [{"id": "old", "type": "worker"}]
        assert transport.subagents[call["run_id"]] == subagents
        # A malformed subagent list must not partially update the projection.
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": [],
                                   "subagents": [{"id": 1, "type": "worker"}]})
        assert transport.subagents[call["run_id"]] == subagents
        transport.receive(socket, {**ids, "type": RESULT, "status": "completed", "sha": "a" * 40,
                                   "summary": "done", "unity": "ok"})
        await task
        # Terminal clears the live roster but retains metrics for the backend projection.
        assert call["run_id"] not in transport.active_agents
        assert transport.subagents[call["run_id"]] == subagents

    asyncio.run(scenario())


def test_roster_root_is_optional_validated_and_old_worker_keeps_working():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        root = {"status": "completed", "model": "fake/model", "thinking": "low",
                "usage": {"input": 30, "output": 5, "cache_read": 4, "cache_write": 3,
                          "total_tokens": 42, "source": "terminal"}}
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": [], "subagents": [], "root": root})
        assert transport.roots[call["run_id"]] == root
        # An older worker omits root and must not clear the stored root.
        transport.receive(socket, {**ids, "type": ROSTER,
                                   "active_agents": [{"id": "old", "type": "worker"}]})
        assert transport.roots[call["run_id"]] == root
        # A malformed root must not partially update the projection.
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": [],
                                   "root": {"status": "bogus"}})
        assert transport.roots[call["run_id"]] == root
        transport.receive(socket, {**ids, "type": RESULT, "status": "completed", "sha": "a" * 40,
                                   "summary": "done", "unity": "ok"})
        await task
        assert call["run_id"] not in transport.active_agents
        assert transport.roots[call["run_id"]] == root

    asyncio.run(scenario())


def test_timeout_checkpointed_requires_capability_and_settles():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        # No capability: the distinct timeout-checkpointed result is ignored.
        transport.receive(socket, {**ids, "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                                   "error": "timed out", "reason": "timeout"})
        assert not task.done() and transport.pending is not None
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "timed out"})
        await task

        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="timeout_checkpointed")
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                                   "error": "Pi Unity phase timed out with a durable checkpoint",
                                   "reason": "timeout"})
        result = await task
        assert result["status"] == TIMEOUT_CHECKPOINTED
        assert result["reason"] == "timeout"
        assert transport.pending is None
        # The settled run ID must never be re-dispatched automatically.
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)

    asyncio.run(scenario())


def test_result_reason_is_validated_and_old_worker_keeps_working():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        # An unfamiliar string reason is an ordinary failure, normalized to unknown.
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed",
                                   "error": "Unity failed", "reason": "duration"})
        result = await task
        assert result["status"] == "failed" and result["reason"] == "unknown"
        # A non-string reason is still rejected; an omitted reason is accepted.
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[-1])
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed",
                                   "error": "Unity failed", "reason": ["duration"]})
        assert not task.done() and transport.pending is not None
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        result = await task
        assert result == {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"}

        # A sanitized reason is passed through on the wire.
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[-1])
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed",
                                   "error": "Unity failed", "reason": "timeout"})
        assert (await task)["reason"] == "timeout"

    asyncio.run(scenario())


def test_timeout_with_socket_connected_frees_the_slot_for_another_dispatch():
    async def scenario():
        socket = AsyncMock()
        assert pi_worker_transport.attach(socket, guarded=True)
        with pytest.raises(PiWorkerUncertain):
            await pi_worker_transport.run(**args(), timeout=0.01)
        assert pi_worker_transport.pending is None
        assert pi_worker_transport.socket is socket
        assert pi_route.pi_workflow._dispatch_ready(99, {}) is True

        transport = PiWorkerTransport()
        held = AsyncMock()
        assert transport.attach(held)

        async def durable(message, ids):
            raise ValueError("storage unavailable")

        task = asyncio.create_task(transport.run(**args(), durable=durable))
        await asyncio.sleep(0)
        ids = correlation(held.send_json.call_args.args[0])
        transport.receive(held, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        with pytest.raises(ValueError):
            await task
        assert transport.pending is not None

    asyncio.run(scenario())


def test_health_reports_legacy_and_guarded_pi_independently(client):
    headers = {"Authorization": f"Bearer {settings.worker_token}"}

    def check(legacy, pi):
        assert client.get("/api/health").json() == {
            "ok": True, "worker_online": legacy, "pi_worker_online": pi,
        }

    check(False, False)
    with client.websocket_connect("/ws/worker/pi-v1", headers=headers, subprotocols=[SUBPROTOCOL]):
        check(False, False)  # Old Pi clients cannot run the guarded route.
    with client.websocket_connect("/ws/worker", headers=headers):
        check(True, False)
        with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL],
                                      headers={**headers, "X-Pi-Worker-Guard": "1"}):
            check(True, True)
        check(True, False)
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL],
                                  headers={**headers, "X-Pi-Worker-Guard": "1"}):
        check(False, True)
    check(False, False)


def test_capability_negotiation_adds_accept_and_fails_closed_on_malformed_header():
    transport = PiWorkerTransport()
    socket = AsyncMock()
    assert transport.attach(socket, capabilities="question,progress")
    assert transport.capabilities == frozenset({"question", "progress"})

    async def scenario():
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        request = socket.send_json.call_args.args[0]
        assert request["accept"] == ["progress", "question"]
        ids = correlation(request)
        transport.receive(socket, {**ids, "type": RESULT, "status": "completed",
                                   "sha": "a" * 40, "summary": "done", "unity": "ok"})
        await task

    asyncio.run(scenario())

    malformed = PiWorkerTransport()
    assert not malformed.attach(AsyncMock(), capabilities="question,")
    assert not malformed.attach(AsyncMock(), capabilities="question,,progress")
    padded = PiWorkerTransport()
    assert padded.attach(AsyncMock(), capabilities=" question ")
    assert padded.capabilities == frozenset({"question"})


def test_question_is_terminal_gated_and_blocks_redispatch():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        link = f"https://github.com/owner/unity/tree/{call['branch_name']}"
        transport.receive(socket, {**ids, "type": QUESTION,
                                   "questions": ["  Which asset?  "], "link": link})
        outcome = await task
        assert outcome["type"] == QUESTION
        assert outcome["status"] == "question"
        assert outcome["questions"] == ["Which asset?"]
        assert outcome["link"] == link
        assert transport.pending is None
        assert call["run_id"] not in transport.active_agents
        # The settled run ID must never be re-dispatched automatically.
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)
        # A duplicate terminal message is ignored after settlement.
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Again?"]})
        assert transport.pending is None

    asyncio.run(scenario())


def test_question_requires_capability_and_validates_safe_fields():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        # No capability: a QUESTION is ignored and must not settle the run.
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Q?"]})
        assert not task.done() and transport.pending is not None
        # Invalid link/path/diff is rejected.
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Q?"],
                                   "link": r"C:\worktrees\task-1"})
        assert not task.done()
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task

    asyncio.run(scenario())

    async def capable_scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Q?"],
                                   "link": r"C:\worktrees\task-1"})
        assert not task.done()
        transport.receive(socket, {**ids, "type": QUESTION, "questions": []})
        assert not task.done()
        transport.receive(socket, {**ids, "type": QUESTION,
                                   "questions": ["x" * 2001]})
        assert not task.done()
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task

    asyncio.run(capable_scenario())


def test_durable_callback_runs_before_ack_and_release():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()
        events = []

        async def durable(message, ids):
            events.append("durable")
            assert transport.pending is not None

        task = asyncio.create_task(transport.run(**call, durable=durable))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Which asset?"]})
        await task
        assert events == ["durable"]
        sent = [call.args[0] for call in socket.send_json.call_args_list]
        assert sent[0]["type"] == ASSIGN
        assert sent[1] == {**ids, "type": ACK}
        assert transport.pending is None

    asyncio.run(scenario())


def test_durable_failure_keeps_slot_reserved_and_never_acks():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()

        async def durable(message, ids):
            raise ValueError("storage unavailable")

        task = asyncio.create_task(transport.run(**call, durable=durable))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Which asset?"]})
        with pytest.raises(ValueError, match="storage unavailable"):
            await task
        assert transport.pending is not None
        sent = [call.args[0] for call in socket.send_json.call_args_list]
        assert [item["type"] for item in sent] == [ASSIGN]
        transport.detach(socket)
        await asyncio.sleep(0)
        # A disconnect alone must not clear a slot whose terminal was not durable.
        assert transport.pending is not None
        assert transport.release(call["run_id"]) is True
        assert transport.pending is None

    asyncio.run(scenario())


def test_resume_requires_prior_run_and_sends_prior_checkpoint():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()
        first = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        first_ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**first_ids, "type": QUESTION, "questions": ["Which asset?"]})
        await first

        # A replay without a validated prior checkpoint must never dispatch again.
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)

        resumed = asyncio.create_task(transport.run(
            **call, prior_run=call["run_id"], prior_request_id=first_ids["request_id"]))
        await asyncio.sleep(0)
        request = socket.send_json.call_args_list[-1].args[0]
        assert request["prior_run"] == call["run_id"]
        assert request["prior_request_id"] == first_ids["request_id"]
        transport.receive(socket, {**correlation(request), "type": RESULT,
                                   "status": "completed", "sha": "a" * 40,
                                   "summary": "done", "unity": "ok"})
        await resumed

    asyncio.run(scenario())


def test_progress_is_validated_stored_and_cleared_on_terminal():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="progress")
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": PROGRESS, "phase": "pi", "message": "working"})
        assert transport.progress[call["run_id"]] == {"phase": "pi", "message": "working"}
        # Invalid phase and overlong message are rejected without clobbering state.
        transport.receive(socket, {**ids, "type": PROGRESS, "phase": "unknown"})
        transport.receive(socket, {**ids, "type": PROGRESS, "phase": "pi", "message": "x" * 2001})
        assert transport.progress[call["run_id"]] == {"phase": "pi", "message": "working"}
        transport.receive(socket, {**ids, "type": RESULT, "status": "completed", "sha": "a" * 40,
                                   "summary": "done", "unity": "ok"})
        await task
        assert call["run_id"] not in transport.progress

    asyncio.run(scenario())


def test_reserve_runs_before_send_and_failure_never_sends():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        seen = []

        async def reserve(request):
            assert socket.send_json.call_count == 0
            seen.append(request)

        task = asyncio.create_task(transport.run(**call, reserve=reserve))
        await asyncio.sleep(0)
        request = socket.send_json.call_args.args[0]
        ids = correlation(request)
        assert seen == [request]
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task

    asyncio.run(scenario())

    async def failure_scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)

        async def reserve(request):
            raise PiWorkerUncertain("already reserved")

        with pytest.raises(PiWorkerUncertain):
            await transport.run(**args(), reserve=reserve)
        socket.send_json.assert_not_awaited()
        assert transport.pending is None

    asyncio.run(failure_scenario())


def test_release_only_clears_abandoned_slot():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call, timeout=0.05))
        await asyncio.sleep(0)
        assert transport.pending is not None
        assert not transport.release(call["run_id"])
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task
        assert transport.pending is None
        assert not transport.release(call["run_id"])

    asyncio.run(scenario())


def test_durable_ack_failure_still_releases_after_terminal():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()
        events = []

        async def durable(message, ids):
            events.append("durable")

        task = asyncio.create_task(transport.run(**call, durable=durable))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])

        async def send_json(message):
            if message.get("type") == ACK:
                raise OSError("disconnected")

        socket.send_json.side_effect = send_json
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Which asset?"]})
        result = await task
        assert result["type"] == QUESTION
        assert events == ["durable"]
        assert transport.pending is None
        assert any(call.args[0].get("type") == ACK for call in socket.send_json.call_args_list)

    asyncio.run(scenario())


def test_stopped_checkpointed_requires_attempt_accept_and_full_correlation():
    async def without_accept():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        assert STOP_CHECKPOINTED not in transport.pending.accept
        # The live header is not the attempt contract: gaining it after ASSIGN
        # must not make a stopped terminal settle or release the slot, and must
        # not put a STOP frame on a worker that did not negotiate it.
        transport.capabilities = frozenset({STOP_CHECKPOINTED, TIMEOUT_CHECKPOINTED})
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_UNCERTAIN
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED})
        assert not task.done() and transport.pending is not None
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task
        assert transport.pending is None

        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=TIMEOUT_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_UNCERTAIN
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task

    asyncio.run(without_accept())

    async def foreign_identity():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        assert transport.pending.accept == frozenset({STOP_CHECKPOINTED})
        transport.capabilities = frozenset()
        foreign = (
            {**ids, "run_id": uuid4().hex},
            {**ids, "request_id": uuid4().hex},
            {**ids, "task_id": ids["task_id"] + 1},
            {**ids, "task_id": str(ids["task_id"])},
            {**ids, "version": 2},
        )
        for ids_override in foreign:
            transport.receive(socket, {**ids_override, "type": RESULT, "status": STOPPED_CHECKPOINTED})
            transport.receive(AsyncMock(), {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED})
            assert not task.done() and transport.pending is not None
        # Capability plus correlation is not enough: no Stop was requested yet.
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED})
        assert not task.done() and transport.pending is not None
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_SENT
        # A timeout mark, raw diagnostics or a proof payload is not this terminal.
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED, "reason": "timeout"})
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED, "error": "diag"})
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED, "proof": {"ok": True}})
        assert not task.done() and transport.pending is not None
        terminal = {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED}
        assert valid_stopped_result(terminal)
        transport.receive(socket, terminal)
        result = await task
        assert result["status"] == STOPPED_CHECKPOINTED
        assert transport.pending is None
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)

    asyncio.run(foreign_identity())


def test_stop_sends_one_ordered_frame_and_keeps_the_slot():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assign_started = asyncio.Event()
        release_assign = asyncio.Event()

        async def send_json(message):
            if message.get("type") == ASSIGN:
                assign_started.set()
                await release_assign.wait()
            elif message.get("type") == PI_UNITY_STOP:
                assert release_assign.is_set()

        socket.send_json.side_effect = send_json
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await assign_started.wait()
        request = socket.send_json.call_args.args[0]
        ids = correlation(request)
        stop_task = asyncio.create_task(transport.stop(call["run_id"], ids["request_id"]))
        await asyncio.sleep(0)
        assert not stop_task.done()
        assert socket.send_json.call_count == 1
        assert await transport.stop(uuid4().hex, ids["request_id"]) == STOP_UNCERTAIN
        assert await transport.stop(call["run_id"], uuid4().hex) == STOP_UNCERTAIN
        release_assign.set()
        assert await stop_task == STOP_SENT
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_SENT
        frames = [item.args[0] for item in socket.send_json.call_args_list]
        stops = [frame for frame in frames if frame.get("type") == PI_UNITY_STOP]
        assert frames[0]["type"] == ASSIGN
        assert stops == [{**ids, "type": PI_UNITY_STOP}]
        assert valid_stop(stops[0])
        assert not valid_stop({**stops[0], "task_id": True})
        assert not valid_stop({key: value for key, value in stops[0].items() if key != "request_id"})
        # STOP does not settle the attempt or free the slot; RESULT still does.
        assert transport.pending is not None and not transport.pending.abandoned
        assert not transport.pending.terminal.is_set()
        assert not task.done()
        assert transport.release(call["run_id"]) is False
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED})
        assert (await task)["status"] == STOPPED_CHECKPOINTED
        assert transport.pending is None
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_ALREADY_COMPLETED
        assert [frame for frame in socket.send_json.call_args_list if frame.args[0].get("type") == PI_UNITY_STOP] == [
            socket.send_json.call_args_list[1],
        ]

    asyncio.run(scenario())


def test_stop_is_not_sent_after_terminal_or_when_send_is_unconfirmed():
    async def after_terminal():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_ALREADY_COMPLETED
        await task
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_ALREADY_COMPLETED
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]

    asyncio.run(after_terminal())

    async def send_fails():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])

        async def send_json(message):
            if message.get("type") == PI_UNITY_STOP:
                raise OSError("disconnected")

        socket.send_json.side_effect = send_json
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_UNCERTAIN
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_UNCERTAIN
        assert transport.pending is not None and not task.done()
        assert sum(item.args[0].get("type") == PI_UNITY_STOP for item in socket.send_json.call_args_list) == 1
        # The failed stop does not cancel the RESULT wait or release the slot.
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task
        assert transport.pending is None

    asyncio.run(send_fails())

    async def disconnect():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.detach(socket)
        with pytest.raises(PiWorkerUncertain):
            await task
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_UNCERTAIN
        assert transport.pending is None
        assert transport.active(call["run_id"]) is False
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]
        assert transport.release(call["run_id"]) is False

    asyncio.run(disconnect())

    async def concurrent_and_reentrant():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        started = asyncio.Event()
        release = asyncio.Event()

        async def send_json(message):
            if message.get("type") == PI_UNITY_STOP:
                started.set()
                await release.wait()

        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        socket.send_json.side_effect = send_json
        first = asyncio.create_task(transport.stop(call["run_id"], ids["request_id"]))
        await started.wait()
        second = asyncio.create_task(transport.stop(call["run_id"], ids["request_id"]))
        await asyncio.sleep(0)
        assert not second.done() and transport.pending is not None and not task.done()
        release.set()
        assert await first == STOP_SENT and await second == STOP_SENT
        assert sum(item.args[0].get("type") == PI_UNITY_STOP for item in socket.send_json.call_args_list) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert transport.pending is None

        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        seen = []

        async def reserve(request):
            seen.append(await transport.stop(request["run_id"], request["request_id"]))

        call = args()
        task = asyncio.create_task(transport.run(**call, reserve=reserve))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        assert seen == [STOP_UNCERTAIN]
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await task

    asyncio.run(concurrent_and_reentrant())


def test_stopped_checkpointed_rejects_extra_fields_without_typeerror():
    terminal = {
        "type": RESULT, "version": 1, "run_id": uuid4().hex, "request_id": uuid4().hex,
        "task_id": 31, "status": STOPPED_CHECKPOINTED,
    }
    assert valid_stopped_result(terminal)
    rejected = (
        {**terminal, "reason": None},
        {**terminal, "reason": []},
        {**terminal, "reason": 1},
        {**terminal, "note": "extra"},
        {**terminal, "error": None},
        {key: value for key, value in terminal.items() if key != "status"},
    )
    for message in rejected:
        assert valid_stopped_result(message) is False

    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities=STOP_CHECKPOINTED)
        call = args()
        task = asyncio.create_task(transport.run(**call))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        assert await transport.stop(call["run_id"], ids["request_id"]) == STOP_SENT
        for extra in ({"reason": None}, {"reason": []}, {"reason": {"kind": "stop"}}, {"proof": True}):
            transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED, **extra})
            assert not task.done() and transport.pending is not None
        # A non-string reason on an ordinary failure must not raise either.
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "x", "reason": []})
        assert not task.done() and transport.pending is not None
        transport.receive(socket, {**ids, "type": RESULT, "status": STOPPED_CHECKPOINTED})
        assert (await task)["status"] == STOPPED_CHECKPOINTED
        assert transport.pending is None

    asyncio.run(scenario())


def test_durable_stale_terminal_is_not_acked_or_released():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket, capabilities="question")
        call = args()

        async def durable(message, ids):
            return DURABLE_STALE

        task = asyncio.create_task(transport.run(**call, durable=durable))
        await asyncio.sleep(0)
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": QUESTION, "questions": ["Which asset?"]})
        with pytest.raises(PiWorkerStaleTerminal):
            await task
        assert transport.pending is not None
        assert [item.args[0]["type"] for item in socket.send_json.call_args_list] == [ASSIGN]
        assert transport.release(call["run_id"]) is True
        assert transport.pending is None

    asyncio.run(scenario())
