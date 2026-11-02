"""SQLite 连接与事务边界；不依赖模型或记忆数据结构。"""

import sqlite3
import os
from contextlib import contextmanager
from pathlib import Path

from dotenv import dotenv_values


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class SQLiteStorageError(RuntimeError):
    """连接、读写或提交失败。"""


class SQLiteStore:
    """单线程连接，调用方负责关闭。相对路径始终基于项目根目录。"""

    def __init__(self, path: str | Path | None = None, *, read_only: bool = False):
        if type(read_only) is not bool:
            raise ValueError("read_only 必须是布尔值")
        self.read_only = read_only
        # 显式参数 > 进程环境 > 根目录 .env > 默认路径；不改写全局环境变量。
        if path is None:
            path = os.getenv("SQLITE_DB_PATH")
            if path is None:
                path = dotenv_values(PROJECT_ROOT / ".env").get("SQLITE_DB_PATH")
            if path is None:
                path = "data/memory.db"
        if not isinstance(path, (str, Path)) or not str(path).strip():
            raise ValueError("SQLite 数据库路径不能为空")
        self.path = ":memory:" if str(path) == ":memory:" else Path(path).expanduser()
        if read_only and self.path == ":memory:":
            raise ValueError("只读维护需要已有的 SQLite 文件")
        if self.path != ":memory:":
            if not self.path.is_absolute():
                self.path = PROJECT_ROOT / self.path
            self.path = self.path.resolve()
        try:
            if self.path != ":memory:" and not read_only:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            target = self.path.as_uri() + "?mode=ro" if read_only else str(self.path)
            self._connection = sqlite3.connect(target, isolation_level=None, uri=read_only)
            self._connection.row_factory = sqlite3.Row
        except (sqlite3.Error, OSError) as exc:
            raise SQLiteStorageError("无法打开 SQLite 数据库") from exc

    #保存一条记忆：1.保存记忆正文 2.保存事实历史 3.登记向量同步任务（更新向量索引），事务可以保证这些的一致性
    @contextmanager
    def transaction(self, *, write: bool = False):
        """写事务提前获取锁，保证读取后更新不会丢失其他连接的修改。"""
        if write and self.read_only:
            raise SQLiteStorageError("只读连接不接受写事务")
        try:
            nested = self._connection.in_transaction
        except sqlite3.Error as exc:
            raise SQLiteStorageError("SQLite 连接不可用") from exc
        # 在进入连接上下文前拒绝嵌套，避免误回滚调用方仍在使用的事务。
        if nested:
            raise SQLiteStorageError("不支持嵌套事务")
        try:
            with self._connection:
                self._connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield self._connection
        except sqlite3.Error as exc:
            raise SQLiteStorageError("SQLite 事务失败") from exc

    def close(self) -> None:
        try:
            self._connection.close()
        except sqlite3.Error as exc:
            raise SQLiteStorageError("关闭 SQLite 数据库失败") from exc

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
