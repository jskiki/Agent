"""SQLite 语义事实的 Neo4j 图索引；同进程同目标并发同步立即报告忙碌。"""

from typing import Protocol

from infrastructure.storage.neo4j_store import Neo4jConfig, Neo4jStorageError, graph_id
from memory.base import MemoryStorageError
from memory.graph_schema import GraphQuery, relations_for
from memory.repository import MemoryRepository
from memory.synchronization import synchronize_target


class GraphStore(Protocol):
    config: Neo4jConfig

    def upsert(self, **kwargs): ...
    def delete(self, **kwargs): ...
    def search(self, **kwargs) -> list[dict]: ...


class MemoryGraphIndex:
    def __init__(self, repository: MemoryRepository, store: GraphStore, *, initialize: bool = True):
        if type(initialize) is not bool:
            raise ValueError("initialize 必须是布尔值")
        if repository.memory_type != "semantic":
            raise ValueError("图索引只接收 semantic 仓库")
        self.repository, self.store = repository, store
        self.target = graph_id(store.config.uri.rstrip("/"), store.config.database, "agent-memory-graph-v1")
        # 仅登记本地任务；远端连不上不会阻止 SQLite 服务启动。
        if initialize:
            repository.register_graph_target(self.target)

    def sync_pending(self, *, user_id: str, limit: int = 100) -> dict[str, int]:
        user_id = self.repository._identity(user_id)
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        with synchronize_target("graph", self.target):
            return self._sync_pending(user_id=user_id, limit=limit)

    def _sync_pending(self, *, user_id: str, limit: int) -> dict[str, int]:
        user_id = self.repository._identity(user_id)
        counts = {"synced": 0, "failed": 0}
        for job in self.repository.pending_graph_jobs(self.target, user_id=user_id, limit=limit):
            try:
                item = self.repository.get(job["memory_id"], user_id=user_id)
                if job["action"] == "delete" or item is None:
                    self.store.delete(memory_id=job["memory_id"], user_id=user_id, target=self.target)
                else:
                    self.store.upsert(memory_id=item.id, user_id=item.user_id, target=self.target,
                                      revision=job["revision"], session_id=item.session_id, source=item.source,
                                      relations=relations_for(item))
            except Neo4jStorageError as exc:
                self.repository.finish_graph_job(job, error=type(exc).__name__)
                counts["failed"] += 1
                # 服务故障时结束本批次，避免积压任务逐条等待网络超时。
                break
            except ValueError as exc:
                self.repository.finish_graph_job(job, error=type(exc).__name__)
                counts["failed"] += 1
            else:
                applied = self.repository.finish_graph_job(job)
                if applied:
                    counts["synced"] += 1
                else:
                    # A body change queued a newer revision during the remote call.
                    counts["superseded"] = counts.get("superseded", 0) + 1
        return counts

    def search(self, *, user_id: str, subject_key=None, predicate=None, object_key=None,
               session_id: str | None = None, limit=5) -> list[dict]:
        user_id = self.repository._identity(user_id)
        if session_id is not None:
            session_id = self.repository._identity(session_id)
        query = GraphQuery(subject_key=subject_key, predicate=predicate, object_key=object_key, limit=limit)
        try:
            hits = self.store.search(user_id=user_id, target=self.target, query=query,
                                     session_id=session_id, limit=limit * 4)
        except Neo4jStorageError as exc:
            raise MemoryStorageError("图检索服务不可用") from exc
        results, seen = [], set()
        for hit in hits:
            if hit.get("user_id") != user_id or hit.get("target") != self.target:
                continue
            item = self.repository.get(hit["memory_id"], user_id=user_id)
            if item is None or (session_id is not None and item.session_id != session_id):
                continue
            if not self.repository.graph_revision_is_current(item.id, user_id=user_id,
                    target=self.target, revision=hit.get("revision")):
                continue
            # 再次核对 SQLite 当前关系；返回的正文和来源全部取自 SQLite。
            for relation in relations_for(item):
                identity = relation.identity()
                if identity != (hit.get("subject_key"), hit.get("predicate"), hit.get("object_key")) or not query.matches(relation):
                    continue
                result_key = (item.id, *identity)
                if result_key in seen:
                    continue
                seen.add(result_key)
                results.append({"memory": item.model_dump(mode="json"), "relation": relation.model_dump(mode="json"),
                                "retrieval_method": "graph_relation"})
                if len(results) >= limit:
                    return results
        return results
