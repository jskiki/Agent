"""同步当前用户的文档向量；真实调用 Embedding 与独立 Qdrant RAG 集合。"""
import argparse
from contextlib import ExitStack
import json

from infrastructure.embedding import EmbeddingConfig, HTTPEmbedding
from infrastructure.storage.rag_qdrant_store import RAGQdrantConfig, RAGQdrantStore
from infrastructure.storage.sqlite_store import SQLiteStore
from rag import RAGRepository, RAGVectorIndex


def open_vector_index(repository, *, user_id, stack):
    embedding = stack.enter_context(HTTPEmbedding(EmbeddingConfig.from_env()))
    remote = stack.enter_context(RAGQdrantStore(RAGQdrantConfig.from_env()))
    return RAGVectorIndex(repository,embedding,remote,user_id=user_id)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id",required=True)
    parser.add_argument("--db-path",default="data/acceptance_memory.db")
    parser.add_argument("--limit",type=int,default=100)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100:
        parser.error("limit 必须在 1 到 100 之间")
    try:
        with ExitStack() as stack:
            store = stack.enter_context(SQLiteStore(args.db_path))
            index = open_vector_index(RAGRepository(store),user_id=args.user_id,stack=stack)
            result = index.sync_pending(user_id=args.user_id,limit=args.limit)
            print(json.dumps(result,ensure_ascii=False))
            return 1 if result["failed"] else 0
    except Exception as exc:
        print(json.dumps({"status":"failed","error_type":type(exc).__name__},ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
