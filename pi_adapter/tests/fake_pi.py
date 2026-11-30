import json
import sys
import time
from pathlib import Path

mode = sys.argv[1]
assert sys.argv[2:8] == ["--mode", "rpc", "--no-session", "--model", "fake/model", "--extension"]
assert Path(sys.argv[8]).is_file()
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


request = recv()
assert request == {"id": "prompt", "type": "prompt", "message": "Line 1\nЮнити \u2028 Line 2"}
if mode == "exit":
    print("fake startup failure", file=sys.stderr)
    sys.exit(7)
if mode == "timeout":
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
         "content": [{"type": "thinking", "thinking": "omit"}, {"type": "text", "text": "Готово\u2028"},
                     {"type": "text", "text": "!"}]},
        {"role": "toolResult", "content": []},
    ])
assert sys.stdin.buffer.read() == b""
