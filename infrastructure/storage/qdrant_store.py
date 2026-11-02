"""Qdrant REST 向量存储；独立集合与 payload 过滤隔离记忆。"""

import math
from dataclasses import dataclass, field
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx

from infrastructure.embedding import validate_vector
from infrastructure.settings import read_settings


class QdrantStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class QdrantConfig:
    url: str
    collection: str
    dimensions: int
    api_key: str = field(default="", repr=False)
    distance: str = "cosine"
    timeout: float = 30

    def __post_init__(self):
        if not self.url.startswith(("https://", "http://")) or not self.collection.strip():
            raise ValueError("需要 Qdrant URL 和集合名称")
        if type(self.dimensions) is not int or self.dimensions <= 0 or self.distance.lower() != "cosine":
            raise ValueError("本阶段使用正整数维度和 cosine 距离")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Qdrant timeout 必须为正数")

    @classmethod
    def from_env(cls):
        v = read_settings()
        return cls(url=v.get("QDRANT_URL", ""),
                   collection=v.get("QDRANT_MEMORY_COLLECTION", "agent_memories"),
                   dimensions=int(v.get("QDRANT_VECTOR_SIZE", "512")),
                   api_key=v.get("QDRANT_API_KEY", ""),
                   distance=v.get("QDRANT_DISTANCE", "cosine"), timeout=float(v.get("QDRANT_TIMEOUT", "30")))


class QdrantStore:
    payload_fields = ("user_id", "memory_type", "model_key", "memory_id", "session_id")

    def __init__(self, config: QdrantConfig, *, client: httpx.Client | None = None):
        self.config = config
        self._owned = client is None
        self._client = client or httpx.Client(timeout=config.timeout)
        self._path = "/collections/" + quote(config.collection, safe="")

    def _request(self, method, path, body=None, *, allow_missing=False):
        try:
            response = self._client.request(
                method, self.config.url.rstrip("/") + path, json=body,
                headers={"api-key": self.config.api_key} if self.config.api_key else {},
                timeout=self.config.timeout,
            )
            if allow_missing and response.status_code == 404:
                return None
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict) or data.get("status") != "ok":
                raise ValueError("Qdrant 操作未成功")
            return data["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            detail = f" (HTTP {exc.response.status_code})" if isinstance(exc, httpx.HTTPStatusError) else ""
            raise QdrantStorageError("Qdrant 请求失败或返回格式无效" + detail) from exc

    def ensure_collection(self):
        info = self._request("GET", self._path, allow_missing=True)
        if info is None:
            self._request("PUT", self._path, {"vectors": {"size": self.config.dimensions, "distance": "Cosine"}})
            info = self._request("GET", self._path)
        try:
            vectors = info["config"]["params"]["vectors"]
            valid = vectors["size"] == self.config.dimensions and vectors["distance"].lower() == "cosine"
        except (KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise ValueError("现有集合的维度或距离与配置不同；请使用新集合，禁止自动覆盖")
        # 云端过滤需要 keyword payload index；重复创建是幂等操作。
        for name in self.payload_fields:
            self._request("PUT", self._path + "/index?wait=true", {"field_name": name, "field_schema": "keyword"})

    @staticmethod
    def _filter(user_id, memory_type, model_key, **extra):
        fields = dict(user_id=user_id, memory_type=memory_type, model_key=model_key, **extra)
        if any(not isinstance(v, str) or not v.strip() for v in fields.values()):
            raise ValueError("向量过滤条件不能为空")
        return {"must": [{"key": k, "match": {"value": v}} for k, v in fields.items()]}

    def upsert(self, *, memory_id, user_id, memory_type, session_id, model_key, revision, vector):
        vector = validate_vector(vector, self.config.dimensions)
        self._filter(user_id, memory_type, model_key, memory_id=memory_id)
        point_id = str(uuid5(NAMESPACE_URL, model_key + ":" + memory_id))
        payload = dict(memory_id=memory_id, user_id=user_id, memory_type=memory_type,
                       session_id=session_id, model_key=model_key, revision=revision)
        self._request("PUT", self._path + "/points?wait=true", {"points": [{"id": point_id, "vector": vector, "payload": payload}]})

    def delete(self, *, memory_id, user_id, memory_type, model_key):
        self._request("POST", self._path + "/points/delete?wait=true", {
            "filter": self._filter(user_id, memory_type, model_key, memory_id=memory_id)})

    def search(self, vector, *, user_id, memory_type, model_key, session_id=None, limit=5, score_threshold=0.5):
        if type(limit) is not int or limit <= 0 or not math.isfinite(score_threshold) or not -1 <= score_threshold <= 1:
            raise ValueError("检索数量或余弦阈值无效")
        query_filter = self._filter(user_id, memory_type, model_key,
                                    **({"session_id": session_id} if session_id is not None else {}))
        result = self._request("POST", self._path + "/points/query", {
            "query": validate_vector(vector, self.config.dimensions), "filter": query_filter,
            "limit": limit, "score_threshold": score_threshold, "with_payload": True, "with_vector": False})
        try:
            points = result["points"]
            if not isinstance(points, list):
                raise ValueError("检索结果必须为列表")
            for point in points:
                if (not isinstance(point["payload"]["memory_id"], str)
                    or isinstance(point["score"], bool)
                    or not isinstance(point["score"], (int, float)) or not math.isfinite(point["score"])):
                    raise ValueError("检索结果无效")
            return points
        except (KeyError, TypeError, ValueError) as exc:
            raise QdrantStorageError("Qdrant 检索结果格式无效") from exc

    def close(self):
        if self._owned: self._client.close()

    def __enter__(self): return self
    def __exit__(self, *args): self.close()
