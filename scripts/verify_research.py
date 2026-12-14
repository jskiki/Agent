"""Deterministic multi-Agent integration checks; no network or real model calls.

Run: python -X utf8 -m scripts.verify_research
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from agents.budget import BudgetExceeded, ExecutionBudget
from application.agent_service import AgentService, AgentWorkspace, RunOptions
from application.research import RESEARCH_SYSTEM_PROMPT
from infrastructure.storage.sqlite_store import SQLiteStore
from infrastructure.web_search import WebSearchHit, WebSearchReport
from llms import LLMResponse, TokenUsage, ToolCall
from llms.types import LLMStreamEvent
from rag import DocumentIndexer, RAGRepository


def text_response(content):
    return LLMResponse(uuid4().hex, "scripted", content, "stop", usage=TokenUsage(5, 5, 10))


def tool_response(name, arguments):
    return LLMResponse(uuid4().hex, "scripted", None, "tool_calls",
                       (ToolCall(uuid4().hex, name, json.dumps(arguments)),), TokenUsage(5, 5, 10))


def delegate(*questions, source="knowledge"):
    return ("delegate_research", {"tasks": [{"question": q, "source": source} for q in questions]})


class ScriptedModels:
    def __init__(self, plan=()):
        self.plan = list(plan)
        self.requests = []
        self.created = self.closed = 0
        self.lock = Lock()
        self.barrier = None
        self.entered, self.release = Event(), None
        self.pause_on = 1
        self.mutate = None
        self.answer_suffix = ""
        self.read_document_id = None
        self.child_plan = None

    def __call__(self):
        factory = self
        with self.lock:
            self.created += 1

        class Model:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, **options):
                child = messages[0]["content"].startswith(RESEARCH_SYSTEM_PROMPT)
                names = {t["function"]["name"] for t in options.get("tools", [])}
                with factory.lock:
                    factory.requests.append({"child": child, "messages": json.dumps(messages), "tools": names,
                                             "timeout": options.get("timeout"), "tool_choice": options.get("tool_choice")})
                self.calls += 1
                outputs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                if not child:
                    if self.calls <= len(factory.plan) and options.get("tool_choice") != "none":
                        name, arguments = factory.plan[self.calls - 1]
                        return tool_response(name, arguments)
                    pieces = []
                    for data in outputs:
                        pieces.extend(t["findings"] for t in data.get("tasks", []))
                        if "tasks" not in data:
                            pieces.extend(r["content"] + " " + r["citation"] for r in data.get("results", []))
                    return text_response("\n".join(pieces) or "已回答，资料不足之处需补充。")
                question = next(m["content"] for m in messages if m["role"] == "user").split("：\n", 1)[-1].split("\n需覆盖要点", 1)[0]
                if self.calls == 1:
                    if factory.barrier is not None:
                        factory.barrier.wait(timeout=3)
                if self.calls == factory.pause_on:
                    factory.entered.set()
                    if factory.release is not None:
                        if not factory.release.wait(timeout=3):
                            raise TimeoutError("test worker was not released")
                if question == "FAIL":
                    raise RuntimeError("private transport details must not reach receipts")
                if question == "FORBIDDEN" and self.calls == 1:
                    return tool_response("memory", {"action": "add", "content": "unwanted"})
                if factory.child_plan is not None and options.get("tool_choice") != "none" and self.calls <= len(factory.child_plan):
                    return tool_response(*factory.child_plan[self.calls - 1])
                if factory.child_plan is None and options.get("tool_choice") != "none" and (self.calls == 1 or question == "LOOP"):
                    if question == "READ":
                        return tool_response("document_read", {"document_id": factory.read_document_id})
                    return tool_response("rag_search" if "rag_search" in names else "web_search",
                                         {"query": "ALPHA" if question in ("LOOP", "FORGED", "MUTATE") else question})
                if question == "MUTATE" and factory.mutate is not None:
                    factory.mutate()
                hits = [r for data in outputs for r in data.get("results", [])]
                if not hits:
                    return text_response("未找到可核实的依据。")
                return text_response("\n".join(r["content"] + " " + r["citation"] for r in hits)
                                     + (" 伪造论断 [R999]" if question == "FORGED" else "") + factory.answer_suffix)

            def stream(self, messages, **options):
                response = self.complete(messages, **options)
                for index, call in enumerate(response.tool_calls):
                    yield LLMStreamEvent("tool_call", tool_index=index, tool_id=call.id,
                                         tool_name=call.name, arguments=call.arguments)
                if response.content:
                    yield LLMStreamEvent("text", text=response.content)
                yield LLMStreamEvent("finish", finish_reason=response.finish_reason)
                yield LLMStreamEvent("usage", usage=response.usage)

            def close(self):
                with factory.lock:
                    factory.closed += 1

        return Model()


class FakeWeb:
    def search(self, query, **options):
        return WebSearchReport(query, "offline", (
            WebSearchHit(query, "https://example.test/" + query, query + " public evidence", "example.test"),))

    def close(self):
        pass


class ResearchAcceptance(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="research-acceptance-")
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "workspace.db")
        self.models = ScriptedModels()
        self.service = AgentService(llm_factory=self.models, web_search_factory=FakeWeb)
        self.session = AgentWorkspace().activate("alice", "conversation", self.path)
        for name in ("BASELINE", "ALPHA", "BETA"):
            self.service.ingest_document(self.session, f"{name} verified value\n".encode(), filename=name + ".md")
        other = AgentWorkspace().activate("bob", "other", self.path)
        self.service.ingest_document(other, b"ALPHA CROSS_USER_SECRET\n", filename="private.md")

    def chat(self, **options):
        return self.service.chat(self.session, "研究并比较资料", RunOptions(
            auto_recall=False, rag=True, multi_agent=True, **options), turn_id=uuid4().hex)

    def test_parallel_workers_and_global_document_citations(self):
        self.models.plan = [("rag_search", {"query": "BASELINE"}), delegate("ALPHA", "BETA"),
                            ("rag_search", {"query": "ALPHA"})]
        self.models.barrier = Barrier(2)
        record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertEqual([r["status"] for r in record.research_tasks], ["completed", "completed"])
        self.assertEqual(len(record.sources), 3)
        self.assertEqual(len({s["citation"] for s in record.sources}), 3)
        self.assertFalse(record.unknown_citations)
        self.assertNotIn("CROSS_USER_SECRET", json.dumps(asdict(record)))
        self.assertEqual(record.usage["total_tokens"], len(self.models.requests) * 10)
        self.assertEqual(record.execution_budget["model_calls"], len(self.models.requests))
        self.assertEqual(self.models.created, self.models.closed)
        for source in record.sources:
            self.assertTrue(self.service._research_source_current(self.session, source))

    def test_mixed_sources_and_web_label_collision(self):
        self.models.plan = [("web_search", {"query": "BASELINE"}),
                            ("delegate_research", {"tasks": [
                                {"question": "ALPHA", "source": "knowledge"},
                                {"question": "BETA", "source": "web"}]}),
                            ("web_search", {"query": "BETA"})]
        record = self.chat(web_search=True)
        self.assertEqual(record.state, "completed")
        self.assertEqual({r["citation"] for r in record.sources}, {"[R1]", "[W1]", "[W2]"})
        self.assertFalse(record.unknown_citations)

    def test_partial_failure_preserves_successful_evidence(self):
        self.models.plan = [delegate("ALPHA", "FAIL")]
        record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertEqual([r["status"] for r in record.research_tasks], ["completed", "failed"])
        payload = json.loads(record.observations[0]["output"])
        self.assertEqual(payload["status"], "partial")
        self.assertTrue(payload["tasks"][1]["gaps"])
        self.assertEqual(len(record.sources), 1)
        self.assertNotIn("private transport details", json.dumps(asdict(record)))

    def test_subagents_have_no_parent_history_or_write_capabilities(self):
        self.service.chat(self.session, "PRIVATE_PARENT_HISTORY", RunOptions(auto_recall=False))
        self.models.plan = [delegate("ALPHA", "FORBIDDEN")]
        record = self.chat()
        requests = [r for r in self.models.requests if r["child"]]
        self.assertTrue(requests)
        for request in requests:
            self.assertNotIn("PRIVATE_PARENT_HISTORY", request["messages"])
            self.assertFalse(request["tools"] & {"memory", "shell_execute", "report_write", "delegate_research"})
        forbidden = record.research_tasks[1]["observations"][0]
        self.assertEqual(forbidden["error_type"], "UnknownTool")
        self.assertFalse(self.service.inspect(self.session)["memories"]["semantic"])

    def test_disabled_source_rejected_before_worker_creation(self):
        self.models.plan = [delegate("BETA", source="web")]
        record = self.chat()
        self.assertFalse(record.research_tasks)
        self.assertEqual(record.observations[0]["error_type"], "InvalidToolArguments")
        self.assertEqual(self.models.created, 1)

    def test_simple_chat_and_explicit_opt_out_do_not_create_workers(self):
        record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertFalse(record.research_tasks)
        self.assertEqual(self.models.created, 1)
        self.assertIn("delegate_research", self.models.requests[-1]["tools"])
        self.service.chat(self.session, "简单问答", RunOptions(rag=True, multi_agent=False))
        self.assertNotIn("delegate_research", self.models.requests[-1]["tools"])
        self.service.chat(self.session, "无数据源", RunOptions(multi_agent=True))
        self.assertNotIn("delegate_research", self.models.requests[-1]["tools"])

    def test_two_batch_limit(self):
        self.models.plan = [delegate("ALPHA"), delegate("BETA"), delegate("ALPHA")]
        record = self.chat()
        self.assertEqual(len(record.research_tasks), 2)
        self.assertEqual(json.loads(record.observations[-1]["output"])["error"], "delegation_limit")

    def test_unknown_child_citations_are_not_exported_as_evidence(self):
        self.models.plan = [delegate("FORGED")]
        record = self.chat()
        self.assertIn("[R999]", record.research_tasks[0]["unknown_citations"])
        self.assertNotIn("[R999]", record.answer)
        self.assertFalse(record.unknown_citations)
        self.assertIn("[未核实引用]", record.answer)

    def test_returned_document_excerpt_is_not_silently_clipped(self):
        content = "ALPHA " + "原始证据" * 300 + "\n"
        doc = self.service.ingest_document(self.session, content.encode(), filename="long.md")
        self.models.read_document_id = doc["document_id"]
        self.models.plan = [delegate("READ")]
        record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertEqual(record.sources[0]["content"], content)
        self.assertEqual(record.sources[0]["end_char"] - record.sources[0]["start_char"], len(content))

    def test_feedback_remains_intact_when_json_escaping_expands_summaries(self):
        self.models.plan = [delegate("ALPHA", "BETA")]
        self.models.answer_suffix = "\x00" * 3000
        record = self.chat()
        self.assertEqual(record.state, "completed")
        receipt = record.observations[0]
        self.assertFalse(receipt["truncated"])
        self.assertLessEqual(len(receipt["output"]), 10_000)
        self.assertEqual(len(json.loads(receipt["output"])["tasks"]), 2)

    def test_changed_source_is_removed_before_parent_synthesis(self):
        def mutate():
            with SQLiteStore(self.path) as sql:
                DocumentIndexer(RAGRepository(sql), user_id="alice").ingest_bytes(
                    b"ALPHA changed value\n", filename="ALPHA.md", source="upload:ALPHA.md")
        self.models.mutate = mutate
        self.models.plan = [delegate("MUTATE")]
        record = self.chat()
        self.assertFalse(record.sources)
        self.assertIn("[未核实引用]", record.answer)
        self.assertTrue(json.loads(record.observations[0]["output"])["tasks"][0]["gaps"])

    def test_shared_budget_stops_looping_worker_and_reserves_parent_calls(self):
        self.models.plan = [delegate("LOOP")]
        with patch("application.agent_service.ExecutionBudget",
                   side_effect=lambda **kw: ExecutionBudget(max_model_calls=5, max_tool_calls=12, **kw)):
            record = self.chat()
        self.assertEqual(record.state, "completed")
        self.assertEqual(record.research_tasks[0]["budget_policy"]["phase"], "finalize")
        self.assertEqual(record.research_tasks[0]["budget_policy"]["stop_reason"], "model_reserve")
        self.assertLessEqual(len(self.models.requests), 5)

    def test_shared_cancellation_preserves_child_receipts(self):
        self.models.plan = [delegate("ALPHA")]
        self.models.release = Event()
        self.models.pause_on = 2
        cancel, records = Event(), []
        worker = Thread(target=lambda: records.append(self.service.chat(
            self.session, "取消研究", RunOptions(rag=True, multi_agent=True), cancellation=cancel)))
        worker.start()
        try:
            self.assertTrue(self.models.entered.wait(timeout=3))
            cancel.set()
        finally:
            self.models.release.set()
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(records[0].state, "cancelled")
        self.assertEqual(records[0].research_tasks[0]["status"], "cancelled")
        self.assertEqual(len(records[0].research_tasks[0]["observations"]), 1)
        self.assertEqual(self.models.created, self.models.closed)

    def test_child_checkpoint_failure_stops_the_parent(self):
        from application.conversation import TurnJournal
        original = TurnJournal.capture_research
        def checkpoint(journal, records):
            if any(r["observations"] for r in records):
                raise OSError("simulated archive failure")
            return original(journal, records)
        self.models.plan = [delegate("ALPHA")]
        with patch.object(TurnJournal, "capture_research", checkpoint):
            record = self.chat()
        self.assertEqual(record.state, "failed")
        self.assertTrue(record.execution_budget["stopped"])
        self.assertEqual(record.research_tasks[0]["status"], "interrupted")
        self.assertIsNone(record.answer)
        self.assertEqual(self.models.created, self.models.closed)

    def test_replay_and_restart_retain_children_without_rerun(self):
        self.models.plan = [delegate("ALPHA", "BETA")]
        record = self.chat()
        count = len(self.models.requests)
        restored = AgentWorkspace().activate("alice", "conversation", self.path)
        replay = self.service.chat(restored, record.prompt, record.options, turn_id=record.turn_id)
        self.assertEqual(replay.research_tasks, record.research_tasks)
        self.assertEqual(replay.sources, record.sources)
        self.assertEqual(count, len(self.models.requests))

    def test_api_stream_archive_and_parent_only_text(self):
        from fastapi.testclient import TestClient
        from api.server import create_app
        self.models.plan = [delegate("ALPHA", "BETA")]
        with TestClient(create_app(service=self.service)) as client:
            params = {"user_id": "alice", "db_path": self.path}
            response = client.post("/api/sessions/conversation/chat", params=params, json={
                "prompt": "比较资料", "turn_id": "api-research", "options": {
                    "rag": True, "multi_agent": True, "auto_recall": False, "stream": True}})
            self.assertEqual(response.status_code, 202)
            sse = client.get(response.json()["stream_url"]).text
            self.assertIn("research_task_started", sse)
            self.assertIn("research_task_completed", sse)
            self.assertEqual(sse.count("event: text_delta"), 1)
            turns = client.get("/api/sessions/conversation", params=params).json()["turns"]
            self.assertEqual(len(turns[-1]["research_tasks"]), 2)
            self.assertEqual(turns[-1]["execution_budget"]["model_calls"], 6)
            self.assertTrue(all(t["observations"] for t in turns[-1]["research_tasks"]))

    def test_cli_delegation_uses_the_durable_service(self):
        from scripts.chat_with_memory import chat_with_delegation
        args = SimpleNamespace(db_path=self.path, user_id="alice", report_dir=None,
            shell_backend=None, shell_executable=None, shell_root=None,
            vectors=False, graph=False, rag=True, rag_mode="lexical", web_search=False,
            shell=False, no_auto_recall=True, auto_write=False)
        self.models.plan = [delegate("ALPHA")]
        with patch("application.agent_service.AgentService", return_value=self.service), \
                patch("builtins.input", side_effect=["研究资料", "exit"]), patch("builtins.print"):
            chat_with_delegation(args, "cli-session")
        restored = AgentWorkspace().activate("alice", "cli-session", self.path)
        self.assertEqual(restored.turns[0].research_tasks[0]["status"], "completed")

    def test_read_only_vector_adapter_does_not_initialize_or_register(self):
        from unittest.mock import Mock
        from rag.vector_index import RAGVectorIndex
        repo, remote, embedding = Mock(), Mock(), Mock()
        remote.config = SimpleNamespace(dimensions=2, url="http://index.test", collection="docs")
        embedding.dimensions, embedding.model_key = 2, "offline"
        RAGVectorIndex(repo, embedding, remote, user_id="alice", initialize=False)
        remote.ensure_collection.assert_not_called()
        repo.register_vector_target.assert_not_called()

    def test_budget_atomicity_deadline_and_reported_tokens(self):
        budget = ExecutionBudget(max_model_calls=5)
        def acquire(_):
            try:
                budget.acquire("model")
                return True
            except BudgetExceeded:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(acquire, range(20))), 5)
        self.assertFalse(budget.snapshot()["usage_complete"])
        budget.add_usage(TokenUsage(30_000, 10_000, 40_000))
        with self.assertRaises(BudgetExceeded) as caught:
            budget.check()
        self.assertEqual(caught.exception.status, "context_limit")
        expired = ExecutionBudget()
        expired.deadline = 0
        with self.assertRaises(BudgetExceeded) as caught:
            expired.check()
        self.assertEqual(caught.exception.status, "timed_out")


if __name__ == "__main__":
    unittest.main(verbosity=2)
