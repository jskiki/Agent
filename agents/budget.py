"""Thread-safe limits shared by a parent Agent and its read-only workers."""
from dataclasses import asdict
import math
from threading import Event, Lock
from time import monotonic

from llms import TokenUsage


class BudgetExceeded(Exception):
    def __init__(self, status):
        self.status = status
        super().__init__(status)


class ExecutionBudget:
    """Count attempts atomically; deadlines/cancellation remain cooperative.

    Token usage is provider-reported, not estimated. An optional token threshold
    stops subsequent work; requests already in flight can exceed that threshold.
    """

    def __init__(self, *, max_model_calls=24, max_tool_calls=28,
                 timeout_seconds=120.0, max_total_tokens=40_000, cancellation=None):
        for value in (max_model_calls, max_tool_calls, max_total_tokens):
            if type(value) is not int or value < 1:
                raise ValueError("Shared limits must be positive integers.")
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or timeout_seconds <= 0):
            raise ValueError("Shared timeout must be finite and positive.")
        if cancellation is not None and not isinstance(cancellation, Event):
            raise TypeError("cancellation must be threading.Event.")
        self.max_model_calls, self.max_tool_calls = max_model_calls, max_tool_calls
        self.max_total_tokens = max_total_tokens
        self.deadline = monotonic() + timeout_seconds
        self.cancellation = cancellation
        self._lock = Lock()
        self._stopped = Event()
        self._models = self._tools = self._reported = 0
        self._usage = TokenUsage(0, 0, 0)

    @property
    def remaining(self):
        return self.deadline - monotonic()

    def check(self):
        if self._stopped.is_set():
            raise BudgetExceeded("failed")
        if self.cancellation is not None and self.cancellation.is_set():
            raise BudgetExceeded("cancelled")
        if self.remaining <= 0:
            raise BudgetExceeded("timed_out")
        with self._lock:
            if self._usage.total_tokens >= self.max_total_tokens:
                raise BudgetExceeded("context_limit")

    def stop(self):
        """Stop further work after an infrastructure/checkpoint failure."""
        self._stopped.set()

    def acquire(self, kind, *, reserve=0):
        self.check()
        with self._lock:
            if kind == "model":
                if self._models >= self.max_model_calls - reserve:
                    raise BudgetExceeded("step_limit")
                self._models += 1
            elif kind == "tool":
                if self._tools >= self.max_tool_calls - reserve:
                    raise BudgetExceeded("tool_limit")
                self._tools += 1
            else:
                raise ValueError("Unknown budget kind.")

    def add_usage(self, usage):
        if usage is not None:
            with self._lock:
                self._reported += 1
                self._usage = TokenUsage(self._usage.prompt_tokens + usage.prompt_tokens,
                                         self._usage.completion_tokens + usage.completion_tokens,
                                         self._usage.total_tokens + usage.total_tokens)

    def snapshot(self):
        with self._lock:
            return {"model_calls": self._models, "tool_calls": self._tools,
                    "max_model_calls": self.max_model_calls, "max_tool_calls": self.max_tool_calls,
                    "max_total_tokens": self.max_total_tokens,
                    "stopped": self._stopped.is_set(),
                    "remaining_model_calls": max(0, self.max_model_calls - self._models),
                    "remaining_tool_calls": max(0, self.max_tool_calls - self._tools),
                    "remaining_seconds": round(max(0, self.remaining), 3),
                    "reported_remaining_tokens": max(0, self.max_total_tokens - self._usage.total_tokens),
                    "usage": asdict(self._usage) if self._reported else None,
                    "usage_complete": self._reported == self._models}
