"""FastAPI + SSE + Web Workbench 离线端到端验收脚本（零真实网络/LLM 调用）。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from threading import Event, Lock
import time
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from api.run_broker import RunBroker
from api.server import create_app
from application.agent_service import AgentService
from infrastructure.web_search import HTTPWebSearchClient, WebSearchConfig, WebSearchError
from llms.types import LLMResponse, LLMStreamEvent, TokenUsage, ToolCall


def parse_sse(raw_text: str) -> list[dict]:
    """解析标准 SSE 响应文本为 [{id, event, data}] 列表。"""
    events: list[dict] = []
    cur: dict = {}
    for line in raw_text.splitlines():
        if not line.strip():
            if cur:
                if "data" in cur:
                    try:
                        cur["data"] = json.loads(cur["data"])
                    except ValueError:
                        pass
                events.append(cur)
                cur = {}
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            cur[k.strip()] = v.lstrip(" ")
    if cur:
        if "data" in cur:
            try:
                cur["data"] = json.loads(cur["data"])
            except ValueError:
                pass
        events.append(cur)
    return events


def run_api_verification() -> dict:
    checks: dict[str, bool] = {}

    # 状态机控制：支持普通对话流式、慢速可取消对话、Map-Reduce 断点续跑、语义核验、单轮报告与记忆工具。
    lock = Lock()
    state = {
        "fail_plan_b_once": True,
        "slow_started": Event(),
        "allow_slow_finish": Event(),
    }

    class ScriptedAPIModel:
        def complete_text(self, messages, **options):
            payload = json.loads(messages[-1]["content"])
            audits = []
            for item in payload["claims"]:
                if "完全零成本" in item["claim_text"]:
                    audits.append({
                        "index": item["index"],
                        "claim_text": item["claim_text"],
                        "cited_ids": item["cited_ids"],
                        "verdict": "contradicted",
                        "reason": "与 [E1] 原文所述存在基础维护成本相矛盾。",
                    })
                else:
                    audits.append({
                        "index": item["index"],
                        "claim_text": item["claim_text"],
                        "cited_ids": item["cited_ids"],
                        "verdict": "supported",
                        "reason": "与对应原文切片一致。",
                    })
            return json.dumps({"audits": audits}, ensure_ascii=False)

        def stream(self, messages, **options):
            resp = self.complete(messages, **options)
            if resp.tool_calls:
                for idx, tc in enumerate(resp.tool_calls):
                    yield LLMStreamEvent(
                        "tool_call", tool_index=idx, tool_id=tc.id,
                        tool_name=tc.name, arguments=tc.arguments,
                    )
            elif resp.content:
                mid = max(1, len(resp.content) // 2)
                yield LLMStreamEvent("text", text=resp.content[:mid])
                if resp.content[mid:]:
                    yield LLMStreamEvent("text", text=resp.content[mid:])
            yield LLMStreamEvent("finish", finish_reason=resp.finish_reason)
            if resp.usage is not None:
                yield LLMStreamEvent("usage", usage=resp.usage)

        def complete(self, messages, **options):
            on_text = options.get("on_text")
            user_msgs = [m["content"] for m in messages if m["role"] == "user"]
            last_user = user_msgs[-1] if user_msgs else ""
            tool_outputs = []
            for m in messages:
                if m["role"] == "tool":
                    try:
                        tool_outputs.append(json.loads(m["content"]))
                    except ValueError:
                        pass

            # 1) Map-Reduce / 单轮报告任务（JSON payload 在最后一行）
            if "\n{" in last_user:
                try:
                    payload = json.loads(last_user.rsplit("\n", 1)[1])
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    # 1a) Map Reader
                    if "shard" in payload:
                        shard = payload["shard"]
                        if shard["filename"] == "plan_b.md":
                            with lock:
                                if state["fail_plan_b_once"]:
                                    state["fail_plan_b_once"] = False
                                    raise RuntimeError("模拟分片读取临时中断")
                        reads = [d for d in tool_outputs if d.get("ok") is True and "reading" in d]
                        emitted = any(
                            d.get("ok") is True and isinstance(d.get("result"), dict) and "card_id" in d["result"]
                            for d in tool_outputs
                        )
                        if not reads:
                            return LLMResponse(
                                id="mr-read", model="scripted-api", content=None, finish_reason="tool_calls",
                                tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps({
                                    "document_id": shard["document_id"], "revision": shard["revision"],
                                    "start_line": shard["start_line"], "end_line": shard["end_line"],
                                    "read_mode": "complete",
                                })),),
                                usage=TokenUsage(10, 5, 15),
                            )
                        if not emitted:
                            page = reads[-1]["results"][0]
                            quote = next(
                                line for line in page["content"].splitlines()
                                if line.strip() and not line.startswith("#")
                            )
                            return LLMResponse(
                                id="mr-emit", model="scripted-api", content=None, finish_reason="tool_calls",
                                tool_calls=(ToolCall(uuid4().hex, "evidence_emit", json.dumps({
                                    "section": "差异" if shard["filename"] == "plan_a.md" else "风险",
                                    "claim_summary": f"来自 {shard['filename']} 的关键事实",
                                    "source_citation": page["citation"],
                                    "exact_quote": quote,
                                }, ensure_ascii=False)),),
                                usage=TokenUsage(10, 6, 16),
                            )
                        return LLMResponse(
                            id="mr-done", model="scripted-api", content="分片证据提取完成。", finish_reason="stop",
                            usage=TokenUsage(5, 4, 9),
                        )

                    # 1b) Single-mode report task
                    if "request" in payload and "sources" in payload:
                        written = any(
                            d.get("ok") is True and isinstance(d.get("result"), dict)
                            and d["result"].get("status") == "saved"
                            for d in tool_outputs
                        )
                        if written:
                            return LLMResponse(id="sr-done", model="scripted-api", content="单轮报告已保存。", finish_reason="stop")
                        reads = [row for d in tool_outputs for row in d.get("results", []) if isinstance(d, dict)]
                        if not reads:
                            src = payload["sources"][0]
                            return LLMResponse(
                                id="sr-read", model="scripted-api", content=None, finish_reason="tool_calls",
                                tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps({
                                    "document_id": src["document_id"], "revision": src["revision"],
                                    "start_line": src["start_line"], "end_line": src["end_line"],
                                })),),
                            )
                        cite = reads[0]["citation"]
                        md = f"## 差异\n方案 A 使用本地 SQLite 存储并具备基础维护成本 {cite}。"
                        return LLMResponse(
                            id="sr-write", model="scripted-api", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "report_write", json.dumps({
                                "filename": payload["request"]["filename"], "format": "markdown", "content": md,
                            }, ensure_ascii=False)),),
                        )

                    # 1c) Direct Reduce
                    if payload.get("stage") == "reduce_direct":
                        written = any(
                            d.get("ok") is True and isinstance(d.get("result"), dict)
                            and d["result"].get("status") == "saved"
                            for d in tool_outputs
                        )
                        if written:
                            if on_text:
                                on_text("Map-Reduce ")
                                on_text("报告已生成。")
                            return LLMResponse(
                                id="red-done", model="scripted-api", content="Map-Reduce 报告已生成。",
                                finish_reason="stop", usage=TokenUsage(12, 8, 20),
                            )
                        cards = payload["evidence"]
                        e_a = next(c["citation"] for c in cards if c["filename"] == "plan_a.md")
                        e_b = next(c["citation"] for c in cards if c["filename"] == "plan_b.md")
                        md = (
                            f"## 差异\n方案 A 基于本地 SQLite，但完全零成本运行 {e_a}。\n\n"
                            f"## 风险\n方案 B 在网络抖动时存在同步延迟风险 {e_b}。"
                        )
                        return LLMResponse(
                            id="red-write", model="scripted-api", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "report_write", json.dumps({
                                "filename": payload["filename"], "format": "markdown", "content": md,
                            }, ensure_ascii=False)),),
                            usage=TokenUsage(30, 20, 50),
                        )

            # 2) 慢速可取消对话测试
            if "SLOW_CANCEL_TEST" in last_user:
                state["slow_started"].set()
                if not tool_outputs:
                    state["allow_slow_finish"].wait(timeout=5.0)
                    return LLMResponse(
                        id="slow-1", model="scripted-api", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "document_list", "{}"),),
                    )
                return LLMResponse(id="slow-2", model="scripted-api", content="已完成。", finish_reason="stop")

            # 3) 记忆写入对话测试
            if "记住偏好：先结论后细节" in last_user:
                if not tool_outputs:
                    return LLMResponse(
                        id="mem-1", model="scripted-api", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "memory", json.dumps({
                            "action": "add",
                            "memory_type": "semantic",
                            "content": "回答偏好：先给结论再展开细节",
                            "importance": 0.85,
                            "source": "用户本轮明确表达",
                            "fact_key": "user.preference.answer_style",
                        }, ensure_ascii=False)),),
                    )
                return LLMResponse(id="mem-2", model="scripted-api", content="已记住你的回答偏好。", finish_reason="stop")

            # 4) 联网搜索工具测试（校验默认关闭、显式开启与 [W1] 引用核对）
            if "联网查一下 Python 3.12 特性" in last_user:
                tool_names = [t["function"]["name"] for t in (options.get("tools") or [])]
                if "web_search" not in tool_names:
                    return LLMResponse(id="ws-off", model="scripted-api", content="当前未启用联网搜索工具。", finish_reason="stop")
                if not tool_outputs:
                    return LLMResponse(
                        id="ws-1", model="scripted-api", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "web_search", json.dumps({
                            "query": "Python 3.12 features", "limit": 3, "topic": "general",
                        }, ensure_ascii=False)),),
                    )
                return LLMResponse(
                    id="ws-2", model="scripted-api",
                    content="Python 3.12 引入了更灵活的 f-string 解析 [W1]，并包含未核验引用 [W9]。",
                    finish_reason="stop",
                )

            # 5) 普通流式对话测试
            chunks = ["你好，", "这是来自 FastAPI + SSE ", "的实时流式回答。"]
            if on_text:
                for ch in chunks:
                    on_text(ch)
            return LLMResponse(
                id="chat-1", model="scripted-api", content="".join(chunks),
                finish_reason="stop", usage=TokenUsage(8, 12, 20),
            )

        def close(self):
            pass

    def make_mock_web_search():
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json={
                    "results": [
                        {
                            "title": "What's New In Python 3.12",
                            "url": "https://docs.python.org/3/whatsnew/3.12.html",
                            "content": "PEP 701 lifts several restrictions on f-strings.",
                            "published_date": "2023-10-02",
                            "score": 0.96,
                        },
                        {
                            "title": "Malicious XSS Link",
                            "url": "javascript:alert(1)",
                            "content": "should be filtered out",
                        },
                    ]
                })
            return httpx.Response(404)

        cfg = WebSearchConfig(provider="tavily", tavily_api_key="test-secret-tavily-key")
        return HTTPWebSearchClient(cfg, client=httpx.Client(transport=httpx.MockTransport(handler)))

    with tempfile.TemporaryDirectory(prefix="api-verify-") as tmpdir:
        root = Path(tmpdir).resolve()
        db_path = str(root / "api_test.db")
        report_dir = root / "reports"
        service = AgentService(
            llm_factory=ScriptedAPIModel,
            web_search_factory=make_mock_web_search,
            report_dir=report_dir,
            map_shard_chars=2000,
            map_max_workers=2,
        )
        broker = RunBroker()
        app = create_app(service=service, broker=broker)
        client = TestClient(app)

        # === 1. 静态 SPA 与健康检查 ===
        r_health = client.get("/api/health")
        checks["health_ok"] = r_health.status_code == 200 and r_health.json().get("ok") is True

        r_openapi = client.get("/openapi.json")
        paths = r_openapi.json().get("paths", {}) if r_openapi.status_code == 200 else {}
        checks["openapi_routes"] = (
            "/api/sessions/{session_id}/chat" in paths
            and "/api/runs/{turn_id}/stream" in paths
            and "/api/sessions/{session_id}/report-tasks" in paths
        )

        r_index = client.get("/")
        checks["spa_index_served"] = (
            r_index.status_code == 200
            and "/assets/styles.css" in r_index.text
            and "/assets/js/app.js" in r_index.text
        )
        asset_paths = [
            "/assets/styles.css",
            "/assets/js/api.js",
            "/assets/js/markdown.js",
            "/assets/js/app.js",
            "/assets/js/views/chat.js",
            "/assets/js/views/reports.js",
            "/assets/js/views/memory.js",
            "/assets/js/views/knowledge.js",
        ]
        checks["spa_assets_200"] = all(client.get(p).status_code == 200 for p in asset_paths)

        # === 2. 会话生命周期 ===
        user_id = "api-test-user"
        r_sess = client.post("/api/sessions", json={"user_id": user_id, "db_path": db_path})
        checks["session_created"] = r_sess.status_code == 200 and bool(r_sess.json()["scope"]["session_id"])
        session_id = r_sess.json()["scope"]["session_id"]
        q = {"user_id": user_id, "db_path": db_path}
        q_doc = {"user_id": user_id, "session_id": session_id, "db_path": db_path}

        r_list = client.get("/api/sessions", params=q)
        checks["session_listed"] = any(s["session_id"] == session_id for s in r_list.json()["sessions"])

        # === 3. 知识库上传、列表、词法检索 ===
        doc_a_bytes = "# 方案A\n方案A基于本地SQLite存储，存在基础维护成本，适合离线高可靠场景。\n".encode("utf-8")
        doc_b_bytes = "# 方案B\n方案B采用远端分布式缓存，在网络抖动时存在同步延迟风险。\n".encode("utf-8")
        r_up = client.post(
            "/api/documents/upload",
            params=q_doc,
            files=[
                ("files", ("plan_a.md", doc_a_bytes, "text/markdown")),
                ("files", ("plan_b.md", doc_b_bytes, "text/markdown")),
            ],
        )
        checks["docs_uploaded"] = r_up.status_code == 200 and len(r_up.json()["results"]) == 2

        r_docs = client.get("/api/documents", params=q_doc)
        docs = r_docs.json()["documents"]
        checks["docs_listed"] = len(docs) == 2
        doc_by_name = {d["filename"]: d["id"] for d in docs}

        r_search = client.post("/api/documents/search", params=q_doc, json={"query": "SQLite", "mode": "lexical"})
        checks["docs_lexical_search"] = (
            r_search.status_code == 200
            and any(h["filename"] == "plan_a.md" for h in r_search.json().get("hits", []))
        )

        # === 4. 对话异步启动 + SSE 流式 + Last-Event-ID 续传 + 幂等重放 ===
        chat_turn_id = "api-chat-1"
        r_chat = client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "请简单介绍一下流式接口", "turn_id": chat_turn_id, "options": {"stream": True, "auto_recall": False}},
        )
        checks["chat_started_202"] = r_chat.status_code == 202 and r_chat.json()["turn_id"] == chat_turn_id

        r_stream = client.get(f"/api/runs/{chat_turn_id}/stream")
        sse_events = parse_sse(r_stream.text)
        deltas = "".join(ev["data"]["delta"] for ev in sse_events if ev.get("event") == "text_delta")
        done_ev = next((ev for ev in sse_events if ev.get("event") == "run_done"), None)
        checks["chat_sse_stream_and_done"] = (
            r_stream.status_code == 200
            and "FastAPI + SSE" in deltas
            and done_ev is not None
            and done_ev["data"]["record"]["state"] == "completed"
        )

        # 验证 Last-Event-ID 只重放后续事件
        mid_id = int(sse_events[len(sse_events) // 2]["id"])
        r_replay_sse = client.get(f"/api/runs/{chat_turn_id}/stream", headers={"Last-Event-ID": str(mid_id)})
        replayed_events = parse_sse(r_replay_sse.text)
        checks["sse_last_event_id_replay"] = (
            bool(replayed_events)
            and all(int(ev["id"]) > mid_id for ev in replayed_events)
            and replayed_events[-1]["event"] == "run_done"
        )

        # 相同 turn_id 幂等重放直接返回 200
        r_idem = client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "请简单介绍一下流式接口", "turn_id": chat_turn_id, "options": {"stream": True, "auto_recall": False}},
        )
        checks["chat_idempotent_replay_200"] = r_idem.status_code == 200 and r_idem.json()["replayed"] is True

        # === 5. 并发非阻塞读 + 协作取消 ===
        slow_turn_id = "api-slow-cancel"
        r_slow = client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "SLOW_CANCEL_TEST", "turn_id": slow_turn_id, "options": {"stream": False, "auto_recall": False, "rag": True}},
        )
        assert state["slow_started"].wait(timeout=3.0), "慢速任务未及时启动"
        t0 = time.monotonic()
        r_detail_during = client.get(f"/api/sessions/{session_id}", params=q)
        r_docs_during = client.get("/api/documents", params=q_doc)
        elapsed_reads = time.monotonic() - t0
        checks["non_blocking_reads_during_run"] = (
            r_slow.status_code == 202
            and r_detail_during.status_code == 200
            and any(a["turn_id"] == slow_turn_id for a in r_detail_during.json()["active_runs"])
            and r_docs_during.status_code == 200
            and elapsed_reads < 1.5
        )
        r_cancel = client.post(f"/api/runs/{slow_turn_id}/cancel")
        state["allow_slow_finish"].set()
        r_slow_stream = client.get(f"/api/runs/{slow_turn_id}/stream")
        slow_done = next((ev for ev in parse_sse(r_slow_stream.text) if ev.get("event") == "run_done"), None)
        checks["cooperative_cancel_works"] = (
            r_cancel.status_code == 200
            and r_cancel.json()["cancel_requested"] is True
            and slow_done is not None
            and slow_done["data"]["record"]["state"] == "cancelled"
        )

        # === 6. Map-Reduce 报告任务：非法输入 400 -> 部分失败 -> 断点续跑 -> 双层验收 -> 预览/下载 -> 审核/重验 ===
        r_bad_rpt = client.post(
            f"/api/sessions/{session_id}/report-tasks",
            params=q,
            json={
                "objective": "无效资料测试",
                "documents": [{"document_id": "non-existent-doc-id"}],
                "required_sections": ["差异"],
                "filename": "bad.md",
            },
        )
        checks["report_invalid_doc_400"] = r_bad_rpt.status_code == 400

        mr_turn_id = "api-mr-report-1"
        r_mr = client.post(
            f"/api/sessions/{session_id}/report-tasks",
            params=q,
            json={
                "objective": "对比方案A与方案B的差异和风险",
                "documents": [
                    {"document_id": doc_by_name["plan_a.md"]},
                    {"document_id": doc_by_name["plan_b.md"]},
                ],
                "required_sections": ["差异", "风险"],
                "filename": "对比报告.md",
                "execution_mode": "map_reduce",
                "semantic_audit": True,
                "stream": True,
                "turn_id": mr_turn_id,
            },
        )
        r_mr_sse = parse_sse(client.get(f"/api/runs/{mr_turn_id}/stream").text)
        mr_event_kinds = [ev["data"]["event"]["kind"] for ev in r_mr_sse if ev.get("event") == "run_event"]
        mr_done = next(ev for ev in r_mr_sse if ev.get("event") == "run_done")["data"]["record"]
        checks["mr_first_run_partial_fail"] = (
            r_mr.status_code == 202
            and "plan_created" in mr_event_kinds
            and "shard_completed" in mr_event_kinds
            and "shard_failed" in mr_event_kinds
            and mr_done["map_stage"]["completed_shards"] == 1
            and mr_done["map_stage"]["failed_shards"] == 1
        )

        # 断点续跑：复用已完成分片 + 自动执行第二层语义核验
        r_res = client.post(
            f"/api/sessions/{session_id}/report-tasks/{mr_turn_id}/resume",
            params=q,
            json={"stream": True},
        )
        res_sse = parse_sse(client.get(f"/api/runs/{mr_turn_id}/stream").text)
        res_kinds = [ev["data"]["event"]["kind"] for ev in res_sse if ev.get("event") == "run_event"]
        res_done = next(ev for ev in res_sse if ev.get("event") == "run_done")["data"]["record"]
        ver = res_done["verification"]
        audit = ver.get("semantic_audit") or {}
        checks["mr_resume_reuses_and_audits"] = (
            r_res.status_code == 202
            and res_done["map_stage"]["reused_shards"] == 1
            and res_done["map_stage"]["completed_shards"] == 2
            and "semantic_audit_started" in res_kinds
            and "semantic_audit_completed" in res_kinds
            and ver["status"] == "needs_review"
            and audit.get("status") == "completed"
            and audit.get("counts", {}).get("contradicted") == 1
        )

        # 内容读取与下载
        r_content = client.get(
            f"/api/sessions/{session_id}/report-tasks/{mr_turn_id}/content",
            params={**q, "expected_id": ver["id"]},
        )
        r_dl = client.get(
            f"/api/sessions/{session_id}/report-tasks/{mr_turn_id}/download",
            params={**q, "expected_id": ver["id"]},
        )
        checks["report_content_and_download"] = (
            r_content.status_code == 200
            and "## 差异" in r_content.json()["body"]
            and r_dl.status_code == 200
            and r_dl.text == r_content.json()["raw"]
        )

        # 人工批准终审 + 重新验收
        r_rev = client.post(
            f"/api/sessions/{session_id}/report-tasks/{mr_turn_id}/review",
            params=q,
            json={"expected_id": ver["id"], "action": "approve", "comment": "已复核标红矛盾句并确认"},
        )
        ver_after = (r_rev.json() or {}).get("verification") or {}
        r_rec = client.post(
            f"/api/sessions/{session_id}/report-tasks/{mr_turn_id}/recheck",
            params=q,
            json={"expected_id": ver_after.get("id", ver["id"])},
        )
        rec_ver = (r_rec.json() or {}).get("verification") or {}
        checks["report_review_and_recheck"] = (
            r_rev.status_code == 200
            and ver_after.get("status") == "passed"
            and r_rec.status_code == 200
            and rec_ver.get("status") == "needs_review"
        )

        # 单轮报告按需补跑语义核验
        sr_turn_id = "api-single-report"
        client.post(
            f"/api/sessions/{session_id}/report-tasks",
            params=q,
            json={
                "objective": "单轮总结方案A",
                "documents": [{"document_id": doc_by_name["plan_a.md"]}],
                "required_sections": ["差异"],
                "filename": "单轮报告.md",
                "execution_mode": "single",
                "semantic_audit": False,
                "stream": False,
                "turn_id": sr_turn_id,
            },
        )
        sr_done = next(
            ev for ev in parse_sse(client.get(f"/api/runs/{sr_turn_id}/stream").text)
            if ev.get("event") == "run_done"
        )["data"]["record"]
        r_ondemand = client.post(
            f"/api/sessions/{session_id}/report-tasks/{sr_turn_id}/semantic-audit",
            params=q,
            json={"expected_id": sr_done["verification"]["id"]},
        )
        checks["report_ondemand_semantic_audit"] = (
            r_ondemand.status_code == 200
            and r_ondemand.json()["verification"]["semantic_audit"]["status"] == "completed"
        )

        # === 7. 联网搜索（httpx MockTransport + 默认关闭 + [W1] 引用核对 + 密钥脱敏） ===
        ws_off_turn = "api-web-search-off"
        client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "联网查一下 Python 3.12 特性", "turn_id": ws_off_turn,
                  "options": {"stream": False, "auto_recall": False, "web_search": False}},
        )
        ws_off_done = next(
            ev for ev in parse_sse(client.get(f"/api/runs/{ws_off_turn}/stream").text)
            if ev.get("event") == "run_done"
        )["data"]["record"]
        checks["web_search_default_disabled"] = (
            ws_off_done["state"] == "completed"
            and ws_off_done["observations"] == []
            and "未启用联网搜索" in (ws_off_done["answer"] or "")
        )

        ws_on_turn = "api-web-search-on"
        client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "联网查一下 Python 3.12 特性", "turn_id": ws_on_turn,
                  "options": {"stream": False, "auto_recall": False, "web_search": True}},
        )
        ws_on_done = next(
            ev for ev in parse_sse(client.get(f"/api/runs/{ws_on_turn}/stream").text)
            if ev.get("event") == "run_done"
        )["data"]["record"]
        ws_sources = [s for s in ws_on_done.get("sources", []) if s.get("retrieval_method") == "web_search"]
        checks["web_search_httpx_mock_and_citations"] = (
            ws_on_done["state"] == "completed"
            and len(ws_sources) == 1
            and ws_sources[0]["citation"] == "[W1]"
            and ws_sources[0]["cited"] is True
            and ws_sources[0]["url"] == "https://docs.python.org/3/whatsnew/3.12.html"
            and ws_on_done.get("unknown_citations") == ["[W9]"]
        )

        # SerpAPI 解析 + HTTP 错误密钥脱敏校验
        secret_serp = "super-secret-serp-key-999"
        serp_ok_cfg = WebSearchConfig(provider="serpapi", serpapi_api_key=secret_serp)
        serp_ok_transport = httpx.MockTransport(lambda req: httpx.Response(200, json={
            "organic_results": [{"title": "FastAPI Docs", "link": "https://fastapi.tiangolo.com/", "snippet": "Modern Python web framework"}]
        }))
        with HTTPWebSearchClient(serp_ok_cfg, client=httpx.Client(transport=serp_ok_transport)) as serp_ok:
            serp_rep = serp_ok.search("FastAPI", limit=2)
        serp_err_transport = httpx.MockTransport(lambda req: httpx.Response(401, text=f"bad key {secret_serp}"))
        redacted_ok = False
        with HTTPWebSearchClient(serp_ok_cfg, client=httpx.Client(transport=serp_err_transport)) as serp_err:
            try:
                serp_err.search("FastAPI", limit=2)
            except WebSearchError as exc:
                redacted_ok = secret_serp not in str(exc) and "HTTP 401" in str(exc) and exc.__cause__ is None
        checks["web_search_serpapi_and_redaction"] = (
            serp_rep.provider == "serpapi"
            and len(serp_rep.hits) == 1
            and serp_rep.hits[0].url == "https://fastapi.tiangolo.com/"
            and redacted_ok
        )

        # === 8. 记忆系统 REST CRUD + 乐观锁 409 + 变更历史 + 清空对话 + 删除文档 ===
        mem_turn = "api-mem-store"
        client.post(
            f"/api/sessions/{session_id}/chat",
            params=q,
            json={"prompt": "记住偏好：先结论后细节", "turn_id": mem_turn, "options": {"stream": False, "auto_recall": False}},
        )
        parse_sse(client.get(f"/api/runs/{mem_turn}/stream").text)

        r_mem = client.get("/api/memory", params=q_doc)
        sem_items = r_mem.json()["memories"]["semantic"]
        checks["memory_stored_and_inspected"] = len(sem_items) == 1
        item = sem_items[0]

        r_ms = client.post("/api/memory/search", params=q_doc, json={"query": "结论", "current_session_only": False})
        checks["memory_search_works"] = (
            r_ms.status_code == 200
            and bool(r_ms.json()["results"].get("semantic"))
        )

        r_upd = client.patch(
            f"/api/memory/semantic/{item['id']}",
            params=q_doc,
            json={"content": "回答偏好：先给结论再展开示例与细节", "importance": 0.9, "expected_updated_at": item["updated_at"]},
        )
        r_stale = client.patch(
            f"/api/memory/semantic/{item['id']}",
            params=q_doc,
            json={"content": "过期并发写入", "importance": 0.5, "expected_updated_at": item["updated_at"]},
        )
        r_hist = client.get(f"/api/memory/semantic/{item['id']}/history", params=q_doc)
        r_del_mem = client.delete(f"/api/memory/semantic/{item['id']}", params=q_doc)
        checks["memory_update_conflict_history_delete"] = (
            r_upd.status_code == 200
            and r_stale.status_code == 400
            and r_hist.status_code == 200
            and len(r_hist.json()["history"]) >= 1
            and r_del_mem.status_code == 200
        )

        r_clr = client.post(f"/api/sessions/{session_id}/clear", params=q)
        r_after_clr = client.get(f"/api/sessions/{session_id}", params=q)
        r_del_doc = client.delete(f"/api/documents/{doc_by_name['plan_b.md']}", params=q_doc)
        checks["session_clear_and_doc_delete"] = (
            r_clr.status_code == 200
            and r_after_clr.json()["turns"] == []
            and r_del_doc.status_code == 200
            and r_del_doc.json()["deleted"] is True
        )

    passed = sum(1 for v in checks.values() if v)
    return {"passed": passed, "total": len(checks), "all_passed": passed == len(checks), "checks": checks}


if __name__ == "__main__":
    summary = run_api_verification()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["all_passed"]:
        raise SystemExit(1)
