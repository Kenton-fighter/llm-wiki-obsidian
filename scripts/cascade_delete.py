"""Safe cascade deletion for raw sources: 3-way matching, shared entity preservation, and dead wikilink cleanup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from search_engine import update_search_index
from vault_ops import (
    iter_content_wiki_pages,
    load_manifest,
    parse_frontmatter,
    read_text_utf8,
    rebuild_index,
    rel_posix,
    render_frontmatter,
    save_manifest,
    sha256_file,
    write_text_atomic,
)

_WIKILINK_TOKEN_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")


def _normalize_rel_source(vault: Path, source_path: str) -> str:
    candidate = Path(source_path)
    if candidate.is_absolute():
        return rel_posix(candidate, vault)
    norm = source_path.strip().replace("\\", "/").lstrip("./")
    if not norm.startswith("raw/sources/"):
        maybe = vault / "raw" / "sources" / norm
        if maybe.exists():
            return rel_posix(maybe, vault)
    return norm


def _clean_dead_wikilinks(body: str, dead_names: set[str]) -> tuple[str, int]:
    """Replace [[DeadTarget|Alias]] -> Alias and [[DeadTarget]] -> DeadTarget outside fenced code."""
    dead_lower = {name.lower() for name in dead_names}
    replacements = 0
    lines = body.splitlines(keepends=True)
    in_fence = False
    out_lines: list[str] = []

    def _replace_match(m: re.Match[str]) -> str:
        nonlocal replacements
        inner = m.group(1)
        if "|" in inner:
            target_part, alias_part = inner.split("|", 1)
        else:
            target_part, alias_part = inner, ""
        base = target_part.split("#", 1)[0].strip()
        stem = Path(base).stem.lower()
        if base.lower() in dead_lower or stem in dead_lower:
            replacements += 1
            return alias_part.strip() or base
        return m.group(0)

    for ln in lines:
        stripped = ln.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            out_lines.append(ln)
            continue
        if in_fence:
            out_lines.append(ln)
            continue
        out_lines.append(_WIKILINK_TOKEN_RE.sub(_replace_match, ln))

    return "".join(out_lines), replacements


def _find_extracted_caches(vault: Path, raw_rel: str, raw_sha: str | None) -> list[str]:
    extracted_dir = vault / "raw" / "extracted"
    if not extracted_dir.is_dir():
        return []
    matches: list[str] = []
    for ef in sorted(extracted_dir.glob("*.md")):
        meta, _ = parse_frontmatter(read_text_utf8(ef))
        sf = str(meta.get("source_file") or "").replace("\\", "/")
        esha = str(meta.get("sha256") or "")
        if sf == raw_rel or (raw_sha and esha == raw_sha):
            matches.append(rel_posix(ef, vault))
    return matches


def plan_cascade_delete(vault: Path, source_path: str) -> dict[str, Any]:
    """Compute a non-mutating cascade deletion plan for a raw source."""
    raw_rel = _normalize_rel_source(vault, source_path)
    raw_abs = vault / raw_rel
    raw_exists = raw_abs.is_file()
    raw_sha = sha256_file(raw_abs) if raw_exists else None
    raw_stem = Path(raw_rel).stem.lower()

    pages = iter_content_wiki_pages(vault)
    pages_to_delete: list[dict[str, str]] = []
    pages_to_prune: list[dict[str, Any]] = []
    single_source_retained: list[str] = []
    dead_names: set[str] = set()

    # Pass 1: identify exclusive source summary pages vs shared concept/entity pages
    parsed_pages: list[tuple[Path, str, dict[str, Any], str]] = []
    for p in pages:
        rel = rel_posix(p, vault)
        raw_txt = read_text_utf8(p)
        meta, body = parse_frontmatter(raw_txt)
        parsed_pages.append((p, rel, meta, body))

        sources_list = meta.get("sources")
        sources_norm = (
            [str(s).strip().replace("\\", "/") for s in sources_list if str(s).strip()]
            if isinstance(sources_list, list)
            else []
        )
        ptype = str(meta.get("type") or "").strip().lower()
        is_source_summary = ptype == "source" or rel.startswith("wiki/sources/")
        matches_by_source = raw_rel in sources_norm
        matches_by_stem = is_source_summary and p.stem.lower() == raw_stem

        if is_source_summary and (matches_by_source or matches_by_stem):
            remaining = [s for s in sources_norm if s != raw_rel]
            if not remaining:
                pages_to_delete.append({"path": rel, "title": str(meta.get("title") or p.stem)})
                dead_names.add(p.stem)
                if meta.get("title"):
                    dead_names.add(str(meta["title"]).strip())
            else:
                pages_to_prune.append({
                    "path": rel,
                    "removed_source": raw_rel,
                    "remaining_sources": remaining,
                })
        elif matches_by_source:
            remaining = [s for s in sources_norm if s != raw_rel]
            pages_to_prune.append({
                "path": rel,
                "removed_source": raw_rel,
                "remaining_sources": remaining,
            })
            if not remaining:
                single_source_retained.append(rel)

    delete_path_set = {item["path"] for item in pages_to_delete}

    # Pass 2: scan surviving pages for dead [[wikilinks]] pointing to pages_to_delete
    wikilink_cleanups: list[dict[str, Any]] = []
    if dead_names:
        for _, rel, _, body in parsed_pages:
            if rel in delete_path_set:
                continue
            _, count = _clean_dead_wikilinks(body, dead_names)
            if count > 0:
                wikilink_cleanups.append({"path": rel, "cleaned_links": count})

    extracted_caches = _find_extracted_caches(vault, raw_rel, raw_sha)

    return {
        "apply": False,
        "target_source": raw_rel,
        "source_exists": raw_exists,
        "extracted_caches_to_delete": extracted_caches,
        "pages_to_delete": pages_to_delete,
        "pages_to_prune_sources": pages_to_prune,
        "wikilink_cleanups": wikilink_cleanups,
        "single_source_retained_pages": single_source_retained,
    }


def apply_cascade_delete(
    vault: Path,
    source_path: str,
    use_vector: bool = True,
) -> dict[str, Any]:
    """Execute the cascade deletion plan safely and rebuild index + search DB."""
    plan = plan_cascade_delete(vault, source_path)
    raw_rel = plan["target_source"]

    # 1. Delete exclusive source summary pages
    deleted_pages: list[str] = []
    for item in plan["pages_to_delete"]:
        target = vault / item["path"]
        if target.is_file():
            target.unlink()
            deleted_pages.append(item["path"])

    # 2. Prune sources[] and clean dead wikilinks on surviving pages
    prune_map = {item["path"]: item["remaining_sources"] for item in plan["pages_to_prune_sources"]}
    dead_names: set[str] = set()
    for item in plan["pages_to_delete"]:
        dead_names.add(Path(item["path"]).stem)
        dead_names.add(item["title"])

    updated_pages: list[str] = []
    for page in iter_content_wiki_pages(vault):
        rel = rel_posix(page, vault)
        raw_txt = read_text_utf8(page)
        meta, body = parse_frontmatter(raw_txt)
        changed = False
        if rel in prune_map:
            meta["sources"] = prune_map[rel]
            changed = True
        if dead_names:
            new_body, cleaned_n = _clean_dead_wikilinks(body, dead_names)
            if cleaned_n > 0:
                body = new_body
                changed = True
        if changed:
            write_text_atomic(page, render_frontmatter(meta, body))
            updated_pages.append(rel)

    # 3. Delete raw source and extracted cache
    deleted_files: list[str] = []
    raw_abs = vault / raw_rel
    if raw_abs.is_file():
        raw_abs.unlink()
        deleted_files.append(raw_rel)
    for cache_rel in plan["extracted_caches_to_delete"]:
        cache_abs = vault / cache_rel
        if cache_abs.is_file():
            cache_abs.unlink()
            deleted_files.append(cache_rel)

    # 4. Update manifest, index, and search index
    manifest = load_manifest(vault)
    if raw_rel in manifest.get("sources", {}):
        del manifest["sources"][raw_rel]
        save_manifest(vault, manifest)

    index_res = rebuild_index(vault)
    search_res = update_search_index(vault, use_vector=use_vector)

    return {
        **plan,
        "apply": True,
        "deleted_pages": deleted_pages,
        "updated_pages": updated_pages,
        "deleted_files": deleted_files,
        "index": index_res,
        "search_index": search_res,
    }
