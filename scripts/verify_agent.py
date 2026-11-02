"""Temporary Agent acceptance: --offline checks report tasks; --live enables model calls."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from application.agent_service import AcceptanceWorkspace, AgentService, RunOptions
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
        session = AcceptanceWorkspace().activate("acceptance", "session", str(root / "memory.db"))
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
        workspace = AcceptanceWorkspace()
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
        reopened = AcceptanceWorkspace().activate("report-user", "report-session", str(root / "archive.db"))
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
    return {"status": "passed", "mode": "offline", "checks": checks, "checks_passed": len(checks),
            "model_requests": 0, "scripted_model_calls": len(requests), "temporary_storage_cleaned": not root.exists()}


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
