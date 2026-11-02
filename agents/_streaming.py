"""Assemble one fully exhausted model stream before dispatching any tools."""
from llms import LLMResponse, LLMResponseError, LLMStreamEvent, TokenUsage, ToolCall


class StreamContextLimit(Exception):
    pass


class ResponseAccumulator:
    def __init__(self, max_chars):
        self.max_chars, self.size = max_chars, 0
        self.text, self.reasoning, self.refusal, self.tools = [], [], [], {}
        self.finish, self.usage = None, None

    def add(self, event):
        if not isinstance(event, LLMStreamEvent):
            raise LLMResponseError("Stream must yield LLMStreamEvent.")
        if self.finish is not None and event.kind != "usage":
            raise LLMResponseError("Stream sent data after completion.")
        delta = ""
        if event.kind in ("text", "reasoning", "refusal"):
            delta = event.reasoning_content if event.kind == "reasoning" else event.text
            if not isinstance(delta, str):
                raise LLMResponseError("Invalid stream text.")
            {"text": self.text, "reasoning": self.reasoning, "refusal": self.refusal}[event.kind].append(delta)
        elif event.kind == "tool_call":
            if type(event.tool_index) is not int or event.tool_index < 0:
                raise LLMResponseError("Invalid stream tool index.")
            if any(value is not None and not isinstance(value, str) for value in (event.tool_id, event.tool_name)):
                raise LLMResponseError("Invalid stream tool fields.")
            parts = (event.tool_id or "", event.tool_name or "", event.arguments)
            if not all(isinstance(part, str) for part in parts):
                raise LLMResponseError("Invalid stream tool fields.")
            tool = self.tools.setdefault(event.tool_index, [[], [], []])
            for destination, part in zip(tool, parts):
                destination.append(part)
            delta = "".join(parts)
        elif event.kind == "finish":
            if event.finish_reason not in {"stop", "length", "tool_calls", "content_filter"}:
                raise LLMResponseError("Invalid stream finish reason.")
            self.finish = event.finish_reason
        elif event.kind == "usage":
            usage = event.usage
            if self.usage is not None or not isinstance(usage, TokenUsage) or any(
                    type(value) is not int or value < 0 for value in
                    (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)):
                raise LLMResponseError("Invalid stream usage.")
            self.usage = usage
        else:
            raise LLMResponseError("Unknown stream event.")
        self.size += len(delta)
        if self.size > self.max_chars:
            raise StreamContextLimit()

    def response(self):
        if self.finish is None:
            raise LLMResponseError("Stream ended without a finish reason.")
        if sorted(self.tools) != list(range(len(self.tools))):
            raise LLMResponseError("Stream tool indices must be contiguous.")
        calls = tuple(ToolCall(*("".join(parts) for parts in self.tools[index])) for index in sorted(self.tools))
        if any(not call.id.strip() or not call.name.strip() for call in calls):
            raise LLMResponseError("Stream contains an incomplete tool call.")
        if len({call.id for call in calls}) != len(calls) or (self.finish == "tool_calls" and not calls):
            raise LLMResponseError("Stream contains invalid tool calls.")
        return LLMResponse("stream", "stream", "".join(self.text), self.finish, tool_calls=calls,
            usage=self.usage, refusal="".join(self.refusal) or None,
            reasoning_content="".join(self.reasoning) if self.reasoning else None)
