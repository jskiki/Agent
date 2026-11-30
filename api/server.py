"""FastAPI + SSE 应用入口：python -X utf8 -m api.server。"""
from dataclasses import asdict
import os
from pathlib import Path
from threading import RLock
from urllib.parse import quote
from uuid import uuid4

from fastapi import FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from api.run_broker import ActiveRun, RunBroker
from api.schemas import (
    CandidateReviewDTO, ChatRequestDTO, CreateSessionDTO, DocumentSearchDTO,
    MemorySearchDTO, MemoryUpdateDTO, ReportExpectedIdDTO, ReportResumeDTO,
    ReportReviewDTO, ReportTaskCreateDTO, SyncIndexesDTO,
)
from application.agent_service import AcceptanceWorkspace, AgentService
from application.conversation import AcceptanceSession, DEFAULT_DB_PATH, SessionScope, TurnJournal
from application.report_task import SOURCE_MARKER
from application.run_progress import event_row
from infrastructure.settings import PROJECT_ROOT
from infrastructure.storage.report_store import ReportInputError, ReportStorageError
from memory.facts import FactConflictError
from rag import RAGInputError


WEB_DIR = PROJECT_ROOT / "web"


def _serialize_turn(record) -> dict:
    data = asdict(record)
    data["event_rows"] = [event_row(ev) for ev in data.get("events", ())]
    return data


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FactConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (ValueError, RAGInputError, ReportInputError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, ReportStorageError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=500, detail=f"服务内部错误（{type(exc).__name__}）")


def create_app(*, service: AgentService | None = None, broker: RunBroker | None = None) -> FastAPI:
    app = FastAPI(
        title="Hello Agent · 可验证个人知识助手",
        version="2.0.0",
        description="基于原生 Function Calling、多层长期记忆、混合 RAG 与 Map-Reduce 双层报告验收的 Agent 工作台 API。",
    )
    svc = service or AgentService()
    run_broker = broker or RunBroker()
    workspace = AcceptanceWorkspace()
    ws_lock = RLock()

    def _get_or_create_session(user_id: str, session_id: str | None, db_path: str) -> AcceptanceSession:
        scope = SessionScope(user_id, session_id if session_id is not None else str(uuid4()), db_path)
        with ws_lock:
            session = workspace.sessions.get(scope)
            if session is None:
                session = AcceptanceSession(scope)
                workspace.sessions[scope] = session
            workspace.active = session
            return session

    def _load_session_snapshot(user_id: str, session_id: str | None, db_path: str) -> AcceptanceSession:
        """从 SQLite 读取最新会话快照，避免与后台运行中的 session.lock 互相阻塞。"""
        scope = SessionScope(user_id, session_id if session_id is not None else str(uuid4()), db_path)
        snapshot = AcceptanceSession(scope)
        snapshot.refresh()
        return snapshot

    # ===== 健康检查 =====
    @app.get("/api/health")
    def health():
        return {"ok": True, "service": "hello-agent", "default_db_path": DEFAULT_DB_PATH}

    # ===== 会话管理 =====
    @app.get("/api/sessions")
    def list_sessions(
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
        limit: int = Query(default=100, ge=1, le=200),
    ):
        try:
            rows = workspace.history(user_id, db_path, limit=limit)
            return {"user_id": user_id, "db_path": db_path, "sessions": rows}
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/sessions")
    def create_session(body: CreateSessionDTO):
        try:
            session = _get_or_create_session(body.user_id, body.session_id, body.db_path)
            snapshot = _load_session_snapshot(session.scope.user_id, session.scope.session_id, session.scope.db_path)
            return {
                "scope": asdict(snapshot.scope),
                "turns": [_serialize_turn(t) for t in snapshot.turns],
                "active_runs": run_broker.active_for_session(
                    user_id=snapshot.scope.user_id,
                    session_id=snapshot.scope.session_id,
                    db_path=snapshot.scope.db_path,
                ),
            }
        except Exception as exc:
            raise _http_error(exc)

    @app.get("/api/sessions/{session_id}")
    def get_session_detail(
        session_id: str,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return {
                "scope": asdict(snapshot.scope),
                "turns": [_serialize_turn(t) for t in snapshot.turns],
                "active_runs": run_broker.active_for_session(
                    user_id=snapshot.scope.user_id,
                    session_id=snapshot.scope.session_id,
                    db_path=snapshot.scope.db_path,
                ),
            }
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/sessions/{session_id}/clear")
    def clear_session_recent(
        session_id: str,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            session.clear_recent()
            return {"ok": True}
        except Exception as exc:
            raise _http_error(exc)

    # ===== 对话（异步启动 + SSE 实时流） =====
    @app.post("/api/sessions/{session_id}/chat", status_code=202)
    def start_chat(
        session_id: str,
        body: ChatRequestDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            snapshot = _load_session_snapshot(session.scope.user_id, session.scope.session_id, session.scope.db_path)
            options = body.options.to_domain()
            turn_id = (body.turn_id or str(uuid4())).strip()
            existing = snapshot.receipts.get(turn_id)
            if existing is not None:
                TurnJournal._verify_submission(existing, body.prompt.strip(), options)
                return JSONResponse(
                    status_code=200,
                    content={"turn_id": turn_id, "replayed": True, "record": _serialize_turn(existing)},
                )
        except Exception as exc:
            raise _http_error(exc)

        def target(run: ActiveRun):
            def on_event(event):
                ev = asdict(event)
                run.publish("run_event", {"event": ev, "row": event_row(ev)})

            def on_text(delta: str):
                run.publish("text_delta", {"delta": delta})

            record = svc.chat(
                session, body.prompt, options, turn_id=turn_id,
                on_event=on_event, on_text=on_text if options.stream else None,
                cancellation=run.cancellation,
            )
            run.finish(final_record=_serialize_turn(record))

        run, started = run_broker.start(
            turn_id, user_id=session.scope.user_id, session_id=session.scope.session_id,
            db_path=session.scope.db_path, kind="chat", target=target,
        )
        return {"turn_id": run.turn_id, "started": started, "replayed": False, "stream_url": f"/api/runs/{run.turn_id}/stream"}

    # ===== 运行实时流 SSE & 取消 =====
    @app.get("/api/runs/{turn_id}/stream")
    async def stream_run(
        turn_id: str,
        last_event_id_query: int = Query(default=0, alias="last_event_id", ge=0),
        last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    ):
        run = run_broker.get(turn_id)
        if run is None:
            raise HTTPException(status_code=404, detail="未找到对应的活跃或近期运行记录")
        cursor = last_event_id_query
        if last_event_id_header and last_event_id_header.isdigit():
            cursor = max(cursor, int(last_event_id_header))
        return StreamingResponse(
            run.stream(last_event_id=cursor),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/runs/{turn_id}/cancel")
    def cancel_run(turn_id: str):
        cancelled = run_broker.cancel(turn_id)
        return {"ok": True, "turn_id": turn_id, "cancel_requested": cancelled}

    # ===== 报告任务（单轮 / Map-Reduce + 续跑 + 双层验收 + 审核 + 下载） =====
    @app.post("/api/sessions/{session_id}/report-tasks", status_code=202)
    def start_report_task(
        session_id: str,
        body: ReportTaskCreateDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            snapshot = _load_session_snapshot(session.scope.user_id, session.scope.session_id, session.scope.db_path)
            request = body.to_domain()
            turn_id = (body.turn_id or str(uuid4())).strip()
            existing = snapshot.receipts.get(turn_id)
            if existing is not None:
                from application.conversation import RunOptions
                TurnJournal._verify_submission(
                    existing, request.objective, RunOptions(auto_recall=False, rag=True, stream=body.stream),
                    request.model_dump(mode="json"),
                )
                return JSONResponse(
                    status_code=200,
                    content={"turn_id": turn_id, "replayed": True, "record": _serialize_turn(existing)},
                )
            # 提前校验任务契约、文件名与资料范围，非法输入立即返回 400。
            svc._capture_report_task(snapshot, request)
        except Exception as exc:
            raise _http_error(exc)

        def target(run: ActiveRun):
            def on_event(event):
                ev = asdict(event)
                run.publish("run_event", {"event": ev, "row": event_row(ev)})

            def on_text(delta: str):
                run.publish("text_delta", {"delta": delta})

            record = svc.run_report_task(
                session, request, turn_id=turn_id, stream=body.stream,
                on_event=on_event, on_text=on_text if body.stream else None,
                cancellation=run.cancellation,
            )
            run.finish(final_record=_serialize_turn(record))

        run, started = run_broker.start(
            turn_id, user_id=session.scope.user_id, session_id=session.scope.session_id,
            db_path=session.scope.db_path, kind="report_task", target=target,
        )
        return {"turn_id": run.turn_id, "started": started, "replayed": False, "stream_url": f"/api/runs/{run.turn_id}/stream"}

    @app.post("/api/sessions/{session_id}/report-tasks/{turn_id}/resume", status_code=202)
    def resume_report_task(
        session_id: str,
        turn_id: str,
        body: ReportResumeDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            snapshot = _load_session_snapshot(session.scope.user_id, session.scope.session_id, session.scope.db_path)
            record = snapshot.receipts.get(turn_id)
            if record is None or record.task is None:
                raise HTTPException(status_code=404, detail="报告任务不存在")
            if record.task.get("resolved_mode") != "map_reduce":
                raise ValueError("仅 Map-Reduce 报告任务支持断点续跑")
            if record.state == "running":
                raise ValueError("该任务当前正在运行中")
            if record.verification and record.verification.get("status") in ("passed", "needs_review"):
                raise ValueError("该报告任务已完成验收或待审核，无需续跑")
        except HTTPException:
            raise
        except Exception as exc:
            raise _http_error(exc)

        def target(run: ActiveRun):
            def on_event(event):
                ev = asdict(event)
                run.publish("run_event", {"event": ev, "row": event_row(ev)})

            def on_text(delta: str):
                run.publish("text_delta", {"delta": delta})

            updated = svc.resume_report_task(
                session, turn_id, stream=body.stream,
                on_event=on_event, on_text=on_text if body.stream else None,
                cancellation=run.cancellation,
            )
            run.finish(final_record=_serialize_turn(updated))

        run, started = run_broker.start(
            turn_id, user_id=session.scope.user_id, session_id=session.scope.session_id,
            db_path=session.scope.db_path, kind="resume_report_task", target=target,
        )
        return {"turn_id": run.turn_id, "started": started, "stream_url": f"/api/runs/{run.turn_id}/stream"}

    @app.post("/api/sessions/{session_id}/report-tasks/{turn_id}/semantic-audit")
    def run_semantic_audit_endpoint(
        session_id: str,
        turn_id: str,
        body: ReportExpectedIdDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            verification = svc.run_report_semantic_audit(session, turn_id, expected_id=body.expected_id)
            return {"verification": verification, "record": _serialize_turn(session.receipts[turn_id])}
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/sessions/{session_id}/report-tasks/{turn_id}/review")
    def review_report_task_endpoint(
        session_id: str,
        turn_id: str,
        body: ReportReviewDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            verification = svc.review_report_task(
                session, turn_id, expected_id=body.expected_id, action=body.action, comment=body.comment,
            )
            return {"verification": verification, "record": _serialize_turn(session.receipts[turn_id])}
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/sessions/{session_id}/report-tasks/{turn_id}/recheck")
    def recheck_report_task_endpoint(
        session_id: str,
        turn_id: str,
        body: ReportExpectedIdDTO,
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            session = _get_or_create_session(user_id, session_id, db_path)
            verification = svc.recheck_report_task(session, turn_id, expected_id=body.expected_id)
            return {"verification": verification, "record": _serialize_turn(session.receipts[turn_id])}
        except Exception as exc:
            raise _http_error(exc)

    @app.get("/api/sessions/{session_id}/report-tasks/{turn_id}/content")
    def get_report_content(
        session_id: str,
        turn_id: str,
        expected_id: str = Query(..., min_length=1),
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            raw = svc.report_task_download(snapshot, turn_id, expected_id=expected_id).decode("utf-8")
            body_text, appendix = raw.split(SOURCE_MARKER, 1) if SOURCE_MARKER in raw else (raw, "")
            record = snapshot.receipts[turn_id]
            return {
                "filename": record.verification["report"]["filename"],
                "sha256": record.verification["report"]["sha256"],
                "size_bytes": record.verification["report"]["size_bytes"],
                "body": body_text,
                "appendix": appendix,
                "raw": raw,
            }
        except Exception as exc:
            raise _http_error(exc)

    @app.get("/api/sessions/{session_id}/report-tasks/{turn_id}/download")
    def download_report(
        session_id: str,
        turn_id: str,
        expected_id: str = Query(..., min_length=1),
        user_id: str = Query(default="acceptance-user-a"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            payload = svc.report_task_download(snapshot, turn_id, expected_id=expected_id)
            filename = snapshot.receipts[turn_id].verification["report"]["filename"]
            encoded = quote(filename)
            return Response(
                content=payload,
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded}"},
            )
        except Exception as exc:
            raise _http_error(exc)

    # ===== 知识库（RAG） =====
    @app.get("/api/documents")
    def list_documents(
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return {
                "documents": svc.documents(snapshot),
                "index_status": svc.document_index_status(snapshot),
            }
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/documents/upload")
    async def upload_documents(
        files: list[UploadFile] = File(...),
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            reports = []
            for upload in files:
                data = await upload.read()
                report = svc.ingest_document(snapshot, data, filename=upload.filename or "document.txt")
                reports.append({"filename": upload.filename, **report})
            return {"results": reports}
        except Exception as exc:
            raise _http_error(exc)

    @app.delete("/api/documents/{document_id}")
    def delete_document_endpoint(
        document_id: str,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            deleted = svc.delete_document(snapshot, document_id)
            return {"ok": True, "deleted": deleted}
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/documents/search")
    def search_documents_endpoint(
        body: DocumentSearchDTO,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.retrieve_documents(snapshot, body.query, mode=body.mode)
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/documents/sync")
    def sync_documents_endpoint(
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.sync_document_vectors(snapshot)
        except Exception as exc:
            raise _http_error(exc)

    # ===== 记忆系统 =====
    @app.get("/api/memory")
    def inspect_memory(
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
        limit: int = Query(default=30, ge=1, le=100),
        current_session_only: bool = Query(default=False),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.inspect(snapshot, limit=limit, current_session_only=current_session_only)
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/memory/search")
    def search_memory_endpoint(
        body: MemorySearchDTO,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.search(
                snapshot, body.query, body.options.to_domain(),
                current_session_only=body.current_session_only,
            )
        except Exception as exc:
            raise _http_error(exc)

    @app.patch("/api/memory/{memory_type}/{memory_id}")
    def update_memory_endpoint(
        memory_type: str,
        memory_id: str,
        body: MemoryUpdateDTO,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.update_memory(
                snapshot, memory_id, memory_type=memory_type, content=body.content,
                importance=body.importance, expected_updated_at=body.expected_updated_at,
            )
        except Exception as exc:
            raise _http_error(exc)

    @app.delete("/api/memory/{memory_type}/{memory_id}")
    def delete_memory_endpoint(
        memory_type: str,
        memory_id: str,
        purge_history: bool = Query(default=False),
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.delete_memory(snapshot, memory_id, memory_type=memory_type, purge_history=purge_history)
        except Exception as exc:
            raise _http_error(exc)

    @app.get("/api/memory/semantic/{memory_id}/history")
    def memory_history_endpoint(
        memory_id: str,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return {"history": svc.history(snapshot, memory_id)}
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/memory/candidates/{candidate_id}/review")
    def review_candidate_endpoint(
        candidate_id: str,
        body: CandidateReviewDTO,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.review_candidate(snapshot, candidate_id, action=body.action, content=body.content)
        except Exception as exc:
            raise _http_error(exc)

    @app.post("/api/memory/sync")
    def sync_memory_indexes_endpoint(
        body: SyncIndexesDTO,
        user_id: str = Query(default="acceptance-user-a"),
        session_id: str = Query(default="default"),
        db_path: str = Query(default=DEFAULT_DB_PATH),
    ):
        try:
            snapshot = _load_session_snapshot(user_id, session_id, db_path)
            return svc.sync_indexes(snapshot, body.options.to_domain())
        except Exception as exc:
            raise _http_error(exc)

    # ===== 前端静态文件 =====
    if WEB_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=str(WEB_DIR)), name="web_assets")

        @app.get("/", include_in_schema=False)
        def serve_index():
            return FileResponse(WEB_DIR / "index.html")

    return app


app = create_app()


def main():
    import uvicorn

    host = os.getenv("AGENT_HOST", "127.0.0.1")
    port = int(os.getenv("AGENT_PORT", "8000"))
    uvicorn.run("api.server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
