---
name: research
description: Investigate an external question by searching, evaluating, cross-checking, and synthesizing sources into a traceable research result. Use when new information must be found beyond supplied materials.
---

# Research

## 目标

围绕清晰问题获取外部信息，评估来源，处理冲突，并形成可追溯、能支持后续判断的研究结果。

## 适用场景

- 信息、竞品或技术调研。
- 查找并筛选外部资料。
- 比较多个来源、分析时效性或可信度。
- 为规划、写作或决策准备事实基础。

## 不适用场景

- 只分析用户已提供的材料；使用 `knowledge-analysis`。
- 主要目标是输出正式成稿；研究完成后可再使用 `writing`。
- 在无法访问外部来源时伪装成已完成调研。

## 输入

研究问题、范围、时间边界、地区或市场、约束、期望深度和已有资料。

## 核心流程

1. 定义研究问题、子问题、范围和完成条件。
2. 制定最小搜索策略，优先一手和权威来源。
3. 按相关性、权威性、时效性和独立性筛选来源。
4. 交叉验证关键事实，显式处理来源冲突。
5. 综合事实、解释和不确定性，给出结论与待研究项。

执行时读取 [instructions.md](instructions.md)。

## 产物

结构化 Research Report，包含问题、范围、关键发现、证据、来源评估、冲突与局限、结论和后续问题。

## 边界

V1 只描述研究能力，不实现 Browser Tool 或 MCP。外部访问必须由 Agent 使用当前可用且已授权的能力完成。
