"""Two-stage strict source verification engine for numeric thresholds, formulas, and statutory clauses."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from search_engine import DEFAULT_MODEL, Embedder, FastEmbedder, hybrid_search
from vault_ops import (
    parse_frontmatter,
    read_text_utf8,
    rel_posix,
    resolve_models_dir,
    today_str,
    write_text_atomic,
)

ENHANCED_RULE_RE = re.compile(
    r"(多少|几日|几天|几分|几项|哪几|共包含|包括哪些|第.{1,3}条|比例|百分比|阈值|公式|分子|分母|分数线|标杆值|赋分|编码|ICD|时间|时限|分钟|小时|工作日|数量|发病率|死亡率"
    r"|除外|排除|不适用|禁忌|一票否决|底线|要求|规定|条件|口径|异同|差异|版本|一致|对应|填报|填[“\"]?/[”\"]?|不能填|评分|量表|目录|sPESI|Caprini|Khorana"
    r"|怎么处理|如何处理|如何对应|是什么|哪些情形|哪些要求|什么情况|特别规定|at\s+least|threshold|criteria)",
    re.IGNORECASE,
)

WIKI_CONTENT_TRIGGER_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:%|分|岁|分钟|min|小时|h|日|天|周|月|年|工作日|cm|ml|mmHg|次|台|例|人|个|项)"
    r"|≥|≤|>|<|第[一二三四五六七八九十百0-9]+条|分子|分母|排除|不适用|除外|一票否决)",
    re.IGNORECASE,
)

CLAIM_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:%|cm2|cm²|mmHg|ml/min|ml/kg|分钟|min|小时|h|日|天|周|月|年版?|岁|分|次/min|次|台|例)|"
    r"\d+\s*[-~～]\s*\d+|"
    r"中、高风险|全部住院|涵盖全部|包括全部)"
)


def classify_query_verification(query: str) -> dict[str, Any]:
    """Classify whether a query requires strict source verification (including implicit thresholds/clauses)."""
    m = ENHANCED_RULE_RE.search(query)
    return {
        "needs_strict_verify": bool(m),
        "matched_trigger": m.group(0) if m else None,
    }


def _strip_wiki_markup_for_verify(text: str) -> str:
    """Remove [[wikilink|alias]] target names and [file#pN] locators so filenames don't look like claims."""
    cleaned = re.sub(r"!\[\[[^\]]+\]\]", "", text)
    cleaned = re.sub(r"\[\[[^\]|]+\|([^\]]+)\]\]", r"\1", cleaned)
    cleaned = re.sub(r"\[\[[^\]]+\]\]", "", cleaned)
    cleaned = re.sub(r"\[[^\[\]\n#]+#[^\[\]\n]+\]", "", cleaned)
    return cleaned


def extract_verifiable_tokens(text: str) -> set[str]:
    """Extract normalized quantitative thresholds, ranges, years, and exclusion tokens."""
    norm = _strip_wiki_markup_for_verify(text).replace("²", "2")
    tokens: set[str] = set()
    for m in CLAIM_TOKEN_RE.finditer(norm):
        tokens.add(re.sub(r"\s+", "", m.group(0)))
    for m in re.finditer(r"(?:>=|<=|>|<|≥|≤)?\d+(?:\.\d+)?", norm):
        tokens.add(m.group(0))
    return tokens


def verify_wiki_against_extracted(wiki_text: str, ext_texts: list[str]) -> dict[str, Any]:
    """Deterministically check whether numeric/unit/year/exclusion claims in wiki exist in extracted sources."""
    if not ext_texts:
        return {"drift_detected": False, "unsupported_wiki_tokens": [], "exclusion_conflict": False}

    meta, wiki_body = parse_frontmatter(wiki_text)
    summary_text = str(meta.get("summary") or "").strip() if meta else ""
    combined_claim_text = f"{summary_text}\n{wiki_body}" if summary_text else (wiki_body or wiki_text)
    body_text = _strip_wiki_markup_for_verify(combined_claim_text)
    wiki_tokens = extract_verifiable_tokens(body_text)
    src_joined = "\n".join(ext_texts)
    src_tokens = extract_verifiable_tokens(src_joined)

    high_signal_wiki = {
        t
        for t in wiki_tokens
        if re.search(
            r"(%|分钟|min|小时|h|日|天|年版?|岁|cm|mmHg|-|~|～|全部住院|涵盖全部|包括全部)",
            t,
            re.IGNORECASE,
        )
    }
    unsupported = sorted(
        t for t in high_signal_wiki if t not in src_tokens
    )
    exclusion_conflict = ("不包括" in src_joined) and ("不包括" not in body_text) and (
        "涵盖全部" in body_text or "包括全部" in body_text
    )
    return {
        "drift_detected": bool(unsupported) or exclusion_conflict,
        "unsupported_wiki_tokens": unsupported[:8],
        "exclusion_conflict": exclusion_conflict,
    }


def _parse_inline_locators(text: str) -> list[tuple[str, int | None]]:
    locs: list[tuple[str, int | None]] = []
    for m in re.finditer(r"\[([^\[\]\n#]+)#(?:p(\d+)|([^\[\]\n]+))\]", text):
        src_hint = m.group(1).strip()
        pno = int(m.group(2)) if m.group(2) else None
        locs.append((src_hint, pno))
    return locs


def _lookup_extracted_by_source(
    vault: Path,
    src_names: set[str],
    target_pages: dict[str, list[int]],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    ext_dir = vault / "raw" / "extracted"
    if not ext_dir.is_dir() or not src_names:
        return hits

    for ef in sorted(ext_dir.glob("*.md")):
        raw = read_text_utf8(ef)
        meta, body = parse_frontmatter(raw)
        sf = Path(str(meta.get("source_file") or "")).name
        if sf not in src_names:
            continue
        rel_ef = rel_posix(ef, vault)
        pages_wanted = target_pages.get(sf, [])
        if pages_wanted:
            markers = list(re.finditer(r"<!--\s*page\s+(\d+)\s*-->", body))
            for i, m in enumerate(markers):
                pno = int(m.group(1))
                if pno in pages_wanted:
                    end = markers[i + 1].start() if i + 1 < len(markers) else len(body)
                    piece = body[m.end() : end].strip()
                    hits.append({
                        "source": sf,
                        "page": pno,
                        "path": f"{rel_ef}#p{pno}",
                        "text": piece,
                    })
        else:
            hits.append({
                "source": sf,
                "page": None,
                "path": rel_ef,
                "text": body[:4000],
            })
    return hits


def _extract_page_snippet(vault: Path, ext_card: dict[str, Any]) -> tuple[str, int | None, str]:
    c_path = str(ext_card.get("path", ""))
    base_ext = c_path.split("#", 1)[0]
    abs_ext = vault / base_ext
    if not abs_ext.is_file():
        return str(ext_card.get("title", "")), ext_card.get("page"), str(ext_card.get("snippet", ""))
    em, eb = parse_frontmatter(read_text_utf8(abs_ext))
    sf = Path(str(em.get("source_file") or ext_card.get("title") or base_ext)).name
    pg = ext_card.get("page")
    if pg is not None:
        m = re.search(rf"<!--\s*page\s+{int(pg)}\s*-->\s*(.*?)(?=<!--\s*page\s+\d+\s*-->|\Z)", eb, re.DOTALL)
        if m:
            return sf, int(pg), m.group(1).strip()
    return sf, pg, str(ext_card.get("snippet", "")) + "\n" + eb[:3000]


def append_review_conflict(
    vault: Path,
    *,
    title: str,
    source_locator: str,
    description: str,
    pages: list[str],
) -> dict[str, Any]:
    """Append a deduplicated [status: pending] conflict entry into wiki/review.md."""
    review_path = vault / "wiki" / "review.md"
    if review_path.is_file():
        existing = read_text_utf8(review_path)
    else:
        existing = (
            "# 异步审阅队列（Review）\n\n"
            "## 待处理（Pending）\n\n"
            "- （暂无记录）\n\n"
            "## 已完成（Resolved）\n\n"
            "- （暂无记录）\n"
        )

    pending_section = existing.split("## 已完成", 1)[0]
    exact_header = f"- **{title}** "
    if any(line.strip().startswith(exact_header) for line in pending_section.splitlines()):
        return {"recorded": False, "reason": "duplicate_pending_entry", "review_path": "wiki/review.md"}

    links_str = "、".join(f"[[{Path(p).stem}]]" for p in pages if p)
    block = "\n".join([
        f"- **{title}** `[status: pending]`（发现日期：{today_str()}）",
        f"  - **来源位置**：`{source_locator}`",
        f"  - **问题描述**：{description}",
        f"  - **涉及页面**：{links_str or '（待补充）'}",
    ])

    marker = "## 待处理（Pending）"
    placeholder = "- （暂无记录）"
    if marker in existing:
        before, after = existing.split(marker, 1)
        # Remove placeholder only inside Pending section
        if "## 已完成" in after:
            pend_part, rest_part = after.split("## 已完成", 1)
            pend_part = pend_part.replace(placeholder + "\n", "").replace(placeholder, "").strip()
            new_pend = f"\n\n{pend_part}\n\n{block}\n\n" if pend_part else f"\n\n{block}\n\n"
            new_text = f"{before}{marker}{new_pend}## 已完成{rest_part}".rstrip() + "\n"
        else:
            pend_part = after.replace(placeholder + "\n", "").replace(placeholder, "").strip()
            new_pend = f"\n\n{pend_part}\n\n{block}\n" if pend_part else f"\n\n{block}\n"
            new_text = f"{before}{marker}{new_pend}"
    else:
        new_text = f"{existing.rstrip()}\n\n{marker}\n\n{block}\n"

    write_text_atomic(review_path, new_text)
    return {"recorded": True, "review_path": "wiki/review.md", "title": title}


def two_stage_verify_search(
    vault: Path,
    query: str,
    *,
    top_k: int = 8,
    max_chars: int = 4000,
    verify_mode: str = "auto",
    use_vector: bool = True,
    use_graph: bool = True,
    model_name: str | None = None,
    embedder: Embedder | None = None,
    record_review: bool = False,
) -> dict[str, Any]:
    """Run Stage-1 wiki search and optional Stage-2 targeted source verification."""
    active_embedder = embedder
    if use_vector and active_embedder is None:
        active_embedder = FastEmbedder(
            model_name=model_name or DEFAULT_MODEL,
            cache_dir=resolve_models_dir(vault),
        )

    wiki_res = hybrid_search(
        vault,
        query,
        top_k=top_k,
        use_vector=use_vector,
        use_graph=use_graph,
        scope="wiki",
        max_chars=max_chars,
        embedder=active_embedder,
        model_name=model_name,
    )

    if verify_mode == "off":
        return wiki_res

    q_cls = classify_query_verification(query)
    top_wiki_paths = [r["path"] for r in wiki_res["results"][:2]]
    top_wiki_texts: list[tuple[str, str, dict[str, Any]]] = []
    wiki_content_hit = False
    review_status_hit = False

    for wp in top_wiki_paths:
        abs_wp = vault / wp
        if abs_wp.is_file():
            txt = read_text_utf8(abs_wp)
            meta, _ = parse_frontmatter(txt)
            top_wiki_texts.append((wp, txt, meta))
            if str(meta.get("status") or "").strip().lower() == "review":
                review_status_hit = True
            if WIKI_CONTENT_TRIGGER_RE.search(txt):
                wiki_content_hit = True

    triggered = (
        (verify_mode == "always")
        or q_cls["needs_strict_verify"]
        or review_status_hit
        or wiki_content_hit
    )

    if not triggered:
        wiki_res["verification"] = {
            "mode": verify_mode,
            "triggered": False,
            "reason": None,
            "primary_evidence": [],
            "conflicts": [],
            "drift_detected": False,
        }
        return wiki_res

    reasons = []
    if verify_mode == "always":
        reasons.append("forced_always")
    if q_cls["needs_strict_verify"]:
        reasons.append(f"query_rule:{q_cls['matched_trigger']}")
    if review_status_hit:
        reasons.append("wiki_status_review")
    if wiki_content_hit:
        reasons.append("wiki_numeric_clause")

    # Stage 2a: Direct source & [filename#pN] lookup from top-2 wiki pages
    src_names: set[str] = set()
    target_pages: dict[str, list[int]] = {}
    for _, txt, meta in top_wiki_texts:
        for s in meta.get("sources") or []:
            src_names.add(Path(str(s)).name)
        for sh, pno in _parse_inline_locators(txt):
            for sn in src_names:
                if sh in sn or sn.startswith(sh):
                    if pno is not None:
                        target_pages.setdefault(sn, []).append(pno)

    direct_hits = _lookup_extracted_by_source(vault, src_names, target_pages)

    # Stage 2b: Fallback extracted hybrid search
    ext_res = hybrid_search(
        vault,
        query,
        top_k=4,
        use_vector=use_vector,
        use_graph=False,
        scope="extracted",
        max_chars=1600,
        embedder=active_embedder,
        model_name=model_name,
    )

    seen_ev: set[str] = set()
    primary_evidence: list[dict[str, Any]] = []
    texts_by_source: dict[str, list[str]] = {}
    all_ext_texts: list[str] = []

    for dh in direct_hits:
        key = dh["path"]
        if key not in seen_ev:
            seen_ev.add(key)
            primary_evidence.append({
                "path": dh["path"],
                "source": dh["source"],
                "page": dh["page"],
                "channel": "direct_locator",
                "excerpt": dh["text"][:400],
            })
        texts_by_source.setdefault(dh["source"], []).append(dh["text"])
        all_ext_texts.append(dh["text"])

    for card in ext_res["results"]:
        sf, pg, full_txt = _extract_page_snippet(vault, card)
        key = card["path"]
        if key not in seen_ev:
            seen_ev.add(key)
            primary_evidence.append({
                "path": card["path"],
                "source": sf,
                "page": pg,
                "channel": "extracted_search",
                "excerpt": full_txt[:400],
            })
        texts_by_source.setdefault(sf, []).append(full_txt)
        all_ext_texts.append(full_txt)

    # Deterministic drift verification per top-2 wiki page against its own extracted sources
    conflicts: list[dict[str, Any]] = []
    review_records: list[dict[str, Any]] = []
    for wp, txt, meta in top_wiki_texts:
        wiki_srcs = [Path(str(s)).name for s in (meta.get("sources") or [])]
        matched_texts: list[str] = []
        for ws in wiki_srcs:
            matched_texts.extend(texts_by_source.get(ws, []))
        if not matched_texts:
            matched_texts = all_ext_texts
        ver = verify_wiki_against_extracted(txt, matched_texts)
        if ver["drift_detected"]:
            conflict_item = {
                "wiki_page": wp,
                "unsupported_wiki_tokens": ver["unsupported_wiki_tokens"],
                "exclusion_conflict": ver["exclusion_conflict"],
                "sources": wiki_srcs,
            }
            conflicts.append(conflict_item)
            if record_review:
                src_loc = ", ".join(str(s) for s in (meta.get("sources") or wiki_srcs))
                desc = (
                    f"问答回源核验发现笔记 `{wp}` 与原始提取文本存在潜在漂移："
                    f"未在命中原文找到的阈值/条款={ver['unsupported_wiki_tokens']}"
                    f"{'；存在排除条款反转' if ver['exclusion_conflict'] else ''}"
                )
                rec = append_review_conflict(
                    vault,
                    title=f"回源核验冲突：{Path(wp).stem}",
                    source_locator=src_loc or wp,
                    description=desc,
                    pages=[wp],
                )
                review_records.append(rec)

    wiki_res["verification"] = {
        "mode": verify_mode,
        "triggered": True,
        "reasons": reasons,
        "primary_evidence": primary_evidence[:6],
        "conflicts": conflicts,
        "drift_detected": bool(conflicts),
        "review_records": review_records,
    }
    return wiki_res
