"""单进程工作记忆。TTL 从创建时间计算，读取不会延长寿命。"""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from memory.base import (
    BaseMemory, MemoryItem, MemorySearchResult, MemoryUpdate, normalize_time, utc_now,
)
from memory.config import MemoryConfig


class WorkingMemory(BaseMemory):
    """按用户和会话隔离；单线程使用，返回副本避免元数据被外部修改。"""

    def __init__(self, config: MemoryConfig | None = None, *, clock: Callable[[], datetime] = utc_now):
        self.config = config or MemoryConfig()
        if "working" not in self.config.enabled_types:
            raise ValueError("配置未启用 working")
        #获取当前时间的函数，默认使用 utc_now
        self._clock = clock
        #真正保存记录的字典
        self._items: dict[str, MemoryItem] = {}
        # Wire protocol data stays separate from searchable/displayable memory records.
        self._reasoning: dict[str, str] = {}

    def _now(self) -> datetime:
        now = normalize_time(self._clock())
        if now is None:
            raise ValueError("clock 必须返回带时区的时间")
        return now

    @staticmethod
    def _identity(value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("用户、会话或记忆 ID 不能为空")
        return value.strip()

    @staticmethod
    def _limit(limit: int) -> None:
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
    #清理过期的记忆，删除 expires_at 小于等于当前时间的记录
    def _cleanup(self) -> None:
        now = self._now()
        for key, item in list(self._items.items()):
            if item.expires_at <= now:
                del self._items[key]
                self._reasoning.pop(key, None)
    #校验记忆并设置到期时间
    def _prepare(self, item: MemoryItem) -> MemoryItem:
        values = item.model_dump()
        if item.memory_type != "working":
            raise ValueError("WorkingMemory 只接收 working 类型")
        maximum = item.created_at + timedelta(seconds=self.config.working_ttl_seconds)
        values["expires_at"] = min(item.expires_at, maximum) if item.expires_at else maximum
        prepared = MemoryItem.model_validate(values)
        if prepared.created_at > self._now() or prepared.expires_at <= self._now():
            raise ValueError("不能添加未来创建或已经过期的工作记忆")
        return prepared
    #筛选指定用户、指定会话的记录，按创建时间排列，超过容量后删除最旧的消息
    def _trim(self, user_id: str, session_id: str) -> None:
        items = sorted(
            (i for i in self._items.values() if i.user_id == user_id and i.session_id == session_id),
            key=lambda i: i.created_at,
        )
        for item in items[:max(0, len(items) - self.config.working_max_items)]:
            del self._items[item.id]
            self._reasoning.pop(item.id, None)

    #校验并保存单条记录，随后处理容量限制
    def add(self, item: MemoryItem) -> str:
        self._cleanup()
        prepared = self._prepare(item)
        if prepared.id in self._items:
            raise ValueError("记忆 ID 已存在")
        self._items[prepared.id] = prepared
        self._trim(prepared.user_id, prepared.session_id)
        return prepared.id

    #按 ID 读取当前用户的记录
    def get(self, memory_id: str, *, user_id: str) -> MemoryItem | None:
        user_id, memory_id = self._identity(user_id), self._identity(memory_id)
        self._cleanup()
        item = self._items.get(memory_id)
        return item.model_copy(deep=True) if item and item.user_id == user_id else None

    #读取指定用户、会话的近期记录
    def recent(self, *, user_id: str, session_id: str, limit: int | None = None) -> list[MemoryItem]:
        """返回指定会话的近期记录，按从旧到新排列。"""
        user_id, session_id = self._identity(user_id), self._identity(session_id)
        if limit is not None:
            self._limit(limit)
        self._cleanup()
        items = sorted(
            (i for i in self._items.values() if i.user_id == user_id and i.session_id == session_id),
            key=lambda i: i.created_at,
        )
        return [i.model_copy(deep=True) for i in (items[-limit:] if limit else items)]

    #在正文中做大小写不敏感的子串匹配，在当前有效的工作记忆中查找正文包含指定文本的记录，并返回最新的若干条。
    def search(self, query: str, *, user_id: str, session_id: str | None = None,
               limit: int = 5) -> list[MemorySearchResult]:
        """大小写不敏感的子串匹配，最新优先；不提供向量语义检索。"""
        user_id, query = self._identity(user_id), self._identity(query)
        if session_id is not None:
            session_id = self._identity(session_id)
        self._limit(limit)
        self._cleanup()
        items = sorted(self._items.values(), key=lambda i: i.created_at, reverse=True)
        matches = [i for i in items if i.user_id == user_id
                   and (session_id is None or i.session_id == session_id)
                   and query.casefold() in i.content.casefold()]
        return [MemorySearchResult(memory=i.model_copy(deep=True), retrieval_method="substring")
                for i in matches[:limit]]
    
    #合并更新字段，重新校验并替换记录（保留 ID、类型、来源和创建时间），返回是否成功
    def update(self, memory_id: str, changes: MemoryUpdate, *, user_id: str) -> bool:
        item = self.get(memory_id, user_id=user_id)
        if item is None:
            return False
        changes = MemoryUpdate.model_validate(changes.model_dump(exclude_unset=True))
        values = item.model_dump()
        values.update(changes.model_dump(exclude_unset=True))
        values["updated_at"] = self._now()
        updated = self._prepare(MemoryItem.model_validate(values))
        self._items[item.id] = updated
        if updated.content != item.content or updated.metadata != item.metadata:
            self._reasoning.pop(item.id, None)
        return True

    #删除当前用户的一条记录
    def delete(self, memory_id: str, *, user_id: str) -> bool:
        item = self.get(memory_id, user_id=user_id)
        if item is None:
            return False
        del self._items[item.id]
        self._reasoning.pop(item.id, None)
        return True

    #清空指定用户的某个工作会话
    def clear_session(self, *, user_id: str, session_id: str) -> None:
        for item in self.recent(user_id=user_id, session_id=session_id):
            del self._items[item.id]
            self._reasoning.pop(item.id, None)

    #把“一次提问＋一次回答”一起保存到工作记忆中，并设置一个形同的turn_id，便于后续检索和管理。
    def add_turn(self, user_text: str, answer: str, *, user_id: str, session_id: str,
                 reasoning_content: str | None = None) -> None:
        """先校验整轮再写入；两条消息共享轮次 ID 和时间。"""
        if reasoning_content is not None and not isinstance(reasoning_content, str):
            raise ValueError("reasoning_content must be text or None")
        self._cleanup()
        now, turn_id = self._now(), str(uuid4())
        items = [self._prepare(MemoryItem(
            user_id=user_id, session_id=session_id, memory_type="working",
            content=text, created_at=now,
            metadata={"role": role, "turn_id": turn_id}, source="agent_conversation",
        )) for role, text in (("user", user_text), ("assistant", answer))]
        for item in items:
            self._items[item.id] = item
        if reasoning_content is not None:
            self._reasoning[items[1].id] = reasoning_content
        self._trim(items[0].user_id, items[0].session_id)

    def conversation_reasoning(self, *, user_id: str, session_id: str) -> dict[str, str]:
        """Scoped protocol copy for request reconstruction, never part of memory search results."""
        return {item.id: self._reasoning[item.id] for item in self.recent(user_id=user_id, session_id=session_id)
                if item.id in self._reasoning and item.metadata.get("role") == "assistant"}
