"""Decode SDK responses and maintain request-local streaming state."""
from llms.errors import LLMResponseError
from llms.types import LLMResponse, LLMStreamEvent, TokenUsage, ToolCall

FINISH_REASONS = {"stop", "length", "tool_calls", "content_filter"}

def usage_from_sdk(usage) -> TokenUsage | None:
    if usage is None:
        return None
    values = (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)
    if any(type(value) is not int or value < 0 for value in values):
        raise LLMResponseError("Invalid token usage in response.")
    return TokenUsage(*values)


def decode_response(raw, max_chars: int) -> LLMResponse:
    try:
        if len(raw.choices) != 1 or raw.choices[0].index != 0:
            raise LLMResponseError("LLM must return exactly one choice.")
        choice = raw.choices[0]
        if choice.finish_reason not in FINISH_REASONS:
            raise LLMResponseError("LLM returned an unsupported finish reason.")
        message = choice.message
        content, refusal = message.content, getattr(message, "refusal", None)
        reasoning = getattr(message, "reasoning_content", None)
        if any(value is not None and not isinstance(value, str) for value in (content, refusal, reasoning)):
            raise LLMResponseError("LLM returned invalid text fields.")
        calls = []
        size = len(content or "") + len(refusal or "") + len(reasoning or "")
        for call in message.tool_calls or ():
            if call.type != "function" or not call.id or not call.function.name or not isinstance(call.function.arguments, str):
                raise LLMResponseError("Invalid function tool call.")
            size += len(call.function.arguments) + len(call.function.name) + len(call.id)
            calls.append(ToolCall(call.id, call.function.name, call.function.arguments))
        if len({call.id for call in calls}) != len(calls):
            raise LLMResponseError("Duplicate tool call IDs.")
        if choice.finish_reason == "tool_calls" and not calls:
            raise LLMResponseError("Tool finish reason has no tool calls.")
        if size > max_chars:
            raise LLMResponseError("LLM response exceeds the configured character budget.")
        if not isinstance(raw.id, str) or not isinstance(raw.model, str):
            raise LLMResponseError("Invalid completion metadata.")
        return LLMResponse(raw.id, raw.model, content, choice.finish_reason, tuple(calls),
                           usage_from_sdk(raw.usage), getattr(raw, "_request_id", None), refusal,
                           reasoning_content=reasoning)
    except (AttributeError, TypeError, ValueError, IndexError):
        raise LLMResponseError("LLM response is malformed.") from None


class StreamState:
    """Per-request state, never shared across concurrent streams."""
    def __init__(self, max_chars):
        self.max_chars, self.size, self.finish_reason = max_chars, 0, None
        self.tools = {}

    def events(self, chunk):
        try:
            events = []
            if chunk.choices:
                if len(chunk.choices) != 1 or chunk.choices[0].index != 0:
                    raise LLMResponseError("LLM stream must return exactly one choice.")
                choice, = chunk.choices
                delta = choice.delta
                if self.finish_reason is not None:
                    raise LLMResponseError("LLM stream sent a choice after completion.")
                if getattr(delta, "function_call", None):
                    raise LLMResponseError("Legacy function_call is unsupported; use tools.")
                reasoning = getattr(delta, "reasoning_content", None)
                if reasoning is not None:
                    if not isinstance(reasoning, str):
                        raise LLMResponseError("LLM stream protocol field is malformed.")
                    events.append(LLMStreamEvent("reasoning", reasoning_content=reasoning))
                    self.size += len(reasoning)
                for kind, value in (("text", delta.content), ("refusal", getattr(delta, "refusal", None))):
                    if value:
                        if not isinstance(value, str):
                            raise LLMResponseError("LLM stream text is malformed.")
                        events.append(LLMStreamEvent(kind, text=value))
                        self.size += len(value)
                for call in delta.tool_calls or ():
                    if type(call.index) is not int or call.index < 0 or call.type not in {None, "function"}:
                        raise LLMResponseError("LLM tool delta is malformed.")
                    tool = self.tools.setdefault(call.index, {"id": "", "name": ""})
                    tool_id = call.id or ""
                    name = call.function.name or "" if call.function else ""
                    arguments = call.function.arguments or "" if call.function else ""
                    if not all(isinstance(value, str) for value in (tool_id, name, arguments)):
                        raise LLMResponseError("LLM tool delta is malformed.")
                    tool["id"] += tool_id
                    tool["name"] += name
                    self.size += len(tool_id) + len(name) + len(arguments)
                    events.append(LLMStreamEvent("tool_call", tool_index=call.index,
                                  tool_id=call.id, tool_name=name or None, arguments=arguments))
                if choice.finish_reason is not None:
                    if choice.finish_reason not in FINISH_REASONS:
                        raise LLMResponseError("LLM stream returned an unsupported finish reason.")
                    self.finish_reason = choice.finish_reason
                    events.append(LLMStreamEvent("finish", finish_reason=self.finish_reason))
            if chunk.usage is not None:
                events.append(LLMStreamEvent("usage", usage=usage_from_sdk(chunk.usage)))
            if self.size > self.max_chars:
                raise LLMResponseError("LLM stream exceeds the configured character budget.")
            return events
        except (AttributeError, TypeError, ValueError, IndexError):
            raise LLMResponseError("LLM stream chunk is malformed.") from None

    def validate_end(self):
        if self.finish_reason is None:
            raise LLMResponseError("LLM stream ended without a finish reason.")
        if self.finish_reason == "tool_calls" and not self.tools:
            raise LLMResponseError("LLM stream has no tool calls.")
        if any(not tool["id"] or not tool["name"] for tool in self.tools.values()):
            raise LLMResponseError("LLM stream contains incomplete tool calls.")
        ids = [tool["id"] for tool in self.tools.values()]
        if len(set(ids)) != len(ids):
            raise LLMResponseError("LLM stream contains duplicate tool call IDs.")
