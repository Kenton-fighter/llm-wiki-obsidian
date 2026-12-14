---
name: wiki-review
description: 逐条处理 wiki/review.md 中记录的异步人工审阅事项（知识冲突裁决、待补页、待深入研究主题）。当用户说「处理 review」、「查看待审阅项」时使用。
---

# wiki-review：异步人工审阅处理

## 执行步骤

1. 读取 `wiki/review.md` 中的 `## 待处理（Pending）` 列表。若为空，直接告知用户当前没有待裁决条目。
2. 针对每条待审阅事项，按需使用 `wiki_cli.py search` 读取直接相关的 1–2 篇页面背景。
3. 以清晰选项呈现给用户拍板（例如：**新建页面 / 采纳某方观点并标注分歧 / 跳过归档**），一次展示全部或分批询问。
4. 根据用户裁决更新相应知识页（修正 `status`、`summary` 或正文），并在 `wiki/review.md` 中将已裁决条目从 `Pending` 移入 `Resolved`（标注裁决日期与结论）。
5. 收尾刷新：
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python engine/scripts/wiki_cli.py index --json
   uv run python engine/scripts/wiki_cli.py log --action review --summary "处理审阅队列 N 条" --json
   uv run python engine/scripts/wiki_cli.py checkpoint -m "wiki: resolve review items" --json
   ```
