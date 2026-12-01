import asyncio
import io
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app import pi_route
from app.config import settings
from app.database import connect
from app.main import dispatcher
from app.pi_worker_protocol import RESULT, ROSTER, SUBPROTOCOL, correlation
from app.pi_worker_transport import pi_worker_transport

REPO = "https://github.com/Owner/Unity.git"
MAIN, FIRST, SECOND = (letter * 40 for letter in "abc")


@pytest.fixture()
def harness(client, monkeypatch):
    monkeypatch.setattr(settings, "pi_enabled", True)
    monkeypatch.setattr(settings, "pi_command", [sys.executable, str(Path(__file__).with_name("fake_pi_route.py").resolve())])
    monkeypatch.setattr(settings, "pi_model", "fake/model")
    monkeypatch.setattr(settings, "pi_timeout", 8)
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


def report(worker, assignment, sha):
    worker.send_json({**correlation(assignment), "type": RESULT, "status": "completed", "sha": sha,
                      "summary": "implemented", "unity": "compiled"})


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
        submitted = wait(client, task, lambda view: view["pi"]["phase"] == "submitted")
        controls = submitted["pi"]["controls"]
        assert controls["stop"]["enabled"] is False
        assert "cancel is unavailable" in controls["stop"]["reason"]
        assert controls["restart"]["enabled"] is False
        assert controls["continue"]["enabled"] is False
        stale_resp = client.post(f"/api/tasks/{task['id']}/pi/control",
                                 json={"action": "stop", "checkpoint": stale})
        assert stale_resp.status_code == 409
        assert "Checkpoint changed" in stale_resp.json()["detail"]
        fresh_resp = client.post(f"/api/tasks/{task['id']}/pi/control",
                                 json={"action": "stop", "checkpoint": submitted["pi"]["checkpoint"]})
        assert fresh_resp.status_code == 409
        assert "Stop is not available" in fresh_resp.json()["detail"]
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
