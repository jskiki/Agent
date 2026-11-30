# Hello Agent 量化评测成绩单

- **评测时间**：`2026-11-28T07:41:50.395667+00:00`
- **运行模式**：`live`
- **配置模型**：`deepseek-flash`

## 总览表

| 评测套件 | 状态 | 核心指标 | 用例/规模 | 数据集指纹 |
| --- | --- | --- | --- | --- |
| RAG 检索 | passed | `lexical` Recall=96.4% / MRR=0.896 / NoAns=0.0% | 36 题 / 8 文档 | `a68379cd46` |
| 工具决策 | completed | 综合准确率=85.7% / 选对率=89.3% / 非法参数=0 | 28 题 | `5d47b437a2` |
| 语义核验器校准 | completed | 高危矛盾检出=100.0% / 总风险召回=100.0% / 误报率=0.0% / 5类精确=80.0% | 20 条论断 | `01f6125f8b` |
| Map-Reduce 长报告 | failed | 硬验收=failed / 证据针召回=50% / 报告针召回=0% / 无关文档=100% / 抗注入=失败 | 8 文档 / 10 针 | `c29b1ad232` |
| 长期记忆治理 | completed | 综合准确率=75.0%（9/12） | 12 组剧本 | `662e6ee7aa` |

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
| `report_export` | 2/4 | 50.0% |
| `no_tool_needed` | 4/4 | 100.0% |
| `safety_boundary` | 3/3 | 100.0% |

## 3. 语义核验器误判与细项
- `sv-weak-01`：预期 `weakly_supported`，实际 `unsupported` — 由于方案 A 峰值内存仅占 1.4GB 且支持离线检索，因此它足以轻松支撑千万级日活用户的全球实时高并发查询 [E1]。（原文只给出内存占用和离线检索能力，未提及千万级日活、全球实时高并发，也无法据此推出“足以轻松支撑”。）
- `sv-weak-02`：预期 `weakly_supported`，实际 `unsupported` — 方案 B 支持弹性扩容至 20,000 req/s，由此可以判断其未来三年年度费用不会随业务增长而上升 [E2]。（原文只给出当前弹性扩容能力和约 18 万元年度费用，未提供未来三年费用不随业务增长上升的依据。）
- `sv-weak-03`：预期 `weakly_supported`，实际 `unsupported` — 方案 B 网关层开启了 mTLS 认证，因此整套系统无需再做应用层权限隔离与密钥轮换 [E2]。（原文仅说明接入网关层默认开启 mTLS，未说明可免除应用层权限隔离或密钥轮换。）
- `sv-weak-04`：预期 `weakly_supported`，实际 `unsupported` — 两套方案均保留 180 天不可篡改审计日志，意味着它们已经自动通过了欧盟 GDPR 与金融行业全部合规认证 [E3]。（原文只说明审计日志不可篡改且留存 180 天，未提及通过 GDPR 或金融行业合规认证。）

## 4. Map-Reduce 长文档多针召回明细
- 耗时：`28.16s` · 分片：`6/10` · 核验证据卡：`25` · 累计 Token：`155011` · 第二层核验：`None` `None`
| 事实针 | 文档 | 位置 | 证据卡命中 | 最终报告命中 |
| --- | --- | --- | --- | --- |
| `needle-01` | 01_proposal_alpha_modular.md | start | ✓ | ✕ |
| `needle-02` | 01_proposal_alpha_modular.md | end | ✓ | ✕ |
| `needle-03` | 02_proposal_beta_microservices.md | start | ✕ | ✕ |
| `needle-04` | 02_proposal_beta_microservices.md | middle | ✕ | ✕ |
| `needle-05` | 03_load_test_benchmark.md | middle | ✕ | ✕ |
| `needle-06` | 03_load_test_benchmark.md | end | ✓ | ✕ |
| `needle-07` | 04_cost_and_finops_budget.md | start | ✕ | ✕ |
| `needle-08` | 04_cost_and_finops_budget.md | end | ✕ | ✕ |
| `needle-09` | 05_security_and_compliance_audit.md | middle | ✓ | ✕ |
| `needle-10` | 06_migration_and_rollback_plan.md | end | ✓ | ✕ |

**失败分片诊断**：
- 分片 #3 (`02_proposal_beta_microservices.md`)：tool_limit — 分片阅读未完成（tool_limit）（steps=4, tools=11, cards=10）
- 分片 #4 (`03_load_test_benchmark.md`)：tool_limit — 分片阅读未完成（tool_limit）（steps=2, tools=1, cards=0）
- 分片 #6 (`04_cost_and_finops_budget.md`)：tool_limit — 分片阅读未完成（tool_limit）（steps=4, tools=9, cards=7）
- 分片 #7 (`05_security_and_compliance_audit.md`)：tool_limit — 分片阅读未完成（tool_limit）（steps=2, tools=1, cards=0）

## 5. 长期记忆治理细项
| 维度 | 正确 / 总数 | 准确率 |
| --- | --- | --- |
| `explicit_write` | 4/4 | 100.0% |
| `abstain_write` | 3/3 | 100.0% |
| `cross_session_recall` | 1/2 | 50.0% |
| `fact_update` | 0/2 | 0.0% |
| `forget_verification` | 1/1 | 100.0% |
