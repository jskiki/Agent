# 数据库与源码学习笔记

本文保留学习过程中的结构草图和数据表记录；当前项目结构见 [根目录 README](../../README.md)，报告任务的新增能力见 [报告任务验收指南](报告任务验收指南.md)。

> 发布文档整理说明（2026-11-02）：当前源码和可运行入口见 [根目录 README](../../README.md)。原 `tests/` 与内置评测数据已移除；下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

## 三个数据库的作用
1.SQLite:把记忆完整保存下来,一本结构化的笔记本（就是普通数据库）
2.Qdrant:检索与用户问题相关的记忆
3.Neo4j:把信息组织成节点和关系用于保存事实之间的关系

用户提问
    ↓
根据问题选择检索方式
    ├── 查具体记录、时间范围 → SQLite
    ├── 查含义相关的往事     → Qdrant
    └── 查人物、事物的关系   → Neo4j
    ↓
整理记忆内容
    ↓
放入提示词，让大模型回答
每次提问不一定都查三个数据库

hello_agent/
├── app.py                        # 应用入口：组装模型、工具、Agent
├── agents/                       # 统一 Agent、配置、消息和工具执行
│   ├── base.py                   # 原生 Function Calling 和可选记忆
│   ├── config.py
│   └── message.py
├── llms/                         # 聊天模型适配
├── infrastructure/settings.py    # 加载应用配置
├── .env
├── .gitignore
│
├── tools/
│   ├── __init__.py
│   ├── base.py                   # Tool 接口
│   ├── registry.py               # 工具注册
│   ├── search.py                 # 网页搜索
│   ├── memory_tool.py             # 记忆添加、搜索、更新等
│   └── rag_tool.py                # 知识库检索，返回片段与来源
│
├── infrastructure/              # 记忆与 RAG 共用的底层能力
│   ├── __init__.py
│   ├── embedding.py              # 统一文本向量化
│   └── storage/
│       ├── __init__.py
│       ├── sqlite_store.py       # SQLite 连接与基础操作
│       ├── qdrant_store.py       # 向量写入、过滤、搜索、删除
│       └── neo4j_store.py        # 图存储，后续按需接入
│
├── memory/
│   ├── __init__.py
│   ├── base.py                   # MemoryItem 等数据结构
│   ├── config.py                 # 记忆容量、过期时间等
│   ├── manager.py                # 记忆操作调度
│   ├── repository.py             # 记忆记录与数据库之间的映射
│   ├── extractor.py              # 提取事件、偏好与事实
│   ├── context.py                # 整理记忆上下文
│   └── types/
│       ├── __init__.py
│       ├── working.py            # 当前会话
│       ├── episodic.py           # 历史事件
│       └── semantic.py           # 长期事实与偏好
│
├── rag/
│   ├── __init__.py
│   ├── schema.py                 # Document、Chunk、检索结果
│   ├── config.py                 # chunk 大小、重叠、检索数量
│   ├── loaders.py                # 读取 TXT、Markdown、PDF 等
│   ├── splitter.py               # 文档切分
│   ├── indexer.py                # 建立、更新、删除文档索引
│   ├── repository.py             # 文档与 chunk 的存取
│   ├── retriever.py              # 检索相关 chunk
│   ├── reranker.py               # 结果重排，可选
│   └── context.py                # 去重、控制长度、附上来源
│
├── knowledge_base/               # 用户提供的原始资料
│   ├── notes/
│   └── manuals/
│
├── data/                         # 运行时数据
│   └── app.db                    # 可用不同表保存记忆与文档记录
│
├── scripts/
│   └── ingest_documents.py       # 手动导入、更新知识库
│
└── tests/
    ├── test_memory.py
    ├── test_rag_ingestion.py
    ├── test_rag_retrieval.py
    └── test_agent_context.py





# 数据库中创建的表

**1. `memories`：长期记忆的当前正文**

情景记忆和语义记忆共用这张表，通过 `memory_type` 区分。

| 字段          | 类型       | 含义                               |
| ------------- | ---------- | ---------------------------------- |
| `id`          | TEXT，主键 | 记忆 ID，全表唯一                  |
| `user_id`     | TEXT       | 所属用户                           |
| `session_id`  | TEXT，可空 | 来源会话                           |
| `memory_type` | TEXT       | 记忆类型                           |
| `content`     | TEXT       | 当前正文                           |
| `importance`  | REAL       | 重要程度                           |
| `created_at`  | TEXT       | 创建时间                           |
| `updated_at`  | TEXT       | 最近更新时间                       |
| `expires_at`  | TEXT，可空 | 到期时间                           |
| `source`      | TEXT，可空 | 信息来源；语义记忆业务规则要求非空 |
| `metadata`    | TEXT       | 元数据的 JSON 字符串               |

当前 `WorkingMemory` 使用 Python 字典，不写入此表。

**2. `semantic_facts`：当前语义事实的识别信息**

用于按事实标识查询，以及正文去重。正文仍在 `memories` 中。

| 字段          | 类型       | 含义                       |
| ------------- | ---------- | -------------------------- |
| `memory_id`   | TEXT，主键 | 对应的记忆 ID              |
| `user_id`     | TEXT       | 所属用户                   |
| `fact_key`    | TEXT，可空 | 稳定事实标识，例如语言偏好 |
| `fingerprint` | TEXT       | 规范化正文的 SHA-256 指纹  |

额外的唯一索引要求：**同一用户的非空 `fact_key` 不能重复**。过期事实的 key 会由程序释放。

**3. `semantic_history`：事实历史快照**

新增、重复观察、纠正、删除等操作在这里追加历史。

| 字段          | 类型              | 含义                                                         |
| ------------- | ----------------- | ------------------------------------------------------------ |
| `sequence`    | INTEGER，自增主键 | 历史流水号                                                   |
| `memory_id`   | TEXT              | 对应的记忆 ID                                                |
| `user_id`     | TEXT              | 所属用户                                                     |
| `change_kind` | TEXT              | 变化类型，如 `added`、`observed`、`updated`、`deleted`、`expired`、`imported` |
| `recorded_at` | TEXT              | 本次历史记录时间                                             |
| `snapshot`    | TEXT              | 当时完整记忆的 JSON 快照                                     |

同一个 `memory_id` 可以对应多条历史。

**4、5. `memory_vector_targets`、`memory_graph_targets`：已登记的索引目标**

两张表字段结构相同：

| 字段          | 类型       | 含义                 |
| ------------- | ---------- | -------------------- |
| `target`      | TEXT，主键 | 索引目标的标识       |
| `memory_type` | TEXT       | 该目标负责的记忆类型 |

- `memory_vector_targets`：登记向量索引目标。
- `memory_graph_targets`：登记图索引目标，当前只支持语义记忆。

`target` 是程序根据索引配置生成的标识；这些表不保存数据库密码。

**6、7. `memory_vector_jobs`、`memory_graph_jobs`：索引同步任务**

两张表字段结构也相同：

| 字段          | 类型            | 含义                               |
| ------------- | --------------- | ---------------------------------- |
| `memory_id`   | TEXT            | 要同步的记忆                       |
| `target`      | TEXT            | 同步到哪个索引目标                 |
| `user_id`     | TEXT            | 所属用户                           |
| `memory_type` | TEXT            | 记忆类型                           |
| `revision`    | TEXT            | 本次变更的版本标识                 |
| `action`      | TEXT            | `upsert` 新增或更新，`delete` 删除 |
| `state`       | TEXT            | `pending` 待处理，`synced` 已同步  |
| `attempts`    | INTEGER，默认 0 | 已尝试处理的次数                   |
| `last_error`  | TEXT，可空      | 最近一次错误类型                   |

两表的联合主键都是：

```
(memory_id, target)
```

因此，同一记忆在同一目标下只有一条当前任务记录；后续修改会更新任务及版本。

它们保存的是**同步状态，不是向量或图关系本身**。向量在 Qdrant，图索引在 Neo4j。

**8. `memory_consolidation_turns`：自动整理的轮次台账**

记录一轮对话的整理进度，支持重试并防止重复处理。

| 字段         | 类型       | 含义                                                         |
| ------------ | ---------- | ------------------------------------------------------------ |
| `user_id`    | TEXT       | 所属用户                                                     |
| `session_id` | TEXT       | 所属会话                                                     |
| `turn_id`    | TEXT       | 对话轮次 ID                                                  |
| `input_hash` | TEXT       | 完整轮次内容的哈希，防止同一轮次 ID 对应不同内容             |
| `state`      | TEXT       | 如 `extracting`、`processing`、`completed`、`failed`、`forgotten` |
| `error_type` | TEXT，可空 | 整理失败的错误类型                                           |
| `created_at` | TEXT       | 台账创建时间                                                 |
| `updated_at` | TEXT       | 状态更新时间                                                 |

联合主键是：

```
(user_id, session_id, turn_id)
```

这张表保存处理收据和状态，不是完整聊天正文。

**9. `memory_candidates`：模型提出的记忆候选**

记录模型提出了什么，以及程序如何处理。

| 字段           | 类型       | 含义                                                         |
| -------------- | ---------- | ------------------------------------------------------------ |
| `candidate_id` | TEXT，主键 | 候选 ID                                                      |
| `user_id`      | TEXT       | 所属用户                                                     |
| `session_id`   | TEXT       | 来源会话                                                     |
| `turn_id`      | TEXT       | 来源轮次                                                     |
| `payload`      | TEXT       | 候选内容及引用证据等，保存为 JSON                            |
| `state`        | TEXT       | `pending`、`stored`、`deduplicated`、`needs_review`、`not_configured`、`failed` |
| `reason`       | TEXT，可空 | 保存、待检查或失败的原因                                     |
| `memory_id`    | TEXT，可空 | 保存或去重后关联的正式记忆 ID                                |
| `created_at`   | TEXT       | 候选创建时间                                                 |
| `updated_at`   | TEXT       | 处理更新时间                                                 |

候选存在于这张表，**不代表它已经成为有效长期记忆**。

**10. `memory_tombstones`：维护删除后的最小标记**

维护清除记忆后，保留标记，避免旧 ID 被重试写入而复活内容。

| 字段          | 类型       | 含义            |
| ------------- | ---------- | --------------- |
| `memory_id`   | TEXT，主键 | 已清除的记忆 ID |
| `user_id`     | TEXT       | 所属用户        |
| `memory_type` | TEXT       | 记忆类型        |
| `deleted_at`  | TEXT       | 清除时间        |

这里不保存正文。普通 `delete()` 与维护清除不同，普通删除不会写入这张标记表。

这些表主要通过下面几个标识关联：

```
memory_id：
当前正文 ↔ 事实识别信息 ↔ 历史 ↔ 索引任务 ↔ 删除标记

user_id + session_id + turn_id：
整理轮次 ↔ 该轮候选

候选的 memory_id：
候选 ↔ 最终保存或去重对应的正式记忆
```

当前建表语句**没有声明外键**，这些关联与一致性主要由程序校验和事务保证。以上是代码定义的结构，未检查你本机数据库是否已经初始化了全部表。
