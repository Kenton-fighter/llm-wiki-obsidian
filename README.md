# 本地纯 Python Obsidian LLM 知识库

一套**零桌面壳、零 Node.js / Rust / 云端 API / MCP 依赖**的本地个人知识库模板：用 **Obsidian** 浏览双链图谱与总控台，用 **AI Agent + 本地 Python 脚本**完成文档解析、混合语义检索、知识提炼与库健康维护。

---

## 快速上手（4 步）

1. **克隆或使用本模板创建仓库**
   - 在 GitHub 点击 **Use this template**，或执行 `git clone` 到本地（Windows 原生直接运行，无需 WSL；需安装 `Python 3.12` 与 `uv`）。
   - 初始化虚拟环境：
     ```powershell
     $env:PYTHONUTF8 = "1"
     uv sync --extra dev
     ```
2. **用 Obsidian 与 AI Agent 打开目录**
   - 在 Obsidian 中将仓库根目录作为 Vault 打开，即可直接使用 `wiki/知识库总控台.base` 和双向链接视图。
   - 在支持 `AGENTS.md` / `.agents/skills/` 的 AI Agent（如 Antigravity、Claude Code、Codex 等）中打开该工作区。
3. **初始化领域与标签体系**
   - 直接编辑 `wiki/SCHEMA.md` 中的 `## 领域` 和 `## 标签体系`（以及 `wiki/PURPOSE.md`），或对 Agent 说：「帮我确定这个知识库的领域和标签体系」。
4. **开始首次摄取**
   - 将文章、PDF、DOCX、PPTX、XLSX、EPUB/MOBI、图片或 Markdown 放入 `inbox/`，对 Agent 说：「处理 inbox」。
   - Agent 会按 `AGENTS.md` 中的确认分级（前 3 次摄取用于校准，默认先确认计划）归档原文、建页互链、重建索引与向量库并提交检查点。

---

## 核心特性与省 Token 设计

- **Windows 原生原子读写**：全路径基于 `pathlib` + UTF-8 + 同目录临时文件 `os.replace` 原子替换，写入前支持 SHA-256 冲突检测，避免覆盖你在 Obsidian 中刚做的修改。
- **7 类本地文档解析（`scripts/ingest_extract.py`）**：
  - **PDF**：默认 `pymupdf4llm` 毫秒级转结构化 Markdown 并提取配图到 `wiki/media/`；扫描页自动触发本地轻量 **`RapidOCR`（ONNX）**；预留 `--pdf-backend mineru` 支持按需切换本地 MinerU `pipeline`。
  - **Office / 电子书 / 多媒体**：支持 `.docx`、`.pptx`、`.xlsx/.xls/.ods`、`.epub/.mobi`、图片（尺寸元数据 + RapidOCR）、音视频元数据桩、`.md/.txt/.html`。
  - **SHA-256 提取缓存**：解析结果缓存至 `raw/extracted/`，同一源文件不重复解析。
- **纯 Python 本地混合检索（`scripts/search_engine.py`）**：
  - `SQLite FTS5`（内置中英文 + CJK 双字切分 BM25） + `fastembed`（`BAAI/bge-small-zh-v1.5` 本地 ONNX 向量，首次使用时自动下载约 95 MB 并缓存到 `.wiki-runtime/models/`）+ RRF 融合 + **4 信号知识图谱 2-hop 扩展**。
  - **渐进式返回省 Token**：检索只返回精简卡片（路径 + 摘要片段 + 邻居），Agent 仅打开最相关的 2–4 篇正文。
- **图谱洞察与安全维护**：
  - **4 信号相关性模型**（直连 `×3` + 同源 `×4` + Adamic-Adar `×1.5` + 同类型 `×1`）+ **Louvain 社区发现** + 孤立页 / 稀疏社区 / 桥接节点 / 意外关联诊断。
  - **确定性 Lint & 级联删除**：自动检测死链、孤立页与缺漏；删源文件时保护多源共享概念页并清理死链，始终先预览后执行。

---

## 常用维护命令

```powershell
$env:PYTHONUTF8 = "1"
uv run python scripts/wiki_cli.py status --json
uv run python scripts/wiki_cli.py search "关键词" --json
uv run python scripts/wiki_cli.py index --json
uv run python scripts/wiki_cli.py lint --json
uv run python scripts/wiki_cli.py graph insights --json
```

> **可选启用本地 MinerU（针对极复杂数学排版论文）**：仅在需要时执行 `uv sync --extra mineru`，随后使用 `uv run python scripts/wiki_cli.py extract --pdf-backend mineru --json`。
