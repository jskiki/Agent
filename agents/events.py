"""Synchronous run notifications containing operational metadata only."""
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
import inspect
from time import monotonic
from typing import Literal


EventKind = Literal[
    "run_started", "preparation_started", "preparation_completed", "preparation_failed",
    "context_started", "context_completed", "model_started", "model_completed", "model_failed",
    "tool_started", "tool_completed", "reading_progress", "reading_continuation",
    "plan_created", "shard_started", "shard_completed", "shard_failed",
    "reduce_started", "reduce_completed",
    "semantic_audit_started", "semantic_audit_completed",
    "research_started", "research_task_started", "research_progress",
    "research_task_completed", "research_completed",
    "budget_updated", "budget_extended", "budget_phase_changed", "research_budget_updated",
    "commit_started", "commit_completed", "run_finished",
]


@dataclass(frozen=True)
class RunEvent:
    turn_id: str
    sequence: int
    kind: EventKind
    elapsed_seconds: float
    step: int = 0
    tool_calls: int = 0
    details: dict = field(default_factory=dict)


EventCallback = Callable[[RunEvent], None]
TextCallback = Callable[[str], None]


def validate_callback(callback, name="on_event"):
    if callback is not None and (not callable(callback) or inspect.iscoroutinefunction(callback)
                                or inspect.iscoroutinefunction(getattr(callback, "__call__", None))
                                or inspect.isasyncgenfunction(callback)
                                or inspect.isasyncgenfunction(getattr(callback, "__call__", None))):
        raise TypeError(f"{name} must be a synchronous callable or None.")


class TextEmitter:
    """Transient visible text only; deltas never enter the event history."""
    def __init__(self, callback: TextCallback | None = None):
        validate_callback(callback, "on_text")
        self.callback, self.callback_errors = callback, 0

    def emit(self, text):
        if self.callback is None:
            return
        try:
            value = self.callback(text)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("Text callbacks must not return awaitables.")
        except Exception:
            self.callback_errors += 1


class RunEventEmitter:
    """One run, one sequence; listeners get independent snapshots and are never retried."""

    def __init__(self, turn_id: str, callback: EventCallback | None = None, *, started=None):
        validate_callback(callback)
        self.turn_id, self.callback = turn_id, callback
        self.started = monotonic() if started is None else started
        self.events: list[RunEvent] = []
        self.callback_errors = 0

    def emit(self, kind: EventKind, *, step=0, tool_calls=0, **details):
        event = RunEvent(self.turn_id, len(self.events) + 1, kind, monotonic() - self.started,
                         step, tool_calls, deepcopy(details))
        self.events.append(event)
        if self.callback is not None:
            try:
                value = self.callback(deepcopy(event))
                if inspect.isawaitable(value):
                    if inspect.iscoroutine(value):
                        value.close()
                    raise TypeError("Event callbacks must not return awaitables.")
            except Exception:
                self.callback_errors += 1
