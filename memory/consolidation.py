"""保守的自动整理：原文证据、人工检查候选、原子保存及按轮次幂等。"""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from memory.base import MemoryItem, MemoryForgottenError
from memory.candidate_repository import CandidateRepository, CandidateRecord, candidate_id, candidate_memory_id
from memory.synchronization import sync_after_write
from memory.extractor import (
    CandidateBatch, ExtractionError, MemoryExtractor, MemoryTurn, SemanticCandidate,
)
from memory.facts import FactConflictError, normalize_fact_text


class ConsolidationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    turn_id: str
    state: Literal["disabled", "not_configured", "skipped", "completed", "failed"]
    replayed: bool = False
    candidates: list[CandidateRecord] = Field(default_factory=list)
    error_type: str | None = None
    sync: dict[str, dict[str, int | str]] = Field(default_factory=dict)


def memory_opt_out(text):
    text = normalize_fact_text(text)
    return any(marker in text for marker in ("不要记", "别记", "不要保存", "不保存", "忘记", "删除记忆",
                                             "do not remember", "don't remember", "forget"))


def explicit_statement(user_text: str, quote: str) -> tuple[bool, str | None]:
    """中文简短声明的保守规则；复杂叙述、引用、假设和问句留待检查。"""
    if any(marker in user_text for marker in ('"', "'", "`", "“", "”", "‘", "’", "假设", "如果", "例如",
                                            "他说", "她说", "引用", "假装", "?", "？")):
        return False, None
    text = re.sub(r"^请(?:长期)?记住[：:\s]*", "", user_text.strip())
    clauses = [normalize_fact_text(part.strip()) for part in re.split(r"[。；;！!\n]", text) if part.strip()]
    statement = normalize_fact_text(quote).rstrip("。；;！!")
    if statement not in clauses:
        return False, None
    if re.fullmatch(r"我(?:更|通常)?(?:喜欢|偏好|习惯).+", statement):
        if any(word in statement for word in ("中文", "英文", "英语", "汉语", "日语", "法语", "德语")):
            return True, "user.preference.language"
        if any(word in statement for word in ("原理", "代码", "解释", "回答", "简短", "简洁", "详细", "示例", "步骤")):
            return True, "user.preference.answer_style"
        return True, None
    if re.fullmatch(r"(?:我叫|我的名字是).+", statement):
        return True, "user.profile.name"
    if re.fullmatch(r"我(?:正在|在)学习.+", statement):
        return True, "user.learning.topic"
    if re.fullmatch(r"(?:本项目|这个项目)使用.+", statement):
        return True, None
    return False, None


class MemoryConsolidator:
    def __init__(self, manager):
        self.manager = manager
        self.services = {name: service for name, service in (
            ("semantic", manager.semantic_memory), ("episodic", manager.episodic_memory)) if service is not None}
        self.ledger = CandidateRepository(next(iter(self.services.values())).repository) if self.services else None

    def _decision(self, turn, candidate, identity):
        metadata = {"origin": "auto_consolidation", "turn_id": turn.turn_id, "candidate_id": identity,
                    "evidence_quote": candidate.evidence_quote}
        if isinstance(candidate, SemanticCandidate):
            if candidate.evidence_type != "user_explicit":
                return None, "inferred_fact"
            if normalize_fact_text(candidate.content) != normalize_fact_text(candidate.evidence_quote):
                return None, "non_verbatim_fact"
            if candidate.evidence_quote not in turn.user_text:
                return None, "missing_user_evidence"
            eligible, key = explicit_statement(turn.user_text, candidate.evidence_quote)
            if not eligible:
                return None, "unsupported_user_statement"
            if candidate.fact_key is not None and normalize_fact_text(candidate.fact_key) != key:
                return None, "unverified_fact_key"
            metadata["evidence_type"] = "user_explicit"
            if key is not None:
                metadata["fact_key"] = key
            content = candidate.evidence_quote
            source = f"conversation:{turn.session_id}:{turn.turn_id}:user"
        else:
            if candidate.observation_index >= len(turn.observations):
                return None, "missing_tool_evidence"
            observation = turn.observations[candidate.observation_index]
            if observation.tool_name == "memory":
                return None, "memory_tool_not_event_evidence"
            if candidate.evidence_quote != observation.output.strip():
                return None, "non_verbatim_tool_evidence"
            if candidate.tool_outcome not in ("unknown", observation.outcome):
                return None, "unsupported_tool_outcome"
            # 概括只留在候选，实际长期事件使用可核对的原始工具结果。
            content = (f"任务请求：{turn.user_text}\n工具：{observation.tool_name}\n"
                       f"工具返回：{observation.output}\n工具调用状态：{observation.outcome}\n"
                       f"本轮结束方式：{turn.completion}；整体任务完成情况未验证。")
            source = f"conversation:{turn.session_id}:{turn.turn_id}:tool:{candidate.observation_index}"
            metadata.update(tool_name=observation.tool_name, tool_outcome=observation.outcome,
                            task_outcome="unknown", completion=turn.completion)
        return MemoryItem(id=candidate_memory_id(identity),
                          user_id=turn.user_id, session_id=turn.session_id, memory_type=candidate.kind,
                          content=content, source=source, importance=candidate.importance, metadata=metadata), None

    def process(self, turn: MemoryTurn, extractor: MemoryExtractor | None) -> ConsolidationReport:
        report = ConsolidationReport(turn_id=turn.turn_id, state="disabled")
        if not self.manager.config.auto_consolidation_enabled:
            return report
        if self.ledger is None or extractor is None:
            return report.model_copy(update={"state": "not_configured"})
        if memory_opt_out(turn.user_text):
            return report.model_copy(update={"state": "skipped", "error_type": "memory_opt_out"})
        started = False
        sync, affected = {}, set()
        try:
            if any(service.repository.store is not self.ledger.repository.store for service in self.services.values()):
                raise ValueError("自动整理需要长期服务共享同一 SQLiteStore")
            previous = self.ledger.begin(turn)
            started = True
            if previous["state"] == "forgotten":
                return ConsolidationReport(turn_id=turn.turn_id, state="skipped", replayed=True, error_type="turn_forgotten")
            rows = self.ledger.records(user_id=turn.user_id, session_id=turn.session_id, turn_id=turn.turn_id)
            if previous["state"] == "completed":
                return ConsolidationReport(turn_id=turn.turn_id, state="completed", replayed=True, candidates=rows)
            if not rows:
                batch = extractor.extract(turn)
                batch = CandidateBatch.model_validate(batch.model_dump() if isinstance(batch, CandidateBatch) else batch)
                if len(batch.candidates) > self.manager.config.extraction_max_candidates:
                    raise ExtractionError("too_many_candidates")
                self.ledger.save(turn, [(candidate_id(turn, candidate), candidate) for candidate in batch.candidates])
                rows = self.ledger.records(user_id=turn.user_id, session_id=turn.session_id, turn_id=turn.turn_id)
            failed = False
            for row in rows:
                if row["state"] not in ("pending", "failed"):
                    continue
                candidate = CandidateRecord.model_validate(row).candidate
                identity = row["candidate_id"]
                service = self.services.get(candidate.kind)
                if service is None:
                    self.ledger.decide(turn, identity, state="not_configured", reason="memory_type_not_configured")
                    continue
                item, reason = self._decision(turn, candidate, identity)
                if item is None:
                    self.ledger.decide(turn, identity, state="needs_review", reason=reason)
                    continue
                if self.manager.config.consolidation_review_required:
                    self.ledger.decide(turn, identity, state="needs_review", reason="human_confirmation_required")
                    continue
                try:
                    stored_state, _ = self.ledger.decide(turn, identity, state="stored", item=item, target=service.repository)
                except FactConflictError:
                    self.ledger.decide(turn, identity, state="needs_review", reason="fact_conflict")
                except MemoryForgottenError:
                    self.ledger.decide(turn, identity, state="needs_review", reason="memory_forgotten")
                except Exception as exc:
                    failed = True
                    self.ledger.decide(turn, identity, state="failed", reason=type(exc).__name__)
                else:
                    if stored_state in ("stored", "deduplicated"):
                        affected.add(candidate.kind)
            # 正文与台账已提交，再独立重试索引；索引失败保留既有待处理任务。
            for name in affected:
                service = self.services[name]
                for kind, index, attribute in (("vector", service.vector_index, "last_sync_report"),
                    ("graph", getattr(service, "graph_index", None), "last_graph_sync_report")):
                    if index is None:
                        continue
                    try:
                        counts = sync_after_write(index, user_id=turn.user_id)
                        setattr(service, attribute, counts)
                        sync[f"{name}.{kind}"] = counts
                    except Exception as exc:
                        sync[f"{name}.{kind}"] = {"error_type": type(exc).__name__}
            state = "failed" if failed else "completed"
            self.ledger.finish(turn, state=state, error_type="candidate_write_failed" if failed else None)
            rows = self.ledger.records(user_id=turn.user_id, session_id=turn.session_id, turn_id=turn.turn_id)
            return ConsolidationReport(turn_id=turn.turn_id, state=state, candidates=rows, sync=sync,
                                       error_type="candidate_write_failed" if failed else None)
        except MemoryForgottenError:
            return ConsolidationReport(turn_id=turn.turn_id, state="skipped", error_type="turn_forgotten")
        except Exception as exc:
            code = (str(exc) if isinstance(exc, ExtractionError) and str(exc) in
                    ("input_too_large", "model_call_failed", "invalid_response", "too_many_candidates")
                    else type(exc).__name__)
            rows = []
            if started:
                try:
                    self.ledger.finish(turn, state="failed", error_type=code)
                    rows = [CandidateRecord.model_validate(row) for row in
                            self.ledger.records(user_id=turn.user_id, session_id=turn.session_id, turn_id=turn.turn_id)]
                except Exception:
                    rows = []
            return ConsolidationReport(turn_id=turn.turn_id, state="failed", error_type=code, candidates=rows, sync=sync)
