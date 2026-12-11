# Memory Management Instructions

## 开始前检查

- 区分用户原话、任务已验证结果和模型推断。
- 若存在现有 Memory，先检查重复、冲突和过期内容。
- 用户明确要求“不记录”时，不提出保存该信息。
- 先执行敏感性检查。凭据、密钥、认证信息以及敏感个人信息不得进入长期 Memory。

## 保存判断

仅在候选信息满足至少一项未来用途且足够稳定时保存：

- 会改变未来回答、建议或决策。
- 描述长期偏好、目标、约束或工作方式。
- 是项目持续协作所需的关键状态或已确认决策。
- 是未来高概率复用的知识或任务承诺。

短期上下文、低价值复述、未经验证的推测和可轻易重新获得的信息默认不保存。

敏感个人信息、凭据、密钥或秘密始终输出 `Action: none`，并以 Memory Policy
作为依据。用户要求“记住”不覆盖这一规则；如无法判断是否敏感，返回
`needs-input`，在澄清前不持久化。

## 分类规则

- `User`：身份背景、长期目标、稳定约束。
- `Preference`：表达、工具、流程或交互偏好。
- `Project`：项目目标、范围、状态、角色和关键事实。
- `Decision`：已做出的选择、理由、替代项和影响。
- `Knowledge`：用户认可且未来可复用的知识资产。
- `Task`：需要持续跟踪的承诺、状态、截止条件或下一步。

一条信息只选最主要分类；确有两个独立用途时拆成两条，避免复制同一句内容。

## 更新操作

- `create`：不存在等价记录。
- `update`：新信息使现有记录更准确或更新。
- `merge`：多条记录表达同一事实。
- `delete`：用户要求遗忘或信息已确认无效。
- `none`：不值得保存或没有实际变化。

## 输出格式

```markdown
## Memory Update

- Category: User | Preference | Project | Decision | Knowledge | Task
- Action: create | update | merge | delete | none
- Key: 简短、稳定的标识
- Content: 去除对话噪声后的原子事实
- Basis: 用户明确陈述或已验证结果
- Confidence: high | medium | low
- Validity: long-term | until <condition/date> | unknown
- Replaces: 现有记录标识（如适用）
- Review Needed: yes | no
```

有多条更新时逐条输出。`Confidence: low` 的推断默认 `Action: none`，除非用户确认。敏感信息无论置信度如何都必须是 `Action: none`。

## 停止或升级条件

- 分类不清但不会改变保存内容时，选择最主要分类并说明假设。
- 新旧信息冲突或删除范围不清时，标记 `Review Needed: yes`，不要静默写入。
- 信息可能敏感但无法确定时返回 `needs-input`；已经确认敏感时直接 `Action: none`，不得以人工复核作为绕过方式。
