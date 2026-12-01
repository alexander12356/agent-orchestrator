import asyncio
import sys
from pathlib import Path

import pytest

from pi_adapter import ActiveAgent, PiConfig, PiError, PiResult, Subagent, SubagentUsage, run_pi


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


def test_run_settles_and_streams_roster(checkout):
    rosters = []
    result = run(checkout, "ok", on_active_agents=rosters.append)
    assert rosters == [(), (ActiveAgent("a", "scout"), ActiveAgent("b", "auditor", "a")), ()]
    assert result == PiResult("started", "Готово\u2028!", "stop", None, ())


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
