# 应用 Agent 执行层

> 文档同步说明（2026-11-30）：当前源码、Web 入口和验证方式见 [根目录 README](../README.md)。原 `tests/` 与旧 Streamlit 页面已移除；当前内置基准位于 [eval/](../eval/)，统一入口为 `python -m scripts.run_eval`。下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

本目录负责执行模型与工具循环。`llms` 管理模型请求，`tools` 提供工具定义、注册、参数校验和执行收据，`memory` 管理身份隔离、存储、召回和候选整理。
应用统一从 `agents` 导入具体类 `Agent`。普通聊天、工具执行和可选记忆共用一个执行入口；工具调用仅支持原生 Function Calling。

工具层新接口为 `ToolRegistry.register_callable()`（带类型注解的多参数函数）与 `register_tool()`（工具对象）；每轮执行通过 `ToolRuntime` 固定定义和处理调用。工具调用统一接收 JSON 对象参数，并返回执行收据。严格模式、嵌套参数与迁移示例见 [tools/README.md](../tools/README.md)。

## 最小用法

```python
from agents import AgentConfig, Agent
from llms import LLMClient
from tools.registry import ToolRegistry

registry = ToolRegistry()
def echo(text: str) -> str:
    """返回给定文本。"""
    return text

registry.register_callable(echo)

with LLMClient.from_env() as llm:
    agent = Agent(
        "助手", llm,
        tool_registry=registry,
        config=AgentConfig(max_steps=4, max_tool_calls=3, timeout_seconds=60),
    )
    result = agent.execute("调用 echo 返回 hello，然后简短回答。", turn_id="request-1")
    if result.completed:
        print(result.answer)
    else:
        print(result.status, result.error_type)
        # observations 保存已经执行的工具记录；失败不会自动重放工具。
```

`Agent` 默认通过同步 `llm.complete()` 获取 `LLMResponse`；显式设置 `stream=True` 时，消费同步 `llm.stream()`，完整收流并校验后组装为同样的响应结构。注册工具后，将 JSON Schema 通过 `tools` 发送给模型，并设置 `tool_choice="auto"`；模型必须支持原生 Function Calling。未注册工具时不发送这些工具选项，直接生成文本答案。`complete_text()` 仅用于独立的记忆候选提取，不用于解析工具调用。
普通函数的参数名来自函数签名或显式 Schema；`Tool` 对象使用自身声明的参数字典。模型每轮可以提出多个工具调用，执行器按顺序执行，并用 `role="tool"` 和对应 `tool_call_id` 返回真实结果。

## 结果与异常

优先在应用中使用 `execute()`。它返回 `AgentResult`，包括轮次 ID、状态、回答、模型调用次数、工具尝试次数、耗时、工具执行收据、可用的 token 使用量和记忆报告。

| 状态 | 含义 |
| --- | --- |
| `completed` | 获得完整最终回答，提交本轮对话 |
| `incomplete` | 完整范围阅读仍有缺口或发生阅读失败，未提交半轮问答 |
| `failed` | 模型、协议或运行阶段发生错误；`error_type` 仅记录类型 |
| `step_limit` | 达到模型调用次数上限 |
| `tool_limit` | 达到工具调用次数上限 |
| `context_limit` | 请求或响应超过字符预算 |
| `timed_out` | 超过执行期限或模型请求超时 |
| `cancelled` | 收到协作式取消信号 |

只有 `completed` 含有可交付的 `answer`。其他状态不保存半轮对话，不进行自动记忆提取；已完成的显式工具写入仍然有效，收据保留实际结果。`completed` 表示回答循环结束，并不保证每次工具都成功，也不保证模型答案正确；应用可检查 `observations[*].outcome` 和 `error_type`。

`run()` 是简便接口，只返回完整回答。未完成时抛出 `AgentExecutionError`、`AgentLimitError`、`AgentTimeoutError` 或 `AgentCancelledError`，异常的 `.result` 保存完整收据。
参数错误、身份冲突和同实例并发调用在执行前抛出 `ValueError`、`TypeError` 或 `AgentBusyError`。
默认不打印输入、回答、推理文本或异常正文；工具异常仅以类型反馈给模型。工具主动返回的数据仍会进入收据和模型上下文，应用应按自身的数据访问规则处理这些内容。

`AgentResult` 与工具收据使用冻结 dataclass。记忆报告是独立深拷贝；修改报告内容不会修改 Agent 的记忆快照。下一轮执行不会改变上一轮的收据。
普通聊天和工具调用均汇总可用的 `LLMResponse.usage`；模型未返回用量时 `usage` 为 `None`。

## 运行事件与回调

```python
from agents import RunEvent

def on_event(event: RunEvent):
    print(event.sequence, event.kind, event.step, event.details)

result = agent.execute("读取文档并保存报告", on_event=on_event)
# 即使没有注册回调，也会保存本轮事件。
events = result.events
callback_errors = result.callback_errors
```

`run()` 同样接受 `on_event`。回调在执行线程内同步调用；应尽快返回，其耗时计入运行耗时和执行期限。异步函数会在执行前被拒绝；同步函数返回 awaitable 时计为回调失败，不会调度执行。每次回调收到独立深拷贝，修改 `details` 不会修改运行记录。普通回调异常被隔离并累计到 `callback_errors`，不会重试回调、模型或工具；进程退出和 `KeyboardInterrupt` 等中断仍按 Python 的中断行为处理。回调应只负责展示或记录，避免修改正在运行的 Agent、工具或记忆服务。

`RunEvent` 包含 `turn_id`、从 1 开始的 `sequence`、`kind`、自本轮开始的 `elapsed_seconds`、当前模型步骤 `step`、工具尝试次数 `tool_calls` 和 `details`。每轮序号重置，事件不写入模型上下文或工作记忆。它是运行阶段通知，不是 token 流，也不提供模型推理文本。

| 事件 | details 中的主要信息 |
| --- | --- |
| `run_started` / `run_finished` | 结束事件含 `status`、`error_type`；正常返回的每轮只有一个结束事件 |
| `context_started` / `context_completed` | 召回及上下文准备，完成时含记忆上下文字符数；记忆修改后的刷新也会通知 |
| `model_started` / `model_completed` / `model_failed` | 请求开始、实际返回或异常；完成含耗时、请求工具数和提供方返回的 token 用量；异常只含错误类型及耗时 |
| `tool_started` / `tool_completed` | 工具名、调用 ID；完成含真实收据的结果状态、耗时、错误类型和截断标记 |
| `reading_progress` / `reading_continuation` | 实际阅读进度变化的快照，以及 Agent 发出续读提醒的阶段 |
| `commit_started` / `commit_completed` | 保存完整问答与可选记忆整理；完成含整理状态 |

开始事件表示准备尝试，回调请求取消后可能没有对应完成事件，应以 `run_finished` 和实际工具收据核对结果。`tool_completed.outcome=unknown` 表示工具没有声明成功状态；整轮 `completed` 也不代表所有工具都成功。事件不包含用户问题、模型正文、推理协议、工具参数或输出正文；阅读进度仍包含文档名称、ID、范围及版本等元数据。

页面服务 `AgentService.chat(..., on_event=on_event)` 使用相同接口，另有 `preparation_started/completed/failed` 表示模型与工具准备。服务统一重新编号，结束事件在资源关闭后发出，因此服务和直接 Agent 调用的事件序号、耗时可不同。初始化失败也保留开始、准备失败和结束事件；相同 `turn_id` 命中已有收据时不执行、不重新发送回调。`TurnRecord.events` 保存字典形式的时间线，`callback_errors` 保存通知失败数。

Web 工作台由 [api/run_broker.py](../api/run_broker.py) 在当前进程的后台线程执行，通过 SSE 分发阶段事件、正文片段和结束记录，支持进程内断线续流与协作取消。应用服务将 `TurnRecord`、事件和实际工具收据保存到当前 SQLite 的会话表，重启后可恢复查看。恢复的模型上下文只包含已完成问答，不重放工具，也不持久化模型推理正文。Map-Reduce 报告另有已完成阅读分片的检查点复用，不等同于恢复 Agent 中途协议。详见 [会话持久化与恢复](../docs/notes/会话持久化与恢复.md) 和 [报告任务验收指南](../docs/notes/报告任务验收指南.md)。

代码阅读顺序：[events.py](events.py) 的事件与隔离发送 → [base.py](base.py) 的 `execute()` / `_execute()` 发出事件 → [agent_service.py](../application/agent_service.py) 的服务转发与收据 → [run_progress.py](../application/run_progress.py) 的中文展示行 → [api/run_broker.py](../api/run_broker.py) 与 [web/js/app.js](../web/js/app.js) 的实时 SSE 与历史展示。

## 执行预算

普通对话开启按需多 Agent 协作后，应用层另外注入共享的 `ExecutionBudget` 与每实例的 `AdaptiveBudgetController`。模型每步收到剩余预算，执行器按真实工具收据追加阶段额度，连续无进展时提示换策略并提前收尾。单实例和共享硬上限始终由执行器检查，详见 [按需研究与自适应预算](../docs/notes/多Agent按需研究.md)。下表仍为独立 `AgentConfig()` 的默认值。

| 配置 | 默认值 | 规则 |
| --- | --- | --- |
| `max_steps` | 8 | 回答循环最多调用模型的次数 |
| `max_tool_calls` | 8 | 工具调用尝试次数，含原生未知工具与参数校验失败；可设为 0 |
| `max_history_turns` | 20 | Agent 本地保存的完整问答轮数；可设为 0 |
| `max_input_chars` | 20000 | 单次用户输入字符数 |
| `max_context_chars` | 60000 | 序列化消息与工具定义的字符预算；单次模型响应也受此上限约束 |
| `max_tool_output_chars` | 12000 | 单次工具结果保留字符数，超出时明确标注截断 |
| `timeout_seconds` | 120 | 回答循环的协作式执行期限；`None` 关闭期限 |

字符预算不等于 token 数。使用 `max_tokens` / `max_completion_tokens` 设置提供方输出限制，使用 `LLMConfig` 设置模型和连接配置。
`Agent` 会先移除最旧的完整问答轮次；当前问题和正在执行的工具交互不被截断，超预算则停止。启用工作记忆后的上下文选取遵循 `MemoryConfig`；完整请求仍受 Agent 字符预算限制。

原生工具批次超过剩余调用预算时，在执行整个批次前停止，防止执行一半后才发现数量超限。工具调用 ID 必须非空且在本轮唯一。参数使用 JSON Schema 校验，拒绝未声明的顶层字段、不合法 JSON、重复 JSON 键和非有限数值；工具 schema 必须自包含，不能包含外部引用。
每轮开始时固定工具列表、参数定义和调用函数，注册表后续替换不会改变当前轮次。

启用执行期限时，模型请求的 timeout 不超过剩余时间，SDK 自动重试被关闭。期限在模型与工具执行前后检查。同步 Python 函数和正在进行的网络 I/O 无法被执行器强行中断；工具本身需要配置数据库/网络超时，必要时由应用放到独立进程执行。
回答完成后的候选整理使用 `MemoryConfig.extraction_*` 的独立预算，且属于后处理，不占回答循环的 `max_steps`。其失败记录在 `consolidation` 中，已生成的回答仍然返回；`elapsed_seconds` 包含这段耗时。

`tools`、`tool_choice`、`parallel_tool_calls`、`response_format` 与 `stop` 由 Agent 控制，不能通过模型 kwargs 覆盖。温度、输出 token 数和其他受 `llms` 支持的选项可以传入 `execute()` / `run()`。

## 取消、并发与生命周期

```python
from threading import Event

cancel = Event()
# 其他线程可调用 cancel.set()；执行器在下一处边界停止。
result = agent.execute("问题", cancellation=cancel)
```

一个 Agent 实例对应一个会话。同一实例正在执行时，另一次执行、读取历史或清空历史会立即抛出 `AgentBusyError`。不同会话创建不同实例；共享客户端或存储服务的并发能力由这些组件自身决定。不要在运行中直接修改 Agent、工具对象或 MemoryManager。

Agent 借用注入的 LLM、工具和记忆服务，不负责关闭它们。由创建资源的应用通过 context manager / `ExitStack` 关闭，避免共享客户端被某个 Agent 提前关闭。
`turn_id` 用于关联记录，Agent 本身不提供幂等保证。页面 `AgentService` 在模型/工具调用前通过 SQLite 唯一键登记提交，相同用户、会话和提交 ID 在重启后也不会自动重放；清空聊天仍保留收据。这不是跨工具副作用的整轮事务，不同提交 ID 仍可能并发执行。执行器不自动重试整轮或工具副作用。

`document_read` 的默认 `read_mode=complete` 建立本轮范围完成约束，`page` 只预览一页。Agent 只根据实际反馈的连续字符覆盖来判定读完；提前最终回答会触发一次续读提醒，相同进度仍不推进则返回 `incomplete`。提醒与后续阅读使用正常模型调用和工具收据，计入原预算，不伪造工具调用或推理字段。预算耗尽、取消和读取失败保留 `result.reading_progress`，页面与 CLI 显示实际范围、已读字符、偏移和错误；不自动重放副作用。实现见 [_reading.py](_reading.py)，接口与真实验收命令见 [工具说明](../tools/README.md)。
本版本提供同步执行及模型流式接收，不提供异步 Agent 或工具 stdout 流。流式参数与回调见 [流式回答](../docs/notes/流式回答.md)。

## Agent 与记忆

```python
from agents import AgentConfig, Agent
from tools.registry import ToolRegistry

# llm 和 manager 由调用方创建并管理生命周期。
agent = Agent(
    "记忆助手", llm, ToolRegistry(), memory_manager=manager,
    config=AgentConfig(max_steps=8),
)
result = agent.execute("请记住我的偏好。", turn_id="request-2")
```

工具调用只读取 `LLMResponse.tool_calls`；最终答案来自 `finish_reason="stop"` 的完整文本响应。没有 Action/Finish 文本解析、`custom_prompt` 或文本模式。`current_history` 返回本轮原生 assistant/tool 消息副本，包含需要回传模型的协议字段；`current_observations` 保存实际尝试的工具及结果，包括未知工具和参数失败。

思考模式下，当前轮每条原生 assistant 消息的 `reasoning_content` 原样参与下一次请求。最终回答的协议字段随问答对保存：无工作记忆时保存在 `Message` 的专用字段，`to_dict()` 用于协议回传，普通 `model_dump()`、repr 和字符串展示不包含它；页面每轮新建 Agent 时，从 `WorkingMemory` 的用户/会话范围缓存恢复。中间工具轨迹不跨轮重放；失败轮次不提交为新的历史问答。

工作记忆的协议缓存与普通正文和 metadata 分开，不参与记忆搜索、页面记忆展示或自动长期提取。它随 TTL、容量淘汰、删除和清空清理；手工修改对应消息正文或 metadata 会使缓存失效。预算同时计算正文与协议字符，历史淘汰保留完整问答对。清空近期对话会一并清理协议上下文。修复前已存在的旧会话无法恢复此前丢弃的字段，验收时请新建或清空会话。

回归测试见 `tests/unit/test_reasoning_protocol.py`（历史文件，已移除），真实思考模式验收见 `data/deepseek_reasoning_verification.json`（本地文件，不随仓库发布）。

绑定 `MemoryManager` 后，用户、会话和 memory 工具必须一致。只注入 `WorkingMemory` 时，每次执行须明确提供 `user_id`、`session_id`。执行前自动召回；实际记忆修改后重新读取参考快照，包括工具结果被截断的情况。仅完成的问答写入工作记忆并按配置整理候选。

应用读取 `result.recall`、`result.consolidation`、`result.context_chars`。`last_memory_recall` 等属性供单会话诊断；`current_history` 和 `current_observations` 返回副本。`clear_memory_session()` 清空绑定会话的工作记忆及运行缓存，保留持久记忆和审计。
`get_history()` 返回 Agent 本地历史副本。未配置任何记忆服务时，本地历史用于下一轮上下文。配置记忆服务后，以当前用户及会话的 WorkingMemory（如有）和长期召回为来源；仅绑定长期记忆时，不注入本地历史。`clear_history()` 与 `clear_memory_session()` 均清空近期对话和运行缓存；仅注入 WorkingMemory 而未绑定 manager 时，需自行指定身份调用 WorkingMemory.clear_session()。
更多存储和召回配置见 [memory/README.md](../memory/README.md)。

## 迁移

- 导入改为 `from agents import Agent, AgentConfig`；旧文件已删除，不提供兼容别名。
- 使用 `AgentConfig` 管理执行预算，使用 `LLMConfig` 管理模型配置。
- `max_steps`、`max_tool_iterations` 改为 `config=AgentConfig(max_steps=..., max_tool_calls=...)`。
- 删除旧 SimpleAgent/ReActAgent 类和 simple.py/react.py/react_parser.py，不提供兼容别名；工具调用只使用原生 `LLMResponse.tool_calls`。
- 删除 `custom_prompt`。使用 `system_prompt` 设置助手行为，直接传入用户问题。
- 工具统一通过 `ToolRegistry.register_tool()` 或 `register_callable()` 注册，不再通过 Agent 添加/删除工具。
- 应用使用 `execute()` 并处理状态；预算不足不会返回伪装成成功的兜底回答。
- 页面服务、交互脚本、相关测试和记忆说明已经迁移到新接口。

## 阅读与验证

按顺序阅读 `__init__.py` → `config.py` / `message.py` / `types.py` / `errors.py` → `base.py` → `tools/runtime.py`，最后查看 `application/agent_service.py` 的资源管理与提交收据。

在项目根目录运行：

```bash
python -X utf8 -m scripts.verify_agent --offline
```

该入口使用临时 SQLite、临时报告和确定性模型响应，验证报告交付、审核、回合恢复与普通对话兼容。`--live` 会运行真实模型及工具验收链路。原 `tests/` 目录已移除；各入口范围见 [根目录 README](../README.md#离线验证)。
新增直接依赖 `jsonschema>=4.23,<5`，已列入 `requirements.txt`。

`Message` 与 `MessageRole` 从 `agents` 导入，用于 Agent 本地问答历史；原有内容、角色、时间与元数据行为保持一致。

## 文档问答工具

TXT/Markdown 的导入、分块、本地全文检索和带来源引用的 `rag_search` 工具已实现。通过 ToolRegistry 注册 RAGTool，可与 memory 工具一起使用；页面在“启用文档问答”后自动注册。用法和检索限制见 [rag/README.md](../rag/README.md)。

## 工具结果检查点

`execute()` / `run()` 可传入 `on_tool_result(receipt)`。它直接接收完整 `ToolExecution` 的副本，在工具已经返回、页面 `tool_completed` 通知之前同步执行。检查点异常会中止后续步骤，返回失败结果并保留实际工具收据；它不属于可以忽略的页面通知。工具副作用不会因检查点失败而自动回滚。

`on_event` 继续只携带运行元数据；归档检查点不会把工具正文塞进进度事件。检查点必须是同步 callable，不能返回 awaitable 或异步生成器。应用通过 `application/conversation.py` 的 `TurnJournal.capture_tool` 接入持久化；不传检查点时，直接 Agent 调用保持原有行为。
