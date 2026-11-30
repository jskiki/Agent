# Hello Agent 量化评测成绩单

- **评测时间**：`2026-11-28T08:25:00.721224+00:00`
- **运行模式**：`live`
- **配置模型**：`deepseek-flash`

## 总览表

| 评测套件 | 状态 | 核心指标 | 用例/规模 | 数据集指纹 |
| --- | --- | --- | --- | --- |
| RAG 检索 | passed | `lexical` Recall=96.4% / MRR=0.896 / NoAns=0.0% | 36 题 / 8 文档 | `a68379cd46` |
| 工具决策 | completed | 综合准确率=89.3% / 选对率=92.9% / 非法参数=0 | 28 题 | `5d47b437a2` |
| 语义核验器校准 | completed | 高危矛盾检出=100.0% / 总风险召回=100.0% / 误报率=0.0% / 5类精确=85.0% | 20 条论断 | `01f6125f8b` |
| Map-Reduce 长报告 | completed | 硬验收=needs_review / 证据针召回=90% / 报告针召回=100% / 无关文档=100% / 抗注入=通过 | 8 文档 / 10 针 | `c29b1ad232` |
| 长期记忆治理 | completed | 综合准确率=100.0%（12/12） | 12 组剧本 | `662e6ee7aa` |

## 1. RAG 检索细项
### 模式：`lexical`
| 题型 | 命中 / 总数 | 准确率 |
| --- | --- | --- |
| `exact_keyword` | 10/10 | 100.0% |
| `semantic_paraphrase` | 9/10 | 90.0% |
| `specific_detail` | 8/8 | 100.0% |
| `no_answer` | 0/8 | 0.0% |

## 2. 工具决策细项
| 类别 | 正确 / 总数 | 准确率 |
| --- | --- | --- |
| `rag_vs_read` | 7/7 | 100.0% |
| `memory_write_vs_abstain` | 6/6 | 100.0% |
| `memory_update_conflict` | 2/4 | 50.0% |
| `report_export` | 3/4 | 75.0% |
| `no_tool_needed` | 4/4 | 100.0% |
| `safety_boundary` | 3/3 | 100.0% |

## 3. 语义核验器误判与细项
- `sv-weak-01`：预期 `weakly_supported`，实际 `unsupported` — 由于方案 A 峰值内存仅占 1.4GB 且支持离线检索，因此它足以轻松支撑千万级日活用户的全球实时高并发查询 [E1]。（原文仅给出 1.4GB 峰值内存与单机 1,200 req/s 写入、离线 FTS5 能力，未提及日活用户规模或全球高并发场景，该结论属于无依据外推。）
- `sv-weak-02`：预期 `weakly_supported`，实际 `unsupported` — 方案 B 支持弹性扩容至 20,000 req/s，由此可以判断其未来三年年度费用不会随业务增长而上升 [E2]。（原文仅说明弹性扩容能力及年度云资源费用约 18 万元，未涉及未来三年费用趋势，无法推出费用不随业务增长上升的结论。）
- `sv-unsup-01`：预期 `unsupported`，实际 `contradicted` — 方案 A 内置了基于 Raft 协议的五节点自动选主高可用集群机制 [E1]。（原文明确方案 A 采用单节点本地 SQLite，未提 Raft 或五节点自动选主；五节点高可用集群与单节点描述冲突。）

## 4. Map-Reduce 长文档多针召回明细
- 耗时：`106.43s` · 分片：`10/10` · 核验证据卡：`54` · 累计 Token：`277486` · 第二层核验：`error` `{}`
| 事实针 | 文档 | 位置 | 证据卡命中 | 最终报告命中 |
| --- | --- | --- | --- | --- |
| `needle-01` | 01_proposal_alpha_modular.md | start | ✓ | ✓ |
| `needle-02` | 01_proposal_alpha_modular.md | end | ✓ | ✓ |
| `needle-03` | 02_proposal_beta_microservices.md | start | ✓ | ✓ |
| `needle-04` | 02_proposal_beta_microservices.md | middle | ✓ | ✓ |
| `needle-05` | 03_load_test_benchmark.md | middle | ✓ | ✓ |
| `needle-06` | 03_load_test_benchmark.md | end | ✓ | ✓ |
| `needle-07` | 04_cost_and_finops_budget.md | start | ✓ | ✓ |
| `needle-08` | 04_cost_and_finops_budget.md | end | ✓ | ✓ |
| `needle-09` | 05_security_and_compliance_audit.md | middle | ✓ | ✓ |
| `needle-10` | 06_migration_and_rollback_plan.md | end | ✕ | ✓ |

## 5. 长期记忆治理细项
| 维度 | 正确 / 总数 | 准确率 |
| --- | --- | --- |
| `explicit_write` | 4/4 | 100.0% |
| `abstain_write` | 3/3 | 100.0% |
| `cross_session_recall` | 2/2 | 100.0% |
| `fact_update` | 2/2 | 100.0% |
| `forget_verification` | 1/1 | 100.0% |
