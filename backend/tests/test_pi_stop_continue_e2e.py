"""Contract end-to-end for operator Stop then Continue on a submitted Pi v2 run.

Starlette's TestClient websocket is an in-memory portal, not a TCP listener, so
``UnityWorker.connect_pi`` cannot attach to it in-process. The server half is
the real HTTP control path and the real ``/ws/worker/pi-v1`` socket. Each frame
that socket produces is then handed to the worker's real receiver
(``connect_pi`` → ``PiAttemptStop.request``) or to real ``assign_pi_resume``.
The Pi parent and its child are real processes inside the attempt's containment;
git checkout, fingerprint and origin checks on that worktree are real too.
What is stubbed: the socket bridge itself, ``prepare_pi_worktree`` (no network
fetch), and the resumed ``run_pi`` launch after the session id and worktree
path have been observed.
"""

import asyncio
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import pi_route
from app.pi_worker_protocol import (
    ACK, PI_UNITY_STOP, RESULT, valid_assignment, valid_stop, valid_stopped_result,
)
from app.pi_worker_transport import pi_worker_transport

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from test_pi_route import (  # noqa: E402
    capability_socket, create, harness, next_assignment, phase, pi_row,
)

_WORKER_PATH = _TESTS.parents[1] / "worker" / "unity_worker.py"
_WORKER_SPEC = importlib.util.spec_from_file_location("unity_worker_e2e", _WORKER_PATH)
worker_module = importlib.util.module_from_spec(_WORKER_SPEC)
_WORKER_SPEC.loader.exec_module(worker_module)

from pi_adapter import PiResult  # noqa: E402  (unity_worker put the repo root on sys.path)

SESSION_ID = "11111111-1111-4111-8111-111111111111"
HOLD_PI = r"""
import json, os, subprocess, sys, time
from pathlib import Path

SESSION = "11111111-1111-4111-8111-111111111111"

def emit(record):
    sys.stdout.buffer.write(json.dumps(record).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()

request = json.loads(sys.stdin.buffer.readline())
emit({
    "type": "response", "command": request["type"], "id": request["id"], "success": True,
    "data": {"sessionId": SESSION, "sessionFile": "session.jsonl", "messageCount": 0,
             "model": {"id": "fake/model"}, "thinkingLevel": "off"},
})
Path("local-change.txt").write_text("kept-across-stop\n", encoding="utf-8")
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
Path("pi-tree.json").write_text(json.dumps({"parent": os.getpid(), "child": child.pid}), encoding="utf-8")
time.sleep(120)
"""


def _git(cwd, *args, output=False):
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip() if output else None


def _process_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _kill_pid(pid):
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class _BridgeSocket:
    """In-memory stand-in for the half of connect_pi that TestClient cannot host."""

    subprotocol = worker_module.PI_SUBPROTOCOL

    def __init__(self):
        self.inbox = None
        self.loop = None
        self.sent = []
        self.result = threading.Event()

    def bind(self, loop):
        self.loop = loop
        self.inbox = asyncio.Queue()

    def push(self, message):
        if self.loop is None or self.loop.is_closed():
            return
        payload = None if message is None else json.dumps(message)
        try:
            self.loop.call_soon_threadsafe(self.inbox.put_nowait, payload)
        except RuntimeError:
            return

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if message.get("type") == RESULT:
            self.result.set()


def _linked_worktree(tmp_path, task):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "pi-e2e@example.com")
    _git(repo, "config", "user.name", "Pi e2e")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base")
    _git(repo, "remote", "add", "origin", "https://github.com/Owner/Unity.git")
    sha = _git(repo, "rev-parse", "HEAD", output=True)
    worktree = (tmp_path / "worktrees" / f"pi-task-{task['id']}").resolve()
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", task["branch_name"], str(worktree), sha)
    assert (worktree / ".git").is_file()
    return repo, worktree, sha


def test_v2_stop_continue_end_to_end(client, harness, monkeypatch, tmp_path):
    task = create(client)
    repo, worktree, sha = _linked_worktree(tmp_path, task)
    script = tmp_path / "hold_pi.py"
    script.write_text(HOLD_PI, encoding="utf-8")
    worker = worker_module.UnityWorker(SimpleNamespace(
        server="ws://e2e.invalid/ws/worker", token="fake", repo=repo,
        worktrees=tmp_path / "worktrees", unity="fake-unity",
        pi_config=worker_module.PiConfig(
            command=(sys.executable, str(script)),
            aliases={"custom": "fake/model"}, default_alias="custom",
            timeout=30, shutdown_timeout=1, subagent_status=False,
        ),
    ))
    prepare_calls = []

    async def prepare(message):
        prepare_calls.append(message["task_id"])
        assert message["branch_name"] == task["branch_name"]
        return worktree, sha

    worker.prepare_pi_worktree = prepare
    resume_seen = []
    real_run_pi = worker_module.run_pi

    async def tracking_run_pi(path, prompt, **kwargs):
        if kwargs.get("session_id"):
            resume_seen.append({"path": Path(path), "session_id": kwargs["session_id"], "prompt": prompt})
            return PiResult("started", "implemented", "stop", None, ())
        return await real_run_pi(path, prompt, **kwargs)

    monkeypatch.setattr(worker_module, "run_pi", tracking_run_pi)
    bridge = _BridgeSocket()
    errors = []

    def connect(url, *, additional_headers, subprotocols, ping_interval):
        assert subprotocols == [worker_module.PI_SUBPROTOCOL]
        return bridge

    monkeypatch.setattr(worker_module.websockets, "connect", connect)

    def run_worker():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        bridge.bind(loop)
        try:
            loop.run_until_complete(worker.connect_pi())
        except Exception as exc:  # surfaced if the receiver dies before the assertions
            errors.append(exc)
        finally:
            loop.close()

    thread = threading.Thread(target=run_worker, name="pi-stop-e2e-worker", daemon=True)
    pids = {}
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while bridge.loop is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bridge.loop is not None, errors

        phase(client, task, "dispatch")
        with capability_socket(client, "stop_checkpointed,timeout_checkpointed") as server_ws:
            client.portal.call(pi_route.pi_workflow.schedule)
            assignment = next_assignment(server_ws)
            assert assignment["task_id"] == task["id"]
            assert valid_assignment(assignment)
            assert "stop_checkpointed" in assignment["accept"]
            submitted = phase(client, task, "submitted")
            assert submitted["pi"]["controls"]["stop"]["enabled"] is True

            bridge.push(assignment)
            ready = time.monotonic() + 20
            journal_path = worker.worktrees / ".pi-runs" / f"{assignment['run_id']}.json"
            while time.monotonic() < ready:
                tree = worktree / "pi-tree.json"
                if tree.is_file() and journal_path.is_file():
                    pids = json.loads(tree.read_text(encoding="utf-8"))
                    journal = json.loads(journal_path.read_text(encoding="utf-8"))
                    if (journal.get("pi_session") == SESSION_ID
                            and _process_alive(pids.get("parent")) and _process_alive(pids.get("child"))):
                        break
                if errors:
                    pytest.fail(f"worker receiver failed before Pi was up: {errors}")
                time.sleep(0.05)
            else:
                pytest.fail(f"Pi parent/child did not start; sent={bridge.sent} errors={errors}")
            assert (worktree / "local-change.txt").read_text(encoding="utf-8") == "kept-across-stop\n"

            pending = pi_worker_transport.pending
            frames = []
            original = pending.socket.send_json

            async def capture(message):
                frames.append(message)
                return await original(message)

            pending.socket.send_json = capture
            stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                                  json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
            assert stopped.status_code == 200, stopped.text
            assert stopped.json() == {"action": "stop", "status": "stop_requested"}
            stop_frame = server_ws.receive_json()
            assert stop_frame["type"] == PI_UNITY_STOP
            assert valid_stop(stop_frame)
            assert stop_frame["run_id"] == assignment["run_id"]
            assert stop_frame["request_id"] == assignment["request_id"]
            assert [frame for frame in frames if frame.get("type") == PI_UNITY_STOP] == [stop_frame]

            bridge.push(stop_frame)
            assert bridge.result.wait(20), f"worker did not emit RESULT; sent={bridge.sent} errors={errors}"
            results = [message for message in bridge.sent if message.get("type") == RESULT]
            assert results == [{
                "type": RESULT, "version": 1, "run_id": assignment["run_id"],
                "request_id": assignment["request_id"], "task_id": task["id"],
                "status": "stopped_checkpointed",
            }]
            assert valid_stopped_result(results[0])
            assert worker._pi_attempt_stop is not None and worker._pi_attempt_stop.requested
            deadline = time.monotonic() + 5
            while (_process_alive(pids["parent"]) or _process_alive(pids["child"])) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not _process_alive(pids["parent"])
            assert not _process_alive(pids["child"])
            saved = json.loads(journal_path.read_text(encoding="utf-8"))
            assert saved["status"] == "pi_stopped"
            assert saved["pi_session"] == SESSION_ID
            assert saved["checkpoint"]["worktree"] == str(worktree)
            assert saved["checkpoint"]["process_tree"]["verified"] == "zero-active-processes"
            assert saved["checkpoint"]["process_tree"]["run_id"] == assignment["run_id"]
            assert saved["checkpoint"]["process_tree"]["request_id"] == assignment["request_id"]
            assert (worktree / "local-change.txt").read_text(encoding="utf-8") == "kept-across-stop\n"

            server_ws.send_json(results[0])
            assert server_ws.receive_json()["type"] == ACK
            deadline = time.monotonic() + 2
            while pi_worker_transport.pending is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert pi_worker_transport.pending is None
            held = phase(client, task, "stopped")
            phase_name, row = pi_row(task["id"])
            assert phase_name == "stopped"
            assert row["held_from"] == "submitted_stopped"
            assert row["worker_checkpoint_kind"] == "stop"
            assert held["pi"]["controls"]["continue"]["enabled"] is True
            assert held["pi"]["controls"]["continue"]["kind"] == "worker_stop_resume"
            assert held["pi"]["controls"]["cleanup"]["enabled"] is False
            assert "защищён" in held["pi"]["controls"]["cleanup"]["reason"]

            continued = client.post(f"/api/tasks/{task['id']}/pi/control",
                                    json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
            assert continued.status_code == 202, continued.text
            assert continued.json() == {"action": "continue", "status": "resumed"}
            resume = next_assignment(server_ws)
            assert valid_assignment(resume)
            assert resume["run_id"] == assignment["run_id"]
            assert resume["prior_run"] == assignment["run_id"]
            assert resume["prior_request_id"] == assignment["request_id"]
            assert resume["request_id"] != assignment["request_id"]
            assert "stop_checkpointed" in resume["accept"]
            assert "timeout_checkpointed" in resume["accept"]

            future = asyncio.run_coroutine_threadsafe(worker.assign_pi_resume(resume), bridge.loop)
            future.result(30)
            assert resume_seen == [{
                "path": worktree, "session_id": SESSION_ID, "prompt": resume_seen[0]["prompt"],
            }]
            assert "stopped by the operator" in resume_seen[0]["prompt"]
            assert prepare_calls == [task["id"]]
            consumed = json.loads(journal_path.read_text(encoding="utf-8"))
            assert consumed.get("resume_request_id") == resume["request_id"]
            assert (worktree / "local-change.txt").read_text(encoding="utf-8") == "kept-across-stop\n"

            again = dict(resume, request_id="ab" * 16)
            second = asyncio.run_coroutine_threadsafe(worker.assign_pi_resume(again), bridge.loop)
            second.result(30)
            assert len(resume_seen) == 1
            assert prepare_calls == [task["id"]]
    finally:
        bridge.push(None)
        thread.join(timeout=5)
        _kill_pid(pids.get("parent"))
        _kill_pid(pids.get("child"))
