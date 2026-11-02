"""人工记忆管理：审核与正文同事务提交，所有操作绑定当前用户。"""
from memory.base import MemoryItem, MemoryUpdate
from memory.candidate_repository import CandidateRepository, candidate_memory_id
from memory.facts import normalize_fact_text
from memory.maintenance import MemoryMaintenance


class MemoryReview:
    def __init__(self, manager):
        self.manager = manager
        self.repositories = {name: service.repository for name, service in (
            ("semantic", manager.semantic_memory), ("episodic", manager.episodic_memory)) if service is not None}
        if not self.repositories or len({id(repo.store) for repo in self.repositories.values()}) != 1:
            raise ValueError("人工管理需要共享同一个 SQLiteStore 的长期记忆")

    def review(self, candidate_id, *, action, content=None):
        ledger = CandidateRepository(next(iter(self.repositories.values())))
        return ledger.review(candidate_id, user_id=self.manager.user_id, session_id=self.manager.session_id,
            action=action, prepare_memory=lambda record: self._approved_memory(record, content),
            targets=self.repositories)

    def _approved_memory(self, record, content):
        """人工准入规则；候选状态、身份验证和提交原子性由台账 module 管理。"""
        candidate = record.candidate
        text = candidate.content if content is None else content
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            raise ValueError("记忆正文需要 1 到 20000 个字符")
        metadata = dict(origin="human_review", candidate_id=record.candidate_id, turn_id=record.turn_id,
                        evidence_quote=candidate.evidence_quote, reviewed=True)
        if candidate.kind == "semantic":
            metadata["evidence_type"] = "user_explicit"
            if candidate.fact_key is not None:
                metadata["fact_key"] = candidate.fact_key
        else:
            metadata.update(tool_outcome=candidate.tool_outcome, task_outcome="unknown")
        return MemoryItem(id=candidate_memory_id(record.candidate_id),
            user_id=self.manager.user_id, session_id=self.manager.session_id,
            memory_type=candidate.kind, content=text, importance=candidate.importance,
            source=f"human-review:{self.manager.session_id}:{record.turn_id}", metadata=metadata)

    def update(self, memory_id, *, memory_type, content, importance, expected_updated_at=None):
        if memory_type not in self.repositories:
            raise ValueError("请选择长期事实或经历；近期对话请通过会话管理清空")
        if not isinstance(content, str) or not content.strip() or len(content) > 20000:
            raise ValueError("记忆正文需要 1 到 20000 个字符")
        repo = self.repositories[memory_type]
        item = repo.get(memory_id, user_id=self.manager.user_id)
        if item is None:
            raise ValueError("这条记忆已不存在，请刷新列表")
        # Read and write use an optimistic version so another tab cannot be silently overwritten.
        version = item.model_dump(mode="json")["updated_at"]
        if expected_updated_at is not None and version != expected_updated_at:
            raise ValueError("这条记忆已被其他操作修改，请刷新后重新编辑")
        metadata = dict(item.metadata)
        metadata["last_edit"] = "user"
        cleared_relations = False
        if memory_type == "semantic" and normalize_fact_text(item.content) != normalize_fact_text(content):
            cleared_relations = bool(metadata.get("relations"))
            if cleared_relations:
                metadata["relations"] = []
        changes = MemoryUpdate(content=content, importance=importance,
            source=f"user-edit:{self.manager.session_id}", metadata=metadata)
        updated = repo.update(memory_id, changes, user_id=self.manager.user_id, expected_updated_at=version)
        if not updated:
            raise ValueError("这条记忆已不存在，请刷新列表")
        return dict(updated=True, memory_id=memory_id, cleared_relations=cleared_relations)

    def delete(self, memory_id, *, memory_type, purge_history=False):
        if memory_type not in self.repositories:
            raise ValueError("请选择长期事实或经历")
        result = MemoryMaintenance(self.manager).forget(memory_id, memory_type=memory_type,
            purge_audit=purge_history, apply=True)
        return result
