> 发布文档整理说明（2026-11-02）：当前源码和可运行入口见 [根目录 README](../../README.md)。原 `tests/` 与内置评测数据已移除；下文明确标注的历史测试、数据量和评测结果仅保留开发记录，不作为当前验收结论。

本轮主要完成了**统一工具选择规则、完善工具描述、建立选择评测**。没有新增业务工具。

**新增文件**

| 文件                                                         | 作用                                                        |
| ------------------------------------------------------------ | ----------------------------------------------------------- |
| [tools/policy.py](../../tools/policy.py)       | 统一任务分工、失败处理规则，并按已注册工具生成提示词        |
| [tools/evaluation.py](../../tools/evaluation.py) | 校验评测案例，检查模型选择的工具和参数；不执行工具          |
| [scripts/evaluate_tool_selection.py](../../scripts/evaluate_tool_selection.py) | 评测命令入口，支持离线校验、真实模型请求、输出 JSON         |
| `tests/fixtures/tool_selection/cases.json`（历史文件，已移除） | 19 个案例，覆盖工具分工、调用依赖、续读、错误恢复和范围限制 |
| `tests/fixtures/tool_selection/README.md`（历史文件，已移除） | 解释案例字段、评分边界和本次真实评测结果                    |
| `tests/unit/test_tool_selection.py`（历史文件，已移除） | 19 项离线测试，验证规则组合、评分逻辑及评测命令             |

**修改的文件**

| 文件                                                         | 本轮变化                                       |
| ------------------------------------------------------------ | ---------------------------------------------- |
| [application/agent_service.py](../../application/agent_service.py) | 工具注册完成后，统一调用 `build_tool_policy()` |
| [scripts/chat_with_memory.py](../../scripts/chat_with_memory.py) | CLI 使用同一套选择规则                         |
| [memory_tool.py](../../tools/memory_tool.py) | 明确事件、事实、偏好与文件操作的边界           |
| [rag_tool.py](../../tools/rag_tool.py) | 明确用于知识库主题检索，不搜索磁盘源码         |
| [document_tool.py](../../tools/document_tool.py) | 区分知识库原文与磁盘文件，补强版本参数说明     |
| [report_tool.py](../../tools/report_tool.py)   | 明确正式报告导出用途，减少重复选择规则         |
| [shell_tool.py](../../tools/shell_tool.py) | 明确项目文件、测试和指定命令的适用范围         |
| [rag/context.py](../../rag/context.py) | 补强已知版本传递、自动续读及未读完时的说明     |
| `tests/unit/test_shell_integration.py`（历史文件，已移除） | 验证服务与 CLI 都注入统一选择规则              |
| [tools/README.md](../../tools/README.md) | 增加规则说明、评测方法、阅读路线及兼容性记录   |

`app.py` 本轮没有修改，页面通过 `AgentService` 使用新规则。

建议按下面的顺序阅读：

1. **先看规则本身**
   从 [policy.py](../../tools/policy.py) 阅读 `TOOL_SELECTION_POLICY → _SELECTION → build_tool_policy()`，理解“共同原则、任务分工、按需组装”三层结构。
2. **看规则怎样进入实际对话**
   阅读服务的 [工具注册与提示词生成处](../../application/agent_service.py)，再看 CLI 对应位置。重点理解：应用决定可用工具，模型在这些工具中选择。
3. **看各工具的构造方法**
   依次读 `RAGTool → DocumentListTool / DocumentReadTool → ReportWriteTool → ShellTool → MemoryTool` 的 `__init__()`。本轮重点是描述如何表达使用边界，执行逻辑可以稍后再看。
4. **先看案例，再看评测实现**
   阅读 `cases.json` 中的 `report-after-command`、`read-continuation`、`scope-no-bypass`，理解可用工具、模拟历史和预期下一步之间的关系。
5. **跟随评测主线**
   从 [evaluate_tool_selection()](../../tools/evaluation.py) 开始，再读 `_score()`、`_matches_arguments()`、`validate_cases()`。重点确认：它只收集模型决策，不调用工具处理函数。
6. **最后看命令入口和测试**
   阅读评测脚本的 `evaluation_registry()`、`main()`，再看测试中的非法参数、不可用工具、重复调用和“不执行工具”断言。

主调用关系是：

```
应用注册工具
  → build_tool_policy()
  → 系统提示词 + 工具 Schema
  → 模型返回 tool_calls
  → 原有 ToolRuntime 校验并执行
```

全量单元测试 **461 项通过**；真实模型在关闭思考模式下通过 **18/19**。`data/tool_selection_evaluation_verified.json`（本地文件，不随仓库发布）保留了续读提前询问的失败案例。DeepSeek 思考模式历史字段的兼容问题仍需单独处理。



本次修复的核心是：**让 `reasoning_content` 随模型请求完整回传，并在下一轮对话中恢复，同时与普通回答和记忆内容分离。**

**修改的实现文件**

| 文件                                                         | 本次作用                                                     |
| ------------------------------------------------------------ | ------------------------------------------------------------ |
| [llms/types.py](../../llms/types.py) | 为响应增加协议字段；`to_message()` 支持回传或排除该字段；增加流式 `reasoning` 事件 |
| [llms/_responses.py](../../llms/_responses.py) | 从 SDK 响应和流式增量中解析字段，检查类型并计入响应预算      |
| [llms/_requests.py](../../llms/_requests.py) | 校验请求中的字段只能属于 assistant 消息，且必须是字符串      |
| [agents/message.py](../../agents/message.py) | 为无工作记忆的 Agent 保存最终回答的协议字段；普通序列化和展示隐藏它 |
| [agents/base.py](../../agents/base.py)         | 完成本轮工具循环回传、最终字段提交、下一轮恢复和预算计算     |
| [memory/types/working.py](../../memory/types/working.py) | 增加独立的会话协议缓存，按用户隔离，随过期、淘汰、删除和清空清理 |
| [memory/context.py](../../memory/context.py) | 重建历史问答时合并协议字段，并按完整轮次控制预算             |
| [tools/evaluation.py](../../tools/evaluation.py) | 评测报告排除协议正文，避免将它写入结果文件                   |

同步和异步客户端共用 `_responses.py`，因此这次没有分别修改两个客户端。

**新增文件**

| 文件                                                         | 作用                                                         |
| ------------------------------------------------------------ | ------------------------------------------------------------ |
| `tests/unit/test_reasoning_protocol.py`（历史文件，已移除） | 18 项测试，覆盖字段解析、连续工具调用、跨 Agent 恢复、预算、隔离、清理和流式行为 |
| `data/deepseek_reasoning_verification.json`（本地文件，不随仓库发布） | 真实模型验收记录，只保存状态、数量和摘要                     |

另外更新了 [LLM 说明](../../llms/README.md)、[Agent 说明](../../agents/README.md)、[记忆说明](../../memory/README.md)、[工具说明](../../tools/README.md)和`tests/fixtures/tool_selection/README.md`（历史文件，已移除）。

建议按下面的顺序阅读：

1. **先理解字段结构**
   看 `LLMResponse`、`LLMStreamEvent`，重点理解 `content` 与 `reasoning_content` 的区别，以及 `to_message()` 为什么默认保留协议字段。
2. **跟随一次响应解析**
   看 `decode_response()`，再看 `StreamState.events()`：字段从哪里取得，怎样校验，怎样计算大小。
3. **进入本轮工具循环**
   看 [Agent._execute()](../../agents/base.py)：模型返回工具调用后，如何通过 `response.to_message()` 将原始协议消息交给下一次请求。
4. **看请求出口**
   看 `validate_messages()`，确认字段在发送前受到什么检查。
5. **理解跨轮保存与恢复**
   按这个顺序读：
   `Agent._commit_turn()` → `WorkingMemory.add_turn()` → `conversation_reasoning()` → `build_working_context()` → `Agent._memory_messages()`。
   重点理解为什么页面新建 Agent 后仍能恢复字段，以及为什么缓存不放进普通记忆 metadata。
6. **最后看清理和测试**
   阅读工作记忆的 `_cleanup()`、`_trim()`、`update()`、`delete()`、`clear_session()`。随后重点看以下测试：
   - 连续两次工具调用是否保留两份协议字段。
   - 新建 Agent 后能否恢复上轮最终字段。
   - 超预算时是否阻止执行或淘汰完整历史。
   - 普通记忆和评测报告是否排除了协议正文。

两条主线可以这样串起来：

```
本轮：
SDK 响应 → 解析 → LLMResponse → 原生消息 → 下一次模型请求

跨轮：
最终响应 → 提交问答与协议缓存 → 重建历史 → 下一轮模型请求
```

验证结果：**全量 479 项测试通过**；真实思考模式完成了两次工具调用和下一轮对话，共 4 次模型请求。旧会话中此前已丢失的字段无法补回，验收时建议新建会话。
