"""One-prompt Pi RPC adapter shared by the server and local worker."""

import asyncio
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping


class PiError(RuntimeError):
    """Process or RPC protocol failure (as opposed to a model result)."""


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


def _parse_int(value):
    return value if type(value) is int and value >= 0 else None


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
    on_unity_request: Callable[[], Awaitable[str]] | None = None,
    session_id: str | None = None,
    persist_session: bool = False,
) -> PiResult:
    """Run in a trusted checkout. Roster callbacks are synchronous and must not block.

    The default is ephemeral. ``persist_session`` keeps a Pi session file so a later
    call can pass that ``session_id`` and continue the same conversation.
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
    try:
        process = await asyncio.create_subprocess_exec(
            *args, cwd=Path(checkout).resolve(strict=True),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
        )
    except OSError as exc:
        raise PiError(f"Cannot start Pi: {exc}") from exc
    stdin, stdout, stderr = process.stdin, process.stdout, process.stderr
    assert stdin is not None and stdout is not None and stderr is not None
    diagnostics = bytearray()
    roster: tuple[ActiveAgent, ...] | None = None
    subagents: tuple[Subagent, ...] | None = None
    subagent_revision = -1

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
        nonlocal roster, tool_request, subagents, subagent_revision
        try:
            line = await stdout.readline()
            if not line:
                raise PiError("Pi closed stdout before completing RPC")
            record = json.loads(line.decode("utf-8"))
            if not isinstance(record, dict) or not isinstance(record.get("type"), str):
                raise ValueError("Expected a typed JSON object")
        except ValueError as exc:
            raise PiError("Invalid Pi RPC record") from exc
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
        if session_id is None and not persist_session:
            return None
        await send({"id": "state", "type": "get_state"})
        while True:
            record = await read()
            if record["type"] == "response" and record.get("id") == "state":
                data = response(record, "get_state")
                found = data.get("sessionId")
                if not isinstance(found, str) or not _SESSION_ID.fullmatch(found):
                    raise PiError("Invalid Pi session id")
                if session_id is not None and found != session_id:
                    raise PiError("Pi opened a different session")
                if not isinstance(data.get("sessionFile"), str) or not data["sessionFile"]:
                    raise PiError("Pi did not persist the session")
                return found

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
        return PiResult(disposition, text, reason, error, roster, found, subagents)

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
            return await process.wait()

        drain_task = asyncio.create_task(drain_and_wait())
        try:
            return await asyncio.wait_for(asyncio.shield(drain_task), config.shutdown_timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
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
            raise PiError(f"Pi RPC deadline exceeded ({config.timeout}s)") from exc
        if isinstance(exc, (PiError, OSError)):
            raise PiError(f"{exc}\n{suffix}" if suffix else str(exc)) from exc
        raise
    code = await shutdown()
    if code != 0:
        raise PiError(f"Pi exited with code {code}: {diagnostics.decode('utf-8', errors='replace').strip()}")
    return result
