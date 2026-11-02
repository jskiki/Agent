"""官方 Neo4j 驱动适配；仅执行固定、参数化的记忆图操作。

SDK 为可选依赖。未启用图记忆时，不要求安装 neo4j。
"""

import hashlib
import json
import math
from dataclasses import dataclass, field

from infrastructure.settings import read_settings
from memory.graph_schema import GraphQuery, GraphRelation

try:
    from neo4j import GraphDatabase
    from neo4j.exceptions import DriverError, Neo4jError
    DRIVER_ERRORS = (DriverError, Neo4jError, OSError)
except ImportError:
    GraphDatabase = None
    DRIVER_ERRORS = (OSError,)


class Neo4jStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class Neo4jConfig:
    uri: str
    username: str
    password: str = field(repr=False)
    database: str = "neo4j"
    max_connection_lifetime: float = 3600
    max_connection_pool_size: int = 50
    connection_timeout: float = 60
    transaction_timeout: float = 30
    max_transaction_retry_time: float = 5

    def __post_init__(self):
        if not self.uri.startswith(("neo4j://", "neo4j+s://", "neo4j+ssc://",
                                    "bolt://", "bolt+s://", "bolt+ssc://")):
            raise ValueError("需要有效的 Neo4j/Bolt URI")
        if any(not isinstance(v, str) or not v.strip() for v in (self.username, self.password, self.database)):
            raise ValueError("Neo4j 用户名、密码和数据库不能为空")
        if type(self.max_connection_pool_size) is not int or self.max_connection_pool_size <= 0:
            raise ValueError("Neo4j 连接池大小必须为正整数")
        for value in (self.max_connection_lifetime, self.connection_timeout,
                      self.transaction_timeout, self.max_transaction_retry_time):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError("Neo4j 超时、连接寿命和重试时间必须为有限正数")

    @classmethod
    def from_env(cls):
        v = read_settings()
        return cls(uri=v.get("NEO4J_URI", ""), username=v.get("NEO4J_USERNAME", ""),
                   password=v.get("NEO4J_PASSWORD", ""), database=v.get("NEO4J_DATABASE", "neo4j"),
                   max_connection_lifetime=float(v.get("NEO4J_MAX_CONNECTION_LIFETIME", "3600")),
                   max_connection_pool_size=int(v.get("NEO4J_MAX_CONNECTION_POOL_SIZE", "50")),
                   connection_timeout=float(v.get("NEO4J_CONNECTION_TIMEOUT", "60")),
                   transaction_timeout=float(v.get("NEO4J_TRANSACTION_TIMEOUT", "30")),
                   max_transaction_retry_time=float(v.get("NEO4J_MAX_TRANSACTION_RETRY_TIME", "5")))


def graph_id(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


class Neo4jStore:
    # 独立标签，不读写用户已有的其他图。predicate 是属性，不拼接关系类型。
    DELETE_RELATIONS = """MATCH ()-[r:AgentMemoryRelation {target:$target,user_id:$user_id,memory_id:$memory_id}]->()
        DELETE r"""
    DELETE_FACT = """MATCH (f:AgentMemoryFact {target:$target,user_id:$user_id,memory_id:$memory_id})
        DETACH DELETE f"""
    CLEAN_ENTITIES = """MATCH (e:AgentMemoryEntity {target:$target,user_id:$user_id})
        WHERE NOT (e)--() DELETE e"""
    UPSERT_FACT = """MERGE (f:AgentMemoryFact {id:$fact_id})
        SET f.target=$target,f.user_id=$user_id,f.memory_id=$memory_id,
            f.revision=$revision,f.session_id=$session_id,f.source=$source"""
    UPSERT_RELATIONS = """UNWIND $rows AS row
        MERGE (s:AgentMemoryEntity {id:row.subject_id})
        ON CREATE SET s.target=$target,s.user_id=$user_id,s.key=row.subject_key,s.name=row.subject_name
        MERGE (o:AgentMemoryEntity {id:row.object_id})
        ON CREATE SET o.target=$target,o.user_id=$user_id,o.key=row.object_key,o.name=row.object_name
        MERGE (s)-[r:AgentMemoryRelation {id:row.relation_id}]->(o)
        SET r.target=$target,r.user_id=$user_id,r.memory_id=$memory_id,
            r.revision=$revision,r.predicate=row.predicate"""
    SEARCH = """MATCH (s:AgentMemoryEntity)-[r:AgentMemoryRelation]->(o:AgentMemoryEntity)
        WHERE r.target=$target AND r.user_id=$user_id
          AND s.target=$target AND s.user_id=$user_id AND o.target=$target AND o.user_id=$user_id
          AND ($subject_key IS NULL OR s.key=$subject_key)
          AND ($predicate IS NULL OR r.predicate=$predicate)
          AND ($object_key IS NULL OR o.key=$object_key)
        MATCH (f:AgentMemoryFact {target:$target,user_id:$user_id,memory_id:r.memory_id})
        WHERE f.revision=r.revision AND ($session_id IS NULL OR f.session_id=$session_id)
        RETURN r.memory_id AS memory_id,r.revision AS revision,r.target AS target,
               r.user_id AS user_id,s.key AS subject_key,r.predicate AS predicate,o.key AS object_key
        ORDER BY memory_id,subject_key,predicate,object_key LIMIT $limit"""

    def __init__(self, config: Neo4jConfig, *, driver=None):
        self.config = config
        self._owned = driver is None
        self._schema_ready = False
        if driver is None:
            if GraphDatabase is None:
                raise ValueError("启用图记忆需要先运行 python -m pip install -r requirements-graph.txt")
            try:
                driver = GraphDatabase.driver(config.uri, auth=(config.username, config.password),
                    max_connection_lifetime=config.max_connection_lifetime,
                    max_connection_pool_size=config.max_connection_pool_size,
                    connection_timeout=config.connection_timeout,
                    max_transaction_retry_time=config.max_transaction_retry_time)
            except (ValueError, *DRIVER_ERRORS) as exc:
                raise Neo4jStorageError("Neo4j 驱动初始化失败") from exc
        self._driver = driver

    def _execute(self, statements: list[tuple[str, dict]], *, write: bool):
        def work(tx):
            output = []
            for query, parameters in statements:
                # 查询结果在事务关闭前消费，写入也等待服务确认。
                output = [dict(record) for record in tx.run(query, parameters)]
            return output
        work.timeout = self.config.transaction_timeout
        try:
            with self._driver.session(database=self.config.database) as session:
                return session.execute_write(work) if write else session.execute_read(work)
        except DRIVER_ERRORS as exc:
            # 不输出 URI、凭证或服务端可能带正文的异常信息。
            raise Neo4jStorageError("Neo4j 操作失败") from exc

    def ensure_schema(self):
        if self._schema_ready:
            return
        for name, label in (("agent_memory_entity_id", "AgentMemoryEntity"),
                            ("agent_memory_fact_id", "AgentMemoryFact")):
            self._execute([(f"CREATE CONSTRAINT {name} IF NOT EXISTS FOR (n:{label}) REQUIRE n.id IS UNIQUE", {})], write=True)
        self._schema_ready = True

    @staticmethod
    def _scope(target, user_id, memory_id):
        if any(not isinstance(v, str) or not v.strip() for v in (target, user_id, memory_id)):
            raise ValueError("图索引目标、用户和记忆 ID 不能为空")
        return dict(target=target, user_id=user_id, memory_id=memory_id)

    def upsert(self, *, memory_id, user_id, target, revision, session_id, source, relations):
        args = self._scope(target, user_id, memory_id)
        if not isinstance(revision, str) or not revision.strip():
            raise ValueError("图索引 revision 不能为空")
        relations = [GraphRelation.model_validate(r.model_dump() if isinstance(r, GraphRelation) else r) for r in relations]
        if not relations:
            return self.delete(memory_id=memory_id, user_id=user_id, target=target)
        rows = []
        for relation in relations:
            s, p, o = relation.identity()
            rows.append(dict(subject_id=graph_id(target, user_id, s), subject_key=s, subject_name=relation.subject.name,
                             object_id=graph_id(target, user_id, o), object_key=o, object_name=relation.object.name,
                             relation_id=graph_id(target, user_id, memory_id, s, p, o), predicate=p))
        args.update(fact_id=graph_id(target, user_id, memory_id), revision=revision,
                    session_id=session_id, source=source, rows=rows)
        self.ensure_schema()
        self._execute([(self.DELETE_RELATIONS, args), (self.UPSERT_FACT, args),
                       (self.UPSERT_RELATIONS, args), (self.CLEAN_ENTITIES, args)], write=True)

    def delete(self, *, memory_id, user_id, target):
        args = self._scope(target, user_id, memory_id)
        self.ensure_schema()
        self._execute([(self.DELETE_RELATIONS, args), (self.DELETE_FACT, args),
                       (self.CLEAN_ENTITIES, args)], write=True)

    def search(self, *, user_id, target, query: GraphQuery, session_id=None, limit=None):
        query = GraphQuery.model_validate(query.model_dump())
        args = self._scope(target, user_id, "query")
        args.pop("memory_id")
        args.update(query.model_dump(), session_id=session_id)
        # 索引层可多取一些，清除旧版本后再使用 query.limit 截断。
        args["limit"] = query.limit if limit is None else limit
        if type(args["limit"]) is not int or args["limit"] <= 0:
            raise ValueError("图检索 limit 必须是正整数")
        records = self._execute([(self.SEARCH, args)], write=False)
        if any(any(not isinstance(row.get(k), str) or not row[k].strip() for k in
                   ("memory_id", "revision", "target", "user_id", "subject_key", "predicate", "object_key")) for row in records):
            raise Neo4jStorageError("Neo4j 关系查询结果格式无效")
        return records

    def close(self):
        if self._owned:
            self._driver.close()

    def __enter__(self): return self
    def __exit__(self, *args): self.close()
