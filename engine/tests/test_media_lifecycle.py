"""Production tests for Caption-First media lifecycle, lint checks, and cascade media deletion."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pymupdf as fitz
import pytest
from PIL import Image, ImageDraw

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cascade_delete import apply_cascade_delete, plan_cascade_delete
from ingest_extract import extract_file
from lint_engine import run_lint
from media_manager import is_decorative_image, persist_image_file, persist_pdf_figure
from vault_ops import rebuild_index, render_frontmatter, write_text_atomic


def _make_vault(tmp_path: Path) -> Path:
    v = tmp_path / "vault"
    for d in ("inbox", "raw/sources", "raw/extracted", "wiki/sources", "wiki/concepts", "wiki/media"):
        (v / d).mkdir(parents=True, exist_ok=True)
    (v / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (v / "wiki" / "PURPOSE.md").write_text("# PURPOSE\n", encoding="utf-8")
    return v


def test_extract_isolation_decorative_filter_and_pdf_figure_persist(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)

    # Create a tiny decorative badge (53x57) and a real diagram (700x360) inside a PDF
    tiny_png = tmp_path / "badge.png"
    Image.new("RGB", (53, 57), "red").save(tiny_png)
    assert is_decorative_image(tiny_png)[0] is True

    res_tiny = persist_image_file(
        tiny_png, v, source_rel="raw/sources/doc.pdf", target_dir_name="doc", dest_filename="badge.png"
    )
    assert res_tiny["persisted"] is False

    big_png = tmp_path / "diagram.png"
    im = Image.new("RGB", (700, 360), "white")
    dr = ImageDraw.Draw(im)
    dr.rectangle([20, 20, 680, 340], outline="black", width=4)
    dr.line([100, 180, 600, 180], fill="blue", width=5)
    im.save(big_png)

    pdf_path = v / "raw" / "sources" / "flow.pdf"
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "Clinical Flowchart Page")
    pg.insert_image(fitz.Rect(72, 120, 520, 350), filename=str(big_png))
    doc.save(str(pdf_path))
    doc.close()

    # Extract does NOT dump images to wiki/media/, and render_pages goes to runtime/review-renders/
    ext = extract_file(pdf_path, v, use_ocr=False, render_pages=[1])
    assert ext["media_files"] == []
    assert 1 in ext["detected_figure_pages"]
    assert not list((v / "wiki" / "media").rglob("*"))
    assert len(ext["rendered_pages"]) == 1
    assert "review-renders" in ext["rendered_pages"][0]

    # Persist figure via CLI media persist (200 DPI adaptive WebP)
    proc = subprocess.run(
        [
            sys.executable, str(SCRIPTS_DIR / "wiki_cli.py"), "--vault", str(v),
            "media", "persist", str(pdf_path),
            "--page", "1", "--source", "raw/sources/flow.pdf",
            "--name", "fig1_flow.webp", "--json",
        ],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    persisted = json.loads(proc.stdout)
    assert persisted["persisted"] is True
    assert persisted["media_path"].endswith(".webp")
    assert persisted["size_kb"] < 300


def test_sha256_dedup_lint_orphan_and_cascade_media_delete(tmp_path: Path) -> None:
    v = _make_vault(tmp_path)
    (v / "raw" / "sources" / "a.pdf").write_text("a", encoding="utf-8")
    (v / "raw" / "sources" / "b.pdf").write_text("b", encoding="utf-8")

    # Shared figure + exclusive figure
    shared_img = tmp_path / "shared.png"
    im1 = Image.new("RGB", (600, 300), "white")
    ImageDraw.Draw(im1).rectangle([10, 10, 590, 290], outline="black", width=3)
    im1.save(shared_img)

    excl_img = tmp_path / "excl.png"
    im2 = Image.new("RGB", (600, 300), "white")
    ImageDraw.Draw(im2).ellipse([20, 20, 580, 280], outline="green", width=3)
    im2.save(excl_img)

    r_s1 = persist_image_file(shared_img, v, source_rel="raw/sources/a.pdf", target_dir_name="a", dest_filename="shared.png")
    r_s2 = persist_image_file(shared_img, v, source_rel="raw/sources/b.pdf", target_dir_name="b", dest_filename="shared_dup.png")
    assert r_s1["persisted"] is True
    assert r_s2["deduplicated"] is True and r_s2["media_path"] == r_s1["media_path"]

    r_ex = persist_image_file(excl_img, v, source_rel="raw/sources/a.pdf", target_dir_name="a", dest_filename="excl.png")
    assert r_ex["persisted"] is True

    # Create an unreferenced orphan image & verify lint catches it
    orphan_file = v / "wiki" / "media" / "orphan" / "unused_badge.png"
    orphan_file.parent.mkdir(parents=True, exist_ok=True)
    im1.save(orphan_file)

    def write_pg(rel: str, title: str, ptype: str, srcs: list[str], body: str) -> None:
        meta = {
            "title": title, "type": ptype, "status": "mature",
            "created": "2026-12-13", "updated": "2026-12-13",
            "tags": ["领域/测试"], "sources": srcs, "aliases": [], "summary": title,
        }
        write_text_atomic(v / rel, render_frontmatter(meta, body))

    write_pg(
        "wiki/sources/a.md", "Source A", "source", ["raw/sources/a.pdf"],
        f"图说：A 独占临床决策流程示意。\n![[{r_ex['wikilink']}]]\n\n关联 [[Shared Concept]]。\n",
    )
    write_pg(
        "wiki/sources/b.md", "Source B", "source", ["raw/sources/b.pdf"],
        "参考 [[Shared Concept]]。\n",
    )
    write_pg(
        "wiki/concepts/shared.md", "Shared Concept", "concept", ["raw/sources/a.pdf", "raw/sources/b.pdf"],
        f"图说：跨来源共享流程图结构与节点。\n![[{r_s1['wikilink']}]]\n\n参见 [[Source B]]。\n",
    )
    rebuild_index(v)

    lint_with_orphan = run_lint(v)
    assert lint_with_orphan["healthy"] is False
    assert "wiki/media/orphan/unused_badge.png" in lint_with_orphan["orphan_media"]

    orphan_file.unlink()
    orphan_file.parent.rmdir()
    assert run_lint(v)["healthy"] is True

    # Cascade delete a.pdf: excl.png deleted (+ empty folder), shared.png retained!
    plan = plan_cascade_delete(v, "raw/sources/a.pdf")
    assert r_ex["media_path"] in plan["media_to_delete"]
    assert r_s1["media_path"] in plan["media_retained_shared"]

    applied = apply_cascade_delete(v, "raw/sources/a.pdf", use_vector=False)
    assert r_ex["media_path"] in applied["deleted_media"]
    assert not (v / r_ex["media_path"]).exists()
    assert (v / r_s1["media_path"]).is_file()
    lint_after = run_lint(v)
    assert lint_after["healthy"] is True
    assert lint_after["orphan_media"] == []
    assert lint_after["broken_embeds"] == []


def test_media_path_bounds_collision_safe_manifest_wipe_and_dual_link_lint(tmp_path: Path) -> None:
    """L2/L4/L6/L7: Traversal blocked, name collision preserved, manifest-less dedup, cache render isolation, dual-link lint."""
    from vault_ops import manifest_path, parse_frontmatter

    v = _make_vault(tmp_path)
    (v / "raw" / "sources" / "doc.pdf").write_text("pdf", encoding="utf-8")

    img1 = tmp_path / "img1.png"
    im1 = Image.new("RGB", (400, 240), "white")
    ImageDraw.Draw(im1).rectangle([10, 10, 390, 230], outline="black", width=3)
    im1.save(img1)

    img2 = tmp_path / "img2.png"
    im2 = Image.new("RGB", (400, 240), "white")
    ImageDraw.Draw(im2).ellipse([10, 10, 390, 230], outline="red", width=3)
    im2.save(img2)

    # L2: reject path traversal in dir_name or dest_filename
    with pytest.raises(ValueError):
        persist_image_file(img1, v, source_rel="raw/sources/doc.pdf", target_dir_name="../../raw", dest_filename="a.png")
    with pytest.raises(ValueError):
        persist_image_file(img1, v, source_rel="raw/sources/doc.pdf", target_dir_name="doc", dest_filename="../evil.png")

    # L2: colliding filename with different SHA must NOT silently overwrite
    r1 = persist_image_file(img1, v, source_rel="raw/sources/doc.pdf", target_dir_name="doc", dest_filename="fig.png")
    r2 = persist_image_file(img2, v, source_rel="raw/sources/doc.pdf", target_dir_name="doc", dest_filename="fig.png")
    assert r1["persisted"] is True and r2["persisted"] is True
    assert r1["media_path"] != r2["media_path"]
    assert (v / r1["media_path"]).is_file() and (v / r2["media_path"]).is_file()

    # L4: wiped manifest still deduplicates against wiki/media/ on disk
    manifest_path(v).unlink()
    r1_dup = persist_image_file(img1, v, source_rel="raw/sources/doc.pdf", target_dir_name="doc", dest_filename="fig_again.png")
    assert r1_dup["deduplicated"] is True
    assert r1_dup["media_path"] == r1["media_path"]

    # L6: render_pages on already-cached PDF hits cache & does not write host paths to extracted frontmatter
    pdf_path = v / "raw" / "sources" / "flow2.pdf"
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 72), "Flowchart text enough to avoid OCR fallback here 1234567890")
    pg.insert_image(fitz.Rect(72, 120, 360, 260), filename=str(img1))
    doc.save(str(pdf_path))
    doc.close()

    ext_first = extract_file(pdf_path, v, use_ocr=False)
    assert ext_first["cache_hit"] is False
    ext_second = extract_file(pdf_path, v, use_ocr=False, render_pages=[1])
    assert ext_second["cache_hit"] is True
    assert len(ext_second["rendered_pages"]) == 1
    ext_meta, _ = parse_frontmatter((v / ext_second["extracted_path"]).read_text(encoding="utf-8"))
    assert "rendered_pages" not in ext_meta

    # L7: page referencing BOTH [[wikilink]] and ![[embed]] for same media passes lint without orphan_media false positive
    body = (
        f"查看图 [[{r1['wikilink']}]] 与 [[{r2['wikilink']}]]。\n\n"
        f"图说一：流程结构详细说明文字超过二十字。\n![[{r1['wikilink']}]]\n\n"
        f"图说二：对照分支详细说明文字超过二十字。\n![[{r2['wikilink']}]]\n"
    )
    write_text_atomic(
        v / "wiki" / "concepts" / "fig_page.md",
        render_frontmatter(
            {
                "title": "图片双引用测试", "type": "concept", "status": "mature",
                "created": "2026-12-13", "updated": "2026-12-13",
                "tags": ["领域/测试"], "sources": ["raw/sources/doc.pdf", "raw/sources/flow2.pdf"], "aliases": [], "summary": "双引用测试",
            },
            body + "\n参见 [[Flow2 Source]]。\n",
        ),
    )
    write_text_atomic(
        v / "wiki" / "sources" / "flow2.md",
        render_frontmatter(
            {
                "title": "Flow2 Source", "type": "source", "status": "mature",
                "created": "2026-12-13", "updated": "2026-12-13",
                "tags": ["领域/测试"], "sources": ["raw/sources/flow2.pdf"], "aliases": [], "summary": "Flow2",
            },
            "关联 [[图片双引用测试]]。\n",
        ),
    )
    rebuild_index(v)
    lint_res = run_lint(v)
    assert lint_res["healthy"] is True, lint_res
    assert lint_res["orphan_media"] == []
    assert lint_res["captionless_embeds"] == []
