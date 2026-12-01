import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.main import dispatcher
from app.pi_worker_protocol import ASSIGN, RESULT, ROSTER, SUBPROTOCOL, correlation
from app.pi_worker_transport import PiWorkerTransport, PiWorkerUnavailable, PiWorkerUncertain, pi_worker_transport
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
        task = asyncio.create_task(transport.run(**call))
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
        assert transport.attach(AsyncMock())
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**call)
        socket.send_json.assert_awaited_once()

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


def test_timeout_releases_only_on_terminal_or_disconnect():
    async def scenario():
        transport = PiWorkerTransport()
        socket = AsyncMock()
        assert transport.attach(socket)
        with pytest.raises(PiWorkerUncertain):
            await transport.run(**args(), timeout=0.01)
        with pytest.raises(PiWorkerUnavailable):
            await transport.run(**args())
        ids = correlation(socket.send_json.call_args.args[0])
        transport.receive(socket, {**ids, "type": ROSTER, "active_agents": []})
        assert not transport.active_agents
        transport.receive(socket, {**ids, "type": RESULT, "status": "failed", "error": "Unity failed"})
        await asyncio.sleep(0)
        assert transport.pending is None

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
