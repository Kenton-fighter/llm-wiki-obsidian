"""Caption-First media lifecycle manager: decorative filtering, review-render isolation,
adaptive cropped WebP persistence, SHA-256 deduplication, and manifest tracking.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Any

import numpy as np
import pymupdf as fitz
from PIL import Image

from vault_ops import (
    _unique_destination,
    load_manifest,
    now_iso_local,
    rel_posix,
    resolve_runtime_dir,
    save_manifest,
    sha256_bytes,
    sha256_file,
)

DEFAULT_SOFT_WARN_KB = 300
DEFAULT_HARD_MAX_KB = 512


def is_decorative_image(path: Path, min_px: int = 100, min_bytes: int = 8192) -> tuple[bool, str]:
    """Return (True, reason) if image is too small / decorative (e.g., 53x57 badges or spacers)."""
    size_bytes = path.stat().st_size
    if path.suffix.lower() == ".svg":
        return False, ""
    with Image.open(path) as im:
        w, h = im.size
    if w < min_px and h < min_px:
        return True, f"dimensions {w}x{h} < {min_px}px"
    if size_bytes < min_bytes and (w < min_px or h < min_px):
        return True, f"size {size_bytes}B < {min_bytes}B and dim {w}x{h}"
    return False, ""


def render_page_for_review(
    pdf_path: Path,
    vault: Path,
    slug: str,
    render_pages: list[int],
    dpi: int = 180,
) -> list[str]:
    """Render specific PDF pages into runtime/review-renders/<slug>/ (NEVER into wiki/media/)."""
    rt_dir = resolve_runtime_dir(vault)
    out_dir = rt_dir / "review-renders" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    rendered: list[str] = []
    doc = fitz.open(str(pdf_path))
    try:
        for page_no in render_pages:
            if 1 <= page_no <= len(doc):
                pix = doc[page_no - 1].get_pixmap(dpi=dpi, alpha=False)
                out_png = out_dir / f"page-{page_no}.png"
                pix.save(str(out_png))
                try:
                    rendered.append(rel_posix(out_png, vault))
                except ValueError:
                    rendered.append(str(out_png))
    finally:
        doc.close()
    return rendered


def detect_crop_rect(page: fitz.Page, crop_mode: str = "auto", pad_pt: float = 10.0) -> tuple[fitz.Rect, str]:
    """Choose optimal crop region: image_bbox (+26pt bottom caption margin) or grayscale auto_trim."""
    if crop_mode == "full":
        return page.rect, "full"

    infos = [
        inf
        for inf in page.get_image_info(xrefs=True)
        if (inf.get("width", 0) >= 100 or inf.get("height", 0) >= 100)
    ]
    if crop_mode == "image_bbox" or (crop_mode == "auto" and infos):
        if infos:
            best = max(
                infos,
                key=lambda inf: (inf["bbox"][2] - inf["bbox"][0]) * (inf["bbox"][3] - inf["bbox"][1]),
            )
            r = fitz.Rect(best["bbox"])
            # Include nearby bottom caption (26pt) if not already covering full page
            rect = fitz.Rect(
                max(page.rect.x0, r.x0 - pad_pt),
                max(page.rect.y0, r.y0 - pad_pt),
                min(page.rect.x1, r.x1 + pad_pt),
                min(page.rect.y1, r.y1 + 26.0),
            )
            return rect, "image_bbox"

    pix = page.get_pixmap(dpi=72, colorspace=fitz.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    non_white = np.argwhere(arr < 245)
    if non_white.size == 0:
        return page.rect, "full"
    y0, x0 = non_white.min(axis=0)
    y1, x1 = non_white.max(axis=0)
    rect = fitz.Rect(
        max(page.rect.x0, float(x0) - pad_pt),
        max(page.rect.y0, float(y0) - pad_pt),
        min(page.rect.x1, float(x1) + pad_pt),
        min(page.rect.y1, float(y1) + pad_pt),
    )
    return rect, "auto_trim"


def _encode_image_bytes(im: Image.Image, fmt: str) -> tuple[bytes, str, str]:
    """Encode PIL Image into requested format; `auto` picks smaller of webp_q90 and webp_lossless."""
    if fmt == "png":
        buf = BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "png", ".png"
    if fmt == "webp_lossless":
        buf = BytesIO()
        im.save(buf, format="WEBP", lossless=True, method=4)
        return buf.getvalue(), "webp_lossless", ".webp"
    if fmt == "webp_q90":
        buf = BytesIO()
        im.save(buf, format="WEBP", quality=90, method=4)
        return buf.getvalue(), "webp_q90", ".webp"
    if fmt == "auto":
        b_lossless = BytesIO()
        im.save(b_lossless, format="WEBP", lossless=True, method=4)
        b_q90 = BytesIO()
        im.save(b_q90, format="WEBP", quality=90, method=4)
        v_l = b_lossless.getvalue()
        v_q = b_q90.getvalue()
        if len(v_l) <= len(v_q):
            return v_l, "webp_lossless", ".webp"
        return v_q, "webp_q90", ".webp"
    raise ValueError(f"不支持的图片输出格式：{fmt}")


def _register_media_bytes(
    data: bytes,
    vault: Path,
    *,
    source_rel: str,
    target_dir_name: str,
    dest_filename: str,
    width: int,
    height: int,
    fmt_used: str,
    dpi: int | None,
    crop_mode: str,
    page_no: int | None,
    soft_warn_kb: int,
    hard_max_kb: int,
) -> dict[str, Any]:
    size_kb = len(data) / 1024.0
    if size_kb > hard_max_kb:
        raise ValueError(f"单图体积超硬上限：{size_kb:.1f} KB > {hard_max_kb} KB（{dest_filename}）")

    warnings: list[str] = []
    if size_kb > soft_warn_kb:
        warnings.append(f"单图体积超过软告警阈值：{size_kb:.1f} KB > {soft_warn_kb} KB")

    media_root = (vault / "wiki" / "media").resolve()
    dir_norm = target_dir_name.strip().replace("\\", "/")
    dir_rel = Path(dir_norm)
    if (
        not dir_norm
        or dir_norm.startswith("/")
        or dir_rel.is_absolute()
        or ".." in dir_rel.parts
    ):
        raise ValueError(f"安全拒绝：非法的媒体子目录名（禁止绝对路径或目录穿越）：{target_dir_name}")

    fname_clean = dest_filename.strip()
    if (
        "/" in fname_clean
        or "\\" in fname_clean
        or fname_clean in ("", ".", "..")
        or Path(fname_clean).name != fname_clean
    ):
        raise ValueError(f"安全拒绝：非法的媒体文件名：{dest_filename}")

    dest_dir = (media_root / dir_rel).resolve()
    raw_dest = (dest_dir / fname_clean).resolve()
    if not dest_dir.is_relative_to(media_root) or raw_dest.parent != dest_dir:
        raise ValueError(f"安全拒绝：媒体目标路径越界：{target_dir_name}/{dest_filename}")

    digest = sha256_bytes(data)
    manifest = load_manifest(vault)
    media_map: dict[str, Any] = manifest.setdefault("media", {})

    for existing_rel, info in list(media_map.items()):
        if info.get("sha256") == digest and (vault / existing_rel).is_file():
            srcs = set(info.get("sources") or [])
            srcs.add(source_rel)
            info["sources"] = sorted(srcs)
            save_manifest(vault, manifest)
            return {
                "persisted": False,
                "deduplicated": True,
                "media_path": existing_rel,
                "wikilink": existing_rel.removeprefix("wiki/media/"),
                "sha256": digest,
                "size_kb": round(size_kb, 2),
                "width": width,
                "height": height,
                "format": fmt_used,
                "warnings": warnings,
            }

    # Disk SHA-256 fallback deduplication when manifest.json was wiped/rebuilt on another machine
    if media_root.is_dir():
        for mf in sorted(media_root.rglob("*")):
            if not mf.is_file() or mf.name == ".gitkeep":
                continue
            if sha256_file(mf) == digest:
                existing_rel = rel_posix(mf, vault)
                entry = media_map.get(existing_rel) or {
                    "sha256": digest,
                    "size_bytes": mf.stat().st_size,
                    "width": width,
                    "height": height,
                    "format": fmt_used,
                    "dpi": dpi,
                    "crop_mode": crop_mode,
                    "page": page_no,
                    "sources": [],
                    "persisted_at": now_iso_local(),
                }
                srcs = set(entry.get("sources") or [])
                srcs.add(source_rel)
                entry["sources"] = sorted(srcs)
                media_map[existing_rel] = entry
                save_manifest(vault, manifest)
                return {
                    "persisted": False,
                    "deduplicated": True,
                    "media_path": existing_rel,
                    "wikilink": existing_rel.removeprefix("wiki/media/"),
                    "sha256": digest,
                    "size_kb": round(size_kb, 2),
                    "width": width,
                    "height": height,
                    "format": fmt_used,
                    "warnings": warnings,
                }

    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _unique_destination(raw_dest)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_media_", suffix=dest.suffix or ".bin", dir=str(dest_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    rel_dest = rel_posix(dest, vault)
    media_map[rel_dest] = {
        "sha256": digest,
        "size_bytes": len(data),
        "width": width,
        "height": height,
        "format": fmt_used,
        "dpi": dpi,
        "crop_mode": crop_mode,
        "page": page_no,
        "sources": [source_rel],
        "persisted_at": now_iso_local(),
    }
    save_manifest(vault, manifest)
    return {
        "persisted": True,
        "deduplicated": False,
        "media_path": rel_dest,
        "wikilink": rel_dest.removeprefix("wiki/media/"),
        "sha256": digest,
        "size_kb": round(size_kb, 2),
        "width": width,
        "height": height,
        "format": fmt_used,
        "warnings": warnings,
    }


def persist_pdf_figure(
    pdf_path: Path,
    vault: Path,
    *,
    page_no: int,
    dest_name: str,
    source_rel: str,
    target_dir_name: str,
    crop_mode: str = "auto",
    dpi: int = 200,
    fmt: str = "auto",
    soft_warn_kb: int = DEFAULT_SOFT_WARN_KB,
    hard_max_kb: int = DEFAULT_HARD_MAX_KB,
) -> dict[str, Any]:
    """Crop, encode, deduplicate, and persist an important PDF figure into wiki/media/."""
    doc = fitz.open(str(pdf_path))
    try:
        if page_no < 1 or page_no > len(doc):
            raise ValueError(f"页码越界：{page_no}（共 {len(doc)} 页）")
        page = doc[page_no - 1]
        rect, used_crop = detect_crop_rect(page, crop_mode=crop_mode)
        pix = page.get_pixmap(dpi=dpi, clip=rect, alpha=False)
        im = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    finally:
        doc.close()

    data, used_fmt, ext = _encode_image_bytes(im, fmt)
    stem = Path(dest_name).stem
    final_name = f"{stem}{ext}"
    return _register_media_bytes(
        data,
        vault,
        source_rel=source_rel,
        target_dir_name=target_dir_name,
        dest_filename=final_name,
        width=pix.width,
        height=pix.height,
        fmt_used=used_fmt,
        dpi=dpi,
        crop_mode=used_crop,
        page_no=page_no,
        soft_warn_kb=soft_warn_kb,
        hard_max_kb=hard_max_kb,
    )


def persist_image_file(
    src_img: Path,
    vault: Path,
    *,
    source_rel: str,
    target_dir_name: str,
    dest_filename: str,
    soft_warn_kb: int = DEFAULT_SOFT_WARN_KB,
    hard_max_kb: int = DEFAULT_HARD_MAX_KB,
) -> dict[str, Any]:
    """Persist an existing standalone image into wiki/media/ with decorative filter & SHA-256 dedup."""
    dec, reason = is_decorative_image(src_img)
    if dec:
        return {"persisted": False, "skipped_reason": f"decorative:{reason}"}

    if src_img.suffix.lower() == ".svg":
        data = src_img.read_bytes()
        return _register_media_bytes(
            data,
            vault,
            source_rel=source_rel,
            target_dir_name=target_dir_name,
            dest_filename=dest_filename,
            width=0,
            height=0,
            fmt_used="svg",
            dpi=None,
            crop_mode="native",
            page_no=None,
            soft_warn_kb=soft_warn_kb,
            hard_max_kb=hard_max_kb,
        )

    with Image.open(src_img) as im:
        w, h = im.size
        fmt_used = (im.format or src_img.suffix.lstrip(".")).lower()
    return _register_media_bytes(
        src_img.read_bytes(),
        vault,
        source_rel=source_rel,
        target_dir_name=target_dir_name,
        dest_filename=dest_filename,
        width=w,
        height=h,
        fmt_used=fmt_used,
        dpi=None,
        crop_mode="native",
        page_no=None,
        soft_warn_kb=soft_warn_kb,
        hard_max_kb=hard_max_kb,
    )
