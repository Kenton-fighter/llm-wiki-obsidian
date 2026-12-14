---
name: wiki-query
description: 基于本地知识库回答问题（FTS5 + fastembed 语义检索 + 4 信号图谱 2-hop 扩展），附带精确引用路径；仅在用户明确要求时才将回答沉淀到 wiki/queries/。当用户提问「我的知识库里关于 X 怎么说」、「查找/总结 X」或要求「保存这个回答」时使用。
---

# wiki-query：混合检索与溯源问答

## 执行步骤

1. **先走本地混合检索并启用二段回源核验（禁止盲目读文件）**
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python engine/scripts/wiki_cli.py search "<用户问题核心词>" --top-k 8 --max-chars 4000 --verify auto --json
   ```
   - 默认在 `wiki/` 检索（`--scope wiki`），同时会自动带出 `graph_neighbors`（4 信号图谱 2-hop 衰减邻居）。
   - `--verify auto` 会针对精确数值、阈值、公式分母、排除/例外条款、编码、版本对比及 `status: review` 页面自动触发二段回源：解析 `sources` 与 `[文件名#pN]` 直达 `raw/extracted/` 并执行确定性漂移核验，返回 `verification.primary_evidence` 与 `verification.conflicts`。
   - 如需显式全量核验或补查一手原文，可执行 `wiki_cli.py verify "<问题>" --json` 或 `--scope extracted`。

2. **按需精读命中页面并核对实质证据（省 Token + 漂移拦截 + 拒答防错）**
   - 根据返回的卡片与 `verification.primary_evidence`，打开最相关的 **2–4 篇**完整 Markdown 页面核对细节与原文页码摘录。
   - **若 `verification.drift_detected == true` 或人工核对发现 `wiki/` 与原文矛盾**：必须以一手 `raw/extracted/` 原文为准，在回答中**显著标注该冲突**，并执行加 `--record-review` 的检索/核验（将冲突自动去重记入 `wiki/review.md` 待人工裁决）。
   - **不要依据 RRF 排名分直接假定库内有答案**：必须亲眼核对命中内容是否真正回答用户问题；若库内无依据，必须诚实拒答并说明缺口，严禁编造或强行拼凑。
   - 若回答涉及方向性约束，按需参考 `wiki/PURPOSE.md`。

3. **组织带论断级引用的回答**
   - 明确区分**知识库已有证据**与**通用推理补充**。
   - 每个关键论断标明来源页面 `[[页面名]]` 与对应 `[原文件名#pN]` 或 `raw/sources/...` 源文件定位。

4. **按需沉淀（默认只读不写）**
   - **只有当用户明确说「保存」「沉淀这个回答」时**，才在 `wiki/queries/` 新建 `type: query` 的笔记（引用相关 `[[页面]]` 与 `sources`），然后执行：
     ```powershell
     uv run python engine/scripts/wiki_cli.py index --json
     uv run python engine/scripts/wiki_cli.py log --action query --summary "沉淀问答：<主题>" --files wiki/queries/<文件名>.md --json
     ```
