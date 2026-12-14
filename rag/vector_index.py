"""Durable per-user vector synchronization and verification against current SQLite chunks.

Run one worker per database/target. Remote calls never hold a SQLite write transaction.
"""
from dataclasses import replace
import hashlib
from threading import Lock

from infrastructure.embedding import EmbeddingError, validate_vector
from infrastructure.storage.qdrant_store import QdrantStorageError
from rag.retriever import query_expression

#保存各个同步目标的锁，保护同一个SQLite数据库，同一个向量索引目标的同步流程，及对于同步任务X调用Embedding并写入向量（因任务X可能被多个线程读到）
_SYNC_LOCKS = {}
#保护上面的锁字典
_SYNC_GUARD = Lock()


#向量功能异常
class RAGVectorError(RuntimeError):
    """Vector retrieval is unavailable, distinct from successful search with no hits."""


#同步任务正在运行
class RAGVectorBusyError(RAGVectorError):
    """Another worker in this process is syncing the same database/target."""


#向量同步和查询
class RAGVectorIndex:
    def __init__(self, repository, embedding, store, *, user_id, initialize=True):
        if embedding.dimensions != store.config.dimensions:
            raise ValueError("Embedding and RAG vector dimensions differ")
        self.repository, self.embedding, self.store = repository, embedding, store
        self.user_id = repository._user(user_id)
        self.target = hashlib.sha256((store.config.url.rstrip("/") + ":" + store.config.collection
            + ":" + embedding.model_key + ":" + str(embedding.dimensions) + ":rag-v1").encode()).hexdigest()
        if initialize:
            store.ensure_collection()
            repository.register_vector_target(self.target,user_id=self.user_id,model_key=embedding.model_key,
                                              collection=store.config.collection,dimensions=embedding.dimensions)

    #同步入口，负责并发控制
    def sync_pending(self, *, user_id, limit=None):
        path = str(self.repository.store.path)
        #:memory: 表示SQLite内存数据库
        if path == ":memory:":
            path += ":" + str(id(self.repository.store))
        with _SYNC_GUARD:
            lock = _SYNC_LOCKS.setdefault((path,self.target),Lock())
        if not lock.acquire(blocking=False):
            raise RAGVectorBusyError("A RAG sync worker is already running")
        try:
            return self._sync_pending(user_id=user_id,limit=limit)
        finally:
            lock.release()

    #实际处理向量写入和删除任务
    def _sync_pending(self, *, user_id, limit=None):
        user_id = self.repository._user(user_id)
        limit = self.repository.config.vector_sync_limit if limit is None else limit
        self.repository._limit(limit)
        counts = {"synced": 0, "failed": 0, "superseded": 0}
        for job in self.repository.pending_vector_jobs(self.target,user_id=user_id,limit=limit):
            try:
                hit = self.repository.chunk(job["chunk_id"],user_id=user_id)
                #任务要求删除或者分块已经不存在
                if job["action"] == "delete" or hit is None:
                    self.store.delete(chunk_id=job["chunk_id"],user_id=user_id,model_key=self.embedding.model_key)
                #任务要求写入
                else:
                    if hit.revision != job["revision"]:
                        counts["superseded"] += 1
                        continue
                    text = (hit.heading + "\n\n" if hit.heading else "") + hit.content
                    vector = validate_vector(self.embedding.embed(text),self.embedding.dimensions)
                    self.store.upsert(chunk_id=hit.chunk_id,document_id=hit.document_id,user_id=user_id,
                        model_key=self.embedding.model_key,revision=hit.revision,vector=vector)
            except (EmbeddingError,QdrantStorageError,ValueError) as exc:
                self.repository.finish_vector_job(job,error=type(exc).__name__)
                counts["failed"] += 1
                if isinstance(exc,(EmbeddingError,QdrantStorageError)):
                    break
            else:
                applied = self.repository.finish_vector_job(job)
                counts["synced" if applied else "superseded"] += 1
        counts["pending"] = sum(row["jobs"] for row in self.repository.vector_inventory(user_id=user_id,target=self.target)
                                if row["state"] != "synced")
        return counts

    #执行向量查询，校验并返回命中分块
    def search(self, query, *, user_id, limit=20, document_id=None):
        user_id = self.repository._user(user_id)
        self.repository._limit(limit)
        query_expression(query,self.repository.config)  # Validate raw length without discarding semantic content.
        if document_id is not None and (not isinstance(document_id,str) or not document_id.strip()):
            raise ValueError("document_id must be non-empty")
        threshold = self.repository.config.vector_score_threshold
        try:
            hits = self.store.search(self.embedding.embed(query),user_id=user_id,model_key=self.embedding.model_key,
                document_id=document_id,limit=min(400,limit*4),score_threshold=threshold)
        except (EmbeddingError,QdrantStorageError,ValueError) as exc:
            raise RAGVectorError("RAG vector retrieval unavailable") from exc
        results,seen = [],set()
        for point in hits:
            payload = point["payload"]
            chunk_id = payload["chunk_id"]
            if (chunk_id in seen or point["score"] < threshold or payload.get("user_id") != user_id
                    or payload.get("model_key") != self.embedding.model_key):
                continue
            hit = self.repository.current_vector_chunk(chunk_id,user_id=user_id,target=self.target,revision=payload.get("revision"))
            if hit is None or hit.document_id != payload.get("document_id") or (document_id is not None and hit.document_id != document_id):
                continue
            results.append(replace(hit,score=point["score"],retrieval_method="vector_cosine",vector_score=point["score"]))
            seen.add(chunk_id)
            if len(results) >= limit:
                break
        return results
