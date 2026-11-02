"""明确传入的关系结构；实体 key 和 predicate 规范化后用于精确查询。"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from memory.base import MemoryItem, NonEmptyText
from memory.facts import normalize_fact_text


class GraphEntity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: NonEmptyText
    name: NonEmptyText

    @field_validator("key")
    @classmethod
    def normalize_key(cls, value):
        return normalize_fact_text(value)


class GraphRelation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: GraphEntity
    predicate: NonEmptyText
    object: GraphEntity

    @field_validator("predicate")
    @classmethod
    def normalize_predicate(cls, value):
        return normalize_fact_text(value)

    def identity(self) -> tuple[str, str, str]:
        return self.subject.key, self.predicate, self.object.key


class GraphQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_key: NonEmptyText | None = None
    predicate: NonEmptyText | None = None
    object_key: NonEmptyText | None = None
    limit: int = Field(default=5, strict=True, ge=1, le=100)

    @field_validator("subject_key", "predicate", "object_key")
    @classmethod
    def normalize_filter(cls, value):
        return normalize_fact_text(value) if value is not None else None

    @model_validator(mode="after")
    def require_filter(self) -> Self:
        if all(value is None for value in (self.subject_key, self.predicate, self.object_key)):
            raise ValueError("关系查询至少提供 subject_key、predicate、object_key 中的一项")
        return self

    def matches(self, relation: GraphRelation) -> bool:
        return all(expected is None or expected == actual for expected, actual in zip(
            (self.subject_key, self.predicate, self.object_key), relation.identity()))


def relations_for(item: MemoryItem) -> list[GraphRelation]:
    """同时校验直接通过仓库传入的 JSON 元数据，不依赖工具入口。"""
    raw = item.metadata.get("relations", [])
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("metadata.relations 必须是最多 20 条关系组成的列表")
    relations = [GraphRelation.model_validate(value) for value in raw]
    identities = [relation.identity() for relation in relations]
    if len(set(identities)) != len(identities):
        raise ValueError("同一事实不能重复声明相同关系")
    return sorted(relations, key=lambda relation: relation.identity())
