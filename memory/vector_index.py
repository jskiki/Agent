"""SQLite 正文与远端索引之间的可重试同步。

同进程内每个索引目标只允许一个同步者，冲突立即报告忙碌。正文变更由仓库原子记录任务。
"""

import hashlib
import math

from infrastructure.embedding import EmbeddingService, EmbeddingError
from infrastructure.storage.qdrant_store import QdrantStore, QdrantStorageError
from memory.base import MemorySearchResult, MemoryStorageError
from memory.repository import MemoryRepository
from memory.synchronization import synchronize_target


class MemoryVectorIndex:
    def __init__(self, repository: MemoryRepository, embedding: EmbeddingService, store: QdrantStore,
                 *, score_threshold: float = 0.5, initialize: bool = True):
        if type(initialize) is not bool:
            raise ValueError("initialize 必须是布尔值")
        if embedding.dimensions != store.config.dimensions:
            raise ValueError("embedding 与 Qdrant 维度不同")
        if not math.isfinite(score_threshold) or not -1 <= score_threshold <= 1:
            raise ValueError("余弦检索阈值必须在 -1 到 1 之间")
        self.repository, self.embedding, self.store = repository, embedding, store
        self.score_threshold = score_threshold
        self.target = hashlib.sha256((store.config.url.rstrip("/") + ":" + store.config.collection
                                      + ":" + embedding.model_key + ":" + repository.memory_type).encode()).hexdigest()
        if initialize:
            store.ensure_collection()
            repository.register_vector_target(self.target)

    def sync_pending(self, *, user_id: str, limit: int = 100) -> dict[str, int]:
        user_id = self.repository._identity(user_id)
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        with synchronize_target("vector", self.target):
            return self._sync_pending(user_id=user_id, limit=limit)

    def _sync_pending(self, *, user_id: str, limit: int) -> dict[str, int]:
        counts = {"synced": 0, "failed": 0}
        for job in self.repository.pending_vector_jobs(self.target, user_id=user_id, limit=limit):
            try:
                item = self.repository.get(job["memory_id"], user_id=user_id)
                if job["action"] == "delete" or item is None:
                    self.store.delete(memory_id=job["memory_id"], user_id=user_id,
                                      memory_type=self.repository.memory_type, model_key=self.embedding.model_key)
                else:
                    vector = self.embedding.embed(item.content)
                    self.store.upsert(memory_id=item.id, user_id=item.user_id, memory_type=item.memory_type,
                                      session_id=item.session_id, model_key=self.embedding.model_key,
                                      revision=job["revision"], vector=vector)
            except (EmbeddingError, QdrantStorageError) as exc:
                self.repository.finish_vector_job(job, error=type(exc).__name__)
                counts["failed"] += 1
                break  # 服务故障时结束本批次，其余任务仍待处理，避免逐条等待超时。
            except ValueError as exc:
                self.repository.finish_vector_job(job, error=type(exc).__name__)
                counts["failed"] += 1
            else:
                applied = self.repository.finish_vector_job(job)
                if applied:
                    counts["synced"] += 1
                else:
                    # A body change queued a newer revision during the remote call.
                    counts["superseded"] = counts.get("superseded", 0) + 1
        return counts

    def search(self, query: str, *, user_id: str, session_id: str | None = None, limit: int = 5):
        user_id = self.repository._identity(user_id)
        query = self.repository._identity(query)
        if session_id is not None:
            session_id = self.repository._identity(session_id)
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        try:
            hits = self.store.search(self.embedding.embed(query), user_id=user_id,
                                     memory_type=self.repository.memory_type, model_key=self.embedding.model_key,
                                     session_id=session_id, limit=limit * 4, score_threshold=self.score_threshold)
        except (EmbeddingError, QdrantStorageError) as exc:
            raise MemoryStorageError("向量检索服务不可用") from exc
        results, seen = [], set()
        for hit in hits:
            if hit["score"] < self.score_threshold:
                continue
            payload = hit["payload"]
            memory_id = payload["memory_id"]
            if memory_id in seen or payload.get("user_id") != user_id or payload.get("memory_type") != self.repository.memory_type:
                continue
            if payload.get("model_key") != self.embedding.model_key:
                continue
            item = self.repository.get(memory_id, user_id=user_id)
            if item is None or (session_id is not None and item.session_id != session_id):
                continue
            if not self.repository.vector_revision_is_current(memory_id, user_id=user_id,
                    target=self.target, revision=payload.get("revision")):
                continue
            results.append(MemorySearchResult(memory=item, score=hit["score"], retrieval_method="vector_cosine"))
            seen.add(memory_id)
            if len(results) >= limit:
                break
        return results
