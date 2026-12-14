---
name: wiki-init
description: 对话式初始化或调整知识库的「领域」「核心目的」「研究边界」与「标签体系」，更新 wiki/PURPOSE.md 与 wiki/SCHEMA.md。当用户说「帮我确定这个知识库的领域和标签体系」、「初始化知识库」或需要重构分类规则时使用。
---

# wiki-init：初始化领域与标签体系

## 执行步骤

1. 读取当前的 `wiki/PURPOSE.md` 与 `wiki/SCHEMA.md`。
2. 向用户提出 3 个聚焦问题（一次问清，避免来回拉扯）：
   - 这个知识库主要聚焦什么**领域/主题**？（可多选，例如：AI 系统、科研文献、读书笔记、业务分析等）
   - 最核心的 **2–4 个研究问题** 与 **纳入/排除边界** 是什么？
   - 偏好的场景模板是哪一种？（通用 / 科研文献 / 深度阅读 / 个人工程 / 商业分析）
3. 根据用户回答，起草更新方案：
   - `wiki/PURPOSE.md` 中的核心定位、核心追问、研究边界
   - `wiki/SCHEMA.md` 中的 `## 领域` 与 `## 标签体系`（统一使用扁平或两级以内的中文标签，如 `领域/...`、`专题/...`、`方法/...`、`状态/...`）
4. **先向用户展示草稿确认**，确认后再写入两个文件。
5. 运行日志与检查点：
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python engine/scripts/wiki_cli.py log --action init --summary "初始化知识库领域与标签体系" --files wiki/PURPOSE.md wiki/SCHEMA.md --json
   uv run python engine/scripts/wiki_cli.py checkpoint -m "wiki: init domain and schema" --json
   ```
