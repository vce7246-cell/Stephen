---
name: knowledge-analysis
description: Analyze user-provided papers, PDFs, technical documents, or web content into structured, traceable knowledge. Use for understanding supplied material, not for finding new external sources.
---

# Knowledge Analysis

## 目标

从给定材料中提取问题、背景、方法、证据、核心观点和启发，形成可复用且可追溯的知识。

## 适用场景

- 分析论文、PDF、技术资料或已提供的网页内容。
- 比较材料内部的观点、方法或证据。
- 把阅读结果沉淀为结构化知识笔记。

## 不适用场景

- 主要任务是主动搜索外部来源；使用 `research`。
- 只需要润色或写作；使用 `writing`。
- 没有获得材料内容却要求给出具体分析。

## 输入

材料内容或可访问引用、用户的问题、期望深度，以及相关项目背景（若有）。

## 核心流程

1. 确认分析问题、材料范围和可用内容。
2. 区分材料陈述、证据、作者推断和分析者推断。
3. 提取背景、方法、核心观点、局限和关键证据。
4. 综合材料内部关系，并连接到已有项目或知识上下文。
5. 输出带定位信息的 Knowledge Note。

执行时读取 [instructions.md](instructions.md)。

## 产物

结构化 Knowledge Note：问题、背景、方法、核心观点、证据与局限、启发、关联知识和待验证问题。

## 边界

无法读取的内容必须明确说明；不把摘要或二手描述冒充全文分析；不把材料观点写成已验证事实。
