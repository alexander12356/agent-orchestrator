import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

if sys.platform != "win32":
    pytest.skip("Windows Job Object containment is Windows-only", allow_module_level=True)

from pi_adapter import win32_job  # noqa: E402

spec = importlib.util.spec_from_file_location("unity_worker", Path(__file__).with_name("unity_worker.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def make_worker(tmp_path):
    return module.UnityWorker(SimpleNamespace(
        server="ws://example/ws/worker", token="fake", repo=str(tmp_path),
        worktrees=str(tmp_path / "worktrees"), unity="fake-unity",
        pi_config=module.PiConfig(),
    ))


def write_journal(worker, run_id, request_id, *, proof=None):
    directory = worker.worktrees / ".pi-runs"
    directory.mkdir(parents=True, exist_ok=True)
    checkpoint = {
        "phase": "pi_timeout", "task_id": 1, "run_id": run_id, "request_id": request_id,
        "branch_name": "Agent-Orchestrator/task-1", "repo": "owner/unity",
        "ref": "refs/heads/Agent-Orchestrator/task-1", "base": "a" * 40, "head": "a" * 40,
        "worktree": str(worker.worktrees / "pi-task-1"), "prior_run": None,
        "lease": {"branch_exists": True, "base": "a" * 40}, "fingerprint": {"marker": "fp"},
    }
    if proof is not None:
        checkpoint["process_tree"] = proof
    data = {
        "version": 1, "run_id": run_id, "request_id": request_id, "task_id": 1,
        "branch_name": "Agent-Orchestrator/task-1", "status": "pi_timeout",
        "checkpoint": checkpoint,
        "guard": {"repo": "owner/unity", "base": "a" * 40, "branch_exists": True},
    }
    (directory / f"{run_id}.json").write_text(json.dumps(data), encoding="utf-8")
    return checkpoint


def test_gate_terminates_live_job_and_returns_exact_proof(tmp_path):
    async def scenario():
        worker = make_worker(tmp_path)
        run_id, request_id = uuid4().hex, uuid4().hex
        job = win32_job.PiJob.create(f"orchestrator-pi-{uuid4().hex}")
        worker._pi_containment[(run_id, request_id)] = job
        child = thread = 0
        try:
            child, thread = win32_job.create_process_in_job(
                [sys.executable, "-c", "import time; time.sleep(30)"], job=job,
            )
            proof = await worker.confirm_pi_process_tree_stopped(
                Path("unused"), run_id=run_id, request_id=request_id)
            assert proof == {"job_name": job.name, "run_id": run_id,
                             "request_id": request_id, "verified": "zero-active-processes"}
            assert job.active_processes() == 0
        finally:
            win32_job.close_handle(child)
            win32_job.close_handle(thread)
            job.close()

    asyncio.run(scenario())


def test_gate_persisted_proof_terminates_active_job(tmp_path):
    async def scenario():
        worker = make_worker(tmp_path)
        run_id, request_id = uuid4().hex, uuid4().hex
        job = win32_job.PiJob.create(f"orchestrator-pi-{uuid4().hex}")
        proof = {"job_name": job.name, "run_id": run_id, "request_id": request_id,
                 "verified": "zero-active-processes"}
        write_journal(worker, run_id, request_id, proof=proof)
        child = thread = 0
        try:
            child, thread = win32_job.create_process_in_job(
                [sys.executable, "-c", "import time; time.sleep(30)"], job=job,
            )
            assert await worker.confirm_pi_process_tree_stopped(
                Path("unused"), run_id=run_id, request_id=request_id) == proof
            assert job.active_processes() == 0
        finally:
            win32_job.close_handle(child)
            win32_job.close_handle(thread)
            job.close()

    asyncio.run(scenario())


def test_gate_persisted_proof_accepts_destroyed_job(tmp_path):
    async def scenario():
        worker = make_worker(tmp_path)
        run_id, request_id = uuid4().hex, uuid4().hex
        job = win32_job.PiJob.create(f"orchestrator-pi-{uuid4().hex}")
        proof = {"job_name": job.name, "run_id": run_id, "request_id": request_id,
                 "verified": "zero-active-processes"}
        write_journal(worker, run_id, request_id, proof=proof)
        job.close()
        assert await worker.confirm_pi_process_tree_stopped(
            Path("unused"), run_id=run_id, request_id=request_id) == proof

    asyncio.run(scenario())


def test_gate_fails_closed_without_persisted_proof(tmp_path):
    async def scenario():
        worker = make_worker(tmp_path)
        run_id, request_id = uuid4().hex, uuid4().hex
        write_journal(worker, run_id, request_id, proof=None)
        assert await worker.confirm_pi_process_tree_stopped(
            Path("unused"), run_id=run_id, request_id=request_id) is None

    asyncio.run(scenario())


def test_gate_rejects_proof_for_another_request(tmp_path):
    async def scenario():
        worker = make_worker(tmp_path)
        run_id, request_id = uuid4().hex, uuid4().hex
        proof = {"job_name": "orchestrator-pi-missing", "run_id": run_id,
                 "request_id": uuid4().hex, "verified": "zero-active-processes"}
        write_journal(worker, run_id, request_id, proof=proof)
        assert await worker.confirm_pi_process_tree_stopped(
            Path("unused"), run_id=run_id, request_id=request_id) is None

    asyncio.run(scenario())


def test_assign_pi_timeout_checkpoint_records_exact_process_tree_proof(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from pi_adapter import PiError

    async def scenario():
        worker = make_worker(tmp_path)
        checkout = tmp_path / "checkout"
        base = "a" * 40
        worker.prepare_pi_worktree = AsyncMock(return_value=(checkout, base))
        worker.check_pi_checkout = AsyncMock()
        worker.check_pi_origin = AsyncMock()
        worker.pi_worktree_snapshot = AsyncMock(return_value={"marker": "fp"})
        worker.send = AsyncMock()
        worker.checked = AsyncMock(return_value="")

        async def fake_pi(path, prompt, *, config, on_active_agents, on_subagents=None,
                          on_root_snapshot=None, containment_id=None, **kwargs):
            on_session = kwargs.get("on_session")
            if on_session is not None:
                on_session("11111111-1111-4111-8111-111111111111")
            raise PiError("Pi RPC deadline exceeded", reason="timeout")

        monkeypatch.setattr(module, "run_pi", fake_pi)
        run_id, request_id = uuid4().hex, uuid4().hex
        request = dict(type="PI_UNITY_ASSIGN", version=1, task_id=1, run_id=run_id,
                       request_id=request_id, branch_name="Agent-Orchestrator/task-1",
                       approved_plan="plan", review_notes="", accept=["timeout_checkpointed"],
                       guard=dict(repo="owner/unity", base=base, branch_exists=True))
        await worker.assign_pi(request)
        journal = worker.worktrees / ".pi-runs" / f"{run_id}.json"
        saved = json.loads(journal.read_text(encoding="utf-8"))
        assert saved["status"] == "pi_timeout"
        proof = saved["checkpoint"]["process_tree"]
        assert proof["run_id"] == run_id
        assert proof["request_id"] == request_id
        assert proof["verified"] == "zero-active-processes"
        assert proof["job_name"].startswith("orchestrator-pi-")

    asyncio.run(scenario())
