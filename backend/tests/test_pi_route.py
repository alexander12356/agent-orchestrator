import asyncio
import hashlib
import io
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import anyio

import pytest

import app.dispatcher as dispatcher_module
from app import pi_route
from app.config import settings
from app.database import connect, now
from app.main import dispatcher
from app.pi_worker_protocol import (
    ACK, PI_UNITY_STOP, QUESTION, RESULT, ROSTER, STOPPED_CHECKPOINTED, SUBPROTOCOL, TIMEOUT_CHECKPOINTED, correlation,
)
from app.pi_worker_transport import PiWorkerUnavailable, PiWorkerUncertain, pi_worker_transport

REPO = "https://github.com/Owner/Unity.git"
MAIN, FIRST, SECOND = (letter * 40 for letter in "abc")


@pytest.fixture()
def harness(client, monkeypatch):
    monkeypatch.setattr(settings, "pi_enabled", True)
    monkeypatch.setattr(settings, "pi_command", [sys.executable, str(Path(__file__).with_name("fake_pi_route.py").resolve())])
    monkeypatch.setattr(settings, "pi_model", "fake/model")
    monkeypatch.setattr(settings, "pi_timeout", 8)
    monkeypatch.setattr(settings, "pi_unity_timeout", 1)
    monkeypatch.setattr(settings, "pi_unity_overhead", 1)
    monkeypatch.setattr(settings, "pi_worker_timeout", 4)
    monkeypatch.setattr(dispatcher, "start", AsyncMock())
    monkeypatch.setattr(pi_route, "publish_questions", AsyncMock(return_value=11))
    remote = {"main": MAIN}

    def checkout(url, branch, sha, path):
        assert remote[branch] == sha
        path.mkdir()
        (path / "checkout-marker").write_text(sha)

    def github(argv, **kw):
        method = argv[argv.index("--method") + 1]
        assert "repos/owner/unity/pulls" in argv
        if method == "POST":
            branch = next(arg[5:] for arg in argv if arg.startswith("head="))
            assert "draft=true" in argv
            body = next((arg[5:] for arg in argv if arg.startswith("body=")), "")
            posts.append(dict(draft=True, state="open", html_url="https://github.com/owner/unity/pull/1", body=body,
                head=dict(sha=remote[branch], ref=branch, repo=dict(full_name="Owner/Unity")),
                base=dict(ref="main", repo=dict(full_name="Owner/Unity"))))
            data = posts[-1]
        else:
            data = posts
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    posts = []
    gh = Mock(side_effect=github)
    monkeypatch.setattr(pi_route, "subprocess", SimpleNamespace(run=gh))
    monkeypatch.setattr(pi_route, "remote_head", lambda url, branch: remote.get(branch))
    monkeypatch.setattr(pi_route, "restore_checkout", checkout)
    monkeypatch.setattr(pi_route, "_git", lambda *args: "diff")
    return SimpleNamespace(remote=remote, posts=posts, gh=gh)


def create(client, title="Happy", route_version=pi_route.PI_ROUTE_VERSION):
    with patch.object(pi_route, "PI_ROUTE_VERSION", route_version):
        result = client.post("/api/tasks", json=dict(title=title, execution_mode="pi", repository_url=REPO, external_issue_id="issue-a"))
    assert result.status_code == 201, result.text
    return result.json()


def wait(client, task, predicate):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        client.portal.call(pi_route.pi_workflow.schedule)
        view = client.get(f"/api/tasks/{task['id']}").json()
        if predicate(view):
            return view
        time.sleep(0.03)
    pytest.fail(f"Unexpected final view: {view}")


def phase(client, task, expected):
    return wait(client, task, lambda view: view["pi"]["phase"] == expected)


def socket(client):
    return client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers={
        "Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
    })


def capability_socket(client, capabilities):
    return client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers={
        "Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
        "X-Pi-Worker-Capabilities": capabilities,
    })


def stopped_result(assignment):
    return {**correlation(assignment), "type": RESULT, "status": STOPPED_CHECKPOINTED}


def pi_row(task_id):
    with connect() as conn:
        row = conn.execute("SELECT phase, state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
    return row["phase"], json.loads(row["state"])


def cleanup_socket(client):
    return client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers={
        "Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
        "X-Pi-Worker-Capabilities": "cleanup",
    })


def report(worker, assignment, sha):
    worker.send_json({**correlation(assignment), "type": RESULT, "status": "completed", "sha": sha,
                      "summary": "implemented", "unity": "compiled"})


def report_with_checkpoint(worker, assignment, sha, worktree):
    worker.send_json({**correlation(assignment), "type": RESULT, "status": "completed", "sha": sha,
                      "summary": "implemented", "unity": "compiled",
                      "checkpoint": {"worktree": worktree}})


def next_assignment(worker):
    while True:
        message = worker.receive_json()
        if message.get("type") == "PI_UNITY_ASSIGN":
            return message


def receive_json_if_ready(worker, timeout=0.25):
    """Next websocket JSON frame, or None if the worker stays silent."""
    async def peek():
        with anyio.move_on_after(timeout):
            return await worker._send_rx.receive()
        return None

    message = worker.portal.call(peek)
    if message is None:
        return None
    text = message.get("text")
    return json.loads(text) if text is not None else message


def wait_job(task, timeout=2):
    deadline = time.monotonic() + timeout
    while task["id"] in pi_route.pi_workflow.jobs and time.monotonic() < deadline:
        time.sleep(0.02)
    assert task["id"] not in pi_route.pi_workflow.jobs


def install_telegram(monkeypatch, tmp_path, ok=True):
    credentials = tmp_path / "pi-telegram.json"
    credentials.write_text(json.dumps({"botToken": "1:test", "chatId": 123}), encoding="utf-8")
    monkeypatch.setattr(settings, "telegram_credentials_file", credentials)
    messages = []

    def telegram(request, timeout):
        payload = json.loads(request.data)
        assert payload["chat_id"] == "123"
        if not ok:
            raise OSError("telegram network down")
        messages.append(payload["text"])
        return io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))

    monkeypatch.setattr("app.telegram.urlopen", telegram)
    return messages


def wait_messages(messages, count, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(messages) >= count:
            return
        time.sleep(0.03)
    pytest.fail(f"Expected {count} Telegram message(s), got {len(messages)}: {messages}")


@pytest.mark.parametrize("title", ["Happy", "Revise"])
def test_model_worker_review_and_draft_pr(client, harness, title):
    task = create(client, title, route_version=1)
    task_id, branch = task["id"], task["branch_name"]
    phase(client, task, "dispatch")
    assert client.post(f"/api/tasks/{task_id}/start").status_code == 409
    assert client.post(f"/api/tasks/{task_id}/restart?stage=1").status_code == 409
    dispatcher.start.assert_not_called()
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        request = worker.receive_json()
        assert request["guard"] == dict(repo="owner/unity", base=MAIN, branch_exists=False)
        assert request["approved_plan"] == ("approved plan with validation" if title == "Revise" else "implement feature")
        worker.send_json({**correlation(request), "type": ROSTER,
                          "active_agents": [dict(id="local-1", type="worker")]})
        running = wait(client, task, lambda view: bool(view["pi"]["worker_agents"]))
        assert running["pi"]["server_agents"][0]["id"] == "server-1"
        assert running["pi"]["worker_agents"][0]["id"] == "local-1"
        assert not harness.posts
        harness.remote[branch] = FIRST
        report(worker, request, FIRST)
        expected = FIRST
        if title == "Revise":
            wait(client, task, lambda view: view["pi"]["phase"] == "submitted" and view["pi"]["run_id"] != request["run_id"])
            correction = worker.receive_json()
            assert correction["guard"]["base"] == FIRST and correction["guard"]["branch_exists"]
            assert correction["review_notes"] == "fix scene"
            assert not harness.posts
            harness.remote[branch] = expected = SECOND
            report(worker, correction, expected)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == expected
    assert not done["pi"]["server_agents"] and not done["pi"]["worker_agents"]
    assert done["runs"] == [] and len(harness.posts) == 1
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()[0])
    # Restart after a lost response finds the existing draft and never creates again.
    assert pi_route.draft_pr(state, branch, title) == done["pr_url"]
    assert len(harness.posts) == 1


def test_question_survives_recovery_and_webhook_correlates(client, harness):
    task = create(client, "Question", route_version=1)
    waiting = phase(client, task, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]
    pi_route.publish_questions.assert_awaited_once_with("issue-a", ["Which asset?"])
    client.portal.call(pi_route.pi_workflow.recover)
    token = settings.tracker_webhook_secret

    def answer(issue, reply_to):
        return client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
            "chatId": issue, "text": "Use the cabin.", "properties": {"replyTo": reply_to},
        })).json()

    assert not answer("other-issue", 11)["accepted"]
    assert not answer("issue-a", 10)["accepted"]
    assert answer("issue-a", 11) == {"accepted": True, "task_id": task["id"]}
    assert not answer("issue-a", 11)["accepted"]
    phase(client, task, "dispatch")
    pi_route.publish_questions.assert_awaited_once()


def test_usage_limit_resumes_the_same_pi_session(client, harness):
    task = create(client, "Limit", route_version=1)
    held = phase(client, task, "operator")
    assert held["pi"]["resume_session"] is True
    assert "usage limit" in held["hold_reason"]
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert state["pi_session"]["id"] == "11111111-1111-4111-8111-111111111111"
    assert state["pi_session"]["phase"] == "plan"
    stamp = Path(state["pi_session"]["scratch"]) / "checkout" / "same-session"
    assert stamp.read_text() == "kept"
    assert client.post(f"/api/tasks/{task['id']}/pi/resume", json={}).status_code == 202
    phase(client, task, "dispatch")
    assert not stamp.exists()


def test_disconnect_holds_and_present_remote_head_does_not_retry(client, harness):
    task = create(client, route_version=1)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        worker.send_json({**correlation(assignment), "type": ROSTER,
                          "active_agents": [dict(id="interrupted", type="worker")]})
        wait(client, task, lambda view: bool(view["pi"]["worker_agents"]))
        harness.remote[task["branch_name"]] = FIRST
    held = phase(client, task, "operator")
    assert held["pi"]["run_id"] == assignment["run_id"]
    assert held["pr_url"] is None and not harness.posts
    assert not held["pi"]["worker_agents"] and not held["pi"]["server_agents"]
    assert pi_worker_transport.pending is None
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    resume = f"/api/tasks/{task['id']}/pi/resume"
    assert client.post(resume, json={}).status_code == 409
    assert client.post(resume, json={"run_id": assignment["run_id"], "confirmed_sha": SECOND}).status_code == 409
    assert client.post(resume, json={"run_id": assignment["run_id"], "confirmed_sha": FIRST}).status_code == 202
    assert pi_worker_transport.pending is None
    phase(client, task, "done")
    assert len(harness.posts) == 1


def test_default_is_legacy_and_pi_option_is_pinned(client, harness, monkeypatch):
    monkeypatch.setattr(settings, "pi_enabled", False)
    assert client.post("/api/tasks", json={"title": "No", "execution_mode": "pi", "repository_url": REPO}).status_code == 409
    old = client.post("/api/tasks", json={"title": "Legacy", "repository_url": REPO}).json()
    assert "pi" not in old and old["status"] == "queued"
    dispatcher.start.assert_awaited_once_with(old["id"])
    monkeypatch.setattr(settings, "pi_enabled", True)
    url = f"/api/tasks/{old['id']}"
    assert client.post(f"{url}/pi/start").status_code == 409
    with connect() as conn:
        conn.execute("UPDATE tasks SET status='open' WHERE id=?", (old["id"],))
    assert client.post(f"{url}/pi/start").status_code == 202
    assert client.get(url).json()["execution_mode"] == "pi"
    assert client.post(f"{url}/pi/start").status_code == 409
    assert client.put(url, json={"title": "Mutate"}).status_code == 409
    assert client.delete(url).status_code == 409


def test_stale_worker_sha_does_not_publish_or_retry(client, harness):
    task = create(client, route_version=1)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = SECOND
        report(worker, assignment, FIRST)
        held = phase(client, task, "operator")
    assert held["pi"]["sha"] == FIRST and held["pi"]["approved_sha"] is None
    assert held["pi"]["run_id"] == assignment["run_id"]
    harness.gh.assert_not_called()


def test_restart_never_replays_an_unacknowledged_dispatch(client, harness):
    task = create(client, route_version=1)
    phase(client, task, "dispatch")
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    state["run_id"] = "1" * 32
    pi_route.pi_workflow.save(task["id"], "submitted", state)
    client.portal.call(pi_route.pi_workflow.recover)
    held = phase(client, task, "operator")
    assert held["pi"]["run_id"] == state["run_id"]
    assert not pi_route.pi_workflow.jobs
    harness.gh.assert_not_called()


def test_checkout_rejects_a_fetched_tip_other_than_the_reviewed_commit(tmp_path):
    import subprocess

    def git(*args, cwd=tmp_path):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    repo = tmp_path / "repo"
    git("init", "-b", "main", str(repo))
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "main", cwd=repo)
    git("switch", "-c", "feature", cwd=repo)
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "feature", cwd=repo)
    sha = git("rev-parse", "HEAD", cwd=repo)
    checkout = tmp_path / "checkout"
    pi_route.restore_checkout(str(repo), "feature", sha, checkout)
    assert git("rev-parse", "HEAD", cwd=checkout) == sha
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=checkout) == "HEAD"
    with pytest.raises(ValueError, match="tip"):
        pi_route.restore_checkout(str(repo), "feature", MAIN, tmp_path / "wrong-sha")


def test_route_version_defaults_and_unknown_fail_closed():
    assert pi_route.route_version({}) == 1
    assert pi_route.route_version({"route_version": 1}) == 1
    assert pi_route.route_version({"route_version": 2}) == 2
    for value in (99, "2", None):
        with pytest.raises(ValueError, match="Unsupported Pi route version"):
            pi_route.route_version({"route_version": value})


def test_missing_route_version_uses_old_route(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client, route_version=1)
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            state.pop("route_version", None)
            conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    finally:
        pi_route.pi_workflow.schedule = schedule
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == FIRST
    assert len(harness.posts) == 1
    assert "Reviewed commit" in harness.posts[0]["body"]


def test_pi_view_exposes_route_version_and_published_qa_only(client, harness):
    task = create(client, "Happy")
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    state.update(questions=["Which asset?"], question_id=None,
                 answers=[dict(questions=["Which asset?"], answer="Use the cabin.")])
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
        view = pi_route.pi_workflow.view(conn, task["id"])
    assert view["route_version"] == pi_route.PI_ROUTE_VERSION
    assert view["questions"] is None
    assert view["answers"] is None

    state["question_id"] = 11
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
        view = pi_route.pi_workflow.view(conn, task["id"])
    assert view["questions"] == ["Which asset?"]
    assert view["answers"] == [dict(questions=["Which asset?"], answer="Use the cabin.")]


def test_pi_view_exposes_configured_orchestrator_model(client, harness):
    task = create(client, "Happy")
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["pi_roots"] = {"server:other-run": {
            "status": "completed", "model": "snapshot/model", "source": "server", "run_id": "other-run",
        }}
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
        view = pi_route.pi_workflow.view(conn, task["id"])
    assert view["orchestrator_model"] == settings.pi_model
    assert any(row["model"] == "snapshot/model" for row in view["roots"])
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["orchestrator_model"] == settings.pi_model

    legacy = create(client, "Legacy", route_version=1)
    with connect() as conn:
        legacy_view = pi_route.pi_workflow.view(conn, legacy["id"])
    assert legacy_view["route_version"] == 1
    assert legacy_view["orchestrator_model"] == settings.pi_model
    assert client.get(f"/api/tasks/{legacy['id']}").json()["pi"]["orchestrator_model"] == settings.pi_model


def test_pi_view_defaults_missing_route_version_to_v1(client, harness):
    task = create(client, route_version=1)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state.pop("route_version", None)
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
        view = pi_route.pi_workflow.view(conn, task["id"])
    assert view["route_version"] == 1


def test_pi_subagent_projection_persists_and_views(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    task_id = task["id"]
    workflow = pi_route.pi_workflow
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()[0])
    workflow.record_subagents(state, "server", "server-run-1", [
        {"id": "child-a", "type": "scout", "status": "completed", "model": "fake/model",
         "thinking": "low", "usage": {"input": 5, "output": 1, "cache_read": 0, "cache_write": 0,
                                    "total_tokens": 6, "source": "terminal"}},
    ])
    assert state["pi_subagents"]["server:server-run-1:child-a"]["child_id"] == "child-a"
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task_id))
    with connect() as conn:
        view = workflow.view(conn, task_id)
    assert [row["child_id"] for row in view["subagents"]] == ["child-a"]
    assert view["subagents"][0]["model"] == "fake/model"
    assert view["subagents"][0]["usage"]["source"] == "terminal"


def test_pi_root_projection_persists_and_views_separate_sources(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    task_id = task["id"]
    workflow = pi_route.pi_workflow
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()[0])
    workflow.record_root(state, "server", "server-run-1", {
        "status": "completed", "model": "fake/model", "thinking": "low",
        "usage": {"input": 5, "output": 1, "cache_read": 0, "cache_write": 0,
                   "total_tokens": 6, "source": "terminal"},
    })
    workflow.record_root(state, "worker", "worker-run-1", {
        "status": "failed", "model": "fake/model", "thinking": "high",
        "usage": {"input": 30, "output": 5, "cache_read": 4, "cache_write": 3,
                   "total_tokens": 42, "source": "terminal"},
    })
    assert set(state["pi_roots"]) == {"server:server-run-1", "worker:worker-run-1"}
    # A running snapshot is live-only and must never overwrite persisted history.
    workflow.record_root(state, "worker", "worker-run-1", {"status": "running"})
    assert state["pi_roots"]["worker:worker-run-1"]["status"] == "failed"
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task_id))
    with connect() as conn:
        view = workflow.view(conn, task_id)
    assert {(row["source"], row["run_id"]) for row in view["roots"]} == \
        {("server", "server-run-1"), ("worker", "worker-run-1")}
    assert all(row["usage"]["source"] == "terminal" for row in view["roots"])
    assert view["subagents"] == []  # root is not summed into the child ledger


def test_v2_server_root_is_persisted_from_the_run_lifecycle(client, harness):
    task = create(client)
    view = phase(client, task, "dispatch")
    assert view["pi"]["roots"]
    assert all(row["source"] == "server" for row in view["pi"]["roots"])
    assert all(row["run_id"] for row in view["pi"]["roots"])
    assert view["pi"]["roots"][0]["status"] == "completed"


def test_v2_routine_dispatches_directly_and_publishes_without_review(client, harness, monkeypatch):
    calls = []
    original = pi_route.pi_workflow.model

    async def spy(*args, **kwargs):
        calls.append(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(pi_route.pi_workflow, "model", spy)
    task = create(client)
    phase(client, task, "dispatch")
    assert len(calls) == 1 and "unity" not in calls[0]
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        assert assignment["guard"] == dict(repo="owner/unity", base=MAIN, branch_exists=False)
        assert assignment["review_notes"] == ""
        assert assignment["approved_plan"].startswith("# SDD\nimplement feature spec")
        assert "# Acceptance criteria" in assignment["approved_plan"]
        assert "# Verification" in assignment["approved_plan"]
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == FIRST
    assert len(harness.posts) == 1
    assert "Reviewed" not in harness.posts[0]["body"]
    assert "Implemented commit" in harness.posts[0]["body"]


def test_v2_questions_and_blocker_hold_without_dispatch(client, harness):
    question = create(client, "Question")
    waiting = phase(client, question, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]

    blocked = create(client, "Blocker")
    held = phase(client, blocked, "operator")
    assert held["hold_reason"] == "Blocker from plan"
    harness.gh.assert_not_called()

    invalid = create(client, "Invalid")
    held = phase(client, invalid, "operator")
    assert "Pi stopped at plan" in held["hold_reason"]
    harness.gh.assert_not_called()


def test_v2_question_publishes_telegram_notification_with_link(client, harness, monkeypatch, tmp_path):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client, "Question")
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        conn.execute("UPDATE tasks SET external_issue_url=? WHERE id=?",
                     ("https://yougile.example/issue-a", task["id"]))
    messages = install_telegram(monkeypatch, tmp_path)
    client.portal.call(pi_route.pi_workflow.schedule)
    waiting = phase(client, task, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]
    wait_messages(messages, 1)
    message, = messages
    assert f"задача #{task['id']}" in message
    assert "Question" in message
    assert "YouGile" in message
    assert "https://yougile.example/issue-a" in message


def test_v2_blocker_telegram_notification_with_reason(client, harness, monkeypatch, tmp_path):
    task = create(client, "Blocker")
    messages = install_telegram(monkeypatch, tmp_path)
    held = phase(client, task, "operator")
    assert held["hold_reason"] == "Blocker from plan"
    wait_messages(messages, 1)
    assert "Blocker from plan" in messages[0]
    assert "ждёт решения оператора" in messages[0]


def test_v2_unity_uncertainty_telegram_notification_with_reason(client, harness, monkeypatch, tmp_path):
    task = create(client)
    messages = install_telegram(monkeypatch, tmp_path)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        worker.send_json({**correlation(assignment), "type": ROSTER,
                          "active_agents": [dict(id="interrupted", type="worker")]})
        wait(client, task, lambda view: bool(view["pi"]["worker_agents"]))
        harness.remote[task["branch_name"]] = FIRST
    held = phase(client, task, "operator")
    assert held["hold_reason"] == "Unity assignment outcome uncertain; verify Worker journal and remote"
    wait_messages(messages, 1)
    assert "outcome uncertain" in messages[0]


def test_v2_worker_failure_reason_reaches_operator_without_secrets(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        worker.send_json({**correlation(assignment), "type": RESULT, "status": "failed",
                          "error": "Pi Unity phase failed: pi", "reason": "timeout"})
        held = phase(client, task, "operator")
    assert held["hold_reason"] == "Unity failed (timeout); reconcile before retrying"
    assert "phase failed" not in held["hold_reason"]
    assert "pi" not in held["hold_reason"]
    assert held["pi"]["held_from"] == "submitted"
    assert held["pi"]["worker_failure_reason"] == "timeout"
    assert held["pi"]["worker_error"] == "Pi Unity phase failed: pi"
    public = {key: value for key, value in held["pi"].items() if key != "worker_error"}
    assert "phase failed" not in json.dumps(public)


def test_v2_view_held_from_and_failure_reason_are_null_while_running(client, harness):
    task = create(client)
    view = phase(client, task, "dispatch")
    assert "held_from" in view["pi"] and view["pi"]["held_from"] is None
    assert "worker_failure_reason" in view["pi"] and view["pi"]["worker_failure_reason"] is None


def test_transport_timeout_coordination_requires_explicit_margin(monkeypatch):
    monkeypatch.setattr(settings, "pi_unity_timeout", 30)
    monkeypatch.setattr(settings, "pi_unity_overhead", 10)
    monkeypatch.setattr(settings, "pi_worker_timeout", 40)
    with pytest.raises(ValueError, match="must exceed"):
        pi_route.pi_worker_transport_timeout()
    monkeypatch.setattr(settings, "pi_worker_timeout", 41)
    assert pi_route.pi_worker_transport_timeout() == 41


def test_worker_plan_adds_only_validated_accepted_answers():
    state = {
        "sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"],
        "answers": [
            {"questions": ["Which asset?"], "answer": "Use the cabin."},
            {"questions": ["raw chat"], "answer": ""},
            "not-a-dict",
        ],
    }
    plan = pi_route.pi_workflow.worker_plan(state)
    assert "# Accepted answers" in plan
    assert "Q: Which asset?" in plan
    assert "A: Use the cabin." in plan
    assert "raw chat" not in plan
    assert "not-a-dict" not in plan

    state["answers"] = [{"questions": [], "answer": "no question"}]
    assert "# Accepted answers" not in pi_route.pi_workflow.worker_plan(state)


def test_question_resume_delta_allows_only_confirmed_answer():
    workflow = pi_route.pi_workflow
    state = {
        "sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"],
        "answers": [], "worker_questions": ["Which asset?"],
        "bundle_revision": 1,
    }
    state["approved_bundle"] = workflow.bundle_digest(state)
    workflow.bind_question_checkpoint(state)
    assert workflow.prepare_question_resume(state) == "no confirmed clarification for the Unity question"

    state["answers"] = [{"questions": ["Which asset?"], "answer": "Use the cabin."}]
    assert workflow.prepare_question_resume(state) is None
    assert state["bundle_revision"] == 2
    assert state["approved_bundle"] == workflow.bundle_digest(state)

    workflow.bind_question_checkpoint(state)
    state["answers"][0]["answer"] = "Changed after the fact"
    state["answers"].append({"questions": ["Second?"], "answer": "Second answer."})
    assert workflow.prepare_question_resume(state) == \
        "accepted answers changed outside the confirmed clarification"

    assert workflow.prepare_question_resume({"answers": [{"questions": ["q"], "answer": "a"}]}) == \
        "missing Unity question bundle checkpoint"


def test_correlated_answer_uses_only_original_single_question_records():
    workflow = pi_route.pi_workflow
    glued = {"answers": [{"questions": ["Which asset?", "Which prefab?"], "answer": "Use the cabin."}]}
    # The bundle still shows the glued Q&A text, but it is never an exact-match key.
    plan = workflow.worker_plan({**glued, "sdd": "s", "plan": "p", "criteria": ["c"], "checks": ["v"]})
    assert "Q: Which asset?; Which prefab?" in plan
    assert workflow.correlated_answer(glued, ["Which asset?; Which prefab?"]) is None
    assert workflow.correlated_answer(glued, ["Which asset?"]) is None
    single = {"answers": [*glued["answers"], {"questions": ["Which asset?"], "answer": "Use the shed."}]}
    assert workflow.correlated_answer(single, ["which ASSET?"]) == "Use the shed."


def test_correlated_answer_never_returns_private_or_oversized_data():
    workflow = pi_route.pi_workflow
    for answer in ("Use Bearer abcdefgh12345678 to continue", "y" * (pi_route.ANSWER_LIMIT + 1)):
        state = {"answers": [{"questions": ["Which asset?"], "answer": answer}]}
        assert workflow.correlated_answer(state, ["Which asset?"]) is None
    state = {"answers": [{"questions": ["Which asset?"], "answer": "  Use\n the\t cabin.  "}]}
    assert workflow.correlated_answer(state, ["Which asset?"]) == "Use the cabin."


def test_question_resume_matches_the_recorded_unity_question():
    workflow = pi_route.pi_workflow
    state = {
        "sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"],
        "answers": [], "bundle_revision": 1, "worker_questions": ["  Which  asset?\nUse\tone.  "],
    }
    state["approved_bundle"] = workflow.bundle_digest(state)
    workflow.bind_question_checkpoint(state)
    # The accepted pair stores the published single-line form of the recorded question.
    state["answers"] = [{"questions": ["Which asset? Use one."], "answer": "Use the cabin."}]
    assert workflow.prepare_question_resume(state) is None
    workflow.bind_question_checkpoint(state)
    state["answers"].append({"questions": ["Which prefab?"], "answer": "Use the shed."})
    assert workflow.prepare_question_resume(state) == \
        "the confirmed clarification does not match the recorded Unity question"
    assert state["bundle_revision"] == 2
    assert state["approved_bundle"] == workflow.bundle_digest({**state, "answers": state["answers"][:1]})

    unrecorded = {"sdd": "s", "plan": "p", "criteria": ["c"], "checks": ["v"],
                  "answers": [], "bundle_revision": 1}
    unrecorded["approved_bundle"] = workflow.bundle_digest(unrecorded)
    workflow.bind_question_checkpoint(unrecorded)
    unrecorded["answers"] = [{"questions": ["Which asset?"], "answer": "Use the cabin."}]
    assert workflow.prepare_question_resume(unrecorded) == \
        "the confirmed clarification does not match the recorded Unity question"


def test_v2_unity_answer_with_private_or_oversized_data_holds_operator(client, harness, caplog):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    token = settings.tracker_webhook_secret

    def reopen():
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state.update(issue="issue-a", questions=["Which asset?"], question_id=11,
                     resume="resolve_question", worker_questions=["Which asset?"])
        state.pop("held_from", None)
        with connect() as conn:
            conn.execute("UPDATE pi_tasks SET phase='question', state=? WHERE task_id=?",
                         (json.dumps(state), task["id"]))

    for rejected in ("Use Bearer abcdefgh12345678 to continue", "z" * (pi_route.ANSWER_LIMIT + 1)):
        reopen()
        response = client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
            "chatId": "issue-a", "text": rejected, "properties": {"replyTo": 11},
        }))
        assert response.json() == {"accepted": False}
        held = phase(client, task, "operator")
        assert "private data or exceed" in held["hold_reason"]
        with connect() as conn:
            saved = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0]
        assert "answers" not in json.loads(saved)
        assert rejected not in saved
    assert "abcdefgh12345678" not in caplog.text

    reopen()
    safe = client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
        "chatId": "issue-a", "text": "  Use\n the\t cabin.  ", "properties": {"replyTo": 11},
    }))
    assert safe.json() == {"accepted": True, "task_id": task["id"]}
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert state["answers"] == [{"questions": ["Which asset?"], "answer": "Use the cabin."}]


def test_sanitize_question_publishes_only_bounded_single_line():
    assert pi_route.sanitize_question("  Which  asset?\nUse\tone.  ") == "Which asset? Use one."
    assert pi_route.sanitize_question("Which asset?") == "Which asset?"
    # Bounded to the module limit, keeping the shape callers rely on.
    long_text = ("Which asset should I use " * 40).strip()
    bounded = pi_route.sanitize_question(long_text)
    assert bounded == long_text[:pi_route.QUESTION_LIMIT - 1].rstrip() + "\u2026"
    assert len(bounded) == pi_route.QUESTION_LIMIT
    assert pi_route.sanitize_question("abcdefghijklmnop", limit=10) == "abcdefghi\u2026"


@pytest.mark.parametrize("value", [None, 1, 1.5, b"bytes", ["Which asset?"], {"q": "a"}, True])
def test_sanitize_question_refuses_non_text(value):
    assert pi_route.sanitize_question(value) is None


@pytest.mark.parametrize("value", ["", "   ", "\n\t  \n"])
def test_sanitize_question_refuses_empty_text(value):
    assert pi_route.sanitize_question(value) is None


@pytest.mark.parametrize("value", [
    "Use Bearer abcdefgh12345678 to continue",
    "password: hunter2",
    "token = abc",
    "-----BEGIN RSA PRIVATE KEY-----",
    "send ghp_abcdefghij1234 upstream",
    "Open C:\\Users\\me\\cabin.prefab",
    "\\\\server\\share\\cabin.prefab",
    "See /home/pi/secret.txt",
    "Traceback (most recent call last):",
    "  at app.main (main.py:42)",
    "a" * 64,
    "b" * 64,
])
def test_sanitize_question_refuses_private_or_dump_shaped_text(value):
    assert pi_route.sanitize_question(value) is None


def test_answer_data_is_bounded_single_line():
    workflow = pi_route.pi_workflow
    assert workflow.answer_data("  Use\n the\t cabin.  ") == "Use the cabin."
    assert workflow.answer_data("x" * pi_route.ANSWER_LIMIT) == "x" * pi_route.ANSWER_LIMIT
    assert workflow.answer_data("x" * (pi_route.ANSWER_LIMIT + 1)) is None
    for value in (None, 1, ["Use the cabin."], {"a": "b"}, "", "   \n\t "):
        assert workflow.answer_data(value) is None


def test_correlated_answer_requires_one_exact_normalized_match():
    workflow = pi_route.pi_workflow
    state = {"answers": [
        {"questions": ["Which  asset?"], "answer": "  Use\n the cabin.  "},
        {"questions": ["Which prefab?"], "answer": "Use the shed."},
        "not-a-dict",
    ]}
    # Exact normalized match only; the answer is carried as bounded single-line data.
    assert workflow.correlated_answer(state, ["  which ASSET? "]) == "Use the cabin."
    assert workflow.correlated_answer(state, ["Which cabin?"]) is None
    # A multi-part question and an empty question stay unresolved.
    assert workflow.correlated_answer(state, ["Which asset?", "Which prefab?"]) is None
    assert workflow.correlated_answer(state, []) is None
    assert workflow.correlated_answer(state, "Which asset?") is None
    assert workflow.correlated_answer(state, ["   "]) is None
    assert workflow.correlated_answer({}, ["Which asset?"]) is None
    assert workflow.correlated_answer({"answers": []}, ["Which asset?"]) is None


def test_correlated_answer_refuses_ambiguous_or_oversized_answers():
    workflow = pi_route.pi_workflow
    ambiguous = {"answers": [
        {"questions": ["Which asset?"], "answer": "Use the cabin."},
        {"questions": ["Which asset?"], "answer": "Use the shed."},
    ]}
    assert workflow.correlated_answer(ambiguous, ["which asset?"]) is None
    repeated = {"answers": [{"questions": ["Which asset?"], "answer": "Use the cabin."}] * 2}
    assert workflow.correlated_answer(repeated, ["Which asset?"]) == "Use the cabin."
    oversized = {"answers": [
        {"questions": ["Which asset?"], "answer": "y" * (pi_route.ANSWER_LIMIT + 1)},
    ]}
    assert workflow.correlated_answer(oversized, ["Which asset?"]) is None


def test_v2_usage_limit_telegram_notification(client, harness, monkeypatch, tmp_path):
    messages = install_telegram(monkeypatch, tmp_path)
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client, "Limit")
    finally:
        pi_route.pi_workflow.schedule = schedule

    async def limit_model(task_id, checkout, prompt, *, unity=None, session_id=None, persist_session=False):
        raise pi_route.PiUsageLimit("11111111-1111-4111-8111-111111111111")

    monkeypatch.setattr(pi_route.pi_workflow, "model", limit_model)
    client.portal.call(pi_route.pi_workflow.schedule)
    held = wait(client, task, lambda view: view["pi"]["phase"] == "operator")
    assert "usage limit" in held["hold_reason"]
    wait_messages(messages, 1)
    assert "usage limit" in messages[0]


def test_v2_draft_pr_telegram_notification_with_link(client, harness, monkeypatch, tmp_path):
    task = create(client)
    messages = install_telegram(monkeypatch, tmp_path)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)
        done = phase(client, task, "done")
    wait_messages(messages, 1)
    assert done["pr_url"] in messages[0]
    assert "pull request" in messages[0]


def test_v1_question_does_not_send_pi_telegram(client, harness, monkeypatch, tmp_path):
    messages = install_telegram(monkeypatch, tmp_path)
    task = create(client, "Question", route_version=1)
    waiting = phase(client, task, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]
    assert messages == []


def test_v2_unpublished_draft_does_not_send_pi_telegram(client, harness, monkeypatch, tmp_path):
    task = create(client)
    messages = install_telegram(monkeypatch, tmp_path)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)

        def git(args, cwd=None):
            if args[:2] == ["merge-base", "--is-ancestor"]:
                raise RuntimeError("not ancestor")
            return "diff"

        monkeypatch.setattr(pi_route, "_git", git)
        held = phase(client, task, "operator")
    assert held["pi"]["sha"] == FIRST and held["pi"]["approved_sha"] == FIRST
    harness.gh.assert_not_called()
    assert messages == []


def test_v2_manual_stop_does_not_send_pi_telegram(client, harness, monkeypatch, tmp_path):
    task = create(client)
    messages = install_telegram(monkeypatch, tmp_path)
    view = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "stopped"
    assert messages == []


def test_v2_telegram_failure_does_not_break_question(client, harness, monkeypatch, tmp_path, caplog):
    messages = install_telegram(monkeypatch, tmp_path, ok=False)
    task = create(client, "Question")
    waiting = phase(client, task, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]
    assert messages == []
    assert "Telegram Pi notification failed" in caplog.text


def test_v2_direct_transport_holds_on_disconnect_and_operator_confirms_to_pr(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        worker.send_json({**correlation(assignment), "type": ROSTER,
                          "active_agents": [dict(id="interrupted", type="worker")]})
        wait(client, task, lambda view: bool(view["pi"]["worker_agents"]))
        harness.remote[task["branch_name"]] = FIRST
    held = phase(client, task, "operator")
    assert held["pi"]["run_id"] == assignment["run_id"]
    assert held["pi"]["phase"] == "operator"
    assert held["pi"]["approved_sha"] is None
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    assert client.post(f"/api/tasks/{task['id']}/pi/resume",
                       json={"run_id": assignment["run_id"], "confirmed_sha": FIRST}).status_code == 202
    done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == FIRST
    assert len(harness.posts) == 1


def test_v2_pr_checks_ancestry_before_publishing(client, harness, monkeypatch):
    task = create(client)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)

        def git(args, cwd=None):
            if args[:2] == ["merge-base", "--is-ancestor"]:
                raise RuntimeError("not ancestor")
            return "diff"

        monkeypatch.setattr(pi_route, "_git", git)
        held = phase(client, task, "operator")
    assert held["pi"]["sha"] == FIRST and held["pi"]["approved_sha"] == FIRST
    harness.gh.assert_not_called()


def test_v2_stale_remote_sha_does_not_publish(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = SECOND
        report(worker, assignment, FIRST)
        held = phase(client, task, "operator")
    assert held["pi"]["sha"] == FIRST and held["pi"]["approved_sha"] == FIRST
    harness.gh.assert_not_called()


def test_v2_unavailable_worker_is_proven_unsent(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert pi_worker_transport.socket is None
    asyncio.run(pi_route.pi_workflow.dispatch_v2(
        {"id": task["id"], "branch_name": task["branch_name"]}, state))
    with connect() as conn:
        row = conn.execute("SELECT phase, state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()
    assert row["phase"] == "dispatch"
    saved = json.loads(row["state"])
    assert saved["run_id"] and saved.get("held_from") is None
    harness.gh.assert_not_called()


def test_v2_control_stop_dispatch_never_sends(client, harness):
    task = create(client)
    view = phase(client, task, "dispatch")
    assert view["pi"]["controls"]["stop"] == {"enabled": True, "kind": "immediate", "reason": None}
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "stop", "status": "stopped"}
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "stopped"
    assert detail["hold_reason"] == "Stopped by operator"
    repeat = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "stop", "checkpoint": detail["pi"]["checkpoint"]})
    assert repeat.status_code == 409
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assert pi_worker_transport.pending is None
    harness.gh.assert_not_called()


def test_v2_control_stop_stale_after_submitted_fails_closed(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    stale = queued["pi"]["checkpoint"]
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        submitted = wait(client, task, lambda view: (
            view["pi"]["phase"] == "submitted"
            and "воркер без capability" in (view["pi"]["controls"]["stop"]["reason"] or "")))
        controls = submitted["pi"]["controls"]
        assert controls["stop"]["enabled"] is False
        assert "воркер без capability" in controls["stop"]["reason"]
        assert controls["restart"]["enabled"] is False
        assert controls["continue"]["enabled"] is False
        stale_resp = client.post(f"/api/tasks/{task['id']}/pi/control",
                                 json={"action": "stop", "checkpoint": stale})
        assert stale_resp.status_code == 409
        assert "Checkpoint changed" in stale_resp.json()["detail"]
        fresh_resp = client.post(f"/api/tasks/{task['id']}/pi/control",
                                 json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
        assert fresh_resp.status_code == 409
        assert "воркер без capability" in fresh_resp.json()["detail"]
    harness.gh.assert_not_called()


def test_v2_control_continue_requeues_stopped_dispatch(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "stopped"
    assert detail["pi"]["controls"]["continue"]["enabled"] is True
    resumed = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "continue", "checkpoint": detail["pi"]["checkpoint"]})
    assert resumed.status_code == 202, resumed.text
    assert resumed.json() == {"action": "continue", "status": "resumed"}
    requeued = client.get(f"/api/tasks/{task['id']}").json()
    assert requeued["pi"]["phase"] == "dispatch"
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        assert assignment["approved_plan"].startswith("# SDD")
        assert assignment["guard"] == {"repo": "owner/unity", "base": MAIN, "branch_exists": False}


def test_v2_control_continue_timeout_resumes_same_run_once(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "timeout_checkpointed"}
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        worker.send_json({**correlation(assignment), "type": RESULT,
                          "status": TIMEOUT_CHECKPOINTED,
                          "error": "Pi Unity phase timed out with a durable checkpoint",
                          "reason": "timeout"})
        held = phase(client, task, "operator")
    assert held["pi"]["controls"]["continue"] == {"enabled": True, "kind": "worker_timeout_resume", "reason": None}
    assert held["pi"]["controls"]["restart"]["enabled"] is False
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "continue", "status": "resumed"}
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        resume = next_assignment(worker)
        assert resume["run_id"] == assignment["run_id"]
        assert resume["prior_run"] == assignment["run_id"]
        assert resume["prior_request_id"] == assignment["request_id"]
        assert resume["request_id"] != assignment["request_id"]
        harness.remote[task["branch_name"]] = FIRST
        report(worker, resume, FIRST)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == FIRST
    assert len(harness.posts) == 1


def test_v2_control_restart_replans_operator_checkpoint(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='operator' WHERE task_id=?", (task["id"],))
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["held_from"] = "plan"
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["controls"]["restart"] == {"enabled": True, "kind": "replan", "reason": None}
    assert view["pi"]["controls"]["continue"]["enabled"] is False
    resume = AsyncMock()
    monkeypatch.setattr(pi_route.pi_workflow, "resume", resume)
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "restart", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "restart", "status": "restarted"}
    resume.assert_awaited_once_with(task["id"], replan=True)


def test_v2_control_continue_resumes_usage_limit_session(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='operator' WHERE task_id=?", (task["id"],))
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["held_from"] = "plan"
        state["pi_session"] = {"id": "11111111-1111-4111-8111-111111111111",
                              "scratch": "/tmp/orchestrator-pi-test", "phase": "plan"}
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["resume_session"] is True
    assert view["pi"]["controls"]["continue"] == {"enabled": True, "kind": "resume", "reason": None}
    resume = AsyncMock()
    monkeypatch.setattr(pi_route.pi_workflow, "resume", resume)
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "continue", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "continue", "status": "resumed"}
    resume.assert_awaited_once_with(task["id"])


def test_v2_control_stop_plan_is_deferred_and_stops_at_boundary(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    release = asyncio.Event()
    started = threading.Event()

    async def slow_model(task_id, checkout, prompt, *, unity=None, session_id=None, persist_session=False):
        started.set()
        await release.wait()
        return {"sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"]}

    monkeypatch.setattr(pi_route.pi_workflow, "model", slow_model)
    client.portal.call(pi_route.pi_workflow.schedule)
    assert started.wait(5), "planning model did not start"
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["phase"] == "plan"
    assert view["pi"]["controls"]["stop"]["enabled"] is True
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "stop", "status": "deferred"}
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "plan"
    assert detail["pi"]["stopping"] is True
    assert detail["pi"]["controls"]["stop"]["enabled"] is False
    client.portal.call(release.set)
    stopped = wait(client, task, lambda view: view["pi"]["phase"] == "stopped")
    assert stopped["hold_reason"] == "Stopped by operator"
    assert stopped["pi"]["phase"] == "stopped"


def test_v2_control_restart_operator_submitted_requires_explicit_resume(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='operator' WHERE task_id=?", (task["id"],))
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["held_from"] = "submitted"
        state["run_id"] = "1" * 32
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["controls"]["restart"] == {
        "enabled": False,
        "kind": None,
        "reason": "Use /pi/resume with retry_worker after reconciling the Unity outcome",
    }
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "restart", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 409, result.text
    assert "Restart is not available" in result.json()["detail"]

    resume = AsyncMock()
    monkeypatch.setattr(pi_route.pi_workflow, "resume", resume)
    assert client.post(f"/api/tasks/{task['id']}/pi/resume",
                       json={"run_id": "1" * 32, "retry_worker": True}).status_code == 202
    assert resume.await_args.args == (task["id"],)
    assert resume.await_args.kwargs["run_id"] == "1" * 32
    assert resume.await_args.kwargs["retry_worker"] is True


def test_v2_stop_during_remote_check_does_not_start_pi_or_overwrite(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule

    started = threading.Event()
    release = threading.Event()

    def blocking_remote(url, branch):
        if branch == "main":
            return MAIN
        started.set()
        if not release.wait(5):
            raise RuntimeError("release timeout")
        return None

    model = AsyncMock(return_value={"sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"]})
    monkeypatch.setattr(pi_route, "remote_head", blocking_remote)
    monkeypatch.setattr(pi_route.pi_workflow, "model", model)

    client.portal.call(pi_route.pi_workflow.schedule)
    assert started.wait(5), "remote branch check did not start"
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["phase"] == "plan"
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "stop", "status": "deferred"}
    release.set()
    stopped = wait(client, task, lambda view: view["pi"]["phase"] == "stopped")
    assert stopped["hold_reason"] == "Stopped by operator"
    assert stopped["pi"]["stopping"] is False
    model.assert_not_awaited()


def test_job_done_callback_releases_a_task_cancelled_before_start(monkeypatch):
    workflow = pi_route.PiWorkflow()
    started = False

    async def fake_drive(task_id):
        nonlocal started
        started = True
        await asyncio.sleep(1)

    monkeypatch.setattr(workflow, "drive", fake_drive)

    async def scenario():
        job = workflow._start_job(99)
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        assert started is False
        assert 99 not in workflow.jobs

    asyncio.run(scenario())


def test_v2_dispatch_stop_continue_never_reuses_a_stale_checkpoint(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stale = queued["pi"]["checkpoint"]

    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": stale})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "stopped"

    resumed = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "continue", "checkpoint": detail["pi"]["checkpoint"]})
    assert resumed.status_code == 202, resumed.text
    requeued = client.get(f"/api/tasks/{task['id']}").json()
    assert requeued["pi"]["phase"] == "dispatch"
    assert requeued["pi"]["checkpoint"] != stale

    stale_resp = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": stale})
    assert stale_resp.status_code == 409
    assert "Checkpoint changed" in stale_resp.json()["detail"]


def test_v2_worker_question_publishes_only_questions_and_resumes_validated(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "question,progress"}
    link = "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        assert set(assignment["accept"]) == {"question", "progress"}
        worker.send_json({**correlation(assignment), "type": ROSTER,
                          "active_agents": [{"id": "agent", "type": "worker", "parent_id": None}],
                          "subagents": [{"id": "child", "type": "worker", "parent_id": None}],
                          "root": {"status": "completed"}})
        worker.send_json({**correlation(assignment), "type": QUESTION,
                          "questions": ["Which asset?"], "link": link})
        waiting = phase(client, task, "question")
    assert waiting["pi"]["questions"] == ["Which asset?"]
    assert waiting["pi"]["answers"] is None
    assert waiting["pi"]["worker_questions"] is None
    pi_route.publish_questions.assert_awaited_once_with("issue-a", ["Which asset?"])
    assert pi_worker_transport.pending is None
    assert assignment["run_id"] in pi_worker_transport.dispatched
    with connect() as conn:
        bound = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert f"worker:{assignment['run_id']}:child" in bound["pi_subagents"]
    assert f"worker:{assignment['run_id']}" in bound["pi_roots"]

    token = settings.tracker_webhook_secret

    def answer(issue, reply_to):
        return client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
            "chatId": issue, "text": "Use the cabin.", "properties": {"replyTo": reply_to},
        })).json()

    assert answer("issue-a", 11) == {"accepted": True, "task_id": task["id"]}
    phase(client, task, "dispatch")

    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        resume = next_assignment(worker)
        assert resume["run_id"] != assignment["run_id"]
        assert "prior_run" not in resume and "prior_request_id" not in resume
        assert resume["guard"] == assignment["guard"]
        assert "Q: Which asset?" in resume["approved_plan"]
        assert "A: Use the cabin." in resume["approved_plan"]
        with connect() as conn:
            kept = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        assert f"worker:{assignment['run_id']}:child" in kept["pi_subagents"]
        assert f"worker:{assignment['run_id']}" in kept["pi_roots"]
        harness.remote[task["branch_name"]] = FIRST
        report(worker, resume, FIRST)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == done["pi"]["approved_sha"] == FIRST
    assert len(harness.posts) == 1


def test_v2_worker_second_question_holds_operator_without_republish(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "question"}
    link = "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        first = next_assignment(worker)
        worker.send_json({**correlation(first), "type": QUESTION,
                          "questions": ["Which asset?"], "link": link})
        phase(client, task, "question")
    assert pi_route.publish_questions.await_count == 1
    token = settings.tracker_webhook_secret
    answer = client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
        "chatId": "issue-a", "text": "Use the cabin.", "properties": {"replyTo": 11},
    }))
    assert answer.json()["accepted"] is True
    phase(client, task, "dispatch")

    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        resume = next_assignment(worker)
        worker.send_json({**correlation(resume), "type": QUESTION,
                          "questions": ["Still blocked?"], "link": link})
        held = phase(client, task, "operator")
    assert held["pi"]["worker_questions"] == ["Still blocked?"]
    assert "Second blocking question" in held["hold_reason"]
    assert pi_route.publish_questions.await_count == 1
    client.portal.call(pi_route.pi_workflow.schedule)
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "operator"


def test_v2_unsafe_question_holds_operator_without_publish(client, harness, monkeypatch):
    task = create(client)
    monkeypatch.setattr(pi_route.pi_workflow, "schedule", lambda: None)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    checkpoint = {**state, "held_from": "submitted_question"}

    published = client.portal.call(pi_route.pi_workflow.ask, task, checkpoint, "resolve_question",
                                   ["Open C:\\Users\\me\\cabin.prefab?"])
    assert published is False
    pi_route.publish_questions.assert_not_awaited()
    held = client.get(f"/api/tasks/{task['id']}").json()
    assert held["pi"]["phase"] == "operator"
    assert held["pi"]["questions"] is None
    assert "private data" in held["hold_reason"]

    # A safe question from the same checkpoint is still published normally.
    published = client.portal.call(pi_route.pi_workflow.ask, task, dict(checkpoint), "resolve_question",
                                   ["  Which  asset?\nUse one?  "])
    assert published is True
    pi_route.publish_questions.assert_awaited_once_with("issue-a", ["Which asset? Use one?"])
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["questions"] == ["Which asset? Use one?"]


def test_v2_worker_question_mismatch_holds_operator_without_redispatch(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "question"}
    link = "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        worker.send_json({**correlation(assignment), "type": QUESTION,
                          "questions": ["Which asset?"], "link": link})
        phase(client, task, "question")
    # The branch appeared while the question was open: the validated resume must fail closed.
    harness.remote[task["branch_name"]] = FIRST
    token = settings.tracker_webhook_secret
    answer = client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
        "chatId": "issue-a", "text": "Use the cabin.", "properties": {"replyTo": 11},
    }))
    assert answer.json()["accepted"] is True
    held = phase(client, task, "operator")
    assert held["pi"]["phase"] == "operator"
    assert "resolve_question" in held["hold_reason"]
    harness.gh.assert_not_called()
    client.portal.call(pi_route.pi_workflow.schedule)
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "operator"


def test_v2_worker_question_checkpoint_binds_approved_bundle(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "question"}
    link = "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        worker.send_json({**correlation(assignment), "type": QUESTION,
                          "questions": ["Which asset?"], "link": link})
        phase(client, task, "question")
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert state["question_bundle_revision"] == state["bundle_revision"]
    assert state["question_approved_bundle"] == state["approved_bundle"]
    assert state["question_contract_digest"] == pi_route.pi_workflow.contract_digest(state)
    assert state["question_answers_digest"] == pi_route.pi_workflow.answers_digest([])


def test_v2_worker_question_resume_rejects_contract_drift(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    headers = {"Authorization": f"Bearer {settings.worker_token}", "X-Pi-Worker-Guard": "1",
               "X-Pi-Worker-Capabilities": "question"}
    link = "https://github.com/owner/unity/tree/Agent-Orchestrator/task-1"
    with client.websocket_connect("/ws/worker/pi-v1", subprotocols=[SUBPROTOCOL], headers=headers) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        worker.send_json({**correlation(assignment), "type": QUESTION,
                          "questions": ["Which asset?"], "link": link})
        phase(client, task, "question")
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["plan"] += " (drifted while the question was open)"
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    token = settings.tracker_webhook_secret
    answer = client.post(f"/api/webhooks/tracker?token={token}", json=dict(event="chat_message-created", data={
        "chatId": "issue-a", "text": "Use the cabin.", "properties": {"replyTo": 11},
    }))
    assert answer.json()["accepted"] is True
    held = phase(client, task, "operator")
    assert held["pi"]["phase"] == "operator"
    assert "drift" in held["hold_reason"]
    harness.gh.assert_not_called()
    client.portal.call(pi_route.pi_workflow.schedule)
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "operator"


def test_v2_manual_resume_question_requires_answer_and_limit(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            state.update({
                "held_from": "submitted_question",
                "run_id": "1" * 32,
                "request_id": "2" * 32,
                "guard": {"repo": "owner/unity", "base": MAIN, "branch_exists": False},
                "answers": [],
                "worker_questions": ["Which asset?"],
                "worker_question_iterations": 0,
                "url": REPO,
                "repo": "owner/unity",
            })
            state["bundle_revision"] = 1
            state["approved_bundle"] = pi_route.pi_workflow.bundle_digest(state)
            state["question_bundle_revision"] = state["bundle_revision"]
            state["question_approved_bundle"] = state["approved_bundle"]
            state["question_contract_digest"] = pi_route.pi_workflow.contract_digest(state)
            state["question_answers_digest"] = pi_route.pi_workflow.answers_digest(state["answers"])
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?", (json.dumps(state), task["id"]))

        resume = f"/api/tasks/{task['id']}/pi/resume"
        result = client.post(resume, json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 409, result.text
        assert "Answer the published question" in result.json()["detail"]

        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            state["answers"] = [{"questions": ["Which asset?"], "answer": "Use the cabin."}]
            conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))

        result = client.post(resume, json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 202, result.text
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            assert state["worker_resume"] is True

        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            state["held_from"] = "submitted_question"
            state["worker_resume"] = False
            state["worker_question_iterations"] = 1
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?", (json.dumps(state), task["id"]))

        result = client.post(resume, json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 409, result.text
        assert "Second blocking question" in result.json()["detail"]
    finally:
        pi_route.pi_workflow.schedule = schedule


def test_v2_durable_reserve_blocks_another_task_until_reconciled(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task_a = create(client, "A")
        task_b = create(client, "B")
    finally:
        pi_route.pi_workflow.schedule = schedule
    a_run, b_run, request_id = "1" * 32, "2" * 32, "3" * 32
    with connect() as conn:
        state_a = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_a["id"],)).fetchone()[0])
        state_a["held_from"] = "submitted"
        state_a["run_id"] = a_run
        state_a["durable_reserve"] = a_run
        conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?", (json.dumps(state_a), task_a["id"]))
        state_b = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_b["id"],)).fetchone()[0])
        state_b["run_id"] = b_run
        state_b.pop("request_id", None)
        state_b.pop("durable_reserve", None)
        conn.execute("UPDATE pi_tasks SET phase='submitted', state=? WHERE task_id=?", (json.dumps(state_b), task_b["id"]))

    with pytest.raises(PiWorkerUncertain):
        pi_route.pi_workflow.reserve_worker(task_b["id"], {"run_id": b_run, "request_id": request_id})

    # Operator reconciliation clears the reservation; the other task may then dispatch.
    with connect() as conn:
        state_a = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_a["id"],)).fetchone()[0])
        state_a.pop("durable_reserve", None)
        state_a.pop("request_id", None)
        state_a.pop("held_from", None)
        conn.execute("UPDATE pi_tasks SET phase='dispatch', state=? WHERE task_id=?", (json.dumps(state_a), task_a["id"]))
    pi_route.pi_workflow.reserve_worker(task_b["id"], {"run_id": b_run, "request_id": request_id})
    with connect() as conn:
        reserved = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_b["id"],)).fetchone()[0])
    assert reserved["durable_reserve"] == b_run
    assert reserved["request_id"] == request_id


def test_v2_known_failed_terminal_releases_durable_reserve(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])

    async def scenario():
        pi_worker_transport.socket = AsyncMock()
        pi_worker_transport.guarded = True
        outcome = asyncio.create_task(pi_route.pi_workflow.dispatch_v2(
            {"id": task["id"], "branch_name": task["branch_name"]}, state))
        await asyncio.sleep(0)
        request = pi_worker_transport.socket.send_json.call_args.args[0]
        pi_worker_transport.receive(pi_worker_transport.socket, {**correlation(request), "type": RESULT,
                                     "status": "failed", "error": "Unity failed"})
        await outcome

    asyncio.run(scenario())
    with connect() as conn:
        row = conn.execute("SELECT phase, state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()
    assert row["phase"] == "operator"
    saved = json.loads(row["state"])
    assert "durable_reserve" not in saved
    assert saved["worker_failure_reason"] == "unknown"


def test_v2_worker_question_not_started_publication_resumes(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    state.update(worker_questions=["Which asset?"], publish_started=False,
                 held_from="submitted_question", question_id=None)
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='publishing_question', state=? WHERE task_id=?",
                     (json.dumps(state), task["id"]))

    client.portal.call(pi_route.pi_workflow.recover)
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "publishing_question"
    phase(client, task, "question")
    pi_route.publish_questions.assert_awaited_once_with("issue-a", ["Which asset?"])


def test_v2_in_flight_question_publication_holds_for_confirmation(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    state.update(questions=["Which asset?"], issue="issue-a", resume="resolve_question",
                 publish_started=True, question_id=None)
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='publishing_question', state=? WHERE task_id=?",
                     (json.dumps(state), task["id"]))

    client.portal.call(pi_route.pi_workflow.recover)
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["phase"] == "operator"
    assert view["pi"]["questions"] is None
    with connect() as conn:
        saved = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert saved["held_from"] == "publishing_question"
    client.portal.call(pi_route.pi_workflow.schedule)
    assert pi_route.publish_questions.await_count == 0


def legacy_v2_retry_state(run_id="1" * 32):
    """Shape of a Pi v2 checkpoint written before the approved-bundle anchor."""
    state = {
        "repo": "owner/unity", "url": REPO, "route_version": 2, "held_from": "submitted",
        "run_id": run_id, "guard": {"repo": "owner/unity", "base": MAIN, "branch_exists": False},
        "sdd": "spec", "plan": "plan", "criteria": ["compiles"], "checks": ["run tests"],
    }
    state["approved_plan"] = hashlib.sha256(state["plan"].encode()).hexdigest()
    return state


@pytest.mark.parametrize("mutation", [
    {"plan": "plan changed after approval"},
    {"bundle_revision": 2},
    {"worker_questions": ["Which asset?"]},
    {"approved_bundle": "0" * 64, "bundle_revision": 1},
    {"criteria": []},
    {"route_version": 1},
    {"question_id": 4242},
    {"question_id": 4242, "answers": [{"questions": ["Which asset?"], "answer": "Use X"}],
     "worker_resume": True},
])
def test_legacy_bundle_upgrade_refuses_incomplete_or_tampered_checkpoints(mutation):
    workflow = pi_route.pi_workflow
    legacy = legacy_v2_retry_state()
    state = {**legacy, **mutation}
    assert workflow.upgrade_legacy_bundle(state) is False
    assert state == {**legacy, **mutation}


def test_legacy_retry_binds_missing_approval_anchor_before_dispatch(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            legacy = legacy_v2_retry_state()
            for key in ("approved_bundle", "bundle_revision"):
                assert key not in legacy
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?",
                         (json.dumps(legacy), task["id"]))
        pi_worker_transport.release("1" * 32)
        result = client.post(f"/api/tasks/{task['id']}/pi/resume", json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 202, result.text
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        row = conn.execute("SELECT phase, state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()
    assert row["phase"] == "dispatch"
    saved = json.loads(row["state"])
    assert saved["bundle_revision"] == 1
    assert saved["approved_bundle"] == pi_route.pi_workflow.bundle_digest(saved)


def legacy_v2_closed_question_retry_state(run_id="1" * 32):
    """Legacy v2 retry checkpoint that keeps the marker of a closed YouGile Q&A."""
    return {**legacy_v2_retry_state(run_id), "issue": "issue-a", "questions": ["Which asset?"],
            "question_id": 4242, "resume": "resolve_question",
            "answers": [{"questions": ["Which asset?"], "answer": "Use X"}]}


def test_legacy_bundle_upgrade_accepts_closed_question_marker():
    workflow = pi_route.pi_workflow
    state = legacy_v2_closed_question_retry_state()
    assert workflow.upgrade_legacy_bundle(state) is True
    assert state["question_id"] == 4242
    assert state["answers"] == [{"questions": ["Which asset?"], "answer": "Use X"}]
    assert state["bundle_revision"] == 1
    assert state["approved_bundle"] == workflow.bundle_digest(state)


def test_legacy_retry_binds_anchor_for_closed_question_marker(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        with connect() as conn:
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?",
                         (json.dumps(legacy_v2_closed_question_retry_state()), task["id"]))
        pi_worker_transport.release("1" * 32)
        result = client.post(f"/api/tasks/{task['id']}/pi/resume", json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 202, result.text
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        row = conn.execute("SELECT phase, state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()
    assert row["phase"] == "dispatch"
    saved = json.loads(row["state"])
    assert saved["question_id"] == 4242
    assert saved["bundle_revision"] == 1
    assert saved["approved_bundle"] == pi_route.pi_workflow.bundle_digest(saved)


def test_legacy_retry_does_not_resign_a_tampered_checkpoint(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        with connect() as conn:
            state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
            legacy = legacy_v2_retry_state()
            legacy["plan"] = "plan changed after approval"
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?",
                         (json.dumps(legacy), task["id"]))
        result = client.post(f"/api/tasks/{task['id']}/pi/resume", json={"run_id": "1" * 32, "retry_worker": True})
        assert result.status_code == 202, result.text
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        saved = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    assert "approved_bundle" not in saved
    assert "bundle_revision" not in saved


def test_v2_completed_worker_checkpoint_persists_worktree_path(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    worktree = f"/srv/worktrees/pi-task-{task['id']}"
    with cleanup_socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report_with_checkpoint(worker, assignment, FIRST, worktree)
        done = phase(client, task, "done")
    assert done["pi"]["sha"] == FIRST
    with connect() as conn:
        row = conn.execute("SELECT worktree_path FROM tasks WHERE id=?", (task["id"],)).fetchone()
    assert row["worktree_path"] == worktree


def test_v2_merged_webhook_queues_cleanup_and_pi_worker_receives_it(client, harness, monkeypatch):
    monkeypatch.setattr(settings, "git_webhook_secret", "")
    task = create(client)
    phase(client, task, "dispatch")
    worktree = f"/srv/worktrees/pi-task-{task['id']}"
    with cleanup_socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report_with_checkpoint(worker, assignment, FIRST, worktree)
        assert worker.receive_json()["type"] == "PI_UNITY_ACK"
        done = phase(client, task, "done")
        response = client.post("/api/webhooks/git", json={
            "action": "closed",
            "pull_request": {
                "merged": True,
                "base": {"ref": "main"},
                "head": {"ref": task["branch_name"], "sha": FIRST},
                "html_url": done["pr_url"],
            },
        })
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] is True
        message = worker.receive_json()
    assert message["type"] == "CLEANUP_WORKTREE"
    assert message["pi"] is True
    assert message["task_id"] == task["id"]
    assert message["branch_name"] == task["branch_name"]
    assert message["worktree_path"] == worktree
    assert message["head_sha"] == FIRST


def test_v2_pending_cleanup_is_sent_when_pi_worker_attaches_later(client, harness, monkeypatch):
    monkeypatch.setattr(settings, "git_webhook_secret", "")
    task = create(client)
    phase(client, task, "dispatch")
    worktree = f"/srv/worktrees/pi-task-{task['id']}"
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report_with_checkpoint(worker, assignment, FIRST, worktree)
        done = phase(client, task, "done")
    assert done["pr_url"]
    response = client.post("/api/webhooks/git", json={
        "action": "closed",
        "pull_request": {
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": task["branch_name"], "sha": FIRST},
            "html_url": done["pr_url"],
        },
    })
    assert response.status_code == 200, response.text
    assert response.json()["accepted"] is True
    with connect() as conn:
        row = conn.execute(
            "SELECT cleanup_pending, worktree_path FROM tasks WHERE id=?", (task["id"],),
        ).fetchone()
    assert row["cleanup_pending"] == 1
    assert row["worktree_path"] == worktree
    with cleanup_socket(client) as worker:
        message = worker.receive_json()
    assert message["type"] == "CLEANUP_WORKTREE"
    assert message["pi"] is True
    assert message["task_id"] == task["id"]
    assert message["worktree_path"] == worktree


def test_v2_cleanup_is_not_sent_to_a_worker_without_the_capability(client, harness, monkeypatch):
    task = create(client)
    with connect() as conn:
        conn.execute(
            "UPDATE tasks SET cleanup_pending=1, worktree_path=NULL, cleanup_head=NULL WHERE id=?",
            (task["id"],),
        )
    socket = AsyncMock()
    monkeypatch.setattr(dispatcher_module, "pi_worker_transport",
                        SimpleNamespace(socket=socket, capabilities=frozenset()))
    asyncio.run(dispatcher.send_pending_cleanup(task["id"]))
    socket.send_json.assert_not_awaited()


def test_v2_cleanup_capability_requires_idle_stopped_or_merged_task(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    assert queued["pi"]["controls"]["cleanup"] == {
        "enabled": False, "kind": None, "reason": "Очистка недоступна для этой фазы",
    }
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["pi"]["phase"] == "stopped"
    assert detail["pi"]["controls"]["cleanup"]["enabled"] is True
    assert detail["pi"]["controls"]["cleanup"]["kind"] == "immediate"


def test_v2_control_cleanup_marks_pending_and_blocks_continue(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert result.status_code == 202, result.text
    assert result.json() == {"action": "cleanup", "status": "requested"}
    pending = client.get(f"/api/tasks/{task['id']}").json()
    assert pending["pi"]["cleanup_pending"] is True
    assert pending["pi"]["checkpoint"] != detail["pi"]["checkpoint"]
    assert pending["pi"]["controls"]["cleanup"] == {
        "enabled": False, "kind": "retry", "reason": "Pi Worker офлайн или не поддерживает cleanup",
    }
    assert pending["pi"]["controls"]["continue"] == {
        "enabled": False, "kind": None, "reason": "Очистка worktree в очереди",
    }
    assert pending["pi"]["controls"]["restart"]["enabled"] is False
    with cleanup_socket(client) as worker:
        message = worker.receive_json()
        assert message["type"] == "CLEANUP_WORKTREE"
        assert message["task_id"] == task["id"]
        assert message["branch_name"] == task["branch_name"]
        worker.send_json({**message, "type": "WORKTREE_CLEANED"})
    cleaned = client.get(f"/api/tasks/{task['id']}").json()
    assert cleaned["pi"]["cleanup_pending"] is False
    assert cleaned["pi"]["worktree_cleaned"] is True
    assert cleaned["pi"]["controls"]["cleanup"] == {
        "enabled": False, "kind": None, "reason": "Worktree уже очищен",
    }
    assert cleaned["pi"]["controls"]["continue"] == {
        "enabled": False, "kind": None, "reason": "Worktree удалён",
    }
    assert cleaned["pi"]["controls"]["restart"]["enabled"] is True


def test_v2_cleanup_failure_keeps_pending_and_reports_reason(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    requested = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert requested.status_code == 202, requested.text
    with cleanup_socket(client) as worker:
        message = worker.receive_json()
        assert message["type"] == "CLEANUP_WORKTREE"
        assert message["task_id"] == task["id"]
        assert message["branch_name"] == task["branch_name"]
        worker.send_json({**message, "type": "WORKTREE_CLEANUP_FAILED", "error": "dirty worktree"})
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["cleanup_pending"] is True
    assert view["pi"]["worktree_cleaned"] is False
    assert view["pi"]["cleanup_error"] == "dirty worktree"
    with connect() as conn:
        row = conn.execute("SELECT cleanup_pending FROM tasks WHERE id=?", (task["id"],)).fetchone()
    assert row["cleanup_pending"] == 1


def test_v2_pending_cleanup_blocks_restart_and_resume(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    requested = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert requested.status_code == 202, requested.text
    pending = client.get(f"/api/tasks/{task['id']}").json()

    restart = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "restart", "checkpoint": pending["pi"]["checkpoint"]})
    assert restart.status_code == 409, restart.text
    assert "Очистка worktree в очереди" in restart.json()["detail"]

    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='operator' WHERE task_id=?", (task["id"],))
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["held_from"] = "submitted"
        state["run_id"] = "1" * 32
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    resume = client.post(f"/api/tasks/{task['id']}/pi/resume",
                         json={"run_id": "1" * 32, "retry_worker": True})
    assert resume.status_code == 409, resume.text
    assert "Очистка worktree в очереди" in resume.json()["detail"]


def test_v2_pending_cleanup_guard_rechecks_phase_before_sending(client, harness, monkeypatch):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    requested = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert requested.status_code == 202, requested.text
    # A new run starts while the cleanup request is still queued.
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state.pop("held_from", None)
        conn.execute("UPDATE pi_tasks SET phase='plan', state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    socket = AsyncMock()
    monkeypatch.setattr(dispatcher_module, "pi_worker_transport",
                        SimpleNamespace(socket=socket, capabilities=frozenset({"cleanup"}), active=lambda run_id: False))
    asyncio.run(dispatcher.send_pending_cleanup(task["id"]))
    socket.send_json.assert_not_awaited()


def test_v2_pending_cleanup_done_without_merge_is_cleared(client, harness, monkeypatch):
    task = create(client)
    phase(client, task, "dispatch")
    worktree = f"/srv/worktrees/pi-task-{task['id']}"
    with cleanup_socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report_with_checkpoint(worker, assignment, FIRST, worktree)
        done = phase(client, task, "done")
    assert done["pi"]["phase"] == "done"
    with connect() as conn:
        conn.execute("UPDATE tasks SET cleanup_pending=1, cleanup_head=? WHERE id=?", (FIRST, task["id"]))
    socket = AsyncMock()
    monkeypatch.setattr(dispatcher_module, "pi_worker_transport",
                        SimpleNamespace(socket=socket, capabilities=frozenset({"cleanup"}), active=lambda run_id: False))
    asyncio.run(dispatcher.send_pending_cleanup(task["id"]))
    socket.send_json.assert_not_awaited()
    with connect() as conn:
        row = conn.execute("SELECT cleanup_pending, cleanup_head FROM tasks WHERE id=?", (task["id"],)).fetchone()
    assert row["cleanup_pending"] == 0
    assert row["cleanup_head"] is None


def test_v2_cleanup_ignores_foreign_task_and_branch(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    requested = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert requested.status_code == 202, requested.text
    with cleanup_socket(client) as worker:
        message = worker.receive_json()
        assert message["type"] == "CLEANUP_WORKTREE"
        worker.send_json({"type": "WORKTREE_CLEANED", "task_id": task["id"] + 1,
                          "branch_name": task["branch_name"]})
        worker.send_json({"type": "WORKTREE_CLEANED", "task_id": task["id"],
                          "branch_name": "feat/task-999"})
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["cleanup_pending"] is True
    assert view["pi"]["worktree_cleaned"] is False


def test_v2_control_cleanup_refuses_done_without_merge(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    worktree = f"/srv/worktrees/pi-task-{task['id']}"
    with cleanup_socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        harness.remote[task["branch_name"]] = FIRST
        report_with_checkpoint(worker, assignment, FIRST, worktree)
        done = phase(client, task, "done")
    assert done["pi"]["phase"] == "done"
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["controls"]["cleanup"]["reason"] == "PR не влит"
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "cleanup", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 409, result.text
    assert "PR не влит" in result.json()["detail"]


def test_v2_control_cleanup_refuses_active_job(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    pi_route.pi_workflow.jobs[task["id"]] = object()
    try:
        result = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
        assert result.status_code == 409, result.text
        assert "Pi task is still active" in result.json()["detail"]
    finally:
        pi_route.pi_workflow.jobs.pop(task["id"], None)


def test_v2_control_cleanup_refuses_active_worker_run(client, harness, monkeypatch):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["run_id"] = "1" * 32
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    monkeypatch.setattr(pi_worker_transport, "active", lambda run_id: run_id == "1" * 32)
    view = client.get(f"/api/tasks/{task['id']}").json()
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "cleanup", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 409, result.text
    assert "Worker operation has not settled" in result.json()["detail"]


def test_v2_control_cleanup_refuses_already_cleaned(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["worktree_cleaned"] = True
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["controls"]["cleanup"]["reason"] == "Worktree уже очищен"
    result = client.post(f"/api/tasks/{task['id']}/pi/control",
                         json={"action": "cleanup", "checkpoint": view["pi"]["checkpoint"]})
    assert result.status_code == 409, result.text
    assert "Worktree уже очищен" in result.json()["detail"]


def test_v2_cleanup_success_resets_on_restart_and_allows_cleanup_again(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    detail = client.get(f"/api/tasks/{task['id']}").json()
    requested = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "cleanup", "checkpoint": detail["pi"]["checkpoint"]})
    assert requested.status_code == 202, requested.text
    with cleanup_socket(client) as worker:
        message = worker.receive_json()
        assert message["type"] == "CLEANUP_WORKTREE"
        worker.send_json({**message, "type": "WORKTREE_CLEANED"})
    cleaned = client.get(f"/api/tasks/{task['id']}").json()
    assert cleaned["pi"]["worktree_cleaned"] is True

    restart = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "restart", "checkpoint": cleaned["pi"]["checkpoint"]})
    assert restart.status_code == 202, restart.text
    assert restart.json() == {"action": "restart", "status": "restarted"}
    replanned = client.get(f"/api/tasks/{task['id']}").json()
    assert replanned["pi"]["phase"] == "plan"
    assert replanned["pi"]["worktree_cleaned"] is False
    assert replanned["pi"]["cleanup_error"] is None

    queued_again = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped_again = client.post(f"/api/tasks/{task['id']}/pi/control",
                                json={"action": "stop", "checkpoint": queued_again["pi"]["checkpoint"]})
    assert stopped_again.status_code == 202, stopped_again.text
    view = client.get(f"/api/tasks/{task['id']}").json()
    assert view["pi"]["controls"]["cleanup"]["enabled"] is True
    assert view["pi"]["controls"]["cleanup"]["kind"] == "immediate"


def test_v2_delete_requires_inactive_cleaned_pi_task(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    stopped = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": queued["pi"]["checkpoint"]})
    assert stopped.status_code == 202, stopped.text
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["run_id"] = "1" * 32
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    response = client.delete(f"/api/tasks/{task['id']}")
    assert response.status_code == 409
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
        state["worktree_cleaned"] = True
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(state), task["id"]))
    response = client.delete(f"/api/tasks/{task['id']}")
    assert response.status_code == 204, response.text
    with connect() as conn:
        assert conn.execute("SELECT 1 FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone() is None
        assert conn.execute("SELECT 1 FROM tasks WHERE id=?", (task["id"],)).fetchone() is None


def test_send_pending_cleanup_routes_pi_to_transport_and_continues_past_offline_legacy_hub(client, harness, monkeypatch):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        legacy = client.post("/api/tasks", json={"title": "Legacy cleanup"}).json()
        pi_task = create(client)
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        conn.execute("UPDATE tasks SET cleanup_pending=1, worktree_path=NULL, cleanup_head=NULL WHERE id IN (?, ?)",
                     (legacy["id"], pi_task["id"]))
        conn.execute("UPDATE pi_tasks SET phase='stopped' WHERE task_id=?", (pi_task["id"],))
    hub_send = AsyncMock(return_value=False)
    transport_socket = AsyncMock()
    monkeypatch.setattr(dispatcher_module, "hub", SimpleNamespace(send=hub_send))
    monkeypatch.setattr(dispatcher_module, "pi_worker_transport",
                        SimpleNamespace(socket=transport_socket, capabilities=frozenset({"cleanup"}),
                                        active=lambda run_id: False))
    asyncio.run(dispatcher.send_pending_cleanup())
    legacy_message = hub_send.await_args.args[0]
    assert legacy_message["type"] == "CLEANUP_WORKTREE"
    assert legacy_message["task_id"] == legacy["id"]
    assert "pi" not in legacy_message
    pi_message = transport_socket.send_json.await_args.args[0]
    assert pi_message["type"] == "CLEANUP_WORKTREE"
    assert pi_message["task_id"] == pi_task["id"]
    assert pi_message["pi"] is True


def test_v2_submitted_stop_requests_one_frame_and_keeps_the_slot(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert submitted["pi"]["phase"] == "submitted"
        assert submitted["pi"]["controls"]["stop"] == {"enabled": True, "kind": "immediate", "reason": None}
        pending = pi_worker_transport.pending
        frames = []
        original = pending.socket.send_json

        async def capture(message):
            frames.append(message)
            return await original(message)

        pending.socket.send_json = capture
        result = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
        assert result.status_code == 200, result.text
        assert result.json() == {"action": "stop", "status": "stop_requested"}
        stops = [frame for frame in frames if frame.get("type") == PI_UNITY_STOP]
        assert stops == [{**correlation(assignment), "type": PI_UNITY_STOP}]
        phase_name, saved = pi_row(task["id"])
        assert phase_name == "submitted"
        assert saved["stop_requested"] is True
        assert saved.get("durable_reserve") == assignment["run_id"]
        assert task["id"] in pi_route.pi_workflow.jobs
        assert pi_worker_transport.pending is pending
        assert pi_worker_transport.pending.ids["run_id"] == assignment["run_id"]
        view = client.get(f"/api/tasks/{task['id']}").json()
        assert view["pi"]["phase"] == "submitted"
        assert view["pi"]["stopping"] is True
        assert view["pi"]["controls"]["stop"] == {
            "enabled": False, "kind": None, "reason": "Остановка запрошена"}
        assert view["pi"]["controls"]["continue"] == {
            "enabled": False, "kind": None, "reason": "Остановка запрошена"}
        assert view["status"] == "pi_running"


def test_v2_submitted_stop_without_capability_sends_nothing(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "timeout_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: (
            view["pi"]["phase"] == "submitted"
            and "воркер без capability" in (view["pi"]["controls"]["stop"]["reason"] or "")))
        assert submitted["pi"]["controls"]["stop"]["enabled"] is False
        result = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
        assert result.status_code == 409, result.text
        assert "воркер без capability" in result.json()["detail"]
        worker.send_json({**correlation(assignment), "type": RESULT, "status": "failed",
                          "error": "no stop", "reason": "aborted"})
        assert worker.receive_json()["type"] == ACK
        held = phase(client, task, "operator")
    assert held["hold_reason"] == "Unity failed (aborted); reconcile before retrying"
    assert "stop_requested" not in pi_row(task["id"])[1]


def test_v2_submitted_stop_rejects_stale_tokens_and_repeats_without_a_second_frame(client, harness):
    task = create(client)
    queued = phase(client, task, "dispatch")
    dispatch_token = queued["pi"]["checkpoint"]
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        fresh = submitted["pi"]["checkpoint"]
        stale = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "stop", "checkpoint": dispatch_token})
        assert stale.status_code == 409
        assert "Checkpoint changed" in stale.json()["detail"]
        pending = pi_worker_transport.pending
        frames = []
        original = pending.socket.send_json

        async def capture(message):
            frames.append(message)
            return await original(message)

        pending.socket.send_json = capture

        async def race():
            return await asyncio.gather(
                pi_route.pi_workflow.control(task["id"], "stop", fresh),
                pi_route.pi_workflow.control(task["id"], "stop", fresh),
                return_exceptions=True,
            )

        results = client.portal.call(race)
        assert sum(isinstance(item, dict) and item.get("status") == "stop_requested" for item in results) == 1
        assert sum(isinstance(item, ValueError) for item in results) == 1
        assert [frame for frame in frames if frame.get("type") == PI_UNITY_STOP] == [
            {**correlation(assignment), "type": PI_UNITY_STOP}]
        pending_view = client.get(f"/api/tasks/{task['id']}").json()
        pending_token = pending_view["pi"]["checkpoint"]
        assert pending_token != fresh
        repeat = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": pending_token})
        assert repeat.status_code == 200, repeat.text
        assert repeat.json() == {"action": "stop", "status": "stop_requested"}
        assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["checkpoint"] == pending_token
        assert [frame for frame in frames if frame.get("type") == PI_UNITY_STOP] == [
            {**correlation(assignment), "type": PI_UNITY_STOP}]
        old = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "stop", "checkpoint": fresh})
        assert old.status_code == 409
        assert "Checkpoint changed" in old.json()["detail"]


def test_v2_stopped_checkpoint_opens_continue_and_frees_the_slot(client, harness, monkeypatch, tmp_path):
    messages = install_telegram(monkeypatch, tmp_path)
    task = create(client, "Stop")
    other = create(client, "Next")
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        pi_worker_transport.receive(Mock(), stopped_result(assignment))
        assert pi_row(task["id"])[0] == "submitted"
        foreign = {**correlation(assignment), "request_id": "ab" * 16, "type": RESULT,
                   "status": STOPPED_CHECKPOINTED}
        worker.send_json(foreign)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        worker.send_json(stopped_result(assignment))
        ack = worker.receive_json()
        assert ack["type"] == ACK
        wait_messages(messages, 1)
        assert len(messages) == 1
        assert "operator_stop" in messages[0]
        assert "timed out" not in messages[0]
        phase_name, saved = pi_row(task["id"])
        assert phase_name == "stopped"
        assert saved["held_from"] == "submitted_stopped"
        assert saved["worker_checkpoint_kind"] == "stop"
        assert saved["run_id"] == assignment["run_id"]
        assert saved["request_id"] == assignment["request_id"]
        assert "durable_reserve" not in saved
        assert "stop_requested" not in saved
        assert "worker_timeout_checkpointed" not in saved
        deadline = time.monotonic() + 2
        while pi_worker_transport.pending is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pi_worker_transport.pending is None
        held = client.get(f"/api/tasks/{task['id']}").json()
        assert held["hold_reason"] == "operator_stop"
        assert "timed out" not in held["hold_reason"] and "timeout" not in held["hold_reason"]
        assert held["pi"]["stopping"] is False
        assert held["pi"]["controls"]["continue"] == {
            "enabled": True, "kind": "worker_stop_resume", "reason": None}
        assert held["pi"]["controls"]["restart"]["reason"] == "Use Continue to resume the stopped stage"
        assert held["pi"]["controls"]["cleanup"]["enabled"] is False
        assert "защищён" in held["pi"]["controls"]["cleanup"]["reason"]
        cleanup = client.post(f"/api/tasks/{task['id']}/pi/control",
                              json={"action": "cleanup", "checkpoint": held["pi"]["checkpoint"]})
        assert cleanup.status_code == 409
        assert "защищён" in cleanup.json()["detail"]
        wait(client, other, lambda view: view["pi"]["phase"] in {"dispatch", "submitted"})
        other_assignment = next_assignment(worker)
        assert other_assignment["task_id"] == other["id"]
        assert other_assignment["run_id"] != assignment["run_id"]
        time.sleep(0.2)
        assert sum("operator_stop" in message for message in messages) == 1
        assert not any("timed out" in message for message in messages)


def test_v2_stop_continue_reuses_run_and_renegotiates_accept(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        worker.send_json(stopped_result(assignment))
        assert worker.receive_json()["type"] == ACK
        held = phase(client, task, "stopped")
    assert held["pi"]["controls"]["continue"]["enabled"] is True
    harness.remote[task["branch_name"]] = FIRST
    drifted = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
    assert drifted.status_code == 409
    assert "branch exists" in drifted.json()["detail"]
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "stopped"
    harness.remote.pop(task["branch_name"])
    with connect() as conn:
        conn.execute("UPDATE tasks SET cleanup_pending=1 WHERE id=?", (task["id"],))
    blocked = client.post(f"/api/tasks/{task['id']}/pi/control",
                          json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
    assert blocked.status_code == 409
    assert "Очистка" in blocked.json()["detail"]
    with connect() as conn:
        conn.execute("UPDATE tasks SET cleanup_pending=0 WHERE id=?", (task["id"],))
    monkey_active = pi_worker_transport.active
    pi_worker_transport.active = lambda run_id: True
    try:
        active = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
    finally:
        pi_worker_transport.active = monkey_active
    assert active.status_code == 409
    assert "not settled" in active.json()["detail"]
    with capability_socket(client, "stop_checkpointed,timeout_checkpointed") as worker:
        async def race():
            return await asyncio.gather(
                pi_route.pi_workflow.control(task["id"], "continue", held["pi"]["checkpoint"]),
                pi_route.pi_workflow.control(task["id"], "continue", held["pi"]["checkpoint"]),
                return_exceptions=True,
            )

        results = client.portal.call(race)
        assert sum(isinstance(item, dict) and item.get("status") == "resumed" for item in results) == 1
        assert sum(isinstance(item, Exception) for item in results) == 1
        resume = next_assignment(worker)
        assert resume["run_id"] == assignment["run_id"]
        assert resume["prior_run"] == assignment["run_id"]
        assert resume["prior_request_id"] == assignment["request_id"]
        assert resume["request_id"] != assignment["request_id"]
        assert resume["accept"] == ["stop_checkpointed", "timeout_checkpointed"]
        resumed = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": resumed["pi"]["checkpoint"]}).status_code == 200
        second = worker.receive_json()
        assert second["type"] == PI_UNITY_STOP
        assert second["request_id"] == resume["request_id"]
        assert second["request_id"] != assignment["request_id"]


def test_v2_legacy_timeout_checkpoint_and_queued_resume_still_continue(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "timeout_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        worker.send_json({**correlation(assignment), "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                          "error": "Pi Unity phase timed out with a durable checkpoint", "reason": "timeout"})
        held = phase(client, task, "operator")
    phase_name, saved = pi_row(task["id"])
    assert phase_name == "operator"
    saved.pop("worker_checkpoint_kind", None)
    saved["worker_timeout_checkpointed"] = True
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(saved), task["id"]))
    legacy = client.get(f"/api/tasks/{task['id']}").json()
    assert legacy["pi"]["controls"]["continue"] == {
        "enabled": True, "kind": "worker_timeout_resume", "reason": None}
    assert client.post(f"/api/tasks/{task['id']}/pi/control",
                       json={"action": "continue", "checkpoint": legacy["pi"]["checkpoint"]}).status_code == 202
    with capability_socket(client, "timeout_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        resume = next_assignment(worker)
        assert resume["run_id"] == assignment["run_id"]
        assert resume["prior_request_id"] == assignment["request_id"]
        assert resume["request_id"] != assignment["request_id"]
        worker.send_json({**correlation(resume), "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                          "error": "again", "reason": "timeout"})
        again = phase(client, task, "operator")
    assert again["pi"]["controls"]["continue"]["enabled"] is False
    again_phase, again_state = pi_row(task["id"])
    assert again_phase == "operator"
    assert again_state.get("held_from") == "submitted"
    assert "worker_checkpoint_kind" not in again_state
    assert "worker_timeout_checkpointed" not in again_state
    assert "durable_reserve" not in again_state

    queued = create(client, "Legacy resume")
    phase(client, queued, "dispatch")
    wait(client, queued, lambda _: queued["id"] not in pi_route.pi_workflow.jobs)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (queued["id"],)).fetchone()[0])
        state["run_id"] = "1" * 32
        state["request_id"] = "2" * 32
        state["worker_timeout_resume"] = True
        state["worker_timeout_checkpointed"] = True
        conn.execute("UPDATE pi_tasks SET phase='dispatch', state=? WHERE task_id=?",
                     (json.dumps(state), queued["id"]))
    client.portal.call(pi_route.pi_workflow.recover)
    recovered_phase, recovered = pi_row(queued["id"])
    assert recovered_phase == "dispatch"
    assert recovered["worker_timeout_resume"] is True
    with capability_socket(client, "timeout_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        legacy_resume = next_assignment(worker)
    assert legacy_resume["task_id"] == queued["id"]
    assert legacy_resume["run_id"] == "1" * 32
    assert legacy_resume["prior_run"] == "1" * 32
    assert legacy_resume["prior_request_id"] == "2" * 32
    assert legacy_resume["request_id"] != "2" * 32


def test_v2_completed_terminal_wins_over_pending_stop(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        harness.remote[task["branch_name"]] = FIRST
        report(worker, assignment, FIRST)
        done = phase(client, task, "done")
    assert done["pi"]["phase"] == "done"
    assert done["hold_reason"] != "operator_stop"
    _, saved = pi_row(task["id"])
    assert "stop_requested" not in saved
    assert saved.get("worker_checkpoint_kind") != "stop"
    assert saved.get("held_from") != "submitted_stopped"


def test_v2_unconfirmed_stop_send_does_not_promise_continue(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        pending = pi_worker_transport.pending
        original = pending.socket.send_json
        attempts = []

        async def fail_stop(message):
            if isinstance(message, dict) and message.get("type") == PI_UNITY_STOP:
                attempts.append(message)
                raise RuntimeError("stop send failed")
            return await original(message)

        pending.socket.send_json = fail_stop
        failed = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
        assert failed.status_code == 409, failed.text
        assert "не подтверждена" in failed.json()["detail"]
        assert len(attempts) == 1
        view = client.get(f"/api/tasks/{task['id']}").json()
        assert view["pi"]["phase"] == "submitted"
        assert view["pi"]["stopping"] is False
        assert view["pi"]["controls"]["stop"]["reason"] == "Остановка не подтверждена: отправка STOP не удалась"
        assert view["pi"]["controls"]["continue"]["enabled"] is False
        assert view["pi"]["controls"]["continue"]["kind"] != "worker_stop_resume"
        assert task["id"] in pi_route.pi_workflow.jobs
        assert pi_worker_transport.pending is not None
        phase_name, saved = pi_row(task["id"])
        assert phase_name == "submitted"
        assert saved["durable_reserve"] == assignment["run_id"]
        assert saved.get("worker_checkpoint_kind") != "stop"
        repeat = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
        assert repeat.status_code == 409
        assert len(attempts) == 1
        assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["checkpoint"] == view["pi"]["checkpoint"]


def test_v2_disconnect_after_stop_request_keeps_reservation(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
    held = phase(client, task, "operator")
    assert held["pi"]["held_from"] == "submitted"
    assert held["pi"]["stopping"] is False
    assert held["pi"]["controls"]["continue"]["enabled"] is False
    assert "not confirmed" in held["hold_reason"]
    _, saved = pi_row(task["id"])
    assert saved["durable_reserve"] == assignment["run_id"]
    assert "stop_requested" not in saved
    assert saved.get("worker_checkpoint_kind") != "stop"
    client.portal.call(pi_route.pi_workflow.schedule)
    assert client.get(f"/api/tasks/{task['id']}").json()["pi"]["phase"] == "operator"
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        other = create(client, "Blocked")
        with connect() as conn:
            other_state = json.loads(conn.execute(
                "SELECT state FROM pi_tasks WHERE task_id=?", (other["id"],)).fetchone()[0])
            other_state["run_id"] = "9" * 32
            other_state.pop("request_id", None)
            other_state.pop("durable_reserve", None)
            conn.execute("UPDATE pi_tasks SET phase='submitted', state=? WHERE task_id=?",
                         (json.dumps(other_state), other["id"]))
        with pytest.raises(PiWorkerUncertain, match="reservation"):
            pi_route.pi_workflow.reserve_worker(other["id"], {"run_id": "9" * 32, "request_id": "8" * 32})
    finally:
        pi_route.pi_workflow.schedule = schedule


def test_v2_restart_during_pending_stop_ignores_a_late_result(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        client.portal.call(pi_route.pi_workflow.recover)
        recovered = client.get(f"/api/tasks/{task['id']}").json()
        assert recovered["pi"]["phase"] == "operator"
        assert recovered["pi"]["held_from"] == "submitted"
        assert recovered["pi"]["stopping"] is False
        assert "not confirmed" in recovered["hold_reason"]
        assert recovered["pi"]["controls"]["continue"]["enabled"] is False
        _, saved = pi_row(task["id"])
        assert saved["durable_reserve"] == assignment["run_id"]
        assert "stop_requested" not in saved
        replacement = "f" * 32
        with connect() as conn:
            saved["request_id"] = replacement
            conn.execute("UPDATE pi_tasks SET phase='submitted', state=? WHERE task_id=?",
                         (json.dumps(saved), task["id"]))
        worker.send_json(stopped_result(assignment))
        wait_job(task)
        assert pi_worker_transport.pending is not None
        assert pi_worker_transport.pending.ids["request_id"] == assignment["request_id"]
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        assert receive_json_if_ready(worker) is None
        phase_name, late = pi_row(task["id"])
        assert phase_name == "submitted"
        assert late["request_id"] == replacement
        assert late.get("worker_checkpoint_kind") != "stop"
        assert late.get("held_from") != "submitted_stopped"
        assert late["durable_reserve"] == assignment["run_id"]


def _assert_stop_resume_waiting(task_id, run_id, request_id):
    phase_name, saved = pi_row(task_id)
    assert phase_name == "dispatch"
    assert saved["run_id"] == run_id
    assert saved["request_id"] == request_id
    assert saved.get("worker_stop_resume") is True
    assert saved.get("held_from") != "submitted"
    return saved


def test_v2_stop_resume_waits_in_dispatch_for_a_compatible_slot(client, harness, monkeypatch):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        worker.send_json(stopped_result(assignment))
        assert worker.receive_json()["type"] == ACK
        held = phase(client, task, "stopped")
    prior_run, prior_request = assignment["run_id"], assignment["request_id"]

    with capability_socket(client, "timeout_checkpointed") as worker:
        continued = client.post(f"/api/tasks/{task['id']}/pi/control",
                                json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
        assert continued.status_code == 202, continued.text
        wait_job(task)
        _assert_stop_resume_waiting(task["id"], prior_run, prior_request)
        assert receive_json_if_ready(worker) is None

    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        other = create(client, "Reserved")
    finally:
        pi_route.pi_workflow.schedule = schedule
    with connect() as conn:
        other_state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (other["id"],)).fetchone()[0])
        other_state["run_id"] = "9" * 32
        other_state["request_id"] = "8" * 32
        other_state["durable_reserve"] = "9" * 32
        conn.execute("UPDATE pi_tasks SET phase='submitted', state=? WHERE task_id=?",
                     (json.dumps(other_state), other["id"]))
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        wait_job(task)
        _assert_stop_resume_waiting(task["id"], prior_run, prior_request)
        assert receive_json_if_ready(worker) is None
        # The pre-check above never calls reserve_worker. Force that path so a
        # PiWorkerUncertain from an occupied slot cannot drop the resume.
        original_ready = pi_route.pi_workflow._checkpoint_resume_ready
        original_reserve = pi_route.pi_workflow.reserve_worker
        reserved = []

        def counting_reserve(task_id, message):
            reserved.append(task_id)
            return original_reserve(task_id, message)

        monkeypatch.setattr(pi_route.pi_workflow, "_checkpoint_resume_ready", lambda *args, **kwargs: True)
        monkeypatch.setattr(pi_route.pi_workflow, "reserve_worker", counting_reserve)
        client.portal.call(pi_route.pi_workflow.schedule)
        wait_job(task)
        _assert_stop_resume_waiting(task["id"], prior_run, prior_request)
        assert receive_json_if_ready(worker) is None
        assert reserved == [task["id"]]
        monkeypatch.setattr(pi_route.pi_workflow, "_checkpoint_resume_ready", original_ready)
        monkeypatch.setattr(pi_route.pi_workflow, "reserve_worker", original_reserve)
    with connect() as conn:
        other_state.pop("durable_reserve", None)
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(other_state), other["id"]))
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        resume = next_assignment(worker)
    assert resume["run_id"] == prior_run
    assert resume["prior_run"] == prior_run
    assert resume["prior_request_id"] == prior_request
    assert resume["request_id"] != prior_request
    assert "stop_checkpointed" in resume["accept"]


def test_v2_control_stop_cancel_during_send_marks_uncertain(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        pending = pi_worker_transport.pending
        started = asyncio.Event()
        calls = []
        original = pending.socket.send_json

        async def block_stop(message):
            if isinstance(message, dict) and message.get("type") == PI_UNITY_STOP:
                calls.append(message)
                started.set()
                await asyncio.Event().wait()
            return await original(message)

        pending.socket.send_json = block_stop

        async def scenario():
            control = asyncio.create_task(
                pi_route.pi_workflow.control(task["id"], "stop", submitted["pi"]["checkpoint"]))
            await asyncio.wait_for(started.wait(), timeout=2)
            control.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(control, timeout=2)

        client.portal.call(scenario)
        phase_name, saved = pi_row(task["id"])
        assert phase_name == "submitted"
        assert saved["stop_requested"] is True
        assert saved["stop_uncertain"] is True
        assert saved["durable_reserve"] == assignment["run_id"]
        assert saved.get("worker_checkpoint_kind") != "stop"
        assert task["id"] in pi_route.pi_workflow.jobs
        assert pi_worker_transport.pending is not None
        assert len(calls) == 1
        view = client.get(f"/api/tasks/{task['id']}").json()
        assert view["pi"]["stopping"] is False
        assert view["pi"]["controls"]["continue"]["enabled"] is False
        assert view["pi"]["controls"]["continue"]["kind"] != "worker_stop_resume"
        repeat = client.post(f"/api/tasks/{task['id']}/pi/control",
                             json={"action": "stop", "checkpoint": view["pi"]["checkpoint"]})
        assert repeat.status_code == 409
        assert len(calls) == 1
        assert receive_json_if_ready(worker) is None


def test_v2_stop_resume_timeout_offers_one_timeout_continue(client, harness):
    task = create(client)
    phase(client, task, "dispatch")
    with capability_socket(client, "stop_checkpointed,timeout_checkpointed") as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = next_assignment(worker)
        submitted = wait(client, task, lambda view: view["pi"]["controls"]["stop"]["enabled"] is True)
        assert client.post(f"/api/tasks/{task['id']}/pi/control",
                           json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]}).status_code == 200
        assert worker.receive_json()["type"] == PI_UNITY_STOP
        worker.send_json(stopped_result(assignment))
        assert worker.receive_json()["type"] == ACK
        held = phase(client, task, "stopped")
    with connect() as conn:
        _, saved = pi_row(task["id"])
        saved["pi_session"] = {
            "id": "11111111-1111-4111-8111-111111111111",
            "scratch": "/tmp/orchestrator-pi-test",
            "phase": "submitted",
        }
        conn.execute("UPDATE pi_tasks SET state=? WHERE task_id=?", (json.dumps(saved), task["id"]))
    held = client.get(f"/api/tasks/{task['id']}").json()
    assert held["pi"]["controls"]["continue"]["kind"] == "worker_stop_resume"
    with capability_socket(client, "stop_checkpointed,timeout_checkpointed") as worker:
        continued = client.post(f"/api/tasks/{task['id']}/pi/control",
                                json={"action": "continue", "checkpoint": held["pi"]["checkpoint"]})
        assert continued.status_code == 202, continued.text
        resume = next_assignment(worker)
        assert resume["run_id"] == assignment["run_id"]
        assert resume["prior_request_id"] == assignment["request_id"]
        assert "stop_checkpointed" in resume["accept"]
        assert "timeout_checkpointed" in resume["accept"]
        worker.send_json({**correlation(resume), "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                          "error": "Pi Unity phase timed out with a durable checkpoint", "reason": "timeout"})
        timed = phase(client, task, "operator")
        deadline = time.monotonic() + 2
        while pi_worker_transport.pending is not None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pi_worker_transport.pending is None
    assert timed["pi"]["held_from"] == "submitted_timeout"
    assert timed["pi"]["controls"]["continue"] == {
        "enabled": True, "kind": "worker_timeout_resume", "reason": None}
    _, timed_state = pi_row(task["id"])
    assert timed_state["worker_checkpoint_kind"] == "timeout"
    assert timed_state.get("pi_session", {}).get("id") == "11111111-1111-4111-8111-111111111111"
    with capability_socket(client, "stop_checkpointed,timeout_checkpointed") as worker:
        again = client.post(f"/api/tasks/{task['id']}/pi/control",
                            json={"action": "continue", "checkpoint": timed["pi"]["checkpoint"]})
        assert again.status_code == 202, again.text
        second = next_assignment(worker)
        assert second["prior_request_id"] == resume["request_id"]
        assert "timeout_checkpointed" in second["accept"]
        worker.send_json({**correlation(second), "type": RESULT, "status": TIMEOUT_CHECKPOINTED,
                          "error": "again", "reason": "timeout"})
        exhausted = phase(client, task, "operator")
    assert exhausted["pi"]["controls"]["continue"]["enabled"] is False
    assert exhausted["pi"]["controls"]["continue"]["kind"] != "worker_timeout_resume"
    exhausted_phase, exhausted_state = pi_row(task["id"])
    assert exhausted_phase == "operator"
    assert exhausted_state.get("held_from") == "submitted"
    assert "worker_checkpoint_kind" not in exhausted_state
    assert "worker_timeout_checkpointed" not in exhausted_state


def test_sanitize_worker_text_redacts_token_forms():
    from app.pi_worker_protocol import sanitize_worker_text
    assert sanitize_worker_text("access_token=SECRET") == "access_token=[redacted]"
    assert sanitize_worker_text("X_token=SECRET") == "X_token=[redacted]"
    assert "SECRET" not in sanitize_worker_text("?a=1&token=SECRET&b=2")
    assert sanitize_worker_text("?a=1&token=SECRET&b=2") == "?a=1&token=[redacted]&b=2"
    assert "def" not in sanitize_worker_text("token=abc def")


def test_uncertain_terminal_persists_sanitized_worker_error(client, harness):
    task = create(client)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])
    state.update(run_id="1" * 32, request_id="2" * 32)
    with connect() as conn:
        conn.execute("UPDATE pi_tasks SET phase='submitted', state=? WHERE task_id=?",
                     (json.dumps(state), task["id"]))
        pi_route.pi_workflow._apply_worker_terminal(
            conn, task["id"], state,
            {"status": "uncertain", "error": "push failed token=SECRET"},
            {"run_id": state["run_id"], "request_id": state["request_id"]}, None)
    _, saved = pi_row(task["id"])
    assert saved["worker_error"] == "push failed token=[redacted]"
    assert "SECRET" not in saved["worker_error"]


def test_resume_refusal_is_logged(client, harness, caplog):
    task = create(client)
    with caplog.at_level("WARNING"):
        result = client.post(f"/api/tasks/{task['id']}/pi/resume", json={"retry_worker": True})
    assert result.status_code == 409
    assert "Pi resume refused" in caplog.text
    assert f"task_id={task['id']}" in caplog.text
    assert result.json()["detail"] in caplog.text


def test_retry_worker_drops_stale_failure_and_logs_unreleased_slot(client, harness, monkeypatch, caplog):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        run_id = "1" * 32
        with connect() as conn:
            state = legacy_v2_retry_state(run_id)
            state["worker_failure_reason"] = "unknown"
            state["worker_error"] = "Pi Unity phase failed: prepare: RuntimeError: Pi worktree is dirty"
            state["worker_timeout_resume"] = True
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?",
                         (json.dumps(state), task["id"]))
        other = object()
        pi_worker_transport.socket = other
        pi_worker_transport.guarded = True
        pi_worker_transport.pending = SimpleNamespace(
            socket=other,
            ids={"run_id": "9" * 32, "request_id": "8" * 32},
            abandoned=False,
            message=None,
            result=SimpleNamespace(done=lambda: False),
        )
        with caplog.at_level("INFO"):
            result = client.post(f"/api/tasks/{task['id']}/pi/resume",
                                 json={"run_id": run_id, "retry_worker": True})
        assert result.status_code == 202, result.text
        assert pi_worker_transport.pending.ids["run_id"] == "9" * 32
        assert "worker slot not released" in caplog.text
        assert f"task_id={task['id']}" in caplog.text
        succeeded = [record.message for record in caplog.records if record.message.startswith("Pi resume succeeded")]
        assert succeeded == [f"Pi resume succeeded task_id={task['id']} old_run_id={run_id}"]
    finally:
        pi_route.pi_workflow.schedule = schedule
    phase_name, saved = pi_row(task["id"])
    assert phase_name == "dispatch"
    assert "worker_failure_reason" not in saved
    assert "worker_error" not in saved
    assert "worker_timeout_resume" not in saved
    assert "durable_reserve" not in saved
    assert "request_id" not in saved
    assert pi_route.pi_workflow._dispatch_block_reason(task["id"], saved) == "pending occupied"


def test_retry_does_not_drop_a_live_same_run_slot(client, harness):
    schedule = pi_route.pi_workflow.schedule
    pi_route.pi_workflow.schedule = lambda: None
    try:
        task = create(client)
        run_id = "1" * 32
        with connect() as conn:
            conn.execute("UPDATE pi_tasks SET phase='operator', state=? WHERE task_id=?",
                         (json.dumps(legacy_v2_retry_state(run_id)), task["id"]))
        pending = SimpleNamespace(
            socket=object(),
            ids={"run_id": run_id, "request_id": "2" * 32},
            abandoned=False,
            message=None,
            result=SimpleNamespace(done=lambda: False),
        )
        pi_worker_transport.pending = pending
        result = client.post(f"/api/tasks/{task['id']}/pi/resume",
                             json={"run_id": run_id, "retry_worker": True})
        assert result.status_code == 409, result.text
        assert pi_worker_transport.pending is pending
    finally:
        pi_route.pi_workflow.schedule = schedule


def test_release_settled_keeps_undurable_and_other_run_slots():
    run_id = "1" * 32
    undurable = SimpleNamespace(
        ids={"run_id": run_id, "request_id": "2" * 32},
        abandoned=True,
        message={"status": "failed", "error": "not durable"},
        result=SimpleNamespace(done=lambda: False),
    )
    pi_worker_transport.pending = undurable
    assert pi_worker_transport.release_settled(run_id) is False
    assert pi_worker_transport.pending is undurable
    undurable.result = SimpleNamespace(done=lambda: True)
    assert pi_worker_transport.release_settled("9" * 32) is False
    assert pi_worker_transport.pending is undurable
    assert pi_worker_transport.release_settled(run_id) is True
    assert pi_worker_transport.pending is None


DIRTY_SECRET = "ghp_SENTINELTOKEN"
DIRTY_ERROR = (
    "Pi Unity phase failed: prepare: RuntimeError: Pi worktree is dirty\n"
    f"\x1b[31mtoken={DIRTY_SECRET} https://user:{DIRTY_SECRET}@github.com/owner/unity\x07"
)


@pytest.mark.parametrize("reason", [None, "duration", "unknown"])
def test_failed_terminal_notifies_sanitized_worker_error(client, harness, monkeypatch, caplog, reason):
    task = create(client)
    notes = []
    monkeypatch.setattr(
        pi_route.pi_workflow, "queue_notification",
        lambda task_id, event, **kwargs: notes.append((task_id, event, kwargs)),
    )
    phase(client, task, "dispatch")
    payload = {"type": "PI_UNITY_RESULT", "status": "failed", "error": DIRTY_ERROR}
    if reason is not None:
        payload["reason"] = reason
    with socket(client) as worker:
        client.portal.call(pi_route.pi_workflow.schedule)
        assignment = worker.receive_json()
        with caplog.at_level("WARNING"):
            worker.send_json({**correlation(assignment), **payload})
            held = phase(client, task, "operator")
    assert held["pi"]["worker_failure_reason"] == "unknown"
    assert "Pi worktree is dirty" in held["pi"]["worker_error"]
    assert DIRTY_SECRET not in held["pi"]["worker_error"]
    assert "\x1b" not in held["pi"]["worker_error"]
    assert DIRTY_SECRET not in caplog.text
    assert "Pi worker failed" in caplog.text
    assert notes and notes[0][1] == "operator"
    assert DIRTY_SECRET not in notes[0][2]["reason"]
    assert "Pi worktree is dirty" in notes[0][2]["reason"]


def test_dispatch_fallbacks_persist_sanitized_dispatch_error(client, harness, monkeypatch):
    task = create(client)
    phase(client, task, "dispatch")
    wait(client, task, lambda _: task["id"] not in pi_route.pi_workflow.jobs)
    with connect() as conn:
        state = json.loads(conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task["id"],)).fetchone()[0])

    async def unavailable(**kwargs):
        raise PiWorkerUnavailable("No idle worker token=sentinel-secret")

    monkeypatch.setattr(pi_worker_transport, "run", unavailable)
    asyncio.run(pi_route.pi_workflow.dispatch_v2(
        {"id": task["id"], "branch_name": task["branch_name"]}, dict(state)))
    phase_name, saved = pi_row(task["id"])
    assert phase_name == "dispatch"
    assert "sentinel-secret" not in saved["dispatch_error"]
    assert "token=[redacted]" in saved["dispatch_error"]

    async def exploded(**kwargs):
        raise RuntimeError("hold failed token=sentinel-secret")

    monkeypatch.setattr(pi_worker_transport, "run", exploded)
    asyncio.run(pi_route.pi_workflow.dispatch_v2(
        {"id": task["id"], "branch_name": task["branch_name"]}, dict(saved)))
    phase_name, held = pi_row(task["id"])
    assert phase_name == "operator"
    assert held.get("held_from") == "submitted"
    assert "sentinel-secret" not in held["dispatch_error"]
    assert "token=[redacted]" in held["dispatch_error"]


def test_dropped_connection_does_not_block_a_new_dispatch():
    async def scenario():
        socket = AsyncMock()
        assert pi_worker_transport.attach(socket, guarded=True)
        call = dict(run_id="a" * 32, task_id=1, branch_name="Agent-Orchestrator/task-1",
                    approved_plan="plan", review_notes="")
        task = asyncio.create_task(pi_worker_transport.run(**call, timeout=5))
        await asyncio.sleep(0)
        pi_worker_transport.detach(socket)
        with pytest.raises(PiWorkerUncertain):
            await task
        assert pi_worker_transport.pending is None
        assert pi_worker_transport.active(call["run_id"]) is False
        assert pi_worker_transport.attach(AsyncMock(), guarded=True)
        assert pi_route.pi_workflow._dispatch_ready(1, {}) is True

    asyncio.run(scenario())
