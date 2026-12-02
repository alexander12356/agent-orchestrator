import asyncio
import os
import sys
from pathlib import Path

import pytest

from pi_adapter import ActiveAgent, PiConfig, PiError, PiResult, RootSnapshot, Subagent, SubagentUsage, run_pi


FAKE_PI = Path(__file__).resolve().with_name("fake_pi.py")
PROMPT = "Line 1\nЮнити \u2028 Line 2"


@pytest.fixture
def checkout(tmp_path):
    checkout = tmp_path / "checkout with spaces"
    checkout.mkdir()
    (checkout / "checkout-marker").touch()
    return checkout


def run(checkout, mode, **kwargs):
    config = PiConfig(command=(sys.executable, str(FAKE_PI), mode),
                      aliases={"custom": "fake/model"}, default_alias="custom",
                      timeout=0.5 if mode == "timeout" else 10, shutdown_timeout=0.5)
    return asyncio.run(run_pi(checkout, PROMPT, config=config, **kwargs))


def test_pi_config_generic_deadline_stays_900():
    assert PiConfig().timeout == 900
    assert PiConfig().shutdown_timeout == 5


def test_run_settles_and_streams_roster(checkout):
    rosters = []
    result = run(checkout, "ok", on_active_agents=rosters.append)
    assert rosters == [(), (ActiveAgent("a", "scout"), ActiveAgent("b", "auditor", "a")), ()]
    assert (result.disposition, result.text, result.stop_reason, result.error,
            result.active_agents, result.subagents, result.session_id) == \
        ("started", "Готово\u2028!", "stop", None, (), None, None)
    assert result.root == RootSnapshot(
        status="completed", model="fake/model", thinking="medium", requested_thinking="medium",
        completed_at=1733234401000, usage=SubagentUsage(30, 5, 4, 3, 42, "terminal"))


def test_handled_without_roster_or_settlement(checkout):
    assert run(checkout, "handled") == PiResult("handled", "", None, None, None)


def test_run_streams_revisioned_subagent_metrics(checkout):
    snapshots = []
    result = run(checkout, "metrics", on_subagents=snapshots.append)
    expected = (
        Subagent("a", "scout", status="running", depth=1, model="fake/model", thinking="medium",
                 usage=SubagentUsage(20, 4, 3, 2, 29, "messages")),
        Subagent("b", "auditor", parent_id="a", status="completed", depth=1, model="fake/model",
                 thinking="low", usage=SubagentUsage(5, 1, 0, 0, 6, "terminal")),
        Subagent("c", "worker", status="failed", depth=1),
    )
    assert result.subagents == expected
    assert snapshots[-1] == expected
    assert result.active_agents == ()


def test_root_snapshot_is_own_final_assistant_usage(checkout):
    result = run(checkout, "metrics")
    assert result.root == RootSnapshot(
        status="completed", model="fake/model", thinking="medium", requested_thinking="medium",
        completed_at=1733234401000, usage=SubagentUsage(30, 5, 4, 3, 42, "terminal"))


def test_root_snapshot_streams_and_deduplicates_updates(checkout):
    snapshots = []
    result = run(checkout, "root", on_root_snapshot=snapshots.append)
    assert result.root == RootSnapshot(
        status="completed", model="fake/model", thinking="medium", requested_thinking="medium",
        started_at=111, completed_at=1733234401000,
        usage=SubagentUsage(30, 5, 4, 3, 42, "terminal"))
    assert snapshots[-1] == result.root
    running_16 = RootSnapshot(status="running", model="fake/model", thinking="medium",
                              requested_thinking="medium", started_at=111,
                              usage=SubagentUsage(10, 2, 3, 1, 16, "messages"))
    assert snapshots.count(running_16) == 1  # the duplicate message_update did not re-emit


def test_handled_has_no_root_snapshot(checkout):
    assert run(checkout, "handled").root is None


@pytest.mark.parametrize("mode,reason,error", [
    ("provider", "error", "provider failure"), ("aborted", "aborted", None),
])
def test_model_failures_are_structured(checkout, mode, reason, error):
    result = run(checkout, mode)
    assert (result.stop_reason, result.error) == (reason, error)


@pytest.mark.parametrize("mode,error", [
    ("exit", "fake startup failure"), ("invalid", "Invalid Pi RPC"),
    ("rejected", "prompt failed: rejected"), ("timeout", "deadline exceeded"),
    ("shutdown", "did not shut down"),
])
def test_transport_failures(checkout, mode, error):
    with pytest.raises(PiError, match=error):
        run(checkout, mode)


def test_timeout_signal_is_exact_and_bounded_for_cleanup(checkout):
    import time

    started = time.monotonic()
    with pytest.raises(PiError, match="deadline exceeded") as error:
        run(checkout, "timeout")
    assert error.value.reason == "timeout"
    assert time.monotonic() - started < 5


def test_unknown_alias_rejected_before_launch(checkout):
    with pytest.raises(ValueError, match="Unknown Pi model alias"):
        run(checkout, "ok", alias="missing")


def test_persisted_session_can_be_resumed(checkout):
    session = "11111111-1111-4111-8111-111111111111"
    assert run(checkout, "ok", persist_session=True).session_id == session
    assert run(checkout, "ok", session_id=session).session_id == session


def test_invalid_session_is_rejected_before_launch(checkout):
    with pytest.raises(ValueError, match="Invalid Pi session id"):
        run(checkout, "ok", session_id="../session")
    with pytest.raises(ValueError, match="does not start a new session"):
        run(checkout, "ok", session_id="11111111-1111-4111-8111-111111111111", persist_session=True)


def test_run_pi_starts_a_new_session_when_requested(checkout, monkeypatch):
    real_exec = asyncio.create_subprocess_exec
    captured = {}

    async def capture_exec(*args, **kwargs):
        captured["kwargs"] = kwargs
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_exec)
    run(checkout, "ok", new_session=True)
    assert captured["kwargs"]["start_new_session"] is (os.name == "posix")


def test_run_pi_reports_process_start_and_session_callbacks(checkout):
    process = {}
    session = {}
    result = run(
        checkout, "ok", persist_session=True, new_session=True,
        on_process_start=lambda pid, pgid: process.update(pid=pid, pgid=pgid),
        on_session=lambda session_id: session.update(id=session_id),
    )
    assert result.session_id == "11111111-1111-4111-8111-111111111111"
    assert session["id"] == result.session_id
    assert isinstance(process["pid"], int)
    if os.name == "posix":
        assert process["pgid"] == process["pid"]
    else:
        assert process["pgid"] is None


@pytest.mark.skipif(os.name != "posix", reason="posix-only")
def test_run_pi_kills_the_process_group_on_posix_shutdown(checkout):
    config = PiConfig(command=(sys.executable, str(FAKE_PI), "group"),
                      aliases={"custom": "fake/model"}, default_alias="custom",
                      timeout=2.0, shutdown_timeout=0.5)
    with pytest.raises(PiError, match="deadline exceeded") as error:
        asyncio.run(run_pi(checkout, PROMPT, config=config, new_session=True))
    assert error.value.reason == "timeout"
    child_pid = int((checkout / "group-child-pid").read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.skipif(os.name != "posix", reason="posix-only")
def test_run_pi_timeout_stops_the_whole_group(checkout):
    observed = {}
    config = PiConfig(command=(sys.executable, str(FAKE_PI), "group"),
                      aliases={"custom": "fake/model"}, default_alias="custom",
                      timeout=2.0, shutdown_timeout=0.5)

    def on_process_start(pid, pgid):
        observed["pid"] = pid
        observed["pgid"] = pgid

    with pytest.raises(PiError, match="deadline exceeded"):
        asyncio.run(run_pi(checkout, PROMPT, config=config, new_session=True,
                           on_process_start=on_process_start))
    child_pid = int((checkout / "group-child-pid").read_text(encoding="utf-8"))
    assert observed["pgid"] == observed["pid"]
    for pid in (observed["pid"], child_pid):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
