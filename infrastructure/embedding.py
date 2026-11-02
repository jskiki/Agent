"""OpenAI 兼容的 HTTP embedding 服务，可被记忆与 RAG 共用。"""

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from infrastructure.settings import read_settings


class EmbeddingError(RuntimeError):
    """请求失败或返回的向量不符合数据契约。"""


class EmbeddingService(Protocol):
    dimensions: int
    model_key: str

    def embed(self, text: str) -> list[float]: ...


def validate_vector(vector, dimensions: int) -> list[float]:
    if not isinstance(vector, (list, tuple)) or len(vector) != dimensions:
        raise ValueError(f"向量维度必须为 {dimensions}")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
        raise ValueError("向量必须包含有限数值")
    if not any(x != 0 for x in vector):
        raise ValueError("向量不能全部为零")
    return [float(x) for x in vector]


@dataclass(frozen=True)
class EmbeddingConfig:
    model: str
    dimensions: int
    base_url: str
    api_key: str = field(repr=False)
    provider: str = "dashscope"
    timeout: float = 30
    send_dimensions: bool = True

    def __post_init__(self):
        if not self.model.strip() or not self.api_key or not self.base_url.startswith(("https://", "http://")):
            raise ValueError("需要配置 embedding 模型、API key 和兼容接口地址")
        base = self.base_url.rstrip("/")
        parsed = urlsplit(base)
        if self.provider == "dashscope" and parsed.hostname in (
            "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com",
        ) and not parsed.path:
            base += "/compatible-mode/v1"
        if base.endswith("/embeddings"):
            base = base.removesuffix("/embeddings")
        object.__setattr__(self, "base_url", base)
        if type(self.dimensions) is not int or self.dimensions <= 0 or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("维度和超时必须为正数")
        if self.provider == "dashscope" and self.model == "text-embedding-v4":
            if self.dimensions not in (64, 128, 256, 512, 768, 1024, 1536, 2048):
                raise ValueError("text-embedding-v4 不支持该维度；可使用 512 等官方支持值")

    @classmethod
    def from_env(cls):
        values = read_settings()
        provider = values.get("EMBED_MODEL_TYPE", "dashscope")
        if provider not in ("dashscope", "openai", "compatible"):
            raise ValueError("本阶段支持 dashscope/openai/compatible HTTP embedding")
        dimension = int(values.get("EMBED_DIMENSIONS") or values.get("QDRANT_VECTOR_SIZE", "512"))
        return cls(
            model=values.get("EMBED_MODEL_NAME", ""), dimensions=dimension,
            base_url=values.get("EMBED_BASE_URL", ""), api_key=values.get("EMBED_API_KEY", ""),
            provider=provider, timeout=float(values.get("EMBED_TIMEOUT", "30")),
            send_dimensions=values.get("EMBED_SEND_DIMENSIONS", "true").lower() == "true",
        )


class HTTPEmbedding:
    def __init__(self, config: EmbeddingConfig, *, client: httpx.Client | None = None):
        self.config = config
        self.dimensions = config.dimensions
        signature = json.dumps([config.provider, config.base_url.rstrip("/"), config.model,
                                config.dimensions], ensure_ascii=False)
        self.model_key = hashlib.sha256(signature.encode()).hexdigest()
        self._owned = client is None
        self._client = client or httpx.Client(timeout=config.timeout)

    def embed(self, text: str) -> list[float]:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("embedding 输入不能为空")
        body = {"model": self.config.model, "input": text, "encoding_format": "float"}
        if self.config.send_dimensions:
            body["dimensions"] = self.dimensions
        try:
            response = self._client.post(
                self.config.base_url.rstrip("/") + "/embeddings", json=body,
                headers={"Authorization": "Bearer " + self.config.api_key}, timeout=self.config.timeout,
            )
            response.raise_for_status()
            data = response.json()["data"]
            if len(data) != 1 or data[0]["index"] != 0:
                raise ValueError("embedding 返回条数或顺序无效")
            return validate_vector(data[0]["embedding"], self.dimensions)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            # 不传播响应正文或请求头，防止错误信息带出凭证。
            detail = f" (HTTP {exc.response.status_code})" if isinstance(exc, httpx.HTTPStatusError) else ""
            raise EmbeddingError("embedding 请求失败或返回格式无效" + detail) from exc

    def close(self):
        if self._owned:
            self._client.close()

    def __enter__(self): return self
    def __exit__(self, *args): self.close()
