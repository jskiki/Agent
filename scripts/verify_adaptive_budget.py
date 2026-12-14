"""Offline adaptive-budget integration checks (no provider or network calls)."""
from copy import deepcopy
from dataclasses import replace
import json
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import patch

from agents import Agent, AgentConfig
from agents.adaptive import AdaptiveBudgetController, EvidenceProgress
from agents.budget import ExecutionBudget
from application.agent_service import RunOptions
from infrastructure.storage.sqlite_store import SQLiteStore
from llms import LLMResponse, TokenUsage, ToolCall
from rag import RAGRepository
from rag.config import RAGConfig
from tools.document_tool import DocumentReadTool, register_document_tools
from tools.registry import ToolRegistry
from tools.types import ToolExecution
from scripts import verify_research as research_checks
from scripts.verify_research import delegate, text_response, tool_response


class SequenceModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, messages, **options):
        self.requests.append((deepcopy(messages), deepcopy(options)))
        return self.responses.pop(0)


class AdaptiveAcceptance(unittest.TestCase):
    setUp = research_checks.ResearchAcceptance.setUp
    chat = research_checks.ResearchAcceptance.chat

    def test_feedback_is_refreshed_for_each_step_and_not_saved_as_history(self):
        self.models.plan = [delegate("ALPHA")]
        record = self.chat()
        children = [r for r in self.models.requests if r["child"]]
        self.assertEqual(record.state, "completed")
        views = []
        for request in children:
            system = json.loads(request["messages"])[0]["content"]
            self.assertEqual(system.count("[执行器预算反馈"), 1)
            data = next(line for line in system.splitlines() if line.startswith('{"role":'))
            views.append(json.loads(data))
        self.assertGreater(views[0]["remaining_model_calls"], views[1]["remaining_model_calls"])
        self.assertEqual(views[1]["progress"]["unique_sources"], 1)
        self.assertTrue(record.budget_policy)
        self.models.plan = []
        self.service.chat(self.session, "继续简单对话", RunOptions(auto_recall=False))
        self.assertNotIn("执行器预算反馈", self.models.requests[-1]["messages"])

    def test_productive_worker_can_exceed_the_old_six_step_limit(self):
        for index in range(6):
            self.service.ingest_document(self.session, f"NODE{index} fact {index}\n".encode(), filename=f"n{index}.md")
        self.models.child_plan = [("rag_search", {"query": f"NODE{index}"}) for index in range(6)]
        self.models.plan = [delegate("研究多个独立事实")]
        record = self.chat()
        child = record.research_tasks[0]
        self.assertEqual(record.state, "completed")
        self.assertEqual(child["status"], "completed")
        self.assertEqual(child["steps"], 7)
        self.assertEqual(child["budget_policy"]["progress"]["unique_sources"], 6)
        self.assertGreaterEqual(len(child["budget_policy"]["grants"]), 2)
        self.assertFalse(record.unknown_citations)
        self.assertEqual(record.execution_budget["max_model_calls"], 24)

    def test_repeated_evidence_stops_early_with_a_real_final_answer(self):
        self.models.plan = [delegate("LOOP")]
        record = self.chat()
        child = record.research_tasks[0]
        self.assertEqual(record.state, "completed")
        self.assertEqual(child["status"], "completed")
        self.assertEqual(child["budget_policy"]["stop_reason"], "no_progress")
        self.assertEqual(child["budget_policy"]["progress"]["unique_sources"], 1)
        self.assertEqual(child["tool_calls"], 4)
        self.assertLess(child["steps"], child["budget_policy"]["hard_max_steps"])
        children = [r for r in self.models.requests if r["child"]]
        self.assertEqual(children[-1]["tool_choice"], "none")
        self.assertTrue(json.loads(record.observations[0]["output"])["tasks"][0]["gaps"])

    def test_one_strategy_change_can_restore_progress(self):
        self.models.child_plan = [("rag_search", {"query": query}) for query in ("ALPHA", "ALPHA", "ALPHA", "BETA")]
        self.models.plan = [delegate("比较方案")]
        record = self.chat()
        child = record.research_tasks[0]
        self.assertEqual(child["status"], "completed")
        self.assertEqual(child["budget_policy"]["progress"]["unique_sources"], 2)
        phases = [e["details"]["phase"] for e in child["events"] if e["kind"] == "budget_phase_changed"]
        self.assertIn("replan", phases)
        self.assertEqual(child["budget_policy"]["stop_reason"], "model_answer")

    def test_empty_searches_receive_only_one_replan_opportunity(self):
        self.models.child_plan = [("rag_search", {"query": "MISSING" + str(index)}) for index in range(9)]
        self.models.plan = [delegate("没有对应资料的研究问题")]
        record = self.chat()
        child = record.research_tasks[0]
        self.assertEqual(child["tool_calls"], 3)
        self.assertEqual(child["budget_policy"]["stop_reason"], "no_progress")
        self.assertEqual(sum(g["reason"] == "replan_once" for g in child["budget_policy"]["grants"]), 1)
        self.assertFalse(record.sources)

    def test_aspect_coverage_is_a_source_backed_hint_not_a_success_verdict(self):
        self.models.plan = [("delegate_research", {"tasks": [{"question": "ALPHA", "source": "knowledge",
                                                           "aspects": ["ALPHA", "MIGRATION"]}]})]
        record = self.chat()
        progress = record.research_tasks[0]["budget_policy"]["progress"]
        self.assertTrue(progress["coverage_is_heuristic"])
        self.assertTrue(progress["aspect_evidence"]["ALPHA"])
        self.assertFalse(progress["aspect_evidence"]["MIGRATION"])
        payload = json.loads(record.observations[0]["output"])
        self.assertEqual(payload["tasks"][0]["aspects_without_evidence"], ["MIGRATION"])
        self.assertIsNone(record.verification)

    def test_time_reserve_prevents_launching_new_workers(self):
        def nearly_expired(**options):
            budget = ExecutionBudget(**options)
            budget.deadline = monotonic() + 5
            return budget
        self.models.plan = [delegate("ALPHA")]
        with patch("application.agent_service.ExecutionBudget", side_effect=nearly_expired):
            record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertFalse(record.research_tasks)
        self.assertEqual(record.budget_policy["stop_reason"], "time_reserve")
        self.assertEqual(record.execution_budget["tool_calls"], 0)
        self.assertEqual(self.models.requests[0]["tool_choice"], "none")

    def test_token_reserve_blocks_new_work_and_allows_a_final_answer(self):
        executed = []
        registry = ToolRegistry()
        def write():
            executed.append(True)
            return {"ok": True}
        registry.register_callable(write)
        model = SequenceModel([replace(tool_response("write", {}), usage=TokenUsage(32_000, 1000, 33_000)),
                               text_response("尚未执行写入，已停止新增操作。")])
        budget = ExecutionBudget()
        result = Agent("main", model, registry, config=AgentConfig(max_steps=16, max_tool_calls=16)).execute(
            "测试收尾", budget=budget, controller=AdaptiveBudgetController(budget))
        self.assertEqual(result.status, "completed")
        self.assertFalse(executed)
        self.assertEqual(result.budget_policy["stop_reason"], "token_reserve")
        self.assertEqual(result.observations[0].error_type, "BudgetPolicyBlocked")
        self.assertFalse(json.loads(result.observations[0].output)["executed"])
        self.assertEqual(model.requests[-1][1]["tool_choice"], "none")
        self.assertEqual(model.requests[-1][1]["max_tokens"], 1200)

    def test_stalled_tool_batch_does_not_execute_its_trailing_write(self):
        executed = []
        with SQLiteStore(self.path, read_only=True) as sql:
            registry = ToolRegistry()
            register_document_tools(registry, RAGRepository(sql, initialize=False), user_id="alice")
            def write():
                executed.append(True)
                return {"ok": True}
            registry.register_callable(write)
            calls = tuple(ToolCall(str(i), "rag_search", '{"query":"ALPHA"}') for i in range(4))
            response = LLMResponse("batch", "scripted", None, "tool_calls", calls + (ToolCall("write", "write", "{}"),),
                                   TokenUsage(5, 5, 10))
            model = SequenceModel([response, text_response("只汇总已有证据，未执行写入。")])
            budget = ExecutionBudget()
            result = Agent("main", model, registry, config=AgentConfig(max_steps=16, max_tool_calls=16)).execute(
                "研究后写入", budget=budget, controller=AdaptiveBudgetController(budget))
        self.assertEqual(result.status, "completed")
        self.assertFalse(executed)
        self.assertEqual(result.observations[-1].error_type, "BudgetPolicyBlocked")
        # Every requested call ID has an honest tool message, so protocol remains valid.
        tool_messages = [m for m in model.requests[-1][0] if m["role"] == "tool"]
        self.assertEqual(len(tool_messages), 5)
        self.assertEqual(len({m["tool_call_id"] for m in tool_messages}), 5)

    def test_noncompliant_model_cannot_use_tools_in_finalization(self):
        executed = []
        registry = ToolRegistry()
        def write():
            executed.append(True)
            return {"ok": True}
        registry.register_callable(write)
        budget = ExecutionBudget()
        budget.deadline = monotonic() + 5
        model = SequenceModel([tool_response("write", {})])
        result = Agent("main", model, registry).execute("测试", budget=budget,
                                                       controller=AdaptiveBudgetController(budget))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_type, "BudgetFinalizationError")
        self.assertFalse(executed)
        self.assertIsNone(result.answer)

    def test_budget_finalization_never_claims_an_unfinished_read_is_complete(self):
        doc = self.service.ingest_document(self.session, ("LONG " + "正文" * 3000).encode(), filename="read.md")
        with SQLiteStore(self.path, read_only=True) as sql:
            registry = ToolRegistry()
            repository = RAGRepository(sql, config=RAGConfig(max_context_chars=1800), initialize=False)
            registry.register_tool(DocumentReadTool(repository, user_id="alice"))
            model = SequenceModel([tool_response("document_read", {"document_id": doc["document_id"]}),
                                   text_response("我已阅读全部资料。")])
            budget = ExecutionBudget()
            def checkpoint(receipt):
                budget.deadline = monotonic() + 5
            result = Agent("main", model, registry).execute("读完资料", budget=budget,
                controller=AdaptiveBudgetController(budget), on_tool_result=checkpoint)
        self.assertEqual(result.status, "incomplete")
        self.assertIsNone(result.answer)
        self.assertTrue(result.reading_progress)
        self.assertLess(result.reading_progress[0]["read_chars"], result.reading_progress[0]["total_chars"])

    def test_parallel_extensions_never_increase_the_shared_hard_cap(self):
        for index in range(12):
            self.service.ingest_document(self.session, f"NODE{index} unique evidence\n".encode(), filename=f"p{index}.md")
        self.models.child_plan = [("rag_search", {"query": f"NODE{i}"}) for i in range(12)]
        self.models.plan = [delegate("研究 A", "研究 B")]
        self.models.barrier = Barrier(2)
        record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertLessEqual(len(self.models.requests), 24)
        self.assertEqual(record.execution_budget["max_model_calls"], 24)
        self.assertEqual(record.execution_budget["max_tool_calls"], 28)
        self.assertTrue(any(r["budget_policy"]["grants"] for r in record.research_tasks))

    def test_overlapping_fragments_and_changed_web_snippets_do_not_fake_progress(self):
        progress = EvidenceProgress()
        def receipt(row, name="rag_search", truncated=False):
            return ToolExecution(name, "{}", json.dumps({"ok": True, "results": [row]}), "success", truncated=truncated)
        row = {"document_id": "d", "revision": 1, "content": "a" * 200,
               "start_char": 0, "end_char": 200, "citation": "[R1]"}
        self.assertGreater(progress.observe(receipt(row)), 0)
        self.assertEqual(progress.observe(receipt(dict(row, start_char=10, end_char=210))), 0)
        before = progress.snapshot()["unique_sources"]
        progress.observe(receipt(dict(row, document_id="hidden"), truncated=True))
        self.assertEqual(progress.snapshot()["unique_sources"], before)
        web = {"retrieval_method": "web_search", "url": "https://example.test/a", "content": "first", "citation": "[W1]"}
        self.assertGreater(progress.observe(receipt(web, "web_search")), 0)
        self.assertEqual(progress.observe(receipt(dict(web, content="changed snippet"), "web_search")), 0)

    def test_api_exposes_adaptive_events_and_durable_stop_reasons(self):
        from fastapi.testclient import TestClient
        from api.server import create_app
        self.models.plan = [delegate("LOOP")]
        with TestClient(create_app(service=self.service)) as client:
            params = {"user_id": "alice", "db_path": self.path}
            start = client.post("/api/sessions/conversation/chat", params=params, json={
                "prompt": "循环研究场景", "options": {"rag": True, "multi_agent": True, "auto_recall": False}})
            self.assertEqual(start.status_code, 202)
            sse = client.get(start.json()["stream_url"]).text
            self.assertIn("research_budget_updated", sse)
            self.assertIn("budget_phase_changed", sse)
            record = client.get("/api/sessions/conversation", params=params).json()["turns"][-1]
            self.assertEqual(record["research_tasks"][0]["budget_policy"]["stop_reason"], "no_progress")
            self.assertTrue(record["budget_policy"])
            self.assertFalse(record["unknown_citations"])

    def test_unreported_usage_is_exposed_as_incomplete_feedback(self):
        budget = ExecutionBudget()
        budget.acquire("model")
        controller = AdaptiveBudgetController(budget)
        view = controller.prepare(steps=1, tool_calls=0, max_steps=16, max_tool_calls=16, remaining_seconds=120)
        self.assertFalse(view["usage_complete"])
        self.assertIn('"usage_complete": false', controller.feedback())
        self.assertIsNone(budget.snapshot()["usage"])

    def test_identical_non_research_results_do_not_earn_more_allowances(self):
        progress = EvidenceProgress()
        receipt = ToolExecution("memory", '{"action":"search"}', '{"ok":true,"result":[]}', "success")
        self.assertEqual(progress.observe(receipt), 1)
        self.assertEqual(progress.observe(receipt), 0)
        self.assertEqual(progress.observe(receipt), 0)
        self.assertEqual(progress.snapshot()["successful_actions"], 1)
        self.assertEqual(progress.snapshot()["no_progress_attempts"], 2)
        malformed = ToolExecution("rag_search", "{}", '{"ok":true,"results":null}', "success")
        self.assertEqual(progress.observe(malformed), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
