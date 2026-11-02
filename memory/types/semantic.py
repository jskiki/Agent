"""长期事实与偏好：明确来源、精确去重、显式纠正和历史追溯。"""

from datetime import datetime

from memory.base import BaseMemory, MemoryItem, MemorySearchResult, MemoryUpdate
from memory.config import MemoryConfig
from memory.graph_index import MemoryGraphIndex
from memory.repository import MemoryRepository
from memory.vector_index import MemoryVectorIndex
from memory.synchronization import sync_after_write


class SemanticMemory(BaseMemory):
    def __init__(self, repository: MemoryRepository, config: MemoryConfig | None = None,
                 *, vector_index: MemoryVectorIndex | None = None,
                 graph_index: MemoryGraphIndex | None = None):
        self.config = config or MemoryConfig()
        if "semantic" not in self.config.enabled_types or repository.memory_type != "semantic":
            raise ValueError("语义记忆需要启用 semantic 并提供 semantic 仓库")
        if vector_index is not None and vector_index.repository is not repository:
            raise ValueError("向量索引必须使用同一个仓库")
        if graph_index is not None and graph_index.repository is not repository:
            raise ValueError("图索引必须使用同一个仓库")
        self.repository, self.vector_index = repository, vector_index
        self.graph_index = graph_index
        self.last_sync_report: dict[str, int | str] | None = None
        self.last_graph_sync_report: dict[str, int | str] | None = None

    def _sync(self, user_id):
        if self.vector_index is not None:
            self.last_sync_report = sync_after_write(self.vector_index, user_id=user_id)
        if self.graph_index is not None:
            self.last_graph_sync_report = sync_after_write(self.graph_index, user_id=user_id)

    def add(self, item: MemoryItem) -> str:
        memory_id = self.repository.add(item)
        self._sync(item.user_id)
        return memory_id

    def get(self, memory_id: str, *, user_id: str) -> MemoryItem | None:
        return self.repository.get(memory_id, user_id=user_id)

    def search(self, query: str, *, user_id: str, session_id: str | None = None,
               limit: int | None = None) -> list[MemorySearchResult]:
        limit = self.config.default_search_limit if limit is None else limit
        if self.vector_index is not None:
            return self.vector_index.search(query, user_id=user_id, session_id=session_id, limit=limit)
        return [MemorySearchResult(memory=item, retrieval_method="substring") for item in
                self.repository.search(query, user_id=user_id, session_id=session_id, limit=limit)]

    def recent(self, *, user_id: str, session_id: str | None = None, limit: int | None = None,
               since: datetime | None = None, until: datetime | None = None) -> list[MemoryItem]:
        return self.repository.recent(user_id=user_id, session_id=session_id,
                                      limit=self.config.default_search_limit if limit is None else limit,
                                      since=since, until=until)

    def update(self, memory_id: str, changes: MemoryUpdate, *, user_id: str) -> bool:
        updated = self.repository.update(memory_id, changes, user_id=user_id)
        if updated:
            self._sync(user_id)
        return updated

    def delete(self, memory_id: str, *, user_id: str) -> bool:
        deleted = self.repository.delete(memory_id, user_id=user_id)
        if deleted:
            self._sync(user_id)
        return deleted

    def history(self, memory_id: str, *, user_id: str, limit: int = 20) -> list[dict]:
        return self.repository.fact_history(memory_id, user_id=user_id, limit=limit)

    def preferences(self, keys: tuple[str, ...], *, user_id: str, limit=5) -> list[MemoryItem]:
        return self.repository.facts_by_keys(keys, user_id=user_id, limit=limit)

    def sync_pending(self, *, user_id: str, limit: int = 100):
        if self.vector_index is None:
            raise ValueError("未配置语义记忆向量索引")
        self.last_sync_report = self.vector_index.sync_pending(user_id=user_id, limit=limit)
        return self.last_sync_report

    def sync_graph_pending(self, *, user_id: str, limit: int = 100):
        if self.graph_index is None:
            raise ValueError("未配置语义记忆图索引")
        self.last_graph_sync_report = self.graph_index.sync_pending(user_id=user_id, limit=limit)
        return self.last_graph_sync_report

    def graph_search(self, *, user_id: str, subject_key=None, predicate=None, object_key=None,
                    session_id: str | None = None, limit=5) -> list[dict]:
        if self.graph_index is None:
            raise ValueError("未配置语义记忆图索引")
        return self.graph_index.search(user_id=user_id, subject_key=subject_key, predicate=predicate,
                                       object_key=object_key, session_id=session_id, limit=limit)
