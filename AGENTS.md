# AGENTS.md — 本地 Obsidian LLM 知识库总控规范

本工作区同时是 **Obsidian Vault** 与 **AI Agent 知识工程工作区**。所有本地处理均由 `scripts/wiki_cli.py`（纯 Python、Windows 原生直接读写、零云端/API/MCP 依赖）完成，分析、提炼、互链与问答由当前对话中的 Agent 担任。

## 1. 常用 CLI 命令前缀

所有命令统一使用项目内 `uv` 管理的 Python 3.12 环境执行（Windows PowerShell 下请使用 `;` 而非 `&&`）：

```powershell
$env:PYTHONUTF8 = "1"
uv run python scripts/wiki_cli.py <subcommand> --json
```

| 命令 | 用途 |
|---|---|
| `status --json` | 查看 `inbox/` 待处理文件、知识页数量、校准期状态（`ingest_count < 3`） |
| `extract --json` | 提取 `inbox/`（或指定文件）到 `raw/extracted/`（含 SHA-256 缓存、RapidOCR 兜底） |
| `archive --json` | 将 `inbox/` 归档到 `raw/sources/`（SHA-256 自动去重） |
| `index --json` | 确定性重建 `wiki/index.md` 并增量更新 `FTS5 + fastembed` 检索库 |
| `search "<query>" --json` | 本地混合检索（BM25 + fastembed 向量 + RRF + 4 信号图谱 2-hop 扩展） |
| `graph insights --json` | 运行 Louvain 社区发现，输出孤立页、稀疏社区、桥接节点与意外关联 |
| `lint --json` | 运行确定性体检（死链、孤立页、Frontmatter 缺失、未建页源文件） |
| `delete "<raw_path>" [--apply] --json` | 级联删除原始资料（默认只预览不写入，加 `--apply` 才执行） |
| `log --action <type> --summary "<text>" --json` | 向 `wiki/log.md` 倒序追加操作记录（`ingest` 会递增校准计数） |
| `checkpoint -m "<msg>" --json` | 提交本地 Git 检查点 |

---

## 2. 省 Token 铁律（必须严格遵守）

1. **禁止未检索先盲翻文件**：问答或查找相关旧知识时，必须先运行 `wiki_cli.py search "<query>" --json`。脚本只返回精简卡片（路径 + 标题 + 类型 + 160 字内摘要/片段 + 图谱邻居），Agent 仅按需读取最相关的 **2–4 篇**正文。
2. **禁止读取整份 `index.md` 或 `log.md`（除非用户明确要求）**：日常定位页面走 `search` 或 `graph neighbors`，不要把全量索引或长日志塞进上下文。
3. **禁止由 Agent 手动改写 `wiki/index.md`**：索引永远交给 `wiki_cli.py index` 确定性生成（0 Token）。
4. **同会话单次消化原文**：对长文档（`char_count >= 3000`），在同一会话内先输出结构化分析（实体/概念/与旧页关联/潜在矛盾），再分批写页，避免反复重读同一份提取稿。
5. **严禁整本 PDF 转图片**：默认由 `pymupdf4llm` 提取文本 + 本地 `RapidOCR` 识别扫描页（0 Token）。仅当某 1–2 页包含极复杂数学公式或架构图且文本提取残缺时，才用 `--render-pages 2,5` 按页导出 PNG 供多模态读取。

---

## 3. 确认分级机制

通过 `wiki_cli.py status --json` 读取 `calibration.ingest_count`：

- **校准期（前 3 次摄取，`ingest_count < 3`）**：
  - 在归档与写入 `wiki/` 页面之前，**必须先向用户展示完整摄取计划**（提取摘要、拟新建/更新页面路径、分类与标签、拟建立的双链、发现的冲突），经用户明确确认后才落盘。
- **常规期（第 4 次及以后，`ingest_count >= 3`）**：
  - 常规新增资料的提取、归档、建页、重建索引与 Git 检查点可连续自动完成。
  - **以下高风险操作无论何时都必须先确认再执行**：
    1. 删除任何源文件或知识页（`wiki-delete`）。
    2. 修改 `wiki/SCHEMA.md` 或 `wiki/PURPOSE.md` 的核心结构/领域定义。
    3. 发现与现有成熟笔记存在明显事实矛盾，且需要覆写已有结论时。

---

## 4. 知识页规范与溯源铁律

1. 开始工作前按需读取 `wiki/PURPOSE.md` 与 `wiki/SCHEMA.md`（切忌每次会话无差别加载全部页面）。
2. 所有正文页放在 `wiki/{sources,concepts,entities,synthesis,comparisons,queries}/`，必须使用 **扁平 YAML Frontmatter**（`title`、`type`、`status`、`created`、`updated`、`tags`、`sources`、`aliases`、`summary`）。
3. **溯源铁律**：严禁编造 `sources` 路径、原文页码、引文或未验证的结论。每个重要论断都要指向 `[[来源摘要页]]` 或 `raw/sources/...`；若证据不足或存在冲突，记入 `wiki/review.md` 的待处理队列，不要强行圆滑抹平。
4. 页面间交叉引用一律使用 Obsidian `[[页面名]]` 双链；本地图片放 `wiki/media/` 并用 `![[图片名.png]]` 嵌入。

---

## 5. Skill 路由表

| 用户意图 | 使用 Skill（`.agents/skills/`） |
|---|---|
| 初始化或调整领域、目的、标签体系 | `wiki-init` |
| 处理 `inbox/`、导入/消化新文档 | `wiki-ingest` |
| 提问、查询知识库、保存问答结论 | `wiki-query` |
| 健康检查、图谱洞察、发现知识缺口 | `wiki-lint` |
| 安全删除某个源文件及其关联页面 | `wiki-delete` |
| 处理 `wiki/review.md` 中的待裁决条目 | `wiki-review` |
