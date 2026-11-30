import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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
            posts.append(dict(draft=True, state="open", html_url="https://github.com/owner/unity/pull/1",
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


def create(client, title="Happy"):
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


@pytest.mark.parametrize("title", ["Happy", "Revise"])
def test_model_worker_review_and_draft_pr(client, harness, title):
    task = create(client, title)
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
    task = create(client, "Question")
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


def test_disconnect_holds_and_present_remote_head_does_not_retry(client, harness):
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
    task = create(client)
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
    task = create(client)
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
