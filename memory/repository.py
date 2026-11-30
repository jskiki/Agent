"""SQLite 记忆仓库：每次操作都限定用户与记忆类型。"""

import json
import hashlib
import re
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import get_args
from uuid import uuid4

from pydantic import ValidationError

from infrastructure.storage.sqlite_store import SQLiteStore, SQLiteStorageError
from memory.base import (
    MemoryItem, MemoryForgottenError, MemoryStorageError, MemoryType, MemoryUpdate, normalize_time, utc_now,
)
from memory.facts import FactConflictError, fact_attributes, normalize_fact_text
from memory.graph_schema import relations_for


class MemoryRepository:
    """不拥有传入的连接。普通读取隐藏过期记录，维护接口显式处理物理清理。"""

    def __init__(self, store: SQLiteStore, *, memory_type: MemoryType,
                 clock: Callable[[], datetime] = utc_now, initialize: bool = True):
        if memory_type not in get_args(MemoryType):
            raise ValueError("未知记忆类型")
        self.store, self.memory_type, self._clock = store, memory_type, clock
        if type(initialize) is not bool:
            raise ValueError("initialize 必须是布尔值")
        if not initialize:
            return  # CLI 预览以只读连接检查已有库，不建表、不回填历史或索引。
        with self._transaction(write=True) as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    session_id TEXT,
                    memory_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    importance REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    source TEXT,
                    metadata TEXT NOT NULL
                )
            """)
            connection.execute("""CREATE INDEX IF NOT EXISTS memories_user_type_time
                ON memories(user_id, memory_type, created_at DESC, id DESC)""")
            connection.execute("""CREATE INDEX IF NOT EXISTS memories_session_time
                ON memories(user_id, memory_type, session_id, created_at DESC, id DESC)""")
            connection.execute("""CREATE INDEX IF NOT EXISTS memories_expiry
                ON memories(user_id,memory_type,expires_at,id) WHERE expires_at IS NOT NULL""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_tombstones (
                memory_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,memory_type TEXT NOT NULL,deleted_at TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_vector_targets (
                target TEXT PRIMARY KEY, memory_type TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_vector_jobs (
                memory_id TEXT NOT NULL, target TEXT NOT NULL, user_id TEXT NOT NULL,
                memory_type TEXT NOT NULL, revision TEXT NOT NULL, action TEXT NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                PRIMARY KEY(memory_id, target))""")
            connection.execute("""CREATE INDEX IF NOT EXISTS memory_vector_pending
                ON memory_vector_jobs(target, state, memory_type)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_graph_targets (
                target TEXT PRIMARY KEY, memory_type TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_graph_jobs (
                memory_id TEXT NOT NULL, target TEXT NOT NULL, user_id TEXT NOT NULL,
                memory_type TEXT NOT NULL, revision TEXT NOT NULL, action TEXT NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                PRIMARY KEY(memory_id, target))""")
            connection.execute("""CREATE INDEX IF NOT EXISTS memory_graph_pending
                ON memory_graph_jobs(target, state, memory_type)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS semantic_facts (
                memory_id TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                fact_key TEXT, fingerprint TEXT NOT NULL)""")
            connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS semantic_fact_key
                ON semantic_facts(user_id, fact_key) WHERE fact_key IS NOT NULL""")
            connection.execute("""CREATE INDEX IF NOT EXISTS semantic_fact_fingerprint
                ON semantic_facts(user_id, fingerprint)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS semantic_history (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT NOT NULL,
                user_id TEXT NOT NULL, change_kind TEXT NOT NULL,
                recorded_at TEXT NOT NULL, snapshot TEXT NOT NULL)""")
            connection.execute("""CREATE INDEX IF NOT EXISTS semantic_history_owner
                ON semantic_history(user_id, memory_id, sequence DESC)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_consolidation_turns (
                user_id TEXT NOT NULL,session_id TEXT NOT NULL,turn_id TEXT NOT NULL,
                input_hash TEXT NOT NULL,state TEXT NOT NULL,error_type TEXT,
                created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
                PRIMARY KEY(user_id,session_id,turn_id))""")
            connection.execute("""CREATE TABLE IF NOT EXISTS memory_candidates (
                candidate_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,session_id TEXT NOT NULL,turn_id TEXT NOT NULL,
                payload TEXT NOT NULL,state TEXT NOT NULL,reason TEXT,memory_id TEXT,
                created_at TEXT NOT NULL,updated_at TEXT NOT NULL)""")
            connection.execute("""CREATE INDEX IF NOT EXISTS memory_candidates_owner
                ON memory_candidates(user_id,session_id,turn_id,created_at,candidate_id)""")
            if self.memory_type == "semantic":
                # 旧记录不猜测来源或合并，补建正文指纹与初始历史。
                for row in connection.execute("""SELECT m.* FROM memories m LEFT JOIN semantic_facts f
                    ON m.id=f.memory_id WHERE m.memory_type='semantic' AND f.memory_id IS NULL
                    AND NOT EXISTS (SELECT 1 FROM semantic_history h WHERE h.memory_id=m.id)""").fetchall():
                    item = self._decode(row)
                    fingerprint = hashlib.sha256(normalize_fact_text(item.content).encode()).hexdigest()
                    connection.execute("INSERT INTO semantic_facts VALUES (?, ?, NULL, ?)",
                                       [item.id, item.user_id, fingerprint])
                    self._record_fact_history(connection, item, "imported")

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            with self.store.transaction(write=write) as connection:
                yield connection
        except SQLiteStorageError as exc:
            raise MemoryStorageError("记忆存储操作失败") from exc

    @staticmethod
    def _identity(value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("用户、会话、记忆 ID 或查询不能为空")
        return value.strip()

    @staticmethod
    def _time(value: datetime) -> str:
        if not isinstance(value, datetime):
            raise ValueError("时间必须是带时区的 datetime")
        return normalize_time(value).isoformat(timespec="microseconds")

    def _scope(self, user_id):
        return (
            "user_id = ? AND memory_type = ? AND (expires_at IS NULL OR expires_at > ?)",
            [self._identity(user_id), self.memory_type, self._time(self._clock())],
        )

    @staticmethod
    def _decode(row) -> MemoryItem:
        try:
            values = dict(row)
            values["metadata"] = json.loads(values["metadata"])
            return MemoryItem.model_validate(values)
        except (ValidationError, ValueError, TypeError) as exc:
            raise MemoryStorageError("数据库中的记忆记录无效") from exc

    @classmethod
    def _encode(cls, item):
        values = item.model_dump()
        for name in ("created_at", "updated_at", "expires_at"):
            if values[name] is not None:
                values[name] = cls._time(values[name])
        values["metadata"] = json.dumps(values["metadata"], ensure_ascii=False, allow_nan=False)
        return values

    def add(self, item: MemoryItem) -> str:
        with self._transaction(write=True) as connection:
            return self._insert(item, connection)

    def _insert(self, item: MemoryItem, connection) -> str:
        """仅供仓库内部事务使用，允许候选状态与记忆、历史、索引任务原子提交。"""
        # model_construct/model_copy 及嵌套 metadata 可能绕过初次校验。
        item = MemoryItem.model_validate(item.model_dump())
        if item.memory_type != self.memory_type:
            raise ValueError(f"仓库只接收 {self.memory_type} 类型")
        if connection.execute("SELECT 1 FROM memory_tombstones WHERE memory_id=?", [item.id]).fetchone():
            raise MemoryForgottenError("此记忆 ID 已被维护清除；新的明确记录应使用新的 ID")
        values = self._encode(item)
        if self.memory_type == "semantic":
            return self._add_fact(item, connection=connection)
        try:
            connection.execute("""INSERT INTO memories
                    (id, user_id, session_id, memory_type, content, importance,
                     created_at, updated_at, expires_at, source, metadata)
                    VALUES (:id, :user_id, :session_id, :memory_type, :content, :importance,
                            :created_at, :updated_at, :expires_at, :source, :metadata)""", values)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                raise ValueError("记忆 ID 已存在") from exc
            raise
        self._queue(connection, item.id, item.user_id, "upsert")
        return item.id

    def get(self, memory_id: str, *, user_id: str) -> MemoryItem | None:
        memory_id = self._identity(memory_id)
        scope, args = self._scope(user_id)
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT * FROM memories WHERE {scope} AND id = ?", args + [memory_id],
            ).fetchone()
            return self._decode(row) if row else None

    def search(self, query: str, *, user_id: str, session_id: str | None = None,
               limit: int = 5) -> list[MemoryItem]:
        return self._select(user_id=user_id, session_id=session_id, limit=limit,
                            query=self._identity(query))

    def recent(self, *, user_id: str, session_id: str | None = None, limit: int = 5,
               since: datetime | None = None, until: datetime | None = None) -> list[MemoryItem]:
        """按创建时间倒序；时间范围为 [since, until)。"""
        return self._select(user_id=user_id, session_id=session_id, limit=limit,
                            since=since, until=until)

    def _select(self, *, user_id, session_id, limit, query=None, since=None, until=None):
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        scope, args = self._scope(user_id)
        if session_id is not None:
            scope += " AND session_id = ?"
            args.append(self._identity(session_id))
        start = self._time(since) if since is not None else None
        end = self._time(until) if until is not None else None
        if start is not None and end is not None and start >= end:
            raise ValueError("since 必须早于 until")
        for value, clause in ((start, " AND created_at >= ?"), (end, " AND created_at < ?")):
            if value is not None:
                scope += clause
                args.append(value)
        with self._transaction() as connection:
            # SQLite 内置 lower 对 Unicode 支持有限，用 casefold 保持与工作记忆一致。
            if query is not None:
                connection.create_function("memory_casefold", 1, str.casefold)
                haystack = "memory_casefold(content || ' ' || COALESCE(json_extract(metadata, '$.fact_key'), ''))"
                raw_tokens = [tok.casefold() for tok in re.split(r"[\s,，。；;、/|]+", query.strip()) if tok]
                tokens = list(dict.fromkeys(raw_tokens))[:16]
                if not tokens:
                    tokens = [query.casefold()]
                # 优先精确子串或多词全命中（AND）；若多词无交集则退回按命中词数排序（OR）。
                and_clause = " AND ".join(f"instr({haystack}, ?) > 0" for _ in tokens)
                rows = connection.execute(
                    f"SELECT * FROM memories WHERE {scope} AND ({and_clause}) ORDER BY created_at DESC, id DESC LIMIT ?",
                    args + tokens + [limit],
                ).fetchall()
                if not rows and len(tokens) >= 2:
                    or_tokens = [tok for tok in tokens if len(tok) >= 2]
                    if or_tokens:
                        or_clause = " OR ".join(f"instr({haystack}, ?) > 0" for _ in or_tokens)
                        score_expr = " + ".join(f"(instr({haystack}, ?) > 0)" for _ in or_tokens)
                        rows = connection.execute(
                            f"SELECT * FROM memories WHERE {scope} AND ({or_clause}) "
                            f"ORDER BY ({score_expr}) DESC, created_at DESC, id DESC LIMIT ?",
                            args + or_tokens + or_tokens + [limit],
                        ).fetchall()
                return [self._decode(row) for row in rows]
            rows = connection.execute(
                f"SELECT * FROM memories WHERE {scope} ORDER BY created_at DESC, id DESC LIMIT ?",
                args + [limit],
            ).fetchall()
            return [self._decode(row) for row in rows]

    def update(self, memory_id: str, changes: MemoryUpdate, *, user_id: str,
               expected_updated_at: str | None = None) -> bool:
        memory_id = self._identity(memory_id)
        changes = MemoryUpdate.model_validate(changes.model_dump(exclude_unset=True))
        scope, args = self._scope(user_id)
        with self._transaction(write=True) as connection:
            row = connection.execute(
                f"SELECT * FROM memories WHERE {scope} AND id = ?", args + [memory_id],
            ).fetchone()
            if row is None:
                return False
            if expected_updated_at is not None and self._decode(row).model_dump(mode="json")["updated_at"] != expected_updated_at:
                raise ValueError("这条记忆已被其他操作修改，请刷新后重新编辑")
            values = self._decode(row).model_dump()
            values.update(changes.model_dump(exclude_unset=True))
            values["updated_at"] = self._clock()
            updated = self._encode(MemoryItem.model_validate(values))
            if self.memory_type == "semantic":
                new_item = MemoryItem.model_validate(values)
                old_item = self._decode(row)
                content_changed = normalize_fact_text(new_item.content) != normalize_fact_text(old_item.content)
                old_relations, new_relations = relations_for(old_item), relations_for(new_item)
                if content_changed and old_relations and (
                    "metadata" not in changes.model_fields_set or "relations" not in new_item.metadata
                ):
                    raise ValueError("纠正带关系的事实必须在 metadata 中明确替换 relations，或设置 [] 清除")
                if (content_changed or old_relations != new_relations) and (
                    "source" not in changes.model_fields_set or changes.source is None
                ):
                    raise ValueError("纠正事实正文或关系必须同时提供新的 source，说明本次纠正的来源")
                key, fingerprint = fact_attributes(new_item)
                previous_key = connection.execute("SELECT fact_key FROM semantic_facts WHERE memory_id=?",
                                                  [memory_id]).fetchone()["fact_key"]
                if key != previous_key:
                    raise ValueError("更新不能改变 fact_key；需要时创建另一条事实")
                if key is None:
                    scope, scope_args = self._scope(user_id)
                    scope = scope.replace("user_id", "m.user_id")
                    duplicate = connection.execute(f"""SELECT m.id FROM memories m JOIN semantic_facts f
                        ON m.id=f.memory_id WHERE {scope} AND f.fact_key IS NULL
                        AND f.fingerprint=? AND m.id<>?""", scope_args + [fingerprint, memory_id]).fetchone()
                    if duplicate:
                        raise ValueError("更新后的正文与已有事实重复，请使用已有事实")
                connection.execute("UPDATE semantic_facts SET fingerprint=? WHERE memory_id=?", [fingerprint, memory_id])
                self._record_fact_history(connection, new_item, "updated")
            connection.execute("""UPDATE memories SET content = :content, importance = :importance,
                updated_at = :updated_at, expires_at = :expires_at, source = :source,
                metadata = :metadata WHERE id = :id AND user_id = :user_id
                AND memory_type = :memory_type""", updated)
            self._queue(connection, memory_id, updated["user_id"], "upsert")
            return True

    def delete(self, memory_id: str, *, user_id: str) -> bool:
        """长期记忆删除共用显式遗忘规则，默认保留事实历史。"""
        if self.memory_type in ("semantic", "episodic"):
            return bool(self.forget(memory_id, user_id=user_id, apply=True)["deleted"])
        memory_id = self._identity(memory_id)
        scope, args = self._scope(user_id)
        with self._transaction(write=True) as connection:
            deleted = connection.execute(
                f"DELETE FROM memories WHERE {scope} AND id = ?", args + [memory_id],
            ).rowcount > 0
            if deleted:
                self._queue(connection, memory_id, args[0], "delete")
            return deleted

    def _record_fact_history(self, connection, item, kind):
        connection.execute("""INSERT INTO semantic_history
            (memory_id,user_id,change_kind,recorded_at,snapshot) VALUES (?,?,?,?,?)""",
            [item.id, item.user_id, kind, self._time(self._clock()), item.model_dump_json()])

    def _add_fact(self, item: MemoryItem, *, connection=None) -> str:
        key, fingerprint = fact_attributes(item)
        scope, args = self._scope(item.user_id)
        scope = scope.replace("user_id", "m.user_id")
        with (nullcontext(connection) if connection is not None else self._transaction(write=True)) as connection:
            # 到期的 key 可用于新事实，旧记录和历史不被复活。
            expired = connection.execute("""SELECT m.id FROM memories m JOIN semantic_facts f
                ON m.id=f.memory_id WHERE m.user_id=? AND m.memory_type='semantic'
                AND m.expires_at IS NOT NULL AND m.expires_at<=?""", [item.user_id, self._time(self._clock())]).fetchall()
            for row in expired:
                connection.execute("DELETE FROM semantic_facts WHERE memory_id=?", [row["id"]])
                self._queue(connection, row["id"], item.user_id, "delete")
            collision = connection.execute("SELECT user_id FROM memories WHERE id=?", [item.id]).fetchone()
            if collision is not None:
                raise ValueError("记忆 ID 已存在")
            criterion = "f.fact_key=?" if key is not None else "f.fact_key IS NULL AND f.fingerprint=?"
            row = connection.execute(f"""SELECT m.* FROM memories m JOIN semantic_facts f
                ON m.id=f.memory_id WHERE {scope} AND {criterion} ORDER BY m.created_at, m.id LIMIT 1""",
                args + [key if key is not None else fingerprint]).fetchone()
            if row is not None:
                current = self._decode(row)
                if normalize_fact_text(current.content) != normalize_fact_text(item.content):
                    raise FactConflictError(
                        f"相同 fact_key 已有不同事实（existing_memory_id={current.id}）；请用 update 明确纠正并保留 fact_key",
                        existing_memory_id=current.id, fact_key=key,
                    )
                if "relations" in item.metadata and relations_for(current) != relations_for(item):
                    raise FactConflictError(
                        f"已有事实的关系不同（existing_memory_id={current.id}）；请用 update 明确纠正关系并保留 fact_key",
                        existing_memory_id=current.id, fact_key=key,
                    )
                # 重复观察不改正文、创建时间或 TTL；记录新来源与来源会话。
                snapshot = MemoryItem.model_validate({**item.model_dump(), "id": current.id})
                self._record_fact_history(connection, snapshot, "observed")
                return current.id
            values = self._encode(item)
            connection.execute("""INSERT INTO memories
                (id,user_id,session_id,memory_type,content,importance,created_at,updated_at,expires_at,source,metadata)
                VALUES (:id,:user_id,:session_id,:memory_type,:content,:importance,:created_at,:updated_at,:expires_at,:source,:metadata)""", values)
            connection.execute("INSERT INTO semantic_facts VALUES (?,?,?,?)", [item.id,item.user_id,key,fingerprint])
            self._record_fact_history(connection, item, "added")
            self._queue(connection, item.id, item.user_id, "upsert")
            return item.id

    def fact_history(self, memory_id: str, *, user_id: str, limit=20) -> list[dict]:
        if self.memory_type != "semantic":
            raise ValueError("只有语义记忆支持事实历史")
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        with self._transaction() as connection:
            rows = connection.execute("""SELECT * FROM semantic_history WHERE memory_id=? AND user_id=?
                ORDER BY sequence DESC LIMIT ?""", [self._identity(memory_id), self._identity(user_id),limit]).fetchall()
            try:
                return [{"sequence": row["sequence"], "change_kind": row["change_kind"],
                         "recorded_at": row["recorded_at"],
                         "memory": MemoryItem.model_validate_json(row["snapshot"]).model_dump(mode="json")} for row in rows]
            except (ValueError, TypeError) as exc:
                raise MemoryStorageError("事实历史记录无效") from exc

    def facts_by_keys(self, keys: tuple[str, ...], *, user_id: str, limit=5) -> list[MemoryItem]:
        """按显式 key 顺序读取有效事实；用于通用偏好，不要求向量索引成功。"""
        if self.memory_type != "semantic" or type(limit) is not int or limit <= 0:
            raise ValueError("偏好读取只支持 semantic，limit 必须是正整数")
        normalized = tuple(normalize_fact_text(self._identity(key)) for key in keys)
        scope, args = self._scope(user_id)
        scope = scope.replace("user_id", "m.user_id")
        results, seen = [], set()
        with self._transaction() as connection:
            for key in normalized:
                if key in seen:
                    continue
                seen.add(key)
                row = connection.execute(f"""SELECT m.* FROM memories m JOIN semantic_facts f
                    ON m.id=f.memory_id WHERE {scope} AND f.fact_key=?""", args + [key]).fetchone()
                if row is not None:
                    results.append(self._decode(row))
                    if len(results) >= limit:
                        break
        return results

    def _queue(self, connection, memory_id, user_id, action):
        """与正文修改处于同一事务；删除保留任务作为 tombstone。"""
        # 表名来自固定白名单，用户参数只能作为 SQL 参数传入。
        counts = {"vector": 0, "graph": 0}
        for kind in ("vector", "graph"):
            targets = connection.execute(f"SELECT target FROM memory_{kind}_targets WHERE memory_type = ?",
                                         [self.memory_type]).fetchall()
            for target in targets:
                previous = connection.execute(f"SELECT action,user_id FROM memory_{kind}_jobs WHERE memory_id=? AND target=?",
                                              [memory_id, target["target"]]).fetchone()
                if previous is not None and previous["user_id"] != user_id:
                    raise MemoryStorageError("索引任务身份不一致，不能覆盖其他用户任务")
                if action == "delete" and previous is not None and previous["action"] == "delete":
                    continue  # 已排队或已完成的删除不能因重复维护而重置 revision 和尝试次数。
                connection.execute(f"""INSERT INTO memory_{kind}_jobs
                (memory_id, target, user_id, memory_type, revision, action, state)
                VALUES (?, ?, ?, ?, ?, ?, 'pending')
                ON CONFLICT(memory_id, target) DO UPDATE SET
                user_id=excluded.user_id, memory_type=excluded.memory_type,
                revision=excluded.revision, action=excluded.action, state='pending', attempts=0, last_error=NULL""",
                    [memory_id, target["target"], user_id, self.memory_type, str(uuid4()), action])
                counts[kind] += 1
        return counts

    @staticmethod
    def _maintenance_options(apply, limit=100):
        if type(apply) is not bool:
            raise ValueError("apply 必须是布尔值")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("维护 limit 必须为 1 到 100 的整数")

    def _long_term_only(self):
        if self.memory_type not in ("semantic", "episodic"):
            raise ValueError("维护仓库只处理 semantic 或 episodic")

    def _remove_for_maintenance(self, connection, row, *, preserve_history):
        memory_id, user_id = row["id"], row["user_id"]
        if self.memory_type == "semantic":
            if preserve_history:
                self._record_fact_history(connection, self._decode(row), "expired" if row["expires_at"] and
                    row["expires_at"] <= self._time(self._clock()) else "deleted")
            connection.execute("DELETE FROM semantic_facts WHERE memory_id=? AND user_id=?", [memory_id, user_id])
        connection.execute("DELETE FROM memories WHERE id=? AND user_id=? AND memory_type=?",
                           [memory_id, user_id, self.memory_type])
        connection.execute("INSERT OR IGNORE INTO memory_tombstones VALUES (?,?,?,?)",
                           [memory_id, user_id, self.memory_type, self._time(self._clock())])
        return self._queue(connection, memory_id, user_id, "delete")

    def cleanup_expired(self, *, user_id, before=None, limit=100, apply=False, _connection=None):
        """只清理指定用户已过期的正文；历史与候选保留，删除任务原子入队。"""
        self._long_term_only()
        self._maintenance_options(apply, limit)
        user_id = self._identity(user_id)
        now = self._time(self._clock())
        cutoff = self._time(before) if before is not None else now
        if cutoff > now:
            raise ValueError("不能清理未来才过期的记忆")
        # facade 提供同库事务时，各类型批次共同提交或回滚。
        with (nullcontext(_connection) if _connection is not None else self._transaction(write=apply)) as connection:
            rows = connection.execute("""SELECT * FROM memories WHERE user_id=? AND memory_type=?
                AND expires_at IS NOT NULL AND expires_at<=? ORDER BY expires_at,id LIMIT ?""",
                [user_id, self.memory_type, cutoff, limit + 1]).fetchall()
            selected, more = rows[:limit], len(rows) > limit
            counts = {"vector": 0, "graph": 0}
            if apply:
                for row in selected:
                    queued = self._remove_for_maintenance(connection, row, preserve_history=True)
                    for kind in counts:
                        counts[kind] += queued[kind]
            return dict(memory_type=self.memory_type, cutoff=cutoff, dry_run=not apply,
                        memory_ids=[row["id"] for row in selected], selected=len(selected),
                        deleted=len(selected) if apply else 0, has_more=more, queued=counts)

    def _purge_turn(self, connection, *, user_id, session_id, turn_id):
        args = [user_id, session_id, turn_id]
        removed = connection.execute("DELETE FROM memory_candidates WHERE user_id=? AND session_id=? AND turn_id=?", args).rowcount
        changed = connection.execute("""UPDATE memory_consolidation_turns SET state='forgotten',error_type=NULL,updated_at=?
            WHERE user_id=? AND session_id=? AND turn_id=? AND state<>'forgotten'""",
            [self._time(self._clock()), *args]).rowcount
        return removed, changed

    def purge_turn(self, *, user_id, session_id, turn_id, apply=False):
        """清除一轮候选原文；保留防重放收据，不删除该轮已保存的长期事实。"""
        self._long_term_only()
        self._maintenance_options(apply)
        args = [self._identity(value) for value in (user_id, session_id, turn_id)]
        with self._transaction(write=apply) as connection:
            turn = connection.execute("SELECT state FROM memory_consolidation_turns WHERE user_id=? AND session_id=? AND turn_id=?", args).fetchone()
            count = connection.execute("SELECT COUNT(*) FROM memory_candidates WHERE user_id=? AND session_id=? AND turn_id=?", args).fetchone()[0]
            removed, marked = self._purge_turn(connection, user_id=args[0], session_id=args[1], turn_id=args[2]) if apply else (0, 0)
            return dict(dry_run=not apply, found=turn is not None, candidate_rows=count, candidates_deleted=removed, turns_marked=marked)

    def forget(self, memory_id, *, user_id, purge_audit=False, apply=False):
        """遗忘长期记忆并清除关联轮次候选；purge_audit 单独控制事实历史。"""
        self._long_term_only()
        self._maintenance_options(apply)
        if type(purge_audit) is not bool:
            raise ValueError("purge_audit 必须是布尔值")
        memory_id, user_id = self._identity(memory_id), self._identity(user_id)
        with self._transaction(write=apply) as connection:
            row = connection.execute("SELECT * FROM memories WHERE id=?", [memory_id]).fetchone()
            if row is not None and (row["user_id"] != user_id or row["memory_type"] != self.memory_type):
                row = None
                owned = False
                history, turns = 0, []
            else:
                history = connection.execute("SELECT COUNT(*) FROM semantic_history WHERE memory_id=? AND user_id=?",
                    [memory_id, user_id]).fetchone()[0] if self.memory_type == "semantic" else 0
                # 关联候选属于整轮输入；清除相关轮次全部候选，避免另一候选保留同一用户原文。
                turns = connection.execute("""SELECT DISTINCT session_id,turn_id FROM memory_candidates
                    WHERE memory_id=? AND user_id=?""", [memory_id, user_id]).fetchall()
                marker = None
                if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_tombstones'").fetchone():
                    marker = connection.execute("SELECT 1 FROM memory_tombstones WHERE memory_id=? AND user_id=? AND memory_type=?",
                        [memory_id, user_id, self.memory_type]).fetchone()
                jobs = any(connection.execute(f"SELECT 1 FROM memory_{kind}_jobs WHERE memory_id=? AND user_id=? AND memory_type=?",
                    [memory_id, user_id, self.memory_type]).fetchone() for kind in ("vector", "graph"))
                owned = row is not None or history > 0 or marker is not None or jobs
                # 无正文时，候选本身只有 memory_id；通过 payload 类型核实归属。
                if not owned and turns:
                    payloads = connection.execute("SELECT payload FROM memory_candidates WHERE memory_id=? AND user_id=?", [memory_id, user_id]).fetchall()
                    try:
                        owned = any(json.loads(value[0]).get("kind") == self.memory_type for value in payloads)
                    except (ValueError, TypeError, AttributeError) as exc:
                        raise MemoryStorageError("候选台账格式无效") from exc
                if not owned:
                    history, turns = 0, []
            candidate_rows = sum(connection.execute("SELECT COUNT(*) FROM memory_candidates WHERE user_id=? AND session_id=? AND turn_id=?",
                [user_id, turn["session_id"], turn["turn_id"]]).fetchone()[0] for turn in turns)
            queued, removed_candidates, marked = {"vector": 0, "graph": 0}, 0, 0
            if apply and owned:
                if row is not None:
                    queued = self._remove_for_maintenance(connection, row, preserve_history=not purge_audit)
                else:
                    connection.execute("INSERT OR IGNORE INTO memory_tombstones VALUES (?,?,?,?)",
                        [memory_id, user_id, self.memory_type, self._time(self._clock())])
                    queued = self._queue(connection, memory_id, user_id, "delete")
                if purge_audit:
                    connection.execute("DELETE FROM semantic_history WHERE memory_id=? AND user_id=?", [memory_id, user_id])
                # Forgetting the candidate evidence is independent of fact-history retention.
                for turn in turns:
                    removed, changed = self._purge_turn(connection, user_id=user_id, session_id=turn["session_id"], turn_id=turn["turn_id"])
                    removed_candidates += removed
                    marked += changed
            return dict(memory_id=memory_id, memory_type=self.memory_type, dry_run=not apply, found=bool(owned),
                        selected=int(row is not None), deleted=int(apply and row is not None), purge_audit=purge_audit,
                        history_rows=history if purge_audit else 0, history_deleted=history if apply and purge_audit else 0,
                        candidate_rows=candidate_rows, candidates_deleted=removed_candidates, turns_marked=marked, queued=queued)

    def index_inventory(self, *, user_id):
        """只读统计，包括未被当前应用实例配置的旧目标；不回显端点或凭证。"""
        self._long_term_only()
        user_id = self._identity(user_id)
        with self._transaction() as connection:
            result = {}
            for kind in ("vector", "graph"):
                targets = connection.execute(f"""SELECT t.target,
                    SUM(CASE WHEN j.state='pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN j.state='pending' AND j.last_error IS NOT NULL THEN 1 ELSE 0 END) AS failed_pending,
                    SUM(CASE WHEN j.state='synced' THEN 1 ELSE 0 END) AS synced
                    FROM memory_{kind}_targets t LEFT JOIN memory_{kind}_jobs j
                    ON j.target=t.target AND j.user_id=? AND j.memory_type=?
                    WHERE t.memory_type=? GROUP BY t.target ORDER BY t.target""",
                    [user_id, self.memory_type, self.memory_type]).fetchall()
                result[kind] = [dict(target=row["target"], pending=row["pending"], failed_pending=row["failed_pending"], synced=row["synced"]) for row in targets]
            return result

    def register_graph_target(self, target: str):
        if self.memory_type != "semantic":
            raise ValueError("只有 semantic 支持图索引")
        target = self._identity(target)
        with self._transaction(write=True) as connection:
            connection.execute("INSERT OR IGNORE INTO memory_graph_targets VALUES (?, 'semantic')", [target])
            for row in connection.execute("SELECT id,user_id FROM memories WHERE memory_type='semantic'").fetchall():
                connection.execute("""INSERT OR IGNORE INTO memory_graph_jobs
                    (memory_id,target,user_id,memory_type,revision,action,state)
                    VALUES (?,?,?,'semantic',?,'upsert','pending')""",
                    [row["id"], target, row["user_id"], str(uuid4())])

    def pending_graph_jobs(self, target: str, *, user_id: str, limit=100):
        if self.memory_type != "semantic" or type(limit) is not int or limit <= 0:
            raise ValueError("图索引只支持 semantic，limit 必须是正整数")
        with self._transaction() as connection:
            return [dict(row) for row in connection.execute("""SELECT * FROM memory_graph_jobs
                WHERE target=? AND user_id=? AND memory_type='semantic' AND state='pending'
                ORDER BY attempts,memory_id LIMIT ?""",
                [self._identity(target), self._identity(user_id), limit]).fetchall()]

    def finish_graph_job(self, job: dict, *, error: str | None = None):
        with self._transaction(write=True) as connection:
            updated = connection.execute("""UPDATE memory_graph_jobs SET state=?,attempts=attempts+1,last_error=?
                WHERE memory_id=? AND target=? AND user_id=? AND memory_type='semantic' AND revision=?""",
                ["pending" if error else "synced", error, job["memory_id"], job["target"],
                 job["user_id"], job["revision"]])
            return updated.rowcount == 1

    def graph_revision_is_current(self, memory_id, *, user_id, target, revision):
        with self._transaction() as connection:
            return connection.execute("""SELECT 1 FROM memory_graph_jobs WHERE
                memory_id=? AND user_id=? AND memory_type='semantic' AND target=? AND revision=?
                AND action='upsert' AND state='synced'""",
                [memory_id, self._identity(user_id), self._identity(target), revision]).fetchone() is not None

    def graph_job_status(self, memory_id: str, *, user_id: str, target: str):
        with self._transaction() as connection:
            row = connection.execute("""SELECT action,state,attempts,last_error FROM memory_graph_jobs
                WHERE memory_id=? AND user_id=? AND memory_type='semantic' AND target=?""",
                [self._identity(memory_id), self._identity(user_id), self._identity(target)]).fetchone()
            return dict(row) if row else None

    def register_vector_target(self, target: str):
        """注册持久化索引目标，并为已有正文生成任务。重复注册不重置完成状态。"""
        target = self._identity(target)
        with self._transaction(write=True) as connection:
            old = connection.execute("SELECT memory_type FROM memory_vector_targets WHERE target=?", [target]).fetchone()
            if old and old["memory_type"] != self.memory_type:
                raise ValueError("索引目标的记忆类型不匹配")
            connection.execute("INSERT OR IGNORE INTO memory_vector_targets VALUES (?, ?)", [target, self.memory_type])
            for row in connection.execute("SELECT id, user_id FROM memories WHERE memory_type=?", [self.memory_type]).fetchall():
                connection.execute("""INSERT OR IGNORE INTO memory_vector_jobs
                    (memory_id, target, user_id, memory_type, revision, action, state)
                    VALUES (?, ?, ?, ?, ?, 'upsert', 'pending')""",
                    [row["id"], target, row["user_id"], self.memory_type, str(uuid4())])

    def pending_vector_jobs(self, target: str, *, user_id: str, limit=100):
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        with self._transaction() as connection:
            return [dict(row) for row in connection.execute("""SELECT * FROM memory_vector_jobs
                WHERE target=? AND user_id=? AND memory_type=? AND state='pending'
                ORDER BY attempts, memory_id LIMIT ?""",
                [self._identity(target), self._identity(user_id), self.memory_type, limit]).fetchall()]

    def finish_vector_job(self, job: dict, *, error: str | None = None):
        """版本匹配才标记成功；服务失败保留 pending，重启后仍可重试。"""
        with self._transaction(write=True) as connection:
            updated = connection.execute("""UPDATE memory_vector_jobs SET state=?, attempts=attempts+1, last_error=?
                WHERE memory_id=? AND target=? AND user_id=? AND memory_type=? AND revision=?""",
                ["pending" if error else "synced", error, job["memory_id"], job["target"],
                 job["user_id"], self.memory_type, job["revision"]])
            return updated.rowcount == 1

    def vector_revision_is_current(self, memory_id, *, user_id, target, revision):
        with self._transaction() as connection:
            return connection.execute("""SELECT 1 FROM memory_vector_jobs WHERE
                memory_id=? AND user_id=? AND memory_type=? AND target=? AND revision=?
                AND action='upsert' AND state='synced'""",
                [memory_id, self._identity(user_id), self.memory_type, target, revision]).fetchone() is not None

    def vector_job_status(self, memory_id: str, *, user_id: str, target: str):
        """返回单条记录在指定目标中的真实同步状态，包括删除任务。"""
        with self._transaction() as connection:
            row = connection.execute("""SELECT action, state, attempts, last_error
                FROM memory_vector_jobs WHERE memory_id=? AND user_id=? AND memory_type=? AND target=?""",
                [self._identity(memory_id), self._identity(user_id), self.memory_type, self._identity(target)]).fetchone()
            return dict(row) if row else None
