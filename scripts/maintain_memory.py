"""记忆维护：默认只读预览；--apply 执行，--vectors/--graph 重试已登记目标。"""

import argparse
import json
from contextlib import ExitStack
from datetime import datetime

from infrastructure.embedding import EmbeddingConfig, HTTPEmbedding
from infrastructure.storage.neo4j_store import Neo4jConfig, Neo4jStore
from infrastructure.storage.qdrant_store import QdrantConfig, QdrantStore
from infrastructure.storage.sqlite_store import SQLiteStore, SQLiteStorageError
from memory.base import MemoryStorageError, normalize_time
from memory.graph_index import MemoryGraphIndex
from memory.maintenance import MemoryMaintenance
from memory.manager import MemoryManager
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.types.semantic import SemanticMemory
from memory.vector_index import MemoryVectorIndex


def bounded_limit(value):
    number = int(value)
    if not 1 <= number <= 100:
        raise argparse.ArgumentTypeError("limit 必须为 1 到 100")
    return number


def aware_time(value):
    try:
        return normalize_time(datetime.fromisoformat(value))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("before 必须为带时区的 ISO 时间") from exc


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    result.add_argument("--user-id", required=True)
    result.add_argument("--session-id", help="purge-turn 必须指定来源会话")
    result.add_argument("--db-path", help="SQLite 路径；省略时沿用 SQLITE_DB_PATH")
    commands = result.add_subparsers(dest="command", required=True)
    for name in ("cleanup", "sync", "forget", "purge-turn"):
        command = commands.add_parser(name)
        command.add_argument("--apply", action="store_true", help="实际执行；省略时只读预览")
        if name != "purge-turn":
            command.add_argument("--vectors", action="store_true", help="执行时连接 Qdrant/embedding 重试已有目标")
            command.add_argument("--graph", action="store_true", help="执行时连接 Neo4j 重试已有目标")
            command.add_argument("--limit", type=bounded_limit, default=100, help="每种类型清理/每个索引目标同步的批次上限")
        if name == "cleanup":
            command.add_argument("--before", type=aware_time, help="只清理该时间及以前已过期的记录，不能晚于当前时间")
            command.add_argument("--memory-type", choices=("episodic", "semantic"))
        elif name == "forget":
            command.add_argument("--memory-id", required=True)
            command.add_argument("--memory-type", choices=("episodic", "semantic"), required=True)
            command.add_argument("--purge-audit", action="store_true", help="同时清除事实历史及关联轮次候选原文，保留防重放标记")
        elif name == "purge-turn":
            command.add_argument("--turn-id", required=True, help="只清除候选台账，不删除已保存的长期事实")
    return result


def attach_indexes(manager, args, stack):
    """执行时才建立客户端；只附接已有目标，不建集合、不回填其他用户任务。"""
    errors = {}
    if args.vectors:
        try:
            embedding = stack.enter_context(HTTPEmbedding(EmbeddingConfig.from_env()))
            vectors = stack.enter_context(QdrantStore(QdrantConfig.from_env()))
            for name, service in (("episodic", manager.episodic_memory), ("semantic", manager.semantic_memory)):
                index = MemoryVectorIndex(service.repository, embedding, vectors, initialize=False)
                known = service.repository.index_inventory(user_id=manager.user_id)["vector"]
                if any(row["target"] == index.target for row in known):
                    service.vector_index = index
                elif any(row["pending"] for row in known):
                    errors[f"{name}.vector"] = "target_not_registered"
        except Exception as exc:
            errors["vector"] = type(exc).__name__
    if args.graph:
        try:
            graph = stack.enter_context(Neo4jStore(Neo4jConfig.from_env()))
            index = MemoryGraphIndex(manager.semantic_memory.repository, graph, initialize=False)
            known = manager.semantic_memory.repository.index_inventory(user_id=manager.user_id)["graph"]
            if any(row["target"] == index.target for row in known):
                manager.semantic_memory.graph_index = index
            elif any(row["pending"] for row in known):
                errors["semantic.graph"] = "target_not_registered"
        except Exception as exc:
            errors["graph"] = type(exc).__name__
    return errors


def main(argv=None):
    arguments = parser()
    args = arguments.parse_args(argv)
    if args.command == "purge-turn" and not args.session_id:
        arguments.error("purge-turn 必须通过 --session-id 指定来源会话")
    try:
        with ExitStack() as stack:
            sql = stack.enter_context(SQLiteStore(args.db_path, read_only=not args.apply))
            repositories = {name: MemoryRepository(sql, memory_type=name, initialize=args.apply)
                            for name in ("episodic", "semantic")}
            manager = MemoryManager(args.user_id, args.session_id or "maintenance",
                episodic_memory=EpisodicMemory(repositories["episodic"]),
                semantic_memory=SemanticMemory(repositories["semantic"]))
            maintenance = MemoryMaintenance(manager)
            report = dict(operation=args.command, dry_run=not args.apply, local={}, indexes={}, initialization_errors={})
            if args.command == "cleanup":
                report["local"] = maintenance.cleanup_expired(before=args.before, limit=args.limit,
                    memory_type=args.memory_type, apply=args.apply)
            elif args.command == "forget":
                report["local"] = maintenance.forget(args.memory_id, memory_type=args.memory_type,
                    purge_audit=args.purge_audit, apply=args.apply)
            elif args.command == "purge-turn":
                report["local"] = maintenance.purge_turn(args.turn_id, apply=args.apply)
            if args.command != "purge-turn":
                if args.apply and (args.vectors or args.graph):
                    report["initialization_errors"] = attach_indexes(manager, args, stack)
                report["indexes"] = maintenance.sync_indexes(limit=args.limit,
                    apply=args.apply and (args.command == "sync" or args.vectors or args.graph))
            failed = bool(report["initialization_errors"]) or any(
                value["state"] in ("error", "partial_failure") for value in report["indexes"].values())
            pending = any(value["pending_after"] for value in report["indexes"].values())
            report["status"] = "preview" if not args.apply else ("partial_failure" if failed else "pending" if pending else "completed")
            print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
            return 1 if failed else 0
    except (ValueError, MemoryStorageError, SQLiteStorageError) as exc:
        print(json.dumps(dict(status="error", operation=args.command, dry_run=not args.apply,
                              error_type=type(exc).__name__), ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
