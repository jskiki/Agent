"""Validate and copy provider-neutral request data before transport access."""
from collections.abc import Mapping, Sequence
from copy import deepcopy
import json
from typing import Any

from llms.config import LLMConfig, integer, number
from llms.errors import LLMConfigurationError

UNSET = object()
# Deliberate Chat Completions subset. Provider extensions go through extra_body.
OPTIONS = {
    "max_tokens", "max_completion_tokens", "top_p", "stop", "seed",
    "frequency_penalty", "presence_penalty", "tools", "tool_choice",
    "parallel_tool_calls", "response_format", "reasoning_effort", "user",
    "logprobs", "top_logprobs", "service_tier", "store", "metadata",
    "prediction", "extra_body", "extra_headers", "extra_query", "stream_options", "n",
}
ROLES = {"system", "developer", "user", "assistant", "tool"}


def json_copy(value, message):
    try:
        json.dumps(value, allow_nan=False)
        return deepcopy(value)
    except (TypeError, ValueError, RecursionError):
        raise LLMConfigurationError(message) from None


def validate_messages(messages) -> list[dict[str, Any]]:
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)) or not messages:
        raise LLMConfigurationError("messages must be a non-empty sequence of mappings.")
    result = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise LLMConfigurationError("Every message must be a mapping.")
        message = dict(message)
        role, content = message.get("role"), message.get("content")
        if not isinstance(role, str) or role not in ROLES:
            raise LLMConfigurationError("Unsupported message role.")
        if content is None:
            if role != "assistant" or not (message.get("tool_calls") or message.get("refusal")):
                raise LLMConfigurationError("Message content is required unless the assistant calls a tool or refuses.")
        elif not isinstance(content, (str, list)):
            raise LLMConfigurationError("Message content must be text or a list of content parts.")
        if "reasoning_content" in message and (role != "assistant" or not isinstance(message["reasoning_content"], str)):
            raise LLMConfigurationError("reasoning_content requires assistant text protocol data.")
        if role == "tool" and (not isinstance(message.get("tool_call_id"), str) or not message["tool_call_id"]):
            raise LLMConfigurationError("Tool messages require tool_call_id.")
        result.append(json_copy(message, "Messages must contain finite JSON data."))
    return result


def build_request(config: LLMConfig, messages, temperature, stream: bool, options):
    options = dict(options)
    timeout = options.pop("timeout", config.timeout)
    retries = options.pop("max_retries", config.max_retries)
    number(timeout, "timeout", minimum=0, inclusive=False)
    integer(retries, "max_retries")
    if options.keys() - OPTIONS:
        raise LLMConfigurationError("Unsupported completion option.")
    if type(options.get("n", 1)) is not int or options.get("n", 1) != 1:
        raise LLMConfigurationError("Only n=1 is supported.")
    if not stream and "stream_options" in options:
        raise LLMConfigurationError("stream_options requires stream().")
    temperature = config.temperature if temperature is UNSET else temperature
    if temperature is not None:
        number(temperature, "temperature", minimum=0, maximum=2)
    if "max_tokens" not in options and "max_completion_tokens" not in options and config.max_tokens is not None:
        options["max_tokens"] = config.max_tokens
    if "max_tokens" in options and "max_completion_tokens" in options:
        raise LLMConfigurationError("Use max_tokens or max_completion_tokens, not both.")
    for name in ("max_tokens", "max_completion_tokens", "top_logprobs"):
        if name in options:
            integer(options[name], name, minimum=0 if name == "top_logprobs" else 1)
    for name, lower, upper in (("top_p", 0, 1), ("frequency_penalty", -2, 2), ("presence_penalty", -2, 2)):
        if name in options:
            number(options[name], name, minimum=lower, maximum=upper)
    if "tools" in options:
        tools = options["tools"]
        if not isinstance(tools, list) or not tools:
            raise LLMConfigurationError("tools must be a non-empty list of function definitions.")
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
                raise LLMConfigurationError("Only function tools are supported.")
            function = tool["function"]
            if not isinstance(function.get("name"), str) or not function["name"]:
                raise LLMConfigurationError("Tool functions require a name.")
    if "tool_choice" in options and "tools" not in options and options["tool_choice"] != "none":
        raise LLMConfigurationError("tool_choice requires tools.")
    for name in ("extra_body", "extra_query"):
        if name in options:
            extra = options[name]
            if not isinstance(extra, dict) or extra.keys() & (OPTIONS | {"messages", "model", "stream", "temperature"}):
                raise LLMConfigurationError("Provider extensions cannot override managed request fields.")
    params = {"model": config.model, "messages": validate_messages(messages), "stream": stream,
              **json_copy(options, "Completion options must contain finite JSON data.")}
    if temperature is not None:
        params["temperature"] = temperature
    return params, {"timeout": timeout, "max_retries": retries}

