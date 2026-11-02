"""使用临时 SQLite 和随机测试用户验证真实 Neo4j；不读写正式用户记忆。"""

import argparse
import tempfile
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from infrastructure.storage.neo4j_store import Neo4jConfig, Neo4jStore, Neo4jStorageError
from infrastructure.storage.sqlite_store import SQLiteStore
from memory import MemoryItem, MemoryUpdate, MemoryStorageError
from memory.graph_index import MemoryGraphIndex
from memory.repository import MemoryRepository
from memory.types.semantic import SemanticMemory


class GraphCheckError(RuntimeError):
    pass


def relation(database):
    return {"subject": {"key": "project.test", "name": "测试项目"}, "predicate": "使用",
            "object": {"key": database, "name": database}}


def require(condition, message):
    if not condition:
        raise GraphCheckError(message)


def live_check():
    # 不更改 .env；让网络失败尽早返回。
    config = replace(Neo4jConfig.from_env(), connection_timeout=10,
                     transaction_timeout=10, max_transaction_retry_time=1)
    prefix = "graph-check-" + str(uuid4())
    owned = []
    with tempfile.TemporaryDirectory() as directory, \
            SQLiteStore(Path(directory) / "memory.sqlite") as sql, Neo4jStore(config) as graph:
        repo = MemoryRepository(sql, memory_type="semantic")
        index = MemoryGraphIndex(repo, graph)
        memory = SemanticMemory(repo, graph_index=index)
        # 初次连接/约束初始化失败时，尚未尝试写入任何事实，无需误报清理失败。
        graph.ensure_schema()
        try:
            for user, database in ((prefix, "qdrant"), (prefix + "-other", "neo4j")):
                item = MemoryItem(user_id=user, memory_type="semantic", session_id="test",
                                  content=f"测试项目使用 {database}", source="真实图记忆检查脚本",
                                  metadata={"fact_key": "project.database", "relations": [relation(database)]})
                owned.append((item.id, user))
                memory.add(item)
                require(memory.last_graph_sync_report == {"synced": 1, "failed": 0},
                        "Live insert failed; inspect Neo4j connectivity, authentication and schema permissions")
            hits = memory.graph_search(user_id=prefix, subject_key="project.test")
            require(len(hits) == 1 and hits[0]["relation"]["object"]["key"] == "qdrant", "Live query/user isolation failed")
            require(memory.graph_search(user_id=prefix, object_key="neo4j") == [], "Other user's relation leaked")
            memory_id = owned[0][0]
            memory.update(memory_id, MemoryUpdate(content="测试项目使用 sqlite", source="检查脚本明确纠正",
                metadata={"fact_key": "project.database", "relations": [relation("sqlite")]}), user_id=prefix)
            require(memory.last_graph_sync_report == {"synced": 1, "failed": 0}, "Live update sync failed")
            require(memory.graph_search(user_id=prefix, object_key="qdrant") == [], "Old relation remained current")
            require(len(memory.graph_search(user_id=prefix, object_key="sqlite")) == 1, "New relation was not found")
            memory.delete(memory_id, user_id=prefix)
            require(memory.last_graph_sync_report == {"synced": 1, "failed": 0}, "Live delete sync failed")
            require(memory.graph_search(user_id=prefix, subject_key="project.test") == [], "Deleted fact was returned")
            print("Live insert, relation query, user isolation, correction and delete passed")
        finally:
            failures = []
            for memory_id, user in owned:
                try:
                    # 精确删除本脚本生成的用户+记忆，不清库、不删除全局约束。
                    graph.delete(memory_id=memory_id, user_id=user, target=index.target)
                except Neo4jStorageError:
                    failures.append((memory_id, user))
            if failures:
                print("Temporary graph cleanup failed; retry cleanup for these test records:", failures)
                raise GraphCheckError("Temporary graph cleanup needs retry")
            print("Temporary graph facts, relations and orphan entities removed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="显式启用真实 Neo4j 写入和清理检查")
    args = parser.parse_args()
    if not args.live:
        parser.error("真实检查需要 --live")
    try:
        live_check()
    except (GraphCheckError, Neo4jStorageError, MemoryStorageError, ValueError):
        # 不打印带凭证或原始数据的底层异常链。
        raise SystemExit("Graph memory check failed; verify Neo4j configuration/connectivity and any cleanup notice") from None


if __name__ == "__main__":
    main()
