"""Immutable configuration; reading .env never changes the process environment."""
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import dotenv_values
from pydantic import SecretStr
from llms.errors import LLMConfigurationError

PROVIDERS = {
    "openai": ("OPENAI_API_KEY", "https://api.openai.com/v1"),
    "deepseek": ("DEEPSEEK_API_KEY", "https://api.deepseek.com/v1"),
    "modelscope": ("MODELSCOPE_API_KEY", "https://api-inference.modelscope.cn/v1"),
    "zhipu": ("ZHIPU_API_KEY", "https://open.bigmodel.cn/api/paas/v4"),
    "ollama": ("OLLAMA_API_KEY", "http://localhost:11434/v1"),
    "vllm": ("VLLM_API_KEY", "http://localhost:8000/v1"),
    "local": ("LOCAL_API_KEY", None),
    "auto": (None, None),
}
LOCAL_PROVIDERS = {"ollama", "vllm", "local"}
DEFAULT_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def text(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\x00"):
        raise LLMConfigurationError(f"{name} must be a non-empty single-line string.")
    return value.strip()


def number(value, name: str, *, minimum: float, maximum: float | None = None,
           inclusive: bool = True) -> float:
    try:
        valid = not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
    except OverflowError:
        valid = False
    if not valid:
        raise LLMConfigurationError(f"{name} must be a finite number.")
    if (value < minimum if inclusive else value <= minimum) or (maximum is not None and value > maximum):
        raise LLMConfigurationError(f"{name} is outside the allowed range.")
    return float(value)


def integer(value, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise LLMConfigurationError(f"{name} must be an integer >= {minimum}.")
    return value


def endpoint(value: str) -> str:
    value = text(value, "base_url")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        valid = (parsed.scheme in {"http", "https"} and parsed.hostname and
                 parsed.username is None and parsed.password is None and
                 not parsed.query and not parsed.fragment and
                 not any(c.isspace() for c in value) and (port is None or port > 0))
    except ValueError:
        valid = False
    if not valid:
        raise LLMConfigurationError("base_url must be an HTTP(S) URL without credentials, query or fragment.")
    return value.rstrip("/")


def provider_from_url(value: str) -> str:
    parsed = urlsplit(endpoint(value))
    for provider, (_, default) in PROVIDERS.items():
        if default and provider not in LOCAL_PROVIDERS and parsed.hostname == urlsplit(default).hostname:
            return provider
    if parsed.hostname in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
        return {11434: "ollama", 8000: "vllm"}.get(parsed.port, "local")
    return "auto"


def validate_provider_endpoint(provider: str, base_url: str) -> str:
    provider = text(provider, "provider").lower()
    if provider not in PROVIDERS:
        raise LLMConfigurationError("Unsupported provider.")
    detected = provider_from_url(base_url)
    if provider == "auto":
        return detected
    allowed = {provider, "auto", "local"}
    if provider == "local":
        allowed |= LOCAL_PROVIDERS
    if detected not in allowed:
        raise LLMConfigurationError("provider conflicts with base_url.")
    return provider


@dataclass(frozen=True, kw_only=True)
class LLMConfig:
    model: str
    api_key: SecretStr = field(repr=False)
    base_url: str
    provider: str = "auto"
    timeout: float = 60.0
    max_retries: int = 2
    temperature: float | None = 0.0
    max_tokens: int | None = None
    max_response_chars: int = 1_000_000

    @classmethod
    def from_env(cls, *, model: str | None = None, api_key: str | None = None,
                 base_url: str | None = None, provider: str = "auto",
                 timeout: float | None = None, max_retries: int | None = None,
                 temperature: float | None = 0.0, max_tokens: int | None = None,
                 max_response_chars: int = 1_000_000,
                 env_file: str | Path | None = DEFAULT_ENV_FILE) -> "LLMConfig":
        """Resolve explicit overrides > process environment > the selected .env file."""
        return _resolve_environment(
            model=model, api_key=api_key, base_url=base_url, provider=provider,
            timeout=timeout, max_retries=max_retries, temperature=temperature,
            max_tokens=max_tokens, max_response_chars=max_response_chars, env_file=env_file)

    def __post_init__(self):
        object.__setattr__(self, "model", text(self.model, "model"))
        key = self.api_key.get_secret_value() if isinstance(self.api_key, SecretStr) else self.api_key
        object.__setattr__(self, "api_key", SecretStr(text(key, "api_key")))
        object.__setattr__(self, "base_url", endpoint(self.base_url))
        object.__setattr__(self, "provider", validate_provider_endpoint(self.provider, self.base_url))
        number(self.timeout, "timeout", minimum=0, inclusive=False)
        integer(self.max_retries, "max_retries")
        integer(self.max_response_chars, "max_response_chars", minimum=1)
        if self.temperature is not None:
            number(self.temperature, "temperature", minimum=0, maximum=2)
        if self.max_tokens is not None:
            integer(self.max_tokens, "max_tokens", minimum=1)


def _resolve_environment(*, model=None, api_key=None, base_url=None, provider="auto",
                   timeout=None, max_retries=None, temperature=0.0, max_tokens=None,
                   max_response_chars=1_000_000, env_file=DEFAULT_ENV_FILE) -> LLMConfig:
    settings = {}
    if env_file is not None:
        settings.update({k: v for k, v in dotenv_values(env_file, interpolate=False).items() if v is not None})
    settings.update(os.environ)
    requested = text(provider, "provider").lower()
    if requested not in PROVIDERS:
        raise LLMConfigurationError("Unsupported provider.")
    explicit_url = endpoint(base_url) if base_url is not None else None
    env_url = settings.get("LLM_BASE_URL") or None
    actual_url = explicit_url or env_url
    if requested == "auto":
        if actual_url:
            resolved = provider_from_url(actual_url)
        else:
            candidates = [p for p, (key, _) in PROVIDERS.items() if key and settings.get(key)]
            if len(candidates) > 1:
                raise LLMConfigurationError("Multiple provider credentials found; specify provider or base_url.")
            resolved = candidates[0] if candidates else "auto"
    else:
        resolved = requested
        if explicit_url:
            validate_provider_endpoint(resolved, explicit_url)
    # Ignore an invalid unrelated environment endpoint when explicit settings
    # already selected a provider/endpoint. Never borrow its credentials.
    try:
        generic = not env_url or provider_from_url(env_url) == resolved
        if explicit_url and env_url and endpoint(env_url) != explicit_url:
            generic = (resolved not in LOCAL_PROVIDERS and resolved != "auto" and
                       provider_from_url(env_url) == resolved and provider_from_url(explicit_url) == resolved)
    except LLMConfigurationError:
        generic = False
    if explicit_url and provider_from_url(explicit_url) == "auto" and not env_url:
        generic = False
    key_env, default_url = PROVIDERS[resolved]
    resolved_url = explicit_url or (env_url if generic else None) or default_url
    generic_key = settings.get("LLM_API_KEY") if generic else None
    dedicated_key = settings.get(key_env) if key_env else None
    if api_key is None:
        api_key = ((generic_key or dedicated_key) if generic and env_url else (dedicated_key or generic_key))
        if not api_key and resolved in LOCAL_PROVIDERS:
            api_key = "local-not-required"
    if model is None:
        model = settings.get(f"{resolved.upper()}_MODEL_ID") or (settings.get("LLM_MODEL_ID") if generic else None)
    try:
        resolved_timeout = float(settings.get("LLM_TIMEOUT", "60")) if timeout is None else timeout
        resolved_retries = int(settings.get("LLM_MAX_RETRIES", "2")) if max_retries is None else max_retries
    except (TypeError, ValueError):
        raise LLMConfigurationError("Invalid LLM_TIMEOUT or LLM_MAX_RETRIES.") from None
    return LLMConfig(model=model, api_key=api_key, base_url=resolved_url, provider=resolved,
                     timeout=resolved_timeout, max_retries=resolved_retries, temperature=temperature,
                     max_tokens=max_tokens, max_response_chars=max_response_chars)
