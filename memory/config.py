"""记忆行为配置；数据库凭证与模型配置由基础设施层管理。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from memory.base import MemoryType, NonEmptyText
from memory.facts import normalize_fact_text

#严格的正整数，strict=True表示不允许隐式类型转换（严格类型检查）
PositiveInt = Annotated[int, Field(strict=True, gt=0)]


class MemoryConfig(BaseModel):
    """TTL 单位为秒；上下文预算按字符计数，不等同于模型 token 数。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    #允许启用的记忆类型
    enabled_types: tuple[MemoryType, ...] = ("working", "episodic", "semantic")
    #每个用户最多保存的工作记忆消息条数
    working_max_items: PositiveInt = 50
    #工作记忆的默认过期时间，单位为秒
    working_ttl_seconds: PositiveInt = 3600
    #普通检索的默认返回条数
    default_search_limit: PositiveInt = 5
    #提供给模型的记忆上下文最大字符数
    context_max_chars: PositiveInt = 6000
    #是否启用自动召回
    auto_recall_enabled: bool = Field(default=True, strict=True)
    #每一路召回使用的数量限制，不是全部合计共三条
    recall_limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 3
    #长期记忆参考数据的字符预算
    long_term_context_max_chars: PositiveInt = 3000
    #是让模型从本轮对话中自动提取指定保存的记忆进行保存
    auto_consolidation_enabled: bool = Field(default=False, strict=True)
    # 页面可要求所有自动提取的候选先经过人工确认。
    consolidation_review_required: bool = Field(default=False, strict=True)
    #一次最多提取多少个记忆候选
    extraction_max_candidates: Annotated[int, Field(strict=True, ge=1, le=20)] = 5
    #发送给模型的候选提取文本最大字符数
    extraction_input_max_chars: PositiveInt = 12000
    #最多返回多产的结果
    extraction_response_max_chars: PositiveInt = 20000
    #最多允许它生成多少Token
    extraction_max_tokens: PositiveInt = 2048
    #候选提取的超时时间，单位为秒
    extraction_timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 15
    #姓名、回答风格和语言默认读取
    recall_preference_keys: tuple[NonEmptyText, ...] = (
        "user.profile.name", "user.preference.answer_style", "user.preference.language",
    )

    #把下面方法注册为字段校验器，校验 recall_preference_keys 字段
    @field_validator("recall_preference_keys")
    @classmethod
    def normalize_preference_keys(cls, value):
        keys = tuple(normalize_fact_text(key) for key in value)
        if len(keys) > 20 or len(set(keys)) != len(keys):
            raise ValueError("自动召回偏好 key 最多 20 项，不能重复")
        return keys

    @field_validator("enabled_types")
    @classmethod
    def validate_enabled_types(cls, value):
        if not value:
            raise ValueError("至少启用一种记忆类型")
        if len(set(value)) != len(value):
            raise ValueError("记忆类型不能重复")
        return value
