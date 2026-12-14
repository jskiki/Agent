"""有身份范围和按 action 校验的记忆工具。"""

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError

from memory.base import Importance, MemoryStorageError, MemoryUpdate, NonEmptyText
from memory.facts import FactConflictError
from memory.manager import MemoryManager, SupportedMemoryType
from memory.graph_schema import GraphRelation
from memory.synchronization import MemorySyncBusyError, BUSY_MESSAGE
from tools.base import Tool, ToolParameter
from tools.schema import inline_model_schema


Limit = Annotated[int, Field(strict=True, ge=1, le=100)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AddRequest(Request):
    action: Literal["add"]
    memory_type: SupportedMemoryType = "episodic"
    content: NonEmptyText
    importance: Importance = 0.5
    source: NonEmptyText | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    expires_at: datetime | None = None
    fact_key: NonEmptyText | None = None
    evidence_type: Literal["user_explicit", "verified_document"] | None = None
    relations: list[GraphRelation] | None = Field(default=None, max_length=20)


class GetRequest(Request):
    action: Literal["get", "delete"]
    memory_type: SupportedMemoryType | None = None
    memory_id: NonEmptyText


class UpdateRequest(Request):
    action: Literal["update"]
    memory_type: SupportedMemoryType | None = None
    memory_id: NonEmptyText
    changes: MemoryUpdate


class SearchRequest(Request):
    action: Literal["search"]
    memory_type: SupportedMemoryType | None = None
    query: NonEmptyText
    limit: Limit = 5
    current_session_only: bool = Field(default=False, strict=True)


class RecentRequest(Request):
    action: Literal["recent"]
    memory_type: SupportedMemoryType = "episodic"
    limit: Limit = 5
    current_session_only: bool = Field(default=False, strict=True)
    since: datetime | None = None
    until: datetime | None = None


class SyncRequest(Request):
    action: Literal["sync"]
    memory_type: SupportedMemoryType = "episodic"
    limit: Limit = 100
    index: Literal["vector", "graph"] = "vector"


class GraphSearchRequest(Request):
    action: Literal["graph_search"]
    memory_type: Literal["semantic"] = "semantic"
    subject_key: NonEmptyText | None = None
    predicate: NonEmptyText | None = None
    object_key: NonEmptyText | None = None
    limit: Limit = 5
    current_session_only: bool = Field(default=False, strict=True)


class HistoryRequest(Request):
    action: Literal["history"]
    memory_type: Literal["semantic"] = "semantic"
    memory_id: NonEmptyText
    limit: Limit = 20


REQUEST = TypeAdapter(Annotated[
    AddRequest | GetRequest | UpdateRequest | SearchRequest | RecentRequest | SyncRequest | HistoryRequest | GraphSearchRequest,
    Field(discriminator="action"),
])


class MemoryTool(Tool):
    def __init__(self, manager: MemoryManager):
        self._manager = manager
        super().__init__("memory", (
            "保存和查询用户事件、长期偏好及稳定事实，不用于浏览项目文件、导出报告或存储知识库全文。"
            "身份由应用绑定，禁止传 user_id/session_id。"
            f"当前可用类型：{', '.join(manager.available_types)}。working 是当前会话临时记录，"
            "episodic 是事件；semantic 是长期偏好和稳定事实。"
            "用户明确要求记住偏好或事实时使用 semantic，并必填 source（如用户本轮消息），"
            "可用 fact_key 标识单项事实（如 user.preference.answer_style）；"
            "解释风格偏好推荐 key=user.preference.answer_style，回答语言偏好推荐 key=user.preference.language，"
            "自动召回启用时，应用会在回答前直接读取这两项当前偏好作为参考。"
            "同 key 不同正文会返回 fact_conflict；若冲突反馈已给出 existing_memory_id 且用户本轮已明确提供更新内容，"
            "可直接用该 memory_id 调用 update（无需再调用 get/search）；否则先查询实际 ID 再更新。"
            "当用户明确要求删除记忆且已有工具结果唯一确定目标 memory_id 时，直接调用 delete 执行删除，无需重复追问确认；"
            "仅当存在多条候选无法确定目标时再向用户澄清。"
            "纠正 semantic 正文时 changes 必须同时提供新的 source；metadata 为整体替换，必须保留 fact_key。"
            "无 key 时只合并规范化后相同正文。evidence_type 默认 user_explicit，"
            "也支持 verified_document；禁止把模型推测当确定事实保存。"
            "history(memory_id) 查看语义事实的历史来源与修改；历史不是当前有效事实。"
            "semantic add 可传 relations（最多20条），每条含 subject:{key,name}、predicate、object:{key,name}，"
            "key 是稳定实体标识；只能声明有明确来源的关系，不能猜测。"
            "graph_search 精确查询 subject_key/predicate/object_key，至少提供一个；"
            "未启用图索引时会报错。它只返回当前有效事实，每条含 memory、relation、retrieval_method。"
            "纠正带关系的正文必须在 changes.metadata 明确替换 relations 或提供 [] 清除，"
            "同时保留原 fact_key，提供新 source；单独修改关系也要提供新 source。"
            "用户明确要求记住事件时调用 add；回顾往事时调用 search/recent，并根据实际结果回答。"
            "参数是 JSON 对象。add 必填 content，memory_type 默认 episodic；"
            "search 必填 query，不传 memory_type 时按类型分别返回；"
            "get/delete 必填 memory_id；update 必填 memory_id 和 changes（仅含允许修改字段）；"
            "recent 支持带时区的 since/until；sync 用 memory_type 选择长期记忆类型，"
            "index 默认 vector，重试图任务需 memory_type=semantic,index=graph。"
            "limit 为1到100；working 始终限定当前会话，episodic 默认查该用户所有会话，"
            "current_session_only=true 可只查本次会话。"
            '示例 memory[{"action":"add","content":"今天修好了数据库连接"}]；'
            'memory[{"action":"search","memory_type":"episodic","query":"上次连接失败怎么修好的"}]。'
            "stored=true 表示记录已保存，vector=pending 表示向量仍待同步，不能声称已完成向量索引。"
            "sync 返回 status=busy 表示已有同步者，任务保留待重试；不能宣称同步完成，也不应重复保存正文。"
            "graph=pending 表示图同步未完成，不能声称关系已可在 Neo4j 查询。"
        ))

    @property
    def manager(self):
        return self._manager

    def get_parameters(self):
        fields = [
            ("action", "string", "add/search/get/recent/update/delete/sync/history/graph_search，具体必填参数见描述", True),
            ("memory_type", "string", "working/episodic/semantic；search 可省略以分别查询可用类型", False),
            ("content", "string", "add 的记忆正文", False),
            ("importance", "number", "add 的重要性，0到1", False),
            ("source", "string", "add 的来源说明", False),
            ("metadata", "object", "add 的 JSON 元数据", False),
            ("fact_key", "string", "仅 semantic add：单项事实的稳定标识，更新时不得改变", False),
            ("evidence_type", "string", "仅 semantic add：user_explicit/verified_document", False),
            ("relations", "array", "仅 semantic add：[{subject:{key,name},predicate,object:{key,name}}]", False),
            ("subject_key", "string", "graph_search 的主体实体 key", False),
            ("predicate", "string", "graph_search 的关系名称，精确匹配", False),
            ("object_key", "string", "graph_search 的客体实体 key", False),
            ("index", "string", "sync 的索引类型：vector（默认）/graph（仅semantic）", False),
            ("expires_at", "string", "add 的可选过期时间，ISO格式且带时区", False),
            ("query", "string", "search 的查询文本", False),
            ("memory_id", "string", "get/update/delete/history 的目标 ID", False),
            ("changes", "object", "update 的字段：content/importance/source/expires_at/metadata", False),
            ("limit", "integer", "1到100；search/recent/graph_search 默认5，history 默认20，sync 默认100", False),
            ("current_session_only", "boolean", "search/recent 是否仅查当前会话", False),
            ("since", "string", "recent 的起始时间（包含），必须带时区", False),
            ("until", "string", "recent 的结束时间（不包含），必须带时区", False),
        ]
        enums = {
            "action": ["add", "search", "get", "recent", "update", "delete", "sync", "history", "graph_search"],
            "memory_type": list(self.manager.available_types),
            "evidence_type": ["user_explicit", "verified_document"],
            "index": ["vector", "graph"],
        }
        schemas = {
            "importance": {"type": "number", "minimum": 0, "maximum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "relations": {"type": "array", "maxItems": 20,
                          "items": inline_model_schema(GraphRelation.model_json_schema())},
            "changes": {"type": "object", "additionalProperties": False, "properties": {
                "content": {"type": "string", "minLength": 1},
                "importance": {"type": "number", "minimum": 0, "maximum": 1},
                "source": {"type": ["string", "null"]},
                "expires_at": {"type": ["string", "null"]},
                "metadata": {"type": "object"},
            }},
        }
        return [ToolParameter(name=n, type=t, description=d, required=r,
                              enum=enums.get(n), json_schema=schemas.get(n)) for n, t, d, r in fields]

    def run(self, parameters: dict) -> str:
        try:
            request = REQUEST.validate_python(parameters)
            args = request.model_dump(exclude={"action"})
            if isinstance(request, (GetRequest, UpdateRequest)) and args.get("memory_type") is None:
                resolved_type = None
                for candidate_type in ("semantic", "episodic", "working"):
                    if candidate_type in self.manager.available_types and self.manager.get(
                        request.memory_id, memory_type=candidate_type
                    ) is not None:
                        resolved_type = candidate_type
                        break
                args["memory_type"] = resolved_type or (
                    "episodic" if "episodic" in self.manager.available_types else self.manager.available_types[0]
                )
            if isinstance(request, UpdateRequest):
                args["changes"] = request.changes
            operation = "sync_pending" if request.action == "sync" else request.action
            result = getattr(self.manager, operation)(**args)
            response = {"ok": True, "action": request.action, "result": result}
            if isinstance(result, dict) and any(result.get(key) == "busy" for key in ("vector_sync", "graph_sync")):
                response["message"] = "记忆操作已提交；" + BUSY_MESSAGE
        except ValidationError as exc:
            # 不回显输入值，错误输出只描述字段和规则。
            response = {"ok": False, "error": "invalid_parameters", "details": [
                {"field": ".".join(map(str, e["loc"])), "message": e["msg"]}
                for e in exc.errors(include_input=False, include_context=False, include_url=False)]}
        except FactConflictError as exc:
            response = {"ok": False, "error": "fact_conflict", "message": str(exc)}
            if exc.existing_memory_id:
                response["existing_memory_id"] = exc.existing_memory_id
            if exc.fact_key:
                response["fact_key"] = exc.fact_key
        except ValueError as exc:
            response = {"ok": False, "error": "invalid_parameters", "message": str(exc)}
        except MemorySyncBusyError:
            response = {"status": "busy", "action": request.action, "retryable": True,
                        "message": BUSY_MESSAGE}
        except MemoryStorageError:
            response = {"ok": False, "error": "storage_error", "message": "记忆存储或检索服务不可用，操作状态需检查后再重试"}
        return json.dumps(response, ensure_ascii=False, allow_nan=False)
