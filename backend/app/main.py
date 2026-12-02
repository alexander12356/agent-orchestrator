import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import secrets
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any
from urllib.parse import urlencode

import httpx

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import ROOT, settings
from .database import branch_name, connect, decode_agent, decode_task, dumps, init_db, now, token_summary, transaction
from .dispatcher import dispatcher, limits, paused_artifacts, task_dir
from .documentation_usage import documentation_usage
from .events import bus
from . import pricing
from .schemas import AgentCreate, AgentUpdate, IntegrationSettings, ManualMerge, PiControl, PiResume, TaskCreate, TaskUpdate, TrackerAnswer
from .tracker import BOT_PREFIXES, YougileError, ensure_webhook, fetch_chat_message, fetch_import_tasks, integration_settings, sync_yougile_moves_forever, test_connection
from .worker_hub import hub
from .pi_route import pi_workflow, pin
from .pi_worker_protocol import SUBPROTOCOL
from .pi_worker_transport import pi_worker_transport
from .repo import RepoError


async def load_initial_prices() -> None:
    try:
        await asyncio.to_thread(pricing.refresh, initial=True)
    except (httpx.HTTPError, ValueError):
        logging.getLogger(__name__).warning("Не удалось загрузить каталог тарифов моделей", exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    dispatcher.recover()
    pi_workflow.recover()
    pi_poll = asyncio.create_task(pi_workflow.poll()) if settings.pi_enabled else None
    sync = asyncio.create_task(sync_yougile_moves_forever())
    prices = asyncio.create_task(load_initial_prices())
    try:
        yield
    finally:
        if pi_poll:
            pi_poll.cancel()
            await asyncio.gather(pi_poll, return_exceptions=True)
        await pi_workflow.shutdown()
        for task in list(dispatcher.pending):
            task.cancel()
        sync.cancel()
        prices.cancel()
        await asyncio.gather(sync, prices, return_exceptions=True)


app = FastAPI(title="Meku Agent Ops", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_task(task_id: int) -> dict[str, Any]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Задача не найдена")
    return decode_task(row)


def task_view(task: dict[str, Any], conn: Any, default_budget: int = 0) -> dict[str, Any]:
    dependencies = conn.execute(
        "SELECT t.id, t.title, t.merged_to_main FROM task_dependencies d JOIN tasks t ON t.id=d.depends_on_task_id WHERE d.task_id=? ORDER BY t.id",
        (task["id"],),
    ).fetchall()
    task["dependencies"] = [dict(row) for row in dependencies]
    pi = pi_workflow.view(conn, task["id"])
    if pi is not None:
        task["execution_mode"] = "pi"
        task["pi"] = pi
    elif (settings.pi_enabled and task["status"] == "open"
          and not conn.execute("SELECT 1 FROM stage_runs WHERE task_id=?", (task["id"],)).fetchone()):
        task["pi_available"] = True
    agent_id = task["stage_agents"].get(task["current_stage"]) if task["status"] != "open" else None
    task["current_agent"] = decode_agent(conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()) if agent_id else None
    task.update(token_summary(conn, task["id"]))
    task["total_tokens"] = task["input_tokens"] + task["cache_tokens"] + task["output_tokens"]
    # The budget the dispatcher enforces: the task's own, else the shared one.
    task["token_budget_effective"] = int(task["token_budget"]) if task.get("token_budget") is not None else default_budget
    return task


def require_legacy(task_id: int, conn=None) -> None:
    if conn is None:
        with connect() as conn:
            require_legacy(task_id, conn)
    elif conn.execute("SELECT 1 FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone():
        raise HTTPException(409, "Task is pinned to Pi; legacy operation is unavailable")


@app.post("/api/tasks/{task_id}/pi/start", status_code=202)
async def start_pi_task(task_id: int) -> dict[str, bool]:
    repo = integration_settings().get("repository_url", "").strip()
    with transaction() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        require_legacy(task_id, conn)
        if task["status"] != "open" or conn.execute("SELECT 1 FROM stage_runs WHERE task_id=?", (task_id,)).fetchone():
            raise HTTPException(409, "Pi opt-in requires an unstarted task")
        try:
            pin(conn, task, (task["repository_url"] or "").strip() or repo)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    pi_workflow.schedule()
    return {"ok": True}


@app.post("/api/tasks/{task_id}/pi/resume", status_code=202)
async def resume_pi_task(task_id: int, data: PiResume) -> dict[str, bool]:
    get_task(task_id)
    try:
        await pi_workflow.resume(task_id, **data.model_dump())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except YougileError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (RepoError, TimeoutExpired) as exc:
        raise HTTPException(409, "Could not verify the remote branch for Pi resume") from exc
    return {"ok": True}


@app.post("/api/tasks/{task_id}/pi/control", status_code=202)
async def control_pi_task(task_id: int, data: PiControl, response: Response) -> dict[str, Any]:
    get_task(task_id)
    try:
        result = await pi_workflow.control(task_id, data.action, data.checkpoint or "")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (RepoError, TimeoutExpired) as exc:
        raise HTTPException(409, "Could not verify the remote branch for Pi control") from exc
    if result.get("status") == "stop_requested":
        response.status_code = 200
    return result


def validate_dependencies(conn: Any, task_id: int, dependencies: list[int]) -> None:
    if len(set(dependencies)) != len(dependencies):
        raise HTTPException(400, "Зависимости не должны повторяться")
    for dependency in dependencies:
        if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (dependency,)).fetchone():
            raise HTTPException(400, f"Задача #{dependency} не найдена")
        if dependency == task_id:
            raise HTTPException(400, "Задача не может зависеть от себя")
        seen: set[int] = set()
        stack = [dependency]
        while stack:
            current = stack.pop()
            if current == task_id:
                raise HTTPException(400, "Обнаружена циклическая зависимость")
            if current in seen:
                continue
            seen.add(current)
            stack.extend(row[0] for row in conn.execute("SELECT depends_on_task_id FROM task_dependencies WHERE task_id=?", (current,)))


def validate_agent_assignments(conn: Any, assignments: dict[int, int]) -> None:
    for stage, agent_id in assignments.items():
        if stage not in (1, 2, 3, 4):
            raise HTTPException(400, "Назначения допустимы только для этапов 1–4")
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise HTTPException(400, f"Бот #{agent_id} не найден")


@app.get("/api/health")
async def health() -> dict[str, bool]:
    return {
        "ok": True,
        "worker_online": hub.online,  # Legacy socket; keep the existing API contract.
        "pi_worker_online": pi_worker_transport.socket is not None and pi_worker_transport.guarded,
    }


@app.get("/api/agents")
def list_agents() -> list[dict[str, Any]]:
    with connect() as conn:
        return [decode_agent(row) for row in conn.execute("SELECT * FROM agents ORDER BY id")]


@app.post("/api/agents", status_code=201)
def create_agent(data: AgentCreate) -> dict[str, Any]:
    values = data.model_dump()
    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO agents(name, avatar_url, role_prompt, concurrency_limit, primary_config, fallback_configs, fallback_triggers, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (data.name, data.avatar_url, data.role_prompt, data.concurrency_limit, dumps(data.primary_config.model_dump()), dumps([item.model_dump() for item in data.fallback_configs]), dumps(data.fallback_triggers.model_dump()), now()),
        )
        row = conn.execute("SELECT * FROM agents WHERE id=?", (cursor.lastrowid,)).fetchone()
    return decode_agent(row)


@app.put("/api/agents/{agent_id}")
def update_agent(agent_id: int, data: AgentUpdate) -> dict[str, Any]:
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone():
            raise HTTPException(404, "Бот не найден")
        conn.execute(
            "UPDATE agents SET name=?, avatar_url=?, role_prompt=?, concurrency_limit=?, primary_config=?, fallback_configs=?, fallback_triggers=? WHERE id=?",
            (data.name, data.avatar_url, data.role_prompt, data.concurrency_limit, dumps(data.primary_config.model_dump()), dumps([item.model_dump() for item in data.fallback_configs]), dumps(data.fallback_triggers.model_dump()), agent_id),
        )
        row = conn.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
    return decode_agent(row)


@app.delete("/api/agents/{agent_id}", status_code=204)
def delete_agent(agent_id: int) -> None:
    with connect() as conn:
        if conn.execute("SELECT 1 FROM tasks WHERE stage_agents LIKE ?", (f'%"{agent_id}"%',)).fetchone():
            raise HTTPException(409, "Бот назначен на задачи")
        conn.execute("DELETE FROM agents WHERE id=?", (agent_id,))


@app.post("/api/agents/{agent_id}/avatar")
async def upload_avatar(agent_id: int, file: UploadFile = File(...)) -> dict[str, str]:
    content_type = file.content_type or ""
    if content_type not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise HTTPException(400, "Поддерживаются PNG, JPEG, WebP и GIF")
    content = await file.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(400, "Максимальный размер аватарки — 2 МБ")
    extension = mimetypes.guess_extension(content_type) or ".png"
    filename = f"{agent_id}-{uuid.uuid4().hex}{extension}"
    (settings.storage_dir / "avatars" / filename).write_bytes(content)
    url = f"/avatars/{filename}"
    with connect() as conn:
        conn.execute("UPDATE agents SET avatar_url=? WHERE id=?", (url, agent_id))
    return {"avatar_url": url}


@app.get("/api/tasks")
def list_tasks() -> list[dict[str, Any]]:
    default_budget = limits()["task_token_budget"]
    with connect() as conn:
        return [task_view(decode_task(row), conn, default_budget) for row in conn.execute("SELECT * FROM tasks ORDER BY id DESC")]


@app.post("/api/tasks", status_code=201)
async def create_task(data: TaskCreate) -> dict[str, Any]:
    default_budget = limits()["task_token_budget"]
    pi = data.execution_mode == "pi"
    repo = data.repository_url.strip() or (integration_settings().get("repository_url", "").strip() if pi else "")
    with transaction() as conn:
        validate_dependencies(conn, -1, data.dependencies)
        validate_agent_assignments(conn, data.stage_agents)
        assignments = {str(k): v for k, v in data.stage_agents.items()}
        blocked = bool(data.dependencies and conn.execute(
            f"SELECT 1 FROM tasks WHERE id IN ({','.join('?' * len(data.dependencies))}) AND merged_to_main=0 LIMIT 1",
            data.dependencies,
        ).fetchone())
        timestamp = now()
        cursor = conn.execute(
            "INSERT INTO tasks(title, description, external_issue_id, project, milestone, sprint, repository_url, current_stage, status, branch_name, stage_agents, token_budget, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (data.title, data.description, data.external_issue_id, data.project.strip(), data.milestone, data.sprint, data.repository_url.strip(), 0 if blocked else 1, "blocked_main" if blocked else "queued", "pending", dumps(assignments), data.token_budget, timestamp, timestamp),
        )
        task_id = cursor.lastrowid
        conn.execute("UPDATE tasks SET branch_name=? WHERE id=?", (branch_name(task_id), task_id))
        for dependency in data.dependencies:
            conn.execute("INSERT INTO task_dependencies VALUES (?, ?)", (task_id, dependency))
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if pi:
            try:
                pin(conn, row, repo)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        task = task_view(decode_task(row), conn, default_budget)
    directory = task_dir(task_id)
    (directory / "00_task.md").write_text(f"# {data.title}\n\n{data.description}", encoding="utf-8")
    if pi:
        pi_workflow.schedule()
    else:
        await dispatcher.start(task_id)
    return task


@app.get("/api/tasks/{task_id}")
def task_detail(task_id: int) -> dict[str, Any]:
    default_budget = limits()["task_token_budget"]
    with connect() as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Задача не найдена")
        task = decode_task(row)
        result = task_view(task, conn, default_budget)
        result["runs"] = [dict(row) for row in conn.execute("SELECT * FROM stage_runs WHERE task_id=? ORDER BY id", (task_id,))]
        for run in result["runs"]:
            if run["tokens_estimated"]:
                run.update(input_tokens=0, output_tokens=0, cache_tokens=0, usage_partial=True)
        result["documentation_usage"] = documentation_usage(conn, task, result["runs"])

    return result


@app.put("/api/tasks/{task_id}")
def update_task(task_id: int, data: TaskUpdate) -> dict[str, Any]:
    get_task(task_id)
    default_budget = limits()["task_token_budget"]
    with transaction() as conn:
        require_legacy(task_id, conn)
        validate_dependencies(conn, task_id, data.dependencies)
        validate_agent_assignments(conn, data.stage_agents)
        assignments = {str(k): v for k, v in data.stage_agents.items()}
        project = data.project.strip() if "project" in data.model_fields_set else None
        conn.execute(
            "UPDATE tasks SET title=?, description=?, external_issue_id=?, project=COALESCE(?, project), milestone=?, sprint=?, repository_url=?, stage_agents=?, token_budget=?, updated_at=? WHERE id=?",
            (data.title, data.description, data.external_issue_id, project, data.milestone, data.sprint, data.repository_url.strip(), dumps(assignments), data.token_budget, now(), task_id),
        )
        conn.execute("DELETE FROM task_dependencies WHERE task_id=?", (task_id,))
        for dependency in data.dependencies:
            conn.execute("INSERT INTO task_dependencies VALUES (?, ?)", (task_id, dependency))
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        result = task_view(decode_task(row), conn, default_budget)
    task_dir(task_id).joinpath("00_task.md").write_text(f"# {data.title}\n\n{data.description}", encoding="utf-8")
    return result


@app.delete("/api/tasks/{task_id}", status_code=204)
def delete_task(task_id: int) -> None:
    get_task(task_id)
    with transaction() as conn:
        pi_state = conn.execute("SELECT state FROM pi_tasks WHERE task_id=?", (task_id,)).fetchone()
        if pi_state is None:
            require_legacy(task_id, conn)
        else:
            if task_id in pi_workflow.jobs:
                raise HTTPException(409, "Pi task is still active")
            state = json.loads(pi_state["state"])
            task = conn.execute(
                "SELECT cleanup_pending, worktree_path FROM tasks WHERE id=?", (task_id,),
            ).fetchone()
            if task["cleanup_pending"] or task["worktree_path"] is not None:
                raise HTTPException(409, "Сначала очистите worktree")
            if "run_id" in state and not state.get("worktree_cleaned"):
                raise HTTPException(409, "Сначала очистите worktree")
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    pi_workflow.subagents.pop(task_id, None)
    pi_workflow.roots.pop(task_id, None)
    pi_workflow.server_run.pop(task_id, None)
    pi_workflow.rosters.pop(task_id, None)
    pi_workflow.stops.pop(task_id, None)
    shutil.rmtree(settings.storage_dir / "tasks" / str(task_id), ignore_errors=True)


@app.get("/api/tasks/{task_id}/artifacts")
def artifacts(task_id: int) -> list[dict[str, Any]]:
    get_task(task_id)
    directory = task_dir(task_id)
    excluded = paused_artifacts(task_id) | {"00_task.md"}
    files = [p for p in directory.iterdir() if p.is_file() and p.name not in excluded]
    return [{"name": p.name, "path": str(p), "size": p.stat().st_size} for p in sorted(files)]


@app.get("/api/tasks/{task_id}/artifacts/{name}")
def artifact(task_id: int, name: str) -> PlainTextResponse:
    get_task(task_id)
    if Path(name).name != name:
        raise HTTPException(400, "Некорректное имя файла")
    path = task_dir(task_id) / name
    if not path.exists():
        raise HTTPException(404, "Артефакт не найден")
    return PlainTextResponse(path.read_text(encoding="utf-8"))


@app.post("/api/tasks/{task_id}/answer", status_code=202)
async def answer(task_id: int, data: TrackerAnswer) -> dict[str, bool]:
    with connect() as conn:
        pi = pi_workflow.view(conn, task_id)
    if pi is not None:
        if not pi_workflow.accept_answer(task_id, data.answer):
            raise HTTPException(409, "Pi task is not waiting for an answer")
        return {"ok": True}
    try:
        await dispatcher.answer(task_id, data.answer)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/start", status_code=202)
async def start_task(task_id: int, stage: int | None = None, pipeline: bool = False) -> dict[str, bool]:
    require_legacy(task_id)
    get_task(task_id)
    if stage is not None and (stage not in (1, 2, 3, 4) or pipeline):
        raise HTTPException(400, "Укажите этап от 1 до 4 для одиночного запуска")
    try:
        await dispatcher.start_task(task_id, stage, pipeline)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/restart", status_code=202)
async def restart(task_id: int, stage: int) -> dict[str, bool]:
    require_legacy(task_id)
    get_task(task_id)
    if stage not in (1, 2, 3, 4):
        raise HTTPException(400, "Некорректный этап")
    try:
        await dispatcher.restart(task_id, stage)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/pause", status_code=202)
async def pause_task(task_id: int) -> dict[str, bool]:
    require_legacy(task_id)
    get_task(task_id)
    try:
        await dispatcher.pause(task_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/approve", status_code=202)
async def approve(task_id: int, stage: int) -> dict[str, bool]:
    require_legacy(task_id)
    get_task(task_id)
    try:
        await dispatcher.force_approve(task_id, stage)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/tasks/{task_id}/merge")
async def manual_merge(task_id: int, data: ManualMerge) -> dict[str, bool]:
    require_legacy(task_id)
    try:
        await dispatcher.merged(task_id, data.pr_url)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return {"ok": True}


@app.get("/api/tasks/{task_id}/logs")
async def logs(task_id: int, request: Request) -> StreamingResponse:
    get_task(task_id)

    async def stream():
        with connect() as conn:
            rows = conn.execute(
                "SELECT id, task_id, stage, message, created_at FROM events "
                "WHERE task_id=? AND is_activity=1 ORDER BY id DESC LIMIT 100",
                (task_id,),
            ).fetchall()
        for row in reversed(rows):
            yield f"data: {json.dumps(dict(row), ensure_ascii=False)}\n\n"
        async with bus.subscribe(task_id) as queue:
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {event}\n\n"
                except TimeoutError:
                    yield ": keepalive\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/api/model-prices")
def model_prices() -> dict[str, Any]:
    with connect() as conn:
        conn.execute("BEGIN")
        return pricing.status(conn)


@app.post("/api/model-prices/refresh")
def refresh_model_prices() -> dict[str, Any]:
    try:
        return pricing.refresh()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Не удалось обновить цены моделей") from exc


@app.get("/api/settings")
def get_settings() -> dict[str, Any]:
    defaults = IntegrationSettings().model_dump()
    saved = integration_settings()
    values = {key: saved.get(key, value) for key, value in defaults.items()}
    tracker_webhook_url = settings.tracker_webhook_url
    if values["tracker_webhook_secret"]:
        tracker_webhook_url += "?" + urlencode({"token": values["tracker_webhook_secret"]})
    return {
        **values,
        **limits(),
        "git_webhook_url": f"{settings.public_url}/api/webhooks/git",
        "tracker_webhook_url": tracker_webhook_url,
        "worker_websocket_url": settings.public_url.replace("http", "ws", 1) + "/ws/worker",
    }


@app.put("/api/settings")
def save_settings(data: IntegrationSettings) -> dict[str, bool]:
    with connect() as conn:
        for key, value in data.model_dump().items():
            conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    return {"ok": True}


@app.post("/api/integrations/yougile/test")
async def test_yougile() -> dict[str, bool]:
    try:
        await test_connection()
    except YougileError as exc:
        raise HTTPException(502, str(exc))
    return {"ok": True}


@app.post("/api/integrations/yougile/import")
async def import_yougile_tasks() -> dict[str, int]:
    saved = integration_settings()
    project = saved.get("yougile_project", "").strip()
    board = saved.get("yougile_board", "").strip()
    if not project or not board:
        raise HTTPException(400, "Укажите название проекта и имя доски Yougile")
    try:
        items = await fetch_import_tasks(project, board, saved.get("yougile_sticker", "").strip())
    except YougileError as exc:
        raise HTTPException(502, str(exc))
    imported = updated = skipped = 0
    team_url = (saved.get("yougile_team_url") or IntegrationSettings().yougile_team_url).rstrip("/")
    repository = saved.get("repository_url", "").strip()
    for item in items:
        issue_url = f"{team_url}/#{item['key']}" if item.get("key") else ""
        with transaction() as conn:
            existing = conn.execute("SELECT id, status FROM tasks WHERE external_issue_id=?", (item["id"],)).fetchone()
            timestamp = now()
            if existing and existing["status"] != "open":
                skipped += 1
                continue
            if existing:
                task_id = existing["id"]
                conn.execute(
                    "UPDATE tasks SET title=?, description=?, external_issue_key=?, external_issue_url=?, project=COALESCE(NULLIF(project, ''), ?), repository_url=CASE WHEN repository_url IS NULL OR repository_url='' THEN ? ELSE repository_url END, updated_at=? WHERE id=?",
                    (item["title"], item["description"], item.get("key", ""), issue_url, project, repository, timestamp, task_id),
                )
                updated += 1
            else:
                cursor = conn.execute(
                    "INSERT INTO tasks(title, description, external_issue_id, external_issue_key, external_issue_url, project, repository_url, current_stage, status, branch_name, stage_agents, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'open', 'pending', ?, ?, ?)",
                    (item["title"], item["description"], item["id"], item.get("key", ""), issue_url, project, repository, dumps({}), timestamp, timestamp),
                )
                task_id = cursor.lastrowid
                conn.execute("UPDATE tasks SET branch_name=? WHERE id=?", (branch_name(task_id, item.get("key")), task_id))
                imported += 1
        directory = task_dir(task_id)
        (directory / "00_task.md").write_text(f"# {item['title']}\n\n{item['description']}", encoding="utf-8")
        (directory / "00_yougile_chat.md").write_text(item["chat"], encoding="utf-8")
    return {"imported": imported, "updated": updated, "skipped": skipped, "total": len(items)}


@app.post("/api/integrations/yougile/webhook")
async def register_yougile_webhook() -> dict[str, str]:
    saved = integration_settings()
    secret = saved.get("tracker_webhook_secret") or settings.tracker_webhook_secret
    if not secret:
        raise HTTPException(400, "Укажите Tracker webhook secret")
    if not settings.tracker_webhook_url.startswith("https://"):
        raise HTTPException(400, "Для Yougile webhook нужен публичный HTTPS ORCHESTRATOR_TRACKER_WEBHOOK_PUBLIC_URL или ORCHESTRATOR_PUBLIC_URL")
    callback_url = settings.tracker_webhook_url + "?" + urlencode({"token": secret})
    try:
        webhook_id = await ensure_webhook(callback_url)
    except YougileError as exc:
        raise HTTPException(502, str(exc))
    with connect() as conn:
        conn.execute("INSERT INTO settings(key, value) VALUES ('yougile_webhook_id', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (webhook_id,))
    return {"id": webhook_id}


def verify_signature(secret: str, body: bytes, signature: str | None) -> None:
    if not secret:
        return
    if not signature or not signature.startswith("sha256="):
        raise HTTPException(401, "Отсутствует подпись webhook")
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(401, "Некорректная подпись webhook")


@app.post("/api/webhooks/git")
@app.post("/api/webhooks/git/paperclip", include_in_schema=False)
async def git_webhook(request: Request, x_hub_signature_256: str | None = Header(None), x_github_event: str | None = Header(None)) -> dict[str, Any]:
    body = await request.body()
    saved = integration_settings()
    verify_signature(saved.get("git_webhook_secret") or settings.git_webhook_secret, body, x_hub_signature_256)
    payload = await request.json()
    pr = payload.get("pull_request", {})
    if x_github_event not in (None, "pull_request") or not pr.get("merged") or pr.get("base", {}).get("ref") != "main":
        return {"accepted": False}
    head = pr.get("head", {})
    branch = head.get("ref", "")
    url = pr.get("html_url")
    with connect() as conn:
        row = conn.execute(
            "SELECT id, pr_url FROM tasks WHERE pr_url=? OR (branch_name=? AND (pr_url IS NULL OR ? IS NULL)) "
            "ORDER BY pr_url=? DESC LIMIT 1",
            (url, branch, url, url),
        ).fetchone()
        pi = pi_workflow.view(conn, row["id"]) if row else None
    if not row or (pi is not None and (pi["phase"] != "done" or not url or row["pr_url"] != url or head.get("sha") != pi["approved_sha"])):
        return {"accepted": False}
    await dispatcher.merged(row["id"], url, head.get("sha"))
    return {"accepted": True, "task_id": row["id"]}


@app.post("/api/webhooks/tracker")
async def tracker_webhook(request: Request) -> dict[str, Any]:
    saved = integration_settings()
    secret = saved.get("tracker_webhook_secret") or settings.tracker_webhook_secret
    if secret and not secrets.compare_digest(request.query_params.get("token", ""), secret):
        raise HTTPException(401, "Некорректный token webhook")
    payload = await request.json()
    if payload.get("event") != "chat_message-created":
        return {"accepted": False}
    data = payload.get("data")
    if not isinstance(data, dict):
        data = {}
    issue = str(data.get("chatId") or data.get("taskId") or "")
    answer = data.get("text")
    if not issue or not answer:
        try:
            task_ids = await dispatcher.reconcile_yougile_answers(issue or None)
            task_ids += await pi_workflow.reconcile(issue or None)
        except YougileError as exc:
            raise HTTPException(502, str(exc)) from exc
        if len(task_ids) == 1:
            return {"accepted": True, "task_id": task_ids[0]}
        if task_ids:
            return {"accepted": True, "task_ids": task_ids}
        return {"accepted": False}
    if str(answer).startswith(BOT_PREFIXES):
        return {"accepted": False}
    pi_waiting = list(pi_workflow.waiting(issue))
    with connect() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE external_issue_id=? AND status='waiting_answer' "
                           "AND id NOT IN (SELECT task_id FROM pi_tasks)", (issue,)).fetchone()
    if not row and not pi_waiting:
        return {"accepted": False}
    reply_to = (data.get("properties") or {}).get("replyTo")
    message_id = data.get("id")
    if reply_to is None and type(message_id) is int and message_id > 0:
        try:
            message = await fetch_chat_message(issue, message_id)
        except YougileError as exc:
            raise HTTPException(502, str(exc)) from exc
        reply_to = (message.get("properties") or {}).get("replyTo")
    if type(reply_to) is not int or reply_to <= 0:
        return {"accepted": False}
    for task_id, _ in pi_waiting:
        if pi_workflow.accept_answer(task_id, str(answer), issue=issue, reply_to=reply_to):
            return {"accepted": True, "task_id": task_id}
    if not row or not await dispatcher.answer(row["id"], str(answer), yougile_reply=(issue, reply_to)):
        return {"accepted": False}
    return {"accepted": True, "task_id": row["id"]}


@app.websocket("/ws/worker")
async def worker_socket(websocket: WebSocket, authorization: str | None = Header(None)) -> None:
    saved = integration_settings()
    token = saved.get("worker_token") or settings.worker_token
    if authorization != f"Bearer {token}":
        await websocket.close(code=1008, reason="Unauthorized")
        return
    await websocket.accept()
    await hub.connect(websocket)
    try:
        await dispatcher.send_pending_cleanup()
        await dispatcher.schedule()
        while True:
            message = await websocket.receive_json()
            kind = message.get("type")
            if kind == "LOG_CHUNK":
                chunk = message.get("chunk")
                if message.get("format") == "activity" and isinstance(chunk, str) and chunk.strip():
                    await bus.publish(int(message["task_id"]), 3, chunk)
            elif kind == "TASK_MODEL":
                cli, model = message.get("cli_used"), message.get("model_used")
                if not isinstance(cli, str) or not isinstance(model, str):
                    continue
                with connect() as conn:
                    conn.execute(
                        "UPDATE stage_runs SET cli_used=?, model_used=?, is_fallback=? "
                        "WHERE id=? AND task_id=? AND stage=3 AND status='running'",
                        (cli, model, int(bool(message.get("is_fallback"))), message.get("run_id"), message.get("task_id")),
                    )
            elif kind == "TASK_PROMPT":
                prompt = message.get("prompt")
                if not isinstance(prompt, str):
                    continue
                with connect() as conn:
                    conn.execute(
                        "UPDATE stage_runs SET sent_prompt=? WHERE id=? AND task_id=? AND stage=3 AND status='running'",
                        (prompt, message.get("run_id"), message.get("task_id")),
                    )
            elif kind == "TASK_USAGE":
                counts = tuple(message.get(key) for key in ("input_tokens", "cache_tokens", "output_tokens"))
                if any(type(count) is not int or not 0 <= count < 2**63 for count in counts):
                    continue
                with connect() as conn:
                    conn.execute(
                        "UPDATE stage_runs SET input_tokens=?, cache_tokens=?, output_tokens=?, usage_partial=? "
                        "WHERE id=? AND task_id=? AND stage=3 AND status='running'",
                        (*counts, int(bool(message.get("usage_partial"))), message["run_id"], message["task_id"]),
                    )
            elif kind == "TASK_COMPLETED":
                await dispatcher.worker_completed(message)
            elif kind == "TASK_FAILED":
                await dispatcher.worker_failed(message)
            elif kind == "WORKTREE_CLEANED":
                dispatcher.worktree_cleaned(message)
            elif kind == "HEARTBEAT":
                await websocket.send_json({"type": "HEARTBEAT", "time": now()})
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect(websocket)


@app.websocket('/ws/worker/pi-v1')
async def pi_worker_socket(websocket: WebSocket, authorization: str | None = Header(None)) -> None:
    token = integration_settings().get('worker_token') or settings.worker_token
    if authorization != f'Bearer {token}':
        await websocket.close(code=1008, reason='Unauthorized')
        return
    if SUBPROTOCOL not in websocket.scope['subprotocols']:
        await websocket.close(code=1002, reason='Unsupported Pi Worker protocol')
        return
    await websocket.accept(subprotocol=SUBPROTOCOL)
    if not pi_worker_transport.attach(websocket, guarded=websocket.headers.get("x-pi-worker-guard") == "1",
                                      capabilities=websocket.headers.get("x-pi-worker-capabilities")):
        await websocket.close(code=1013, reason='Pi Worker already connected')
        return
    try:
        pi_workflow.schedule()
        await dispatcher.send_pending_cleanup()
        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict) and message.get("type") in ("WORKTREE_CLEANED", "WORKTREE_CLEANUP_FAILED"):
                pi_workflow.worktree_cleaned(message)
            pi_worker_transport.receive(websocket, message)
    except WebSocketDisconnect:
        pass
    finally:
        pi_worker_transport.detach(websocket)


app.mount("/avatars", StaticFiles(directory=settings.storage_dir / "avatars"), name="avatars")
frontend_dist = ROOT / "frontend" / "dist"
if frontend_dist.exists():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        candidate = frontend_dist / path
        if path and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(frontend_dist / "index.html")
