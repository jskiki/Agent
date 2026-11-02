"""构造Qdrant请求、发送请求、校验返回数据"""
import math
from uuid import NAMESPACE_URL, uuid5

from infrastructure.embedding import validate_vector
from infrastructure.settings import read_settings
from infrastructure.storage.qdrant_store import QdrantConfig, QdrantStore, QdrantStorageError


#文档向量存储的配置
class RAGQdrantConfig(QdrantConfig):
    #cls表示这个类本身，及cls为RAGQdrantConfig
    @classmethod
    def from_env(cls):
        values = read_settings()
        #Qdrant是存放一组向量数据的容器，可以类比为关系型数据库中的一张表
        collection = values.get("QDRANT_RAG_COLLECTION", "agent_documents")
        if collection == values.get("QDRANT_MEMORY_COLLECTION", "agent_memories"):
            raise ValueError("RAG 与记忆必须使用不同 Qdrant 集合")
        #distance为相似度计算方式
        return cls(url=values.get("QDRANT_URL", ""), collection=collection,
                   dimensions=int(values.get("EMBED_DIMENSIONS") or values.get("QDRANT_VECTOR_SIZE", "512")),
                   api_key=values.get("QDRANT_API_KEY", ""), distance=values.get("QDRANT_DISTANCE", "cosine"),
                   timeout=float(values.get("QDRANT_TIMEOUT", "30")))


#文档向量的存储操作，继承基础类的HTTP请求、集合管理和连接管理能力，重新实现文档分块需要的写入、删除和查询逻辑
class RAGQdrantStore(QdrantStore):
    payload_fields = ("user_id", "chunk_id", "document_id", "model_key")

    #构造过滤条件，将参数转换成Qdrant所需的过滤结构
    @staticmethod
    def _scope(user_id, model_key, **extra):
        fields = dict(user_id=user_id, model_key=model_key, **extra)
        if any(not isinstance(value, str) or not value.strip() for value in fields.values()):
            raise ValueError("Vector scope must be non-empty")
        return {"must": [{"key": key, "match": {"value": value}} for key, value in fields.items()]}

    def upsert(self, *, chunk_id, document_id, user_id, model_key, revision, vector):
        self._scope(user_id, model_key, chunk_id=chunk_id, document_id=document_id)
        if type(revision) is not int or revision <= 0:
            raise ValueError("Invalid document revision")
        payload = dict(chunk_id=chunk_id, document_id=document_id, user_id=user_id,
                       model_key=model_key, revision=revision)
        point_id = str(uuid5(NAMESPACE_URL, model_key + ":" + chunk_id))
        self._request("PUT", self._path + "/points?wait=true", {"points": [{
            "id": point_id, "vector": validate_vector(vector, self.config.dimensions), "payload": payload}]})

    def delete(self, *, chunk_id, user_id, model_key):
        self._request("POST", self._path + "/points/delete?wait=true", {
            "filter": self._scope(user_id, model_key, chunk_id=chunk_id)})

    def search(self, vector, *, user_id, model_key, document_id=None, limit=20, score_threshold=0.5):
        if (type(limit) is not int or not 1 <= limit <= 400 or type(score_threshold) not in (int, float)
                or not math.isfinite(score_threshold) or not -1 <= score_threshold <= 1):
            raise ValueError("Invalid vector search limits")
        scope = self._scope(user_id, model_key, **({"document_id": document_id} if document_id is not None else {}))
        result = self._request("POST", self._path + "/points/query", {
            "query": validate_vector(vector, self.config.dimensions), "filter": scope, "limit": limit,
            "score_threshold": score_threshold, "with_payload": True, "with_vector": False})
        try:
            points = result["points"]
            if not isinstance(points, list):
                raise ValueError
            for point in points:
                payload, score = point["payload"], point["score"]
                if (not all(isinstance(payload[key], str) and payload[key] for key in self.payload_fields)
                        or type(payload["revision"]) is not int or payload["revision"] <= 0
                        or type(score) not in (int, float) or not math.isfinite(score)
                        or not -1.000001 <= score <= 1.000001):
                    raise ValueError
            return points
        except (KeyError, TypeError, ValueError) as exc:
            raise QdrantStorageError("Invalid RAG vector response") from exc
