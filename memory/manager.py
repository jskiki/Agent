"""绑定用户与会话的记忆入口；模型调用不能改变身份范围。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from memory.base import MemoryItem, MemoryUpdate, MemorySearchResult, MemoryStorageError
from memory.config import MemoryConfig
from memory.recall import MemoryRecallReport
from memory.graph_schema import GraphRelation
from memory.types.working import WorkingMemory
from memory.types.episodic import EpisodicMemory
from memory.types.semantic import SemanticMemory


SupportedMemoryType = Literal["working", "episodic", "semantic"]


@dataclass(frozen=True)
class MemoryManager:
    """每个用户会话创建一个 manager，底层记忆服务可以共享。

    working 仅操作当前会话，episodic 默认允许查询该用户跨会话事件。
    尚未实现的类型不会自动路由到其他类型。
    """

    user_id: str
    session_id: str
    working_memory: WorkingMemory | None = None
    episodic_memory: EpisodicMemory | None = None
    semantic_memory: SemanticMemory | None = None
    config: MemoryConfig = field(default_factory=MemoryConfig)

    def __post_init__(self):
        for field in ("user_id", "session_id"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} 不能为空")
            object.__setattr__(self, field, value.strip())
        if not self.available_types:
            raise ValueError("至少提供一种已实现的记忆服务")

    @property
    def available_types(self) -> tuple[str, ...]:
        return tuple(name for name, service in (("working", self.working_memory),
                                                ("episodic", self.episodic_memory),
                                                ("semantic", self.semantic_memory)) if service is not None)

    def _service(self, memory_type):
        if memory_type not in self.available_types:
            raise ValueError(f"未启用记忆类型 {memory_type}；可用类型：{', '.join(self.available_types)}")
        return {"working": self.working_memory, "episodic": self.episodic_memory,
                "semantic": self.semantic_memory}[memory_type]

    @staticmethod
    def _limit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 的整数")

    def _item(self, memory_id, memory_type):
        item = self._service(memory_type).get(memory_id, user_id=self.user_id)
        if item is not None and memory_type == "working" and item.session_id != self.session_id:
            return None
        return item

    def status(self, memory_id: str, memory_type: SupportedMemoryType) -> dict:
        service = self._service(memory_type)
        if memory_type == "working":
            return {"persistence": "in_memory", "vector": "not_applicable"}
        status = {"persistence": "sqlite", "vector": "not_configured"}
        if service.vector_index is not None:
            job = service.repository.vector_job_status(
                memory_id, user_id=self.user_id, target=service.vector_index.target)
            status.update(vector=job["state"] if job else "not_indexed", job=job)
        if memory_type == "semantic":
            status["graph"] = "not_configured"
            if service.graph_index is not None:
                job = service.repository.graph_job_status(
                    memory_id, user_id=self.user_id, target=service.graph_index.target)
                status.update(graph=job["state"] if job else "not_indexed", graph_job=job)
        for kind, report in (("vector", service.last_sync_report),
                             ("graph", getattr(service, "last_graph_sync_report", None))):
            if report is not None and report.get("state") == "busy":
                status[f"{kind}_sync"] = "busy"
        return status

    def add(self, content: str, *, memory_type: SupportedMemoryType = "episodic",
            importance=0.5, metadata=None, source=None, expires_at: datetime | None = None,
            fact_key: str | None = None, evidence_type: str | None = None,
            relations: list[dict | GraphRelation] | None = None) -> dict:
        service = self._service(memory_type)
        metadata = dict(metadata or {})
        if memory_type != "semantic" and (fact_key is not None or evidence_type is not None or relations is not None):
            raise ValueError("fact_key/evidence_type/relations 只用于 semantic")
        if memory_type == "semantic":
            if relations is not None:
                relations = [GraphRelation.model_validate(r.model_dump() if isinstance(r, GraphRelation) else r)
                             .model_dump(mode="json") for r in relations]
            for key, value in (("fact_key", fact_key), ("evidence_type", evidence_type)):
                if value is not None:
                    if key in metadata and metadata[key] != value:
                        raise ValueError(f"{key} 与 metadata 中的值冲突")
                    metadata[key] = value
            if relations is not None:
                if "relations" in metadata and metadata["relations"] != relations:
                    raise ValueError("relations 与 metadata 中的值冲突")
                metadata["relations"] = relations
        item = MemoryItem(user_id=self.user_id, session_id=self.session_id,
                          memory_type=memory_type, content=content, importance=importance,
                          metadata=metadata, source=source, expires_at=expires_at)
        memory_id = service.add(item)
        return {"memory_id": memory_id, "memory_type": memory_type,
                "stored": True, **self.status(memory_id, memory_type)}

    def get(self, memory_id: str, *, memory_type: SupportedMemoryType = "episodic"):
        item = self._item(memory_id, memory_type)
        return item.model_dump(mode="json") if item else None

    def search(self, query: str, *, memory_type: SupportedMemoryType | None = None,
               limit: int = 5, current_session_only: bool = False) -> dict:
        """各类型分别取 limit 条，不混排不同检索方法的分数。"""
        self._limit(limit)
        types = (memory_type,) if memory_type is not None else self.available_types
        groups = {}
        for name in types:
            service = self._service(name)
            session = self.session_id if name == "working" or current_session_only else None
            results = service.search(query, user_id=self.user_id, session_id=session, limit=limit)
            groups[name] = [result.model_dump(mode="json") for result in results]
        return groups

    def recall(self, query: str) -> MemoryRecallReport:
        """回答前召回。各路独立失败，不注入 working，也不调用图或自动写入。"""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("召回问题不能为空")
        if not self.config.auto_recall_enabled:
            return MemoryRecallReport(status={name: "disabled" for name in ("preferences", "semantic", "episodic")})
        results = {"semantic": [], "episodic": []}
        status, errors = {}, {}
        limit = self.config.recall_limit
        if self.semantic_memory is None:
            status["preferences"] = "not_configured"
        elif not self.config.recall_preference_keys:
            status["preferences"] = "disabled"
        else:
            try:
                items = self.semantic_memory.preferences(self.config.recall_preference_keys,
                                                         user_id=self.user_id, limit=limit)
                results["semantic"].extend(MemorySearchResult(memory=item, retrieval_method="fact_key")
                    for item in items if item.user_id == self.user_id and item.memory_type == "semantic")
                status["preferences"] = "ok"
            except MemoryStorageError as exc:
                status["preferences"], errors["preferences"] = "error", type(exc).__name__
        for name, service in (("semantic", self.semantic_memory), ("episodic", self.episodic_memory)):
            if service is None:
                status[name] = "not_configured"
                continue
            try:
                matches = service.search(query.strip(), user_id=self.user_id, limit=limit)
                seen = {result.memory.id for result in results[name]}
                for result in matches:
                    item = result.memory
                    if item.user_id != self.user_id or item.memory_type != name or item.id in seen:
                        continue
                    results[name].append(result)
                    seen.add(item.id)
                status[name] = "ok"
            except MemoryStorageError as exc:
                status[name], errors[name] = "error", type(exc).__name__
        return MemoryRecallReport(results=results, status=status, errors=errors)

    def recent(self, *, memory_type: SupportedMemoryType = "episodic", limit=5,
               current_session_only=False, since=None, until=None) -> list[dict]:
        self._limit(limit)
        service = self._service(memory_type)
        if memory_type == "working":
            if since is not None or until is not None:
                raise ValueError("工作记忆 recent 不支持时间范围")
            items = service.recent(user_id=self.user_id, session_id=self.session_id, limit=limit)
        else:
            items = service.recent(user_id=self.user_id, session_id=self.session_id if current_session_only else None,
                                   limit=limit, since=since, until=until)
        return [item.model_dump(mode="json") for item in items]

    def consolidate(self, turn, extractor=None):
        from memory.consolidation import MemoryConsolidator
        from memory.extractor import MemoryTurn

        turn = MemoryTurn.model_validate(turn.model_dump() if isinstance(turn, MemoryTurn) else turn)
        if turn.user_id != self.user_id or turn.session_id != self.session_id:
            raise ValueError("整理轮次的身份与 manager 不一致")
        return MemoryConsolidator(self).process(turn, extractor)

    def candidates(self, *, turn_id=None, limit=100):
        from memory.candidate_repository import CandidateRepository

        service = self.semantic_memory or self.episodic_memory
        if service is None:
            raise ValueError("候选台账需要长期记忆服务")
        return CandidateRepository(service.repository).records(user_id=self.user_id, session_id=self.session_id,
                                                               turn_id=turn_id, limit=limit)

    def update(self, memory_id: str, changes: MemoryUpdate, *, memory_type: SupportedMemoryType = "episodic") -> dict:
        if self._item(memory_id, memory_type) is None:
            return {"updated": False}
        updated = self._service(memory_type).update(memory_id, changes, user_id=self.user_id)
        return {"updated": updated, "memory_id": memory_id, **self.status(memory_id, memory_type)}

    def delete(self, memory_id: str, *, memory_type: SupportedMemoryType = "episodic") -> dict:
        if self._item(memory_id, memory_type) is None:
            return {"deleted": False}
        deleted = self._service(memory_type).delete(memory_id, user_id=self.user_id)
        return {"deleted": deleted, "memory_id": memory_id, **self.status(memory_id, memory_type)}

    def history(self, memory_id: str, *, limit=20, memory_type: SupportedMemoryType = "semantic") -> list[dict]:
        self._limit(limit)
        if memory_type != "semantic":
            raise ValueError("只有 semantic 支持事实历史")
        return self._service("semantic").history(memory_id, user_id=self.user_id, limit=limit)

    def graph_search(self, *, subject_key=None, predicate=None, object_key=None, limit=5,
                    current_session_only=False, memory_type: SupportedMemoryType = "semantic") -> list[dict]:
        self._limit(limit)
        if memory_type != "semantic":
            raise ValueError("只有 semantic 支持图关系查询")
        return self._service("semantic").graph_search(user_id=self.user_id, subject_key=subject_key,
            predicate=predicate, object_key=object_key, limit=limit,
            session_id=self.session_id if current_session_only else None)

    def sync_pending(self, *, limit=100, memory_type: SupportedMemoryType = "episodic",
                     index: Literal["vector", "graph"] = "vector") -> dict:
        self._limit(limit)
        if index == "graph":
            if memory_type != "semantic":
                raise ValueError("图同步只支持 semantic")
            return self._service("semantic").sync_graph_pending(user_id=self.user_id, limit=limit)
        if index != "vector":
            raise ValueError("index 只能为 vector 或 graph")
        if memory_type == "working":
            raise ValueError("工作记忆不使用向量索引")
        return self._service(memory_type).sync_pending(user_id=self.user_id, limit=limit)
