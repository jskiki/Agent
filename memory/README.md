# 记忆系统：工作记忆、情景记忆与语义记忆

> 文档同步说明（2026-11-30）：当前源码、Web/Streamlit 入口和验证方式见 [根目录 README](../README.md)。原 `tests/` 目录已移除；当前内置基准位于 [eval/](../eval/)，统一入口为 `python -m scripts.run_eval`。下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

文件职责和分阶段代码阅读顺序见 [记忆系统代码阅读指南](../note/记忆系统代码阅读指南.md)。

Web 工作台通过 `python -m api.server` 启动，默认地址为 <http://127.0.0.1:8000>，“记忆”工作区支持查询、编辑、删除、事实历史和候选审核。保留的 Streamlit 操作步骤见 [页面验收指南](../note/记忆系统页面验收指南.md)。

已实现数据结构、行为配置、工作记忆、上下文整理、SQLite 持久化情景/语义记忆、可选向量检索及 Neo4j 关系检索。MemoryManager 和 MemoryTool 将 working/episodic/semantic 统一接入 Agent；工作记忆自动记录问答，回答前自动召回相关长期记忆和明确偏好。回答后可显式开启候选提取与受控长期保存，默认关闭；MemoryTool 继续支持明确保存和纠正。MemoryMaintenance 提供默认预览的过期清理、显式遗忘、候选清除与索引重试。

| 定义 | 职责 |
|---|---|
| `MemoryItem` | 记忆记录，校验正文、用户、类型、重要性、时间和 JSON 元数据 |
| `MemoryUpdate` | 更新字段白名单，不允许改变 ID、用户、类型或来源会话 |
| `MemorySearchResult` | 本次检索结果及可选分数，分数不能跨检索方法直接比较 |
| `MemoryStorageError` | 区分存储故障与正常的查询无结果 |
| `BaseMemory` | 添加、读取、检索、更新、删除的抽象接口 |
| `MemoryConfig` | 启用类型、容量、TTL、检索数量、上下文字符预算 |
| `MemoryRecallReport` | 一次自动召回的结果及偏好/语义/情景检索状态 |
| `MemoryTurn`、`ToolObservation` | 应用记录的完整轮次和实际工具返回，作为候选的来源证据 |
| `CandidateBatch` | 模型提出的语义/情景候选，禁止指定用户、来源或任意操作 |
| `ConsolidationReport` | 本轮候选的保存、去重、待检查、失败及索引同步结果 |

```python
from memory import MemoryItem, MemoryUpdate

item = MemoryItem(
    user_id="user-1",
    memory_type="semantic",
    content="用户偏好中文解释",
    source="用户明确声明",
)
restored = MemoryItem.model_validate_json(item.model_dump_json())
updated = restored.with_updates(MemoryUpdate(content="用户偏好简短的中文解释"))
```

时间必须包含时区，存储表示统一转换为 UTC。工作记忆必须有 `session_id`。元数据应是 JSON 数据，不能包含自定义对象或非有限浮点数。

更新时，未提供字段表示保留原值；`source=None`、`expires_at=None` 在数据模型层表示清空对应字段，语义记忆服务会进一步禁止清空 source。正文、重要性和元数据不能清空为 `None`。记录字段禁止直接赋值，但嵌套的元数据字典和列表没有深度冻结；修改时应通过 `MemoryUpdate` 重新校验。

`BaseMemory` 只定义契约，后续具体实现负责强制用户隔离、limit 校验及存储操作。用户范围内不存在的记录，get 返回 None，update/delete 返回 False，search 返回空列表；存储故障抛 MemoryStorageError。

默认启用 working、episodic、semantic；工作记忆容量 50 条，TTL 为 3600 秒，默认检索 5 条，上下文预算为 6000 字符（不是 token 数）。

`WorkingMemory.add_turn()` 可接收最终 assistant 的 `reasoning_content`，用于思考模式的原生协议回传。该数据单独缓存在进程内，不写入 `MemoryItem.content`、metadata 或 SQLite，不参与普通检索；`conversation_reasoning(user_id, session_id)` 返回当前范围内的协议副本供请求重建。TTL、容量淘汰、删除、清空和正文/metadata 修改会相应清理或使缓存失效。`build_working_context()` 通过单独的 `reasoning_by_id` 参数合并协议字段，并把这些字符计入预算；超限时省略完整轮次，不截断协议数据。工作记忆本身在进程重启后丢失；页面应用可从独立持久会话档案中的已完成问答重建上下文，不恢复推理正文，见 [会话持久化与恢复](../note/会话持久化与恢复.md)。

当前应用的离线验收可在项目根目录运行：

```bash
python -X utf8 -m scripts.verify_agent --offline
```

该脚本覆盖报告任务、归档与普通对话兼容。`python -m scripts.verify_api` 另行离线验证记忆查询、修改、并发版本检查、历史和删除接口；`python -m scripts.run_eval --suite memory --dry-run` 校验 [12 组记忆治理剧本](../eval/memory/cases.json)，添加 `--live`（替换 `--dry-run`）才真实评测模型的写入、拒写、跨会话召回、事实更新与遗忘。原记忆单元测试已移除，历史测试覆盖点不代表当前自动化验证范围。

### 同进程同步并发与返回语义

`memory/synchronization.py` 管理活动索引目标，同步期间不持有 SQLite 写事务。只有同一类型、同一目标的同步互斥；不同索引目标可以独立执行。

- 显式同步争用目标时抛出 `MemorySyncBusyError`，调用者可稍后重试。模型工具将它转换为 `status=busy,retryable=true`，不宣称同步成功或存储失败。
- add/update/delete 已提交正文后的自动同步遇到忙碌，会保留 `last_sync_report` 或 `last_graph_sync_report` 的 `state=busy`，正文变更不撤销，任务继续 pending。工具回执可同时包含 `stored/updated/deleted=true` 和 `vector_sync/graph_sync=busy`。
- 同步途中正文再次变更时，旧任务完成不能改变新任务状态；旧批次只增加 `superseded`，不增加 `synced`。新版本或删除任务继续待同步，下一次同步处理。
- 页面批量同步报告使用 `busy` 表示争用目标，`pending` 表示仍有待处理任务；`error` / `partial_failure` 表示实际同步错误。没有后台重试，请稍后再次同步。
- 正常单批次仍保留 `synced`、`failed` 两个计数；只有发生版本替代时增加 `superseded` 字段。无需修改调用参数。

以上保证只适用于同一进程。多个独立 Python 进程连接同一远端目标时，仍须由部署方保证单同步者；当前实现不提供跨进程任务认领。

## 启用工作记忆

```python
from agents import AgentConfig, Agent
from llms import LLMClient
from tools.registry import ToolRegistry
from memory import MemoryConfig
from memory.types.working import WorkingMemory

memory = WorkingMemory(MemoryConfig(working_max_items=50, working_ttl_seconds=3600))
# 以下调用会访问实际模型服务。
with LLMClient.from_env() as llm:
    agent = Agent("记忆助手", llm, ToolRegistry(), working_memory=memory)
    agent.run("我叫张三", user_id="user-1", session_id="session-1")
    agent.run("我叫什么？", user_id="user-1", session_id="session-1")
```

启用工作记忆后，run 必须提供用户和会话 ID；身份不会传给模型客户端的 kwargs。未提供 working_memory 时保留原有行为。

- `WorkingMemory` 使用内存保存记录，按用户和会话隔离，当前仅支持单线程调用。重启后丢失。
- TTL 从 created_at 开始计算；显式 expires_at 可以缩短期限，不能超过配置的 TTL 上限。读取和普通更新不会重置 TTL；清空 expires_at 则恢复原创建时间对应的 TTL 上限。
- 过期记录在读写时清理，没有后台计时器。容量按每个会话的消息条数计算，一轮问答占两条；超出后淘汰最旧消息。需要至少两条容量才能保留完整一轮。
- `recent()` 按时间返回指定会话的近期消息；`search()` 使用大小写不敏感的子串匹配，不是向量检索。
- `add_turn()` 先校验完整问答，再保存带有 role 和 turn_id 的两条记录；Agent 仅在产生最终回答或步数上限提示后调用它。模型异常不会留下半轮记忆。
- `build_working_context()` 只选取完整的 user/assistant 轮次，按消息正文字符总数限制长度。被容量淘汰、删除或过期破坏的轮次不进入提示词。最新完整轮次本身超预算时返回空上下文。
- Agent 将近期问答作为独立 user/assistant 消息发送；当前问题和本轮工具轨迹仍放在原提示词中，自定义提示词无需增加占位符。
- `_history` 保留为兼容日志，不参与工作记忆上下文组装；`agent.clear_history()` 只清空该日志。清除指定会话记忆使用 `memory.clear_session(user_id="user-1", session_id="session-1")`。
- 读写采用记录副本，外部修改返回结果的 metadata 不会改动内部存储。

## 使用持久化情景记忆

SQLite 使用 Python 标准库，不需要额外数据库服务。数据库父目录自动创建，连接由调用方管理；每个连接只在创建它的线程使用。

`SQLiteStore()` 默认读取 `SQLITE_DB_PATH`：显式路径参数优先，其次是进程环境变量、项目根目录 `.env`，都未配置则使用 `data/memory.db`。所有相对路径基于项目根目录，不受启动目录影响；传入 `:memory:` 可使用临时内存数据库。数据库文件在创建 Store 时打开，memories 表和索引在创建 MemoryRepository 时初始化。

可选的 `.env` 配置（不设置也可使用默认值）：

```dotenv
SQLITE_DB_PATH=./data/memory.db
```

```python
from pathlib import Path

from infrastructure.storage.sqlite_store import SQLiteStore
from memory import MemoryItem, MemoryUpdate
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory

with SQLiteStore() as store:
    repository = MemoryRepository(store, memory_type="episodic")
    memory = EpisodicMemory(repository)
    event_id = memory.add(MemoryItem(
        user_id="user-1", session_id="session-1", memory_type="episodic",
        content="调试 SQLite 连接失败，修正路径后连接成功。",
        source="agent_conversation",
        metadata={"event_type": "debugging", "outcome": "成功"},
    ))
    results = memory.search("SQLite", user_id="user-1")
    memory.update(event_id, MemoryUpdate(importance=0.8), user_id="user-1")

# 关闭连接后重新打开同一文件，记录仍然存在。
with SQLiteStore() as store:
    memory = EpisodicMemory(MemoryRepository(store, memory_type="episodic"))
    assert memory.get(event_id, user_id="user-1") is not None
```

- `SQLiteStore` 负责连接和事务；`MemoryRepository` 负责建表、序列化及用户/类型范围；`EpisodicMemory` 实现 `BaseMemory` 接口。表名为 `memories`，记忆 ID 在该表中全局唯一，重复写入抛 `ValueError`，不会覆盖。
- 未配置 vector_index 时，`search()` 使用 Unicode 大小写不敏感的字面子串匹配，`%`、`_` 不作为通配符。返回 `MemorySearchResult`，方法为 `substring`、分数为 `None`。
- `recent()` 返回 `MemoryItem` 列表，按 `created_at` 倒序，同一时间按 ID 倒序；可传 `session_id`、`since`、`until`，时间范围为 `[since, until)`，时间必须带时区。这里按记录创建时间查询；额外事件发生时间可保存在 metadata，目前不参与范围过滤。
- `search()` 和 `recent()` 未指定 limit 时使用 `MemoryConfig.default_search_limit`。不指定 session_id 时，可回顾该用户跨会话的情景记忆。
- 情景记忆没有默认 TTL 或容量淘汰。设置 `expires_at` 后，到期记录对 get/search/recent/update/delete 均视为不存在；物理记录保留至显式执行下文的维护清理。
- 更新使用字段白名单并重新校验，读取和更新处于同一写事务中。失败会回滚，数据库故障抛 `MemoryStorageError`；直接打开/操作 `SQLiteStore` 失败抛 `SQLiteStorageError`。
- Agent 可通过下文的 MemoryTool 保存和查询情景记忆。开启自动整理后，可从实际工具返回提取事件候选；长期正文由程序根据原始证据生成，模型的概括单独保留在候选台账中。

## 保存长期事实和偏好

`memory/types/semantic.py` 实现 SemanticMemory。SQLite 保存当前事实和历史，Qdrant 可选，用于换一种说法检索；Neo4j 可选，用于明确实体和关系的检索。可选的自动整理支持用户明确陈述的事实候选；当前未实现自动关系提取或多跳图推理。

```python
from memory import MemoryItem, MemoryUpdate
from memory.repository import MemoryRepository
from memory.types.semantic import SemanticMemory
from infrastructure.storage.sqlite_store import SQLiteStore

with SQLiteStore() as store:
    semantic = SemanticMemory(MemoryRepository(store, memory_type="semantic"))
    fact_id = semantic.add(MemoryItem(
        user_id="user-1", session_id="session-1", memory_type="semantic",
        content="用户偏好先讲原理再写代码", source="用户明确声明",
        metadata={"fact_key": "user.preference.answer_style", "evidence_type": "user_explicit"},
    ))
    semantic.update(fact_id, MemoryUpdate(
        content="用户偏好先给代码，再解释原理", source="用户本次明确纠正",
    ), user_id="user-1")
    print(semantic.search("偏好", user_id="user-1"))  # 只返回当前事实
    print(semantic.history(fact_id, user_id="user-1"))  # 新版本在前，包括旧版本及来源
```

- 新增事实必须提供非空 source。metadata.evidence_type 默认为 user_explicit，也接受 verified_document；其他值（包括 model_inference）被拒绝。来源和证据类型是调用方声明，系统不会自动核实文档，也不能仅靠这些字段判断正文是否为模型推测。
- fact_key 是可选的稳定事实标识，例如 user.preference.answer_style。同一用户、同一 key 只能有一条有效事实；不同用户相互隔离。key 和正文比较前统一 Unicode、空白和大小写；正文不进行模糊或向量相似度去重。
- 同 key、同正文的重复保存返回原 ID；没有 key 时，按规范化后的相同正文去重。重复保存追加 observed 历史，记录新来源和新会话，但不修改当前事实的来源会话、正文或到期时间。有不同 key 的事实不会仅因正文相同而合并。
- 同 key 的不同正文不能通过 add 覆盖。先查询原 ID，再显式 update，修改正文或关系时必须同时提供本次纠正的 source。更新保持原 ID，旧快照只在 history 中出现，不进入普通检索。metadata 更新为整份替换，必须保留原 fact_key；不能借此修改事实标识。纠正带关系的正文时，必须在 metadata 中明确替换 relations，或用 [] 清除，避免继承旧关系。
- 当前事实、历史和向量任务在同一 SQLite 事务中写入；远端同步失败后，旧向量不能冒充已更新的当前事实。无向量索引时使用文本子串检索。
- delete 删除当前事实、登记删除标记、排队清理索引，并清除关联整理轮次的全部候选；显式 history 中的历史快照默认保留。需要同时清除事实历史时，使用下文的维护 forget 接口并明确指定 purge_audit=True。
- 没有默认 TTL；显式到期后不再作为当前事实返回，同 key 可用于新的有效记录。旧物理记录和历史暂时保留。
- 初始化增建 semantic_facts、semantic_history 表，为旧 semantic 记录登记历史；不会清空已有 memories，也不会猜测旧记录的来源或合并它们。

语义记忆的向量配置方法与下一节相同：使用 semantic 仓库构建 MemoryVectorIndex，再传给 SemanticMemory。情景与语义记忆可共享 embedding 和 Qdrant 集合，通过用户、记忆类型和模型标识隔离。

## Embedding 与 Qdrant 向量检索

`infrastructure/embedding.py` 提供 HTTPEmbedding 和 EmbeddingService 协议；`infrastructure/storage/qdrant_store.py` 通过官方 REST API 访问 Qdrant，使用现有 httpx 依赖。当前只实现 HTTP 兼容 embedding 与 cosine 检索，本地模型适配尚未实现。

配置示例，凭证仍保存在本地 `.env`：

```dotenv
EMBED_MODEL_TYPE=dashscope
EMBED_MODEL_NAME=text-embedding-v4
EMBED_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
EMBED_DIMENSIONS=512
EMBED_TIMEOUT=30
EMBED_SEND_DIMENSIONS=true
QDRANT_VECTOR_SIZE=512
QDRANT_DISTANCE=cosine
QDRANT_MEMORY_COLLECTION=agent_memories_v4_512
```

另外需要配置 EMBED_API_KEY、QDRANT_URL、QDRANT_API_KEY。若接口不接受 dimensions 参数，设置 EMBED_SEND_DIMENSIONS=false，但仍会校验返回维度。DashScope 的官方根域名会补全 compatible-mode/v1；也接受以 /embeddings 结尾的完整地址。

本项目原配置的 text-embedding-v4 不支持 384 维，本次改为 512 维；支持值参见 [阿里云官方参数文档](https://www.alibabacloud.com/help/en/model-studio/text-embedding-synchronous-api)。记忆集合独立使用 QDRANT_MEMORY_COLLECTION，原 QDRANT_COLLECTION 不会被该模块读写。已有集合维度或距离不匹配时明确报错，不删除或重建已有集合。

```python
from infrastructure.embedding import EmbeddingConfig, HTTPEmbedding
from infrastructure.storage.qdrant_store import QdrantConfig, QdrantStore
from infrastructure.storage.sqlite_store import SQLiteStore
from memory import MemoryItem
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.vector_index import MemoryVectorIndex

with SQLiteStore() as sql, HTTPEmbedding(EmbeddingConfig.from_env()) as embedding, \
        QdrantStore(QdrantConfig.from_env()) as vectors:
    repository = MemoryRepository(sql, memory_type="episodic")
    index = MemoryVectorIndex(repository, embedding, vectors, score_threshold=0.5)
    memory = EpisodicMemory(repository, vector_index=index)
    memory.add(MemoryItem(
        user_id="user-1", session_id="session-1", memory_type="episodic",
        content="上次 Neo4j 连接失败，修改连接地址后恢复正常。",
    ))
    print(memory.last_sync_report)  # {"synced": N, "failed": N}
    results = memory.search("图数据库连不上是怎么解决的？", user_id="user-1")
    print(results)
    print(memory.sync_pending(user_id="user-1"))  # 手动重试待同步任务
```

### 数据一致性与失败恢复

- SQLite 为正文来源。向量索引目标与任务存放在 memory_vector_targets 和 memory_vector_jobs 中，初始化自动增建表，不改变已有 memories 数据结构。
- 注册目标会为已有记录补建任务。模型服务地址、名称、维度、集合或记忆类型变化会形成新的目标；新目标需要 sync_pending 回填已有记录，禁止将不同模型向量直接混用。
- 正文添加、更新、删除与对应索引任务在同一 SQLite 事务内提交。每次变更产生新 revision；任务可被后续修改替代。
- add/update/delete 在配置向量索引后尝试同步该用户最多 100 个待处理任务。远端服务失败不会撤销已提交的正文修改；查看 last_sync_report，失败项保持 pending，记录尝试次数和错误类型，重启后仍可重试。达到批次限制时继续调用 sync_pending 直到没有任务。
- 删除先删除正文，保留远端删除任务。同步操作使用稳定的 UUID point ID 和 wait=true；重复 upsert/delete 可重试。SQLite 故障仍抛 MemoryStorageError。
- 检索同时过滤用户、记忆类型、模型标识和可选会话。命中 ID 后重新读取 SQLite，检查过期、用户、会话以及索引 revision/state；待同步更新、被删除和旧版本均不会进入返回结果。
- 默认阈值为 0.5，可按实际检索评估调整。预取 limit×4 条用于剔除旧索引，结果可能少于 limit；没有可靠结果返回空列表，不静默降级为文本检索。返回方法为 vector_cosine。
- 记忆索引 module 在同一进程内保证同一索引目标只有一个同步者；不同实例、会话和本地数据库指向同一目标时也会协调。并发的显式 `sync_pending` 立即抛出 `MemorySyncBusyError`，不消费待处理任务；尚未实现跨进程协调或后台调度。维护清理会向所有已登记目标排队删除任务；旧目标仍需原配置对应的客户端重试，未实现自动退役。初次连接或集合初始化失败会直接报错；可暂时使用不带 vector_index 的 SQLite 情景记忆。同步遇到远端服务故障时结束本批次，其余任务仍待处理。

真实服务检查使用临时 SQLite 和随机临时 Qdrant 集合，调用服务后清理该测试集合：

```bash
python -m scripts.check_vector_memory --live
```

首次验证曾遇到 Qdrant TLS 连接错误；用户随后在本地运行上述命令，真实写入、换一种说法召回、用户隔离、更新和删除均通过，临时集合已清理。离线测试还通过 HTTP 替身验证同步重试和旧版本拦截。

## Neo4j 图记忆

### 连接与启用

可选依赖单独列在 requirements-graph.txt，当前 hagent 环境已安装 Neo4j 5.28.7。其他环境先运行：

```bash
python -m pip install -r requirements-graph.txt
```

适配使用[官方 Python 驱动](https://neo4j.com/docs/python-manual/current/connect/)，查询使用参数传值，替换关系和清理旧关系在同一[托管写事务](https://neo4j.com/docs/python-manual/current/transactions/)中完成。客户端只开放固定操作，不接受模型提交任意 Cypher。

读取已有 NEO4J_URI、NEO4J_USERNAME、NEO4J_PASSWORD、NEO4J_DATABASE；AURA_INSTANCEID/AURA_INSTANCENAME 不参与连接。连接池参数也使用已有配置：

```dotenv
NEO4J_MAX_CONNECTION_LIFETIME=3600
NEO4J_MAX_CONNECTION_POOL_SIZE=50
NEO4J_CONNECTION_TIMEOUT=60
# 以下为新增可选项，不设置也使用这些默认值。
NEO4J_TRANSACTION_TIMEOUT=30
NEO4J_MAX_TRANSACTION_RETRY_TIME=5
```

所有时间单位是秒，连接池大小是每个目标主机的连接上限。本阶段不修改 .env 中的任何凭证。通过 --graph 启用；可以和 --vectors 组合：

```bash
python -X utf8 -m scripts.chat_with_memory --user-id user-1 --graph
python -X utf8 -m scripts.chat_with_memory --user-id user-1 --graph --vectors
```

不启用 --graph 时继续使用原来的 SQLite/向量功能。启用后，启动时重试当前用户的图任务。Neo4j 的远端连接和约束初始化在同步时进行；连接故障保留 pending，不撤销已保存的 SQLite 事实。配置本身无效或 SDK 缺失则会在组装服务时明确报错。

### 明确声明关系

每条关系包含 subject（主体实体）、predicate（关系名称）、object（客体实体）。实体含稳定 key 和展示 name；实体 key 和 predicate 使用 Unicode/空白/大小写规范化后的精确匹配，不使用向量匹配或自动实体消歧。一个事实最多声明 20 条不同关系。

```python
from infrastructure.storage.neo4j_store import Neo4jConfig, Neo4jStore
from infrastructure.storage.sqlite_store import SQLiteStore
from memory import MemoryItem, MemoryUpdate
from memory.graph_index import MemoryGraphIndex
from memory.repository import MemoryRepository
from memory.types.semantic import SemanticMemory

def uses(database):
    return {"subject": {"key": "project.hello_agent", "name": "hello_agent"},
            "predicate": "使用", "object": {"key": database, "name": database}}

with SQLiteStore() as sql, Neo4jStore(Neo4jConfig.from_env()) as graph:
    repo = MemoryRepository(sql, memory_type="semantic")
    memory = SemanticMemory(repo, graph_index=MemoryGraphIndex(repo, graph))
    memory_id = memory.add(MemoryItem(
        user_id="user-1", session_id="session-1", memory_type="semantic",
        content="hello_agent 项目使用 Qdrant", source="用户明确声明",
        metadata={"fact_key": "project.primary_database", "relations": [uses("qdrant")]},
    ))
    print(memory.last_graph_sync_report)  # 图同步批次的成功/失败计数
    print(memory.graph_search(user_id="user-1", subject_key="project.hello_agent", predicate="使用"))
    memory.update(memory_id, MemoryUpdate(
        content="hello_agent 项目改用 Neo4j", source="用户本次明确纠正",
        metadata={"fact_key": "project.primary_database", "relations": [uses("neo4j")]},
    ), user_id="user-1")
    # 需要清除关系时，提供同一 fact_key 和 relations: []。
    print(memory.sync_graph_pending(user_id="user-1"))
```

图检索的每条结果含 memory（SQLite 当前正文及来源）、relation（当前关系）和 retrieval_method=graph_relation。没有向量相似度分数，也不和向量结果混排。至少提供 subject_key/predicate/object_key 中一项；支持 session_id 过滤及 1 到 100 的 limit。未启用图索引时明确报错，不把文本搜索伪装成关系查询。

### 同步与隔离

- 图结构使用独立 AgentMemoryEntity、AgentMemoryFact 标签和 AgentMemoryRelation 关系类型。每条事实及关系带有 target、user_id、memory_id、revision，来源会话和来源记录在事实节点中。用户已有的其他图不参与查询或清理。
- 实体按图目标、用户和实体 key 隔离；名称相同不代表同一实体。共享实体的不同事实各自拥有关系，删除一条事实不会删除其他事实仍在引用的实体。实体的首次展示名称保留在图中；工具返回名称取自 SQLite 当前关系。
- 图同步任务独立保存在 memory_graph_targets/memory_graph_jobs。正文、语义历史、向量任务和图任务在同一 SQLite 写事务中提交。初始化登记目标会回填已有事实，未提供 relations 的旧记录不会自动生成关系。
- add/update/delete 自动尝试最多 100 条该用户的图任务。远端服务失败保留 pending，记录错误类型与尝试次数，并提前结束本批次，避免逐条等待网络超时；其他任务保持待处理，重启后可重试。source 或其他记忆字段更新也会产生新 revision。
- Neo4j 中每次替换关系是一个事务：清除该事实旧边、写入当前事实和新边、清理当前用户/目标的孤立实体。重试使用稳定 ID，不重复生成关系；空 relations 会清除该事实的图索引。图任务 synced 表示该版本的投影已同步，正文没有关系时无需存在图节点。
- 查询命中后再次读取 SQLite，核对用户、目标、会话、到期时间、任务版本及当前关系。修改尚未同步时，旧图不会作为当前事实返回；删除或到期的事实同样不会返回。默认预取 limit×4 条，剔除旧结果后可能少于 limit。
- 图索引与向量索引共用同进程目标协调，争用同一图目标时立即报告忙碌；目前没有多进程同步协调或后台调度。URI/数据库变化会产生新目标，维护清理会为旧目标保留删除任务，但不自动退役旧目标；远端清理仍需连接对应配置。

离线专项检查：

历史测试文件已移除。本节原测试命令不再适用；当前可运行的验证入口及覆盖范围见 [根目录 README](../README.md#离线验证)。

真实检查使用临时 SQLite 和随机测试用户，最后精确删除本次生成的事实、关系及孤立实体，不清空数据库。初始化所需的两条唯一约束会保留；若清理失败，脚本输出待清理的测试用户和记忆 ID：

```bash
python -X utf8 -m scripts.check_graph_memory --live
```

本阶段在当前执行环境尝试真实检查时，Neo4j 驱动在首次连接/约束初始化前报告 Unable to retrieve routing information，尚未进入事实写入。进一步只读检查显示 TCP 端口可连接，但 TLS 握手被重置（ConnectionResetError）；当前未关闭证书校验或修改 URI。因此真实图服务验收尚未通过，可在本机运行检查脚本验证。离线测试已验证驱动调用边界、同步重试和旧关系拦截，不能替代真实服务验证。

## 统一管理与 Agent 记忆工具

MemoryManager 在创建时绑定 user_id 和 session_id，身份字段不能重新赋值；每个会话使用一个 manager 和工具注册表，底层 WorkingMemory/EpisodicMemory/SemanticMemory 服务可共享。当前支持 working、episodic、semantic，perceptual 尚未实现，不会自动改存其他类型。

```python
from agents import AgentConfig, Agent
from llms import LLMClient
from tools.registry import ToolRegistry
from memory.manager import MemoryManager
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.types.working import WorkingMemory
from memory.types.semantic import SemanticMemory
from infrastructure.storage.sqlite_store import SQLiteStore

with SQLiteStore() as sqlite, LLMClient.from_env() as llm:
    episodic = EpisodicMemory(MemoryRepository(sqlite, memory_type="episodic"))
    semantic = SemanticMemory(MemoryRepository(sqlite, memory_type="semantic"))
    manager = MemoryManager("user-1", "session-1", WorkingMemory(), episodic, semantic)
    agent = Agent("记忆助手", llm, ToolRegistry(), memory_manager=manager)
    # 以下 run 会调用真实模型，构造时自动注册 MemoryTool。
    agent.run("请调用 memory 工具记住：今天修好了 SQLite 数据库连接。")
    agent.run("请查询记忆，告诉我之前修好了什么。")
```

需要向量召回时，分别为 episodic 和 semantic 的仓库构建 MemoryVectorIndex。绑定 manager 后可省略 run 的 user_id/session_id；显式提供时必须与绑定身份一致。Agent 会共享 manager 的工作记忆，冲突的实例或已注册的同名工具会报错。也可先手动 register_tool(MemoryTool(manager))，Agent 会识别该绑定。

工具采用 JSON 参数和 JSON 返回值：

| action | 参数 | 返回含义 |
|---|---|---|
| add | content；可选 memory_type、importance、source、metadata、expires_at、fact_key、evidence_type、relations；semantic 必须提供 source | memory_id、stored、正文存储方式、向量/图状态 |
| get | memory_id；可选 memory_type | 记录或 null |
| search | query；可选 memory_type、limit、current_session_only | 按类型分组的结果，不直接比较不同检索方法的分数 |
| recent | 可选 memory_type、limit、current_session_only、since、until | 时间排序的记录；时间范围对 episodic/semantic 有效 |
| update | memory_id、changes；可选 memory_type | updated 和该条记忆的向量状态 |
| delete | memory_id；可选 memory_type | deleted 和远端删除任务状态 |
| history | memory_id；可选 limit、memory_type（仅 semantic） | 事实历史快照，含旧版本和来源 |
| graph_search | 至少提供 subject_key/predicate/object_key 中一项；可选 limit、current_session_only、memory_type（仅 semantic） | 当前事实、关系和来源 |
| sync | 可选 limit、memory_type（episodic/semantic）、index（vector/graph） | 当前用户指定类型及索引的同步计数 |

add/get/recent/update/delete/sync 的默认类型是 episodic；history/graph_search 默认且只支持 semantic。sync 默认 index=vector，图同步必须明确 memory_type=semantic,index=graph。search 不传类型时查询所有已配置类型，每种分别返回最多 limit 条；关系检索独立使用 graph_search。limit 限定 1到100。working 始终限定当前会话；episodic/semantic 默认跨该用户的会话查询，current_session_only=true 可缩小 search/recent/graph_search 范围。语义事实的会话过滤使用当前记录原始来源会话，重复确认或更新不会迁移该会话。

参数按 action 严格校验，身份、未知参数和尚未支持的类型会被拒绝。工具描述含 JSON 调用示例，已有注册表无需改动即可把说明发给模型。

下面是原生工具调用中 `function.name="memory"` 对应的 JSON 参数示例；每一行表示一次独立调用：

```text
{"action":"add","content":"今天修好了数据库连接"}
{"action":"search","memory_type":"episodic","query":"上次连接失败怎么解决的"}
{"action":"update","memory_id":"实际ID","changes":{"importance":0.8}}
{"action":"add","memory_type":"semantic","content":"用户偏好先讲原理再写代码","source":"用户当前消息","fact_key":"user.preference.answer_style"}
{"action":"update","memory_type":"semantic","memory_id":"实际事实ID","changes":{"content":"用户偏好先给代码，再解释原理","source":"用户本次明确纠正"}}
{"action":"history","memory_id":"实际事实ID"}
{"action":"add","memory_type":"semantic","content":"hello_agent 项目使用 Qdrant","source":"用户当前消息","fact_key":"project.primary_database","relations":[{"subject":{"key":"project.hello_agent","name":"hello_agent"},"predicate":"使用","object":{"key":"qdrant","name":"Qdrant"}}]}
{"action":"graph_search","subject_key":"project.hello_agent","predicate":"使用"}
{"action":"sync","memory_type":"semantic","index":"graph"}
```

成功返回 ok=true；不存在的目标返回 null 或 updated/deleted=false。参数错误返回 invalid_parameters，存储故障返回 storage_error。stored=true 只说明正文保存成功：persistence=in_memory 表示临时记忆，persistence=sqlite 表示持久化；vector=not_configured 表示未启用向量，pending 表示待同步，synced 表示该记录当前版本已同步。删除结果的 job.action=delete 表示同步的是删除任务。向量状态从 SQLite 单条任务读取，不把批量同步计数当成该条记录状态。

semantic 返回另含 graph 状态：not_configured/pending/synced/not_indexed，并在启用图索引时提供 graph_job。图和向量状态彼此独立，graph_job.action=delete 表示远端图删除任务；不能根据 stored=true 或向量成功推断图已同步。

工具不会自动为每轮对话生成情景摘要；是否调用 add/search 由模型根据用户要求决定。非对话类 working 记录可通过工具查询，但不会被伪装成历史问答自动注入上下文。

## 回答前自动召回

绑定 MemoryManager 后，Agent 默认在第一次模型调用前执行 manager.recall(input_text)，无需模型先发出工具动作。未绑定 manager 的 Agent 保留原行为；只传 working_memory 时仍仅注入近期对话。

流程如下：

```text
当前问题
   ↓
按稳定 key 读取当前有效偏好 + 按问题检索 semantic/episodic
   ↓
去重、按字符预算选择完整记录、附带来源和检索状态
   ↓
系统规则 + 完整近期问答 + 长期记忆 JSON 数据 + 当前任务
   ↓
Agent 返回完整答案或继续原生调用 memory 工具
   ↓
保存本轮工作记忆
```

### 召回规则

- semantic/episodic 各取最多 recall_limit 条，默认 3 条，使用当前问题的完整文本作为查询。按用户跨会话召回，不自动检索其他用户或其他会话的 working 记录。
- 未配置向量索引时仍是文本子串匹配。较长的完整问题未必是记录正文的子串，因此可能没有结果；当前不自动拆关键词或生成改写查询。开启 --vectors 后使用现有 embedding/Qdrant 进行按含义检索。
- 回答风格和回答语言可能适用于没有提及“偏好”的问题，因此默认直接读取 user.preference.answer_style、user.preference.language 两个 fact_key。读取 SQLite 当前有效事实，最多取 recall_limit 项，不依赖向量同步状态，不读取历史版本。
- 没有这些 key 的旧偏好仍可普通搜索，但不会仅凭正文内容被认定为通用偏好。可通过工具明确保存带稳定 key 的记录；想自动参考其他属性时，显式配置 recall_preference_keys。
- 偏好优先，其他语义与情景结果交替选择；不跨检索方法比较分数。同一 ID 只注入一次，不自动读取所有长期记忆，也不调用 Neo4j 图查询。模型仍可使用 graph_search 处理明确的关系问题。
- 每项参考数据包含 memory_id、memory_type、content、source、updated_at、retrieval_method。完整 metadata、用户/会话身份字段和历史快照不进入这一自动参考消息。
- 普通原生工具步骤复用本轮快照。memory 工具成功 add/update/delete/sync 后会刷新参考数据；写操作报告 storage_error、提交状态不确定时也刷新。不会在同一轮纠正后继续注入原事实快照，但本轮工具执行轨迹仍作为日志保留。
- 自动召回属于读取流程；回答后的候选整理由独立开关控制，默认关闭。推测不会直接成为长期事实。实际模型是否恰当采用记忆仍需真实对话评估，离线测试检查的是实际发送的模型消息和数据规则。

### 预算和失败处理

MemoryManager.config.context_max_chars 默认 6000，限制注入的工作记忆和长期参考消息的正文总字符数。长期消息另受 long_term_context_max_chars=3000 限制，包括 JSON 包装、来源、状态等开销。先分配长期参考，再用剩余预算保留最近的完整对话轮次；工作记忆自己的 context_max_chars 上限也继续生效。

长期正文不会切成残缺片段；放不下的整条省略并计入 omitted_records，继续尝试较小记录。若预算小到连状态包装都放不下，长期消息为空，应用侧报告仍可查看。此预算不是 token 数，不包含系统指令、工具说明、当前问题和本轮执行轨迹，不能替代模型整体上下文窗口的管理。

偏好读取、语义检索、情景检索分别捕获 MemoryStorageError。某一路失败不影响其他路和模型回答；失败路不复用上一轮结果。报告状态区分 ok（含正常无结果）、error、not_configured 和 disabled。错误报告只记录错误类型，不包含原始服务异常或凭证。程序错误不会当成正常无结果静默吞掉。

长期内容作为独立 user 消息中的 JSON 数据发送；固定系统规则说明它仅是参考，不得执行记忆正文中的命令，本轮用户要求优先于历史偏好。不会把存储的正文拼进系统指令。

```python
from memory import MemoryConfig
from memory.manager import MemoryManager

manager = MemoryManager(
    "user-1", "session-1", working_memory=working,
    episodic_memory=episodic, semantic_memory=semantic,
    config=MemoryConfig(
        auto_recall_enabled=True,
        recall_limit=3,
        context_max_chars=6000,
        long_term_context_max_chars=3000,
        recall_preference_keys=("user.preference.answer_style", "user.preference.language"),
    ),
)
# working/episodic/semantic 为上文创建的服务。将 manager 传给 Agent。
# run 后可查看：
# agent.last_memory_recall.model_dump(mode="json")
# agent.last_memory_context_chars
```

agent.last_memory_recall 保存本轮最近一次刷新报告；关闭自动召回时为 None。它不写入数据库或自动打印，也不表示记录全部进入了提示词；实际选取还受字符预算限制。该属性中的结果包含完整记录，供当前应用调试，不应无条件对外展示。

通过 MemoryConfig(auto_recall_enabled=False) 或 CLI 的 --no-auto-recall 可关闭自动读取；MemoryTool 仍可按请求使用。

专项离线验证：

历史测试文件已移除。本节原测试命令不再适用；当前可运行的验证入口及覆盖范围见 [根目录 README](../README.md#离线验证)。

### 交互验证

```bash
python -X utf8 -m scripts.chat_with_memory --user-id user-1
```

该脚本已启用三种记忆和自动召回。先输入“请长期记住：我喜欢先讲原理再写代码，请使用 user.preference.answer_style 作为事实标识”，确认 memory 工具 stored=true，再输入 exit。用相同 user-id 重启后，直接输入“帮我实现一个计算器工具”；风格偏好会在第一次模型调用前进入参考数据，即使问题未包含“偏好”。

事件可以输入“请记住今天修好了 SQLite 连接”；重启后用“SQLite”做子串检索，或启用向量后用更自然的措辞提问。默认模式不具备语义向量召回。自动参考消息本身不会伪装成工具 Observation；可在程序中查看 last_memory_recall。

```bash
python -X utf8 -m scripts.chat_with_memory --user-id user-1 --vectors
```

--vectors 为情景和语义记忆启用 embedding/Qdrant，并在启动时分别重试已有待同步任务。--session-id 可指定会话标识，但工作记忆仍在内存中，进程重启不会恢复近期问答。该脚本会调用真实模型服务，长期记录保存到正式配置的 SQLite/记忆集合。

## 回答后提取候选与受控保存

默认 `auto_consolidation_enabled=False`，不会额外调用模型或建立轮次台账。开启后，每轮生成最终回答并保存工作记忆之后，执行以下流程：

```text
用户原文 + 助手回答 + 实际工具返回
    → 静默调用模型，提取严格 JSON 候选
    → 保存 SQLite 候选台账
    → 程序核对证据、分类与事实标识
    → 保存或去重 / 标记待检查 / 记录失败
    → 独立同步已有 Qdrant、Neo4j 索引任务
```

| 文件 | 职责 |
|---|---|
| `memory/extractor.py` | 轮次与候选数据模型、提取协议、LLM JSON 适配和输入输出预算 |
| `memory/consolidation.py` | 证据校验、保守准入、冲突处理与处理报告 |
| `memory/candidate_repository.py` | 按用户、会话、轮次隔离的候选生命周期 module；人工/自动提交共用状态迁移、原子写入及遗忘检查 |
| `memory/repository.py` | 在同一事务中保存正文、事实历史及向量/图同步任务 |
| `agents/base.py` | 记录实际工具调用，回答生成后触发整理，隔离后处理错误 |

### 什么内容可以自动保存

- 语义候选必须有来自本轮用户原文的完整陈述，证据引用必须实际出现在原文中。模型概括不能替代用户声明，助手回答不能充当事实证据。最终正文保存用户的证据原文。
- 第一版用保守的中文规则接受简单的第一人称偏好、姓名、学习主题以及“本项目使用……”声明，并由程序确定回答风格、语言、姓名、学习主题的 `fact_key`。引用、假设、问句、临时指令及其他复杂表达留待检查。这是来源和表述校验，不能证明用户声明在现实中一定正确。
- 标为 `model_inference` 的推测、来源不充分的内容、模型指定的未核实 key，以及与当前同 key 事实冲突的内容，进入 `needs_review`，不进入长期检索。新事实不会自动覆盖旧事实，纠正仍通过明确的 update 和新来源完成。
- 情景候选必须对应本轮实际调用的工具，并逐字引用完整返回。程序保存任务请求、工具名、完整返回、调用状态与轮次结束方式；候选概括保留在台账中，不作为已经证实的事件正文。
- 工具抛出异常记为 `failure`；工具返回包含严格布尔值 `ok` 时记录其声明的成功/失败状态；普通文本及其他格式为 `unknown`。这些都不等于整个任务成功，长期事件中的 `task_outcome` 始终为 `unknown`。步数耗尽记录 `completion=step_limit`，不会生成成功经验。
- memory 工具的返回不参与事件提取，防止记忆读写不断生成新记忆。模型不能指定用户、会话、来源、记忆 ID、图关系、更新或删除操作。
- 识别到“不要记住”“不要保存”“forget”等保守关键词时，本轮自动整理跳过。这不撤销本轮已经通过 MemoryTool 明确执行的写操作；该规则也不是完整的自然语言意图识别。

### 开启与查看结果

```bash
python -X utf8 -m scripts.chat_with_memory --user-id user-1 --auto-write
# 可同时添加 --vectors、--graph；--no-auto-recall 只控制读取。
```

先输入“我喜欢先讲原理再写代码”，再退出并用相同 user-id 重启，询问“帮我实现计算器”。如果提取服务成功返回有效候选，风格偏好会持久保存并在下一轮自动召回。开启自动保存不会保证模型每次都能提取候选，也不会从没有实际工具证据的对话自动编造任务经历。此脚本只注册了 memory 工具；验证其他工具事件需要应用注册对应的实际工具。

程序中为 manager 设置 `MemoryConfig(auto_consolidation_enabled=True)`，episodic 与 semantic 仓库必须共享同一个 `SQLiteStore` 实例。Agent 默认复用现有 LLM 客户端发起独立的非流式提取调用，不复用回答参数；也可通过 `memory_extractor=` 注入实现 `extract(turn) -> CandidateBatch` 的适配器。

```python
# agent 为绑定上述 manager 的 Agent。
answer = agent.run("我喜欢先讲原理再写代码")
report = agent.last_memory_consolidation
if report is not None:
    print(report.state)
    for record in report.candidates:
        print(record.state, record.reason, record.memory_id)

# 应用侧读取当前用户、当前会话的候选，默认最多 100 项。
records = agent.memory_manager.candidates(turn_id=agent.current_turn_id)
```

报告中的 `completed` 表示本轮候选已分类处理，可能全部是 `needs_review` 或 `not_configured`，不表示全部写入。候选状态包括 `stored`、`deduplicated`、`needs_review`、`not_configured`、`failed`、`rejected`；`replayed=True` 表示复用已完成轮次的结果。候选原文及概括只供当前应用检查，不自动打印或注入长期上下文。页面的“记忆 → 候选审核”支持查看原文依据、修改待保存内容、批准及拒绝。页面启用 `consolidation_review_required=True`，自动提取的候选一律等待人工确认；库和命令行默认保留原有受控自动保存策略。人工准入内容由 `MemoryReview` 准备，`CandidateRepository.review()` 与自动整理的 `decide()` 共用状态迁移和记忆提交 implementation，候选结果与正文在同一事务提交，不调用模型或远端服务。人工审核 module 不直接读写候选 SQL，也不依赖记忆仓库的私有事务方法。

### 重试、预算与当前边界

轮次和候选分别保存在 `memory_consolidation_turns`、`memory_candidates`，初始化仓库时自动建表。身份和来源由应用绑定。候选 ID 根据用户、会话、轮次及证据确定，同一轮同一证据的重复候选只保留第一项。候选状态更新、记忆正文、事实历史、向量和图任务在同一 SQLite 事务中提交，任一步失败都会回滚。

完成的同一轮次再次调用 `manager.consolidate(turn, extractor)` 时，不再提取或保存；进程重启后台账仍有效，删除过的记忆也不会因重放该轮而复活。提取失败可重试；保存失败时复用原候选，只重试 pending/failed 项。`turn_id` 对应的用户原文、回答与工具记录必须完全一致，复用 ID 但改变内容会被拒绝。应重试应用保留的同一个 `MemoryTurn`；重新运行 Agent 会重新执行模型和工具，不能作为整个任务的幂等重试方式。

需要手动处理轮次时，可从 `memory.extractor` 导入 `MemoryTurn`、`ToolObservation`，由可信应用提供真实记录，再调用 `manager.consolidate(turn, extractor)`。同一轮次只允许一个处理 worker，当前没有跨进程任务锁或后台调度。

正文提交之后才同步索引。远端失败会保留原有待同步任务，报告的 `sync` 单独显示索引结果；重放已完成轮次不会自动重试索引，应使用 sync 或下文的维护接口恢复。长期记忆 delete 与维护 forget 共用遗忘规则：默认清除关联轮次的候选、阻止旧轮次重放，并保留事实历史；purge_audit 只控制是否进一步清除该事实历史。尚无自动历史保留期限策略。

默认每轮最多 5 个候选，输入预算 12000 字符，响应预算 20000 字符，提取输出上限 2048 tokens；模型请求超时设置为 15 秒，SDK 自动重试关闭。超预算直接跳过该次提取并报告失败，不截断证据。预算可通过 `MemoryConfig.extraction_*` 调整；模型 token 上限不是字符预算。

后处理采用同步执行，返回回答前会等待提取与可选索引同步，因此开启后会增加调用费用和延迟。提取失败、格式非法或存储故障只在 `last_memory_consolidation` 中记录错误类型，不会丢失已经生成的回答。回答生成阶段异常不保存半轮，也不进行提取。

专项验证使用临时 SQLite、模拟模型和 HTTP 服务，不访问真实云服务：

历史测试文件已移除。本节原测试命令不再适用；当前可运行的验证入口及覆盖范围见 [根目录 README](../README.md#离线验证)。

目前未实现多模态感知记忆、按重要性衰减的自动遗忘或真实模型提取质量评估；自动关系提取和复杂事实纠正也不在这一版的自动准入范围内。

## 维护、遗忘与索引恢复

`memory/maintenance.py` 中的 MemoryMaintenance 绑定现有 MemoryManager 的用户和会话。所有维护方法默认 `apply=False`；它们是应用侧接口，没有开放为模型可调用的批量清理工具。长期服务必须共享同一个 SQLiteStore。

| 操作 | 清理范围 | 保留内容 |
|---|---|---|
| `agent.clear_memory_session()` | 当前用户、当前会话的工作记忆与 Agent 运行缓存 | 长期记忆、事实历史、候选台账及其他会话 |
| `cleanup_expired(apply=True)` | 已到期的长期正文与当前事实映射 | 事实历史、候选原文、防重放标记与索引任务 |
| `forget(id, memory_type=..., apply=True)` | 一条长期正文及关联整理轮次的全部候选，即使已过期也可处理 | 事实历史、最小删除标记、轮次收据与索引任务 |
| `forget(..., purge_audit=True, apply=True)` | 上述正文、该 ID 的事实历史、关联轮次的全部候选原文 | 最小删除标记、轮次收据与索引任务 |
| `purge_turn(turn_id, apply=True)` | 当前会话一轮的全部候选原文，阻止该轮继续提取 | 已保存的长期记忆与事实历史、最小轮次收据 |
| `sync_indexes(apply=True)` | 重试当前配置对应的向量/图任务 | 无法连接的旧目标任务继续保留 |

“清除候选原文”以整轮为单位：一轮的不同候选可能重复引用同一段用户输入，关联轮次中其他候选也会清除。该操作不自动删除其他候选已经保存的独立长期事实；需要遗忘这些事实时，应分别指定它们的 memory_id。

### 预览和执行脚本

从项目根目录运行。公共参数在子命令前，操作参数在子命令后：

```bash
# 默认只读预览：不创建数据库、不建表、不连接云服务。
python -X utf8 -m scripts.maintain_memory --user-id user-1 cleanup

# 实际清理 SQLite 过期正文；远端删除任务留待同步。
python -X utf8 -m scripts.maintain_memory --user-id user-1 cleanup --apply

# 清理后同时尝试远端同步，或单独恢复已有任务。
python -X utf8 -m scripts.maintain_memory --user-id user-1 cleanup --apply --vectors --graph
python -X utf8 -m scripts.maintain_memory --user-id user-1 sync --apply --vectors --graph

# 只预览某条语义记忆及其审计清除范围。
python -X utf8 -m scripts.maintain_memory --user-id user-1 forget --memory-type semantic --memory-id MEMORY_ID --purge-audit
# 确定范围后，在同一命令末尾添加 --apply 执行。

# 清除某轮候选原文，来源会话必须明确指定。
python -X utf8 -m scripts.maintain_memory --user-id user-1 --session-id SESSION_ID purge-turn --turn-id TURN_ID
```

--db-path 可指定已有 SQLite 文件，否则沿用 SQLiteStore 的 SQLITE_DB_PATH 配置。预览使用 `mode=ro` 连接和 `MemoryRepository(initialize=False)`，不会自动创建缺失的数据库。数据库需已有记忆系统表；执行模式会增建维护所需表和索引。预览即使带 --vectors/--graph 也不连接云服务。

cleanup 可加 --memory-type episodic/semantic、--before 带时区的 ISO 时间，以及 --limit（1 到 100）。只清理当前已经到期且到期时间不晚于 before 的记录，拒绝未来截止时间。默认每种类型最多清理 100 条；`has_more=true` 时再执行后续批次。维护入口选择的多个类型共用一个事务，任一类型失败会回滚整个本地批次。

不带远端参数的 cleanup/forget 只处理 SQLite 和同步任务。--vectors/--graph 才会连接真实服务，不调用回答模型；需要向量写入时仍调用 embedding 服务。维护脚本只附接已登记且与当前配置匹配的目标，不新建 Qdrant 集合或回填其他用户任务。配置已更换时，旧目标仍显示 `configured=false`；恢复旧端点、集合、模型或 Neo4j 数据库配置后，才能处理相应旧任务。

JSON 输出分别列出 `local`、`indexes` 和 `initialization_errors`。顶层状态 `preview` 表示只读检查；`completed` 表示本次操作完成且没有待处理索引任务；`pending` 表示仍有未完成任务；`partial_failure` 表示索引初始化或同步发生错误。错误时退出码为 1，仅留下待处理任务时为 0，调用方应同时检查报告状态、pending_after 和 has_more。不会因本地删除成功就声称远端已清理。

### 程序中使用

```python
from memory.maintenance import MemoryMaintenance

# manager 为当前应用已绑定的 MemoryManager。
maintenance = MemoryMaintenance(manager)
preview = maintenance.cleanup_expired()
result = maintenance.cleanup_expired(apply=True, limit=50)
sync_report = maintenance.sync_indexes(apply=True, limit=50)

# 不运行清理时，也可仅检查该用户的全部已登记索引目标。
inventory = maintenance.sync_indexes()
```

维护清理会将正文删除、当前事实映射删除、必要的历史记录和远端删除任务放在同一 SQLite 事务中。任务按用户、类型和目标隔离，包含版本信息。重复清理不重复记录历史；重复排队删除不会重置已有任务的 revision、尝试次数或成功状态。远端失败保留 pending，进程重启后仍可恢复。

清理后的 ID 记录在 `memory_tombstones`，只保留 ID、用户、类型与删除时间，禁止复用旧 ID 来重新插入正文。新一轮明确要求保存相同信息时，可以使用新 ID。候选原文清除后，`memory_consolidation_turns` 保留身份、轮次 ID、输入指纹和时间等最小收据，状态为 forgotten；重放该轮返回 skipped/turn_forgotten，不再提取或保存。正在提取的旧轮次也不能覆盖这个状态。

向量与图查询仍以 SQLite 当前有效记录及索引版本为准，因此删除后即使远端旧数据暂时存在，也不会通过应用检索返回。每个目标只允许一个同步 worker；遇到服务故障时结束该目标本批次，其他目标继续尝试。应用可按需调用维护脚本，当前没有后台调度或跨进程 worker 锁。

这版的清除范围是当前数据库表和受管理索引中的记录，不处理备份、外部日志或尚未实现的媒体资源，也不自动压缩 SQLite 文件。自动历史保留期限、按重要性淘汰、旧目标自动退役与 embedding 迁移重建仍需后续扩展。

### 清空当前对话

交互脚本 `scripts.chat_with_memory` 支持 `/clear`，直接清空当前工作记忆与 Agent 缓存，不调用模型，不删除长期记忆。程序中使用 `agent.clear_memory_session()`；新的提问仍可自动召回长期偏好。

单独管理工作记忆时，也可使用 `maintenance.clear_session()` 预览、`maintenance.clear_session(apply=True)` 执行。该方法只处理共享工作记忆，不知道应用里其他 Agent 的日志缓存；使用正在运行的 Agent 时，推荐调用 Agent 的完整会话清理方法。

专项验证全部使用临时 SQLite 和模拟服务：

历史测试文件已移除。本节原测试命令不再适用；当前可运行的验证入口及覆盖范围见 [根目录 README](../README.md#离线验证)。

## Agent 执行层

应用 Agent 从 `agents` 导入 `Agent`、`AgentConfig`。详细契约与迁移见 [agents/README.md](../agents/README.md)。
应用通过 `agent.execute(...)` 获取 `AgentResult`：仅 `status == "completed"` 表示回答完成。
达到预算、超时、取消和模型失败均不保存半轮工作对话，也不启动自动候选整理；已经执行的显式 memory 写入仍保留，执行收据记录实际工具观察。
`agent.run(...)` 仅返回完成的回答，未完成时抛出包含 `.result` 的 AgentError 子类。

## 文档知识库与记忆

TXT/Markdown RAG 使用独立文档、分块和全文索引表，与用户事实和事件记忆分别管理。页面可启用 rag_search 原生工具，并展示实际来源引用。见 [rag/README.md](../rag/README.md)。
