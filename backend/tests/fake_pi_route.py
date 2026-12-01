"""No models or network: exercise the exact Pi JSONL / tool bridge contract."""
import hashlib
import json
import re
import sys
from pathlib import Path


def emit(**record):
    sys.stdout.buffer.write(json.dumps(record).encode() + b"\n")
    sys.stdout.buffer.flush()


def read():
    return json.loads(sys.stdin.buffer.readline())


def response(request, **data):
    emit(type="response", id=request["id"], command=request["type"], success=True, data=data)


def roster(rows):
    emit(type="extension_ui_request", method="setStatus", statusKey="orchestrator.subagents.v1", statusText=json.dumps(rows))


SESSION = "11111111-1111-4111-8111-111111111111"
assert Path("checkout-marker").is_file()
request = read()
if request.get("type") == "get_state":
    response(request, sessionId=SESSION, sessionFile="session.jsonl")
    request = read()
prompt = request["message"]
if prompt.startswith("The provider usage limit"):
    assert "--session" in sys.argv and Path("same-session").read_text() == "kept"
    result = {"plan": "implement feature"}
    response(request, disposition="started")
    emit(type="agent_settled")
    response(read(), messages=[dict(role="assistant", stopReason="stop", content=[dict(type="text", text=json.dumps(result))])])
    raise SystemExit(0)
if prompt.startswith("Plan the") and '"title": "Limit"' in prompt and "--session" not in sys.argv:
    Path("same-session").write_text("kept")
    response(request, disposition="started")
    emit(type="agent_settled")
    response(read(), messages=[dict(role="assistant", stopReason="error",
        errorMessage="Codex error: The usage limit has been reached", content=[])])
    raise SystemExit(0)
response(request, disposition="started")
if prompt.startswith("You are the Pi orchestrator"):
    context = json.loads(prompt.split("Context data:\n")[1])
    title = context.get("title")
    if title == "Question":
        result = {"questions": ["Which asset?"]}
    elif title == "Blocker":
        result = {"blocker": "Blocker from plan"}
    elif title == "Invalid":
        result = {"plan": "missing sdd"}
    else:
        result = {"sdd": "implement feature spec", "plan": "implement feature",
                  "criteria": ["compiles"], "checks": ["run Unity batchmode"]}
elif prompt.startswith("Plan the"):
    if '"title": "Question"' in prompt and '"answers": []' in prompt:
        result = {"questions": ["Which asset?"]}
    else:
        result = {"plan": "approved plan with validation" if '"feedback": "add tests"' in prompt else "implement feature"}
elif prompt.startswith("Independently review this exact plan"):
    digest = re.search(r"plan digest: ([a-f0-9]{64})", prompt)[1]
    assert digest == hashlib.sha256(json.loads(prompt.split("Context data:\n")[1])["plan"].encode()).hexdigest()
    revise = '"title": "Revise"' in prompt and '"plan": "implement feature"' in prompt
    result = dict(decision="revise" if revise else "approve", notes="add tests" if revise else "", subject=digest)
elif "Invoke run_unity_worker" in prompt:
    assert "run_unity_worker" in sys.argv
    assert any(Path(arg).name == "unity_tool.ts" and Path(arg).is_file() for arg in sys.argv)
    roster([dict(id="server-1", type="planner")])
    emit(type="extension_ui_request", method="input", title="orchestrator.unity.run.v1", id="worker-request")
    emit(type="extension_ui_request", method="input", title="orchestrator.unity.run.v1", id="duplicate")
    assert read() == dict(type="extension_ui_response", id="duplicate", cancelled=True)
    reply = read()
    assert reply["id"] == "worker-request" and reply["type"] == "extension_ui_response"
    assert "pushed" in reply["value"] or "uncertain" in reply["value"]
    roster([])
    result = {"done": True}
else:
    sha = re.search(r"exact pushed SHA ([a-f0-9]{40})", prompt)[1]
    assert Path("checkout-marker").read_text() == sha
    revise = '"title": "Revise"' in prompt and sha == "b" * 40
    result = dict(decision="revise" if revise else "approve", notes="fix scene" if revise else "", subject=sha)
emit(type="agent_settled")
response(read(), messages=[dict(role="assistant", stopReason="stop", content=[dict(type="text", text=json.dumps(result))])])
assert sys.stdin.buffer.read() == b""
