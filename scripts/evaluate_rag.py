"""比较词法、向量与组合检索；--sync 才会生成真实文档向量。"""
import argparse
from contextlib import ExitStack
from dataclasses import asdict
import hashlib
import json
from pathlib import Path

from infrastructure.storage.sqlite_store import SQLiteStore
from rag import DocumentIndexer, RAGConfig, RAGRepository, RAGRetriever
from rag.evaluation import evaluate_retrieval
from rag.loaders import load_file
from scripts.sync_rag import open_vector_index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset",type=Path,required=True,help="包含 cases.json 和 docs/ 的评估数据集目录")
    parser.add_argument("--mode",choices=("lexical","vector","hybrid","all"),default="lexical")
    parser.add_argument("--db-path",default=":memory:")
    parser.add_argument("--user-id",default="rag-eval")
    parser.add_argument("--sync",action="store_true")
    parser.add_argument("--output",type=Path)
    parser.add_argument("--vector-threshold",type=float,default=0.5)
    parser.add_argument("--rrf-k",type=int,default=60)
    args = parser.parse_args(argv)
    if args.mode != "lexical" and args.db_path == ":memory:":
        parser.error("向量评估需用 --db-path 指定持久数据库，保留正文和同步台账")
    if args.sync and args.mode == "lexical":
        parser.error("词法评估不需要 --sync")
    try:
        config = RAGConfig(vector_score_threshold=args.vector_threshold,rrf_k=args.rrf_k)
    except ValueError as exc:
        parser.error(str(exc))
    cases_path = args.dataset / "cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    paths = sorted((args.dataset / "docs").glob("*.md"))
    fingerprint = hashlib.sha256(json.dumps(cases,ensure_ascii=False,sort_keys=True).encode())
    for path in paths:
        fingerprint.update(path.name.encode())
        fingerprint.update(load_file(path).content_hash.encode())
    modes = ("lexical","vector","hybrid") if args.mode == "all" else (args.mode,)
    result = {"dataset_sha256":fingerprint.hexdigest(),"config":asdict(config),"modes":{}}
    failed = False
    with ExitStack() as stack:
        store = stack.enter_context(SQLiteStore(args.db_path))
        repo = RAGRepository(store,config=config)
        expected_sources = {path.resolve().as_posix() for path in paths}
        if any(doc["source"] not in expected_sources for doc in repo.documents(user_id=args.user_id)):
            parser.error("评估用户范围存在其他文档，请选择专用数据库或新的评估用户")
        indexer = DocumentIndexer(repo,user_id=args.user_id)
        for path in paths:
            indexer.ingest_file(path)
        index = None
        vector_error = None
        if args.mode != "lexical":
            try:
                index = open_vector_index(repo,user_id=args.user_id,stack=stack)
                if args.sync:
                    result["sync"] = index.sync_pending(user_id=args.user_id)
                pending = repo.pending_vector_jobs(index.target,user_id=args.user_id)
                if pending:
                    vector_error = "PendingVectorJobs"
                    failed = True
            except Exception as exc:
                vector_error = type(exc).__name__
                failed = True
        for mode in modes:
            if mode != "lexical" and vector_error:
                result["modes"][mode] = {"status":"not_ready","error_type":vector_error}
                continue
            retriever = RAGRetriever(repo,vector_index=index,mode=mode)
            report = evaluate_retrieval(lambda query: retriever.search(query,user_id=args.user_id),cases)
            report["status"] = "completed" if not report["queries_with_errors"] else "has_errors"
            failed |= bool(report["queries_with_errors"])
            result["modes"][mode] = report
    payload = json.dumps(result,ensure_ascii=False,indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True,exist_ok=True)
        args.output.write_text(payload + "\n",encoding="utf-8")
    print(json.dumps({**{key:value for key,value in result.items() if key != "modes"},
        "modes":{mode:{key:value for key,value in report.items() if key != "details"} for mode,report in result["modes"].items()}},ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
