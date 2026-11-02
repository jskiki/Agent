"""导入 UTF-8 TXT/Markdown；默认本地处理，--vectors 增加真实向量同步。"""
import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
from pathlib import Path

from infrastructure.storage.sqlite_store import SQLiteStore
from rag import DocumentIndexer, RAGConfig, RAGInputError, RAGRepository
from scripts.sync_rag import open_vector_index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="文件或目录（目录递归导入 .txt/.md）")
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--db-path", default="data/acceptance_memory.db")
    parser.add_argument("--chunk-chars", type=int, default=1200)
    parser.add_argument("--vectors",action="store_true",help="导入后同步最多 100 个文档向量任务")
    args = parser.parse_args(argv)
    try:
        config = RAGConfig(chunk_chars=args.chunk_chars)
    except ValueError as exc:
        parser.error(str(exc))
    files = []
    for path in args.paths:
        if path.is_dir():
            files.extend(p for p in sorted(path.rglob("*")) if p.is_file() and p.suffix.lower() in (".txt", ".md"))
        else:
            files.append(path)
    if not files:
        parser.error("没有找到 TXT/Markdown 文件")
    failed = False
    with SQLiteStore(args.db_path) as store:
        repository = RAGRepository(store,config=config)
        indexer = DocumentIndexer(repository,user_id=args.user_id)
        for path in dict.fromkeys(files):
            try:
                report = indexer.ingest_file(path)
                print(json.dumps(asdict(report), ensure_ascii=False))
            except (RAGInputError, OSError) as exc:
                failed = True
                print(json.dumps({"source": str(path), "status": "failed", "error": str(exc)}, ensure_ascii=False))
        if args.vectors:
            try:
                with ExitStack() as stack:
                    index = open_vector_index(repository,user_id=args.user_id,stack=stack)
                    result = index.sync_pending(user_id=args.user_id)
                    print(json.dumps({"vector_sync":result},ensure_ascii=False))
                    failed |= bool(result["failed"])
            except Exception as exc:
                failed = True
                print(json.dumps({"vector_sync":{"error_type":type(exc).__name__}},ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
