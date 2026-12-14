"""基于 httpx 的轻量联网搜索客户端（支持 Tavily 与 SerpAPI，零额外 SDK 依赖）。"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx

from infrastructure.settings import read_settings


WebSearchProvider = Literal["auto", "tavily", "serpapi"]
WebSearchTopic = Literal["general", "news"]
WebSearchDepth = Literal["basic", "advanced"]


class WebSearchError(RuntimeError):
    """联网搜索请求失败或响应格式无效。"""


class WebSearchConfigError(WebSearchError):
    """未配置可用的联网搜索 API 凭证或配置无效。"""


@dataclass(frozen=True)
class WebSearchHit:
    title: str
    url: str
    snippet: str
    source: str
    published_date: str | None = None
    score: float | None = None


@dataclass(frozen=True)
class WebSearchReport:
    query: str
    provider: str
    hits: tuple[WebSearchHit, ...] = ()


class WebSearchClient(Protocol):
    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        topic: WebSearchTopic = "general",
        search_depth: WebSearchDepth = "basic",
    ) -> WebSearchReport: ...

    def close(self) -> None: ...


def _safe_http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return url


def _clean_text(value: object, max_chars: int = 2000) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_chars]


@dataclass(frozen=True)
class WebSearchConfig:
    provider: WebSearchProvider = "auto"
    tavily_api_key: str = field(default="", repr=False)
    serpapi_api_key: str = field(default="", repr=False)
    tavily_base_url: str = "https://api.tavily.com"
    serpapi_base_url: str = "https://serpapi.com"
    timeout: float = 15.0
    max_results_cap: int = 10

    def __post_init__(self):
        if self.provider not in ("auto", "tavily", "serpapi"):
            raise WebSearchConfigError("WEB_SEARCH_PROVIDER 必须为 auto、tavily 或 serpapi")
        for attr in ("tavily_base_url", "serpapi_base_url"):
            url = getattr(self, attr).strip().rstrip("/")
            if not _safe_http_url(url):
                raise WebSearchConfigError(f"{attr} 必须是有效的 http/https 地址")
            object.__setattr__(self, attr, url)
        object.__setattr__(self, "tavily_api_key", self.tavily_api_key.strip())
        object.__setattr__(self, "serpapi_api_key", self.serpapi_api_key.strip())
        if (
            type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise WebSearchConfigError("WEB_SEARCH_TIMEOUT 必须为正数")
        if type(self.max_results_cap) is not int or not 1 <= self.max_results_cap <= 10:
            raise WebSearchConfigError("max_results_cap 必须为 1 到 10 的整数")

    @property
    def resolved_provider(self) -> Literal["tavily", "serpapi"]:
        if self.provider == "tavily":
            if not self.tavily_api_key:
                raise WebSearchConfigError("未配置 TAVILY_API_KEY")
            return "tavily"
        if self.provider == "serpapi":
            if not self.serpapi_api_key:
                raise WebSearchConfigError("未配置 SERPAPI_API_KEY")
            return "serpapi"
        if self.tavily_api_key:
            return "tavily"
        if self.serpapi_api_key:
            return "serpapi"
        raise WebSearchConfigError("未配置 TAVILY_API_KEY 或 SERPAPI_API_KEY")

    @classmethod
    def from_env(cls, *, env_file=None) -> WebSearchConfig:
        values = read_settings() if env_file is None else read_settings(env_file=env_file)
        provider = values.get("WEB_SEARCH_PROVIDER", "auto").lower()
        timeout_raw = values.get("WEB_SEARCH_TIMEOUT", "15")
        try:
            timeout = float(timeout_raw)
        except ValueError as exc:
            raise WebSearchConfigError("WEB_SEARCH_TIMEOUT 格式无效") from exc
        config = cls(
            provider=provider,  # type: ignore[arg-type]
            tavily_api_key=values.get("TAVILY_API_KEY", ""),
            serpapi_api_key=values.get("SERPAPI_API_KEY", ""),
            tavily_base_url=values.get("TAVILY_BASE_URL", "https://api.tavily.com"),
            serpapi_base_url=values.get("SERPAPI_BASE_URL", "https://serpapi.com"),
            timeout=timeout,
        )
        # 在初始化阶段校验至少有一个可用凭证，便于调用方明确记录初始化错误。
        _ = config.resolved_provider
        return config


class HTTPWebSearchClient:
    """使用 httpx 直连搜索 REST API；所有错误均脱敏，不泄露密钥或原始请求参数。"""

    def __init__(self, config: WebSearchConfig, *, client: httpx.Client | None = None):
        self.config = config
        self._provider = config.resolved_provider
        self._owned = client is None
        self._client = client or httpx.Client(timeout=config.timeout, follow_redirects=False)

    @property
    def provider(self) -> Literal["tavily", "serpapi"]:
        return self._provider

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        topic: WebSearchTopic = "general",
        search_depth: WebSearchDepth = "basic",
    ) -> WebSearchReport:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("搜索关键词不能为空")
        cleaned = query.strip()
        if len(cleaned) > 400:
            raise ValueError("搜索关键词长度不能超过 400 字符")
        if type(limit) is not int or not 1 <= limit <= self.config.max_results_cap:
            raise ValueError(f"limit 必须是 1 到 {self.config.max_results_cap} 的整数")
        if topic not in ("general", "news"):
            raise ValueError("topic 必须为 general 或 news")
        if search_depth not in ("basic", "advanced"):
            raise ValueError("search_depth 必须为 basic 或 advanced")

        if self._provider == "tavily":
            hits = self._search_tavily(cleaned, limit=limit, topic=topic, search_depth=search_depth)
        else:
            hits = self._search_serpapi(cleaned, limit=limit, topic=topic)
        return WebSearchReport(query=cleaned, provider=self._provider, hits=tuple(hits))

    def _search_tavily(
        self,
        query: str,
        *,
        limit: int,
        topic: WebSearchTopic,
        search_depth: WebSearchDepth,
    ) -> list[WebSearchHit]:
        payload = {
            "api_key": self.config.tavily_api_key,
            "query": query,
            "max_results": limit,
            "topic": topic,
            "search_depth": search_depth,
            "include_answer": False,
        }
        try:
            response = self._client.post(
                f"{self.config.tavily_base_url}/search",
                json=payload,
                timeout=self.config.timeout,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("results", []), list):
                raise ValueError("Tavily 响应结构无效")
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise self._redacted_error("Tavily", exc) from None

        hits: list[WebSearchHit] = []
        seen_urls: set[str] = set()
        for row in data.get("results", []):
            if not isinstance(row, dict):
                continue
            url = _safe_http_url(row.get("url"))
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = _clean_text(row.get("title"), 300) or urlsplit(url).netloc
            snippet = _clean_text(row.get("content") or row.get("snippet"), 2000)
            published = _clean_text(row.get("published_date"), 64) or None
            raw_score = row.get("score")
            score = (
                round(float(raw_score), 4)
                if type(raw_score) in (int, float) and math.isfinite(raw_score)
                else None
            )
            hits.append(
                WebSearchHit(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source=urlsplit(url).netloc,
                    published_date=published,
                    score=score,
                )
            )
            if len(hits) >= limit:
                break
        return hits

    def _search_serpapi(
        self,
        query: str,
        *,
        limit: int,
        topic: WebSearchTopic,
    ) -> list[WebSearchHit]:
        params: dict[str, object] = {
            "engine": "google",
            "q": query,
            "api_key": self.config.serpapi_api_key,
            "num": limit,
            "hl": "zh-cn",
        }
        if topic == "news":
            params["tbm"] = "nws"
        try:
            response = self._client.get(
                f"{self.config.serpapi_base_url}/search.json",
                params=params,
                timeout=self.config.timeout,
            )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("SerpAPI 响应结构无效")
            if data.get("error"):
                raise ValueError("SerpAPI 返回错误状态")
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise self._redacted_error("SerpAPI", exc) from None

        raw_rows = data.get("news_results") if topic == "news" else data.get("organic_results")
        if not isinstance(raw_rows, list):
            raw_rows = []
        hits: list[WebSearchHit] = []
        seen_urls: set[str] = set()
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            url = _safe_http_url(row.get("link"))
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            title = _clean_text(row.get("title"), 300) or urlsplit(url).netloc
            snippet = _clean_text(row.get("snippet"), 2000)
            published = _clean_text(row.get("date"), 64) or None
            source_label = _clean_text(row.get("source"), 120) or urlsplit(url).netloc
            hits.append(
                WebSearchHit(
                    title=title,
                    url=url,
                    snippet=snippet,
                    source=source_label,
                    published_date=published,
                )
            )
            if len(hits) >= limit:
                break
        return hits

    @staticmethod
    def _redacted_error(provider_label: str, exc: Exception) -> WebSearchError:
        # 绝不传播 URL 查询参数、请求头或响应正文，避免泄露 API 密钥。
        if isinstance(exc, httpx.TimeoutException):
            return WebSearchError(f"{provider_label} 联网搜索请求超时")
        if isinstance(exc, httpx.HTTPStatusError):
            return WebSearchError(f"{provider_label} 联网搜索请求失败 (HTTP {exc.response.status_code})")
        if isinstance(exc, httpx.HTTPError):
            return WebSearchError(f"{provider_label} 联网搜索网络连接失败")
        return WebSearchError(f"{provider_label} 联网搜索返回格式无效")

    def close(self) -> None:
        if self._owned:
            self._client.close()

    def __enter__(self) -> HTTPWebSearchClient:
        return self

    def __exit__(self, *args) -> None:
        self.close()
