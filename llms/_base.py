"""Configuration and SDK lifecycle shared by concrete clients."""
from contextlib import contextmanager
import logging
from time import monotonic
from typing import Any

from llms.config import LLMConfig
from llms.errors import LLMClosedError, LLMConfigurationError
from llms._requests import build_request

logger = logging.getLogger("hello_agent.llms")


class BaseLLMClient:
    _sdk_type: type

    def __init__(self, config: LLMConfig, *, sdk_client=None, owns_client: bool | None = None):
        """Consume validated config; injected SDK clients are borrowed by default."""
        if not isinstance(config, LLMConfig):
            raise LLMConfigurationError("config must be an LLMConfig instance.")
        if sdk_client is not None and not isinstance(sdk_client, self._sdk_type):
            raise LLMConfigurationError("Injected SDK client has the wrong sync/async type.")
        if owns_client is not None and type(owns_client) is not bool:
            raise LLMConfigurationError("owns_client must be a boolean.")
        if sdk_client is None and owns_client is False:
            raise LLMConfigurationError("Internally created clients must be owned.")
        self._config = config
        self._owns_client = sdk_client is None if owns_client is None else owns_client
        self._closed = False
        self._sdk_client = sdk_client if sdk_client is not None else self._create_client()

    @classmethod
    def from_env(cls, *, sdk_client=None, owns_client: bool | None = None, **configuration: Any):
        """Explicit convenience factory; direct construction never reads environment."""
        return cls(LLMConfig.from_env(**configuration), sdk_client=sdk_client, owns_client=owns_client)

    @property
    def config(self) -> LLMConfig:
        return self._config

    @property
    def closed(self) -> bool:
        return self._closed or self._sdk_client.is_closed()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(provider={self.config.provider!r}, closed={self.closed})"

    def _create_client(self):
        raise NotImplementedError

    def _ensure_open(self) -> None:
        if self.closed:
            raise LLMClosedError("LLM client is closed.")

    def _prepare_request(self, messages, temperature, stream: bool, options):
        self._ensure_open()
        return build_request(self.config, messages, temperature, stream, options)

    @contextmanager
    def _observe(self, operation: str):
        started, status = monotonic(), "ok"
        try:
            yield
        except BaseException as error:
            status = "error" if isinstance(error, Exception) else "cancelled"
            raise
        finally:
            # Never log prompts, output, keys, URLs, exception text or provider IDs.
            logger.info("llm_request", extra={"llm_operation": operation,
                        "llm_status": status, "llm_elapsed_ms": round((monotonic() - started) * 1000, 2)})
