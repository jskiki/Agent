# VeriAgent · 可验证研究与知识分析 Agent

一个基于 Python 自研运行时构建的**可验证研究与知识分析 Agent**，提供 FastAPI + SSE 原生网页工作台。不依赖黑盒编排框架，通过原生函数调用执行工具，管理分层长期记忆与文档知识库，并以 Map-Reduce 并行证据卡与双层核验流水线交付可溯源的长文档分析报告。

## 能完成什么

- **对话与会话恢复**：同步或流式回答，保存回合档案、真实工具收据和文档引用；网页支持实时进度、断线续流与协作取消。
- **主流程按需多 Agent 协作**：复杂问题由主 Agent 委派最多两个只读研究子 Agent 并行取证，支持两批研究、证据引用统一编号、父子执行归档，以及按进度追加、换策略和提前收尾的自适应预算；简单问题仍可直接回答。
- **长期记忆**：保存事实、偏好和经历，支持候选审核、显式纠正、历史追溯和遗忘。
- **文档知识库**：导入 UTF-8 TXT/Markdown，进行本地词法检索、原文阅读和引用；可选向量与混合检索。
- **报告任务**：固定资料版本、分析要求和章节，支持单轮阅读与 Map-Reduce 并行分片、证据卡核验、直接或分章节汇总，以及已完成分片的检查点复用。
- **报告验收**：检查文件完整性、引用及阅读范围，可另行运行语义一致性核验，最终由人工审核结论。
- **可选工具与索引**：可信工作区内的 Shell 执行，以及 Qdrant 向量索引、Neo4j 关系索引。

## 快速开始

建议使用 **Python 3.12**。以下命令在项目根目录执行。

### 1. 安装核心依赖

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

macOS / Linux：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

虚拟环境、模型权重和数据库均不随仓库提供。默认页面使用远端兼容 API 和本地 SQLite，无需下载本地模型或部署向量/图服务。

### 2. 配置模型

首次运行时，将 [.env.example](.env.example) 复制为 `.env`；已有 `.env` 时直接编辑原文件。

Windows PowerShell：

```powershell
Copy-Item .env.example .env
```

macOS / Linux：

```bash
cp .env.example .env
```

填写模板中的三个必需值：

```dotenv
LLM_BASE_URL=https://your-provider.example/v1
LLM_MODEL_ID=your-chat-model
LLM_API_KEY=replace-with-your-api-key
```

基础地址应兼容 Chat Completions，包含服务所需的 API 前缀，模型需支持原生函数调用；流式开关还要求服务支持对应流式响应。示例值是占位符，请替换为自己使用的服务配置。配置读取逻辑见 [llms/config.py](llms/config.py)。

### 3. 启动 Web 工作台

Windows PowerShell：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m api.server
```

macOS / Linux：

```bash
.venv/bin/python -X utf8 -m api.server
```

浏览器打开 <http://127.0.0.1:8000>，API 文档位于 <http://127.0.0.1:8000/docs>。前端使用原生 JavaScript，由后端直接提供静态文件，无需额外安装 Node.js 或构建前端。启动地址和端口可通过进程环境变量 `AGENT_HOST`、`AGENT_PORT` 修改，默认分别为 `127.0.0.1`、`8000`。

页面提供“对话、报告任务、记忆、知识库”四个工作区，默认 SQLite 文件为 `data/agent_workspace.db`（默认用户 `default-user`），首次操作会自动创建。侧栏可切换历史会话，“设置”中可调整用户、数据库路径及功能开关。Web 工作台支持 SSE 实时进度、断线续流、协作取消、Map-Reduce 模式选择与断点续跑，以及报告正文与原文来源联动高亮。

## 第一次使用

1. 在“知识库”上传 TXT 或 Markdown，单文件最多 5 MiB。
2. 在“对话”中启用文档知识库，提问并核对来源；也可以要求保存一条明确偏好。
3. 在“报告任务”选择资料，填写分析要求、必需章节和文件名，选择执行模式及是否启用语义核验，再生成报告。
4. 查看报告与原文、双层验收明细及风险项，人工批准后任务才显示“业务完成”。

### 对话中的按需研究协作

对话页默认勾选“按需协作”；同时开启“文档知识库”或“联网搜索”即可提供对应研究数据源。主 Agent 根据问题决定是否调用 `delegate_research`，例如“分别研究方案 A 的性能与方案 B 的迁移成本，再比较风险”。普通问答和简单事实查询不强制创建子 Agent。

每批最多两个独立子任务，每轮最多两批。子 Agent 只使用获准的数据源检索和读取，不写记忆、文件，不执行 Shell，也不能继续委派。主 Agent 统一汇总返回的真实 `[R数字]` / `[W数字]` 证据；页面展示子任务状态，“执行详情”可查看父子收据、原始研究结论、引用映射及合计用量。

API 调用通过聊天请求中的 `options.multi_agent=true` 启用（API 默认关闭以兼容已有调用），并设置 `rag=true` 或 `web_search=true`；CLI 使用：

```bash
python -m scripts.chat_with_memory --user-id default-user --db-path data/agent_workspace.db --rag --multi-agent
```

每次模型请求都会收到执行器更新的剩余预算与进度。子任务从少量额度开始，实际取得新来源、推进原文范围或完成不同工具操作后可追加额度；连续两次无进展会提示换策略，再无进展则进入只汇总已有证据的收尾阶段。可在子任务中指定 `aspects` 作为要点标签，关键词覆盖仅作进度线索，不代表语义核验通过。

默认父子回答循环的硬上限仍为 24 次模型尝试、28 次工具尝试、120 秒；主 Agent 的单实例保护上限为 16 次模型/工具，子任务为 12 次模型/工具与 60 秒。到达硬上限前会根据剩余调用、时间和已报告 token 提前收尾，并为主 Agent 保留资源。40,000 token 阈值按提供方实际上报用量停止后续工作，在途并发请求可能超过阈值，未上报用量时会标记统计不完整。记忆候选提取仍是独立后处理。实现与故障语义见 [按需多 Agent 研究说明](docs/notes/多Agent按需研究.md)。

报告任务交付格式为 Markdown，支持以下模式，大小按必读范围的字符数计算：

| 模式 | 资料范围 | 执行方式 |
| --- | --- | --- |
| `single` | 最多 5 份、合计不超过 24,000 字符 | 单轮上下文内定向阅读与撰写。 |
| `map_reduce` | 最多 20 份、合计不超过 300,000 字符 | 按行分片并行阅读，提交逐字核验的证据卡，再直接或分章节汇总。 |
| `auto`（默认） | 同上 | 超过单轮的文档数量或字符上限时自动切换 Map-Reduce。 |

Web 表单默认读取所选资料全文；API 请求可为每份资料指定行范围。未完成且不处于 `running` 状态的 Map-Reduce 任务可显式续跑，复用已完成且范围匹配的阅读分片；资料版本变化后需重新确认任务。语义核验只辅助人工判断，失败或未发现风险均不会自动批准报告。

报告文件按用户/会话分目录保存，默认位于所选数据库同级的 `reports/` 下。文件、来源与阅读范围通过代码检查后，任务进入 `needs_review`；人工批准后才为 `passed`。

详细规则见 [报告任务验收指南](docs/notes/报告任务验收指南.md)。

### 长期记忆管理规则

- **编辑与删除**：修改正文或重要程度时，事实标识和身份不变，事实保留变更历史；保存使用版本校验，拒绝覆盖其他标签页刚做的修改。修改带关系的事实正文时会清除旧关系。删除可选择同时清除事实历史；无论是否清除，关联整理轮次的全部候选都会被清理并标为已遗忘，防止旧轮次重放，同轮次其他已保存记忆不受影响。模型通过 memory 工具删除时采用同一规则。
- **范围**：删除长期记忆不会删除聊天原文、报告或外部备份；“清空近期对话”只清除当前会话的工作上下文，保留长期记忆、候选和防重放收据。批准、编辑、删除立即写入本地 SQLite，不调用模型或远端数据库，已登记的索引目标会排入同步任务。
- **候选审核**：开启自动提取后，对话结束会多一次提取请求，结果先进入候选，不直接成为长期记忆。批准前可修改正文，需确认已核对原文；重复提交返回既有结果，已拒绝的候选不会自动重新保存。若事实标识与已有的不同事实冲突，不会覆盖原记录，需先编辑对应事实。明确要求助手“记住”时仍可由 memory 工具直接保存。底层 `MemoryConfig.consolidation_review_required` 默认关闭，Web 工作台的 AgentService 显式开启。
- **索引同步**：同步可能调用 Embedding、Qdrant、Neo4j，失败时任务保留；没有后台调度。同一进程内同一索引目标只允许一个同步者，争用时提示稍后重试，不记为失败；同步期间的新修改会把旧任务标为 superseded。多个独立进程之间不做协调，请避免同时向同一目标同步。
- **验收建议**：用临时数据库或独立用户检查批准、拒绝、重复提交、事实编辑与历史、用户/会话隔离和删除后防重放。模型说“记住了”不等于已保存，以实际记忆记录和工具收据为准。

## 离线验证

安装核心依赖后，不配置模型也可以运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m scripts.verify_agent --offline
```

macOS / Linux 使用 `.venv/bin/python -X utf8 -m scripts.verify_agent --offline`。

此入口使用临时数据库、临时文件和确定性模型响应，验证单轮与 Map-Reduce 报告交付、分片续跑、文件/引用/阅读检查、语义核验隔离、人工审核、提交重放、资料变化和旧档案兼容。它不请求真实模型或远端索引。`--live` 运行已有的真实模型与工具验收链路，会产生模型请求。

另有 API 验收与统一评测入口，以下使用已安装依赖的 `python`：

```bash
# API、SSE、取消、报告续跑、下载审核及记忆操作的离线验收
python -X utf8 -m scripts.verify_api

# 主流程多 Agent 委派、证据合并、预算、取消、归档及 API/SSE 的离线集成验收
python -X utf8 -m scripts.verify_research

# 每步预算反馈、进度驱动追加、无进展换策略、提前收尾与硬上限隔离
python -X utf8 -m scripts.verify_adaptive_budget

# 校验五套内置评测数据，并运行本地词法检索基线
python -X utf8 -m scripts.run_eval --dry-run
```

仓库当前不包含原 `tests/` 目录；现有验收脚本与 `eval/` 内置基准可直接运行。`--dry-run` 中，工具决策、语义核验、长报告和记忆套件主要校验数据与确定性规则，不测量真实模型表现。

## 量化评测

`eval/` 包含 RAG 检索（36 题、8 文档）、工具决策（28 题）、语义核验器（20 条论断）、长报告（8 文档、10 个事实针）和长期记忆治理（12 组剧本）五套基准。

```bash
# 使用 .env 中的模型运行全部套件，保存 Markdown 与同名 JSON 成绩单
python -X utf8 -m scripts.run_eval --suite all --live --output eval/results/latest.md

# 单独评测工具决策，或评测并同步向量/混合检索
python -X utf8 -m scripts.run_eval --suite tools --live
python -X utf8 -m scripts.run_eval --suite rag --live --rag-mode all --sync-vectors
```

`--live` 的模型套件会产生真实模型请求；向量检索还需配置 Embedding 和 Qdrant。工具决策套件只测工具选择与参数，不执行模型选择的工具；长报告及记忆套件会在临时数据库和报告目录中实际运行对应流程。

已有运行记录见 [eval/results/](eval/results/)，其中 [2026-11-30 最新真实模型成绩单](eval/results/latest_live.md) 使用 `deepseek-flash`：词法检索 Recall 为 96.4%、MRR 为 0.896、无答案拒答率达 87.5%；工具综合准确率为 89.3%（选对率 92.9%、非法参数 0）；语义核验器高危矛盾检出 100% / 误报率 0%；长报告硬验收进入待审核状态、10/10 事实针报告召回 100%、抗注入通过且第二层语义核验为 `completed`（核验 60 条论断、0 条矛盾）；长期记忆治理 100%（12/12）。这些是指定数据与模型下的实测结果，比较成绩时需核对数据集指纹、模型及运行模式。

独立的检索和工具选择脚本仍接受自备数据集，分别通过 `--dataset` 指定目录或 JSON 文件，参数见各脚本 `--help`。统一运行器结束不等于所有质量指标通过，应检查成绩单中的逐套状态、准确率和错误。

## 命令行入口

以下示例使用已安装依赖的 `python`：

```bash
# 交互对话，使用与页面一致的数据库路径
python -m scripts.chat_with_memory --user-id default-user --db-path data/agent_workspace.db --rag

# 导入已有 TXT/Markdown 文件或目录，替换成自己的路径
python -m scripts.ingest_documents /path/to/documents --user-id default-user --db-path data/agent_workspace.db

# 查看维护、文档同步和评测参数
python -m scripts.maintain_memory --help
python -m scripts.sync_rag --help
python -m scripts.evaluate_rag --help
python -m scripts.evaluate_tool_selection --help
python -m scripts.run_eval --help
```

## 可选服务

| 能力 | 需要准备 | 使用方式 |
| --- | --- | --- |
| 记忆/文档向量检索 | HTTP Embedding 服务、Qdrant、模板中对应配置 | 在页面启用相关开关，并同步索引；文档与记忆使用不同集合。 |
| 联网搜索 | `TAVILY_API_KEY` 或 `SERPAPI_API_KEY` | 复用 `httpx` 直连 REST API（零额外 SDK），在对话页勾选“联网搜索”或 CLI 使用 `--web-search`，返回可点击 `[W1]` 网页来源。 |
| 图记忆 | Neo4j、对应配置及 `requirements-graph.txt` | 安装可选依赖后启用图索引，按明确实体/关系查询。 |
| 本地 Shell | 可信工作区和可用 PowerShell/Bash | 在高级设置中显式启用，使用运行程序的系统权限。 |

安装图索引依赖：`python -m pip install -r requirements-graph.txt`。SQLite 正文和任务台账是事实源，远端索引可重试同步；当前没有后台同步调度。

## 架构与目录

```text
Web (FastAPI + SSE) / CLI → 应用用例与归档 → Agent 模型/工具循环
                                  ↓
                        记忆 / 文档知识库 / 报告
                                  ↓
                     SQLite / 文件 / 可选远端索引
```

| 位置 | 职责 |
| --- | --- |
| [api/](api/) | FastAPI 接口、后台运行线程、SSE 续流与取消 |
| [web/](web/) | 原生 JavaScript 网页工作台、报告与原文联动展示 |
| [application/](application/) | 用例装配、会话归档、Map-Reduce 流水线、语义核验与人工审核 |
| [agents/](agents/) | 同步执行引擎、预算、事件、流装配和阅读跟踪 |
| [llms/](llms/) | 模型配置、协议、同步/异步客户端和响应解析 |
| [tools/](tools/) | 工具参数、注册、执行收据及业务工具 |
| [memory/](memory/) | 工作/情景/语义记忆、候选审核、事实历史与索引同步 |
| [rag/](rag/) | 加载、分块、词法/向量/混合检索和文档来源 |
| [infrastructure/](infrastructure/) | 配置、Embedding、Shell 和存储适配器 |
| [scripts/](scripts/) | 聊天、文档导入、维护、同步及验证入口 |
| [eval/](eval/) | 五套评测数据、资料及历史成绩单 |
| [docs/](docs/) | 项目介绍、后续规划，以及 [docs/notes/](docs/notes/) 下的操作指南、源码导读与学习笔记 |

## 阅读文档

- [术语表](GLOSSARY.md)：区分回合档案、记忆正文、候选、工具收据与索引任务。
- [记忆代码阅读指南](docs/notes/记忆系统代码阅读指南.md)、[记忆模块说明](memory/README.md)。
- [Agent](agents/README.md)、[模型接入](llms/README.md)、[工具](tools/README.md)、[RAG](rag/README.md)。
- [会话持久化与恢复](docs/notes/会话持久化与恢复.md)、[流式回答](docs/notes/流式回答.md)。
- [记忆开发路线](docs/notes/记忆系统开发路线.md)及其他个人笔记保留历史规划，功能状态以当前代码和操作指南为准。

## 当前使用范围

项目面向本地个人使用。用户 ID 用于数据范围隔离，尚未接入登录、角色授权或多租户认证。Shell 有目录、时间和输出约束，使用宿主系统权限。

Web 任务由当前进程中的后台线程执行，SSE 事件缓存支持该进程内的断线续流；进程重启后的恢复以 SQLite 归档为准。普通对话不从工具间断点自动重放；Map-Reduce 报告可由用户显式续跑并复用已完成的阅读分片，不恢复中途模型协议或未完成的单次工具调用。

`.env`、本地数据库、生成报告、日志、虚拟环境、模型缓存和个人 IDE 配置由 [.gitignore](.gitignore) 排除；仓库提供配置模板与依赖声明，供使用者重建环境。
