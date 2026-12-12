"""Local multi-format document extraction into clean cached Markdown.

Supports PDF (pymupdf4llm + RapidOCR fallback + optional local MinerU),
DOCX, PPTX, XLSX/XLS/ODS, EPUB/MOBI, Images, Video/Audio, Markdown/TXT/HTML.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import warnings
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from PIL import Image

from vault_ops import (
    now_iso_local,
    parse_frontmatter,
    read_text_utf8,
    rel_posix,
    render_frontmatter,
    sha256_file,
    write_text_atomic,
)

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg", ".tif", ".tiff"}
MEDIA_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".mp3", ".wav", ".m4a", ".flac", ".ogg"}
TEXT_EXTS = {".md", ".markdown", ".txt", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml"}
HTML_EXTS = {".html", ".htm"}

_RAPID_OCR_INSTANCE: Any = None


def _safe_slug(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\s]+', "-", name.strip()).strip("-")
    return cleaned[:60] or "doc"


def _get_rapidocr() -> Any:
    """Lazily initialize RapidOCR once per process."""
    global _RAPID_OCR_INSTANCE
    if _RAPID_OCR_INSTANCE is not None:
        return _RAPID_OCR_INSTANCE
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore

        _RAPID_OCR_INSTANCE = RapidOCR()
        return _RAPID_OCR_INSTANCE
    except ImportError:
        from rapidocr import RapidOCR  # type: ignore

        _RAPID_OCR_INSTANCE = RapidOCR()
        return _RAPID_OCR_INSTANCE


def _run_rapidocr_bytes(img_bytes: bytes) -> str:
    """Run local ONNX RapidOCR on PNG/JPEG image bytes."""
    import numpy as np
    from io import BytesIO

    ocr = _get_rapidocr()
    with Image.open(BytesIO(img_bytes)) as im:
        arr = np.array(im.convert("RGB"))
    result, _ = ocr(arr)
    if not result:
        return ""
    lines = [str(item[1]).strip() for item in result if len(item) >= 2 and str(item[1]).strip()]
    return "\n".join(lines)


def _extract_pdf_pymupdf(
    path: Path,
    vault: Path,
    slug: str,
    use_ocr: bool,
    render_pages: list[int] | None,
) -> tuple[str, dict[str, Any]]:
    import pymupdf as fitz
    import pymupdf4llm

    media_dir = vault / "wiki" / "media" / slug
    media_dir.mkdir(parents=True, exist_ok=True)

    md_text = pymupdf4llm.to_markdown(
        str(path),
        write_images=True,
        image_path=str(media_dir),
        image_format="png",
    )

    doc = fitz.open(str(path))
    ocr_pages: list[int] = []
    ocr_sections: list[str] = []
    rendered_files: list[str] = []

    try:
        if use_ocr:
            for idx in range(len(doc)):
                page = doc[idx]
                plain = re.sub(r"\s+", "", page.get_text("text") or "")
                has_visuals = bool(page.get_images(full=True) or page.get_drawings())
                if len(plain) < 30 and has_visuals:
                    pix = page.get_pixmap(dpi=180)
                    ocr_text = _run_rapidocr_bytes(pix.tobytes("png"))
                    if ocr_text:
                        page_no = idx + 1
                        ocr_pages.append(page_no)
                        ocr_sections.append(
                            f"### 第 {page_no} 页 OCR 识别内容\n<!-- OCR page {page_no} -->\n\n{ocr_text}"
                        )

        if render_pages:
            for page_no in render_pages:
                if 1 <= page_no <= len(doc):
                    pix = doc[page_no - 1].get_pixmap(dpi=180)
                    out_png = media_dir / f"page-{page_no}.png"
                    pix.save(str(out_png))
                    rendered_files.append(rel_posix(out_png, vault))
    finally:
        page_count = len(doc)
        doc.close()

    if ocr_sections:
        md_text = md_text.rstrip() + "\n\n## 本地 RapidOCR 补充识别\n\n" + "\n\n".join(ocr_sections)

    extracted_images = [
        rel_posix(p, vault) for p in sorted(media_dir.glob("*")) if p.is_file()
    ]
    if not extracted_images and media_dir.exists():
        media_dir.rmdir()

    return md_text, {
        "extractor": "pymupdf4llm+rapidocr" if ocr_pages else "pymupdf4llm",
        "page_count": page_count,
        "ocr_pages": ocr_pages,
        "media_files": extracted_images,
        "rendered_pages": rendered_files,
    }


def _extract_pdf_mineru(path: Path, vault: Path, slug: str) -> tuple[str, dict[str, Any]]:
    mineru_bin = shutil.which("mineru")
    if not mineru_bin:
        raise RuntimeError(
            "未检测到本地 `mineru` 命令。如需启用 MinerU，请运行 `uv sync --extra mineru`，"
            "或改用默认 `--pdf-backend auto`（pymupdf4llm + RapidOCR）。"
        )

    with tempfile.TemporaryDirectory(prefix="mineru_") as tmp_dir:
        proc = subprocess.run(
            [mineru_bin, "-p", str(path), "-o", tmp_dir, "-b", "pipeline"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"MinerU 执行失败（exit {proc.returncode}）：{proc.stderr.strip()}")

        md_files = sorted(Path(tmp_dir).rglob("*.md"))
        if not md_files:
            raise RuntimeError("MinerU 执行完成但未产出 Markdown 文件。")

        md_file = md_files[0]
        md_text = read_text_utf8(md_file)
        media_dir = vault / "wiki" / "media" / slug
        media_files: list[str] = []
        img_dir = md_file.parent / "images"
        if img_dir.is_dir():
            media_dir.mkdir(parents=True, exist_ok=True)
            for img in sorted(img_dir.iterdir()):
                if img.is_file():
                    dest = media_dir / img.name
                    shutil.copy2(img, dest)
                    media_files.append(rel_posix(dest, vault))
                    md_text = md_text.replace(f"images/{img.name}", f"[[{slug}/{img.name}]]")

        return md_text, {
            "extractor": "mineru-pipeline",
            "ocr_pages": [],
            "media_files": media_files,
            "rendered_pages": [],
        }


def _md_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    norm = [[str(c).replace("\n", " ").replace("|", "\\|").strip() for c in (r + [""] * (width - len(r)))] for r in rows]
    header = "| " + " | ".join(norm[0]) + " |"
    sep = "| " + " | ".join(["---"] * width) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm[1:]]
    return "\n".join([header, sep, *body])


def _extract_docx(path: Path) -> str:
    from docx import Document
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(str(path))
    blocks: list[str] = []
    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = para.text.strip()
            if not text:
                continue
            style = (para.style.name or "").lower() if para.style else ""
            if style.startswith("heading"):
                digits = "".join(ch for ch in style if ch.isdigit())
                level = min(6, max(1, int(digits))) if digits else 2
                blocks.append(f"{'#' * level} {text}")
            elif "list" in style or "bullet" in style:
                blocks.append(f"- {text}")
            else:
                runs_md: list[str] = []
                for run in para.runs:
                    rt = run.text
                    if not rt:
                        continue
                    if run.bold and rt.strip():
                        rt = f"**{rt.strip()}**"
                    elif run.italic and rt.strip():
                        rt = f"*{rt.strip()}*"
                    runs_md.append(rt)
                blocks.append("".join(runs_md).strip() or text)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
            t_md = _md_table(rows)
            if t_md:
                blocks.append(t_md)
    return "\n\n".join(blocks)


def _extract_pptx(path: Path) -> str:
    from pptx import Presentation

    prs = Presentation(str(path))
    slides_md: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = [f"## Slide {idx}"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    txt = p.text.strip()
                    if txt:
                        prefix = "  " * min(3, p.level) + "- " if p.level > 0 else ""
                        parts.append(f"{prefix}{txt}")
            if shape.has_table:
                rows = [[c.text.strip() for c in r.cells] for r in shape.table.rows]
                t_md = _md_table(rows)
                if t_md:
                    parts.append(t_md)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"> 演讲备注：{notes}")
        slides_md.append("\n\n".join(parts))
    return "\n\n---\n\n".join(slides_md)


def _extract_spreadsheet(path: Path) -> str:
    ext = path.suffix.lower()
    sheets_md: list[str] = []

    if ext == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
        try:
            for name in wb.sheetnames:
                ws = wb[name]
                rows = [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
                rows = [r for r in rows if any(c.strip() for c in r)]
                if rows:
                    sheets_md.append(f"## Sheet: {name}\n\n{_md_table(rows)}")
        finally:
            wb.close()
    elif ext == ".xls":
        import xlrd

        wb = xlrd.open_workbook(str(path))
        for sheet in wb.sheets():
            rows = [[str(sheet.cell_value(r, c)) for c in range(sheet.ncols)] for r in range(sheet.nrows)]
            rows = [r for r in rows if any(c.strip() for c in r)]
            if rows:
                sheets_md.append(f"## Sheet: {sheet.name}\n\n{_md_table(rows)}")
    elif ext == ".ods":
        from odf.opendocument import load
        from odf.table import Table, TableCell, TableRow
        from odf.teletype import extractText

        doc = load(str(path))
        for table in doc.spreadsheet.getElementsByType(Table):
            rows: list[list[str]] = []
            for tr in table.getElementsByType(TableRow):
                row_vals = [extractText(tc).strip() for tc in tr.getElementsByType(TableCell)]
                if any(row_vals):
                    rows.append(row_vals)
            if rows:
                tname = table.getAttribute("name") or "Sheet"
                sheets_md.append(f"## Sheet: {tname}\n\n{_md_table(rows)}")
    return "\n\n".join(sheets_md)


def _html_to_text(html_bytes_or_str: bytes | str) -> str:
    soup = BeautifulSoup(html_bytes_or_str, "html.parser")
    for tag in soup(["script", "style", "nav", "footer"]):
        tag.decompose()
    lines = [ln.strip() for ln in soup.get_text("\n").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _extract_ebook(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".epub":
        import ebooklib
        from ebooklib import epub

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            book = epub.read_epub(str(path))
        title_meta = book.get_metadata("DC", "title")
        book_title = title_meta[0][0] if title_meta else path.stem
        chapters: list[str] = [f"# {book_title}"]
        for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
            txt = _html_to_text(item.get_content())
            if txt.strip():
                chapters.append(txt)
        return "\n\n".join(chapters)

    import mobi

    tempdir, filepath = mobi.extract(str(path))
    try:
        extracted_path = Path(filepath)
        raw_content = extracted_path.read_bytes()
        if extracted_path.suffix.lower() in {".html", ".htm", ".xhtml"}:
            return _html_to_text(raw_content)
        return read_text_utf8(extracted_path)
    finally:
        shutil.rmtree(tempdir, ignore_errors=True)


def _extract_image(path: Path, vault: Path, use_ocr: bool) -> tuple[str, dict[str, Any]]:
    meta_lines = [f"# 图片资源：{path.name}", ""]
    if path.suffix.lower() == ".svg":
        meta_lines.append("- 格式：SVG 矢量图")
        meta_lines.append(f"- 大小：{path.stat().st_size} bytes")
        return "\n".join(meta_lines), {"extractor": "image-svg", "ocr_pages": []}

    with Image.open(path) as im:
        width, height = im.size
        fmt = im.format or path.suffix.lstrip(".").upper()
        mode = im.mode

    meta_lines.extend([
        f"- 格式：{fmt}（{mode}）",
        f"- 尺寸：{width} x {height}",
        f"- 大小：{path.stat().st_size} bytes",
        f"- 原文路径：`{rel_posix(path, vault)}`",
        "",
        "> 提示：如图片包含复杂图表，多模态 Agent 可直接读取原图进行语义分析。",
    ])
    if use_ocr:
        ocr_text = _run_rapidocr_bytes(path.read_bytes())
        if ocr_text:
            meta_lines.extend(["", "## 本地 RapidOCR 识别文字", "", ocr_text])
    return "\n".join(meta_lines), {"extractor": "pillow+rapidocr" if use_ocr else "pillow", "ocr_pages": []}


def _extract_media(path: Path, vault: Path) -> str:
    size_mb = path.stat().st_size / (1024 * 1024)
    return "\n".join([
        f"# 音视频资源：{path.name}",
        "",
        f"- 格式：{path.suffix.lstrip('.').upper()}",
        f"- 大小：{size_mb:.2f} MB（{path.stat().st_size} bytes）",
        f"- 路径：`{rel_posix(path, vault)}`",
        "",
        "> 当前为音视频元数据索引桩；如需自动转写字幕，后续可挂载本地 faster-whisper。",
    ])


def extract_file(
    path: Path,
    vault: Path,
    pdf_backend: str = "auto",
    use_ocr: bool = True,
    render_pages: list[int] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Extract a supported source file into raw/extracted/<stem>-<sha8>.md (with SHA-256 cache)."""
    src = path.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"待提取文件不存在：{src}")

    digest = sha256_file(src)
    slug = f"{_safe_slug(src.stem)}-{digest[:8]}"
    extracted_dir = vault / "raw" / "extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)
    cache_path = extracted_dir / f"{slug}.md"

    if cache_path.is_file() and not force and not render_pages:
        cached_text = read_text_utf8(cache_path)
        meta, body = parse_frontmatter(cached_text)
        char_count = int(meta.get("char_count", len(body)))
        return {
            "source_path": rel_posix(src, vault),
            "extracted_path": rel_posix(cache_path, vault),
            "sha256": digest,
            "cache_hit": True,
            "extractor": meta.get("extractor", "cached"),
            "char_count": char_count,
            "recommended_mode": "single_step" if char_count < 3000 else "two_step",
            "media_files": meta.get("media_files", []),
            "ocr_pages": meta.get("ocr_pages", []),
            "rendered_pages": meta.get("rendered_pages", []),
        }

    ext = src.suffix.lower()
    extra_meta: dict[str, Any] = {"ocr_pages": [], "media_files": [], "rendered_pages": []}

    if ext == ".pdf":
        if pdf_backend == "mineru":
            body, extra_meta = _extract_pdf_mineru(src, vault, slug)
        else:
            if pdf_backend == "auto" and shutil.which("mineru"):
                # Default still uses fast pymupdf4llm unless user explicitly selects mineru,
                # keeping extraction instant and predictable.
                pass
            body, extra_meta = _extract_pdf_pymupdf(src, vault, slug, use_ocr=use_ocr, render_pages=render_pages)
    elif ext == ".docx":
        body = _extract_docx(src)
        extra_meta["extractor"] = "python-docx"
    elif ext == ".pptx":
        body = _extract_pptx(src)
        extra_meta["extractor"] = "python-pptx"
    elif ext in {".xlsx", ".xls", ".ods"}:
        body = _extract_spreadsheet(src)
        extra_meta["extractor"] = f"spreadsheet({ext.lstrip('.')})"
    elif ext in {".epub", ".mobi"}:
        body = _extract_ebook(src)
        extra_meta["extractor"] = f"ebook({ext.lstrip('.')})"
    elif ext in IMAGE_EXTS:
        body, img_meta = _extract_image(src, vault, use_ocr=use_ocr)
        extra_meta.update(img_meta)
    elif ext in MEDIA_EXTS:
        body = _extract_media(src, vault)
        extra_meta["extractor"] = "media-stub"
    elif ext in HTML_EXTS:
        body = _html_to_text(read_text_utf8(src))
        extra_meta["extractor"] = "beautifulsoup4"
    elif ext in TEXT_EXTS or ext == "":
        body = read_text_utf8(src)
        extra_meta["extractor"] = "text-utf8"
    else:
        raise ValueError(f"暂不支持的文件格式：{ext or '<无扩展名>'}（{src.name}）")

    char_count = len(body)
    meta = {
        "source_file": rel_posix(src, vault),
        "sha256": digest,
        "format": ext.lstrip(".") or "text",
        "extractor": extra_meta.get("extractor", "unknown"),
        "char_count": char_count,
        "extracted_at": now_iso_local(),
        "ocr_pages": extra_meta.get("ocr_pages", []),
        "media_files": extra_meta.get("media_files", []),
        "rendered_pages": extra_meta.get("rendered_pages", []),
    }
    write_text_atomic(cache_path, render_frontmatter(meta, body))

    return {
        "source_path": meta["source_file"],
        "extracted_path": rel_posix(cache_path, vault),
        "sha256": digest,
        "cache_hit": False,
        "extractor": meta["extractor"],
        "char_count": char_count,
        "recommended_mode": "single_step" if char_count < 3000 else "two_step",
        "media_files": meta["media_files"],
        "ocr_pages": meta["ocr_pages"],
        "rendered_pages": meta["rendered_pages"],
    }
