"""Local hybrid search engine: SQLite FTS5 (BM25 + CJK bigrams) + fastembed vectors + RRF + 4-signal graph expansion."""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from graph_engine import expand_from_seeds
from vault_ops import (
    iter_content_wiki_pages,
    parse_frontmatter,
    read_text_utf8,
    rel_posix,
    sha256_text,
)

DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")


class Embedder(Protocol):
    """Protocol for text embedding backends (injectable for deterministic testing)."""

    model_name: str

    def embed(self, texts: list[str]) -> np.ndarray:
        """Return L2-normalized float32 embeddings of shape (N, D)."""


class FastEmbedder:
    """Lazy ONNX-based local embedder powered by fastembed."""

    def __init__(self, model_name: str = DEFAULT_MODEL, cache_dir: Path | None = None) -> None:
        self.model_name = model_name
        self.cache_dir = cache_dir
        self._model: Any = None

    def _ensure_loaded(self) -> Any:
        if self._model is None:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from fastembed import TextEmbedding

            kwargs: dict[str, Any] = {"model_name": self.model_name}
            if self.cache_dir is not None:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                kwargs["cache_dir"] = str(self.cache_dir)
            self._model = TextEmbedding(**kwargs)
        return self._model

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        model = self._ensure_loaded()
        vecs = np.asarray(list(model.embed(texts)), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        return vecs / norms


def tokenize_cjk_en(text: str) -> str:
    """Produce space-separated lowercase English tokens and CJK unigrams/bigrams for FTS5."""
    lowered = text.lower()
    tokens: list[str] = []
    tokens.extend(_ASCII_WORD_RE.findall(lowered))
    for run in _CJK_RUN_RE.findall(lowered):
        chars = list(run)
        tokens.extend(chars)
        for i in range(len(chars) - 1):
            tokens.append(chars[i] + chars[i + 1])
    return " ".join(tokens)


def _db_path(vault: Path) -> Path:
    rt = vault / ".wiki-runtime"
    rt.mkdir(parents=True, exist_ok=True)
    return rt / "search.db"


def _connect(vault: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path(vault)))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS docs (
            path TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            tags TEXT NOT NULL,
            summary TEXT NOT NULL,
            content TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            scope TEXT NOT NULL,
            updated TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
            path UNINDEXED,
            title_tokens,
            body_tokens,
            tokenize='unicode61'
        );
        CREATE TABLE IF NOT EXISTS doc_vectors (
            path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            model TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL
        );
        """
    )
    return conn


def _collect_indexable_docs(vault: Path) -> list[dict[str, str]]:
    docs: list[dict[str, str]] = []

    for page in iter_content_wiki_pages(vault):
        raw = read_text_utf8(page)
        meta, body = parse_frontmatter(raw)
        tags_raw = meta.get("tags") or []
        tags_str = ", ".join(str(t) for t in tags_raw) if isinstance(tags_raw, list) else str(tags_raw)
        docs.append({
            "path": rel_posix(page, vault),
            "title": str(meta.get("title") or page.stem).strip(),
            "doc_type": str(meta.get("type") or page.parent.name).strip().lower(),
            "tags": tags_str,
            "summary": str(meta.get("summary") or "").strip(),
            "content": body.strip(),
            "sha256": sha256_text(raw),
            "scope": "wiki",
            "updated": str(meta.get("updated") or "").strip(),
        })

    extracted_dir = vault / "raw" / "extracted"
    if extracted_dir.is_dir():
        for ext_file in sorted(extracted_dir.glob("*.md")):
            raw = read_text_utf8(ext_file)
            meta, body = parse_frontmatter(raw)
            docs.append({
                "path": rel_posix(ext_file, vault),
                "title": Path(str(meta.get("source_file") or ext_file.stem)).name,
                "doc_type": "extracted",
                "tags": "",
                "summary": "",
                "content": body.strip(),
                "sha256": sha256_text(raw),
                "scope": "extracted",
                "updated": str(meta.get("extracted_at") or "").strip(),
            })

    return docs


def update_search_index(
    vault: Path,
    use_vector: bool = True,
    rebuild: bool = False,
    embedder: Embedder | None = None,
) -> dict[str, Any]:
    """Incrementally update SQLite FTS5 and optional fastembed vector embeddings."""
    docs = _collect_indexable_docs(vault)
    conn = _connect(vault)
    try:
        if rebuild:
            conn.execute("DELETE FROM docs")
            conn.execute("DELETE FROM docs_fts")
            conn.execute("DELETE FROM doc_vectors")

        existing = {
            row["path"]: row["sha256"]
            for row in conn.execute("SELECT path, sha256 FROM docs").fetchall()
        }
        current_paths = {d["path"] for d in docs}
        removed_paths = sorted(set(existing.keys()) - current_paths)
        for rp in removed_paths:
            conn.execute("DELETE FROM docs WHERE path = ?", (rp,))
            conn.execute("DELETE FROM docs_fts WHERE path = ?", (rp,))
            conn.execute("DELETE FROM doc_vectors WHERE path = ?", (rp,))

        updated_count = 0
        for d in docs:
            if existing.get(d["path"]) == d["sha256"]:
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO docs(path, title, doc_type, tags, summary, content, sha256, scope, updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d["path"],
                    d["title"],
                    d["doc_type"],
                    d["tags"],
                    d["summary"],
                    d["content"],
                    d["sha256"],
                    d["scope"],
                    d["updated"],
                ),
            )
            conn.execute("DELETE FROM docs_fts WHERE path = ?", (d["path"],))
            conn.execute(
                "INSERT INTO docs_fts(path, title_tokens, body_tokens) VALUES (?, ?, ?)",
                (
                    d["path"],
                    tokenize_cjk_en(f"{d['title']} {d['tags']}"),
                    tokenize_cjk_en(f"{d['summary']} {d['content']}"),
                ),
            )
            updated_count += 1

        vector_status = "disabled"
        embedded_count = 0
        if use_vector and docs:
            active_embedder = embedder or FastEmbedder(cache_dir=vault / ".wiki-runtime" / "models")
            model_name = active_embedder.model_name
            vec_existing = {
                row["path"]: (row["sha256"], row["model"])
                for row in conn.execute("SELECT path, sha256, model FROM doc_vectors").fetchall()
            }
            to_embed = [
                d for d in docs
                if vec_existing.get(d["path"]) != (d["sha256"], model_name)
            ]
            if to_embed:
                try:
                    texts = [
                        f"{d['title']}\n{d['summary']}\n{d['content'][:3000]}"
                        for d in to_embed
                    ]
                    matrix = active_embedder.embed(texts)
                    for d, vec in zip(to_embed, matrix):
                        vec_f32 = np.asarray(vec, dtype=np.float32)
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO doc_vectors(path, sha256, model, dim, vec)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (d["path"], d["sha256"], model_name, int(vec_f32.shape[0]), vec_f32.tobytes()),
                        )
                    embedded_count = len(to_embed)
                    vector_status = f"ready ({model_name})"
                except Exception as exc:  # pragma: no cover - network/offline fallback
                    vector_status = f"unavailable ({exc})"
            else:
                vector_status = f"ready ({model_name})"

        conn.commit()
        return {
            "total_indexed": len(docs),
            "fts_updated": updated_count,
            "removed": len(removed_paths),
            "vectors_updated": embedded_count,
            "vector_status": vector_status,
        }
    finally:
        conn.close()


def _build_snippet(content: str, query: str, limit: int = 160) -> str:
    clean = re.sub(r"\s+", " ", content).strip()
    if not clean:
        return ""
    if len(clean) <= limit:
        return clean

    terms = [t for t in re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z0-9_]{2,}", query) if t]
    pos = -1
    lowered = clean.lower()
    for t in terms:
        idx = lowered.find(t.lower())
        if idx != -1:
            pos = idx
            break
    if pos == -1:
        return clean[:limit] + "…"
    start = max(0, pos - 40)
    end = min(len(clean), start + limit)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return prefix + clean[start:end] + suffix


def _fts_search(conn: sqlite3.Connection, query: str, scope: str, limit: int) -> list[dict[str, Any]]:
    tokens = tokenize_cjk_en(query).split()
    if not tokens:
        return []
    # Deduplicate while preserving order; limit terms for clean FTS5 OR matching
    unique_tokens = list(dict.fromkeys(tokens))[:24]
    fts_expr = " OR ".join(f'"{t}"' for t in unique_tokens)

    scope_clause = "" if scope == "all" else "AND d.scope = ?"
    params: list[Any] = [fts_expr]
    if scope != "all":
        params.append(scope)
    params.append(limit)

    sql = f"""
        SELECT d.path, d.title, d.doc_type, d.summary, d.content, d.scope,
               bm25(docs_fts, 2.0, 1.0) AS bm25_score
        FROM docs_fts
        JOIN docs d ON d.path = docs_fts.path
        WHERE docs_fts MATCH ? {scope_clause}
        ORDER BY bm25_score ASC
        LIMIT ?
    """
    rows = conn.execute(sql, params).fetchall()
    q_lower = query.strip().lower()
    results = []
    for row in rows:
        title_bonus = 10.0 if q_lower and q_lower in row["title"].lower() else 0.0
        # bm25() in SQLite is negative (more negative = better match)
        score = max(0.01, -float(row["bm25_score"])) + title_bonus
        results.append({
            "path": row["path"],
            "title": row["title"],
            "type": row["doc_type"],
            "summary": row["summary"],
            "content": row["content"],
            "scope": row["scope"],
            "fts_score": round(score, 4),
        })
    results.sort(key=lambda r: r["fts_score"], reverse=True)
    return results


def _vector_search(
    conn: sqlite3.Connection,
    query: str,
    scope: str,
    limit: int,
    embedder: Embedder,
) -> tuple[list[dict[str, Any]], str]:
    scope_clause = "" if scope == "all" else "WHERE d.scope = ?"
    params: tuple[Any, ...] = () if scope == "all" else (scope,)
    rows = conn.execute(
        f"""
        SELECT d.path, d.title, d.doc_type, d.summary, d.content, d.scope, v.dim, v.vec
        FROM doc_vectors v
        JOIN docs d ON d.path = v.path
        {scope_clause}
        """,
        params,
    ).fetchall()
    if not rows:
        return [], "empty"

    try:
        q_vec = embedder.embed([query])[0]
    except Exception as exc:  # pragma: no cover
        return [], f"unavailable ({exc})"

    dim = int(q_vec.shape[0])
    compatible = [r for r in rows if int(r["dim"]) == dim]
    if not compatible:
        return [], "dimension_mismatch"

    mat = np.vstack([np.frombuffer(r["vec"], dtype=np.float32) for r in compatible])
    sims = mat @ q_vec
    top_idx = np.argsort(-sims)[:limit]
    results = []
    for idx in top_idx:
        r = compatible[int(idx)]
        results.append({
            "path": r["path"],
            "title": r["title"],
            "type": r["doc_type"],
            "summary": r["summary"],
            "content": r["content"],
            "scope": r["scope"],
            "vector_score": round(float(sims[int(idx)]), 4),
        })
    return results, "ok"


def hybrid_search(
    vault: Path,
    query: str,
    top_k: int = 8,
    use_vector: bool = True,
    use_graph: bool = True,
    scope: str = "wiki",
    max_chars: int = 4000,
    embedder: Embedder | None = None,
) -> dict[str, Any]:
    """Run FTS5 + fastembed vector RRF hybrid search and 2-hop graph expansion.

    Returns compact cards capped by top_k and max_chars to save LLM context tokens.
    """
    conn = _connect(vault)
    try:
        doc_count = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        if doc_count == 0:
            conn.close()
            update_search_index(vault, use_vector=use_vector, embedder=embedder)
            conn = _connect(vault)

        fetch_n = max(top_k * 2, 16)
        fts_hits = _fts_search(conn, query, scope=scope, limit=fetch_n)
        vec_hits: list[dict[str, Any]] = []
        vector_status = "disabled"
        if use_vector:
            active_embedder = embedder or FastEmbedder(cache_dir=vault / ".wiki-runtime" / "models")
            vec_hits, vector_status = _vector_search(
                conn, query, scope=scope, limit=fetch_n, embedder=active_embedder
            )
    finally:
        conn.close()

    rrf_k = 60.0
    merged: dict[str, dict[str, Any]] = {}

    for rank, item in enumerate(fts_hits, start=1):
        p = item["path"]
        entry = merged.setdefault(p, {
            "path": p,
            "title": item["title"],
            "type": item["type"],
            "summary": item["summary"],
            "content": item["content"],
            "scope": item["scope"],
            "score": 0.0,
            "signals": [],
        })
        entry["score"] += 1.0 / (rrf_k + rank)
        entry["signals"].append(f"fts#{rank}")

    for rank, item in enumerate(vec_hits, start=1):
        p = item["path"]
        entry = merged.setdefault(p, {
            "path": p,
            "title": item["title"],
            "type": item["type"],
            "summary": item["summary"],
            "content": item["content"],
            "scope": item["scope"],
            "score": 0.0,
            "signals": [],
        })
        entry["score"] += 1.0 / (rrf_k + rank)
        entry["signals"].append(f"vec#{rank}({item['vector_score']:.2f})")

    ranked = sorted(merged.values(), key=lambda x: x["score"], reverse=True)[:top_k]

    graph_neighbors: list[dict[str, Any]] = []
    if use_graph and scope != "extracted" and ranked:
        seeds = [r["path"] for r in ranked[:3] if r["scope"] == "wiki"]
        if seeds:
            graph_neighbors = expand_from_seeds(vault, seeds, max_hops=2, top_n=6)

    cards: list[dict[str, Any]] = []
    used_chars = 0
    for item in ranked:
        snippet = item["summary"] or _build_snippet(item["content"], query, limit=160)
        if len(snippet) > 160:
            snippet = snippet[:157] + "…"
        card = {
            "path": item["path"],
            "title": item["title"],
            "type": item["type"],
            "score": round(item["score"], 4),
            "signals": item["signals"],
            "snippet": snippet,
        }
        card_size = len(card["path"]) + len(card["title"]) + len(card["snippet"]) + 40
        if cards and used_chars + card_size > max_chars:
            break
        used_chars += card_size
        cards.append(card)

    return {
        "query": query,
        "scope": scope,
        "vector_status": vector_status,
        "results": cards,
        "graph_neighbors": graph_neighbors,
    }
