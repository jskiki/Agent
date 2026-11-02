"""Public errors: provider bodies and credentials are never interpolated."""
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError
import httpx


class LLMError(RuntimeError):
    code = "llm_error"

    def __init__(self, message: str, *, status_code: int | None = None,
                 request_id: str | None = None, retryable: bool = False):
        super().__init__(message)
        self.status_code, self.request_id, self.retryable = status_code, request_id, retryable


class LLMConfigurationError(LLMError, ValueError):
    code = "configuration_error"


class LLMAuthenticationError(LLMError):
    code = "authentication_error"


class LLMRateLimitError(LLMError):
    code = "rate_limit"


class LLMTimeoutError(LLMError):
    code = "timeout"


class LLMConnectionError(LLMError):
    code = "connection_error"


class LLMRequestError(LLMError):
    code = "request_error"


class LLMResponseError(LLMError):
    code = "invalid_response"


class LLMClosedError(LLMError):
    code = "client_closed"


def translate_error(error: Exception) -> LLMError:
    """SDK retries have already run; retryable describes a future fresh request."""
    if isinstance(error, (APITimeoutError, httpx.TimeoutException)):
        return LLMTimeoutError("LLM request timed out.", retryable=True)
    if isinstance(error, (APIConnectionError, httpx.TransportError)):
        return LLMConnectionError("LLM connection failed.", retryable=True)
    if isinstance(error, APIStatusError):
        status = error.status_code
        metadata = {"status_code": status, "request_id": error.request_id,
                    "retryable": status in {408, 409, 429} or status >= 500}
        if status in {401, 403}:
            return LLMAuthenticationError("LLM authentication or permission denied.", **metadata)
        if status == 429:
            return LLMRateLimitError("LLM rate limit exceeded.", **metadata)
        return LLMRequestError("LLM provider rejected the request.", **metadata)
    return LLMResponseError("LLM provider returned an invalid response.")


TRANSPORT_ERRORS = (APIError, httpx.TransportError)
