"""记忆数据契约；不依赖模型服务或数据库。"""

import json
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Annotated, Literal, Self
from uuid import uuid4

#pydantic是一个用于数据验证和设置管理的Python库，它使用Python类型注解来定义数据模型，并提供了强大的数据验证、序列化和反序列化功能。
from pydantic import (
    BaseModel, ConfigDict, Field, JsonValue, StringConstraints,
    field_validator, model_validator,
)


MemoryType = Literal["working", "episodic", "semantic", "perceptual"]
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Importance = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] #allow_inf_nan=False表示不允许无穷大和NaN值


def utc_now() -> datetime: #utc 全球标准时间
    return datetime.now(timezone.utc)


def normalize_time(value: datetime | None) -> datetime | None:
    """拒绝没有时区的时间，避免猜测调用方的本地时区。"""
    if value is None:
        return None
    #tzinfo是datetime对象的一个属性，用于表示该时间对象的时区信息。如果tzinfo为None，表示该时间对象没有关联任何时区信息。utcoffset()方法返回该时间对象相对于UTC的偏移量，如果返回None，也表示没有时区信息。
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("时间必须包含时区")
    #将时间转换为UTC时区的时间对象。astimezone()方法用于将一个datetime对象从一个时区转换到另一个时区。在这里，它将输入的时间对象转换为UTC时区的时间对象，并返回转换后的结果。
    return value.astimezone(timezone.utc)

def validate_metadata(value):
    # 禁止 NaN、Infinity、自定义对象和循环引用进入持久化数据。
    try:
        #把元数据转为JSON字符串，allow_nan=False表示不允许NaN、Infinity等非有限数值（元数据是python字典类型）
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("metadata 必须是有限数值组成的 JSON 可序列化数据") from exc
    return value


class MemoryUpdate(BaseModel):
    """允许更新的字段白名单；未提供表示不修改，None 可清除可选字段。"""
    #只能这么写（只有在赋值给model_config时才会生效），extra="forbid"表示只接受类中有的字段，frozen=True表示创建后不能给字段赋值
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: NonEmptyText | None = None
    importance: Importance | None = None
    expires_at: datetime | None = None
    source: NonEmptyText | None = None
    metadata: dict[str, JsonValue] | None = None

    _normalize_expiry = field_validator("expires_at")(normalize_time)#为 expires_at 注册校验函数 normalize_time：检查时间是否包含时区，并转换为 UTC；
    _validate_metadata = field_validator("metadata", mode="before")(validate_metadata)#在 Pydantic 进行字段类型校验之前，先调用 validate_metadata，检查输入是否可 JSON 序列化，并拒绝 NaN、无穷大等数据。

    @model_validator(mode="after")
    def reject_null_required_fields(self) -> Self:
        for name in ("content", "importance", "metadata"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} 不能更新为 None")
        return self


class MemoryItem(BaseModel):
    """可序列化的记忆记录。字段修改通过 with_updates 创建经验证的新记录。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: NonEmptyText = Field(default_factory=lambda: str(uuid4()))#标识记忆，查询，更新和删除时使用，默认生成128位UUID字符串16字节
    user_id: NonEmptyText #记忆属于哪个用户
    session_id: NonEmptyText | None = None #记忆来自哪个会话，工作记忆必须关联会话，其他类型可选
    memory_type: MemoryType #记忆类型
    content: NonEmptyText #记忆内容，不能更新为 None
    importance: Importance = 0.5 #记忆重要性，范围0-1，默认0.5，不能更新为 None
    created_at: datetime = Field(default_factory=utc_now) #记忆创建时间，默认当前UTC时间，不能更新为 None
    updated_at: datetime | None = None #记忆更新时间，默认 None，with_updates 会在更新时设置为当前UTC时间
    expires_at: datetime | None = None #记忆过期时间，默认 None，with_updates 可以设置为 None 或 UTC 时间
    source: NonEmptyText | None = None #记忆来源，默认 None，with_updates 可以设置为 None 或非空字符串
    metadata: dict[str, JsonValue] = Field(default_factory=dict) #正文之外的附加信息，默认空字典，可保存标签、角色、事实标识等

    _normalize_times = field_validator(
        "created_at", "updated_at", "expires_at"
    )(normalize_time) #指定要校验的字段，并注册normalize_time为校验函数
    _validate_metadata = field_validator("metadata", mode="before")(validate_metadata) #mode默认是"after"，表示在字段类型校验之后调用校验函数，mode="before"表示在字段类型校验之前调用校验函数

    @model_validator(mode="after") #把 validate_record 注册为模型级别的校验函数，在所有字段校验完成后调用
    def validate_record(self) -> Self:
        if self.memory_type == "working" and self.session_id is None:
            raise ValueError("工作记忆必须关联 session_id")
        if self.updated_at is None:
            object.__setattr__(self, "updated_at", self.created_at)
        if self.updated_at < self.created_at:
            raise ValueError("updated_at 不能早于 created_at")
        if self.expires_at is not None and self.expires_at < self.created_at:
            raise ValueError("expires_at 不能早于 created_at")
        return self

    #根据更新请求，创建一条经过重新校验的新记忆，原来的记忆不变。
    def with_updates(self, changes: MemoryUpdate) -> Self:
        """保留身份、类型与来源会话，重新校验全部字段并更新时间。"""
        values = self.model_dump()#把当前记忆的全部字段转换为 Python 字典
        values.update(changes.model_dump(exclude_unset=True))#exclude_unset=True表示只获取被显式设置的字段，未设置的字段不会覆盖原来的值
        values["updated_at"] = utc_now()
        return type(self).model_validate(values)


class MemorySearchResult(BaseModel):
    """分数含义由检索方法决定，不保证不同方法的分数可直接比较。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    memory: MemoryItem
    score: float | None = Field(default=None, allow_inf_nan=False)
    retrieval_method: NonEmptyText

#下面两个是自定义异常类，继承父类的异常行为已经足够
class MemoryStorageError(RuntimeError):
    """存储操作失败；与正常的查询无结果区分。"""


class MemoryForgottenError(ValueError):
    """维护已清除的记忆 ID 不允许复用，避免重试复活旧内容。"""


class BaseMemory(ABC):
    """四种记忆的同步接口。

    所有实现必须按 user_id 隔离数据；其他用户的 ID 视为不存在。
    session_id 非空时进一步限定会话，limit 必须是正整数。
    add 遇到重复 ID 应拒绝而非覆盖；实现负责强制校验更新规则。
    参数错误抛 ValueError，存储故障抛 MemoryStorageError。
    """

    @abstractmethod
    def add(self, item: MemoryItem) -> str:
        """保存记忆并返回 ID。"""
        ...

    @abstractmethod
    def get(self, memory_id: str, *, user_id: str) -> MemoryItem | None:
        """不存在或不属于该用户时返回 None。"""
        ...

    @abstractmethod
    def search(
        self, query: str, *, user_id: str,
        session_id: str | None = None, limit: int = 5,
    ) -> list[MemorySearchResult]:
        """没有匹配项时返回空列表。"""
        ...

    @abstractmethod
    def update(self, memory_id: str, changes: MemoryUpdate, *, user_id: str) -> bool:
        """仅更新白名单字段；记录不存在时返回 False。"""
        ...

    @abstractmethod
    def delete(self, memory_id: str, *, user_id: str) -> bool:
        """记录不存在时返回 False。"""
        ...
