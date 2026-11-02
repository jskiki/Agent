# Hello Agent · 个人知识助手

一个使用 Python 和 Streamlit 构建的 Agent 项目：通过原生函数调用执行工具，管理长期记忆与文档知识库，并交付带来源和验收记录的分析报告。

## 能完成什么

- **对话与会话恢复**：同步或流式回答，保存回合档案、真实工具收据和文档引用。
- **长期记忆**：保存事实、偏好和经历，支持候选审核、显式纠正、历史追溯和遗忘。
- **文档知识库**：导入 UTF-8 TXT/Markdown，进行本地词法检索、原文阅读和引用；可选向量与混合检索。
- **报告任务**：固定资料版本、分析要求和章节，生成 Markdown 文件，检查文件完整性、引用及阅读范围，再由人工审核结论。
- **可选工具与索引**：可信工作区内的 Shell 执行，以及 Qdrant 向量索引、Neo4j 关系索引。

## 快速开始

建议使用 **Python 3.12**。以下命令在项目根目录执行。

### 1. 安装核心依赖

Windows PowerShell：

```powershell
python -m venv .venv-ui
.\.venv-ui\Scripts\python.exe -m pip install -r requirements-ui.txt
```

macOS / Linux：

```bash
python3 -m venv .venv-ui
.venv-ui/bin/python -m pip install -r requirements-ui.txt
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

### 3. 启动页面

Windows PowerShell：

```powershell
.\.venv-ui\Scripts\python.exe -X utf8 -m streamlit run app.py --server.address 127.0.0.1
```

macOS / Linux：

```bash
.venv-ui/bin/python -X utf8 -m streamlit run app.py --server.address 127.0.0.1
```

浏览器打开 <http://127.0.0.1:8501>。页面提供“对话、报告任务、记忆、知识库”四个工作区，默认 SQLite 文件为 `data/acceptance_memory.db`，首次操作会自动创建。用户、会话及数据库路径可在侧栏切换。

## 第一次使用

1. 在“知识库”上传 TXT 或 Markdown，单文件最多 5 MiB。
2. 在“对话”中启用文档知识库，提问并核对来源；也可以要求保存一条明确偏好。
3. 在“报告任务”选择资料，填写分析要求、必需章节和文件名，再生成报告。
4. 查看验收明细、加载报告并核对原文，人工批准后任务才显示“业务完成”。

报告任务首版支持 Markdown、最多 5 份资料，必读范围合计最多 24,000 字符，可指定行范围。报告文件按用户/会话分目录保存，默认位于所选数据库同级的 `reports/` 下。代码检查证明文件和来源等硬条件满足，结论是否得到资料充分支持由人工判断。

详细操作见 [页面操作指南](note/记忆系统页面验收指南.md) 和 [报告任务验收指南](note/报告任务验收指南.md)。

## 离线验证

安装核心依赖后，不配置模型也可以运行：

```powershell
.\.venv-ui\Scripts\python.exe -X utf8 -m scripts.verify_agent --offline
```

macOS / Linux 使用 `.venv-ui/bin/python -X utf8 -m scripts.verify_agent --offline`。

此入口使用临时数据库、临时文件和确定性模型响应，验证报告交付、文件/引用/阅读检查、人工审核、提交重放、资料变化和旧档案兼容。它不请求真实模型或远端索引。`--live` 运行已有的真实模型与工具验收链路，会产生模型请求。

仓库当前不包含原 `tests/` 和内置评测数据集。检索与工具选择评测需要自己准备数据，并通过 `--dataset` 指定，具体参数见脚本 `--help`。历史笔记中的测试数量、评测分数和本地运行产物属于开发记录。

## 命令行入口

以下示例使用已安装依赖的 `python`：

```bash
# 交互对话，使用与页面一致的数据库路径
python -m scripts.chat_with_memory --user-id user-1 --db-path data/acceptance_memory.db --rag

# 导入已有 TXT/Markdown 文件或目录，替换成自己的路径
python -m scripts.ingest_documents /path/to/documents --user-id user-1 --db-path data/acceptance_memory.db

# 查看维护、文档同步和评测参数
python -m scripts.maintain_memory --help
python -m scripts.sync_rag --help
python -m scripts.evaluate_rag --help
python -m scripts.evaluate_tool_selection --help
```

## 可选服务

| 能力 | 需要准备 | 使用方式 |
| --- | --- | --- |
| 记忆/文档向量检索 | HTTP Embedding 服务、Qdrant、模板中对应配置 | 在页面启用相关开关，并同步索引；文档与记忆使用不同集合。 |
| 图记忆 | Neo4j、对应配置及 `requirements-graph.txt` | 安装可选依赖后启用图索引，按明确实体/关系查询。 |
| 本地 Shell | 可信工作区和可用 PowerShell/Bash | 在高级设置中显式启用，使用运行程序的系统权限。 |

安装图索引依赖：`python -m pip install -r requirements-graph.txt`。SQLite 正文和任务台账是事实源，远端索引可重试同步；当前没有后台同步调度。独立网页搜索示例的附加依赖不包含在核心依赖中，也未注册到默认页面工具集。

## 架构与目录

```text
页面 / CLI → 应用用例与归档 → Agent 模型/工具循环
                              ↓
                    记忆 / 文档知识库 / 报告
                              ↓
                 SQLite / 文件 / 可选远端索引
```

| 位置 | 职责 |
| --- | --- |
| [app.py](app.py) | Streamlit 入口与工作区导航 |
| [application/](application/) | 用例装配、会话档案、记忆管理与报告验收页面 |
| [agents/](agents/) | 同步执行引擎、预算、事件、流装配和阅读跟踪 |
| [llms/](llms/) | 模型配置、协议、同步/异步客户端和响应解析 |
| [tools/](tools/) | 工具参数、注册、执行收据及业务工具 |
| [memory/](memory/) | 工作/情景/语义记忆、候选审核、事实历史与索引同步 |
| [rag/](rag/) | 加载、分块、词法/向量/混合检索和文档来源 |
| [infrastructure/](infrastructure/) | 配置、Embedding、Shell 和存储适配器 |
| [scripts/](scripts/) | 聊天、文档导入、维护、同步及验证入口 |
| [note/](note/) | 操作指南、源码导读、学习笔记与历史设计记录 |

## 阅读文档

- [术语表](GLOSSARY.md)：区分回合档案、记忆正文、候选、工具收据与索引任务。
- [项目架构与函数分析快照](note/项目架构与主要函数分析报告.md)：接入报告任务前的源码导读；新增报告任务见其专题指南。
- [记忆代码阅读指南](note/记忆系统代码阅读指南.md)、[记忆模块说明](memory/README.md)。
- [Agent](agents/README.md)、[模型接入](llms/README.md)、[工具](tools/README.md)、[RAG](rag/README.md)。
- [会话持久化与恢复](note/会话持久化与恢复.md)、[流式回答](note/流式回答.md)。
- [记忆开发路线](note/记忆系统开发路线.md)及其他个人笔记保留历史规划，功能状态以当前代码和操作指南为准。

## 当前使用范围

项目面向本地个人使用。用户 ID 用于数据范围隔离，尚未接入登录、角色授权或多租户认证。Shell 有目录、时间和输出约束，使用宿主系统权限。会话档案可恢复，执行中断后不会自动从工具间断点续跑。

`.env`、本地数据库、生成报告、日志、虚拟环境、模型缓存和个人 IDE 配置由 [.gitignore](.gitignore) 排除；仓库提供配置模板与依赖声明，供使用者重建环境。
