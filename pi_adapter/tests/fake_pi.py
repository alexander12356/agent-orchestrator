import json
import subprocess
import sys
import time
from pathlib import Path

mode = sys.argv[1]
argv = sys.argv[2:]
assert argv[:2] == ["--mode", "rpc"]
rest = argv[2:]
if rest[:1] == ["--no-session"]:
    rest = rest[1:]
elif rest[:1] == ["--session"]:
    assert rest[1] == "11111111-1111-4111-8111-111111111111"
    rest = rest[2:]
assert rest[:3] == ["--model", "fake/model", "--extension"]
assert Path(rest[3]).is_file()
assert Path("checkout-marker").is_file()
assert not any(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))


def recv():
    return json.loads(sys.stdin.buffer.readline())


def emit(**record):
    sys.stdout.buffer.write(json.dumps(record, ensure_ascii=False).encode() + b"\r\n")
    sys.stdout.buffer.flush()


def reply(request, **data):
    emit(type="response", command=request["type"], id=request["id"], success=True, data=data)


def status(rows):
    emit(type="extension_ui_request", method="setStatus", statusKey="orchestrator.subagents.v1",
         statusText=json.dumps(rows))


def status_v2(payload):
    emit(type="extension_ui_request", method="setStatus", statusKey="orchestrator.subagents.v2",
         statusText=json.dumps(payload))


request = recv()
if request.get("type") == "get_state":
    reply(request, sessionId="11111111-1111-4111-8111-111111111111", sessionFile="session.jsonl",
          messageCount=0, model={"id": "fake/model", "name": "Fake Model"}, thinkingLevel="medium")
    request = recv()
assert request == {"id": "prompt", "type": "prompt", "message": "Line 1\nЮнити \u2028 Line 2"}
if mode == "exit":
    print("fake startup failure", file=sys.stderr)
    sys.exit(7)
if mode == "timeout":
    time.sleep(60)
if mode == "group":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path("group-child-pid").write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
if mode == "invalid":
    print("not JSON", flush=True)
    sys.exit(0)
if mode == "rejected":
    emit(type="response", command="prompt", id=request["id"], success=False, error="rejected")
    sys.exit(0)
if mode == "shutdown":
    reply(request, disposition="handled")
    time.sleep(60)
if mode == "handled":
    reply(request, disposition="handled")
elif mode == "root":
    emit(type="message_start", message={"role": "assistant", "model": "fake/model",
                                        "thinkingLevel": "medium", "timestamp": 111})
    emit(type="message_update", usage={"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 1, "totalTokens": 16})
    emit(type="message_update", usage={"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 1, "totalTokens": 16})
    emit(type="message_update", usage={"input": 30, "output": 5, "cacheRead": 4, "cacheWrite": 3, "totalTokens": 42})
    emit(type="message_end", message={"role": "assistant", "model": "fake/model", "thinkingLevel": "medium",
                                      "timestamp": 1733234401000,
                                      "usage": {"input": 30, "output": 5, "cacheRead": 4, "cacheWrite": 3, "totalTokens": 42}})
    emit(type="agent_settled", aborted=False)
    reply(request, disposition="started")
    messages = recv()
    assert messages == {"type": "get_messages", "id": "messages"}
    reply(messages, messages=[
        {"role": "assistant", "stopReason": "stop", "model": "fake/model", "thinkingLevel": "medium",
         "timestamp": 1733234401000,
         "usage": {"input": 30, "output": 5, "cacheRead": 4, "cacheWrite": 3, "totalTokens": 42},
         "content": [{"type": "text", "text": "Готово!"}]},
    ])
elif mode == "metrics":
    status([])
    status([{"id": "a", "type": "scout"}])
    status_v2({"revision": 1, "agents": [
        {"id": "a", "type": "scout", "status": "running", "depth": 1,
         "model": "fake/model", "thinking": "medium",
         "usage": {"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 1, "totalTokens": 16}},
    ]})
    status_v2({"revision": 2, "agents": [
        {"id": "a", "type": "scout", "status": "running", "depth": 1,
         "model": "fake/model", "thinking": "medium",
         "usage": {"input": 20, "output": 4, "cacheRead": 3, "cacheWrite": 2, "totalTokens": 29},
         "usageSource": "messages"},
        {"id": "b", "type": "auditor", "status": "completed", "depth": 1, "parentAgentId": "a",
         "model": "fake/model", "thinking": "low",
         "usage": {"input": 5, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 6},
         "usageSource": "terminal"},
        {"id": "c", "type": "worker", "status": "failed", "depth": 1},
    ]})
    status_v2({"revision": 1, "agents": [
        {"id": "a", "type": "scout", "status": "running",
         "usage": {"input": 10, "output": 2, "cacheRead": 3, "cacheWrite": 1, "totalTokens": 16}},
    ]})
    status([])
    # A low-level run ends before its retry/continuation settles.
    emit(type="agent_end", willRetry=True)
    emit(type="response", command="prompt", id="unrelated", success=False)
    emit(type="agent_settled", aborted=False)
    reply(request, disposition="started")
    messages = recv()
    assert messages == {"type": "get_messages", "id": "messages"}
    reply(messages, messages=[
        {"role": "assistant", "stopReason": "stop", "model": "fake/model", "thinkingLevel": "medium",
         "timestamp": 1733234401000,
         "usage": {"input": 30, "output": 5, "cacheRead": 4, "cacheWrite": 3, "totalTokens": 42},
         "content": [{"type": "text", "text": "Готово\u2028!"}]},
    ])
else:
    if mode == "ok":
        status([])
        status([{"id": "a", "type": "scout"}, {"id": "b", "type": "auditor", "parentAgentId": "a"}])
        emit(type="extension_ui_request", method="confirm", id="trust")
        assert recv() == {"type": "extension_ui_response", "id": "trust", "cancelled": True}
        status([])
    # A low-level run ends before its retry/continuation settles.
    emit(type="agent_end", willRetry=True)
    emit(type="response", command="prompt", id="unrelated", success=False)
    emit(type="agent_settled", aborted=mode == "aborted")
    reply(request, disposition="started")
    messages = recv()
    assert messages == {"type": "get_messages", "id": "messages"}
    reply(messages, messages=[
        {"role": "assistant", "stopReason": "error", "errorMessage": "previous retry", "content": []},
        {"role": "assistant", "stopReason": "error" if mode == "provider" else "stop",
         "errorMessage": "provider failure" if mode == "provider" else None,
         "model": "fake/model", "thinkingLevel": "medium", "timestamp": 1733234401000,
         "usage": {"input": 30, "output": 5, "cacheRead": 4, "cacheWrite": 3, "totalTokens": 42},
         "content": [{"type": "thinking", "thinking": "omit"}, {"type": "text", "text": "Готово\u2028"},
                     {"type": "text", "text": "!"}]},
        {"role": "toolResult", "content": []},
    ])
assert sys.stdin.buffer.read() == b""
