"""Unified CLI entry point for the pure-Python Obsidian LLM Wiki engine."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Ensure sibling script imports work regardless of current working directory
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from cascade_delete import apply_cascade_delete, plan_cascade_delete
from graph_engine import build_graph, compute_insights, get_node_neighbors
from ingest_extract import extract_file
from lint_engine import run_lint
from search_engine import hybrid_search, update_search_index
from vault_ops import (
    append_log,
    archive_inbox,
    find_vault_root,
    get_calibration_status,
    git_checkpoint,
    iter_content_wiki_pages,
    list_inbox_files,
    rebuild_index,
    rel_posix,
)


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def _emit(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, dict):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(str(data))


def _resolve_vault(vault_arg: str | None) -> Path:
    if vault_arg:
        return Path(vault_arg).resolve()
    return find_vault_root()


def main(argv: list[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="wiki_cli.py",
        description="Windows-native pure-Python CLI for Obsidian + Agent LLM Wiki",
    )
    parser.add_argument("--vault", help="Vault root path (auto-detected if omitted)")
    sub = parser.add_subparsers(dest="command", required=True)

    # status
    p_status = sub.add_parser("status", help="Show vault, inbox, and calibration status")
    p_status.add_argument("--json", action="store_true", help="JSON output")

    # extract
    p_ext = sub.add_parser("extract", help="Extract files (default: all inbox/ files)")
    p_ext.add_argument("files", nargs="*", help="Specific file paths to extract")
    p_ext.add_argument("--pdf-backend", choices=("auto", "pymupdf", "mineru"), default="auto")
    p_ext.add_argument("--no-ocr", action="store_true", help="Disable RapidOCR fallback")
    p_ext.add_argument("--render-pages", help="Comma-separated 1-based PDF pages to render as PNG (e.g. 2,5)")
    p_ext.add_argument("--force", action="store_true", help="Ignore raw/extracted cache")
    p_ext.add_argument("--json", action="store_true", help="JSON output")

    # archive
    p_arch = sub.add_parser("archive", help="Archive inbox/ files into raw/sources/ with SHA-256 dedup")
    p_arch.add_argument("files", nargs="*", help="Specific files to archive (default: all inbox/)")
    p_arch.add_argument("--json", action="store_true", help="JSON output")

    # index
    p_idx = sub.add_parser("index", help="Rebuild wiki/index.md and update FTS5 + fastembed search index")
    p_idx.add_argument("--no-vector", action="store_true", help="Skip fastembed vector generation")
    p_idx.add_argument("--rebuild-search", action="store_true", help="Rebuild search DB from scratch")
    p_idx.add_argument("--json", action="store_true", help="JSON output")

    # search
    p_srch = sub.add_parser("search", help="Run local hybrid search (FTS5 + fastembed + 4-signal graph)")
    p_srch.add_argument("query", help="Search query")
    p_srch.add_argument("--top-k", type=int, default=8)
    p_srch.add_argument("--max-chars", type=int, default=4000)
    p_srch.add_argument("--scope", choices=("wiki", "extracted", "all"), default="wiki")
    p_srch.add_argument("--no-vector", action="store_true")
    p_srch.add_argument("--no-graph", action="store_true")
    p_srch.add_argument("--json", action="store_true", help="JSON output")

    # graph
    p_graph = sub.add_parser("graph", help="Graph stats, Louvain insights, and neighbor inspection")
    graph_sub = p_graph.add_subparsers(dest="graph_cmd", required=True)
    p_g_stats = graph_sub.add_parser("stats", help="Basic graph node/edge counts")
    p_g_stats.add_argument("--json", action="store_true")
    p_g_ins = graph_sub.add_parser("insights", help="Louvain communities, gaps, bridges, surprising links")
    p_g_ins.add_argument("--json", action="store_true")
    p_g_nbr = graph_sub.add_parser("neighbors", help="Inspect 1-hop 4-signal neighbors of a page")
    p_g_nbr.add_argument("page", help="Relative path (e.g. wiki/concepts/foo.md)")
    p_g_nbr.add_argument("--json", action="store_true")

    # lint
    p_lint = sub.add_parser("lint", help="Run deterministic vault health checks")
    p_lint.add_argument("--json", action="store_true")

    # delete
    p_del = sub.add_parser("delete", help="Cascade-delete a raw source (dry-run unless --apply)")
    p_del.add_argument("source", help="Source path (e.g. raw/sources/paper.pdf)")
    p_del.add_argument("--apply", action="store_true", help="Actually execute deletion")
    p_del.add_argument("--no-vector", action="store_true")
    p_del.add_argument("--json", action="store_true")

    # log
    p_log = sub.add_parser("log", help="Append an operation record to wiki/log.md")
    p_log.add_argument("--action", required=True, help="Action tag (e.g. ingest, lint, delete, init)")
    p_log.add_argument("--summary", required=True, help="One-line summary")
    p_log.add_argument("--files", nargs="*", default=[], help="Affected relative paths")
    p_log.add_argument("--json", action="store_true")

    # checkpoint
    p_ckpt = sub.add_parser("checkpoint", help="Create a Git commit checkpoint")
    p_ckpt.add_argument("-m", "--message", help="Custom commit message")
    p_ckpt.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    vault = _resolve_vault(args.vault)
    as_json = getattr(args, "json", False)

    if args.command == "status":
        inbox_files = [rel_posix(p, vault) for p in list_inbox_files(vault)]
        wiki_pages = [rel_posix(p, vault) for p in iter_content_wiki_pages(vault)]
        cal = get_calibration_status(vault)
        _emit({
            "vault_root": str(vault),
            "inbox_count": len(inbox_files),
            "inbox_files": inbox_files,
            "wiki_page_count": len(wiki_pages),
            "calibration": cal,
        }, as_json)
        return 0

    if args.command == "extract":
        targets = [Path(f) if Path(f).is_absolute() else (vault / f) for f in args.files] if args.files else list_inbox_files(vault)
        render_pages = [int(x.strip()) for x in args.render_pages.split(",") if x.strip()] if args.render_pages else None
        results = [
            extract_file(
                p,
                vault,
                pdf_backend=args.pdf_backend,
                use_ocr=not args.no_ocr,
                render_pages=render_pages,
                force=args.force,
            )
            for p in targets
        ]
        _emit({"extracted": results, "count": len(results)}, as_json)
        return 0

    if args.command == "archive":
        targets = [Path(f) if Path(f).is_absolute() else (vault / f) for f in args.files] if args.files else None
        _emit(archive_inbox(vault, target_files=targets), as_json)
        return 0

    if args.command == "index":
        idx_res = rebuild_index(vault)
        srch_res = update_search_index(
            vault,
            use_vector=not args.no_vector,
            rebuild=args.rebuild_search,
        )
        _emit({"wiki_index": idx_res, "search_index": srch_res}, as_json)
        return 0

    if args.command == "search":
        res = hybrid_search(
            vault,
            args.query,
            top_k=args.top_k,
            use_vector=not args.no_vector,
            use_graph=not args.no_graph,
            scope=args.scope,
            max_chars=args.max_chars,
        )
        _emit(res, as_json)
        return 0

    if args.command == "graph":
        if args.graph_cmd == "stats":
            g, _ = build_graph(vault)
            _emit({"nodes": g.number_of_nodes(), "edges": g.number_of_edges()}, as_json)
        elif args.graph_cmd == "insights":
            _emit(compute_insights(vault), as_json)
        elif args.graph_cmd == "neighbors":
            _emit(get_node_neighbors(vault, args.page.replace("\\", "/")), as_json)
        return 0

    if args.command == "lint":
        _emit(run_lint(vault), as_json)
        return 0

    if args.command == "delete":
        if args.apply:
            _emit(apply_cascade_delete(vault, args.source, use_vector=not args.no_vector), as_json)
        else:
            _emit(plan_cascade_delete(vault, args.source), as_json)
        return 0

    if args.command == "log":
        _emit(append_log(vault, action=args.action, summary=args.summary, files=args.files), as_json)
        return 0

    if args.command == "checkpoint":
        _emit(git_checkpoint(vault, message=args.message), as_json)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
