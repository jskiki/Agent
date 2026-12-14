"""Agent 端到端验证脚本：--offline 检查报告任务全链路，--live 启用真实模型调用。"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from application.agent_service import AgentService, AgentWorkspace, RunOptions
from llms import LLMClient


def run_acceptance(llm_factory, *, thinking="provider_default"):
    if thinking not in ("provider_default", "enabled", "disabled"):
        raise ValueError("Invalid thinking mode.")
    wire, final_hashes, known_protocols, model_names = [], [], set(), set()

    class Recorder:
        def __init__(self):
            self.client = llm_factory()
            config = getattr(self.client, "config", None)
            if thinking != "provider_default" and getattr(config, "provider", None) != "deepseek":
                self.client.close()
                raise ValueError("Explicit thinking mode is supported only for DeepSeek.")
            model_names.add(getattr(config, "model", "scripted-test"))

        def complete(self, messages, **options):
            assistants = [row for row in messages if row["role"] == "assistant"]
            hashes = [hashlib.sha256(row["reasoning_content"].encode()).hexdigest()
                      for row in assistants if isinstance(row.get("reasoning_content"), str)]
            wire.append({"assistant_messages": len(assistants), "protocol_fields": len(hashes),
                         "known_protocols": all(value in known_protocols for value in hashes), "hashes": hashes})
            if thinking != "provider_default":
                options["extra_body"] = {"thinking": {"type": thinking}}
            response = self.client.complete(messages, **options)
            digest = None
            if response.reasoning_content is not None:
                digest = hashlib.sha256(response.reasoning_content.encode()).hexdigest()
                known_protocols.add(digest)
            if not response.tool_calls:
                final_hashes.append(digest)
            return response

        def close(self):
            self.client.close()

    phases = []
    with tempfile.TemporaryDirectory(prefix="agent-acceptance-") as directory:
        root = Path(directory).resolve()
        session = AgentWorkspace().activate("acceptance", "session", str(root / "memory.db"))
        service = AgentService(llm_factory=Recorder)
        code, keyword = uuid4().hex[:12], "probe_" + uuid4().hex[:12]
        middle = "padding " * 1600 + "\n"
        selected = f"BEGIN_CODE={code}\n" + middle + f"END_CODE={code}\n"
        content = f"Keyword: {keyword}\n" + selected + "Excluded last line\n"
        imported = service.ingest_document(session, content.encode(), filename="acceptance.md")
        # A distractor prevents a successful answer from proving retrieval by itself.
        service.ingest_document(session, b"Unrelated service settings\n", filename="unrelated.md")
        options = RunOptions(auto_recall=False, rag=True)

        def phase(name, prompt):
            record = service.chat(session, prompt, options, turn_id=name)
            payloads = []
            for item in record.observations:
                try:
                    payloads.append((item, json.loads(item["output"])))
                except (ValueError, TypeError):
                    payloads.append((item, {}))
            result = {"name": name, "state": record.state, "error_type": record.error_type,
                      "tool_names": [row["tool_name"] for row in record.observations], "checks": {}}
            phases.append(result)
            return record, payloads, result["checks"]

        record, payloads, checks = phase("search", f"Acceptance search: use rag_search with keyword {keyword} "
            "to find BEGIN_CODE in the imported knowledge base. Answer with CODE=<the actual code> and its citation. "
            "Do not write memories or reports.")
        hits = [hit for item, data in payloads if item["tool_name"] == "rag_search" and data.get("ok") is True
                for hit in data.get("results", [])]
        checks.update(completed=record.state == "completed", actual_retrieval=any(code in hit.get("content", "") for hit in hits),
                      grounded_answer=code in (record.answer or ""),
                      actual_citation=bool(record.sources) and any(row["cited"] for row in record.sources)
                                      and not record.unknown_citations)

        record, payloads, checks = phase("read", "Acceptance read: first use document_list to find acceptance.md "
            "and its actual ID/revision. Then use document_read in complete mode to read ALL of lines 2 through 4. "
            "Continue with next_offset until the selected range is complete. This includes a long single line. "
            "Finish with CODE=<actual code> after checking both BEGIN_CODE and END_CODE. Do not export or write memories.")
        pages = [row for item, data in payloads if item["tool_name"] == "document_read" and data.get("ok") is True
                 for row in data.get("results", []) if row.get("document_id") == imported["document_id"]
                 and row.get("range_start_line") == 2 and row.get("range_end_line") == 4]
        # Verify exact contiguous coverage from actual source bytes, not the model's claim.
        offset, recovered = len(content.splitlines(keepends=True)[0]), ""
        for row in sorted(pages, key=lambda item: (item["start_char"], item["end_char"])):
            if row["start_char"] <= offset < row["end_char"]:
                recovered += row["content"][offset - row["start_char"]:]
                offset = row["end_char"]
        progress = [row for row in record.reading_progress if row["document_id"] == imported["document_id"]]
        checks.update(completed=record.state == "completed", multiple_read_pages=len(pages) >= 2,
                      exact_selected_text=recovered == selected,
                      range_complete=bool(progress) and all(row["state"] == "complete" for row in progress),
                      grounded_answer=code in (record.answer or ""),
                      revision_pinned=bool(pages) and all(row["revision"] == imported["revision"] for row in pages))
        phases[-1]["reading_progress"] = record.reading_progress

        record, _, checks = phase("reports", f"Acceptance reports: save three reports using report_write, CODE={code}. "
            f"Markdown filename check.md, content '# Check\\n{code}'; TXT filename check.txt, content '{code}'; "
            f"JSON filename check.json, content a JSON object with code='{code}'. Use real report receipts. "
            "No other tools or memory writes. Finish with Saved CODE=<code> and real paths.")
        formats, hashes_ok, json_ok, contents_ok = set(), True, False, True
        for report in record.reports:
            path = Path(report["path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                hashes_ok = False
                continue
            data = path.read_bytes()
            formats.add(report["format"])
            hashes_ok &= len(data) == report["size_bytes"] and hashlib.sha256(data).hexdigest() == report["sha256"]
            contents_ok &= code.encode() in data
            if report["format"] == "json":
                try:
                    json_ok = json.loads(data) == {"code": code}
                except ValueError:
                    pass
        checks.update(completed=record.state == "completed", three_actual_formats=formats == {"markdown", "txt", "json"}
                      and len(record.reports) == 3, hashes_verified=hashes_ok and bool(record.reports),
                      expected_json=json_ok, actual_code=contents_ok and bool(record.reports))

        previous_hash = final_hashes[-1] if final_hashes else None
        request_start = len(wire)
        record, _, checks = phase("next_turn", "Acceptance next turn: what code did you just read and save? "
            "Use this session's previous answer, do not call a tool. Answer CODE=<code>.")
        checks.update(completed=record.state == "completed", session_recalled=code in (record.answer or ""),
                      protocol_restored=previous_hash is None or (request_start < len(wire)
                                                                 and previous_hash in wire[request_start]["hashes"]),
                      no_extra_tools=not record.observations)
        inspected = json.dumps(service.inspect(session), ensure_ascii=False)
        common = {"protocol_roundtrip": all(row["known_protocols"] for row in wire),
                  "protocol_not_in_memory_records": '"reasoning_content"' not in inspected,
                  "shell_disabled": all("shell_execute" not in row["tool_names"] for row in phases)}
    # Only summaries survive temporary database/report cleanup; no protocol or model text is saved.
    return {"status": "passed" if all(all(row["checks"].values()) for row in phases) and all(common.values()) else "failed",
            "models": sorted(model_names), "thinking": thinking, "model_requests": len(wire),
            "temporary_storage_cleaned": True, "checks": common, "phases": phases}


def run_report_task_acceptance():
    """在临时存储中驱动真实应用/执行器，模型用确定性响应替代，不请求网络。"""
    from application.report_task import ReportTaskRequest, DocumentSelection, ReportTask
    from infrastructure.storage.sqlite_store import SQLiteStore
    from infrastructure.storage.report_store import ReportStore, ReportStorageError
    from application.conversation import session_store
    from dataclasses import asdict
    from rag.repository import RAGRepository
    from tools.document_tool import DocumentReadTool, DocumentListTool
    from llms import LLMResponse, ToolCall

    checks, requests = {}, []

    def require(name, condition):
        checks[name] = bool(condition)
        if not condition:
            raise AssertionError(name)

    def refused(name, operation):
        try:
            operation()
        except (ValueError, ReportStorageError):
            require(name, True)
        else:
            require(name, False)

    class ReportModel:
        def __init__(self, mode="normal"):
            self.mode, self.written = mode, False

        def complete(self, messages, **options):
            requests.append(1)
            task = json.loads(next(row["content"] for row in messages if row["role"] == "user").rsplit("\n", 1)[1])
            request = task["request"]
            if self.written:
                if self.mode == "execution_failure":
                    raise RuntimeError("offline interrupted model")
                return LLMResponse(id="offline", model="offline", content="报告已保存，等待验收。", finish_reason="stop")
            outputs = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
            reads = [row for data in outputs for row in data.get("results", [])]
            latest = {row["document_id"]: data for data in outputs for row in data.get("results", [])}
            calls = []
            if self.mode != "no_read":
                for source in task["sources"]:
                    data = latest.get(source["document_id"])
                    if data is None:
                        args = {"document_id": source["document_id"], "revision": source["revision"],
                                "start_line": source["start_line"], "end_line": source["end_line"]}
                        if self.mode == "partial":
                            args["end_line"] = source["start_line"]
                        if self.mode == "suffix_only":
                            args["start_line"] = source["end_line"]
                        calls.append(("document_read", args))
                    elif data.get("has_more"):
                        calls.append(("document_read", data["reading"]["next_arguments"]))
            if not calls:
                citations = " ".join(dict.fromkeys(row["citation"] for row in reads)) or "[R999]"
                if self.mode == "unknown_citation":
                    citations = "[R999]"
                if self.mode == "malformed_citation":
                    citations += " [R01]"
                sections = request["required_sections"][:-1] if self.mode == "missing_section" else request["required_sections"]
                content = "\n\n".join("## " + name + "\n实际资料中的比较与分析结论。" + citations for name in sections)
                if self.mode == "empty_section":
                    content = "\n\n".join("## " + name for name in sections) + "\n" + citations
                if self.mode == "fenced_heading":
                    content = "```markdown\n" + content + "\n```"
                calls = [("report_write", {"filename": request["filename"], "format": "markdown", "content": content})]
                if self.mode == "needs_input":
                    calls = [("request_materials", {"reason": "请补充方案的实际费用数据"})]
                self.written = True
            return LLMResponse(id="offline", model="offline", content=None, finish_reason="tool_calls",
                tool_calls=tuple(ToolCall(uuid4().hex, name, json.dumps(args, ensure_ascii=False)) for name, args in calls))

        def close(self):
            pass

    with tempfile.TemporaryDirectory(prefix="report-task-acceptance-") as directory:
        root = Path(directory)
        workspace = AgentWorkspace()
        session = workspace.activate("report-user", "report-session", str(root / "archive.db"))
        service = AgentService(llm_factory=ReportModel)
        a = service.ingest_document(session, "# 方案 A\n方案 A 使用本地数据库。\n成本较低。\n".encode(), filename="a.md")
        b = service.ingest_document(session, "# 方案 B\n方案 B 使用远端服务。\n需要联网。\n".encode(), filename="b.md")
        request = ReportTaskRequest(objective="比较方案", documents=tuple(DocumentSelection(document_id=row["document_id"])
                                   for row in (a, b)), required_sections=("差异", "风险", "建议"))

        def run(mode="normal", identity=None, requested=request):
            service.llm_factory = lambda: ReportModel(mode)
            return service.run_report_task(session, requested, turn_id=identity or uuid4().hex)

        record = run(identity="stable-submission")
        require("hard_checks_pass", record.state == "completed" and record.verification["status"] == "needs_review")
        require("business_not_auto_completed", not record.task_reviews)
        require("fixed_contract", record.task["request"] == request.model_dump(mode="json"))
        payload = service.report_task_download(session, record.turn_id, expected_id=record.verification["id"])
        require("durable_sources", b"report-task-sources" in payload and a["document_id"].encode() in payload)
        count = len(requests)
        run(identity="stable-submission")
        require("submission_replayed", len(requests) == count)
        changed = request.model_copy(update={"required_sections": ("不同要求",)})
        refused("changed_contract_rejected", lambda: run(identity="stable-submission", requested=changed))
        require("rejected_before_model", len(requests) == count)
        original = record.verification["id"]
        service.review_report_task(session, record.turn_id, expected_id=original, action="approve", comment="已核对")
        require("human_approval_completes", record.verification["status"] == "passed" and len(record.task_reviews) == 1)
        refused("stale_review_rejected", lambda: service.review_report_task(session, record.turn_id,
                expected_id=original, action="reject", comment="旧页面"))
        reopened = AgentWorkspace().activate("report-user", "report-session", str(root / "archive.db"))
        require("review_survives_restart", reopened.receipts[record.turn_id].verification["status"] == "passed")
        with session_store(session.scope) as archive:
            refused("conditional_review_write", lambda: archive.save_verification(
                session.scope.user_id, session.scope.session_id, record.turn_id,
                expected_id=original, verification={"id": "stale", "status": "passed"}))
        for mode, code in (("unknown_citation", "citations"), ("missing_section", "section:建议"),
                           ("malformed_citation", "citations"),
                           ("empty_section", "section:差异"), ("fenced_heading", "section:差异"),
                           ("partial", "reading:" + a["document_id"]), ("no_read", "citations"),
                           ("suffix_only", "reading:" + a["document_id"]),
                           ("execution_failure", "execution")):
            failed = run(mode)
            require(mode, failed.verification["status"] == "failed" and
                    any(row["code"] == code and row["status"] == "failed" for row in failed.verification["checks"]))
        pending = run()
        refused("rejection_requires_reason", lambda: service.review_report_task(session, pending.turn_id,
                expected_id=pending.verification["id"], action="reject"))
        service.review_report_task(session, pending.turn_id, expected_id=pending.verification["id"],
                                   action="reject", comment="结论需补充原文依据")
        require("human_rejection", pending.verification["status"] == "failed")
        require("material_gap_is_explicit", run("needs_input").verification["status"] == "needs_input")
        bounded = request.model_copy(update={"documents": (DocumentSelection(document_id=a["document_id"], start_line=2, end_line=2),)})
        require("selected_range_supported", run(requested=bounded).verification["status"] == "needs_review")

        with SQLiteStore(session.scope.db_path) as sql:
            repository = RAGRepository(sql)
            task = ReportTask.model_validate_json(json.dumps(record.task))
            other = service.ingest_document(session, b"Unselected source", filename="other.md")
            read = DocumentReadTool(repository, user_id=session.scope.user_id, sources=task.sources)
            require("unselected_read_blocked", json.loads(read.run({"document_id": other["document_id"]}))["ok"] is False)
            listing = DocumentListTool(repository, user_id=session.scope.user_id, document_ids=[a["document_id"]])
            require("listing_is_scoped", [row["document_id"] for row in json.loads(listing.run({}))["documents"]] == [a["document_id"]])
        outsider = workspace.activate("another-user", "other", session.scope.db_path)
        refused("cross_user_source_rejected", lambda: service.run_report_task(outsider, request))

        long = service.ingest_document(session, ("长行内容" * 4000 + "\n结束\n").encode(), filename="long.md")
        long_request = request.model_copy(update={"documents": (DocumentSelection(document_id=long["document_id"]),)})
        require("paged_reading", run(requested=long_request).verification["status"] == "needs_review")
        modified = run()
        Path(modified.verification["report"]["path"]).write_bytes(b"tampered")
        refused("tampered_download_blocked", lambda: service.report_task_download(session, modified.turn_id,
                                                            expected_id=modified.verification["id"]))
        require("tamper_invalidates_verdict", modified.verification["status"] == "failed")
        missing = run()
        Path(missing.verification["report"]["path"]).unlink()
        service.recheck_report_task(session, missing.turn_id, expected_id=missing.verification["id"])
        require("missing_file_fails", missing.verification["status"] == "failed")
        stale_source = run()
        service.ingest_document(session, b"Changed source revision", filename="a.md")
        service.review_report_task(session, stale_source.turn_id, expected_id=stale_source.verification["id"], action="approve")
        require("updated_source_blocks_approval", stale_source.verification["status"] == "needs_input" and not stale_source.task_reviews)
        service.ingest_document(session, "# 方案 A\n恢复原文。\n".encode(), filename="a.md")
        deleted_source = run()
        service.delete_document(session, a["document_id"])
        service.recheck_report_task(session, deleted_source.turn_id, expected_id=deleted_source.verification["id"])
        require("deleted_source_needs_input", deleted_source.verification["status"] == "needs_input")
        store = ReportStore(user_id="u", session_id="s", output_dir=root / "exports")
        receipt = store.save(filename="x" * 100, format="markdown", content="# 内容").__dict__
        require("long_filename_readable", store.read_verified(receipt) == "# 内容".encode())
        foreign = ReportStore(user_id="different", session_id="s", output_dir=root / "exports")
        refused("cross_scope_artifact_blocked", lambda: foreign.read_verified(receipt))
        class TextModel:
            def complete(self, messages, **options):
                return LLMResponse(id="ordinary", model="offline", content="普通对话回答", finish_reason="stop")
            def close(self):
                pass
        service.llm_factory = TextModel
        ordinary = service.chat(session, "普通问题", RunOptions(auto_recall=False))
        require("ordinary_chat_compatible", ordinary.state == "completed" and ordinary.task is None and ordinary.verification is None)
        old_payload = asdict(ordinary)
        for key in ("task", "verification", "task_reviews"):
            old_payload.pop(key)
        with session_store(session.scope) as archive:
            archive.save(session.scope.user_id, session.scope.session_id, old_payload)
        session.refresh()
        require("old_archive_compatible", session.receipts[ordinary.turn_id].task is None)
    v1_checks, v1_calls = _run_v1_map_pipeline_acceptance()
    checks.update({f"v1_{k}": v for k, v in v1_checks.items()})
    v2_checks, v2_calls = _run_v2_map_reduce_acceptance()
    checks.update({f"v2_{k}": v for k, v in v2_checks.items()})
    v3_checks, v3_calls = _run_v3_semantic_verifier_acceptance()
    checks.update({f"v3_{k}": v for k, v in v3_checks.items()})
    return {"status": "passed", "mode": "offline", "checks": checks, "checks_passed": len(checks),
            "model_requests": 0, "scripted_model_calls": len(requests) + v1_calls + v2_calls + v3_calls,
            "temporary_storage_cleaned": not root.exists()}


def _run_v1_map_pipeline_acceptance():
    """确定性离线验证 V1：分片切分、防造假证据工具、并行 Map、断点续跑、取消与证据复核。"""
    from threading import Event, Lock
    from application.report_pipeline import plan_task_shards, run_map_stage
    from application.report_task import DocumentSelection, ReportTask, ReportTaskRequest, merge_intervals
    from infrastructure.storage.sqlite_store import SQLiteStore
    from llms import LLMResponse, TokenUsage, ToolCall
    from rag.indexer import DocumentIndexer
    from rag.repository import RAGRepository
    from tools.document_tool import DocumentReadTool
    from tools.evidence_tool import EvidenceEmitTool, EvidenceInspectTool, MarkIrrelevantTool, ShardReadLedger
    from tools.types import ToolExecution

    checks: dict[str, bool] = {}

    def require(name, condition):
        checks[name] = bool(condition)
        if not condition:
            raise AssertionError("v1_" + name)

    with tempfile.TemporaryDirectory(prefix="report-v1-map-") as directory:
        db_path = Path(directory) / "v1.db"
        user_id, session_id = "map-user", "map-session"
        with SQLiteStore(db_path) as sql:
            repo = RAGRepository(sql)
            indexer = DocumentIndexer(repo, user_id=user_id)
            doc_a_lines = [f"A-Line-{i:03d}: 方案A指标编号ALPHA_{i:03d}，延迟稳定。\n" for i in range(1, 501)]
            doc_a = indexer.ingest_bytes("".join(doc_a_lines).encode("utf-8"), filename="alpha.md", source="upload:alpha.md")
            long_single = "方案B单行超长明细：" + ("条目B" * 5000) + "。关键风险：需要公网连接。\n"
            doc_b = indexer.ingest_bytes(
                ("# 方案 B\n" + long_single + "结论：方案B适合联网部署。\n").encode("utf-8"),
                filename="beta.md", source="upload:beta.md",
            )
            doc_c = indexer.ingest_bytes(
                "本文件仅记录办公室保洁排班与茶水间采购清单，不包含任何技术方案内容。\n".encode("utf-8"),
                filename="irrelevant.md", source="upload:irrelevant.md",
            )
            request = ReportTaskRequest(
                objective="比较方案A与方案B的差异和风险",
                documents=(
                    DocumentSelection(document_id=doc_a.document_id),
                    DocumentSelection(document_id=doc_b.document_id),
                    DocumentSelection(document_id=doc_c.document_id),
                ),
                required_sections=("差异", "风险", "建议"),
                execution_mode="map_reduce",
            )
            task = ReportTask.capture(request, repo, user_id=user_id)
            total_chars = sum(s.end_char - s.start_char for s in task.sources)
            require("breaks_24k_ceiling", total_chars > 24_000)

            shards = plan_task_shards(task, repo, user_id=user_id, max_shard_chars=4_000)
            require("multiple_shards_planned", len(shards) >= 5)
            for source in task.sources:
                doc_shards = [s for s in shards if s.document_id == source.document_id]
                require("shard_coverage_" + source.filename,
                        merge_intervals((s.start_char, s.end_char) for s in doc_shards)
                        == ((source.start_char, source.end_char),))
                require("shard_contiguous_" + source.filename,
                        all(doc_shards[i].end_char == doc_shards[i + 1].start_char
                            and doc_shards[i].end_line + 1 == doc_shards[i + 1].start_line
                            for i in range(len(doc_shards) - 1)))

            # 2. 防造假证据工具单测
            first_shard = shards[0]
            ledger = ShardReadLedger(first_shard)
            emit = EvidenceEmitTool(ledger, required_sections=request.required_sections, repository=repo, user_id=user_id)
            irrel = MarkIrrelevantTool(ledger)
            read_tool = DocumentReadTool(repo, user_id=user_id, sources=(first_shard.to_source_snapshot(),))

            # 未读分片时禁止提交证据或标记无关
            require("emit_rejects_unread_citation",
                    json.loads(emit.run({"section": "差异", "claim_summary": "摘要",
                                         "source_citation": "[R1]", "exact_quote": "方案A"}))["error"] == "citation_not_found")
            require("irrelevant_rejects_unread_shard",
                    json.loads(irrel.run({"reason": "无关"}))["error"] == "shard_not_fully_read")

            # 被截断的阅读收据不能入账
            raw_page = read_tool.run({"document_id": first_shard.document_id, "revision": first_shard.revision,
                                      "start_line": first_shard.start_line, "end_line": first_shard.end_line})
            ledger.capture(ToolExecution("document_read", "{}", raw_page, "success", truncated=True))
            require("truncated_receipt_ignored", not ledger.excerpts and not ledger.fully_read)

            # 正常读取入账
            ledger.capture(ToolExecution("document_read", "{}", raw_page, "success", truncated=False))
            require("ledger_tracks_full_shard", ledger.fully_read)

            # 篡改一个字的摘录被拒绝
            require("emit_rejects_fabricated_quote",
                    json.loads(emit.run({"section": "差异", "claim_summary": "摘要",
                                         "source_citation": "[R1]", "exact_quote": "方案A指标编号ALPHA_999，不存在"}))["error"] == "quote_not_found")
            # 非法章节被拒绝
            require("emit_rejects_invalid_section",
                    json.loads(emit.run({"section": "未定义章节", "claim_summary": "摘要",
                                         "source_citation": "[R1]", "exact_quote": "方案A指标编号ALPHA_001"}))["error"] == "invalid_section")
            # 真实逐字摘录通过并精确反算行号与字符位置
            ok_emit = json.loads(emit.run({"section": "差异", "claim_summary": "方案A第10行指标稳定",
                                           "source_citation": "[R1]", "exact_quote": "A-Line-010: 方案A指标编号ALPHA_010，延迟稳定。"}))
            require("emit_accepts_verbatim_quote",
                    ok_emit["ok"] is True and ok_emit["result"]["start_line"] == 10 and ok_emit["result"]["end_line"] == 10)
            dup_emit = json.loads(emit.run({"section": "差异", "claim_summary": "重复提交",
                                            "source_citation": "[R1]", "exact_quote": "A-Line-010: 方案A指标编号ALPHA_010，延迟稳定。"}))
            require("emit_deduplicates_same_quote", dup_emit["ok"] is True and dup_emit["result"]["deduplicated"] is True)
            require("irrelevant_rejects_after_evidence",
                    json.loads(irrel.run({"reason": "反悔"}))["error"] == "already_has_evidence")

        # 3. 并行 Map 执行 + 故障注入 + 断点续跑零重放
        call_lock = Lock()
        calls_per_shard: dict[str, int] = {}
        fail_target = shards[1].shard_id
        should_fail = {"enabled": True}

        class ScriptedReaderModel:
            def complete(self, messages, **options):
                user_msg = next(row["content"] for row in messages if row["role"] == "user")
                payload = json.loads(user_msg.rsplit("\n", 1)[1])
                shard_data = payload["shard"]
                sid = shard_data["shard_id"]
                with call_lock:
                    calls_per_shard[sid] = calls_per_shard.get(sid, 0) + 1
                if should_fail["enabled"] and sid == fail_target:
                    raise RuntimeError("injected shard network error")
                tool_outputs = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]
                reads = [data for data in tool_outputs if data.get("ok") is True and "reading" in data]
                emitted = any(data.get("ok") is True and isinstance(data.get("result"), dict)
                              and ("card_id" in data["result"] or data["result"].get("status") == "marked_irrelevant")
                              for data in tool_outputs)
                if not reads:
                    args = {"document_id": shard_data["document_id"], "revision": shard_data["revision"],
                            "start_line": shard_data["start_line"], "end_line": shard_data["end_line"],
                            "read_mode": "complete"}
                    return LLMResponse(id="r1", model="scripted", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps(args)),),
                        usage=TokenUsage(10, 5, 15))
                if reads[-1].get("has_more"):
                    return LLMResponse(id="r2", model="scripted", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "document_read",
                                             json.dumps(reads[-1]["reading"]["next_arguments"])),),
                        usage=TokenUsage(10, 5, 15))
                if not emitted:
                    if shard_data["filename"] == "irrelevant.md":
                        call = ToolCall(uuid4().hex, "mark_irrelevant", json.dumps({"reason": "仅为行政排班，与技术方案无关"}, ensure_ascii=False))
                        return LLMResponse(id="r3", model="scripted", content=None, finish_reason="tool_calls",
                            tool_calls=(call,), usage=TokenUsage(10, 5, 15))
                    # 从真实读到的最后一页提取精确原话
                    page = reads[-1]["results"][0]
                    quote_line = next(line for line in page["content"].splitlines() if line.strip())
                    if "关键风险：需要公网连接。" in page["content"]:
                        quote_line = "关键风险：需要公网连接。"
                    args = {
                        "section": "风险" if "风险" in quote_line else "差异",
                        "claim_summary": f"来自 {shard_data['filename']} 的关键事实",
                        "source_citation": page["citation"],
                        "exact_quote": quote_line[:200],
                    }
                    return LLMResponse(id="r4", model="scripted", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "evidence_emit", json.dumps(args, ensure_ascii=False)),),
                        usage=TokenUsage(12, 8, 20))
                return LLMResponse(id="r5", model="scripted", content="分片已完成。", finish_reason="stop",
                    usage=TokenUsage(8, 4, 12))

            def close(self):
                pass

        events = []
        turn_id = "map-turn-1"
        first_run = run_map_stage(
            task, shards, db_path=db_path, user_id=user_id, session_id=session_id,
            turn_id=turn_id, llm_factory=ScriptedReaderModel, max_workers=3,
            on_progress=lambda kind, details: events.append((kind, details)),
        )
        require("partial_failure_reported",
                first_run.status == "failed" and first_run.failed_shards == 1
                and first_run.completed_shards == len(shards) - 1 and first_run.reused_shards == 0)
        require("progress_events_emitted",
                any(k == "plan_created" for k, _ in events)
                and any(k == "shard_failed" for k, _ in events)
                and any(k == "shard_completed" for k, _ in events))

        snapshot_calls = dict(calls_per_shard)
        should_fail["enabled"] = False
        resumed = run_map_stage(
            task, shards, db_path=db_path, user_id=user_id, session_id=session_id,
            turn_id=turn_id, llm_factory=ScriptedReaderModel, max_workers=3,
        )
        require("resume_reuses_completed_shards",
                resumed.status == "completed" and resumed.reused_shards == len(shards) - 1
                and resumed.completed_shards == len(shards) and resumed.failed_shards == 0)
        require("reused_shards_zero_extra_calls",
                all(calls_per_shard[s.shard_id] == snapshot_calls[s.shard_id]
                    for s in shards if s.shard_id != fail_target))
        require("failed_shard_retried_and_passed", calls_per_shard[fail_target] > snapshot_calls[fail_target])
        require("all_shards_fully_read", all(item.fully_read for item in resumed.shards))
        require("irrelevant_shard_recorded",
                any(item.shard.filename == "irrelevant.md" and item.irrelevant_reason is not None
                    for item in resumed.shards))
        require("global_evidence_numbered",
                len(resumed.evidence) >= 4
                and [card.citation for card in resumed.evidence] == [f"[E{i}]" for i in range(1, len(resumed.evidence) + 1)])
        require("token_usage_aggregated", resumed.total_tokens > 0 and resumed.total_tokens == resumed.prompt_tokens + resumed.completion_tokens)

        # 4. EvidenceInspectTool 原文扩展复核
        with SQLiteStore(db_path, read_only=True) as sql:
            repo_ro = RAGRepository(sql, initialize=False)
            inspect_tool = EvidenceInspectTool(repo_ro, user_id=user_id, evidence=resumed.evidence)
            inspected = json.loads(inspect_tool.run({"evidence_ids": ["E1", "[E2]", "[E999]"], "context_lines": 2}))
            require("evidence_inspect_returns_context",
                    inspected["ok"] is True and len(inspected["results"]) == 2
                    and inspected["missing"] == ["[E999]"]
                    and all(row["exact_quote"] in row["context_content"] for row in inspected["results"]))

        # 5. 协作取消检查
        cancel = Event()
        cancel.set()
        cancelled_run = run_map_stage(
            task, shards, db_path=db_path, user_id=user_id, session_id=session_id,
            turn_id="map-turn-cancelled", llm_factory=ScriptedReaderModel, max_workers=2,
            cancellation=cancel,
        )
        require("cooperative_cancellation", cancelled_run.status == "cancelled" and cancelled_run.completed_shards == 0)

        # 6. 资料版本漂移阻止复用旧分片
        with SQLiteStore(db_path) as sql:
            DocumentIndexer(RAGRepository(sql), user_id=user_id).ingest_bytes(
                b"Changed alpha content\n", filename="alpha.md", source="upload:alpha.md",
            )
        try:
            run_map_stage(task, shards, db_path=db_path, user_id=user_id, session_id=session_id,
                          turn_id=turn_id, llm_factory=ScriptedReaderModel, max_workers=2)
            require("source_drift_blocks_map_stage", False)
        except ValueError:
            require("source_drift_blocks_map_stage", True)
        with SQLiteStore(db_path, read_only=True) as sql:
            inspect_stale = EvidenceInspectTool(RAGRepository(sql, initialize=False), user_id=user_id, evidence=resumed.evidence)
            alpha_card = next(c for c in resumed.evidence if c.filename == "alpha.md")
            stale_res = json.loads(inspect_stale.run({"evidence_ids": [alpha_card.citation]}))
            require("evidence_inspect_blocks_changed_doc", stale_res["ok"] is False and stale_res["error"] == "document_changed")

    return checks, sum(calls_per_shard.values())


def _run_v2_map_reduce_acceptance():
    """确定性离线验证 V2：端到端自动 Map-Reduce、Direct/分层 Reduce、AgentService 续跑与双模式硬验收反例。"""
    from dataclasses import asdict
    from threading import Lock
    from application.report_task import DocumentSelection, ReportTaskRequest
    from application.run_progress import event_row
    from infrastructure.storage.session_store import SessionStore
    from infrastructure.storage.sqlite_store import SQLiteStore
    from llms import LLMResponse, TokenUsage, ToolCall

    checks: dict[str, bool] = {}

    def require(name, condition):
        checks[name] = bool(condition)
        if not condition:
            raise AssertionError("v2_" + name)

    def refused(name, operation):
        try:
            operation()
        except ValueError:
            require(name, True)
        else:
            require(name, False)

    call_lock = Lock()
    calls_by_key: dict[str, int] = {}

    def make_model(*, reduce_mode_behavior="normal", fail_shard_index=None, fail_flag=None):
        class UnifiedMapReduceModel:
            def complete(self, messages, **options):
                user_msg = next(row["content"] for row in messages if row["role"] == "user")
                payload = json.loads(user_msg.rsplit("\n", 1)[1])
                tool_outputs = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]

                # 分支 1：Map Reader Subagent
                if "shard" in payload:
                    shard_data = payload["shard"]
                    key = "shard:" + shard_data["shard_id"]
                    with call_lock:
                        calls_by_key[key] = calls_by_key.get(key, 0) + 1
                    if (fail_flag is not None and fail_flag["enabled"]
                            and shard_data["shard_index"] == fail_shard_index):
                        raise RuntimeError("injected map shard failure")
                    reads = [data for data in tool_outputs if data.get("ok") is True and "reading" in data]
                    emitted = any(data.get("ok") is True and isinstance(data.get("result"), dict)
                                  and ("card_id" in data["result"] or data["result"].get("status") == "marked_irrelevant")
                                  for data in tool_outputs)
                    if not reads:
                        args = {"document_id": shard_data["document_id"], "revision": shard_data["revision"],
                                "start_line": shard_data["start_line"], "end_line": shard_data["end_line"],
                                "read_mode": "complete"}
                        return LLMResponse(id="m1", model="offline-v2", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps(args)),),
                            usage=TokenUsage(10, 5, 15))
                    if reads[-1].get("has_more"):
                        return LLMResponse(id="m2", model="offline-v2", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "document_read",
                                                 json.dumps(reads[-1]["reading"]["next_arguments"])),),
                            usage=TokenUsage(10, 5, 15))
                    if not emitted:
                        if shard_data["filename"] == "irrelevant.md":
                            return LLMResponse(id="m3", model="offline-v2", content=None, finish_reason="tool_calls",
                                tool_calls=(ToolCall(uuid4().hex, "mark_irrelevant",
                                                     json.dumps({"reason": "仅为行政记录，不含技术方案内容"}, ensure_ascii=False)),),
                                usage=TokenUsage(8, 4, 12))
                        page = reads[-1]["results"][0]
                        quote = next(line for line in page["content"].splitlines() if line.strip())
                        if "关键风险：需要公网连接。" in page["content"]:
                            quote = "关键风险：需要公网连接。"
                        section = "风险" if "风险" in quote else ("建议" if shard_data["shard_index"] % 2 == 1 else "差异")
                        args = {"section": section, "claim_summary": f"来自 {shard_data['filename']} 的关键依据",
                                "source_citation": page["citation"], "exact_quote": quote[:200]}
                        return LLMResponse(id="m4", model="offline-v2", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "evidence_emit", json.dumps(args, ensure_ascii=False)),),
                            usage=TokenUsage(12, 8, 20))
                    return LLMResponse(id="m5", model="offline-v2", content="分片提取完成。", finish_reason="stop",
                        usage=TokenUsage(6, 4, 10))

                # 分支 2：Hierarchical Section Writer
                if payload.get("stage") == "reduce_section":
                    section = payload["target_section"]
                    key = "section:" + section
                    with call_lock:
                        calls_by_key[key] = calls_by_key.get(key, 0) + 1
                    cites = " ".join(card["citation"] for card in payload["evidence"])
                    return LLMResponse(
                        id="s1", model="offline-v2",
                        content=f"## {section}\n\n基于核验证据对 {section} 的完整分析结论 {cites}。",
                        finish_reason="stop", usage=TokenUsage(15, 10, 25),
                    )

                # 分支 3：Direct Reduce Synthesizer
                with call_lock:
                    calls_by_key["reduce_direct"] = calls_by_key.get("reduce_direct", 0) + 1
                inspected = any("results" in data and isinstance(data.get("results"), list)
                                and data["results"] and "context_content" in data["results"][0]
                                for data in tool_outputs if isinstance(data, dict))
                written = any(data.get("ok") is True and isinstance(data.get("result"), dict)
                              and data["result"].get("status") == "saved" for data in tool_outputs)
                requested = any(data.get("ok") is True and data.get("status") == "needs_input"
                                for data in tool_outputs)
                if written or requested:
                    return LLMResponse(id="r_done", model="offline-v2", content="报告任务已交付，请验收。",
                        finish_reason="stop", usage=TokenUsage(8, 4, 12))
                if reduce_mode_behavior == "needs_input":
                    return LLMResponse(id="r_gap", model="offline-v2", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "request_materials",
                                             json.dumps({"reason": "缺少压测与费用数据"}, ensure_ascii=False)),),
                        usage=TokenUsage(10, 6, 16))
                if not inspected and payload["evidence"]:
                    return LLMResponse(id="r_insp", model="offline-v2", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "evidence_inspect",
                                             json.dumps({"evidence_ids": [payload["evidence"][0]["citation"]], "context_lines": 2})),),
                        usage=TokenUsage(10, 6, 16))
                cites = [card["citation"] for card in payload["evidence"]]
                cite_str = " ".join(cites)
                if reduce_mode_behavior == "unknown_e_citation":
                    cite_str += " [E999]"
                elif reduce_mode_behavior == "leaked_r_citation":
                    cite_str += " [R1]"
                elif reduce_mode_behavior == "uncited_doc":
                    first_doc = payload["evidence"][0]["document_id"]
                    cite_str = " ".join(card["citation"] for card in payload["evidence"] if card["document_id"] == first_doc)
                sections = payload["required_sections"]
                if reduce_mode_behavior == "empty_e_section":
                    content = "\n\n".join(f"## {name}\n{cite_str}" for name in sections)
                else:
                    content = "\n\n".join(f"## {name}\n基于全量核验证据的分析结论 {cite_str}。" for name in sections)
                return LLMResponse(id="r_write", model="offline-v2", content=None, finish_reason="tool_calls",
                    tool_calls=(ToolCall(uuid4().hex, "report_write", json.dumps({
                        "filename": payload["filename"], "format": "markdown", "content": content,
                    }, ensure_ascii=False)),),
                    usage=TokenUsage(20, 15, 35))

            def close(self):
                pass

        return UnifiedMapReduceModel

    with tempfile.TemporaryDirectory(prefix="report-v2-e2e-") as directory:
        root = Path(directory)
        workspace = AgentWorkspace()
        session = workspace.activate("v2-user", "v2-session", str(root / "v2.db"))
        service = AgentService(llm_factory=make_model(), map_shard_chars=5_000, map_max_workers=3)

        doc_a = service.ingest_document(
            session, "".join(f"A-Line-{i:03d}: 方案A本地延迟稳定指标_{i:03d}。\n" for i in range(1, 520)).encode(),
            filename="alpha.md",
        )
        doc_b = service.ingest_document(
            session, ("# 方案 B\n方案B超长说明：" + ("数据B" * 5000) + "。关键风险：需要公网连接。\n结论：联网部署。\n").encode(),
            filename="beta.md",
        )
        doc_c = service.ingest_document(
            session, "办公室保洁排班与茶水间物品清单。\n".encode(), filename="irrelevant.md",
        )
        request = ReportTaskRequest(
            objective="比较方案A与方案B的差异与风险并提出建议",
            documents=(
                DocumentSelection(document_id=doc_a["document_id"]),
                DocumentSelection(document_id=doc_b["document_id"]),
                DocumentSelection(document_id=doc_c["document_id"]),
            ),
            required_sections=("差异", "风险", "建议"),
            execution_mode="auto",
        )

        # 显式 single 模式仍拒绝 >24,000 字符
        single_req = request.model_copy(update={"execution_mode": "single"})
        refused("single_mode_still_enforces_24k", lambda: service.run_report_task(session, single_req))

        # 1. 自动切换 Map-Reduce + Direct Reduce + 无关文档豁免 + 人工审核 + 重启恢复
        live_events = []
        rec = service.run_report_task(session, request, turn_id="v2-direct", on_event=lambda e: live_events.append(e))
        require("auto_switches_to_map_reduce", rec.task["resolved_mode"] == "map_reduce" and len(rec.task["shards"]) >= 5)
        require("direct_reduce_passes_hard_checks",
                rec.state == "completed" and rec.verification["status"] == "needs_review"
                and rec.map_stage["reduce_mode"] == "direct" and rec.map_stage["completed_shards"] == rec.map_stage["total_shards"])
        require("direct_reduce_events_and_rows",
                {"plan_created", "shard_started", "shard_completed", "reduce_started", "reduce_completed"}
                <= {e.kind for e in live_events}
                and all(event_row(asdict(e))["阶段"] for e in live_events))
        payload_bytes = service.report_task_download(session, rec.turn_id, expected_id=rec.verification["id"])
        require("appendix_has_evidence_and_irrelevant_doc",
                b"report-task-sources" in payload_bytes
                and "[E1]".encode() in payload_bytes
                and "已完整核查但无直接相关证据的资料".encode() in payload_bytes
                and b"irrelevant.md" in payload_bytes)
        service.review_report_task(session, rec.turn_id, expected_id=rec.verification["id"], action="approve", comment="核对通过")
        require("human_approval_passes_map_reduce", rec.verification["status"] == "passed")
        reopened = AgentWorkspace().activate("v2-user", "v2-session", str(root / "v2.db"))
        require("map_reduce_review_survives_restart", reopened.receipts["v2-direct"].verification["status"] == "passed")
        refused("cannot_resume_passed_task", lambda: service.resume_report_task(session, "v2-direct"))

        # 2. 分片失败 + 同 turn_id 提交重放不重跑 + 显式 resume_report_task 零重放续跑
        calls_by_key.clear()
        fail_flag = {"enabled": True}
        service.llm_factory = make_model(fail_shard_index=1, fail_flag=fail_flag)
        failed_rec = service.run_report_task(session, request, turn_id="v2-resumable")
        require("map_failure_blocks_reduce",
                failed_rec.state == "failed" and failed_rec.verification["status"] == "failed"
                and failed_rec.map_stage["failed_shards"] == 1 and failed_rec.map_stage["reduce_mode"] == "none")
        calls_after_fail = dict(calls_by_key)
        service.run_report_task(session, request, turn_id="v2-resumable")
        require("submit_replay_does_not_rerun", calls_by_key == calls_after_fail)

        fail_flag["enabled"] = False
        resumed_rec = service.resume_report_task(session, "v2-resumable")
        require("resume_reuses_and_completes",
                resumed_rec.state == "completed" and resumed_rec.verification["status"] == "needs_review"
                and resumed_rec.map_stage["reused_shards"] == resumed_rec.map_stage["total_shards"] - 1)
        reused_shard_keys = [
            "shard:" + s["shard_id"] for s in resumed_rec.task["shards"] if s["shard_index"] != 1
        ]
        require("resume_zero_calls_for_reused_shards",
                all(calls_by_key[k] == calls_after_fail[k] for k in reused_shard_keys))

        # 3. 分层章节 Reduce（超阈值自动按章节并发撰写 + 确定性组装落盘）
        hier_service = AgentService(
            llm_factory=make_model(), map_shard_chars=5_000, map_max_workers=3,
            reduce_direct_max_chars=200,
        )
        hier_rec = hier_service.run_report_task(session, request, turn_id="v2-hierarchical")
        require("hierarchical_reduce_completes",
                hier_rec.state == "completed" and hier_rec.verification["status"] == "needs_review"
                and hier_rec.map_stage["reduce_mode"] == "hierarchical")
        hier_bytes = hier_service.report_task_download(session, hier_rec.turn_id, expected_id=hier_rec.verification["id"])
        require("hierarchical_report_has_all_sections_and_appendix",
                all(("## " + s).encode() in hier_bytes for s in ("差异", "风险", "建议"))
                and b"report-task-sources" in hier_bytes)

        # 4. 反例检查（假 [E999]、泄漏 [R1]、纯编号空章节、漏引有效文档、资料缺口）
        for mode_name, expected_code in (
            ("unknown_e_citation", "citations"),
            ("leaked_r_citation", "citations"),
            ("empty_e_section", "section:差异"),
            ("uncited_doc", "cited_documents"),
        ):
            service.llm_factory = make_model(reduce_mode_behavior=mode_name)
            bad = service.run_report_task(session, request, turn_id="v2-bad-" + mode_name)
            require("rejects_" + mode_name,
                    bad.verification["status"] == "failed"
                    and any(c["code"] == expected_code and c["status"] == "failed" for c in bad.verification["checks"]))

        service.llm_factory = make_model(reduce_mode_behavior="needs_input")
        gap = service.run_report_task(session, request, turn_id="v2-needs-input")
        require("reduce_needs_input", gap.verification["status"] == "needs_input")

        # 5. 篡改分片证据正文 / 篡改磁盘报告 / 源文档更新均被拦截
        service.llm_factory = make_model()
        tamper_shard = service.run_report_task(session, request, turn_id="v2-tamper-shard")
        with SQLiteStore(session.scope.db_path) as sql:
            store = SessionStore(sql)
            loaded = store.load_shards(session.scope.user_id, session.scope.session_id, tamper_shard.turn_id)
            target_sid, target_payload = next((sid, p) for sid, p in loaded.items() if p["evidence_cards"])
            target_payload["evidence_cards"][0]["exact_quote"] = "被篡改的假摘录"
            store.save_shard(session.scope.user_id, session.scope.session_id, tamper_shard.turn_id,
                             shard_id=target_sid, shard_index=target_payload["shard"]["shard_index"],
                             status="completed", payload=target_payload)
        service.recheck_report_task(session, tamper_shard.turn_id, expected_id=tamper_shard.verification["id"])
        require("tampered_shard_quote_rejected", tamper_shard.verification["status"] == "failed")

        tamper_file = service.run_report_task(session, request, turn_id="v2-tamper-file")
        Path(tamper_file.verification["report"]["path"]).write_bytes(b"tampered markdown")
        refused("tampered_map_reduce_file_blocked", lambda: service.report_task_download(
            session, tamper_file.turn_id, expected_id=tamper_file.verification["id"]))
        require("tampered_file_invalidates_map_reduce_verdict", tamper_file.verification["status"] == "failed")

        drift_rec = service.run_report_task(session, request, turn_id="v2-source-drift")
        service.ingest_document(session, b"Updated alpha content\n", filename="alpha.md")
        service.review_report_task(session, drift_rec.turn_id, expected_id=drift_rec.verification["id"], action="approve")
        require("source_drift_blocks_map_reduce_approval",
                drift_rec.verification["status"] == "needs_input" and not drift_rec.task_reviews)

    return checks, sum(calls_by_key.values())


def _run_v3_semantic_verifier_acceptance():
    """确定性离线验证 V3：论断抽取、Claim-Evidence 语义核验、反幻觉过滤、容错隔离与单轮按需核验。"""
    from dataclasses import asdict
    from threading import Lock
    from application.report_task import DocumentSelection, ReportTaskRequest
    from application.run_progress import event_row
    from application.semantic_verifier import extract_report_claims
    from llms import LLMResponse, TokenUsage, ToolCall

    checks: dict[str, bool] = {}

    def require(name, condition):
        checks[name] = bool(condition)
        if not condition:
            raise AssertionError("v3_" + name)

    # 1. 论断切分与代码围栏排除
    sample_md = (
        "## 差异\n"
        "```python\n"
        "# 围栏内假论断：延迟降低 99% [E1]\n"
        "```\n"
        "- 方案A使用本地数据库 [E1]。\n"
        "- 整体性能提升 500%，并且完全免费。\n"
        "## 建议\n"
        "建议优先采用方案A [E1]。\n"
    )
    cited_list, uncited_list = extract_report_claims(sample_md)
    require("extract_ignores_fences_and_splits_claims",
            len(cited_list) == 2 and len(uncited_list) == 1
            and all("围栏" not in c.claim_text for c in cited_list + uncited_list)
            and "500%" in uncited_list[0].claim_text)

    call_lock = Lock()
    calls = {"count": 0}

    def make_v3_model(*, fail_verifier=False):
        class V3ScriptedModel:
            def complete(self, messages, **options):
                with call_lock:
                    calls["count"] += 1
                user_msg = next(row["content"] for row in messages if row["role"] == "user")
                payload = json.loads(user_msg.rsplit("\n", 1)[1])
                tool_outputs = [json.loads(row["content"]) for row in messages if row["role"] == "tool"]

                # Map Reader
                if "shard" in payload:
                    shard_data = payload["shard"]
                    reads = [d for d in tool_outputs if d.get("ok") is True and "reading" in d]
                    emitted = any(d.get("ok") is True and isinstance(d.get("result"), dict) and "card_id" in d["result"]
                                  for d in tool_outputs)
                    if not reads:
                        args = {"document_id": shard_data["document_id"], "revision": shard_data["revision"],
                                "start_line": shard_data["start_line"], "end_line": shard_data["end_line"],
                                "read_mode": "complete"}
                        return LLMResponse(id="v3m1", model="v3", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps(args)),),
                            usage=TokenUsage(10, 5, 15))
                    if reads[-1].get("has_more"):
                        return LLMResponse(id="v3m2", model="v3", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "document_read",
                                                 json.dumps(reads[-1]["reading"]["next_arguments"])),),
                            usage=TokenUsage(10, 5, 15))
                    if not emitted:
                        page = reads[-1]["results"][0]
                        quote = next(line for line in page["content"].splitlines() if line.strip() and not line.startswith("#"))
                        args = {"section": "差异" if "方案A" in quote else "风险",
                                "claim_summary": "原始方案事实",
                                "source_citation": page["citation"], "exact_quote": quote}
                        return LLMResponse(id="v3m3", model="v3", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "evidence_emit", json.dumps(args, ensure_ascii=False)),),
                            usage=TokenUsage(10, 6, 16))
                    return LLMResponse(id="v3m4", model="v3", content="读取完成。", finish_reason="stop",
                        usage=TokenUsage(6, 4, 10))

                # Single-mode report task (for on-demand audit test)
                if "request" in payload and "sources" in payload:
                    written = any(d.get("ok") is True and isinstance(d.get("result"), dict)
                                  and d["result"].get("status") == "saved" for d in tool_outputs)
                    if written:
                        return LLMResponse(id="v3s_done", model="v3", content="单轮报告已保存。", finish_reason="stop")
                    reads = [row for d in tool_outputs for row in d.get("results", []) if isinstance(d, dict)]
                    if not reads:
                        src = payload["sources"][0]
                        return LLMResponse(id="v3s_read", model="v3", content=None, finish_reason="tool_calls",
                            tool_calls=(ToolCall(uuid4().hex, "document_read", json.dumps({
                                "document_id": src["document_id"], "revision": src["revision"],
                                "start_line": src["start_line"], "end_line": src["end_line"],
                            })),))
                    cite = reads[0]["citation"]
                    md = f"## 差异\n方案A成本较低且基于本地存储 {cite}。"
                    return LLMResponse(id="v3s_write", model="v3", content=None, finish_reason="tool_calls",
                        tool_calls=(ToolCall(uuid4().hex, "report_write", json.dumps({
                            "filename": payload["request"]["filename"], "format": "markdown", "content": md,
                        }, ensure_ascii=False)),))

                # Direct Reduce
                written = any(d.get("ok") is True and isinstance(d.get("result"), dict)
                              and d["result"].get("status") == "saved" for d in tool_outputs)
                if written:
                    return LLMResponse(id="v3r_done", model="v3", content="报告已保存，待审核。", finish_reason="stop",
                        usage=TokenUsage(8, 4, 12))
                e1 = next(card["citation"] for card in payload["evidence"] if card["filename"] == "a.md")
                e2 = next(card["citation"] for card in payload["evidence"] if card["filename"] == "b.md")
                md = (
                    "## 差异\n"
                    f"方案A采用本地数据库且成本较低 {e1}。\n"
                    f"方案A完全免费并支持多租户自动横向扩容 {e1}。\n"
                    "## 风险\n"
                    f"方案B需要公网连接 {e2}。\n"
                    f"方案B内置离线语音合成模块 {e2}。\n"
                    "整体系统性能提升 500% 且零运维成本。\n"
                )
                return LLMResponse(id="v3r_write", model="v3", content=None, finish_reason="tool_calls",
                    tool_calls=(ToolCall(uuid4().hex, "report_write", json.dumps({
                        "filename": payload["filename"], "format": "markdown", "content": md,
                    }, ensure_ascii=False)),),
                    usage=TokenUsage(20, 15, 35))

            def complete_text(self, messages, **options):
                with call_lock:
                    calls["count"] += 1
                if fail_verifier:
                    raise RuntimeError("injected verifier outage")
                payload = json.loads(messages[-1]["content"])
                audits = []
                for item in payload["claims"]:
                    text = item["claim_text"]
                    if "完全免费" in text:
                        verdict, reason = "contradicted", "原文仅说明成本较低，未称免费，也未支持多租户自动扩容。"
                    elif "离线语音合成" in text:
                        verdict, reason = "unsupported", "引用原文中未提及任何语音合成功能。"
                    else:
                        verdict, reason = "supported", "与引用原文表述一致。"
                    audits.append({
                        "index": item["index"], "claim_text": text,
                        "cited_ids": item["cited_ids"], "verdict": verdict, "reason": reason,
                    })
                # 故意注入一条编造的幻觉审稿输出，验证反幻觉后检会过滤掉它。
                audits.append({
                    "index": 99, "claim_text": "编造的不存在论断 [E1]",
                    "cited_ids": ["[E1]"], "verdict": "contradicted", "reason": "幻觉注入测试",
                })
                return json.dumps({"audits": audits}, ensure_ascii=False)

            def close(self):
                pass

        return V3ScriptedModel

    with tempfile.TemporaryDirectory(prefix="report-v3-semantic-") as directory:
        root = Path(directory)
        workspace = AgentWorkspace()
        session = workspace.activate("v3-user", "v3-session", str(root / "v3.db"))
        service = AgentService(llm_factory=make_v3_model(), map_shard_chars=2_000, map_max_workers=2)
        doc_a = service.ingest_document(session, "# 方案 A\n方案A使用本地SQLite数据库，成本较低。\n".encode(), filename="a.md")
        doc_b = service.ingest_document(session, "# 方案 B\n方案B使用远端云服务，需要公网连接。\n".encode(), filename="b.md")
        req = ReportTaskRequest(
            objective="对比方案A与方案B的差异和风险",
            documents=(DocumentSelection(document_id=doc_a["document_id"]),
                       DocumentSelection(document_id=doc_b["document_id"])),
            required_sections=("差异", "风险"),
            execution_mode="map_reduce",
            semantic_audit=True,
        )

        # 2. 端到端 Map-Reduce + Layer 2 语义核验 + 反幻觉过滤 + 风险排序 + 人工审核保留
        events = []
        rec = service.run_report_task(session, req, turn_id="v3-audited", on_event=lambda e: events.append(e))
        audit = rec.verification.get("semantic_audit")
        require("semantic_audit_never_auto_passes", rec.verification["status"] == "needs_review")
        require("semantic_audit_completed", audit is not None and audit["status"] == "completed")
        require("semantic_audit_counts_accurate",
                audit["counts"]["contradicted"] == 1
                and audit["counts"]["unsupported"] == 1
                and audit["counts"]["uncited_claim"] == 1
                and audit["counts"]["supported"] == 2)
        require("semantic_audit_discards_hallucinated_item", audit["discarded_items"] == 1)
        require("semantic_audit_sorted_highest_risk_first", audit["audits"][0]["verdict"] == "contradicted")
        require("semantic_audit_attaches_real_sqlite_excerpts",
                bool(audit["audits"][0]["evidence_excerpts"])
                and "成本较低" in audit["audits"][0]["evidence_excerpts"][0]["context_content"])
        require("semantic_audit_events_and_rows",
                {"semantic_audit_started", "semantic_audit_completed"} <= {e.kind for e in events}
                and all(event_row(asdict(e))["阶段"] for e in events))

        service.review_report_task(session, rec.turn_id, expected_id=rec.verification["id"], action="approve", comment="已复核风险项")
        require("review_preserves_semantic_audit",
                rec.verification["status"] == "passed"
                and rec.verification.get("semantic_audit", {}).get("counts", {}).get("contradicted") == 1)
        reopened = AgentWorkspace().activate("v3-user", "v3-session", str(root / "v3.db"))
        require("semantic_audit_survives_restart",
                reopened.receipts["v3-audited"].verification["semantic_audit"]["status"] == "completed")

        # 3. Verifier 异常隔离：不影响第一层硬验收结果
        service.llm_factory = make_v3_model(fail_verifier=True)
        err_rec = service.run_report_task(session, req, turn_id="v3-verifier-err")
        require("verifier_error_isolated",
                err_rec.verification["status"] == "needs_review"
                and err_rec.verification["semantic_audit"]["status"] == "error"
                and err_rec.verification["semantic_audit"]["error_type"] == "RuntimeError")

        # 4. 单轮任务按需触发 run_report_semantic_audit + 过期版本号拒绝
        service.llm_factory = make_v3_model(fail_verifier=False)
        single_req = ReportTaskRequest(
            objective="总结方案A",
            documents=(DocumentSelection(document_id=doc_a["document_id"]),),
            required_sections=("差异",),
            execution_mode="single",
            semantic_audit=False,
        )
        single_rec = service.run_report_task(session, single_req, turn_id="v3-single-ondemand")
        require("single_without_audit_has_none", single_rec.verification.get("semantic_audit") is None)
        old_vid = single_rec.verification["id"]
        updated_ver = service.run_report_semantic_audit(session, single_rec.turn_id, expected_id=old_vid)
        require("ondemand_audit_works_on_single_mode",
                updated_ver["status"] == "needs_review"
                and updated_ver["semantic_audit"]["status"] == "completed"
                and updated_ver["semantic_audit"]["counts"]["supported"] == 1)
        try:
            service.run_report_semantic_audit(session, single_rec.turn_id, expected_id=old_vid)
            require("ondemand_rejects_stale_expected_id", False)
        except ValueError:
            require("ondemand_rejects_stale_expected_id", True)

        # 5. 超时二分拆批重试 + 非纯 JSON 稳健解析
        from application.semantic_verifier import run_semantic_audit
        from infrastructure.storage.sqlite_store import SQLiteStore
        from llms.errors import LLMTimeoutError
        from rag import RAGRepository

        class SplitRetryModel:
            def __init__(self):
                self.invocations = 0

            def complete_text(self, messages, **options):
                self.invocations += 1
                claims = json.loads(messages[-1]["content"])["claims"]
                if len(claims) > 1:
                    raise LLMTimeoutError("simulated oversized batch timeout")
                item = claims[0]
                payload = json.dumps({
                    "audits": [{
                        "index": item["index"], "claim_text": item["claim_text"],
                        "cited_ids": item["cited_ids"], "verdict": "supported",
                        "reason": "与原文一致。", "extra_field": "ignored",
                    }],
                }, ensure_ascii=False)
                return f"核验结果如下：\n```json\n{payload}\n```\n请人工复核。"

        with SQLiteStore(session.scope.db_path, read_only=True) as sql:
            repo = RAGRepository(sql, initialize=False)
            ex_a = repo.read_document(doc_a["document_id"], user_id="v3-user")
            split_llm = SplitRetryModel()
            split_audit = run_semantic_audit(
                "## 差异\n方案A使用本地SQLite数据库 [E1]。\n方案A成本较低 [E1]。\n",
                [{
                    "citation": "[E1]", "document_id": doc_a["document_id"], "filename": "a.md",
                    "revision": ex_a.revision, "content_hash": ex_a.content_hash,
                    "start_line": 1, "end_line": ex_a.end_line,
                    "start_char": 0, "end_char": len(ex_a.content),
                }],
                repo, split_llm, user_id="v3-user", batch_size=2,
            )
        require("verifier_split_retry_and_prose_json",
                split_audit.status == "completed"
                and split_audit.counts["supported"] == 2
                and split_llm.invocations == 3)

    return checks, calls["count"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="实际调用模型并执行临时知识库和报告工具")
    mode.add_argument("--offline", action="store_true", help="用确定性模型响应验证报告任务，不请求网络")
    parser.add_argument("--thinking", choices=("provider_default", "enabled", "disabled"), default="provider_default")
    parser.add_argument("--output", type=Path, help="保存验收摘要 JSON")
    args = parser.parse_args(argv)
    if not args.live and not args.offline:
        print(json.dumps({"status": "not_run", "message": "--offline 验证报告任务；--live 运行真实模型闭环。",
                          "phases": ["search", "read", "reports", "next_turn"]}, ensure_ascii=False))
        return 0
    try:
        result = run_report_task_acceptance() if args.offline else run_acceptance(
            lambda: LLMClient.from_env(timeout=30, max_retries=0, max_tokens=2048), thinking=args.thinking)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__}))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] != "passed")


if __name__ == "__main__":
    raise SystemExit(main())
