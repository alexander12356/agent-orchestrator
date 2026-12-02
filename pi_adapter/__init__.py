"""One-prompt Pi RPC adapter shared by the server and local worker."""

import asyncio
import json
import os
import re
import signal
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping


class PiError(RuntimeError):
    """Process or RPC protocol failure (as opposed to a model result).

    ``reason`` is an optional sanitized signal (``"timeout"``) so callers never
    have to parse a human-readable duration or diagnostics to classify a run.
    """

    def __init__(self, message: str, *, reason: str | None = None):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ActiveAgent:
    id: str
    type: str
    parent_id: str | None = None


@dataclass(frozen=True)
class SubagentUsage:
    input: int
    output: int
    cache_read: int
    cache_write: int
    total_tokens: int
    source: str | None = None  # "messages" while running, "terminal" on completion


@dataclass(frozen=True)
class Subagent:
    id: str
    type: str
    parent_id: str | None = None
    status: str | None = None
    depth: int | None = None
    model: str | None = None
    thinking: str | None = None
    requested_thinking: str | None = None
    started_at: int | None = None
    completed_at: int | None = None
    usage: SubagentUsage | None = None


@dataclass(frozen=True)
class RootSnapshot:
    """The parent Pi's own telemetry for one run (children excluded)."""

    status: str | None = None
    model: str | None = None
    thinking: str | None = None
    requested_thinking: str | None = None
    started_at: int | None = None
    completed_at: int | None = None
    usage: SubagentUsage | None = None


@dataclass(frozen=True)
class PiResult:
    disposition: str
    text: str
    stop_reason: str | None
    error: str | None
    # None means no roster was reported; () means available but empty.
    active_agents: tuple[ActiveAgent, ...] | None
    session_id: str | None = None
    # None means no subagent ledger was reported; () means available but empty.
    subagents: tuple[Subagent, ...] | None = None
    # None means the parent snapshot was unavailable; otherwise the run's own telemetry.
    root: RootSnapshot | None = None


@dataclass(frozen=True)
class PiConfig:
    command: tuple[str, ...] = ("pi",)
    aliases: Mapping[str, str] = field(
        default_factory=lambda: {"balanced": "openai-codex/gpt-6.2-sol"}
    )
    default_alias: str = "balanced"
    timeout: float = 900
    shutdown_timeout: float = 5
    subagent_status: bool = True


_STATUS_KEY = "orchestrator.subagents.v1"
_SUBAGENT_STATUS_KEY = "orchestrator.subagents.v2"
_BRIDGE = Path(__file__).resolve().with_name("subagent_status.ts")
_UNITY_TOOL = Path(__file__).resolve().with_name("unity_tool.ts")
_UNITY_REQUEST = "orchestrator.unity.run.v1"
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def valid_pi_session_id(value) -> str | None:
    """Return ``value`` when it is a valid Pi session UUID, else ``None``."""
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def _parse_int(value):
    return value if type(value) is int and value >= 0 else None


def _parse_str(value):
    return value if isinstance(value, str) and value else None


def _parse_model(value):
    if isinstance(value, dict):
        for key in ("id", "name"):
            parsed = _parse_str(value.get(key))
            if parsed:
                return parsed
    return None


def _parse_usage(value):
    if not isinstance(value, dict):
        return None
    fields = {}
    for source_key, target_key in (
        ("input", "input"), ("output", "output"), ("cacheRead", "cache_read"),
        ("cacheWrite", "cache_write"), ("totalTokens", "total_tokens"),
    ):
        parsed = _parse_int(value.get(source_key))
        if parsed is None:
            return None
        fields[target_key] = parsed
    return SubagentUsage(**fields)


def _parse_subagent(value):
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not isinstance(value.get("type"), str):
        raise ValueError("Invalid subagent fields")
    parent_id = value.get("parentAgentId")
    if parent_id is not None and not isinstance(parent_id, str):
        raise ValueError("Invalid subagent parent")
    status = value.get("status")
    if status is not None and status not in ("running", "completed", "failed"):
        raise ValueError("Invalid subagent status")
    model = value.get("model")
    thinking = value.get("thinking")
    requested_thinking = value.get("requestedThinking")
    for field in (model, thinking, requested_thinking):
        if field is not None and not isinstance(field, str):
            raise ValueError("Invalid subagent model/thinking")
    usage = _parse_usage(value.get("usage"))
    usage_source = value.get("usageSource")
    if usage_source is not None and usage_source not in ("messages", "terminal"):
        raise ValueError("Invalid subagent usage source")
    if usage is not None and usage_source is not None:
        usage = replace(usage, source=usage_source)
    return Subagent(
        id=value["id"],
        type=value["type"],
        parent_id=parent_id,
        status=status,
        depth=_parse_int(value.get("depth")),
        model=model,
        thinking=thinking,
        requested_thinking=requested_thinking,
        started_at=_parse_int(value.get("startedAt")),
        completed_at=_parse_int(value.get("completedAt")),
        usage=usage,
    )


async def run_pi(
    checkout: str | Path,
    prompt: str,
    *,
    config: PiConfig | None = None,
    alias: str | None = None,
    on_active_agents: Callable[[tuple[ActiveAgent, ...]], None] | None = None,
    on_subagents: Callable[[tuple[Subagent, ...]], None] | None = None,
    on_root_snapshot: Callable[[RootSnapshot], None] | None = None,
    on_unity_request: Callable[[], Awaitable[str]] | None = None,
    session_id: str | None = None,
    persist_session: bool = False,
    containment_id: str | None = None,
    new_session: bool = False,
    on_process_start: Callable[[int, int | None], None] | None = None,
    on_session: Callable[[str], None] | None = None,
) -> PiResult:
    """Run in a trusted checkout. Roster callbacks are synchronous and must not block.

    The default is ephemeral. ``persist_session`` keeps a Pi session file so a later
    call can pass that ``session_id`` and continue the same conversation.

    ``new_session=True`` starts Pi in its own POSIX session (``start_new_session``),
    so ``pid == pgid == sid``; ``on_process_start(pid, pgid)`` is called immediately
    after spawn (``pgid=None`` on Windows and when no new session was requested).
    ``on_session(session_id)`` is called once ``persist_session=True`` produced a
    validated session id.

    On Windows, ``containment_id`` is the name of a pre-created Job Object owned by
    the caller. Pi is launched through a trusted helper that assigns it to that job
    before it executes, so a timeout can be verifiably contained and stopped.
    """
    config = config or PiConfig()
    selected = config.default_alias if alias is None else alias
    model = config.aliases.get(selected)
    if not model:
        raise ValueError(f"Unknown Pi model alias: {selected!r}")
    if not config.command or config.timeout <= 0 or config.shutdown_timeout <= 0:
        raise ValueError("Pi command and positive deadlines are required")
    if session_id is not None and persist_session:
        raise ValueError("Pi session resume does not start a new session")
    if session_id is not None and not _SESSION_ID.fullmatch(session_id):
        raise ValueError("Invalid Pi session id")
    session_args = ["--session", session_id] if session_id else ([] if persist_session else ["--no-session"])
    args = [*config.command, "--mode", "rpc", *session_args, "--model", model]
    if config.subagent_status:
        args.extend(("--extension", str(_BRIDGE)))
    if on_unity_request is not None:
        args.extend(("--extension", str(_UNITY_TOOL)))
    launch_args = args
    if os.name == "nt" and containment_id:
        launcher = Path(__file__).resolve().with_name("pi_job_launcher.py")
        launch_args = [sys.executable, str(launcher), containment_id, *args]
    try:
        process = await asyncio.create_subprocess_exec(
            *launch_args, cwd=Path(checkout).resolve(strict=True),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
            start_new_session=os.name == "posix" and new_session,
        )
    except OSError as exc:
        raise PiError(f"Cannot start Pi: {exc}") from exc
    pgid = None
    if os.name == "posix" and new_session:
        try:
            pgid = os.getpgid(process.pid)
        except ProcessLookupError:
            pgid = process.pid

    def _force_kill():
        if os.name == "posix" and new_session and pgid is not None:
            if pgid > 1 and pgid != os.getpgrp():
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            return
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    if on_process_start is not None:
        try:
            on_process_start(process.pid, pgid)
        except Exception:
            _force_kill()
            raise
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    diagnostics = bytearray()
    roster: tuple[ActiveAgent, ...] | None = None
    subagents: tuple[Subagent, ...] | None = None
    subagent_revision = -1
    root: RootSnapshot | None = None
    last_root_snapshot: RootSnapshot | None = None
    requested_thinking: str | None = None
    state_model: str | None = None
    message_baseline: int | None = None

    def set_root(snapshot: RootSnapshot | None) -> None:
        nonlocal root, last_root_snapshot
        root = snapshot
        if on_root_snapshot is not None and snapshot is not None and snapshot != last_root_snapshot:
            on_root_snapshot(snapshot)
            last_root_snapshot = snapshot

    async def read_stderr():
        while chunk := await stderr.read(4096):
            diagnostics.extend(chunk)
            del diagnostics[:-8192]

    async def send(record):
        stdin.write(json.dumps(record).encode("utf-8") + b"\n")
        await stdin.drain()

    tool_request: asyncio.Task | None = None

    async def reply_to_tool(request_id: str):
        assert on_unity_request is not None
        value = await on_unity_request()
        await send({"type": "extension_ui_response", "id": request_id, "value": value})

    async def read():
        nonlocal roster, tool_request, subagents, subagent_revision, root, last_root_snapshot, requested_thinking
        try:
            line = await stdout.readline()
            if not line:
                raise PiError("Pi closed stdout before completing RPC")
            record = json.loads(line.decode("utf-8"))
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise ValueError("Expected a typed JSON object")
        except ValueError as exc:
            raise PiError("Invalid Pi RPC record") from exc
        if record["type"] == "message_start":
            message = record.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                base = root or RootSnapshot()
                set_root(replace(base, status="running",
                                 model=_parse_str(message.get("model")) or _parse_str(message.get("responseModel")) or state_model or base.model,
                                 thinking=_parse_str(message.get("thinkingLevel")) or _parse_str(message.get("providerThinkingLevel")) or base.thinking,
                                 requested_thinking=requested_thinking,
                                 started_at=_parse_int(message.get("timestamp")) or base.started_at))
        elif record["type"] == "message_update":
            usage = _parse_usage(record.get("usage"))
            if usage is not None:
                base = root or RootSnapshot()
                set_root(replace(base, status="running", requested_thinking=requested_thinking,
                                 usage=replace(usage, source="messages")))
        elif record["type"] == "message_end":
            message = record.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                usage = _parse_usage(message.get("usage"))
                base = root or RootSnapshot()
                set_root(replace(base, status="running",
                                 model=_parse_str(message.get("model")) or _parse_str(message.get("responseModel")) or state_model or base.model,
                                 thinking=_parse_str(message.get("thinkingLevel")) or _parse_str(message.get("providerThinkingLevel")) or base.thinking,
                                 requested_thinking=requested_thinking,
                                 started_at=base.started_at or _parse_int(message.get("timestamp")),
                                 usage=replace(usage, source="terminal") if usage is not None else base.usage))
        if record["type"] == "extension_ui_request":
            method = record.get("method")
            if (on_unity_request is not None and tool_request is None and method == "input"
                    and record.get("title") == _UNITY_REQUEST and isinstance(record.get("id"), str)):
                tool_request = asyncio.create_task(reply_to_tool(record["id"]))
            elif method in ("select", "confirm", "input", "editor"):
                # Headless clients must not auto-approve trust or other dialogs.
                await send({"type": "extension_ui_response", "id": record["id"], "cancelled": True})
            if method == "setStatus" and record.get("statusKey") == _STATUS_KEY:
                try:
                    rows = json.loads(record["statusText"])
                    if not isinstance(rows, list):
                        raise ValueError("Expected roster array")
                    roster = tuple(ActiveAgent(row["id"], row["type"], row.get("parentAgentId")) for row in rows)
                    if any(not isinstance(agent.id, str) or not isinstance(agent.type, str)
                           or (agent.parent_id is not None and not isinstance(agent.parent_id, str))
                           for agent in roster):
                        raise ValueError("Invalid agent fields")
                except (AttributeError, TypeError, KeyError, ValueError) as exc:
                    raise PiError("Invalid Pi subagent roster") from exc
                if on_active_agents is not None:
                    on_active_agents(roster)
            elif method == "setStatus" and record.get("statusKey") == _SUBAGENT_STATUS_KEY:
                try:
                    payload = json.loads(record["statusText"])
                    if not isinstance(payload, dict) or not isinstance(payload.get("agents"), list):
                        raise ValueError("Expected subagent snapshot object")
                    revision = payload.get("revision")
                    if type(revision) is not int:
                        raise ValueError("Invalid subagent snapshot revision")
                    if revision <= subagent_revision:
                        return record  # Duplicate/stale snapshot: keep the newer ledger.
                    rows = payload["agents"]
                    parsed = tuple(_parse_subagent(row) for row in rows)
                except (AttributeError, TypeError, KeyError, ValueError) as exc:
                    raise PiError("Invalid Pi subagent metrics") from exc
                subagent_revision = revision
                subagents = parsed
                if on_subagents is not None:
                    on_subagents(subagents)
        return record

    def response(record, command):
        if record.get("command") != command or record.get("success") is not True:
            raise PiError(f"Pi {command} failed: {record.get('error', 'invalid response')}")
        data = record.get("data")
        if not isinstance(data, dict):
            raise PiError(f"Pi {command} returned invalid data")
        return data

    async def session_state():
        nonlocal requested_thinking, state_model, message_baseline
        await send({"id": "state", "type": "get_state"})
        while True:
            record = await read()
            if record["type"] == "response" and record.get("id") == "state":
                data = response(record, "get_state")
                found = data.get("sessionId")
                if found is not None and (not isinstance(found, str) or not _SESSION_ID.fullmatch(found)):
                    raise PiError("Invalid Pi session id")
                if session_id is not None and found != session_id:
                    raise PiError("Pi opened a different session")
                if persist_session:
                    if not isinstance(data.get("sessionFile"), str) or not data["sessionFile"]:
                        raise PiError("Pi did not persist the session")
                    if not isinstance(found, str) or not _SESSION_ID.fullmatch(found):
                        raise PiError("Invalid Pi session id")
                requested_thinking = _parse_str(data.get("thinkingLevel"))
                state_model = _parse_model(data.get("model"))
                message_baseline = _parse_int(data.get("messageCount"))
                if persist_session and on_session is not None:
                    on_session(found)
                return found if (session_id is not None or persist_session) else None

    async def exchange():
        found = await session_state()
        await send({"id": "prompt", "type": "prompt", "message": prompt})
        disposition = None
        settled = None
        # Events can arrive before the prompt acknowledgement.
        while disposition is None or (disposition == "started" and settled is None):
            record = await read()
            if record["type"] == "response" and record.get("id") == "prompt":
                disposition = response(record, "prompt").get("disposition")
                if disposition not in ("started", "handled"):
                    raise PiError(f"Unexpected disposition for a fresh Pi session: {disposition!r}")
            elif record["type"] == "agent_settled":
                settled = record
        if disposition == "handled":
            return PiResult(disposition, "", None, None, roster, found, subagents)

        await send({"id": "messages", "type": "get_messages"})
        while True:
            record = await read()
            if record["type"] == "response" and record.get("id") == "messages":
                messages = response(record, "get_messages").get("messages")
                break
        if not isinstance(messages, list) or not all(isinstance(msg, dict) for msg in messages):
            raise PiError("Invalid Pi conversation messages")
        current = messages
        if message_baseline is not None and 0 <= message_baseline <= len(messages):
            current = messages[message_baseline:]
        final = next((msg for msg in reversed(current) if msg.get("role") == "assistant"), {})
        if not final and current is not messages:
            # A resumed session can include its own assistant turns; fall back to the
            # authoritative last assistant message only when the baseline had none.
            final = next((msg for msg in reversed(messages) if msg.get("role") == "assistant"), {})
        content = final.get("content", [])
        if not isinstance(content, list) or not all(isinstance(part, dict) for part in content):
            raise PiError("Invalid Pi assistant content")
        text = "".join(part["text"] for part in content
                       if part.get("type") == "text" and isinstance(part.get("text"), str))
        reason = "aborted" if settled.get("aborted") else final.get("stopReason")
        error = final.get("errorMessage")
        if any(value is not None and not isinstance(value, str) for value in (reason, error)):
            raise PiError("Invalid Pi assistant stop reason or error")
        if final:
            final_usage = _parse_usage(final.get("usage"))
            if final_usage is not None:
                final_usage = replace(final_usage, source="terminal")
            stop_reason = final.get("stopReason")
            final_error = final.get("errorMessage")
            if settled.get("aborted") or final_error or stop_reason in ("error", "aborted"):
                final_status = "failed"
            elif stop_reason in ("stop", "length", "toolUse"):
                final_status = "completed"
            else:
                final_status = "running"
            set_root(RootSnapshot(
                status=final_status,
                model=_parse_str(final.get("model")) or _parse_str(final.get("responseModel"))
                    or state_model or (root.model if root else None),
                thinking=_parse_str(final.get("thinkingLevel")) or _parse_str(final.get("providerThinkingLevel"))
                    or (root.thinking if root else None),
                requested_thinking=requested_thinking,
                started_at=(root.started_at if root else None),
                completed_at=_parse_int(final.get("timestamp")),
                usage=final_usage if final_usage is not None else (root.usage if root else None),
            ))
        return PiResult(disposition, text, reason, error, roster, found, subagents, root)

    async def drain_stdout():
        while await stdout.read(65536):
            pass

    async def shutdown():
        if tool_request is not None:
            tool_request.cancel()
            await asyncio.gather(tool_request, return_exceptions=True)
        stdin.close()

        async def drain_and_wait():
            await drain_stdout()
            await stderr_task
            code = await process.wait()
            _force_kill()  # POSIX new_session: clean orphaned tool processes.
            return code

        drain_task = asyncio.create_task(drain_and_wait())
        try:
            return await asyncio.wait_for(asyncio.shield(drain_task), config.shutdown_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            _force_kill()
            try:
                await asyncio.wait_for(asyncio.shield(drain_task), config.shutdown_timeout)
            except asyncio.TimeoutError:
                pass  # A descendant can still hold an inherited pipe open.
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise PiError("Pi did not shut down after stdin closed") from None
        finally:
            drain_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(drain_task, stderr_task, return_exceptions=True)

    stderr_task = asyncio.create_task(read_stderr())
    try:
        result = await asyncio.wait_for(exchange(), config.timeout)
    except (Exception, asyncio.CancelledError) as exc:
        try:
            await shutdown()
        except PiError:
            pass  # Keep the original failure.
        suffix = diagnostics.decode("utf-8", errors="replace").strip()
        if isinstance(exc, asyncio.TimeoutError):
            raise PiError("Pi RPC deadline exceeded", reason="timeout") from exc
        if isinstance(exc, (PiError, OSError)):
            raise PiError(f"{exc}\n{suffix}" if suffix else str(exc)) from exc
        raise
    code = await shutdown()
    if code != 0:
        raise PiError(f"Pi exited with code {code}: {diagnostics.decode('utf-8', errors='replace').strip()}")
    return result
