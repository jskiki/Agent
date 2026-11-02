"""Synchronous OpenAI-compatible client for text and tool-calling Agents."""
from collections.abc import Iterator, Mapping, Sequence
from typing import Any
from openai import OpenAI
from llms._base import BaseLLMClient
from llms._requests import UNSET
from llms._responses import StreamState, decode_response
from llms.errors import TRANSPORT_ERRORS, LLMResponseError, translate_error
from llms.types import LLMResponse, LLMStreamEvent


class LLMClient(BaseLLMClient):
    """Synchronous completions with explicit configuration and SDK ownership."""
    _sdk_type = OpenAI

    def _create_client(self) -> OpenAI:
        return OpenAI(api_key=self.config.api_key.get_secret_value(), base_url=self.config.base_url,
                      timeout=self.config.timeout, max_retries=self.config.max_retries)

    def complete(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> LLMResponse:
        with self._observe("complete"):
            params, client_options = self._prepare_request(messages, temperature, False, options)
            try:
                raw = self._sdk_client.with_options(**client_options).chat.completions.create(**params)
            except TRANSPORT_ERRORS as error:
                raise translate_error(error) from None
            except (ValueError, TypeError):
                raise LLMResponseError("LLM provider response could not be decoded.") from None
            return decode_response(raw, self.config.max_response_chars)

    def complete_text(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> str:
        """Return a completed text answer; refusal, truncation and tools raise."""
        return self.complete(messages, temperature=temperature, **options).require_text()

    def stream(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> Iterator[LLMStreamEvent]:
        """Yield deltas; a finish event is provisional until iteration ends successfully.

        No retry is performed after stream creation. Close the iterator when
        stopping early (contextlib.closing is useful) to release its connection.
        """
        with self._observe("stream"):
            params, client_options = self._prepare_request(messages, temperature, True, options)
            state = StreamState(self.config.max_response_chars)
            try:
                response = self._sdk_client.with_options(**client_options).chat.completions.create(**params)
                try:
                    for chunk in response:
                        yield from state.events(chunk)
                    state.validate_end()
                finally:
                    response.close()
            except TRANSPORT_ERRORS as error:
                raise translate_error(error) from None
            except (ValueError, TypeError):
                raise LLMResponseError("LLM provider stream could not be decoded.") from None

    def stream_text(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> Iterator[str]:
        """Text deltas are provisional; tool/refusal/truncation/incomplete streams raise."""
        stream = self.stream(messages, temperature=temperature, **options)
        received_text = False
        try:
            for event in stream:
                if event.kind == "text":
                    received_text = received_text or bool(event.text.strip())
                    yield event.text
                elif event.kind in {"tool_call", "refusal"} or (event.kind == "finish" and event.finish_reason != "stop"):
                    raise LLMResponseError("Stream is not a completed text answer; use stream() to inspect it.")
            if not received_text:
                raise LLMResponseError("LLM returned an empty text stream.")
        finally:
            stream.close()

    def close(self) -> None:
        """Idempotent. Do not close a shared client while its requests are active."""
        if not self._closed:
            if self._owns_client:
                self._sdk_client.close()
            self._closed = True

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *exc):
        self.close()
