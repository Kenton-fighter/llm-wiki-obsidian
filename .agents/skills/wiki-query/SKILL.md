---
name: wiki-query
description: 基于本地知识库回答问题（FTS5 + fastembed 语义检索 + 4 信号图谱 2-hop 扩展），附带精确引用路径；仅在用户明确要求时才将回答沉淀到 wiki/queries/。当用户提问「我的知识库里关于 X 怎么说」、「查找/总结 X」或要求「保存这个回答」时使用。
---

# wiki-query：混合检索与溯源问答

## 执行步骤

1. **先走本地混合检索（禁止盲目读文件）**
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python scripts/wiki_cli.py search "<用户问题核心词>" --top-k 8 --max-chars 4000 --json
   ```
   - 默认在 `wiki/` 检索（`--scope wiki`），同时会自动带出 `graph_neighbors`（4 信号图谱 2-hop 邻居）。
   - 如果需要查一手原文摘录（例如 `wiki/` 摘要细节不够），再补查 `--scope extracted` 或 `--scope all`。

2. **按需精读命中页面（省 Token）**
   - 根据返回的卡片（`title`、`snippet`、`signals`、`graph_neighbors`），仅打开最相关的 **2–4 篇**完整 Markdown 页面核对细节与来源。
   - 若回答涉及方向性约束，按需参考 `wiki/PURPOSE.md`。

3. **组织带引用的回答**
   - 明确区分**知识库已有证据**与**通用推理补充**（若库内资料不足，诚实说明缺口，不要编造库内结论）。
   - 每个关键论断标明来源页面路径或 `[[页面名]]` 与对应 `raw/sources/...` 源文件。

4. **按需沉淀（默认只读不写）**
   - **只有当用户明确说「保存」「沉淀这个回答」时**，才在 `wiki/queries/` 新建 `type: query` 的笔记（引用相关 `[[页面]]` 与 `sources`），然后执行：
     ```powershell
     uv run python scripts/wiki_cli.py index --json
     uv run python scripts/wiki_cli.py log --action query --summary "沉淀问答：<主题>" --files wiki/queries/<文件名>.md --json
     ```
