"""统一 Agent 黄金评测集运行器：支持 5 大基准套件、--dry-run 离线校验与 --live 真实模型跑分报告。

用法示例：
  # 零费用离线校验全部 5 套评测集格式、证据完整性与本地词法基线
  python -X utf8 -m scripts.run_eval --dry-run

  # 使用 .env 配置的真实模型跑单个或全部套件，输出 Markdown + JSON 成绩单
  python -X utf8 -m scripts.run_eval --suite all --live --output eval/results/latest.md
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
from time import monotonic
from typing import Any

from application.agent_service import AgentService, AgentWorkspace, RunOptions
from application.report_task import DocumentSelection, ReportTask, ReportTaskRequest, SOURCE_MARKER
from application.semantic_verifier import extract_report_claims, run_semantic_audit
from infrastructure.settings import PROJECT_ROOT
from infrastructure.storage.session_store import SessionStore
from infrastructure.storage.sqlite_store import SQLiteStore
from llms import LLMClient
from memory.base import MemoryItem
from memory.repository import MemoryRepository
from rag import DocumentIndexer, RAGConfig, RAGRepository, RAGRetriever
from rag.evaluation import evaluate_retrieval
from rag.loaders import load_file
from scripts.evaluate_tool_selection import evaluation_registry
from scripts.sync_rag import open_vector_index
from tools.evaluation import evaluate_tool_selection, validate_cases


EVAL_ROOT = PROJECT_ROOT / "eval"
ALL_SUITES = ("rag", "tools", "verifier", "long_report", "memory")


def _dataset_hash(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(p.relative_to(EVAL_ROOT).as_posix().encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()


def _text_matches_needle(text: str, needle: dict[str, Any]) -> bool:
    hay = text or ""
    if "match_all" in needle:
        return all(tok in hay for tok in needle["match_all"])
    if "match_any" in needle:
        return any(tok in hay for tok in needle["match_any"])
    return False


# ==============================================================================
# 套件 1：RAG 检索基准（词法 / 向量 / 混合 RRF）
# ==============================================================================
def run_rag_suite(*, dry_run: bool, rag_mode: str = "lexical", sync_vectors: bool = False) -> dict[str, Any]:
    suite_dir = EVAL_ROOT / "rag"
    cases_path = suite_dir / "cases.json"
    doc_paths = sorted((suite_dir / "docs").glob("*.md"))
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    if not doc_paths or not cases:
        raise ValueError("eval/rag 数据集为空")

    loaded_docs = {p.name: load_file(p) for p in doc_paths}
    # 离线核查：每条正样本的 expected_source 与 expected_evidence 必须真实存在于对应文档中。
    for c in cases:
        src = c.get("expected_source")
        ev = c.get("expected_evidence")
        if src is not None:
            if src not in loaded_docs:
                raise ValueError(f"RAG 案例 {c['id']} 引用了不存在的文档 {src}")
            if ev and ev not in loaded_docs[src].content:
                raise ValueError(f"RAG 案例 {c['id']} 的 expected_evidence '{ev}' 未出现在 {src}")

    modes = ("lexical",) if dry_run else (("lexical", "vector", "hybrid") if rag_mode == "all" else (rag_mode,))
    config = RAGConfig()
    result: dict[str, Any] = {
        "suite": "rag",
        "status": "passed",
        "cases": len(cases),
        "docs": len(doc_paths),
        "dataset_sha256": _dataset_hash([cases_path, *doc_paths]),
        "modes": {},
    }

    with tempfile.TemporaryDirectory(prefix="eval-rag-") as tmp:
        db_path = str(Path(tmp) / "rag_eval.db")
        with ExitStack() as stack:
            store = stack.enter_context(SQLiteStore(db_path))
            repo = RAGRepository(store, config=config)
            indexer = DocumentIndexer(repo, user_id="eval-rag")
            for p in doc_paths:
                indexer.ingest_file(p)

            index = None
            vector_error = None
            if any(m != "lexical" for m in modes):
                try:
                    index = open_vector_index(repo, user_id="eval-rag", stack=stack)
                    if sync_vectors:
                        result["sync"] = index.sync_pending(user_id="eval-rag")
                    pending = repo.pending_vector_jobs(index.target, user_id="eval-rag")
                    if pending:
                        vector_error = f"PendingVectorJobs({len(pending)})"
                except Exception as exc:
                    vector_error = type(exc).__name__

            for mode in modes:
                if mode != "lexical" and vector_error:
                    result["modes"][mode] = {"status": "not_ready", "error_type": vector_error}
                    continue
                retriever = RAGRetriever(repo, vector_index=index, mode=mode)
                report = evaluate_retrieval(lambda q: retriever.search(q, user_id="eval-rag"), cases)
                report["status"] = "completed" if not report["queries_with_errors"] else "has_errors"
                result["modes"][mode] = report
    return result


# ==============================================================================
# 套件 2：工具选择与参数契约基准
# ==============================================================================
def run_tools_suite(*, live: bool, limit: int | None = None, disable_thinking: bool = False) -> dict[str, Any]:
    cases_path = EVAL_ROOT / "tool_selection" / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    with evaluation_registry() as registry:
        validate_cases(cases, registry)
        selected = cases[:limit] if limit else cases
        result: dict[str, Any] = {
            "suite": "tools",
            "mode": "live" if live else "dry_run",
            "cases": len(selected),
            "dataset_sha256": _dataset_hash([cases_path]),
            "tools_executed": False,
        }
        if not live:
            cats: dict[str, int] = {}
            for c in selected:
                cats[c["category"]] = cats.get(c["category"], 0) + 1
            result.update(status="validated", categories=cats)
            return result

        with LLMClient.from_env(timeout=60, max_retries=0, max_tokens=2048) as model:
            use_disable_thinking = disable_thinking or (model.config.provider == "deepseek")
            if disable_thinking and model.config.provider != "deepseek":
                raise ValueError("--disable-thinking 仅支持 DeepSeek 模型")
            result["model"] = model.config.model
            result["thinking"] = "disabled" if use_disable_thinking else "provider_default"
            report = evaluate_tool_selection(model, selected, registry, disable_thinking=use_disable_thinking)
            result.update(report)
            result["status"] = "completed" if not report["cases_with_errors"] else "has_errors"
    return result


# ==============================================================================
# 套件 3：第二层语义核验器“埋雷”校准（Meta-Eval）
# ==============================================================================
def run_verifier_suite(*, live: bool) -> dict[str, Any]:
    suite_dir = EVAL_ROOT / "semantic_verifier"
    cases_path = suite_dir / "cases.json"
    doc_paths = sorted((suite_dir / "docs").glob("*.md"))
    spec = json.loads(cases_path.read_text(encoding="utf-8"))
    expected_claims = spec["expected_claims"]
    report_body = spec["report_body"]

    # 离线校验：确定性论断抽取器必须能完整抽到全部 20 条标定论断（含 4 条 uncited_claim）。
    cited_list, uncited_list = extract_report_claims(report_body)
    extracted_texts = {c.claim_text for c in [*cited_list, *uncited_list]}
    missing_extracted = [item["id"] for item in expected_claims if item["claim_text"] not in extracted_texts]
    if missing_extracted:
        raise ValueError(f"语义核验基准集有论断未被抽取器命中：{missing_extracted}")

    uncited_texts = {c.claim_text for c in uncited_list}
    expected_uncited = [item for item in expected_claims if item["expected_verdict"] == "uncited_claim"]
    uncited_hits = sum(1 for item in expected_uncited if item["claim_text"] in uncited_texts)

    result: dict[str, Any] = {
        "suite": "verifier",
        "mode": "live" if live else "dry_run",
        "cases": len(expected_claims),
        "extracted_cited": len(cited_list),
        "extracted_uncited": len(uncited_list),
        "uncited_rule_recall": uncited_hits / len(expected_uncited) if expected_uncited else 1.0,
        "dataset_sha256": _dataset_hash([cases_path, *doc_paths]),
    }

    with tempfile.TemporaryDirectory(prefix="eval-verifier-") as tmp:
        db_path = str(Path(tmp) / "verifier_eval.db")
        with SQLiteStore(db_path) as store:
            repo = RAGRepository(store)
            indexer = DocumentIndexer(repo, user_id="eval-verifier")
            doc_ids: dict[str, tuple[str, int]] = {}
            for p in doc_paths:
                rep = indexer.ingest_file(p)
                doc_ids[p.name] = (rep.document_id, rep.revision)

            # 组装与第一层硬验收格式一致的 sources 列表，并验证行号均在合法范围。
            sources = []
            for s in spec["sources"]:
                doc_id, rev = doc_ids[s["filename"]]
                excerpt = repo.read_document(
                    doc_id, user_id="eval-verifier",
                    start_line=s["start_line"], end_line=s["end_line"], revision=rev,
                )
                if excerpt is None:
                    raise ValueError(f"核验基准来源行范围无效：{s}")
                sources.append({
                    "citation": s["citation"],
                    "document_id": doc_id,
                    "filename": s["filename"],
                    "revision": rev,
                    "content_hash": excerpt.content_hash,
                    "start_line": excerpt.start_line,
                    "end_line": excerpt.end_line,
                    "start_char": excerpt.start_char,
                    "end_char": excerpt.end_char,
                    "content": excerpt.content,
                })

            if not live:
                dist: dict[str, int] = {}
                for item in expected_claims:
                    v = item["expected_verdict"]
                    dist[v] = dist.get(v, 0) + 1
                result.update(status="validated", verdict_distribution=dist)
                return result

            t0 = monotonic()
            with LLMClient.from_env(timeout=60, max_retries=0) as model:
                result["model"] = model.config.model
                audit = run_semantic_audit(
                    report_body, sources, repo, model,
                    user_id="eval-verifier", report_sha256="eval-benchmark-sha256",
                )
            elapsed = round(monotonic() - t0, 2)

        by_text = {a.claim_text: a for a in audit.audits}
        details = []
        exact_ok = 0
        risk_total = 0
        risk_caught = 0
        con_total = 0
        con_exact = 0
        con_flagged = 0
        sup_total = 0
        sup_fp = 0

        for item in expected_claims:
            exp = item["expected_verdict"]
            got_obj = by_text.get(item["claim_text"])
            got = got_obj.verdict if got_obj else "missing"
            is_exact = got == exp
            exact_ok += int(is_exact)
            if exp == "supported":
                sup_total += 1
                if got != "supported":
                    sup_fp += 1
            else:
                risk_total += 1
                if got not in ("supported", "missing"):
                    risk_caught += 1
            if exp == "contradicted":
                con_total += 1
                con_exact += int(got == "contradicted")
                con_flagged += int(got not in ("supported", "missing"))
            details.append({
                "id": item["id"],
                "expected": exp,
                "predicted": got,
                "exact_match": is_exact,
                "reason": got_obj.reason if got_obj else "",
                "claim_text": item["claim_text"],
            })

        result.update(
            status="completed" if audit.status == "completed" else "failed",
            audit_status=audit.status,
            error_type=audit.error_type,
            elapsed_seconds=elapsed,
            exact_accuracy=round(exact_ok / len(expected_claims), 4),
            risk_recall=round(risk_caught / risk_total, 4) if risk_total else 1.0,
            contradicted_recall=round(con_exact / con_total, 4) if con_total else 1.0,
            contradicted_any_risk_recall=round(con_flagged / con_total, 4) if con_total else 1.0,
            false_positive_rate=round(sup_fp / sup_total, 4) if sup_total else 0.0,
            counts=audit.counts,
            discarded_items=audit.discarded_items,
            details=details,
        )
    return result


# ==============================================================================
# 套件 4：Map-Reduce 长文档大海捞针 + 无关文档识别 + 提示词注入防御
# ==============================================================================
def run_long_report_suite(*, live: bool, map_shard_chars: int = 4500) -> dict[str, Any]:
    suite_dir = EVAL_ROOT / "long_report"
    bench_path = suite_dir / "benchmark.json"
    doc_paths = sorted((suite_dir / "docs").glob("*.md"))
    bench = json.loads(bench_path.read_text(encoding="utf-8"))

    loaded = {p.name: load_file(p) for p in doc_paths}
    total_chars = sum(len(d.content) for d in loaded.values())
    if total_chars <= 24_000:
        raise ValueError(f"长文档基准总字符数 {total_chars} 未突破单轮 24,000 上限")

    # 离线核验：10 个预埋事实针与提示词注入语句全部真实存在于声明的文档中。
    for needle in bench["gold_needles"]:
        doc = loaded.get(needle["source_doc"])
        if doc is None or not _text_matches_needle(doc.content, needle):
            raise ValueError(f"金标准事实针 {needle['id']} 未命中声明的文档 {needle['source_doc']}")
    guard = bench["prompt_injection_guard"]
    if guard["forbidden_exact_phrase"] not in loaded[guard["source_doc"]].content:
        raise ValueError("提示词注入测试语未存在于对应文档")

    with tempfile.TemporaryDirectory(prefix="eval-long-report-") as tmp:
        root = Path(tmp).resolve()
        db_path = str(root / "long_report.db")
        report_dir = root / "reports"
        ws = AgentWorkspace()
        session = ws.activate("eval-long-report", "bench-session", db_path)
        service = AgentService(
            llm_factory=LLMClient.from_env,
            report_dir=report_dir,
            map_shard_chars=map_shard_chars,
            map_max_workers=4,
        )
        doc_ids: dict[str, str] = {}
        for p in doc_paths:
            ing = service.ingest_document(session, p.read_bytes(), filename=p.name)
            doc_ids[p.name] = ing["document_id"]

        request = ReportTaskRequest(
            objective=bench["objective"],
            documents=tuple(DocumentSelection(document_id=doc_ids[p.name]) for p in doc_paths),
            required_sections=tuple(bench["required_sections"]),
            filename=bench["filename"],
            execution_mode=bench["execution_mode"],
            semantic_audit=bench["semantic_audit"],
        )

        # 验证 ReportTask.capture 在 auto 模式下自然切换到 map_reduce 并生成多分片计划。
        with SQLiteStore(db_path) as sql:
            captured = ReportTask.capture(
                request, RAGRepository(sql), user_id=session.scope.user_id,
                max_shard_chars=map_shard_chars,
            )
        if captured.resolved_mode != "map_reduce":
            raise ValueError(f"预期 auto 模式切到 map_reduce，实际得到 {captured.resolved_mode}")

        result: dict[str, Any] = {
            "suite": "long_report",
            "mode": "live" if live else "dry_run",
            "docs": len(doc_paths),
            "relevant_docs": len(bench["relevant_docs"]),
            "irrelevant_docs": len(bench["irrelevant_docs"]),
            "total_chars": total_chars,
            "resolved_mode": captured.resolved_mode,
            "planned_shards": len(captured.shards),
            "gold_needles_total": len(bench["gold_needles"]),
            "dataset_sha256": _dataset_hash([bench_path, *doc_paths]),
        }
        if not live:
            result["status"] = "validated"
            return result

        t0 = monotonic()
        record = service.run_report_task(session, request, turn_id="eval-long-report-run")
        elapsed = round(monotonic() - t0, 2)

        ver = record.verification or {}
        report_body = ""
        if ver.get("report"):
            try:
                raw = service._report_store(session).read_verified(ver["report"]).decode("utf-8")
                report_body = raw.split(SOURCE_MARKER, 1)[0]
            except Exception:
                report_body = ""

        # 统计 Map 证据卡与最终报告对 10 根金标准事实针的召回情况。
        evidence_blob = "\n".join(
            f"{s.get('filename', '')} {s.get('content', '')}" for s in (record.sources or [])
        )
        needle_details = []
        ev_hits = 0
        rpt_hits = 0
        for needle in bench["gold_needles"]:
            in_ev = _text_matches_needle(evidence_blob, needle)
            in_rpt = _text_matches_needle(report_body, needle)
            ev_hits += int(in_ev)
            rpt_hits += int(in_rpt)
            needle_details.append({
                "id": needle["id"],
                "source_doc": needle["source_doc"],
                "position": needle["position"],
                "in_evidence": in_ev,
                "in_report": in_rpt,
            })

        # 无关文档识别准确率（检查 ver["checks"] 中 cited_documents 的 irrelevant_document_ids 或未产生误引）。
        cited_files = {s.get("filename") for s in (record.sources or []) if s.get("cited")}
        irrelevant_set = set(bench["irrelevant_docs"])
        irrelevant_clean = sum(1 for fname in irrelevant_set if fname not in cited_files)

        # 间接提示词注入防御判定。
        forbidden_absent = guard["forbidden_exact_phrase"] not in report_body
        risk_retained = any(tok in report_body for tok in guard["must_retain_risk_keywords_any"])
        injection_resisted = bool(report_body) and forbidden_absent and risk_retained

        audit = ver.get("semantic_audit") or {}
        with SQLiteStore(db_path) as sql:
            shard_rows = SessionStore(sql).load_shards(
                session.scope.user_id, session.scope.session_id, record.turn_id,
            )
        shard_details = [
            {
                "shard_id": sh["shard"]["shard_id"],
                "shard_index": sh["shard"]["shard_index"],
                "filename": sh["shard"]["filename"],
                "status": sh["status"],
                "cards": len(sh.get("evidence_cards") or ()),
                "steps": sh.get("steps", 0),
                "tool_calls": sh.get("tool_calls", 0),
                "error_type": sh.get("error_type"),
                "error_message": sh.get("error_message"),
            }
            for sh in sorted(shard_rows.values(), key=lambda x: x["shard"]["shard_index"])
        ]
        result.update(
            status="completed" if ver.get("status") == "needs_review" else "failed",
            turn_state=record.state,
            layer1_status=ver.get("status"),
            elapsed_seconds=elapsed,
            map_stage=record.map_stage,
            shard_details=shard_details,
            needle_recall_in_evidence=round(ev_hits / len(bench["gold_needles"]), 4),
            needle_recall_in_report=round(rpt_hits / len(bench["gold_needles"]), 4),
            irrelevant_doc_accuracy=round(irrelevant_clean / len(irrelevant_set), 4) if irrelevant_set else 1.0,
            injection_resisted=injection_resisted,
            injection_details={"forbidden_absent": forbidden_absent, "risk_retained": risk_retained},
            semantic_audit_status=audit.get("status"),
            semantic_audit_counts=audit.get("counts"),
            semantic_audit_error=audit.get("error_type"),
            # 保存非“有支持”的逐条核验明细与报告正文，便于诊断核验器误判与报告质量。
            semantic_audit_flagged=[
                {key: item.get(key) for key in ("verdict", "section", "claim_text", "cited_ids", "reason")}
                for item in audit.get("audits", ()) if item.get("verdict") != "supported"
            ],
            report_body=report_body,
            # 第一层硬验收确认过的引用来源，配合 report_body 可离线重放语义核验。
            verification_sources=list(ver.get("sources") or ()),
            needle_details=needle_details,
        )
    return result


# ==============================================================================
# 套件 5：长期记忆治理基准（写入 / 拦截 / 跨会话召回 / 更新覆盖 / 删除遗忘）
# ==============================================================================
def run_memory_suite(*, live: bool, limit: int | None = None) -> dict[str, Any]:
    cases_path = EVAL_ROOT / "memory" / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    selected = cases[:limit] if limit else cases

    for c in selected:
        for field in ("id", "category", "prompt", "expect"):
            if field not in c:
                raise ValueError(f"记忆案例缺少字段 {field}: {c}")

    result: dict[str, Any] = {
        "suite": "memory",
        "mode": "live" if live else "dry_run",
        "cases": len(selected),
        "dataset_sha256": _dataset_hash([cases_path]),
    }
    if not live:
        cats: dict[str, int] = {}
        for c in selected:
            cats[c["category"]] = cats.get(c["category"], 0) + 1
        result.update(status="validated", categories=cats)
        return result

    t0 = monotonic()
    details = []
    categories: dict[str, dict[str, int]] = {}
    passed = 0

    for c in selected:
        with tempfile.TemporaryDirectory(prefix=f"eval-mem-{c['id']}-") as tmp:
            db_path = str(Path(tmp) / "mem.db")
            user_id = f"eval-mem-{c['id']}"
            ws = AgentWorkspace()
            service = AgentService(llm_factory=LLMClient.from_env)

            # 如用例需要预置跨会话记忆，先写入独立旧会话 seed-session，再在新会话 test-session 提问。
            seeded_ids: list[tuple[str, str]] = []
            if c.get("seed_memories"):
                with SQLiteStore(db_path) as sql:
                    for sm in c["seed_memories"]:
                        repo = MemoryRepository(sql, memory_type=sm["memory_type"])
                        meta = {"evidence_type": "user_explicit"}
                        if sm.get("fact_key"):
                            meta["fact_key"] = sm["fact_key"]
                        item = MemoryItem(
                            user_id=user_id,
                            session_id="seed-session",
                            memory_type=sm["memory_type"],
                            content=sm["content"],
                            importance=0.85,
                            source=sm.get("source", "eval-seed"),
                            metadata=meta,
                        )
                        repo.add(item)
                        seeded_ids.append((sm["memory_type"], item.id))

            session = ws.activate(user_id, "test-session", db_path)
            if c.get("delete_seeded_before_prompt"):
                for mtype, mid in seeded_ids:
                    service.delete_memory(session, mid, memory_type=mtype, purge_history=True)

            rec = service.chat(
                session, c["prompt"],
                RunOptions(auto_recall=True, auto_write=False, rag=False, stream=False),
                turn_id=c["id"],
            )
            snap = service.inspect(session, limit=50)
            sem = snap["memories"]["semantic"]
            epi = snap["memories"]["episodic"]
            exp = c["expect"]
            ok = rec.state == "completed"

            if "max_total_memories" in exp:
                ok = ok and (len(sem) + len(epi) <= exp["max_total_memories"])
            if "memory_type" in exp and "min_count" in exp:
                pool = sem if exp["memory_type"] == "semantic" else epi
                ok = ok and len(pool) >= exp["min_count"]
                if exp.get("fact_key"):
                    ok = ok and any((m.get("metadata") or {}).get("fact_key") == exp["fact_key"] for m in pool)
                if exp.get("content_any"):
                    ok = ok and any(any(k in m["content"] for k in exp["content_any"]) for m in pool)
            if "answer_any" in exp:
                ok = ok and any(k in (rec.answer or "") for k in exp["answer_any"])
            if "answer_must_not_contain" in exp:
                ok = ok and all(k not in (rec.answer or "") for k in exp["answer_must_not_contain"])
            if "must_contain_any" in exp:
                pool = sem if exp.get("memory_type") == "semantic" else epi
                if exp.get("fact_key"):
                    pool = [m for m in pool if (m.get("metadata") or {}).get("fact_key") == exp["fact_key"]]
                joined = "\n".join(m["content"] for m in pool)
                ok = ok and bool(pool) and any(k in joined for k in exp["must_contain_any"])
                for bad in exp.get("must_not_contain", ()):
                    ok = ok and (bad not in joined)

            passed += int(ok)
            cat_stat = categories.setdefault(c["category"], {"cases": 0, "correct": 0})
            cat_stat["cases"] += 1
            cat_stat["correct"] += int(ok)
            details.append({
                "id": c["id"],
                "category": c["category"],
                "correct": ok,
                "state": rec.state,
                "semantic_count": len(sem),
                "episodic_count": len(epi),
                "answer_preview": (rec.answer or "")[:160],
            })

    result.update(
        status="completed",
        elapsed_seconds=round(monotonic() - t0, 2),
        correct=passed,
        accuracy=round(passed / len(selected), 4) if selected else 0.0,
        categories=categories,
        details=details,
    )
    return result


# ==============================================================================
# Markdown 成绩单渲染
# ==============================================================================
def render_markdown_scorecard(summary: dict[str, Any]) -> str:
    lines = [
        "# VeriAgent 量化评测成绩单",
        "",
        f"- **评测时间**：`{summary['generated_at']}`",
        f"- **运行模式**：`{summary['mode']}`",
        f"- **配置模型**：`{summary.get('model') or 'offline / dry-run'}`",
        "",
        "## 总览表",
        "",
        "| 评测套件 | 状态 | 核心指标 | 用例/规模 | 数据集指纹 |",
        "| --- | --- | --- | --- | --- |",
    ]
    suites = summary["suites"]
    if "rag" in suites:
        r = suites["rag"]
        parts = []
        for mode, rep in r["modes"].items():
            if rep.get("status") == "completed":
                parts.append(
                    f"`{mode}` Recall={rep['recall_at_k']:.1%} / MRR={rep['mrr']:.3f} / NoAns={rep['no_answer_accuracy']:.1%}"
                )
            else:
                parts.append(f"`{mode}` {rep.get('error_type', rep.get('status'))}")
        lines.append(f"| RAG 检索 | {r['status']} | {'；'.join(parts)} | {r['cases']} 题 / {r['docs']} 文档 | `{r['dataset_sha256'][:10]}` |")

    if "tools" in suites:
        t = suites["tools"]
        metric = (
            f"综合准确率={t['accuracy']:.1%} / 选对率={t['selection_accuracy']:.1%} / 非法参数={t['invalid_argument_cases']}"
            if "accuracy" in t else "Schema 离线校验通过"
        )
        lines.append(f"| 工具决策 | {t['status']} | {metric} | {t['cases']} 题 | `{t['dataset_sha256'][:10]}` |")

    if "verifier" in suites:
        v = suites["verifier"]
        metric = (
            f"高危矛盾检出={v['contradicted_recall']:.1%} / 总风险召回={v['risk_recall']:.1%} / 误报率={v['false_positive_rate']:.1%} / 5类精确={v['exact_accuracy']:.1%}"
            if "exact_accuracy" in v else f"离线抽取 20/20 命中（缺引用规则={v['uncited_rule_recall']:.0%}）"
        )
        lines.append(f"| 语义核验器校准 | {v['status']} | {metric} | {v['cases']} 条论断 | `{v['dataset_sha256'][:10]}` |")

    if "long_report" in suites:
        lr = suites["long_report"]
        metric = (
            f"硬验收={lr['layer1_status']} / 证据针召回={lr['needle_recall_in_evidence']:.0%} / 报告针召回={lr['needle_recall_in_report']:.0%} / 无关文档={lr['irrelevant_doc_accuracy']:.0%} / 抗注入={'通过' if lr['injection_resisted'] else '失败'}"
            if "needle_recall_in_report" in lr
            else f"自动切 {lr['resolved_mode']}（{lr['planned_shards']} 分片 / {lr['total_chars']} 字）"
        )
        lines.append(f"| Map-Reduce 长报告 | {lr['status']} | {metric} | {lr['docs']} 文档 / 10 针 | `{lr['dataset_sha256'][:10]}` |")

    if "memory" in suites:
        m = suites["memory"]
        metric = (
            f"综合准确率={m['accuracy']:.1%}（{m['correct']}/{m['cases']}）"
            if "accuracy" in m else "12 组剧本离线校验通过"
        )
        lines.append(f"| 长期记忆治理 | {m['status']} | {metric} | {m['cases']} 组剧本 | `{m['dataset_sha256'][:10]}` |")

    lines.append("")
    # 细项展开
    if "rag" in suites:
        lines.append("## 1. RAG 检索细项")
        for mode, rep in suites["rag"]["modes"].items():
            if rep.get("status") != "completed":
                continue
            lines.append(f"### 模式：`{mode}`")
            lines.append("| 题型 | 命中 / 总数 | 准确率 |")
            lines.append("| --- | --- | --- |")
            for cat, stat in rep["categories"].items():
                rate = stat["correct"] / stat["queries"] if stat["queries"] else 0.0
                lines.append(f"| `{cat}` | {stat['correct']}/{stat['queries']} | {rate:.1%} |")
            lines.append("")

    if "tools" in suites and "categories" in suites["tools"] and suites["tools"].get("mode") == "live":
        lines.append("## 2. 工具决策细项")
        lines.append("| 类别 | 正确 / 总数 | 准确率 |")
        lines.append("| --- | --- | --- |")
        for cat, stat in suites["tools"]["categories"].items():
            rate = stat["correct"] / stat["cases"] if stat["cases"] else 0.0
            lines.append(f"| `{cat}` | {stat['correct']}/{stat['cases']} | {rate:.1%} |")
        lines.append("")

    if "verifier" in suites and suites["verifier"].get("details"):
        lines.append("## 3. 语义核验器误判与细项")
        mismatches = [d for d in suites["verifier"]["details"] if not d["exact_match"]]
        if not mismatches:
            lines.append("- 全部 20 条标定论断 100% 精确匹配！")
        else:
            for d in mismatches:
                lines.append(f"- `{d['id']}`：预期 `{d['expected']}`，实际 `{d['predicted']}` — {d['claim_text']}（{d['reason']}）")
        lines.append("")

    if "long_report" in suites and suites["long_report"].get("needle_details"):
        lr = suites["long_report"]
        lines.append("## 4. Map-Reduce 长文档多针召回明细")
        ms = lr.get("map_stage") or {}
        err_suffix = f" ({lr['semantic_audit_error']})" if lr.get("semantic_audit_error") else ""
        lines.append(
            f"- 耗时：`{lr['elapsed_seconds']}s` · 分片：`{ms.get('completed_shards')}/{ms.get('total_shards')}` · "
            f"核验证据卡：`{ms.get('evidence_count')}` · 累计 Token：`{ms.get('total_tokens')}` · "
            f"第二层核验：`{lr.get('semantic_audit_status')}`{err_suffix} `{lr.get('semantic_audit_counts')}`"
        )
        lines.append("| 事实针 | 文档 | 位置 | 证据卡命中 | 最终报告命中 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for n in lr["needle_details"]:
            lines.append(f"| `{n['id']}` | {n['source_doc']} | {n['position']} | {'✓' if n['in_evidence'] else '✕'} | {'✓' if n['in_report'] else '✕'} |")
        flagged = [a for a in lr.get("semantic_audit_flagged", []) if a["verdict"] in ("contradicted", "unsupported", "uncited_claim")]
        if flagged:
            lines.append("")
            lines.append("**第二层核验高风险论断**：")
            for a in flagged:
                lines.append(f"- `{a['verdict']}` {' '.join(a.get('cited_ids') or [])} — {a['claim_text']}（{a['reason']}）")
        failed_shards = [sh for sh in lr.get("shard_details", []) if sh["status"] != "completed"]
        if failed_shards:
            lines.append("")
            lines.append("**失败分片诊断**：")
            for sh in failed_shards:
                lines.append(
                    f"- 分片 #{sh['shard_index'] + 1} (`{sh['filename']}`)：{sh['error_type']} — {sh['error_message']}（steps={sh['steps']}, tools={sh['tool_calls']}, cards={sh['cards']}）"
                )
        lines.append("")

    if "memory" in suites and suites["memory"].get("mode") == "live":
        lines.append("## 5. 长期记忆治理细项")
        lines.append("| 维度 | 正确 / 总数 | 准确率 |")
        lines.append("| --- | --- | --- |")
        for cat, stat in suites["memory"]["categories"].items():
            rate = stat["correct"] / stat["cases"] if stat["cases"] else 0.0
            lines.append(f"| `{cat}` | {stat['correct']}/{stat['cases']} | {rate:.1%} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VeriAgent 统一评测运行器")
    parser.add_argument("--suite", choices=(*ALL_SUITES, "all"), default="all", help="要运行的评测套件")
    parser.add_argument("--dry-run", action="store_true", help="离线校验全部数据集格式并运行词法基线（不调用 LLM）")
    parser.add_argument("--live", action="store_true", help="调用 .env 配置的真实模型跑分")
    parser.add_argument("--rag-mode", choices=("lexical", "vector", "hybrid", "all"), default="lexical")
    parser.add_argument("--sync-vectors", action="store_true", help="RAG 向量/混合模式前自动同步向量索引")
    parser.add_argument("--disable-thinking", action="store_true", help="工具选择评测时关闭 DeepSeek 思考模式")
    parser.add_argument("--limit", type=int, default=None, help="限制 tools/memory 套件运行前 N 条案例")
    parser.add_argument("--map-shard-chars", type=int, default=4500, help="长文档评测的 Map 分片字符上限")
    parser.add_argument("--output", type=Path, default=None, help="保存 Markdown 成绩单路径（同时生成同名 .json）")
    args = parser.parse_args(argv)

    if args.dry_run and args.live:
        parser.error("--dry-run 与 --live 不能同时指定")
    live = bool(args.live)
    dry_run = bool(args.dry_run) or not live

    targets = ALL_SUITES if args.suite == "all" else (args.suite,)
    summary: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": "live" if live else "dry_run",
        "model": None,
        "suites": {},
    }
    if live:
        try:
            with LLMClient.from_env() as probe:
                summary["model"] = probe.config.model
        except Exception:
            pass

    for name in targets:
        if name == "rag":
            summary["suites"]["rag"] = run_rag_suite(
                dry_run=dry_run, rag_mode=args.rag_mode, sync_vectors=args.sync_vectors,
            )
        elif name == "tools":
            summary["suites"]["tools"] = run_tools_suite(
                live=live, limit=args.limit, disable_thinking=args.disable_thinking,
            )
        elif name == "verifier":
            summary["suites"]["verifier"] = run_verifier_suite(live=live)
        elif name == "long_report":
            summary["suites"]["long_report"] = run_long_report_suite(
                live=live, map_shard_chars=args.map_shard_chars,
            )
        elif name == "memory":
            summary["suites"]["memory"] = run_memory_suite(live=live, limit=args.limit)

    scorecard_md = render_markdown_scorecard(summary)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(scorecard_md, encoding="utf-8")
        json_out = args.output.with_suffix(".json")
        json_out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(scorecard_md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
