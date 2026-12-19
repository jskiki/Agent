# VeriAgent v2 方案

> 制定日期：2026-12-19。v2 用 LangGraph 重写 VeriAgent，收窄范围，并接入 [VeriRL](../../VeriRL) 训练的小模型承担文档阅读。

## 0. 目标与主线

**一句话定位**：上传资料 → 提出研究问题 → 并行阅读 → 产出经逐字核验的证据卡 → 生成带引用的报告 → 人工审批。所有引用都能精确定位到原文的字符范围。

**v1 基线**（来自 [eval/results/full_live_after.md](../eval/results/full_live_after.md)，v2 要和这些数字比）：

- 长报告：8 份文档、10 个事实针，证据卡召回 90%，报告召回 100%，抗注入通过，**耗时 106 秒，消耗 27.7 万 token**
- 工具决策准确率 89.3%，RAG Recall 96.4%（无答案题 0/8）

**v2 要证明的三件事**：

1. 功能对齐 v1，代码明显变少
2. 有工程化的生产形态
3. 自己训练的小模型接手阅读环节后，成本大幅下降、质量持平或更好

---

## 1. v1 模块 → v2 映射

| v1 模块（行数） | v2 做法 |
|---|---|
| `agents/base.py` Agent 循环 + RunState（604） | 主对话用 LangGraph 的 ReAct 图（`create_agent` 或自己写 StateGraph） |
| `agents/budget.py` + `adaptive.py` 自适应预算（348） | **保留，作为亮点**：预算放进 graph state，用条件边决定继续、换策略还是收尾；`recursion_limit` 当作硬上限 |
| `application/report_pipeline.py` Map-Reduce（763） | 报告子图：`Send` 扇出阅读节点，reducer 合并证据卡 |
| `application/research.py` 子 Agent 委派（282） | 研究 subgraph，主图通过工具调用 |
| `application/conversation.py` TurnJournal + 断点续跑 | Checkpointer（开发用 SQLite，部署用 Postgres） |
| `api/run_broker.py` SSE 续流 + 取消（160） | `stream_mode=["updates","custom","messages"]`，进度用 `get_stream_writer`；续流先保留一个精简版 broker |
| 报告人工审核 `review_report_task` | `interrupt()` 暂停，审批后用 `Command(resume=...)` 继续 |
| `llms/` 自研客户端（830） | `init_chat_model`，按角色配置模型（reader / synth / verifier），小模型走 vLLM 的 OpenAI 兼容接口 |
| `memory/`（2601，21 个文件） | 大幅简化：LangGraph `Store` 存事实和偏好，**砍掉候选审核、事实历史和图索引** |
| `rag/`（1199） | 保留 SQLite FTS5 词法检索，可选加一路向量检索（混合检索）；删掉 Qdrant/Neo4j 依赖 |
| `application/semantic_verifier.py`（451） | 保留，作为报告图里的一个节点 |
| `application/report_task.py` 契约与硬核验（631） | **核心资产，基本原样迁移**：EvidenceCard、逐字核验、引用和阅读范围检查 |
| `scripts/verify_*.py`（4123） | 改成 pytest + `GenericFakeChatModel` 跑确定性测试；`run_eval.py` 保留，并接入 Langfuse 数据集 |

### 删除或冻结（硬约束，防止 v2 再次膨胀）

Shell 执行、Neo4j、Qdrant、记忆候选审核、记忆事实历史、索引同步任务、原生 JS 工作台的大部分功能（只保留对话、报告、审批三个页面）。

---

## 2. 关键设计决策

### ① 阅读器从"工具循环"改成"单次结构化输出"（最重要的一处改动）

v1 的 `_run_reader_shard` 让阅读子 Agent 自己调用 `DocumentReadTool`、`EvidenceEmitTool`、`MarkIrrelevantTool`，再用 ledger 检查是否把分片读完。而 VeriRL 的形式是**把分片全文放进 prompt，一次输出 `{"cards": [...], "irrelevant": bool}`**。

v2 统一成 VeriRL 的形式：

- 分片全文直接给模型，"是否读完"由代码保证，不再依赖模型
- 每片少了多轮工具调用，token 和延迟都会明显下降
- **API 模型和自己训练的小模型可以无缝互换**，这是接入 VeriRL 的前提
- 输出校验（逐字匹配、section 合法、去重）全部在代码里做，不合格的卡直接丢弃并记录

### ② 抽一个共享包

把 `textmatch`、证据卡 schema、阅读 prompt 和奖励函数抽成一个小包（暂名 `verikit`），VeriAgent v2 和 VeriRL 都依赖它。这样**训练时的 prompt 和线上推理时的 prompt 保证完全一致**。

### ③ 断点续跑交给 checkpointer

`Send` 并行出去的分片任务里，已经完成的会作为 pending writes 存进 checkpoint，恢复时只重跑失败的那几片。v1 里自己实现的"复用已完成分片"不用再写。正式迁移前先用最小 demo 验证这一行为。

---

## 3. 图结构

### 报告图

```
plan_shards ──Send×N──▶ read_shard ──▶ verify_cards ──▶ route_reduce
                                                         ├─ direct_reduce
                                                         └─ section_writers (Send×章节) ─▶ merge
                                                                    ▼
                                           hard_verify ─▶ semantic_audit ─▶ interrupt(人工审批) ─▶ finalize
```

State 示意：

```python
class ReportState(TypedDict):
    task: ReportTask
    shards: list[ReadShard]
    cards: Annotated[list[EvidenceCard], operator.add]
    shard_results: Annotated[list[ShardResult], operator.add]
    report_body: str | None
    verification: VerificationResult | None
    review: Literal["pending", "approved", "rejected"]
```

### 对话图

ReAct 主循环，工具有：`search_docs`、`read_doc`、`web_search`、`remember`、`delegate_research`（调用研究子图，每批最多 2 个并行、最多 2 批）。自适应预算通过 state + 条件边实现。

---

## 4. 目录结构

```
veriagent/
  core/        # 契约、逐字核验、引用检查（来自 report_task.py，依赖 verikit）
  graphs/      # report.py、chat.py、research.py
  nodes/       # reader、reducer、verifier、budget
  retrieval/   # FTS5 + 可选向量检索
  models.py    # 按角色路由模型
  api/         # FastAPI + SSE
  eval/        # 沿用 v1 的五套评测数据
tests/
deploy/        # docker-compose：app + postgres + langfuse + (可选) vllm
```

仓库策略：在原仓库给 v1 打 tag，然后在新分支上重写，保留 git 历史。

---

## 5. VeriRL 接入与实验设计

| 阅读器 | 引用有效率 | 召回 | 注入跟随 | 端到端事实针召回 | token/成本 | 延迟 |
|---|---|---|---|---|---|---|
| v1 工具循环（DeepSeek） | | | | 90% | 27.7 万 | 106 秒 |
| v2 单次输出（DeepSeek） | | | | | | |
| Qwen3-4B 零样本 | | | | | | |
| + SFT（DeepSeek 当 teacher） | | | | | | |
| + SFT + GRPO | | | | | | |

注意事项：

- DeepSeek 在 VeriRL 合成测试集上已经 0.988，接近饱和。真正能拉开差距的是 **OOD 真实文档**（引用有效率只有 82%，模型会改写原文）以及更难的 L3/L4 级别，实验结论要落在这些数据上
- OOD 目前只有 8 份文档、10 个事实，样本太少。从 v1 的 `eval/long_report` 和 `eval/rag/docs` 中再标注一批，扩到 50 个以上的事实

---

## 6. 里程碑（与 EvoCode 并行、业余时间推进估算）

| 阶段 | 内容 | 完成标准 |
|---|---|---|
| **M0**（2–3 天） | 冻结 v1：打 tag，重跑一次全量评测，记录基线；VeriRL 首次提交 | 基线表齐全 |
| **M1**（1.5 周） | 抽出 `verikit`；搭报告图（API 阅读器），迁移硬核验 | `long_report` 评测达到 v1 水平，token 明显下降 |
| **M2**（1 周） | 对话图 + 研究子图 + 自适应预算 + 简化版记忆 | 工具决策、记忆评测不低于 v1 |
| **M3**（1 周） | FastAPI + SSE + interrupt 审批 + Postgres + Langfuse + Docker | `docker compose up` 一键跑通，trace 可查 |
| **M4**（与 M2/M3 并行，看 GPU） | VeriRL：小模型零样本 → SFT → GRPO | VeriRL OOD 上有明确提升 |
| **M5**（1 周） | 小模型接入 v2，跑第 5 节的对比实验 | 实验表填满 |
| **M6**（3–4 天） | 重写 README（问题 → 架构图 → 结果表 → 快速开始），录 Demo，写简历条目 | 30 秒内能看懂亮点 |

---

## 7. 风险

- **时间**：EvoCode 是投稿主线，优先级更高。M1–M3 不依赖 GPU，可以穿插着做
- **GPU 预算**：4090 和 EvoCode 共用，按 2 元/小时计费。4B 模型的 GRPO 要先估算好 rollout 数量再租卡
- **范围膨胀**：第 1 节的删除清单是硬约束。新功能只要不服务于"可验证研究"这条主线，就不做
- **框架学习成本**：先用 LangGraph 写一个最小的 Send + interrupt + checkpointer demo，确认三者组合的行为（尤其是并行分片部分失败后的恢复）符合预期，再正式迁移

---

## 简历条目草稿（数字待实测后填写）

> **VeriAgent：引用可验证的研究 Agent** | LangGraph, vLLM, GRPO
> - 基于 LangGraph 设计 Map-Reduce 并行取证 + 双层核验流水线，所有引用逐字可溯源
> - 用 RLVR 训练 Qwen3-4B 替代 API 模型承担文档阅读，引用有效率 X%，成本降低 Y%
> - 由自研运行时迁移到 LangGraph，代码量减少 Z%，同时获得断点恢复、人工审批和流式输出能力
