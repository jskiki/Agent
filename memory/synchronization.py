"""同进程、同目标的记忆索引同步协调；不等待其他同步者，也不持有数据库事务。"""
from contextlib import contextmanager
from threading import Lock


class MemorySyncBusyError(RuntimeError):
    """同一索引目标已有同步者；请求未执行，待处理任务保持原状。"""


_ACTIVE_TARGETS = set()
_GUARD = Lock()
BUSY_MESSAGE = "该索引目标正在同步，请稍后重试；待处理任务已保留。"


@contextmanager
def synchronize_target(kind: str, target: str):
    # Target identities include the remote destination. Independent local databases
    # writing to the same destination must coordinate too.
    key = (kind, target)
    with _GUARD:
        if key in _ACTIVE_TARGETS:
            raise MemorySyncBusyError(BUSY_MESSAGE)
        _ACTIVE_TARGETS.add(key)
    try:
        yield
    finally:
        with _GUARD:
            _ACTIVE_TARGETS.remove(key)


def sync_after_write(index, *, user_id):
    """正文已提交后，忙碌只表示索引待处理，不能把已保存的记忆报告为写入失败。"""
    try:
        return index.sync_pending(user_id=user_id)
    except MemorySyncBusyError:
        return {"state": "busy", "synced": 0, "failed": 0, "message": BUSY_MESSAGE}
