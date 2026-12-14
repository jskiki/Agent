"""Application results and tool execution receipts."""
from dataclasses import dataclass
from typing import Literal
from llms import TokenUsage
from tools.types import ToolExecution
from agents.events import RunEvent

from memory.recall import MemoryRecallReport
from memory.consolidation import ConsolidationReport

RunStatus = Literal["completed", "incomplete", "failed", "step_limit", "tool_limit", "context_limit", "cancelled", "timed_out"]


@dataclass(frozen=True)
class AgentResult:
    turn_id: str
    status: RunStatus
    answer: str | None
    steps: int
    tool_calls: int
    elapsed_seconds: float
    observations: tuple[ToolExecution, ...] = ()
    error_type: str | None = None
    usage: TokenUsage | None = None
    recall: MemoryRecallReport | None = None
    consolidation: ConsolidationReport | None = None
    context_chars: int = 0
    reading_progress: tuple[dict, ...] = ()
    events: tuple[RunEvent, ...] = ()
    callback_errors: int = 0
    budget_policy: dict | None = None

    @property
    def completed(self) -> bool:
        return self.status == "completed"

    def require_answer(self) -> str:
        from agents.errors import AgentExecutionError, AgentLimitError, AgentCancelledError, AgentTimeoutError
        if self.completed and self.answer is not None:
            return self.answer
        error = (AgentCancelledError if self.status == "cancelled" else
                 AgentTimeoutError if self.status == "timed_out" else
                 AgentLimitError if self.status.endswith("_limit") else AgentExecutionError)
        raise error(self) from None
