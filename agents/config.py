"""Execution limits, separate from provider and memory configuration."""
from dataclasses import dataclass
import math


@dataclass(frozen=True, kw_only=True)
class AgentConfig:
    max_steps: int = 8
    max_tool_calls: int = 8
    max_history_turns: int = 20
    max_input_chars: int = 20_000
    max_context_chars: int = 60_000
    max_tool_output_chars: int = 12_000
    timeout_seconds: float | None = 120.0

    def __post_init__(self):
        for name in ("max_steps", "max_input_chars", "max_context_chars", "max_tool_output_chars"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer.")
        for name in ("max_tool_calls", "max_history_turns"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer.")
        value = self.timeout_seconds
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value <= 0):
            raise ValueError("timeout_seconds must be finite and positive, or None.")
