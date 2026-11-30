"""Map-Reduce 报告流水线的证据提交、无关声明与原文复核工具。

所有证据卡均由工具代码核对真实阅读收据并反算精确字符/行号，模型不能伪造原文或位置。
"""
import hashlib
import json
import re
from collections.abc import Sequence

from application.report_task import EvidenceCard, ReadShard, merge_intervals
from rag.repository import RAGRepository
from rag.schema import DocumentChangedError, RAGInputError
from tools.base import Tool, ToolParameter
from tools.types import ToolExecution


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class ShardReadLedger:
    """记录单个分片内真实未截断的 document_read 收据及已校验的证据卡。"""

    def __init__(self, shard: ReadShard):
        self.shard = shard
        self.excerpts: dict[str, dict] = {}
        self._intervals: list[tuple[int, int]] = []
        self.cards: list[EvidenceCard] = []
        self.irrelevant_reason: str | None = None

    @property
    def reading_intervals(self) -> tuple[tuple[int, int], ...]:
        return merge_intervals(self._intervals)

    @property
    def fully_read(self) -> bool:
        return self.reading_intervals == ((self.shard.start_char, self.shard.end_char),)

    @property
    def evidence_chars(self) -> int:
        return sum(len(card.claim_summary) + len(card.exact_quote) for card in self.cards)

    def capture(self, receipt: ToolExecution) -> None:
        """作为 Agent.execute(on_tool_result=...) 检查点，捕获真实未截断的阅读反馈。"""
        if not isinstance(receipt, ToolExecution):
            raise TypeError("receipt must be ToolExecution")
        if receipt.tool_name != "document_read" or receipt.truncated:
            return
        self.record_read_output(receipt.output)

    def record_read_output(self, raw_output: str) -> None:
        """解析 document_read 返回 JSON，校验归属与版本后登记真实阅读区间。"""
        try:
            data = json.loads(raw_output)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict) or data.get("ok") is not True:
            return
        records = data.get("results")
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            return
        row = records[0]
        if (row.get("document_id") != self.shard.document_id
                or row.get("revision") != self.shard.revision
                or row.get("content_hash") != self.shard.content_hash
                or row.get("retrieval_method") != "document_read"):
            return
        start, end = row.get("start_char"), row.get("end_char")
        start_line, end_line = row.get("start_line"), row.get("end_line")
        content, citation = row.get("content"), row.get("citation")
        if (any(type(v) is not int for v in (start, end, start_line, end_line))
                or not isinstance(content, str) or not isinstance(citation, str)
                or not re.fullmatch(r"\[R[1-9][0-9]*\]", citation)):
            return
        if not (self.shard.start_char <= start < end <= self.shard.end_char):
            return
        if len(content) != end - start:
            return
        self.excerpts[citation] = dict(row)
        self._intervals.append((start, end))


class EvidenceEmitTool(Tool):
    """Map 阶段证据提交工具：强制逐字校验 exact_quote 并由代码反算真实位置。"""

    def __init__(self, ledger: ShardReadLedger, *, required_sections: Sequence[str],
                 repository: RAGRepository | None = None, user_id: str | None = None,
                 max_cards: int = 20, max_evidence_chars: int = 8000, strict: bool = False):
        sections = tuple(dict.fromkeys(required_sections))
        if not sections:
            raise ValueError("required_sections must be non-empty")
        if type(max_cards) is not int or max_cards < 1:
            raise ValueError("max_cards must be a positive integer")
        if type(max_evidence_chars) is not int or max_evidence_chars < 100:
            raise ValueError("max_evidence_chars must be >= 100")
        if (repository is None) != (user_id is None):
            raise ValueError("repository and user_id must be provided together")
        self.ledger = ledger
        self.required_sections = sections
        self.repository = repository
        self._user_id = repository._user(user_id) if repository is not None else None
        self.max_cards = max_cards
        self.max_evidence_chars = max_evidence_chars
        super().__init__(
            "evidence_emit",
            "向当前分片提交一条经原文核验的证据卡。先调用 document_read 阅读分片正文，再调用本工具。"
            "exact_quote 必须是从对应 source_citation 真实原文中逐字复制的子串，不得改写或拼接；"
            "文档 ID、版本、行号与字符位置由应用代码自动计算，模型无需填写。",
            strict=strict,
        )

    def get_parameters(self):
        return [
            ToolParameter(name="section", type="string", description="所属必需章节名称",
                          enum=list(self.required_sections)),
            ToolParameter(name="claim_summary", type="string", description="针对任务要求的精炼观点摘要（1-600 字符）",
                          json_schema={"type": "string", "minLength": 1, "maxLength": 600}),
            ToolParameter(name="source_citation", type="string", description="document_read 返回的真实引用编号，如 [R1]",
                          json_schema={"type": "string", "pattern": r"^\[R[1-9][0-9]*\]$"}),
            ToolParameter(name="exact_quote", type="string", description="从对应原文中逐字复制的证据片段（1-2000 字符）",
                          json_schema={"type": "string", "minLength": 1, "maxLength": 2000}),
        ]

    def run(self, parameters: dict) -> str:
        if not isinstance(parameters, dict) or set(parameters) != {
            "section", "claim_summary", "source_citation", "exact_quote",
        }:
            return _encode({"ok": False, "error": "invalid_parameters",
                            "message": "需要 section、claim_summary、source_citation 和 exact_quote。"})
        section = parameters["section"]
        claim_summary = parameters["claim_summary"]
        source_citation = parameters["source_citation"]
        exact_quote = parameters["exact_quote"]
        if section not in self.required_sections:
            return _encode({"ok": False, "error": "invalid_section",
                            "message": "section 必须属于任务指定的 required_sections。"})
        if not isinstance(claim_summary, str) or not claim_summary.strip() or len(claim_summary.strip()) > 600:
            return _encode({"ok": False, "error": "invalid_parameters",
                            "message": "claim_summary 必须为 1 到 600 字符的非空文本。"})
        if not isinstance(exact_quote, str) or not exact_quote.strip() or len(exact_quote) > 2000:
            return _encode({"ok": False, "error": "invalid_parameters",
                            "message": "exact_quote 必须为 1 到 2000 字符的非空原文片段。"})
        excerpt = self.ledger.excerpts.get(source_citation)
        if excerpt is None:
            return _encode({"ok": False, "error": "citation_not_found",
                            "message": "source_citation 未对应本分片已成功读取的原文，请先调用 document_read。"})
        content = excerpt["content"]
        target = exact_quote if exact_quote in content else exact_quote.strip()
        if not target or target not in content:
            return _encode({"ok": False, "error": "quote_not_found",
                            "message": "exact_quote 未在对应原文中逐字出现，请直接复制原文片段，不得改写或拼接。"})
        pos = content.find(target)
        start_char = excerpt["start_char"] + pos
        end_char = start_char + len(target)
        start_line = excerpt["start_line"] + content[:pos].count("\n")
        end_line = start_line + target[:-1].count("\n")
        shard = self.ledger.shard
        if self.repository is not None:
            try:
                verified = self.repository.read_document(
                    shard.document_id, user_id=self._user_id,
                    start_line=shard.start_line, end_line=shard.end_line,
                    offset=start_char - shard.start_char, revision=shard.revision,
                    max_chars=len(target),
                )
            except (DocumentChangedError, RAGInputError):
                return _encode({"ok": False, "error": "document_changed",
                                "message": "文档版本已变更，证据提交已拒绝。"})
            if verified is None or verified.content != target or verified.content_hash != shard.content_hash:
                return _encode({"ok": False, "error": "quote_verification_failed",
                                "message": "原文回查校验未通过，证据提交已拒绝。"})
            start_line, end_line = verified.start_line, verified.end_line
        summary = claim_summary.strip()
        for existing in self.ledger.cards:
            if (existing.section == section and existing.start_char == start_char
                    and existing.end_char == end_char and existing.exact_quote == target):
                return _encode({"ok": True, "result": {
                    "card_id": existing.card_id, "deduplicated": True,
                    "section": existing.section, "start_line": existing.start_line,
                    "end_line": existing.end_line, "cards_in_shard": len(self.ledger.cards),
                }})
        if len(self.ledger.cards) >= self.max_cards:
            return _encode({"ok": False, "error": "card_limit_exceeded",
                            "message": f"单个分片最多提交 {self.max_cards} 张证据卡。"})
        if self.ledger.evidence_chars + len(summary) + len(target) > self.max_evidence_chars:
            return _encode({"ok": False, "error": "evidence_budget_exceeded",
                            "message": f"单个分片证据卡总字符数已超过 {self.max_evidence_chars} 上限，请精简摘录。"})
        card_id = hashlib.sha256(json.dumps(
            [shard.shard_id, section, start_char, end_char, target], ensure_ascii=False,
        ).encode()).hexdigest()[:20]
        card = EvidenceCard(
            card_id=card_id, shard_id=shard.shard_id, section=section,
            claim_summary=summary, exact_quote=target,
            document_id=shard.document_id, filename=shard.filename, source=shard.source,
            revision=shard.revision, content_hash=shard.content_hash,
            start_line=start_line, end_line=end_line, start_char=start_char, end_char=end_char,
        )
        self.ledger.cards.append(card)
        self.ledger.irrelevant_reason = None
        return _encode({"ok": True, "result": {
            "card_id": card.card_id, "deduplicated": False, "section": card.section,
            "document_id": card.document_id, "revision": card.revision,
            "start_line": card.start_line, "end_line": card.end_line,
            "start_char": card.start_char, "end_char": card.end_char,
            "cards_in_shard": len(self.ledger.cards),
        }})


class MarkIrrelevantTool(Tool):
    """分片完整读完后确无相关内容时显式声明无关。"""

    def __init__(self, ledger: ShardReadLedger, *, strict: bool = False):
        self.ledger = ledger
        super().__init__(
            "mark_irrelevant",
            "仅在已完整读完本分片全部内容、且确认没有任何与任务要求相关的证据时调用，说明无关原因。",
            strict=strict,
        )

    def get_parameters(self):
        return [
            ToolParameter(name="reason", type="string", description="说明为何本分片与任务要求无关（1-500 字符）",
                          json_schema={"type": "string", "minLength": 1, "maxLength": 500}),
        ]

    def run(self, parameters: dict) -> str:
        if not isinstance(parameters, dict) or set(parameters) != {"reason"}:
            return _encode({"ok": False, "error": "invalid_parameters", "message": "需要 reason 参数。"})
        reason = parameters["reason"]
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
            return _encode({"ok": False, "error": "invalid_parameters",
                            "message": "reason 必须为 1 到 500 字符的非空文本。"})
        if not self.ledger.fully_read:
            return _encode({"ok": False, "error": "shard_not_fully_read",
                            "message": "尚未读完本分片全部范围，不能提前标记无关。请先完成 document_read。"})
        if self.ledger.cards:
            return _encode({"ok": False, "error": "already_has_evidence",
                            "message": "本分片已提交证据卡，不能标记为无关。"})
        self.ledger.irrelevant_reason = reason.strip()
        return _encode({"ok": True, "result": {
            "status": "marked_irrelevant", "shard_id": self.ledger.shard.shard_id,
            "reason": self.ledger.irrelevant_reason,
        }})


class EvidenceInspectTool(Tool):
    """Reduce 阶段按需拉取已校验 [E数字] 证据卡的扩展原文上下文。"""

    def __init__(self, repository: RAGRepository, *, user_id: str,
                 evidence: Sequence[EvidenceCard], strict: bool = False):
        self.repository = repository
        self._user_id = repository._user(user_id)
        self._by_citation: dict[str, EvidenceCard] = {}
        for card in evidence:
            if not card.citation:
                raise ValueError("EvidenceInspectTool requires globally numbered evidence cards")
            self._by_citation[card.citation] = card
        super().__init__(
            "evidence_inspect",
            "按全局证据编号（如 [E1] 或 E1）回查对应文档固定版本的前后扩展原文，供撰写报告时核对细节。",
            strict=strict,
        )

    def get_parameters(self):
        return [
            ToolParameter(name="evidence_ids", type="array", description="要复核的 1 到 5 个证据编号，如 [\"[E1]\"]",
                          items={"type": "string", "minLength": 2, "maxLength": 16},
                          json_schema={"type": "array", "minItems": 1, "maxItems": 5,
                                       "items": {"type": "string", "minLength": 2, "maxLength": 16}}),
            ToolParameter(name="context_lines", type="integer", required=False, default=5,
                          description="证据前后扩展行数（0 到 20）",
                          json_schema={"type": "integer", "minimum": 0, "maximum": 20}),
        ]

    @staticmethod
    def _normalize_id(value: str) -> str:
        text = value.strip()
        if re.fullmatch(r"E[1-9][0-9]*", text):
            return f"[{text}]"
        return text

    def run(self, parameters: dict) -> str:
        if not isinstance(parameters, dict) or set(parameters) - {"evidence_ids", "context_lines"}:
            return _encode({"ok": False, "error": "invalid_parameters", "message": "参数不受支持。"})
        ids = parameters.get("evidence_ids")
        context_lines = parameters.get("context_lines", 5)
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 5
                or any(not isinstance(item, str) or not item.strip() for item in ids)):
            return _encode({"ok": False, "error": "invalid_parameters", "message": "evidence_ids 必须包含 1 到 5 个编号。"})
        if type(context_lines) is not int or not 0 <= context_lines <= 20:
            return _encode({"ok": False, "error": "invalid_parameters", "message": "context_lines 必须为 0 到 20 的整数。"})
        budget = self.repository.config.max_context_chars
        result = {"ok": True, "results": [], "missing": [], "omitted": 0}
        for raw_id in dict.fromkeys(self._normalize_id(item) for item in ids):
            card = self._by_citation.get(raw_id)
            if card is None:
                result["missing"].append(raw_id)
                continue
            start = max(1, card.start_line - context_lines)
            end = card.end_line + context_lines
            try:
                probe = self.repository.read_document(
                    card.document_id, user_id=self._user_id,
                    start_line=start, end_line=end, revision=card.revision, max_chars=1,
                )
                if probe is None or probe.content_hash != card.content_hash:
                    return _encode({"ok": False, "error": "document_changed",
                                    "message": "关联文档已删除或内容变更。"})
                window = max(card.end_char - card.start_char, min(3000, budget // max(2, len(ids) + 1)))
                if probe.range_end_char - probe.range_start_char <= window:
                    offset = 0
                else:
                    pad = max(0, (window - (card.end_char - card.start_char)) // 2)
                    desired = max(probe.range_start_char, card.start_char - pad)
                    desired = min(desired, card.start_char, max(probe.range_start_char, probe.range_end_char - window))
                    offset = desired - probe.range_start_char
                excerpt = self.repository.read_document(
                    card.document_id, user_id=self._user_id,
                    start_line=start, end_line=end, offset=offset, revision=card.revision,
                    max_chars=window,
                )
            except DocumentChangedError as exc:
                return _encode({"ok": False, "error": "document_changed", "revision": exc.revision,
                                "message": "关联文档版本已变更，请重新确认任务资料。"})
            except RAGInputError as exc:
                return _encode({"ok": False, "error": "invalid_parameters", "message": str(exc)})
            if excerpt is None or excerpt.content_hash != card.content_hash:
                return _encode({"ok": False, "error": "document_changed",
                                "message": "关联文档已删除或内容变更。"})
            entry = {
                "citation": card.citation, "section": card.section, "claim_summary": card.claim_summary,
                "exact_quote": card.exact_quote, "document_id": card.document_id,
                "filename": card.filename, "revision": card.revision,
                "quote_start_line": card.start_line, "quote_end_line": card.end_line,
                "context_start_line": excerpt.start_line, "context_end_line": excerpt.end_line,
                "context_content": excerpt.content,
                "context_truncated": excerpt.start_char > excerpt.range_start_char or excerpt.end_char < excerpt.range_end_char,
            }
            result["results"].append(entry)
            if len(_encode(result)) > budget:
                result["results"].pop()
                result["omitted"] += 1
        return _encode(result)
