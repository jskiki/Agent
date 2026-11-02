"""Async counterpart; SDK pooling and cancellation stay within the caller's event loop."""
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any
from openai import AsyncOpenAI
from llms._base import BaseLLMClient
from llms._requests import UNSET
from llms._responses import StreamState, decode_response
from llms.errors import TRANSPORT_ERRORS, LLMResponseError, translate_error
from llms.types import LLMResponse, LLMStreamEvent


class AsyncLLMClient(BaseLLMClient):
    _sdk_type = AsyncOpenAI

    def _create_client(self) -> AsyncOpenAI:
        return AsyncOpenAI(api_key=self.config.api_key.get_secret_value(), base_url=self.config.base_url,
                           timeout=self.config.timeout, max_retries=self.config.max_retries)

    async def complete(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> LLMResponse:
        with self._observe("async_complete"):
            params, client_options = self._prepare_request(messages, temperature, False, options)
            try:
                raw = await self._sdk_client.with_options(**client_options).chat.completions.create(**params)
            except TRANSPORT_ERRORS as error:
                raise translate_error(error) from None
            except (ValueError, TypeError):
                raise LLMResponseError("LLM provider response could not be decoded.") from None
            return decode_response(raw, self.config.max_response_chars)

    async def complete_text(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> str:
        return (await self.complete(messages, temperature=temperature, **options)).require_text()

    async def stream(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> AsyncIterator[LLMStreamEvent]:
        with self._observe("async_stream"):
            params, client_options = self._prepare_request(messages, temperature, True, options)
            state = StreamState(self.config.max_response_chars)
            try:
                response = await self._sdk_client.with_options(**client_options).chat.completions.create(**params)
                try:
                    async for chunk in response:
                        for event in state.events(chunk):
                            yield event
                    state.validate_end()
                finally:
                    await response.close()
            except TRANSPORT_ERRORS as error:
                raise translate_error(error) from None
            except (ValueError, TypeError):
                raise LLMResponseError("LLM provider stream could not be decoded.") from None

    async def stream_text(self, messages: Sequence[Mapping[str, Any]], *, temperature=UNSET, **options) -> AsyncIterator[str]:
        stream = self.stream(messages, temperature=temperature, **options)
        received_text = False
        try:
            async for event in stream:
                if event.kind == "text":
                    received_text = received_text or bool(event.text.strip())
                    yield event.text
                elif event.kind in {"tool_call", "refusal"} or (event.kind == "finish" and event.finish_reason != "stop"):
                    raise LLMResponseError("Stream is not a completed text answer; use stream() to inspect it.")
            if not received_text:
                raise LLMResponseError("LLM returned an empty text stream.")
        finally:
            await stream.aclose()

    async def aclose(self) -> None:
        if not self._closed:
            if self._owns_client:
                await self._sdk_client.close()
            self._closed = True

    async def __aenter__(self):
        self._ensure_open()
        return self

    async def __aexit__(self, *exc):
        await self.aclose()
