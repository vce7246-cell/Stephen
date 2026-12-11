---
name: memory-management
description: Evaluate conversations and task outcomes for durable value, then produce categorized, reviewable memory updates. Use when information may help future decisions; do not use to archive entire conversations.
---

# Memory Management

## 目标

把对未来理解、决策或协作真正有价值的信息转成最小、准确、可维护的 Memory Update。

## 适用场景

- 用户明确要求记住或忘记某项信息。
- 对话中出现稳定偏好、长期目标或用户背景。
- 项目讨论形成关键事实、状态或决策。
- 任务结果会影响后续工作。

## 不适用场景

- 原样保存全部聊天或临时闲聊。
- 未经证实的推测、一次性情绪或很快过期的信息。
- 敏感个人信息、凭据、密钥或其他秘密；即使用户要求记录也不得进入长期 Memory。
- 仅总结当前内容但不涉及长期记忆价值。

## 输入

用户对话、任务结果、项目讨论，以及现有 Memory（若可用）。

## 核心流程

1. 识别候选事实，并区分用户明确陈述与推断。
2. 按长期价值、未来用途、稳定性和敏感性评估是否保存。
3. 选择 `User`、`Preference`、`Project`、`Decision`、`Knowledge` 或 `Task`。
4. 与现有 Memory 比较，决定新增、更新、合并、删除或不操作。
5. 输出可审查的 Memory Update；实际持久化由 Agent 的 Memory 层完成。

执行时读取 [instructions.md](instructions.md)。

## 产物

一个或多个 Memory Update，包含分类、操作、内容、依据、置信度和有效期提示。

## 边界

不把推断写成事实；敏感信息不进入长期 Memory；涉及冲突信息或删除操作时明确提示并遵循 Agent 的确认规则。
