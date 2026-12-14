> 文档同步说明（2026-11-30）：当前源码、Web 入口和验证方式见 [根目录 README](../README.md)。原 `tests/` 与旧 Streamlit 页面已移除；当前内置基准位于 [eval/](../eval/)，统一入口为 `python -m scripts.run_eval`。下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

`rag/` 负责 **文档导入、分块、存储、检索和来源引用**。当前支持 TXT/Markdown 的关键词、向量语义和组合检索，最终答案由 `Agent` 调用模型生成。

已导入文档也支持原文浏览：`document_list` 分页列出当前用户文档，`document_read` 按行读取 SQLite 正文，并返回版本、准确位置和共享引用编号。页面启用文档问答、命令行使用 `--rag` 时自动注册。阅读支持预算内续读和预期版本校验，无需向量同步；接口与示例见 [tools/README.md](../tools/README.md)。仓库接口为 `documents(..., offset=...)` 和 `read_document(...)`。

| 文件                                                   | 作用                                                         |
| ------------------------------------------------------ | ------------------------------------------------------------ |
| [config.py](config.py)         | 定义 `RAGConfig`：文件大小、分块大小、查询长度、返回数量和上下文预算等限制。 |
| [schema.py](schema.py)         | 定义各模块之间传递的数据结构，例如文档、分块、导入报告和检索结果。 |
| [loaders.py](loaders.py)       | **读取文件**。支持本地路径和上传的字节数据；检查类型、大小、UTF-8 编码，统一换行并计算内容哈希。 |
| [splitter.py](splitter.py)     | **切分正文**。TXT 按段落处理，Markdown 识别标题；保留完整代码块，记录每块的标题、行号和字符位置。 |
| [indexer.py](indexer.py)       | **组织导入流程**。`DocumentIndexer` 串起“读取 → 分块 → 保存”，供页面和命令行共用。 |
| [repository.py](repository.py) | **管理数据库**。保存文档、分块和全文索引，处理重复导入、更新、删除、用户隔离，并执行检索和排序。 |
| [retriever.py](retriever.py)   | **准备检索词和查询表达式**。英文拆词、中文生成重叠双字片段，过滤部分常见词，构造安全的全文查询。实际全文查询在 `repository.py`；RAGRetriever 协调关键词、向量和组合检索。 |
| [context.py](context.py)       | **整理模型可用的检索结果**。控制片段长度和总预算，生成 `[R1]` 等引用编号，核对答案中的编号，并提供文档问答规则 `RAG_POLICY`。 |
| [reranker.py](reranker.py)     | 提供 RRF 排名融合，合并关键词与向量候选；尚未使用学习型重排模型。 |
| [__init__.py](__init__.py)     | 统一导出公开接口，方便使用 `from rag import DocumentIndexer, RAGRepository`。 |

`schema.py` 中的四个主要结构分别对应不同阶段：

- `LoadedDocument`：已经读出来的完整文档。
- `Chunk`：文档切分后的一块正文及其位置。
- `IngestReport`：导入结果，如新建、更新或跳过。
- `SearchHit`：检索命中的分块，带来源、版本和分数。


## 向量索引与组合检索

新增 `rag/vector_index.py` 负责可重试同步与当前版本核对；`rag/evaluation.py` 和 `scripts/evaluate_rag.py` 负责有标注的检索评估。

页面侧栏“文档检索方式”有三个选择：

- **关键词**：本地 FTS5 检索，默认模式。
- **语义**：查询 Embedding + Qdrant 向量检索。
- **组合**：两路分别召回候选，按分块去重，通过 RRF 融合排名。

导入始终先保存 SQLite 正文，不自动连接向量服务。首次选择语义或组合后，点击“同步文档向量”，再进行手动检索或启用文档问答。切换模式、刷新页面和查看台账不会自动同步。

语义查询、向量同步会使用现有 `.env` Embedding 配置，新增的集合变量为：

```dotenv
QDRANT_RAG_COLLECTION=agent_documents
```

该集合必须与 `QDRANT_MEMORY_COLLECTION` 不同，默认已区分。RAG 配置优先使用 EMBED_DIMENSIONS 作为向量维度；现有集合维度不匹配会失败，不自动覆盖集合。模型或维度变更时使用相应的新索引目标，必要时更换集合并重新同步。

检索方式由应用配置，模型不能更改用户范围或检索模式。`RAGRepository.search()` 保持关键词查询接口；三种模式统一使用 `RAGRetriever`，原生 `rag_search` 工具也通过它执行。

### 索引一致性

- 独立台账 `rag_vector_targets`、`rag_vector_jobs` 保存索引目标和每个分块的 upsert/delete 任务。
- 文档保存、分块替换或删除与同步任务在同一 SQLite 写事务中提交；未成功写入全文不会留下孤立任务。
- 新目标初始化时回填当前用户已有分块。重复注册目标或重复导入，不重置已同步收据和重试次数。
- 每个分块的向量包含 chunk_id、document_id、user_id、model_key、revision；正文始终从 SQLite 读取。
- 查询命中后再次核对用户、文档、模型目标、版本和同步收据。未同步、已更新或已删除的旧向量不会作为当前文档返回。
- 远端失败保留 failed_pending；重启后可继续同步。同步期间文档发生变化时，旧任务不能覆盖新的任务状态。
- 同进程会阻止同一数据库、目标的重叠同步。不同进程仍需确保一个目标只有一个 worker，当前没有跨进程锁或后台调度。
- 删除立即从应用检索中移除文档，远端数据在同步时清理。旧目标任务保留，需要使用对应配置同步；没有自动退役旧模型目标。

“语义”服务不可用时报告错误；“组合”单路失败时返回另一条可用路线，并明确标记 degraded 和 errors。没有命中、服务失败和 pending_jobs 是不同状态。每轮来源和执行详情保留这些诊断，避免把故障当成没有答案。

### RRF 与分数

`rag/reranker.py` 使用 `sum(1 / (k + rank))` 融合两路排名，默认 k=60；采用从 1 开始的排名，重复候选在每条路线中只计一次。BM25 和余弦分数保留为 lexical_score、vector_score，排名保留为 lexical_rank、vector_rank，不直接混加两种原始分数。RRF 是排名融合方法。[Qdrant 混合查询官方说明](https://qdrant.tech/documentation/search/hybrid-queries/)

新配置：retrieval_mode、vector_score_threshold（默认 0.5）、candidate_multiplier（默认 4）、rrf_k（默认 60）、vector_sync_limit（默认 100）。阈值需要根据实际 Embedding 模型和资料评估，分数不代表答案可信度。

### 命令行

导入并同步一批向量：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.ingest_documents docs/notes --user-id default-user --db-path data/agent_workspace.db --vectors
```

重试同步，每批最多 100 个任务；报告 pending 大于 0 时继续运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.sync_rag --user-id default-user --db-path data/agent_workspace.db
```

使用组合检索对话：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.chat_with_memory --user-id default-user --db-path data/agent_workspace.db --rag --rag-mode hybrid
```

### 评估与历史基线

当前内置评测集位于 [eval/rag/](../eval/rag/)，包含 8 份资料、36 道题。运行 `python -m scripts.run_eval --suite rag --dry-run` 可离线校验资料并测量词法检索基线；使用 `--live --rag-mode all --sync-vectors` 可比较词法、向量与混合检索（需要 Embedding 和 Qdrant）。

下方独立脚本也可直接使用 `--dataset eval/rag`。自备数据时，目录应包含 `cases.json` 和 `docs/*.md`；将 `your_rag_dataset` 替换为实际路径。当前基准的成绩与旧基准不可直接比较，需核对各自数据集指纹；无答案准确率衡量检索器是否返回空结果，不衡量最终回答的拒答质量。

原 `tests/fixtures/rag_eval/`（已移除）曾提供 6 份资料、24 个标注问题（9 个关键词、11 个改写、4 个无答案）。每个有答案问题标注预期文件及应出现的证据文本。历史数据集上的词法 Top-5 命中率为 80%，MRR 为 0.76，无答案准确率为 100%；这些是原小型资料集上的历史记录。

无需网络的词法评估：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.evaluate_rag --dataset your_rag_dataset --mode lexical --output data/rag_lexical_eval.json
```

使用实际 Embedding/Qdrant 比较三种模式：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.evaluate_rag --dataset your_rag_dataset --mode all --db-path data/rag_eval.db --sync --output data/rag_all_eval.json
```

向量评估使用持久化数据库和默认专用用户 rag-eval，保留正文和远端同步台账；请勿混入其他文档。--sync 会真实生成向量。未同步完成或初始化失败时，向量模式标记为 not_ready，不生成误导性质量分数。可以通过 --vector-threshold 和 --rrf-k 调整参数；报告记录语料指纹、配置、分组结果及逐题结果。

历史开发阶段曾使用模拟服务测试向量、混合、HTTP 协议和页面流程（这些测试现已移除）；模拟向量只用于验证程序行为，不能作为真实语义检索质量结论。





## 历史实现记录

当时实现**向量检索和混合检索**，共涉及 **32 个文件：新增 15 个，修改 17 个**。

新增的功能文件：

| 文件                                                         | 作用                                       |
| ------------------------------------------------------------ | ------------------------------------------ |
| [rag/vector_index.py](vector_index.py) | 文档向量同步、向量查询、版本校验和失败重试 |
| [rag/evaluation.py](evaluation.py)   | 计算检索评测指标，例如 Recall@K、MRR       |
| [infrastructure/storage/rag_qdrant_store.py](../infrastructure/storage/rag_qdrant_store.py) | 文档专用的 Qdrant 存储和查询               |
| [scripts/sync_rag.py](../scripts/sync_rag.py) | 命令行同步文档向量                         |
| [scripts/evaluate_rag.py](../scripts/evaluate_rag.py) | 命令行运行检索评测                         |
| `tests/unit/test_rag_vector.py`（历史文件，已移除） | 向量检索、同步、混合检索等测试             |

修改的已有文件：

| 文件                                                         | 主要改动                                 |
| ------------------------------------------------------------ | ---------------------------------------- |
| [rag/config.py](config.py)           | 增加检索模式、向量阈值、RRF 等配置       |
| [rag/schema.py](schema.py)           | 扩展检索命中字段，增加检索结果报告       |
| [rag/repository.py](repository.py)   | 增加向量同步任务记录及当前文档版本校验   |
| [rag/retriever.py](retriever.py)     | 增加关键词、向量、混合三种检索模式的调度 |
| [rag/reranker.py](reranker.py)       | 原为空文件，补充 RRF 排名融合实现        |
| [rag/context.py](context.py)         | 工具结果增加检索模式、失败和同步状态     |
| [rag/__init__.py](__init__.py)       | 更新模块导出                             |
| [rag/README.md](README.md)           | 补充配置、同步、评测和使用说明           |
| [infrastructure/storage/qdrant_store.py](../infrastructure/storage/qdrant_store.py) | 调整公共传输逻辑，支持文档存储复用       |
| [tools/rag_tool.py](../tools/rag_tool.py)     | 接入新的检索调度器                       |
| [application/agent_service.py](../application/agent_service.py) | 接入检索模式、向量同步和状态查询         |
| [api/server.py](../api/server.py) / [web/](../web/) | Web 工作台模式选择、同步按钮和状态提示     |
| [scripts/ingest_documents.py](../scripts/ingest_documents.py) | 导入文档后可选择同步向量                 |
| [scripts/chat_with_memory.py](../scripts/chat_with_memory.py) | 命令行聊天支持选择 RAG 检索模式          |
| `tests/unit/test_streamlit_app.py`（历史文件，已移除） | 补充页面操作测试                         |
| [docs/notes/记忆系统代码阅读指南.md](../docs/notes/记忆系统代码阅读指南.md) | 更新代码阅读说明                         |
| `note/记忆系统页面验收指南.md`（历史文件，已移除，规则并入根 README） | 更新页面验收步骤                         |

另外新增 **9 个评测数据文件**，位于 `tests/fixtures/rag_eval`（历史文件，已移除）：

```
README.md
cases.json
baseline_lexical.json
docs/sync.md
docs/ownership.md
docs/chunks.md
docs/citations.md
docs/hashes.md
docs/calling.md
```

如果接着阅读代码，建议按 **`config.py → schema.py → retriever.py → reranker.py → vector_index.py`** 的顺序看。

星期四18:05

我应该按什么顺序阅读你刚才新加的功能

星期四20:27

建议按 **“配置与数据结构 → 检索流程 → 向量同步 → Agent 接入”** 的顺序阅读。先了解数据怎么流动，再看存储细节。

| 顺序 | 文件                                                         | 阅读重点                                                 |
| ---- | ------------------------------------------------------------ | -------------------------------------------------------- |
| 1    | [rag/config.py](config.py)           | 三种模式 `lexical`、`vector`、`hybrid`，以及新增参数     |
| 2    | [rag/schema.py](schema.py)           | `SearchHit` 新增的分数、排名字段，以及 `RetrievalReport` |
| 3    | [rag/retriever.py](retriever.py)     | 重点看新增的 `RAGRetriever`：怎样选择检索方式、处理失败  |
| 4    | [rag/reranker.py](reranker.py)       | RRF 如何把关键词排名和向量排名合并                       |
| 5    | [rag/vector_index.py](vector_index.py) | 查询如何转成向量、如何检索，以及文档向量如何同步         |
| 6    | [infrastructure/storage/rag_qdrant_store.py](../infrastructure/storage/rag_qdrant_store.py) | 向量如何存入 Qdrant，以及用户、文档过滤条件              |
| 7    | [rag/repository.py](repository.py)   | 重点看新增的同步任务记录、版本校验、更新与删除逻辑       |
| 8    | [rag/context.py](context.py)         | 检索结果如何变成模型能读取的上下文                       |
| 9    | [tools/rag_tool.py](../tools/rag_tool.py)     | Agent 调用 RAG 工具时，如何进入上述流程                  |
| 10   | [application/agent_service.py](../application/agent_service.py) → [api/server.py](../api/server.py) | 各个组件如何组装，以及 Web 工作台如何使用它们            |

阅读时抓住两条主线：

**查询流程：**

```
Agent 调用 RAGTool
    → RAGRetriever 选择模式
    → 关键词检索 / 向量检索
    → 混合模式通过 RRF 合并排名
    → 构建上下文并返回 Agent
```

**文档同步流程：**

```
导入、更新或删除文档
    → SQLite 记录同步任务
    → vector_index 执行任务
    → 更新 Qdrant
    → SQLite 记录同步结果
```

最后再看 `scripts/sync_rag.py`、`scripts/evaluate_rag.py` 和 `rag/evaluation.py`，了解如何运行同步与评测。**你现在可以先读 `config.py` 的新增参数，再读 `schema.py` 的 `RetrievalReport`。**
