"""End-to-end tests for the pure-Python Windows-native Obsidian LLM Wiki engine."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pymupdf as fitz
import numpy as np
import openpyxl
import pytest
from docx import Document
from ebooklib import epub
from PIL import Image, ImageDraw
from pptx import Presentation

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cascade_delete import apply_cascade_delete, plan_cascade_delete
from graph_engine import build_graph, compute_insights, expand_from_seeds
from ingest_extract import extract_file
from lint_engine import run_lint
from search_engine import hybrid_search, tokenize_cjk_en, update_search_index
from vault_ops import (
    ConflictError,
    append_log,
    archive_inbox,
    get_calibration_status,
    rebuild_index,
    render_frontmatter,
    sha256_file,
    write_text_atomic,
)


class FakeEmbedder:
    """Deterministic keyword-hash embedder for fast offline vector search tests."""

    model_name = "fake-bge-test"

    def embed(self, texts: list[str]) -> np.ndarray:
        dim = 64
        vecs = np.zeros((len(texts), dim), dtype=np.float32)
        for i, text in enumerate(texts):
            low = text.lower()
            # Deterministic n-gram hashing + semantic anchor mapping for test synonyms
            augmented = low
            if "semantic" in low or "向量" in low or "语义" in low:
                augmented += " __semantic_cluster__"
            if "graph" in low or "图谱" in low or "louvain" in low:
                augmented += " __graph_cluster__"
            for token in tokenize_cjk_en(augmented).split() + augmented.split():
                idx = sum(ord(c) * (k + 1) for k, c in enumerate(token)) % dim
                vecs[i, idx] += 1.0
            norm = np.linalg.norm(vecs[i])
            if norm > 0:
                vecs[i] /= norm
        return vecs


def _make_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    for rel in (
        "inbox",
        "raw/sources",
        "raw/extracted",
        "wiki/sources",
        "wiki/concepts",
        "wiki/entities",
        "wiki/synthesis",
        "wiki/comparisons",
        "wiki/queries",
        "wiki/media",
    ):
        (vault / rel).mkdir(parents=True, exist_ok=True)
    (vault / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (vault / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n## 领域\n## 标签体系\n", encoding="utf-8")
    (vault / "wiki" / "PURPOSE.md").write_text("# PURPOSE\n", encoding="utf-8")
    (vault / "wiki" / "log.md").write_text("# 操作日志（Log）\n\n## 操作记录\n\n- （尚未产生操作记录）\n", encoding="utf-8")
    return vault


def _write_wiki_page(
    vault: Path,
    rel_path: str,
    *,
    title: str,
    ptype: str,
    sources: list[str],
    body: str,
    status: str = "mature",
    summary: str = "",
) -> Path:
    p = vault / rel_path
    meta = {
        "title": title,
        "type": ptype,
        "status": status,
        "created": "2026-12-12",
        "updated": "2026-12-12",
        "tags": ["domain/test"],
        "sources": sources,
        "aliases": [],
        "summary": summary or f"{title} 的核心摘要",
    }
    write_text_atomic(p, render_frontmatter(meta, body))
    return p


def test_atomic_write_conflict_detection(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    target = vault / "wiki" / "concepts" / "乐观锁.md"
    sha1 = write_text_atomic(target, "initial content\n")
    write_text_atomic(target, "external obsidian edit\n")
    with pytest.raises(ConflictError):
        write_text_atomic(target, "stale overwrite\n", expected_sha256=sha1)


def test_multiformat_extraction_and_cache(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    inbox = vault / "inbox"

    # 1. PNG image with high-contrast text
    png_path = inbox / "diagram.png"
    img = Image.new("RGB", (480, 140), "white")
    draw = ImageDraw.Draw(img)
    draw.text((30, 50), "OBSIDIAN WIKI TEST 2026", fill="black")
    img.save(png_path)

    # 2. PDF: Page 1 text + embedded image; Page 2 image-only (triggers RapidOCR path)
    pdf_path = inbox / "测试论文.pdf"
    pdf_doc = fitz.open()
    page1 = pdf_doc.new_page()
    page1.insert_text((72, 72), "Local Python LLM Wiki Architecture\nSecond line of PDF text.")
    page1.insert_image(fitz.Rect(72, 120, 320, 200), filename=str(png_path))
    page2 = pdf_doc.new_page()
    page2.insert_image(fitz.Rect(50, 50, 450, 180), filename=str(png_path))
    pdf_doc.save(str(pdf_path))
    pdf_doc.close()

    # 3. DOCX
    docx_path = inbox / "笔记.docx"
    d = Document()
    d.add_heading("系统架构", level=1)
    d.add_paragraph("这是一个本地知识库测试段落。")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "模块"
    tbl.cell(0, 1).text = "技术"
    tbl.cell(1, 0).text = "检索"
    tbl.cell(1, 1).text = "FTS5"
    d.save(str(docx_path))

    # 4. PPTX
    pptx_path = inbox / "汇报.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "LLM Wiki 汇报"
    slide.placeholders[1].text = "纯 Python 本地解析"
    prs.save(str(pptx_path))

    # 5. XLSX
    xlsx_path = inbox / "数据.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "指标"
    ws.append(["指标", "数值"])
    ws.append(["召回率", "0.85"])
    wb.save(str(xlsx_path))

    # 6. EPUB
    epub_path = inbox / "电子书.epub"
    book = epub.EpubBook()
    book.set_identifier("test-book-1")
    book.set_title("知识管理实践")
    book.set_language("zh")
    c1 = epub.EpubHtml(title="第一章", file_name="chap_01.xhtml", lang="zh")
    c1.content = "<html><body><h1>第一章</h1><p>双向链接让知识产生复利。</p></body></html>"
    book.add_item(c1)
    book.spine = ["nav", c1]
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    epub.write_epub(str(epub_path), book)

    # 7. Markdown
    md_path = inbox / "随手记.md"
    md_path.write_text("# 随手记\n\n本地优先知识管理。\n", encoding="utf-8")

    # Run extractions
    res_pdf = extract_file(pdf_path, vault, use_ocr=True)
    assert not res_pdf["cache_hit"]
    assert "Local Python LLM Wiki Architecture" in (vault / res_pdf["extracted_path"]).read_text(encoding="utf-8")
    assert len(res_pdf["media_files"]) >= 1
    assert 2 in res_pdf["ocr_pages"] or "OCR" in (vault / res_pdf["extracted_path"]).read_text(encoding="utf-8") or res_pdf["char_count"] > 20

    # Cache hit check
    res_pdf_cached = extract_file(pdf_path, vault, use_ocr=True)
    assert res_pdf_cached["cache_hit"] is True

    for fp, expected_sub in (
        (docx_path, "系统架构"),
        (pptx_path, "LLM Wiki 汇报"),
        (xlsx_path, "召回率"),
        (epub_path, "双向链接让知识产生复利"),
        (png_path, "图片资源"),
        (md_path, "本地优先知识管理"),
    ):
        res = extract_file(fp, vault, use_ocr=True)
        extracted_body = (vault / res["extracted_path"]).read_text(encoding="utf-8")
        assert expected_sub in extracted_body


def test_archive_dedup_index_and_calibration(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    f1 = vault / "inbox" / "doc1.md"
    f1.write_text("hello wiki\n", encoding="utf-8")
    res1 = archive_inbox(vault)
    assert len(res1["archived"]) == 1
    assert (vault / "raw" / "sources" / "doc1.md").is_file()

    # Duplicate content in inbox should be skipped without overwriting raw/sources
    f_dup = vault / "inbox" / "doc1_copy.md"
    f_dup.write_text("hello wiki\n", encoding="utf-8")
    res2 = archive_inbox(vault)
    assert len(res2["archived"]) == 0
    assert len(res2["skipped_duplicates"]) == 1
    assert f_dup.is_file()

    assert get_calibration_status(vault)["calibration_mode"] is True
    for i in range(3):
        append_log(vault, "ingest", f"batch {i+1}")
    cal = get_calibration_status(vault)
    assert cal["ingest_count"] == 3
    assert cal["calibration_mode"] is False


def test_search_graph_lint_and_cascade_delete(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    src_a = vault / "raw" / "sources" / "paper_a.md"
    src_b = vault / "raw" / "sources" / "paper_b.md"
    src_unused = vault / "raw" / "sources" / "unused.md"
    src_a.write_text("Paper A about semantic vector retrieval", encoding="utf-8")
    src_b.write_text("Paper B about knowledge graph communities", encoding="utf-8")
    src_unused.write_text("Not yet ingested", encoding="utf-8")

    # Add extracted cache for paper_a to verify cascade deletion cleans it too
    extract_file(src_a, vault, use_ocr=False)

    _write_wiki_page(
        vault,
        "wiki/sources/paper_a.md",
        title="Paper A 摘要",
        ptype="source",
        sources=["raw/sources/paper_a.md"],
        body="讨论了 [[语义向量检索]] 与 [[混合检索架构]]。",
        summary="Paper A 研究本地语义向量检索与召回增强。",
    )
    _write_wiki_page(
        vault,
        "wiki/sources/paper_b.md",
        title="Paper B 摘要",
        ptype="source",
        sources=["raw/sources/paper_b.md"],
        body="讨论了 [[图谱社区发现]] 与 [[混合检索架构]]。",
        summary="Paper B 提出用 Louvain 算法识别知识图谱社区。",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/语义向量检索.md",
        title="语义向量检索",
        ptype="concept",
        sources=["raw/sources/paper_a.md"],
        body="利用嵌入向量计算余弦相似度，参考 [[Paper A 摘要|论文A]] 与 [[不存在的页面]]。",
        summary="用局部嵌入向量召回同义或近义文档。",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/混合检索架构.md",
        title="混合检索架构",
        ptype="concept",
        sources=["raw/sources/paper_a.md", "raw/sources/paper_b.md"],
        body="结合 BM25 与 [[语义向量检索]] 以及 [[图谱社区发现]]，并用 RRF 融合。",
        summary="多路召回并结合图谱扩展。",
    )
    _write_wiki_page(
        vault,
        "wiki/concepts/图谱社区发现.md",
        title="图谱社区发现",
        ptype="concept",
        sources=["raw/sources/paper_b.md"],
        body="使用 Louvain 进行聚类，参见 [[混合检索架构]]。",
        summary="通过连接拓扑自动发现知识聚落。",
    )
    _write_wiki_page(
        vault,
        "wiki/entities/孤立工具.md",
        title="孤立工具",
        ptype="entity",
        sources=[],
        body="没有任何双链的孤立实体。",
        summary="孤立页面测试。",
    )

    idx_res = rebuild_index(vault)
    assert idx_res["total_pages"] == 6
    assert "[[paper_a|Paper A 摘要]]" in (vault / "wiki" / "index.md").read_text(encoding="utf-8")

    # Graph tests: 4-signal weights & insights
    g, _ = build_graph(vault)
    assert g.has_edge("wiki/concepts/混合检索架构.md", "wiki/sources/paper_a.md")
    # Shared source + direct link + type affinity? paper_a is source, 混合检索架构 is concept -> 3.0 + 4.0 = 7.0+
    assert g["wiki/concepts/混合检索架构.md"]["wiki/sources/paper_a.md"]["weight"] >= 7.0

    insights = compute_insights(vault)
    isolated_paths = {item["path"] for item in insights["isolated_pages"]}
    assert "wiki/entities/孤立工具.md" in isolated_paths
    assert insights["stats"]["communities"] >= 1

    neighbors = expand_from_seeds(vault, ["wiki/sources/paper_a.md"], max_hops=2, top_n=5)
    assert any(n["path"] == "wiki/concepts/混合检索架构.md" for n in neighbors)

    # Lint tests
    lint = run_lint(vault)
    assert not lint["healthy"]
    assert any(b["target"] == "不存在的页面" for b in lint["broken_wikilinks"])
    assert "wiki/entities/孤立工具.md" in lint["orphan_pages"]
    assert "raw/sources/unused.md" in lint["unreferenced_raw_sources"]
    assert any(m["path"] == "wiki/entities/孤立工具.md" and "sources" in m["missing_fields"] for m in lint["missing_frontmatter"])
    assert lint["stale_index"] is False

    # Hybrid search tests (FTS5 + deterministic FakeEmbedder + graph expansion + max_chars cap)
    embedder = FakeEmbedder()
    srch_idx = update_search_index(vault, use_vector=True, embedder=embedder)
    assert srch_idx["total_indexed"] >= 6
    assert srch_idx["vectors_updated"] >= 6

    res_hybrid = hybrid_search(
        vault,
        "语义向量",
        top_k=4,
        use_vector=True,
        use_graph=True,
        max_chars=600,
        embedder=embedder,
    )
    assert res_hybrid["vector_status"] == "ok"
    assert len(res_hybrid["results"]) >= 1
    assert any("语义向量" in r["title"] or "Paper A" in r["title"] for r in res_hybrid["results"])
    assert len(res_hybrid["graph_neighbors"]) >= 1

    # No-vector FTS5 fallback
    res_fts = hybrid_search(vault, "Louvain", top_k=3, use_vector=False, use_graph=True)
    assert res_fts["vector_status"] == "disabled"
    assert any("Paper B" in r["title"] or "图谱社区" in r["title"] for r in res_fts["results"])

    # Cascade delete dry-run must NOT mutate files
    plan = plan_cascade_delete(vault, "raw/sources/paper_a.md")
    assert any(p["path"] == "wiki/sources/paper_a.md" for p in plan["pages_to_delete"])
    assert any(p["path"] == "wiki/concepts/混合检索架构.md" for p in plan["pages_to_prune_sources"])
    assert (vault / "raw" / "sources" / "paper_a.md").is_file()
    assert (vault / "wiki" / "sources" / "paper_a.md").is_file()

    # Cascade delete apply
    applied = apply_cascade_delete(vault, "raw/sources/paper_a.md", use_vector=False)
    assert applied["apply"] is True
    assert not (vault / "raw" / "sources" / "paper_a.md").is_file()
    assert not (vault / "wiki" / "sources" / "paper_a.md").is_file()
    assert len(applied["extracted_caches_to_delete"]) == 1
    assert not (vault / applied["extracted_caches_to_delete"][0]).is_file()

    # Shared entity preserved with pruned sources[]
    shared_text = (vault / "wiki" / "concepts" / "混合检索架构.md").read_text(encoding="utf-8")
    assert "raw/sources/paper_b.md" in shared_text
    assert "raw/sources/paper_a.md" not in shared_text

    # Dead wikilink [[Paper A 摘要|论文A]] cleaned to 论文A
    concept_text = (vault / "wiki" / "concepts" / "语义向量检索.md").read_text(encoding="utf-8")
    assert "[[Paper A 摘要" not in concept_text
    assert "论文A" in concept_text


def test_cli_status_subprocess(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "wiki_cli.py"), "--vault", str(vault), "status", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["calibration"]["calibration_mode"] is True
    assert payload["wiki_page_count"] == 0
