---
name: wiki-ingest
description: 处理 inbox/ 中的新资料或指定文档：本地多格式提取（pymupdf4llm+RapidOCR/Office/EPUB/图片）、归档原文到 raw/sources/、分级单步或两步 CoT 提炼建页、重建索引与向量库并提交 Git 检查点。当用户说「处理 inbox」、「导入文档」或添加新资料时使用。
---

# wiki-ingest：资料摄取与知识建页

## 省 Token 与安全原则

- 先跑本地脚本提取与检索旧页面，**不要**无差别读取 `wiki/` 下无关页面。
- **严禁整本 PDF 转图片**；仅对文本提取残缺的个别关键公式/图表页按需用 `--render-pages`。
- 严格遵循 `AGENTS.md` 的**确认分级**。

## 执行步骤

1. **检查状态与校准期**
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python scripts/wiki_cli.py status --json
   ```
   若 `inbox_count == 0`，直接提示用户将资料放入 `inbox/`。记录 `calibration.calibration_mode`（`ingest_count < 3` 时为校准期）。

2. **本地提取文档内容（0 Token）**
   ```powershell
   uv run python scripts/wiki_cli.py extract --json
   ```
   （如用户明确要求用本地 MinerU 解析复杂 PDF，改用 `--pdf-backend mineru`。）
   读取脚本输出的 `extracted_path`（位于 `raw/extracted/*.md`）。

3. **先检索已有相关旧页（防孤岛、省 Token）**
   对提取稿的核心主题运行 1–2 次精简检索，找出应关联或更新的旧页面：
   ```powershell
   uv run python scripts/wiki_cli.py search "<核心关键词>" --top-k 6 --json
   ```
   同时按需对照 `wiki/PURPOSE.md` 与 `wiki/SCHEMA.md`（若尚未看过的字段/标签规范）。仅读取需要修改或强相关的 2–4 篇旧页。

4. **分级思考与制定摄取计划**
   - 若 `recommended_mode == "single_step"`（短文档 `< 3000` 字）：直接完成提炼与建页规划。
   - 若 `recommended_mode == "two_step"`（长文档 `>= 3000` 字）：先在当前会话内完成**Step 1 结构化分析**（核心论点、关键实体/概念、与已有知识的联系及矛盾、建议新建/更新页清单），再执行 **Step 2 写页**（不重复读原文）。
   - **重要**：归档前先确认目标原始路径为 `raw/sources/<原相对路径>`；建页的 YAML `sources` 字段填写归档后的 `raw/sources/...` 路径。

5. **校准期确认门控**
   - 若 `calibration.calibration_mode == true`（前 3 次摄取），**先输出完整摄取计划**（提取摘要、拟建/拟更新页面、标签、双链、潜在冲突），暂停等待用户确认。
   - 常规期（`ingest_count >= 3`）若无知识冲突或 Schema 变更，直接继续；若发现与成熟页面结论矛盾，记入 `wiki/review.md` 并在汇报中提醒。

6. **归档原文并落盘知识页**
   ```powershell
   uv run python scripts/wiki_cli.py archive --json
   ```
   若出现 `skipped_duplicates`（SHA-256 重复），告知用户并跳过重复归档。
   按 `wiki/SCHEMA.md` 规范写入/更新：
   - 必须有 `wiki/sources/<来源摘要>.md`（`type: source`）
   - 提炼可复用的 `wiki/concepts/<概念>.md`、`wiki/entities/<实体>.md`（若有新发现）
   - 必要时更新 `wiki/overview.md`（保持精炼，勿写成流水账）

7. **确定性重建索引、刷新向量库、记日志与提交检查点**
   ```powershell
   uv run python scripts/wiki_cli.py index --json
   uv run python scripts/wiki_cli.py log --action ingest --summary "<一句话概括本次摄取>" --files <新建与更新的相对路径列表> --json
   uv run python scripts/wiki_cli.py checkpoint -m "wiki: ingest <资料简名>" --json
   ```
   向用户汇报本次摄取新建/更新的页面清单、关联图谱与剩余校准次数（如仍在校准期）。
