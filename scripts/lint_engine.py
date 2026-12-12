"""Deterministic vault health linter: broken wikilinks, orphans, frontmatter, unreferenced raw sources, index staleness."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from vault_ops import (
    extract_wikilinks,
    iter_content_wiki_pages,
    parse_frontmatter,
    read_text_utf8,
    rel_posix,
)

REQUIRED_BASE_FIELDS = ("title", "type", "updated")


def run_lint(vault: Path) -> dict[str, Any]:
    """Run deterministic health checks across wiki/ and raw/sources/."""
    pages = iter_content_wiki_pages(vault)
    lookup: dict[str, str] = {}
    page_records: list[dict[str, Any]] = []

    for page in pages:
        rel = rel_posix(page, vault)
        text = read_text_utf8(page)
        meta, body = parse_frontmatter(text)
        title = str(meta.get("title") or "").strip()
        aliases = meta.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        for key in (page.stem, title, *[str(a) for a in aliases]):
            k = key.strip().lower()
            if k and k not in lookup:
                lookup[k] = rel
        page_records.append({
            "path": rel,
            "stem": page.stem,
            "meta": meta,
            "body": body,
            "links": extract_wikilinks(body),
            "embeds": [
                lnk for lnk in extract_wikilinks(body, include_embeds=True)
                if lnk not in extract_wikilinks(body, include_embeds=False)
            ],
        })

    # Collect known media files so ![[img.png]] / [[img.png]] to wiki/media doesn't false-positive
    media_names: set[str] = set()
    media_dir = vault / "wiki" / "media"
    if media_dir.is_dir():
        for mf in media_dir.rglob("*"):
            if mf.is_file() and mf.name != ".gitkeep":
                media_names.add(mf.name.lower())
                media_names.add(rel_posix(mf, media_dir).lower())

    in_degree: dict[str, int] = {r["path"]: 0 for r in page_records}
    out_degree: dict[str, int] = {r["path"]: 0 for r in page_records}
    broken_wikilinks: list[dict[str, str]] = []
    missing_frontmatter: list[dict[str, Any]] = []
    referenced_sources: set[str] = set()

    for rec in page_records:
        src_path = rec["path"]
        meta = rec["meta"]
        missing = [f for f in REQUIRED_BASE_FIELDS if not str(meta.get(f) or "").strip()]
        ptype = str(meta.get("type") or "").strip().lower()
        sources_val = meta.get("sources")
        if ptype != "query":
            if not isinstance(sources_val, list) or not [s for s in sources_val if str(s).strip()]:
                missing.append("sources")
        if missing:
            missing_frontmatter.append({"path": src_path, "missing_fields": missing})

        if isinstance(sources_val, list):
            for s in sources_val:
                s_norm = str(s).strip().replace("\\", "/")
                if s_norm:
                    referenced_sources.add(s_norm)

        for target in rec["links"]:
            t_lower = target.strip().lower()
            t_stem = Path(target).stem.strip().lower()
            resolved = lookup.get(t_lower) or lookup.get(t_stem)
            if resolved:
                if resolved != src_path:
                    out_degree[src_path] += 1
                    in_degree[resolved] += 1
            elif t_lower not in media_names and Path(target).name.lower() not in media_names:
                broken_wikilinks.append({"source": src_path, "target": target})

    orphan_pages = [
        rec["path"]
        for rec in page_records
        if in_degree[rec["path"]] == 0 and out_degree[rec["path"]] == 0
    ]

    raw_sources_dir = vault / "raw" / "sources"
    unreferenced_raw_sources: list[str] = []
    if raw_sources_dir.is_dir():
        for raw_file in sorted(raw_sources_dir.rglob("*")):
            if raw_file.is_file() and raw_file.name != ".gitkeep":
                rel_raw = rel_posix(raw_file, vault)
                if rel_raw not in referenced_sources:
                    unreferenced_raw_sources.append(rel_raw)

    # Check index.md staleness
    index_path = vault / "wiki" / "index.md"
    stale_index = False
    if not index_path.is_file():
        stale_index = True
    else:
        index_links = {
            Path(lnk).stem.strip().lower()
            for lnk in extract_wikilinks(read_text_utf8(index_path))
        }
        actual_stems = {rec["stem"].lower() for rec in page_records}
        if index_links != actual_stems:
            stale_index = True

    issue_count = (
        len(broken_wikilinks)
        + len(orphan_pages)
        + len(missing_frontmatter)
        + len(unreferenced_raw_sources)
        + (1 if stale_index else 0)
    )

    return {
        "healthy": issue_count == 0,
        "issue_count": issue_count,
        "total_wiki_pages": len(page_records),
        "broken_wikilinks": broken_wikilinks,
        "orphan_pages": orphan_pages,
        "missing_frontmatter": missing_frontmatter,
        "unreferenced_raw_sources": unreferenced_raw_sources,
        "stale_index": stale_index,
    }
