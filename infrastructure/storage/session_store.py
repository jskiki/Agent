"""Scoped conversation history and durable submission receipts in SQLite.

Only public answers and tool receipts are stored; model reasoning stays in memory.
Connections belong to the caller and are never cached by browser sessions.
"""
import json
from datetime import datetime, timezone

from infrastructure.storage.sqlite_store import SQLiteStore


class SessionStore:
    def __init__(self, store: SQLiteStore):
        self.store = store
        with store.transaction(write=True) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS chat_sessions (
                user_id TEXT NOT NULL, session_id TEXT NOT NULL,
                title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, session_id))""")
            connection.execute("""CREATE TABLE IF NOT EXISTS chat_turns (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                visible INTEGER NOT NULL DEFAULT 1, payload TEXT NOT NULL,
                UNIQUE (user_id, session_id, turn_id))""")
            connection.execute("""CREATE INDEX IF NOT EXISTS chat_turns_scope
                ON chat_turns (user_id, session_id, sequence)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS report_task_shards (
                user_id TEXT NOT NULL, session_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                shard_id TEXT NOT NULL, shard_index INTEGER NOT NULL,
                status TEXT NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, session_id, turn_id, shard_id))""")
            connection.execute("""CREATE INDEX IF NOT EXISTS report_task_shards_turn
                ON report_task_shards (user_id, session_id, turn_id, shard_index, shard_id)""")

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _identity(value):
        if not isinstance(value, str) or not value.strip():
            raise ValueError("用户与会话 ID 不能为空")
        return value.strip()

    def ensure(self, user_id, session_id):
        user_id, session_id = self._identity(user_id), self._identity(session_id)
        now = self._now()
        with self.store.transaction(write=True) as connection:
            connection.execute("""INSERT OR IGNORE INTO chat_sessions
                VALUES (?, ?, ?, ?, ?)""", (user_id, session_id, "新会话", now, now))

    def sessions(self, user_id, *, limit=100):
        user_id = self._identity(user_id)
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 必须是正整数")
        with self.store.transaction() as connection:
            return [dict(row) for row in connection.execute("""SELECT s.*,
                (SELECT COUNT(*) FROM chat_turns t WHERE t.user_id=s.user_id
                 AND t.session_id=s.session_id AND t.visible=1) AS turn_count
                FROM chat_sessions s WHERE s.user_id=?
                ORDER BY s.updated_at DESC, s.session_id LIMIT ?""", (user_id, limit))]

    def turns(self, user_id, session_id):
        user_id, session_id = self._identity(user_id), self._identity(session_id)
        with self.store.transaction() as connection:
            return [(bool(row["visible"]), json.loads(row["payload"])) for row in connection.execute(
                """SELECT visible, payload FROM chat_turns WHERE user_id=? AND session_id=?
                   ORDER BY sequence""", (user_id, session_id))]

    def claim(self, user_id, session_id, record):
        """Atomically reserve before invoking any model or tool, across connections."""
        user_id, session_id = self._identity(user_id), self._identity(session_id)
        payload = json.dumps(record, ensure_ascii=False, allow_nan=False)
        now = self._now()
        with self.store.transaction(write=True) as connection:
            row = connection.execute("""SELECT payload FROM chat_turns
                WHERE user_id=? AND session_id=? AND turn_id=?""",
                (user_id, session_id, record["turn_id"])).fetchone()
            if row is not None:
                return False, json.loads(row["payload"])
            connection.execute("INSERT OR IGNORE INTO chat_sessions VALUES (?, ?, ?, ?, ?)",
                               (user_id, session_id, "新会话", now, now))
            count = connection.execute("""SELECT COUNT(*) FROM chat_turns
                WHERE user_id=? AND session_id=? AND visible=1""", (user_id, session_id)).fetchone()[0]
            connection.execute("""INSERT INTO chat_turns (user_id, session_id, turn_id, payload)
                VALUES (?, ?, ?, ?)""", (user_id, session_id, record["turn_id"], payload))
            if count == 0:
                connection.execute("UPDATE chat_sessions SET title=? WHERE user_id=? AND session_id=?",
                                   (record["prompt"][:60], user_id, session_id))
            connection.execute("UPDATE chat_sessions SET updated_at=? WHERE user_id=? AND session_id=?",
                               (now, user_id, session_id))
        return True, record

    def save(self, user_id, session_id, record):
        payload = json.dumps(record, ensure_ascii=False, allow_nan=False)
        with self.store.transaction(write=True) as connection:
            cursor = connection.execute("""UPDATE chat_turns SET payload=?
                WHERE user_id=? AND session_id=? AND turn_id=?""",
                (payload, self._identity(user_id), self._identity(session_id), record["turn_id"]))
            if cursor.rowcount != 1:
                raise ValueError("提交尚未登记")
            connection.execute("UPDATE chat_sessions SET updated_at=? WHERE user_id=? AND session_id=?",
                               (self._now(), user_id, session_id))

    def save_verification(self, user_id, session_id, turn_id, *, expected_id, verification, review=None):
        """审核/重验使用预期版本写入，不覆盖其他连接的新决定或回合内容。"""
        with self.store.transaction(write=True) as connection:
            scope = (self._identity(user_id), self._identity(session_id), self._identity(turn_id))
            row = connection.execute("SELECT payload FROM chat_turns WHERE user_id=? AND session_id=? AND turn_id=?", scope).fetchone()
            if row is None:
                raise ValueError("任务不存在")
            payload = json.loads(row["payload"])
            previous = payload.get("verification")
            if not previous or previous.get("id") != expected_id or payload.get("state") == "running":
                raise ValueError("验收记录已变化，请刷新页面后再操作")
            payload["verification"] = verification
            if review is not None:
                payload.setdefault("task_reviews", []).append(review)
            connection.execute("UPDATE chat_turns SET payload=? WHERE user_id=? AND session_id=? AND turn_id=?",
                (json.dumps(payload, ensure_ascii=False, allow_nan=False), *scope))
            connection.execute("UPDATE chat_sessions SET updated_at=? WHERE user_id=? AND session_id=?",
                               (self._now(), *scope[:2]))

    def clear(self, user_id, session_id):
        """Hide conversation while retaining receipts, so old writes cannot replay."""
        user_id, session_id = self._identity(user_id), self._identity(session_id)
        with self.store.transaction(write=True) as connection:
            connection.execute("UPDATE chat_turns SET visible=0 WHERE user_id=? AND session_id=?",
                               (user_id, session_id))
            connection.execute("""UPDATE chat_sessions SET title=?, updated_at=?
                WHERE user_id=? AND session_id=?""", ("新会话", self._now(), user_id, session_id))

    def load_shards(self, user_id, session_id, turn_id) -> dict[str, dict]:
        """读取指定报告任务已持久化的分片检查点，按 shard_index 排序。"""
        scope = (self._identity(user_id), self._identity(session_id), self._identity(turn_id))
        with self.store.transaction() as connection:
            rows = connection.execute("""SELECT shard_id, payload FROM report_task_shards
                WHERE user_id=? AND session_id=? AND turn_id=?
                ORDER BY shard_index, shard_id""", scope).fetchall()
        return {row["shard_id"]: json.loads(row["payload"]) for row in rows}

    def save_shard(self, user_id, session_id, turn_id, *, shard_id, shard_index, status, payload):
        """原子保存单个阅读分片检查点，用于并行 Map 进度追踪与断点续跑。"""
        user_id = self._identity(user_id)
        session_id = self._identity(session_id)
        turn_id = self._identity(turn_id)
        shard_id = self._identity(shard_id)
        if type(shard_index) is not int or shard_index < 0:
            raise ValueError("shard_index 必须是非负整数")
        if status not in ("pending", "completed", "failed"):
            raise ValueError("无效的分片状态")
        serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        now = self._now()
        with self.store.transaction(write=True) as connection:
            connection.execute("""INSERT INTO report_task_shards
                (user_id, session_id, turn_id, shard_id, shard_index, status, payload, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, session_id, turn_id, shard_id) DO UPDATE SET
                    shard_index=excluded.shard_index, status=excluded.status,
                    payload=excluded.payload, updated_at=excluded.updated_at""",
                (user_id, session_id, turn_id, shard_id, shard_index, status, serialized, now))
