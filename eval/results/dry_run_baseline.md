# Hello Agent 量化评测成绩单

- **评测时间**：`2026-11-28T07:30:40.167353+00:00`
- **运行模式**：`dry_run`
- **配置模型**：`offline / dry-run`

## 总览表

| 评测套件 | 状态 | 核心指标 | 用例/规模 | 数据集指纹 |
| --- | --- | --- | --- | --- |
| RAG 检索 | passed | `lexical` Recall=96.4% / MRR=0.896 / NoAns=0.0% | 36 题 / 8 文档 | `a68379cd46` |
| 工具决策 | validated | Schema 离线校验通过 | 28 题 | `50c58999a3` |
| 语义核验器校准 | validated | 离线抽取 20/20 命中（缺引用规则=100%） | 20 条论断 | `01f6125f8b` |
| Map-Reduce 长报告 | validated | 自动切 map_reduce（10 分片 / 24784 字） | 8 文档 / 10 针 | `c29b1ad232` |
| 长期记忆治理 | validated | 12 组剧本离线校验通过 | 12 组剧本 | `662e6ee7aa` |

## 1. RAG 检索细项
### 模式：`lexical`
| 题型 | 命中 / 总数 | 准确率 |
| --- | --- | --- |
| `exact_keyword` | 10/10 | 100.0% |
| `semantic_paraphrase` | 9/10 | 90.0% |
| `specific_detail` | 8/8 | 100.0% |
| `no_answer` | 0/8 | 0.0% |
