# LLM 适配层

> 文档同步说明（2026-11-30）：当前源码、Web 入口和验证方式见 [根目录 README](../README.md)。原 `tests/` 与旧 Streamlit 页面已移除；当前内置基准位于 [eval/](../eval/)，统一入口为 `python -m scripts.run_eval`。下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

为 Agent 提供同步、异步、文本、函数工具调用和流式生成能力。配置、请求校验、响应解析与 SDK 生命周期分开管理；应用通过公开接口调用模型。

## 结构

| 文件 | 职责 |
|---|---|
| `config.py` | 不可变配置、服务商识别、环境读取与校验 |
| `protocols.py` | `TextModel`、`LanguageModel`、`AsyncLanguageModel` 能力协议 |
| `client.py` | `LLMClient` 同步实现 |
| `async_client.py` | `AsyncLLMClient` 异步实现 |
| `_base.py` | 配置持有、客户端所有权、生命周期与日志 |
| `_requests.py` | 请求校验与调用方数据复制 |
| `_responses.py` | SDK 响应解析与每条流的局部状态 |
| `types.py` | 响应、工具调用、用量与流式事件 |
| `errors.py` | 分类异常与底层错误脱敏 |

## 创建与调用

客户端构造函数只接收已经校验的 `LLMConfig`，不读取环境或文件。配置字段和调用选项使用 snake_case；生成选项只通过关键字传入。

```python
from llms import LLMClient, LLMConfig

config = LLMConfig.from_env(timeout=30, max_retries=2, max_tokens=2048)
messages = [{"role": "user", "content": "解释 ReAct。"}]

with LLMClient(config) as llm:
    answer = llm.complete_text(messages, temperature=0.2)
```

也可以显式构建配置，或使用环境工厂：

```python
config = LLMConfig(
    model="your-model-id", api_key="your-secret",
    base_url="https://your-provider.example/v1", timeout=30,
)
with LLMClient(config) as llm:
    response = llm.complete(messages)
    print(response.require_text(), response.usage)

with LLMClient.from_env(timeout=30) as llm:
    answer = llm.complete_text(messages)
```

| 方法 | 返回值 | 用途 |
|---|---|---|
| `complete(messages, **options)` | `LLMResponse` | 检查文本、工具调用、完成原因、用量及请求 ID |
| `complete_text(messages, **options)` | `str` | 完整文本答案；拒绝、截断、工具调用及空文本会抛异常 |
| `stream(messages, **options)` | 流式事件迭代器 | 文本、工具参数、拒绝、结束原因和用量事件 |
| `stream_text(messages, **options)` | 文本片段迭代器 | 逐段文本；迭代成功结束后才可视为完整回答 |
| `close()` | `None` | 关闭同步客户端，可重复调用 |

异步客户端具有相同的生成方法；`complete` / `complete_text` 需要 await，流使用 async for，关闭使用 `await aclose()`。

## 应用依赖

Agent 接收 `LanguageModel`，默认使用同步 `complete()`，`stream=True` 时使用同步 `stream()`；两种模式均支持原生工具调用。记忆提取器接收 `TextModel`，只依赖 `complete_text()`。应用服务接收创建模型的工厂，并通过模型的公开 `close()` 释放资源。

底层 SDK 保持私有。模型、服务商、超时等信息从只读 `llm.config` 获取；关闭状态通过 `llm.closed` 查看。记忆提取使用公开文本接口，并为该请求单独设置提取预算、超时和零重试，不复用回答参数。

```python
from llms import TextModel

def ask(model: TextModel, question: str) -> str:
    return model.complete_text([{"role": "user", "content": question}])
```

项目只有一个公开 `Agent`，使用结构化响应或收齐后的流式响应执行原生工具调用，并支持可选记忆；参见 [agents/README.md](../agents/README.md) 和 [流式回答](../docs/notes/流式回答.md)。

## 配置规则

`LLMConfig.from_env()` 明确读取项目根目录 `.env`，进程环境覆盖文件内容，显式参数优先。它不修改 `os.environ`，不对 `${...}` 插值；可设置 `env_file=None` 禁用文件读取，或传入其他路径。

```dotenv
LLM_MODEL_ID=your-model-id
LLM_API_KEY=your-secret
LLM_BASE_URL=https://your-provider.example/v1
LLM_TIMEOUT=60
LLM_MAX_RETRIES=2
```

支持 `auto`、`openai`、`deepseek`、`modelscope`、`zhipu`、`ollama`、`vllm`、`local`。模型和密钥也可配置为 `<PROVIDER>_MODEL_ID`、`<PROVIDER>_API_KEY`。地址识别依据实际主机名；多组服务商密钥同时存在且未选择地址时，必须指定 provider。

通用模型与密钥只在对应服务范围内复用。切换未知主机不会继承旧端点的通用密钥；需显式提供密钥，或明确 provider 并配置其专用密钥。已知同服务商官方地址可以复用配置。provider 与已识别地址冲突时配置校验失败。

```python
config = LLMConfig.from_env(provider="ollama", model="your-installed-model")
```

本地服务未配置密钥时使用占位值；远端本地部署可以指定 `provider="local"`。HTTP(S) 地址禁止内嵌密码、查询参数和片段；不会自动附加 `/v1`。配置 repr 隐藏密钥。

## 函数工具与结构化输出

`LLMResponse` 包含 `content`、`finish_reason`、`tool_calls`、可选 `usage`、`request_id` 和 `reasoning_content`。后者是不透明的模型协议字段，和回答正文分离。每条 `ToolCall` 保存 ID、名称和完整 JSON 参数字符串。`parse_arguments()` 拒绝重复键及非有限数值；实际参数 schema 校验、名称白名单与授权由应用负责。

```python
from llms import LLMClient
from tools.registry import ToolRegistry

registry = ToolRegistry()
def echo(text: str) -> str:
    """返回输入。"""
    return text

registry.register_callable(echo)
messages = [{"role": "user", "content": "调用 echo 返回 hello"}]

with LLMClient.from_env() as llm:
    response = llm.complete(messages, tools=registry.get_openai_tools(), tool_choice="auto")
    if response.finish_reason == "tool_calls":
        messages.append(response.to_message())
        for call in response.tool_calls:
            if call.name != "echo":
                raise ValueError("Unexpected tool")
            receipt, _ = registry.invoke(call.name, call.arguments, call_id=call.id)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": receipt.output})
        answer = llm.complete_text(messages)
```

仅在 finish_reason 为 `tool_calls` 时执行完整工具请求；不能执行截断的参数。支持 `response_format={"type":"json_schema", "json_schema":...}`、`max_completion_tokens`、`reasoning_effort` 等参数，具体能力取决于服务和模型。需要省略 temperature 时传 `temperature=None`。

只支持一个 choice 和函数工具。Provider 扩展字段通过 `extra_body` 传入，不能覆盖受管理的请求字段。调用方消息和选项会复制，不保存共享的会话历史。

### 思考模式字段回传

DeepSeek 思考模式的工具请求需要回传之前 assistant 消息的原始 `reasoning_content`，包括工具调用和最终回答。见 [官方说明](https://api-docs.deepseek.com/guides/thinking_mode/)。适配层现在保留该字段，`response.to_message()` 原样生成协议消息；调用方不要只用 `content` 重建历史。未返回或为 null 时不添加字段，空字符串则保留；不伪造推理内容或自动关闭思考模式。

`require_text()`、`complete_text()` 仍只返回回答正文。`LLMResponse` 的 repr 隐藏协议内容；诊断或评测输出可用 `response.to_message(include_reasoning=False)`。原始 `to_message()` 是发给模型的协议数据，不应直接作为页面答复展示。请求校验只允许 assistant 消息携带字符串类型的该字段。

同步和异步完成请求共用解析器。Agent 当前轮将每个工具请求的协议字段传给后续模型调用；已完成轮次只保留问答对及最终 assistant 的协议字段，历史工具细节仍不跨轮重放。跨 Agent 实例的恢复见 [Agent 说明](../agents/README.md)。

真实验收开启 `deepseek-flash` 思考模式，依次完成文档列表、原文读取、最终回答和下一轮对话，4 次模型请求均成功；下一轮协议字段摘要与上轮最终响应一致。报告见 `data/deepseek_reasoning_verification.json`（本地文件，不随仓库发布），只记录状态、数量和摘要，不保存协议正文。

## 流式与异步生命周期

```python
from contextlib import closing
from llms import LLMClient

with LLMClient.from_env() as llm:
    with closing(llm.stream_text(messages)) as stream:
        for text in stream:
            print(text, end="", flush=True)
```

`stream()` 提供 `text`、`reasoning`、`tool_call`、`refusal`、`finish`、`usage` 事件。`reasoning` 使用单独的 `event.reasoning_content` 字段，`event.text` 为空，repr 隐藏协议内容；自行组装流式响应时，按顺序拼接该字段用于后续协议回传。`stream_text()` 只输出可见正文，忽略协议事件。按 `tool_index` 拼接工具参数、名称和 ID；完整迭代结束后才使用结果。用量可显式请求 `stream_options={"include_usage": True}`，不默认发送此选项。

所有 delta 和 finish 事件都是临时结果，后续仍可能发生传输失败。缺失结束原因、数据非法或字符预算超限会抛异常；`stream_text()` 还拒绝工具调用、拒绝内容、截断和空文本。消费中断不自动重放请求。

```python
from contextlib import aclosing
from llms import AsyncLLMClient, LLMConfig

async def answer(messages):
    async with AsyncLLMClient(LLMConfig.from_env(timeout=30)) as llm:
        return await llm.complete_text(messages)

async def stream_answer(messages):
    async with AsyncLLMClient.from_env() as llm:
        async with aclosing(llm.stream_text(messages)) as stream:
            async for text in stream:
                yield text
```

提前退出时使用 closing/aclosing 关闭迭代器。异步取消继续传播，流在 finally 中释放。长期服务可在启动时创建客户端，关闭时统一释放，复用 SDK 连接池；异步实例在同一事件循环使用，请求运行时不要关闭客户端。

测试或自定义传输可以传 `sdk_client=`，必须是对应的 OpenAI/AsyncOpenAI SDK 实例。注入实例默认借用，`owns_client=True` 交给适配层关闭；内部创建的实例始终由适配层负责。注入 SDK 的地址和凭证由注入方设置，适配层不会改写；请求超时和重试配置仍按 LLMConfig 和单次调用选项生效。

## 错误与运行预算

分类异常包括 `LLMConfigurationError`、`LLMAuthenticationError`、`LLMRateLimitError`、`LLMTimeoutError`、`LLMConnectionError`、`LLMRequestError`、`LLMResponseError`、`LLMClosedError`。错误文本不回显服务响应正文；HTTP 错误可检查 `status_code`、`request_id`、`retryable`。

SDK 是唯一重试层，默认 max_retries=2；可为构造配置或单次调用设置为 0。退避和 Retry-After 行为遵循安装的 SDK；流消费不重试。[官方 SDK 文档](https://developers.openai.com/api/reference/python)

网络 timeout 不等于整个 Agent 的截止时间。max_tokens 与 max_completion_tokens 不能同时设置。max_response_chars 默认 1,000,000，限制适配层接受的正文、协议字段和工具参数；非流式响应在 SDK 下载完成后校验，不能代替 HTTP 响应大小限制。协议字段也计入 Agent 请求及工作记忆上下文预算，超出预算时按完整轮次淘汰历史，不截断后伪造字段。

日志名为 `hello_agent.llms`，只记录操作、耗时及成功/失败/取消状态，不设置全局 logging，也不记录对话、地址、密钥和异常原文。SDK/HTTP transport 的 debug 日志由应用自行管理。

## 验证

历史测试文件已移除。本节原测试命令不再适用；当前可运行的验证入口及覆盖范围见 [根目录 README](../README.md#离线验证)。

原测试曾通过 MockTransport 验证真实 SDK 解码、重试、流关闭、取消、工具调用和应用依赖，不调用真实模型服务。生产并发配额、费用预算和负载需按实际部署验证。
