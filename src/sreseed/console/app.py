"""FastAPI application for the local SRESeed console."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from sreseed.console.models import (
    ChatConversationRequest,
    ChatRequest,
    EvaluationScheduleRequest,
    PromotionRequest,
    TaskRequest,
)
from sreseed.console.scheduling import available_timezone_names
from sreseed.console.service import ConsoleError, ConsoleService
from sreseed.policies import PolicyViolationError
from sreseed.settings import load_settings
from sreseed.storage import AuthorizationError, RegistryError
from sreseed.tools import ToolInvokeRequest

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_LOGGER = logging.getLogger(__name__)


def _sse_event(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    stop = asyncio.Event()

    async def loop() -> None:
        while not stop.is_set():
            with suppress(Exception):
                await asyncio.to_thread(app.state.service.run_due_schedules)
            try:
                await asyncio.wait_for(stop.wait(), timeout=1)
            except TimeoutError:
                continue

    async def monitor() -> None:
        while not stop.is_set():
            try:
                scopes = await asyncio.to_thread(app.state.service.alert_scopes)
                for scope in sorted(scopes | app.state.viewed_alert_scopes):
                    if stop.is_set():
                        break
                    try:
                        await asyncio.to_thread(app.state.service.monitor_alerts, *scope)
                    except Exception as exc:
                        app.state.monitor_errors[scope] = str(exc)
                        _LOGGER.warning("Alert scan failed for %s/%s: %s", *scope, exc)
                    else:
                        app.state.monitor_errors[scope] = None
            except Exception:
                _LOGGER.exception("Cannot enumerate alert monitoring scopes")
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=15)

    workers = [asyncio.create_task(loop()), asyncio.create_task(monitor())]
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*workers)


def create_app(service: ConsoleService) -> FastAPI:
    """Build the console API and serve its single-page interface."""

    app = FastAPI(title="SRESeed Console", docs_url="/api/docs", lifespan=_lifespan)
    app.state.service = service
    app.state.viewed_alert_scopes = set()
    app.state.monitor_errors = {}

    @app.exception_handler(ConsoleError)
    async def handle_console_error(_request: Request, exc: ConsoleError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(RegistryError)
    async def handle_registry_error(_request: Request, exc: RegistryError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(AuthorizationError)
    async def handle_authorization_error(
        _request: Request,
        exc: AuthorizationError,
    ) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.exception_handler(PolicyViolationError)
    async def handle_policy_error(_request: Request, exc: PolicyViolationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.get("/api/clusters")
    def clusters() -> Any:
        return {
            "default_context": service.context,
            "default_namespace": load_settings().cluster.demo_namespace,
            "clusters": [item.model_dump(mode="json") for item in service.list_clusters()],
        }

    @app.get("/api/overview")
    def overview(context: str | None = None) -> Any:
        return service.overview(context=context).model_dump(mode="json")

    @app.get("/api/alerts")
    async def alerts(context: str | None = None, namespace: str | None = None) -> Any:
        scope = (context or service.context, namespace or load_settings().cluster.demo_namespace)
        app.state.viewed_alert_scopes.add(scope)
        records = await asyncio.to_thread(service.alert_center.list_alerts, *scope)
        return {
            "alerts": records,
            "monitor_error": app.state.monitor_errors.get(scope),
            "scanned": scope in app.state.monitor_errors,
        }

    @app.get("/api/agents")
    def agents(context: str | None = None) -> Any:
        return [item.model_dump(mode="json") for item in service.list_agents(context=context)]

    @app.get("/api/tool-gateway/agents/{agent_id}/tools")
    def agent_tools(
        agent_id: str,
        context: str | None = None,
        namespace: str | None = None,
    ) -> Any:
        return [
            item.model_dump(mode="json")
            for item in service.list_agent_tools(
                agent_id,
                context=context,
                namespace=namespace,
            )
        ]

    @app.post("/api/tool-gateway/agents/{agent_id}/invoke")
    def invoke_agent_tool(
        agent_id: str,
        request: ToolInvokeRequest,
    ) -> Any:
        return service.invoke_agent_tool(agent_id, request).model_dump(mode="json")

    @app.get("/api/agents/{agent_id}/messages")
    def agent_messages(
        agent_id: str,
        context: str | None = None,
        limit: int = 200,
    ) -> Any:
        return [
            item.model_dump(mode="json")
            for item in service.list_agent_messages(agent_id, context=context, limit=limit)
        ]

    @app.get("/api/agents/{agent_id}/conversations")
    def chat_conversations(
        agent_id: str,
        context: str | None = None,
        limit: int = 100,
    ) -> Any:
        return [
            item.model_dump(mode="json")
            for item in service.list_chat_conversations(
                agent_id,
                context=context,
                limit=limit,
            )
        ]

    @app.post("/api/agents/{agent_id}/conversations")
    def create_chat_conversation(
        agent_id: str,
        request: ChatConversationRequest,
    ) -> Any:
        return service.create_chat_conversation(agent_id, request).model_dump(mode="json")

    @app.get("/api/agents/{agent_id}/chat")
    def chat_messages(
        agent_id: str,
        context: str | None = None,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> Any:
        return [
            item.model_dump(mode="json")
            for item in service.list_chat_messages(
                agent_id,
                context=context,
                conversation_id=conversation_id,
                limit=limit,
            )
        ]

    @app.post("/api/agents/{agent_id}/chat")
    def create_chat_message(agent_id: str, request: ChatRequest) -> Any:
        return service.chat(agent_id, request).model_dump(mode="json")

    @app.post("/api/agents/{agent_id}/chat/stream")
    async def stream_chat_message(
        agent_id: str,
        request: ChatRequest,
        http_request: Request,
    ) -> StreamingResponse:
        async def events() -> AsyncIterator[str]:
            queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def emit_trace(event: Any) -> None:
                future = asyncio.run_coroutine_threadsafe(
                    queue.put(("trace", event.model_dump(mode="json"))),
                    loop,
                )
                future.result(timeout=5)

            async def run_chat() -> None:
                try:
                    message = await asyncio.to_thread(
                        service.chat,
                        agent_id,
                        request,
                        trace_sink=emit_trace,
                    )
                except (
                    ConsoleError,
                    RegistryError,
                    AuthorizationError,
                    PolicyViolationError,
                ) as exc:
                    await queue.put(("error", {"detail": str(exc)}))
                except Exception:
                    _LOGGER.exception("streaming chat failed for agent %s", agent_id)
                    await queue.put(
                        (
                            "error",
                            {"detail": "对话流处理失败, 请查看控制台服务日志"},
                        )
                    )
                else:
                    await queue.put(("message", message.model_dump(mode="json")))

            worker = asyncio.create_task(run_chat())
            yield _sse_event(
                "status",
                {
                    "phase": "started",
                    "message": "模型已开始分析请求。",
                },
            )
            try:
                while True:
                    if await http_request.is_disconnected():
                        break
                    try:
                        event, payload = await asyncio.wait_for(
                            queue.get(),
                            timeout=10,
                        )
                    except TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    yield _sse_event(event, payload)
                    if event in {"message", "error"}:
                        break
            finally:
                if worker.done():
                    await worker

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/records")
    def records(limit: int = 100) -> Any:
        return service.list_records(limit)

    @app.get("/api/reports")
    def reports(
        limit: int = 100,
        context: str | None = None,
        package_id: str | None = None,
    ) -> Any:
        return [
            item.model_dump(mode="json")
            for item in service.list_report_summaries(
                limit,
                context=context,
                package_id=package_id,
            )
        ]

    @app.get("/api/reports/{report_id}")
    def report(report_id: str) -> Any:
        return service.get_report(report_id)

    @app.get("/api/tasks")
    def tasks(
        limit: int = 50,
        context: str | None = None,
        package_id: str | None = None,
    ) -> Any:
        return service.list_tasks(limit, context=context, package_id=package_id)

    @app.get("/api/services")
    def services(namespace: str | None = None, context: str | None = None) -> Any:
        resolved_namespace = namespace or load_settings().cluster.demo_namespace
        return {
            "namespace": resolved_namespace,
            "context": context or service.context,
            "services": service.list_services(resolved_namespace, context=context),
        }

    @app.get("/api/evaluation-schedule")
    def evaluation_schedule(context: str | None = None) -> Any:
        return service.get_evaluation_schedule(context).model_dump(mode="json")

    @app.get("/api/agent-schedule")
    def agent_schedule(agent_id: str, context: str | None = None) -> Any:
        return service.get_agent_schedule(agent_id, context).model_dump(mode="json")

    @app.get("/api/timezones")
    def timezones() -> Any:
        return {
            "default": "Asia/Shanghai",
            "timezones": available_timezone_names(),
        }

    @app.put("/api/evaluation-schedule")
    def update_evaluation_schedule(request: EvaluationScheduleRequest) -> Any:
        return service.set_evaluation_schedule(request).model_dump(mode="json")

    @app.put("/api/agent-schedule")
    def update_agent_schedule(request: EvaluationScheduleRequest) -> Any:
        return service.set_agent_schedule(request).model_dump(mode="json")

    @app.post("/api/tasks")
    def create_task(request: TaskRequest) -> Any:
        return service.start_task(request).model_dump(mode="json")

    @app.post("/api/promotions")
    def promote(request: PromotionRequest) -> Any:
        return service.promote(request)

    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(_STATIC_DIR / "index.html")

    return app


def serve(database: Path, *, host: str, port: int, context: str) -> None:
    """Start the console against a SQLite registry and Kubernetes context."""

    import uvicorn

    from sreseed.storage import SQLiteRegistry

    application = create_app(ConsoleService(SQLiteRegistry(database), context=context))
    uvicorn.run(application, host=host, port=port)
