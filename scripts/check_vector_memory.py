"""显式运行真实服务验证：python -m scripts.check_vector_memory --live。

使用临时 SQLite 与随机临时 Qdrant 集合，结束时只删除本次创建的集合。
"""

import argparse
from dataclasses import replace
from uuid import uuid4

from infrastructure.embedding import EmbeddingConfig, HTTPEmbedding
from infrastructure.storage.qdrant_store import QdrantConfig, QdrantStore
from infrastructure.storage.sqlite_store import SQLiteStore
from memory import MemoryItem, MemoryUpdate
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.vector_index import MemoryVectorIndex


def check_live():
    embedding_config = EmbeddingConfig.from_env()
    qdrant_config = QdrantConfig.from_env()
    if embedding_config.dimensions != qdrant_config.dimensions:
        raise ValueError("embedding 与 Qdrant 配置维度不同")
    temporary_config = replace(qdrant_config, collection="memory_smoke_" + uuid4().hex)
    with HTTPEmbedding(embedding_config) as embedding, QdrantStore(temporary_config) as vectors:
        # 先验证 embedding，避免配置无效时创建远端集合。
        vector = embedding.embed("向量服务连通性验证")
        print(f"Embedding response verified: {len(vector)} dimensions")
        created = False
        try:
            vectors.ensure_collection()
            created = True
            with SQLiteStore(":memory:") as sqlite:
                repo = MemoryRepository(sqlite, memory_type="episodic")
                index = MemoryVectorIndex(repo, embedding, vectors)
                memory = EpisodicMemory(repo, vector_index=index)
                item = MemoryItem(user_id="smoke-user", session_id="smoke-session", memory_type="episodic",
                                  content="上次 Neo4j 图数据库连接失败，修改数据库连接地址后恢复正常。")
                memory.add(item)
                if memory.last_sync_report["failed"]:
                    raise RuntimeError("真实向量写入失败，检查 pending 状态")
                results = memory.search("之前图数据库连不上，后来怎么修好的？", user_id="smoke-user")
                if not results or results[0].memory.id != item.id:
                    raise RuntimeError("真实语义召回未命中；可能需要调整检索阈值")
                if memory.search("数据库", user_id="another-user"):
                    raise RuntimeError("用户隔离失败")
                memory.update(item.id, MemoryUpdate(content="Neo4j 地址已经修复，连接测试通过。"), user_id="smoke-user")
                if memory.last_sync_report["failed"]:
                    raise RuntimeError("真实向量更新失败")
                memory.delete(item.id, user_id="smoke-user")
                if memory.last_sync_report["failed"] or memory.search("图数据库", user_id="smoke-user"):
                    raise RuntimeError("真实向量删除验证失败")
                print("Live insert, paraphrase recall, user isolation, update and delete passed")
        finally:
            # 只清理随机 smoke 集合。即使索引创建中途失败也检查是否已经建成。
            if created or vectors._request("GET", vectors._path, allow_missing=True) is not None:
                vectors._request("DELETE", vectors._path)
                print("Temporary Qdrant collection removed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live:
        parser.error("真实服务验证需要 --live")
    try:
        check_live()
    except Exception as exc:
        # 不输出请求头、凭证或完整远端响应。
        print(f"Live validation failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
