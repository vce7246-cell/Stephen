# Research Instructions

## 开始前检查

- 把主题改写为可以被证据回答的问题。
- 明确时间、地域、对象、比较维度和排除范围。
- 识别哪些结论必须是最新信息，哪些可使用稳定背景资料。

## 研究步骤

1. 拆出少量互不重复的子问题。
2. 先查官方文档、原始数据、论文或当事方材料，再用可靠二手来源补充背景和争议。
3. 记录每个来源支持的具体主张，而不是只收集链接。
4. 对高影响结论进行交叉验证；若只有单一来源，明确标记。
5. 来源冲突时比较发布日期、数据口径、利益关系和证据链，不强行消除差异。
6. 当新增来源不再改变主要结论，或达到约定范围时停止搜索。

## 来源评估

对关键来源至少考虑：

- `Authority`：是否是一手、官方或领域可信来源。
- `Relevance`：是否直接回答当前问题。
- `Recency`：时效是否满足问题要求。
- `Independence`：是否只是转述同一个原始来源。
- `Limitations`：样本、方法、商业利益或缺失信息。

## 输出格式

```markdown
# Research Report

## Question and Scope
## Executive Findings
## Evidence by Sub-question
## Source Assessment
## Conflicts and Uncertainty
## Conclusion
## Open Questions / Next Research
## Sources
```

关键主张应紧邻来源引用。区分来源事实、综合判断和建议；结论不得超过证据支持的范围。

## 停止或升级条件

- 无外部访问能力时返回 `blocked`，并说明需要的抽象能力（如 `external-search` 或 `source-read`）。
- 问题范围过宽但可合理缩小，先说明采用的范围；若不同范围会改变核心结果，请求用户确认。
- 付费墙、登录限制或来源缺失导致证据不足时，明确局限，不用猜测补齐。
