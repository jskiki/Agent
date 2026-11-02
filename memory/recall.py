"""一次自动召回的结果与分路状态，不缓存为新的长期事实。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from memory.base import MemorySearchResult


RecallRoute = Literal["preferences", "semantic", "episodic"]
RecallState = Literal["ok", "error", "not_configured", "disabled"]

#本身不执行检索，MemoryManager.recall() 执行查询后，用这个类组织结果，再交给 build_long_term_context()
class MemoryRecallReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    results: dict[Literal["semantic", "episodic"], list[MemorySearchResult]] = Field(default_factory=dict)
    status: dict[RecallRoute, RecallState] = Field(default_factory=dict)
    errors: dict[RecallRoute, str] = Field(default_factory=dict)
