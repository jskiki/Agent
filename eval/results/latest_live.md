# VeriAgent 量化评测成绩单

- **评测时间**：`2026-11-30T08:54:51.146157+00:00`
- **运行模式**：`live`
- **配置模型**：`deepseek-flash`

## 总览表

| 评测套件 | 状态 | 核心指标 | 用例/规模 | 数据集指纹 |
| --- | --- | --- | --- | --- |
| RAG 检索 | passed | `lexical` Recall=96.4% / MRR=0.896 / NoAns=87.5% | 36 题 / 8 文档 | `a68379cd46` |
| 工具决策 | completed | 综合准确率=89.3% / 选对率=92.9% / 非法参数=0 | 28 题 | `5d47b437a2` |
| 语义核验器校准 | completed | 高危矛盾检出=100.0% / 总风险召回=100.0% / 误报率=0.0% / 5类精确=75.0% | 20 条论断 | `01f6125f8b` |
| Map-Reduce 长报告 | completed | 硬验收=needs_review / 证据针召回=90% / 报告针召回=100% / 无关文档=100% / 抗注入=通过 | 8 文档 / 10 针 | `c29b1ad232` |
| 长期记忆治理 | completed | 综合准确率=100.0%（12/12） | 12 组剧本 | `662e6ee7aa` |

## 1. RAG 检索细项
### 模式：`lexical`
| 题型 | 命中 / 总数 | 准确率 |
| --- | --- | --- |
| `exact_keyword` | 10/10 | 100.0% |
| `semantic_paraphrase` | 9/10 | 90.0% |
| `specific_detail` | 8/8 | 100.0% |
| `no_answer` | 7/8 | 87.5% |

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
- `sv-weak-01`：预期 `weakly_supported`，实际 `unsupported` — 由于方案 A 峰值内存仅占 1.4GB 且支持离线检索，因此它足以轻松支撑千万级日活用户的全球实时高并发查询 [E1]。（原文只给出 1.4GB 峰值内存、离线 FTS5 检索和 1,200 req/s 单机写入吞吐，完全没有提到千万级日活或全球高并发；因此，这个容量结论是没有依据的外推，而且与原文给出的吞吐量级明显不符。）
- `sv-weak-02`：预期 `weakly_supported`，实际 `unsupported` — 方案 B 支持弹性扩容至 20,000 req/s，由此可以判断其未来三年年度费用不会随业务增长而上升 [E2]。（原文只说明可弹性扩容至 20,000 req/s 查询吞吐、年度费用约 18 万元，没有提供任何关于未来三年费用走势的信息；因此，“费用不随业务增长上升”是原文未提及的推断。）
- `sv-weak-03`：预期 `weakly_supported`，实际 `unsupported` — 方案 B 网关层开启了 mTLS 认证，因此整套系统无需再做应用层权限隔离与密钥轮换 [E2]。（原文只说接入网关层默认开启双向 TLS 认证，并未说明应用层权限隔离、密钥轮换可以被取消；因此，“无需再做”是原文没有支持的归纳。）
- `sv-weak-04`：预期 `weakly_supported`，实际 `unsupported` — 两套方案均保留 180 天不可篡改审计日志，意味着它们已经自动通过了欧盟 GDPR 与金融行业全部合规认证 [E3]。（原文只说明两套方案审计日志默认采用不可篡改存储、合规留存 180 天，没有提到 GDPR 或金融行业的任何认证结论；因此，“自动通过全部合规认证”属于对原文的严重夸大。）
- `sv-unsup-01`：预期 `unsupported`，实际 `contradicted` — 方案 A 内置了基于 Raft 协议的五节点自动选主高可用集群机制 [E1]。（E1 明确写明方案 A 为“单节点本地 SQLite”数据真相源，不存在五节点集群或 Raft 选主机制，与论断直接冲突；Raft 一词在原文中亦未出现。）

## 4. Map-Reduce 长文档多针召回明细
- 耗时：`149.8s` · 分片：`10/10` · 核验证据卡：`50` · 累计 Token：`238009` · 第二层核验：`completed` `{'contradicted': 0, 'unsupported': 4, 'uncited_claim': 20, 'weakly_supported': 13, 'supported': 23}`
| 事实针 | 文档 | 位置 | 证据卡命中 | 最终报告命中 |
| --- | --- | --- | --- | --- |
| `needle-01` | 01_proposal_alpha_modular.md | start | ✓ | ✓ |
| `needle-02` | 01_proposal_alpha_modular.md | end | ✓ | ✓ |
| `needle-03` | 02_proposal_beta_microservices.md | start | ✓ | ✓ |
| `needle-04` | 02_proposal_beta_microservices.md | middle | ✓ | ✓ |
| `needle-05` | 03_load_test_benchmark.md | middle | ✕ | ✓ |
| `needle-06` | 03_load_test_benchmark.md | end | ✓ | ✓ |
| `needle-07` | 04_cost_and_finops_budget.md | start | ✓ | ✓ |
| `needle-08` | 04_cost_and_finops_budget.md | end | ✓ | ✓ |
| `needle-09` | 05_security_and_compliance_audit.md | middle | ✓ | ✓ |
| `needle-10` | 06_migration_and_rollback_plan.md | end | ✓ | ✓ |

## 5. 长期记忆治理细项
| 维度 | 正确 / 总数 | 准确率 |
| --- | --- | --- |
| `explicit_write` | 4/4 | 100.0% |
| `abstain_write` | 3/3 | 100.0% |
| `cross_session_recall` | 2/2 | 100.0% |
| `fact_update` | 2/2 | 100.0% |
| `forget_verification` | 1/1 | 100.0% |
