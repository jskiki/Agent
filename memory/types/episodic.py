"""由应用明确写入的历史事件，支持可选向量检索。"""

from datetime import datetime

from memory.base import BaseMemory, MemoryItem, MemorySearchResult, MemoryUpdate
from memory.config import MemoryConfig
from memory.repository import MemoryRepository
from memory.vector_index import MemoryVectorIndex
from memory.synchronization import sync_after_write


class EpisodicMemory(BaseMemory):
    """持久化情景记忆。事件详情可放入 metadata，来源会话使用 session_id。"""

    def __init__(self, repository: MemoryRepository, config: MemoryConfig | None = None,
                 *, vector_index: MemoryVectorIndex | None = None):
        self.config = config or MemoryConfig()
        if "episodic" not in self.config.enabled_types:
            raise ValueError("配置未启用 episodic")
        if repository.memory_type != "episodic":
            raise ValueError("情景记忆需要 episodic 仓库")
        self.repository = repository
        if vector_index is not None and vector_index.repository is not repository:
            raise ValueError("向量索引必须使用同一个记忆仓库")
        self.vector_index = vector_index
        self.last_sync_report: dict[str, int | str] | None = None

    def add(self, item: MemoryItem) -> str:
        memory_id = self.repository.add(item)
        if self.vector_index is not None:
            self.last_sync_report = sync_after_write(self.vector_index, user_id=item.user_id)
        return memory_id

    def get(self, memory_id: str, *, user_id: str) -> MemoryItem | None:
        return self.repository.get(memory_id, user_id=user_id)

    def search(self, query: str, *, user_id: str, session_id: str | None = None,
               limit: int | None = None) -> list[MemorySearchResult]:
        if self.vector_index is not None:
            return self.vector_index.search(query, user_id=user_id, session_id=session_id,
                                           limit=self.config.default_search_limit if limit is None else limit)
        items = self.repository.search(query, user_id=user_id, session_id=session_id,
                                       limit=self.config.default_search_limit if limit is None else limit)
        return [MemorySearchResult(memory=item, retrieval_method="substring") for item in items]

    def recent(self, *, user_id: str, session_id: str | None = None, limit: int | None = None,
               since: datetime | None = None, until: datetime | None = None) -> list[MemoryItem]:
        """按创建时间倒序回顾事件，支持 [since, until) 时间范围。"""
        return self.repository.recent(
            user_id=user_id, session_id=session_id,
            limit=self.config.default_search_limit if limit is None else limit,
            since=since, until=until,
        )

    def update(self, memory_id: str, changes: MemoryUpdate, *, user_id: str) -> bool:
        updated = self.repository.update(memory_id, changes, user_id=user_id)
        if updated and self.vector_index is not None:
            self.last_sync_report = sync_after_write(self.vector_index, user_id=user_id)
        return updated

    def delete(self, memory_id: str, *, user_id: str) -> bool:
        deleted = self.repository.delete(memory_id, user_id=user_id)
        if deleted and self.vector_index is not None:
            self.last_sync_report = sync_after_write(self.vector_index, user_id=user_id)
        return deleted

    def sync_pending(self, *, user_id: str, limit: int = 100):
        if self.vector_index is None:
            raise ValueError("未配置向量索引")
        self.last_sync_report = self.vector_index.sync_pending(user_id=user_id, limit=limit)
        return self.last_sync_report
