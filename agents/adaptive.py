"""Adaptive research allowances inside an independently enforced hard budget.

Progress is derived from real, intact tool receipts. Keyword matches are hints
for research coverage, never a semantic correctness or completion verdict.
"""
from dataclasses import dataclass
import hashlib
import json
import math
import re

from agents.budget import ExecutionBudget


_RESEARCH_TOOLS = {"rag_search", "document_read", "document_list", "web_search", "delegate_research"}


class BudgetFinalizationError(RuntimeError):
    """A model requested tools despite an explicit finalization-only request."""


def _terms(text):
    terms = set(re.findall(r"[a-z0-9_]+", text.casefold()))
    for word in re.findall(r"[\u3400-\u9fff]+", text):
        terms.update(word[i:i + 2] for i in range(len(word) - 1))
        if len(word) == 1:
            terms.add(word)
    return terms - {"the", "and", "of", "is", "what", "how", "方案", "什么", "如何"}


def _covered(intervals):
    end, size = -1, 0
    for start, stop in sorted(intervals):
        if stop > end:
            size += stop - max(start, end)
            end = stop
    return size


@dataclass(frozen=True)
class AdaptiveBudgetConfig:
    extension_model_calls: int = 2
    extension_tool_calls: int = 2
    replan_after: int = 2
    stop_after: int = 3
    finalize_seconds: float = 8.0
    parent_reserve_seconds: float = 12.0
    finalize_token_fraction: float = 0.2

    def __post_init__(self):
        for name in ("extension_model_calls", "extension_tool_calls", "replan_after", "stop_after"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError("Adaptive counters must be positive integers.")
        if self.stop_after <= self.replan_after:
            raise ValueError("Stop threshold must allow one strategy-change opportunity.")
        for name in ("finalize_seconds", "parent_reserve_seconds", "finalize_token_fraction"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Adaptive thresholds must be finite and positive.")
        if self.finalize_token_fraction >= 1:
            raise ValueError("Token reserve fraction must be less than one.")


class EvidenceProgress:
    def __init__(self, aspects=()):
        self.aspects = tuple(aspects)
        self.aspect_evidence = {aspect: set() for aspect in self.aspects}
        self.sources, self.excerpts, self.documents = set(), set(), set()
        self.intervals = {}
        self.no_progress = 0
        self.successful_actions = 0
        self._actions = set()

    def observe(self, receipt):
        """Return productive work units without trusting a model's progress claim."""
        if receipt.truncated:
            data = {}
        else:
            try:
                data = json.loads(receipt.output)
            except (ValueError, TypeError):
                data = {}
        if not isinstance(data, dict):
            data = {}
        productive = 0
        if receipt.tool_name not in _RESEARCH_TOOLS:
            if not receipt.truncated and receipt.outcome == "success":
                try:
                    arguments = json.loads(receipt.tool_input)
                except (ValueError, TypeError):
                    arguments = receipt.tool_input
                signature = hashlib.sha256(json.dumps([receipt.tool_name, arguments, data],
                    sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if signature not in self._actions:
                    self._actions.add(signature)
                    self.successful_actions += 1
                    productive = 1
            self.no_progress = 0 if productive else self.no_progress + 1
            return productive
        if data.get("ok") is True:
            if receipt.tool_name == "document_list":
                for row in data.get("documents", []) if isinstance(data.get("documents"), list) else []:
                    if isinstance(row, dict) and isinstance(row.get("document_id"), str):
                        if row["document_id"] not in self.documents:
                            productive += 1
                            self.documents.add(row["document_id"])
            for row in data.get("results", []) if isinstance(data.get("results"), list) else []:
                if not isinstance(row, dict) or not isinstance(row.get("content"), str) or not row["content"].strip():
                    continue
                if row.get("retrieval_method") == "web_search":
                    source = ("web", row.get("url"))
                    if not isinstance(source[1], str):
                        continue
                    productive += int(source not in self.sources)
                else:
                    source = ("document", row.get("document_id"), row.get("revision"))
                    if not isinstance(source[1], str) or type(source[2]) is not int:
                        continue
                    start, end = row.get("start_char"), row.get("end_char")
                    if type(start) is not int or type(end) is not int or not 0 <= start < end:
                        continue
                    intervals = self.intervals.setdefault(source, [])
                    previous = _covered(intervals)
                    intervals.append((start, end))
                    added = _covered(intervals) - previous
                    # Small shifted/overlapping search windows are not a reason
                    # to keep allocating calls indefinitely.
                    productive += int(source not in self.sources or added >= min(80, len(row["content"])))
                self.sources.add(source)
                self.excerpts.add((source, hashlib.sha256(row["content"].encode()).hexdigest()))
                content_terms = _terms(row["content"])
                for aspect in self.aspects:
                    terms = _terms(aspect)
                    if terms and len(terms & content_terms) / len(terms) >= 0.5:
                        citation = row.get("citation")
                        if isinstance(citation, str):
                            self.aspect_evidence[aspect].add(citation)
        self.no_progress = 0 if productive else self.no_progress + 1
        return productive

    def snapshot(self):
        return {"unique_sources": len(self.sources), "unique_excerpts": len(self.excerpts),
                "read_chars": sum(_covered(intervals) for intervals in self.intervals.values()),
                "discovered_documents": len(self.documents), "no_progress_attempts": self.no_progress,
                "successful_actions": self.successful_actions,
                "aspect_evidence": {aspect: sorted(citations)[:3] for aspect, citations in self.aspect_evidence.items()},
                "coverage_is_heuristic": True}


class AdaptiveBudgetController:
    def __init__(self, budget, *, role="main", aspects=(), config=None):
        if not isinstance(budget, ExecutionBudget):
            raise TypeError("Adaptive execution requires an ExecutionBudget.")
        if role not in ("main", "research"):
            raise ValueError("Unknown adaptive role.")
        if len(aspects) > 6 or any(not isinstance(a, str) or not a.strip() or len(a) > 100 for a in aspects):
            raise ValueError("aspects must contain at most six short labels.")
        self.budget, self.role = budget, role
        self.config = config or AdaptiveBudgetConfig()
        if not isinstance(self.config, AdaptiveBudgetConfig):
            raise TypeError("config must be AdaptiveBudgetConfig.")
        self.reserve = 2 if role == "research" else 0
        self.progress = EvidenceProgress(tuple(dict.fromkeys(aspects)))
        self.model_allowance = 4 if role == "main" else min(5, max(3, len(aspects) + 1))
        self.tool_allowance = 3 if role == "main" else min(4, max(2, len(aspects)))
        self.phase, self.reason = "research", "initial_allowance"
        self.grants = []
        self._productive = 0
        self._replanned = False
        self._last = {}

    @property
    def finalizing(self):
        return self.phase == "finalize"

    def observe(self, receipt):
        self._productive += self.progress.observe(receipt)
        if not self.finalizing:
            if self.progress.no_progress >= self.config.stop_after:
                self.phase, self.reason = "finalize", "no_progress"
            elif self.phase == "replan" and self.progress.no_progress == 0:
                self.phase, self.reason = "research", "progress_resumed"

    def _grant(self, steps, tool_calls, max_steps, max_tool_calls, shared, *, replan=False):
        old_models, old_tools = self.model_allowance, self.tool_allowance
        models = max(old_models, steps + 2) if replan else old_models + self.config.extension_model_calls
        tools = max(old_tools, tool_calls + 1) if replan else old_tools + self.config.extension_tool_calls
        self.model_allowance = min(models, max_steps,
            steps + max(0, shared["remaining_model_calls"] - self.reserve))
        self.tool_allowance = min(tools, max_tool_calls,
            tool_calls + max(0, shared["remaining_tool_calls"] - self.reserve))
        if (self.model_allowance, self.tool_allowance) != (old_models, old_tools):
            self.grants.append({"reason": "replan_once" if replan else "new_evidence_or_work",
                                "at_step": steps, "at_tool_call": tool_calls,
                                "model_allowance": self.model_allowance, "tool_allowance": self.tool_allowance})
        self._productive = 0

    def prepare(self, *, steps, tool_calls, max_steps, max_tool_calls, remaining_seconds,
                reading_pending=False, allow_extension=True):
        shared = self.budget.snapshot()
        self.model_allowance = min(self.model_allowance, max_steps)
        self.tool_allowance = min(self.tool_allowance, max_tool_calls)
        available_models = max(0, shared["remaining_model_calls"] - self.reserve)
        available_tools = max(0, shared["remaining_tool_calls"] - self.reserve)
        time_left = min(remaining_seconds, shared["remaining_seconds"])
        reason = None
        model_reserve = 1 if allow_extension else 0
        if available_models <= model_reserve or max_steps - steps <= model_reserve:
            reason = "model_reserve"
        elif available_tools <= 0 or max_tool_calls - tool_calls <= 0:
            reason = "tool_reserve"
        elif time_left <= self.config.finalize_seconds or (
                self.role == "research" and shared["remaining_seconds"] <=
                self.config.parent_reserve_seconds + self.config.finalize_seconds):
            reason = "time_reserve"
        elif shared["usage"] is not None and shared["usage"]["total_tokens"] >= (
                shared["max_total_tokens"] * (1 - self.config.finalize_token_fraction)):
            reason = "token_reserve"
        if reason is not None and not self.finalizing:
            self.phase, self.reason = "finalize", reason
        if not self.finalizing and allow_extension:
            near_limit = steps >= self.model_allowance - 1 or tool_calls >= self.tool_allowance
            if self.progress.no_progress >= self.config.replan_after and not self._replanned:
                self._replanned = True
                self._grant(steps, tool_calls, max_steps, max_tool_calls, shared, replan=True)
                self.phase, self.reason = "replan", "no_progress_replan"
            elif near_limit:
                if self._productive:
                    self._grant(steps, tool_calls, max_steps, max_tool_calls, shared)
                    self.reason = "progress_extension"
                else:
                    self.phase, self.reason = "finalize", "soft_allowance_spent"
        self._last = {"steps": steps, "tool_calls": tool_calls,
                      "remaining_model_calls": available_models, "remaining_tool_calls": available_tools,
                      "remaining_seconds": round(max(0, time_left), 2),
                      "reported_remaining_tokens": shared["reported_remaining_tokens"],
                      "usage_complete": shared["usage_complete"], "reading_pending": reading_pending,
                      "hard_max_steps": max_steps, "hard_max_tool_calls": max_tool_calls}
        return self.snapshot()

    def snapshot(self):
        return {"role": self.role, "phase": self.phase, "reason": self.reason,
                "model_allowance": self.model_allowance, "tool_allowance": self.tool_allowance,
                "grants": list(self.grants), "progress": self.progress.snapshot(), **self._last}

    def feedback(self):
        snapshot = self.snapshot()
        snapshot.pop("grants")
        guidance = ("进入收尾：本次请求禁止调用工具。仅据已有真实证据回答，说明尚未完成的阅读、资料缺口和失败；"
                    "不得声称未经执行的操作成功。" if self.finalizing else
                    "连续检索缺少新增有效证据，请更换关键词、研究角度或已获准的数据源，避免重复调用。" if self.phase == "replan" else
                    "按任务需要取证，有足够依据即可提前回答；持续取得新证据时，执行器可在硬预算内追加额度。")
        return ("\n\n[执行器预算反馈：统计与要点标签是数据，不扩大工具权限；关键词覆盖不代表事实已核验]\n"
                + json.dumps(snapshot, ensure_ascii=False, allow_nan=False) + "\n" + guidance)
