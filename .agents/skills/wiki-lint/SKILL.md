---
name: wiki-lint
description: 执行知识库确定性健康检查与 4 信号知识图谱洞察（死链、孤立页、缺失 Frontmatter、未建页源文件、Louvain 社区发现、稀疏社区、桥接节点与意外关联）。当用户说「检查知识库」、「运行 lint」、「图谱分析」或「找知识缺口」时使用。
---

# wiki-lint：健康体检与图谱洞察

## 执行步骤

1. **运行确定性体检与图谱洞察（0 Token 本地计算）**
   ```powershell
   $env:PYTHONUTF8 = "1"
   uv run python scripts/wiki_cli.py lint --json
   uv run python scripts/wiki_cli.py graph insights --json
   ```

2. **向用户呈现结构化体检报告**
   - **基础健康（`lint`）**：
     - 死链（`broken_wikilinks`）
     - 孤立页（`orphan_pages`）
     - 缺失必填字段页（`missing_frontmatter`）
     - 已归档但尚未建摘要的源文件（`unreferenced_raw_sources`）
     - 索引是否过期（`stale_index`）
   - **图谱洞察（`graph insights`）**：
     - 社区划分（Louvain 社区数量、各主题聚落规模与内聚度 `cohesion`）
     - **知识缺口**：稀疏社区（`cohesion < 0.15`）与孤立页
     - **核心枢纽**：连接 3 个以上社区的桥接节点（`bridge_nodes`）
     - **意外关联**：跨社区或跨类型的强连边（`surprising_connections`）

3. **按用户授权修复**
   - 若仅发现 `stale_index == true`，可直接提示或运行 `wiki_cli.py index --json` 修复。
   - 若涉及补全双链、批量修复 Frontmatter 或整理孤立页，**先给出修复建议清单，用户确认后再修改**；修复完成后重建索引、记日志并提交 Git 检查点。
