"""Unified synchronous Agent with native function calling and optional memory."""
from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
import inspect
import math
from threading import Event, Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from agents.message import Message
from llms import LanguageModel, LLMResponse, TokenUsage, LLMTimeoutError
from agents.config import AgentConfig
from agents.budget import BudgetExceeded, ExecutionBudget
from agents.adaptive import AdaptiveBudgetController, BudgetFinalizationError
from agents.errors import AgentBusyError
from agents.types import AgentResult, RunStatus, ToolExecution
from agents._reading import DocumentReadTracker
from agents._streaming import ResponseAccumulator, StreamContextLimit
from agents.events import EventCallback, TextCallback, TextEmitter, RunEventEmitter, validate_callback
from tools.runtime import ToolRuntime
from memory.context import build_working_context, build_long_term_context, LONG_TERM_MEMORY_POLICY
from memory.consolidation import ConsolidationReport
from memory.extractor import LLMMemoryExtractor, MemoryExtractor, MemoryTurn, ToolObservation
from memory.manager import MemoryManager
from memory.types.working import WorkingMemory
from tools.memory_tool import MemoryTool
from tools.registry import ToolRegistry


class _StopRun(Exception):
    def __init__(self, status: RunStatus):
        self.status = status


@dataclass
class RunState:
    turn_id: str
    config: AgentConfig
    cancellation: Event | None
    started: float = field(default_factory=lambda: monotonic())
    steps: int = 0
    tool_calls: int = 0
    observations: list[ToolExecution] = field(default_factory=list)
    usage: TokenUsage | None = None
    reading: DocumentReadTracker = field(default_factory=DocumentReadTracker)
    events: RunEventEmitter | None = None
    streaming: bool = False
    on_tool_result: Callable[[ToolExecution], None] | None = None
    text: TextEmitter = field(default_factory=TextEmitter)
    budget: ExecutionBudget | None = None
    budget_reserve: int = 0
    controller: AdaptiveBudgetController | None = None
    policy_phase: str | None = None
    policy_grants: int = 0

    def emit(self, kind, **details):
        self.events.emit(kind, step=self.steps, tool_calls=self.tool_calls, **details)

    def checkpoint_tool(self, receipt: ToolExecution):
        if self.on_tool_result is None:
            return
        value = self.on_tool_result(deepcopy(receipt))
        if inspect.isawaitable(value) or inspect.isasyncgen(value):
            if inspect.iscoroutine(value):
                value.close()
            raise TypeError("on_tool_result must not return an awaitable.")

    def check(self):
        if self.budget is not None:
            self.budget.check()
        if self.cancellation is not None and self.cancellation.is_set():
            raise _StopRun("cancelled")
        if self.config.timeout_seconds is not None and self.remaining <= 0:
            raise _StopRun("timed_out")

    @property
    def remaining(self) -> float:
        return self.config.timeout_seconds - (monotonic() - self.started)

    def options(self, options):
        self.check()
        options = deepcopy(options)
        remaining = min(self.remaining if self.config.timeout_seconds is not None else float("inf"),
                        self.budget.remaining if self.budget is not None else float("inf"))
        if math.isfinite(remaining):
            requested = options.get("timeout", remaining)
            if type(requested) not in (int, float) or not math.isfinite(requested) or requested <= 0:
                raise ValueError("timeout must be a positive number.")
            options["timeout"] = min(requested, remaining)
            # SDK retries are excluded from the wall-clock budget unless disabled.
            options["max_retries"] = 0
        return options

    def model_step(self, messages):
        self.check()
        if self.steps >= self.config.max_steps:
            raise _StopRun("step_limit")
        # Bound the complete request, including tool-call argument strings.
        size = len(json.dumps(messages, ensure_ascii=False, allow_nan=False))
        if size > self.config.max_context_chars:
            raise _StopRun("context_limit")
        if self.budget is not None:
            self.budget.acquire("model", reserve=self.budget_reserve)
        self.steps += 1

    def before_tool(self):
        self.check()
        if self.tool_calls >= self.config.max_tool_calls:
            raise _StopRun("tool_limit")
        if self.budget is not None:
            self.budget.acquire("tool", reserve=self.budget_reserve)
        self.tool_calls += 1

    def add_usage(self, usage):
        if self.budget is not None:
            self.budget.add_usage(usage)
        if usage is None:
            return
        previous = self.usage or TokenUsage(0, 0, 0)
        self.usage = TokenUsage(previous.prompt_tokens + usage.prompt_tokens,
                                previous.completion_tokens + usage.completion_tokens,
                                previous.total_tokens + usage.total_tokens)

    def prepare_policy(self, *, before_tool=False):
        if self.controller is None:
            return
        view = self.controller.prepare(steps=self.steps, tool_calls=self.tool_calls,
            max_steps=self.config.max_steps, max_tool_calls=self.config.max_tool_calls,
            remaining_seconds=self.remaining if self.config.timeout_seconds is not None else float("inf"),
            reading_pending=self.reading.incomplete, allow_extension=not before_tool)
        details = {key: view[key] for key in ("role", "phase", "reason", "model_allowance", "tool_allowance",
                   "remaining_model_calls", "remaining_tool_calls", "remaining_seconds")}
        details.update(unique_sources=view["progress"]["unique_sources"],
                       no_progress_attempts=view["progress"]["no_progress_attempts"])
        if len(self.controller.grants) > self.policy_grants:
            self.emit("budget_extended", **details)
        if self.policy_phase != self.controller.phase:
            self.emit("budget_phase_changed", **details)
        self.policy_phase, self.policy_grants = self.controller.phase, len(self.controller.grants)
        if not before_tool:
            self.emit("budget_updated", **details)


class Agent:
    """One instance per conversational session. Clients and tools are borrowed."""

    def __init__(self, name: str, llm: LanguageModel, tool_registry: ToolRegistry | None = None, *,
                 system_prompt: str | None = None, config: AgentConfig | None = None,
                 working_memory: WorkingMemory | None = None,
                 memory_manager: MemoryManager | None = None,
                 memory_extractor: MemoryExtractor | None = None):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name must be a non-empty string.")
        if not callable(getattr(llm, "complete", None)) or inspect.iscoroutinefunction(llm.complete):
            raise TypeError("Agent requires synchronous llm.complete(), returning LLMResponse.")
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise TypeError("system_prompt must be a string or None.")
        if config is not None and not isinstance(config, AgentConfig):
            raise TypeError("config must be AgentConfig.")
        self.name, self.llm = name.strip(), llm
        self.system_prompt = system_prompt
        self.config = config or AgentConfig()
        self._history: list[Message] = []
        self._lock = Lock()
        self.last_result: AgentResult | None = None
        if tool_registry is None:
            tool_registry = ToolRegistry()
        if not isinstance(tool_registry, ToolRegistry):
            raise TypeError("tool_registry must be ToolRegistry.")
        if working_memory is not None and not isinstance(working_memory, WorkingMemory):
            raise TypeError("working_memory must be WorkingMemory.")
        if memory_manager is not None and not isinstance(memory_manager, MemoryManager):
            raise TypeError("memory_manager must be MemoryManager.")
        if memory_extractor is not None and not callable(getattr(memory_extractor, "extract", None)):
            raise TypeError("memory_extractor must implement extract().")
        registered = tool_registry.get_tool("memory")
        if memory_manager is None and isinstance(registered, MemoryTool):
            memory_manager = registered.manager
        if memory_manager is not None:
            if "memory" in tool_registry.list_tools() and (
                not isinstance(registered, MemoryTool) or registered.manager is not memory_manager
            ):
                raise ValueError("已有 memory 工具与传入 manager 冲突，请为会话使用独立注册表")
            if working_memory is not None and working_memory is not memory_manager.working_memory:
                raise ValueError("Agent 与 manager 必须共享同一个工作记忆实例")
            working_memory = memory_manager.working_memory
            if registered is None:
                tool_registry.register_tool(MemoryTool(memory_manager))
        ToolRuntime(tool_registry)  # Validate definitions before accepting the session.
        self.tool_registry = tool_registry
        self.memory_manager, self.working_memory = memory_manager, working_memory
        self.memory_extractor = memory_extractor
        self.current_turn_id = None
        self._current_history: list[dict[str, Any]] = []
        self._current_observations: list[ToolObservation] = []
        self._final_reasoning: str | None = None
        self.last_memory_recall = None
        self.last_memory_consolidation = None
        self.last_memory_context_chars = 0

    @contextmanager
    def _exclusive(self):
        if not self._lock.acquire(blocking=False):
            raise AgentBusyError("This agent session is busy.")
        try:
            yield
        finally:
            self._lock.release()

    def execute(self, input_text: str, *, turn_id: str | None = None,
                cancellation: Event | None = None, user_id: str | None = None,
                session_id: str | None = None, on_event: EventCallback | None = None,
                stream: bool = False, on_text: TextCallback | None = None,
                on_tool_result: Callable[[ToolExecution], None] | None = None,
                budget: ExecutionBudget | None = None, budget_reserve: int = 0,
                controller: AdaptiveBudgetController | None = None,
                **model_options: Any) -> AgentResult:
        """Return a receipt even on model/tool failure; configuration errors raise."""
        with self._exclusive():
            validate_callback(on_event)
            validate_callback(on_text, "on_text")
            validate_callback(on_tool_result, "on_tool_result")
            if budget is not None and not isinstance(budget, ExecutionBudget):
                raise TypeError("budget must be ExecutionBudget.")
            if type(budget_reserve) is not int or budget_reserve < 0:
                raise ValueError("budget_reserve must be nonnegative.")
            if controller is not None and (not isinstance(controller, AdaptiveBudgetController)
                    or controller.budget is not budget or controller.reserve != budget_reserve):
                raise ValueError("Adaptive controller must share this run's budget and reservation.")
            if type(stream) is not bool:
                raise ValueError("stream must be boolean.")
            if stream and (not callable(getattr(self.llm, "stream", None))
                           or inspect.iscoroutinefunction(self.llm.stream)
                           or inspect.isasyncgenfunction(self.llm.stream)):
                raise TypeError("Streaming requires synchronous llm.stream().")
            if not isinstance(input_text, str) or not input_text.strip():
                raise ValueError("input_text must be a non-empty string.")
            if len(input_text) > self.config.max_input_chars:
                raise ValueError("input_text exceeds max_input_chars.")
            if turn_id is not None and (not isinstance(turn_id, str) or not turn_id.strip()):
                raise ValueError("turn_id must be a non-empty string.")
            if cancellation is not None and not isinstance(cancellation, Event):
                raise TypeError("cancellation must be threading.Event.")
            reserved = {"tools", "tool_choice", "parallel_tool_calls", "response_format", "stop"}
            if reserved.intersection(model_options):
                raise ValueError("Agent controls tools, output format and stop conditions.")
            if "timeout" in model_options:
                timeout = model_options["timeout"]
                if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
                    raise ValueError("timeout must be finite and positive.")
            user_id, session_id = self._validate_scope(user_id, session_id)
            state = RunState(turn_id.strip() if turn_id is not None else str(uuid4()), self.config, cancellation)
            state.budget, state.budget_reserve = budget, budget_reserve
            state.controller = controller
            state.events = RunEventEmitter(state.turn_id, on_event, started=state.started)
            state.streaming, state.text = stream, TextEmitter(on_text)
            state.on_tool_result = on_tool_result
            self.last_result = None
            self._reset_run(state)
            status, answer, error_type = "completed", None, None
            state.emit("run_started")
            try:
                state.check()
                answer = self._execute(input_text, state, user_id, session_id, model_options)
                state.check()
                state.emit("commit_started")
                state.check()
                self._commit_turn(input_text, answer, state, user_id, session_id)
                state.emit("commit_completed", consolidation_state=(
                    self.last_memory_consolidation.state if self.last_memory_consolidation is not None else None))
            except (_StopRun, BudgetExceeded) as exc:
                status = exc.status
                if status == "failed":
                    error_type = type(exc).__name__
            except StreamContextLimit:
                status = "context_limit"
            except (LLMTimeoutError, TimeoutError) as exc:
                status, error_type = "timed_out", type(exc).__name__
            except Exception as exc:
                status, error_type = "failed", type(exc).__name__
            state.emit("run_finished", status=status, error_type=error_type)
            policy = deepcopy(controller.snapshot()) if controller is not None else None
            if policy is not None:
                policy.update(steps=state.steps, tool_calls=state.tool_calls, termination=status,
                              stop_reason=(controller.reason if controller.finalizing else
                                           "model_answer" if status == "completed" else status))
            result = AgentResult(turn_id=state.turn_id, status=status, answer=answer if status == "completed" else None,
                                 steps=state.steps, tool_calls=state.tool_calls,
                                 elapsed_seconds=monotonic() - state.started,
                                 observations=tuple(state.observations), error_type=error_type, usage=state.usage,
                                 reading_progress=tuple(state.reading.reports()),
                                 events=tuple(deepcopy(state.events.events)),
                                 callback_errors=state.events.callback_errors + state.text.callback_errors,
                                 budget_policy=policy,
                                 **self._result_metadata())
            self.last_result = result
            return result

    def run(self, input_text: str, **options: Any) -> str:
        """Return only a completed answer; exceptions carry the execution receipt."""
        return self.execute(input_text, **options).require_answer()

    @property
    def current_history(self) -> list[dict[str, Any]]:
        """Copies of this turn's native assistant/tool exchanges."""
        return deepcopy(self._current_history)

    @property
    def current_observations(self) -> list[ToolObservation]:
        return deepcopy(self._current_observations)

    def _validate_scope(self, user_id, session_id):
        manager = self.memory_manager
        if manager is not None:
            registered = self.tool_registry.get_tool("memory")
            if not isinstance(registered, MemoryTool) or registered.manager is not manager:
                raise ValueError("绑定的记忆工具被替换或移除，请重新配置 Agent")
            for provided, expected in ((user_id, manager.user_id), (session_id, manager.session_id)):
                if provided is not None and (not isinstance(provided, str) or provided.strip() != expected):
                    raise ValueError("run 的用户或会话与绑定的记忆工具不一致")
            return manager.user_id, manager.session_id
        if self.working_memory is not None:
            if any(not isinstance(value, str) or not value.strip() for value in (user_id, session_id)):
                raise ValueError("Working memory requires user_id and session_id.")
            return user_id.strip(), session_id.strip()
        if user_id is not None or session_id is not None:
            raise ValueError("Identity requires working_memory or memory_manager.")
        return None, None

    def _reset_run(self, state):
        self.current_turn_id = state.turn_id
        self._current_history = []
        self._current_observations = []
        self._final_reasoning = None
        self.last_memory_recall = None
        self.last_memory_consolidation = None
        self.last_memory_context_chars = 0

    def _execute(self, input_text: str, state: RunState, user_id, session_id, options) -> str:
        tools = ToolRuntime(self.tool_registry)
        system_prompt = self.system_prompt or "You are a helpful assistant."
        if self.memory_manager is not None and self.memory_manager.config.auto_recall_enabled:
            system_prompt += "\n\n" + LONG_TERM_MEMORY_POLICY
        system = [{"role": "system", "content": system_prompt}]
        state.emit("context_started")
        previous = self._memory_messages(input_text, user_id, session_id)
        state.emit("context_completed", context_chars=self.last_memory_context_chars)
        interaction = [{"role": "user", "content": input_text}]
        # Remove complete old turns only; keep the current question and all tool exchanges.
        if self.working_memory is None and self.memory_manager is None:
            previous = [message.to_dict() for message in self._history]
            while previous and self._request_size(system + previous + interaction, tools) > state.config.max_context_chars:
                del previous[:2]
        seen_ids = set()
        while True:
            state.prepare_policy()
            current_system = ([{"role": "system", "content": system_prompt + state.controller.feedback()}]
                              if state.controller is not None else system)
            messages = current_system + previous + interaction
            state.model_step(self._budget_messages(messages, tools))
            request_options = state.options(options)
            if tools:
                finalizing = state.controller is not None and state.controller.finalizing
                request_options.update(tools=tools.schemas, tool_choice="none" if finalizing else "auto")
                if finalizing:
                    token_keys = [key for key in ("max_tokens", "max_completion_tokens") if key in request_options]
                    for key in token_keys:
                        request_options[key] = min(request_options[key], 1200) if request_options[key] is not None else 1200
                    if not token_keys:
                        request_options["max_tokens"] = 1200
            state.emit("model_started")
            state.check()
            request_options = state.options(request_options)
            request_started = monotonic()
            try:
                response = (self._stream_response(messages, request_options, state) if state.streaming
                            else self.llm.complete(deepcopy(messages), **request_options))
                if inspect.iscoroutine(response):
                    response.close()
                if not isinstance(response, LLMResponse):
                    raise TypeError("llm.complete() must return LLMResponse.")
            except Exception as exc:
                state.emit("model_failed", error_type=type(exc).__name__,
                           duration_seconds=monotonic() - request_started)
                raise
            state.add_usage(response.usage)
            state.emit("model_completed", duration_seconds=monotonic() - request_started,
                       requested_tools=len(response.tool_calls), finish_reason=response.finish_reason,
                       usage=({"prompt_tokens": response.usage.prompt_tokens,
                               "completion_tokens": response.usage.completion_tokens,
                               "total_tokens": response.usage.total_tokens} if response.usage else None))
            state.check()
            if not response.tool_calls:
                answer = response.require_text()
                if state.controller is not None and state.controller.finalizing and state.reading.incomplete:
                    raise _StopRun("incomplete")
                continuation = state.reading.continuation()
                if continuation is not None:
                    if continuation == "":
                        raise _StopRun("incomplete")
                    # Preserve real assistant protocol, then ask for the missing authorized read.
                    interaction.extend([response.to_message(), {"role": "user", "content": continuation}])
                    self._current_history.extend(deepcopy(interaction[-2:]))
                    state.emit("reading_continuation")
                    continue
                if state.reading.incomplete:
                    raise _StopRun("incomplete")
                if len(answer) + len(response.reasoning_content or "") > state.config.max_context_chars:
                    raise _StopRun("context_limit")
                self._final_reasoning = response.reasoning_content
                return answer
            if state.controller is not None and state.controller.finalizing:
                raise BudgetFinalizationError("Tools are disabled during budget finalization.")
            if not tools or response.finish_reason != "tool_calls" or response.refusal:
                raise RuntimeError("Model did not return a completed tool request.")
            ids = [call.id for call in response.tool_calls]
            if (any(not isinstance(value, str) or not value.strip() for value in ids)
                    or len(set(ids)) != len(ids) or seen_ids.intersection(ids)):
                raise RuntimeError("Tool call IDs must be non-empty and unique within a run.")
            if len(ids) > state.config.max_tool_calls - state.tool_calls:
                raise _StopRun("tool_limit")
            if self._request_size(messages + [response.to_message()], tools) > state.config.max_context_chars:
                raise _StopRun("context_limit")
            seen_ids.update(ids)
            assistant = response.to_message()
            interaction.append(assistant)
            self._current_history.append(deepcopy(assistant))
            memory_changed = False
            for call in response.tool_calls:
                state.prepare_policy(before_tool=True)
                state.before_tool()
                state.emit("tool_started", tool_name=call.name, call_id=call.id)
                state.check()
                receipt, raw_output = tools.invoke(call.name, call.arguments, call_id=call.id,
                    output_limit=state.config.max_tool_output_chars,
                    blocked_reason=(state.controller.reason if state.controller is not None
                                    and state.controller.finalizing else None))
                state.observations.append(receipt)
                self._current_observations.append(ToolObservation(
                    tool_name=call.name, tool_input=call.arguments,
                    output=receipt.output, outcome=receipt.outcome))
                feedback = {"role": "tool", "tool_call_id": call.id, "content": receipt.output}
                interaction.append(feedback)
                self._current_history.append(deepcopy(feedback))
                # Required checkpoint receives the immutable receipt before best-effort UI notification.
                state.checkpoint_tool(receipt)
                state.emit("tool_completed", tool_name=receipt.tool_name, call_id=receipt.call_id,
                           outcome=receipt.outcome, error_type=receipt.error_type,
                           duration_seconds=receipt.elapsed_seconds, truncated=receipt.truncated)
                previous_progress = state.reading.reports()
                state.reading.observe(receipt, raw_output)
                if state.controller is not None:
                    state.controller.observe(receipt)
                if state.reading.reports() != previous_progress:
                    state.emit("reading_progress", progress=state.reading.reports())
                if state.reading.feedback_truncated:
                    raise _StopRun("context_limit")
                state.check()
                if call.name == "memory" and self._memory_changed(raw_output, call.arguments):
                    memory_changed = True
            # Refresh from full output, even when feedback to the model was truncated.
            if (memory_changed and self.memory_manager is not None
                    and self.memory_manager.config.auto_recall_enabled):
                state.emit("context_started")
                previous = self._memory_messages(input_text, user_id, session_id)
                state.emit("context_completed", context_chars=self.last_memory_context_chars)

    def _stream_response(self, messages, options, state):
        accumulator = ResponseAccumulator(state.config.max_context_chars)
        stream = self.llm.stream(deepcopy(messages), **options)
        if inspect.iscoroutine(stream):
            stream.close()
            raise TypeError("llm.stream() must return a synchronous iterator.")
        try:
            iterator = iter(stream)
            while True:
                state.check()
                try:
                    event = next(iterator)
                except StopIteration:
                    break
                state.check()
                accumulator.add(event)
                if event.kind == "text" and event.text:
                    state.text.emit(event.text)
                state.check()
            return accumulator.response()
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    @staticmethod
    def _budget_messages(messages, tools):
        return messages + ([{"tools": tools.schemas}] if tools else [])

    @classmethod
    def _request_size(cls, messages, tools):
        return len(json.dumps(cls._budget_messages(messages, tools), ensure_ascii=False, allow_nan=False))

    def _memory_messages(self, input_text, user_id, session_id) -> list[dict[str, str]]:
        self.last_memory_recall = None
        self.last_memory_context_chars = 0
        long_term = ""
        manager = self.memory_manager
        if manager is not None and manager.config.auto_recall_enabled:
            self.last_memory_recall = manager.recall(input_text)
            long_term = build_long_term_context(self.last_memory_recall,
                max_chars=min(manager.config.long_term_context_max_chars, manager.config.context_max_chars))
        messages = []
        if self.working_memory is not None:
            budget = self.working_memory.config.context_max_chars
            if manager is not None:
                budget = min(budget, max(0, manager.config.context_max_chars - len(long_term)))
            if budget:
                messages = build_working_context(
                    self.working_memory.recent(user_id=user_id, session_id=session_id), max_chars=budget,
                    reasoning_by_id=self.working_memory.conversation_reasoning(user_id=user_id, session_id=session_id))
        if long_term:
            messages.append({"role": "user", "content": long_term})
        self.last_memory_context_chars = sum(len(message["content"]) + len(message.get("reasoning_content", ""))
                                            for message in messages)
        return messages

    @staticmethod
    def _memory_changed(observation: str, tool_input: str = "") -> bool:
        """成功写入/删除/同步后刷新本轮快照，避免继续注入旧事实。"""
        try:
            response = json.loads(observation)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(response, dict):
            return False
        if response.get("error") == "storage_error":
            # 正文可能已提交后在索引同步阶段失败，重新读取以避免保留旧快照。
            try:
                request = json.loads(tool_input)
            except (json.JSONDecodeError, TypeError):
                return False
            return isinstance(request, dict) and request.get("action") in ("add", "update", "delete", "sync")
        if response.get("ok") is not True:
            return False
        action, result = response.get("action"), response.get("result")
        if not isinstance(result, dict):
            return False
        flag = {"add": "stored", "update": "updated", "delete": "deleted"}.get(action)
        if flag:
            return result.get(flag) is True
        return action == "sync" and type(result.get("synced")) is int and result["synced"] > 0

    def _commit_turn(self, input_text, answer, state, user_id, session_id):
        if self.working_memory is not None:
            self.working_memory.add_turn(input_text, answer, user_id=user_id, session_id=session_id,
                                         reasoning_content=self._final_reasoning)
        self._history.extend((Message(input_text, "user"),
                              Message(answer, "assistant", reasoning_content=self._final_reasoning)))
        limit = state.config.max_history_turns * 2
        self._history = self._history[-limit:] if limit else []

        if self.memory_manager is not None and self.memory_manager.config.auto_consolidation_enabled:
            try:
                turn = MemoryTurn(turn_id=state.turn_id, user_id=user_id, session_id=session_id,
                                  user_text=input_text, assistant_text=answer, completion="completed",
                                  observations=tuple(self._current_observations))
                extractor = self.memory_extractor or LLMMemoryExtractor.from_llm(self.llm, self.memory_manager.config)
                self.last_memory_consolidation = self.memory_manager.consolidate(turn, extractor)
            except Exception as exc:
                self.last_memory_consolidation = ConsolidationReport(
                    turn_id=state.turn_id, state="failed", error_type=type(exc).__name__)

    def get_history(self) -> list[Message]:
        with self._exclusive():
            return deepcopy(self._history)

    def clear_history(self):
        """Clear recent conversation and receipts, preserving long-term memory."""
        self.clear_memory_session()

    def _result_metadata(self):
        return dict(recall=deepcopy(self.last_memory_recall),
                    consolidation=deepcopy(self.last_memory_consolidation),
                    context_chars=self.last_memory_context_chars)

    def clear_memory_session(self) -> None:
        """Clear recent scoped conversation; persisted memories and audit remain."""
        with self._exclusive():
            if self.memory_manager is not None and self.working_memory is not None:
                self.working_memory.clear_session(user_id=self.memory_manager.user_id,
                                                 session_id=self.memory_manager.session_id)
            elif self.working_memory is not None:
                raise ValueError("未绑定 manager 时请通过 WorkingMemory.clear_session 明确指定身份")
            self._history.clear()
            self.last_result = None
            self.current_turn_id = None
            self._current_history = []
            self._current_observations = []
            self._final_reasoning = None
            self.last_memory_recall = None
            self.last_memory_consolidation = None
            self.last_memory_context_chars = 0
