---
name: wiki-delete
description: 安全级联删除指定原始资料及其独占来源摘要页，自动保留多源共享的概念/实体页（仅剥离 sources 中的该来源）并清理全库死链。当用户说「删除某篇资料/PDF/源文件」时使用。
---

# wiki-delete：安全级联删除

> **高风险操作**：无论是否处于校准期，删除操作**必须先预览并得到用户明确确认**，严禁直接执行 `--apply` 或手动 `rm` 源文件。

## 执行步骤

1. **运行只读级联删除预览（Dry-run）**
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python engine/scripts/wiki_cli.py delete "<raw/sources/目标文件>" --json
   ```

2. **向用户清晰展示影响范围**
   - 将永久删除的源文件与提取缓存（`target_source`、`extracted_caches_to_delete`）
   - 将删除的独占来源摘要页（`pages_to_delete`）与独占媒体文件（`media_to_delete`）
   - **将保留并剥离来源引用的共享页与共享媒体**（`pages_to_prune_sources`、`media_retained_shared`）
   - 将自动清理死链的页面与数量（`wikilink_cleanups`，通过围栏网关安全修改 AI 区）
   - 若存在原本仅依赖这一个来源的概念/实体页（`single_source_retained_pages`），特别提醒用户确认是否需要一并处理。

3. **获批后执行删除并收尾**
   ```powershell
   uv run python engine/scripts/wiki_cli.py delete "<raw/sources/目标文件>" --apply --json
   uv run python engine/scripts/wiki_cli.py log --action delete --summary "级联删除：<目标文件>" --json
   uv run python engine/scripts/wiki_cli.py checkpoint -m "wiki: cascade delete <文件名>" --json
   ```
   汇报实际删除与更新的页面清单。
