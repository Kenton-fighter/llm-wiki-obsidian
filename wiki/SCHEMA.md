# 知识库结构与规范（SCHEMA）

> 本文件定义了知识库的「组织规则」。你可以直接编辑 `## 领域` 和 `## 标签体系`，或对 Agent 说：「帮我确定这个知识库的领域和标签体系」。

## 领域

> 当前知识库覆盖的核心领域（初始化时填写，后续可随时增删）：

- **主领域**：待初始化（示例：AI 系统与工程 / 认知科学 / 个人成长）
- **关联领域**：待初始化
- **场景模板**：通用知识库（可切换为：科研文献 / 深度阅读 / 商业分析 / 个人工程）

## 标签体系

> 统一使用扁平或两级以内的 `#` 标签（YAML `tags` 列表中不带 `#` 号，正文或 Obsidian 标签面板自动识别）：

- `domain/待定`：按具体领域划分（初始化时替换为你的领域标签）
- `topic/待定`：按主题归类
- `method/待定`：方法论、算法或框架
- `status/pending-review`：需要人工复核或存在分歧的内容

## 页面类型与目录映射

所有知识正文均存放在 `wiki/` 对应子目录下，控制文件（`PURPOSE.md`、`SCHEMA.md`、`index.md`、`overview.md`、`log.md`、`review.md`、`知识库总控台.base`）位于 `wiki/` 根目录：

| `type` 字段 | 存放目录 | 用途说明 |
|---|---|---|
| `source` | `wiki/sources/` | 每一份已摄取原始资料的独立摘要与核心论点页 |
| `concept` | `wiki/concepts/` | 跨资料沉淀的概念、理论、方法论、术语 |
| `entity` | `wiki/entities/` | 人物、组织、项目、产品、工具、数据集 |
| `synthesis` | `wiki/synthesis/` | 跨多份资料的综合梳理与专题综述 |
| `comparison` | `wiki/comparisons/` | 多方案/多观点横向对比 |
| `query` | `wiki/queries/` | 问答中沉淀下来的高价值解答 |

## 强制 YAML Frontmatter 规范

每篇知识正文（`wiki/<subdir>/*.md`）必须包含**扁平** YAML Frontmatter（避免深层嵌套对象，以便 Obsidian Bases 正常筛选）：

```yaml
---
title: 页面标题
type: concept # source | concept | entity | synthesis | comparison | query
status: draft # draft | review | mature
created: YYYY-MM-DD
updated: YYYY-MM-DD
tags:
  - domain/示例
sources:
  - "raw/sources/示例文件.pdf"
aliases:
  - 英文或常见别名
summary: 一句话概括本页核心结论（用于总控台展示与低成本预览）
---
```

> **溯源铁律**：除 `query` 外，所有知识页的 `sources` 列表必须指向真实存在于 `raw/sources/` 的源文件相对路径；禁止编造来源、页码或引文。

## 命名与双链规范

1. **文件名即主标题**：优先使用清晰可读的中文或中英混合标题（避免特殊字符 `/ \ : * ? " < > |`）。
2. **Obsidian 双链**：页面间交叉引用统一使用 `[[目标页面名]]` 或 `[[目标页面名|显示文本]]`，不要使用 `[text](path.md)` 相对路径。
3. **多媒体资源**：PDF 提取配图与本地图片统一放入 `wiki/media/`，在正文中使用 `![[图片名.png]]` 嵌入。
4. **结构化排版**：合理使用 Obsidian Callout（`> [!note]`、`> [!warning]`、`> [!question]`），保持章节简洁清晰。
