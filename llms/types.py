"""Provider-independent immutable response types."""
from dataclasses import dataclass, field
import json
from typing import Any, Literal
from llms.errors import LLMResponseError


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def parse_arguments(self) -> dict[str, Any]:
        """Decode only; tool schema validation and authorization belong to the Agent."""
        def reject_constant(value):
            raise ValueError

        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError
                result[key] = value
            return result

        try:
            arguments = json.loads(self.arguments, parse_constant=reject_constant,
                                   object_pairs_hook=unique_object)
            json.dumps(arguments, allow_nan=False)  # Also rejects overflow such as 1e999.
        except (ValueError, TypeError, RecursionError):
            raise LLMResponseError("Tool arguments must be valid JSON.") from None
        if not isinstance(arguments, dict):
            raise LLMResponseError("Tool arguments must be a JSON object.")
        return arguments

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "type": "function", "function": {
            "name": self.name, "arguments": self.arguments}}


@dataclass(frozen=True)
class LLMResponse:
    id: str
    model: str
    content: str | None
    finish_reason: str
    tool_calls: tuple[ToolCall, ...] = ()
    usage: TokenUsage | None = None
    request_id: str | None = None
    refusal: str | None = None
    reasoning_content: str | None = field(default=None, repr=False)

    def require_text(self) -> str:
        if self.finish_reason != "stop" or self.refusal or self.tool_calls:
            raise LLMResponseError("Response is not a completed text answer; use complete() to inspect it.")
        if not isinstance(self.content, str) or not self.content.strip():
            raise LLMResponseError("LLM returned an empty text answer.")
        return self.content

    def to_message(self, *, include_reasoning: bool = True) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            message["tool_calls"] = [call.to_dict() for call in self.tool_calls]
        if self.refusal:
            message["refusal"] = self.refusal
        if include_reasoning and self.reasoning_content is not None:
            message["reasoning_content"] = self.reasoning_content
        return message


@dataclass(frozen=True)
class LLMStreamEvent:
    kind: Literal["text", "reasoning", "tool_call", "refusal", "finish", "usage"]
    text: str = ""
    tool_index: int | None = None
    tool_id: str | None = None
    tool_name: str | None = None
    arguments: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    reasoning_content: str = field(default="", repr=False)
