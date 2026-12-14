"""Knowledge graph engine implementing the 4-Signal Relevance Model,
2-hop weighted expansion, Louvain community detection, and Graph Insights.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from typing import Any

import networkx as nx

from vault_ops import (
    extract_wikilinks,
    parse_frontmatter,
    read_text_utf8,
    rel_posix,
    resolve_runtime_dir,
    scan_content_wiki_entries,
    write_text_atomic,
)

W_DIRECT_LINK = 3.0
W_SOURCE_OVERLAP = 4.0
W_ADAMIC_ADAR = 1.5
W_TYPE_AFFINITY = 1.0


def _normalize_sources(raw: Any) -> set[str]:
    if isinstance(raw, list):
        return {str(x).strip() for x in raw if str(x).strip()}
    if isinstance(raw, str) and raw.strip():
        return {raw.strip()}
    return set()


def _normalize_aliases(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _graph_fingerprint(entries: list[tuple[Path, str, int, int]]) -> str:
    payload = [[rel, mtime_ns, size] for _, rel, mtime_ns, size in entries]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_graph(vault: Path, use_cache: bool = True) -> tuple[nx.Graph, dict[str, dict[str, Any]]]:
    """Build an undirected knowledge graph with 4-signal edge weights (cached by file mtime/size)."""
    entries = scan_content_wiki_entries(vault)
    fp = _graph_fingerprint(entries)
    cache_path = resolve_runtime_dir(vault) / "graph_cache.json"

    if use_cache and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("fingerprint") == fp:
                nodes_cached = cached.get("nodes") or {}
                g_cached = nx.Graph()
                for rel, info in nodes_cached.items():
                    g_cached.add_node(rel, title=info["title"], doc_type=info["type"])
                for u, v, data in cached.get("edges") or []:
                    g_cached.add_edge(u, v, **data)
                return g_cached, nodes_cached
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            pass

    nodes: dict[str, dict[str, Any]] = {}
    lookup: dict[str, str] = {}

    for page, rel, _, _ in entries:
        text = read_text_utf8(page)
        meta, body = parse_frontmatter(text)
        title = str(meta.get("title") or page.stem).strip()
        ptype = str(meta.get("type") or page.parent.name).strip().lower()
        sources = _normalize_sources(meta.get("sources"))
        aliases = _normalize_aliases(meta.get("aliases"))
        links = extract_wikilinks(body)

        nodes[rel] = {
            "path": rel,
            "stem": page.stem,
            "title": title,
            "type": ptype,
            "status": str(meta.get("status") or "draft").strip(),
            "sources": sorted(sources),
            "aliases": aliases,
            "outgoing_raw": links,
        }
        for key in (page.stem, title, *aliases):
            k = key.strip().lower()
            if k and k not in lookup:
                lookup[k] = rel

    g = nx.Graph()
    for rel, info in nodes.items():
        g.add_node(rel, title=info["title"], doc_type=info["type"])

    # Signal 1: Direct wikilinks (x3.0)
    direct_pairs: set[tuple[str, str]] = set()
    for src_path, info in nodes.items():
        for raw_target in info["outgoing_raw"]:
            target_key = Path(raw_target).stem.strip().lower()
            dst_path = lookup.get(raw_target.strip().lower()) or lookup.get(target_key)
            if dst_path and dst_path != src_path:
                pair = tuple(sorted((src_path, dst_path)))
                direct_pairs.add((pair[0], pair[1]))

    # Signal 2: Source overlap (x4.0 per shared source)
    source_to_pages: dict[str, list[str]] = defaultdict(list)
    for rel, info in nodes.items():
        for s in info["sources"]:
            source_to_pages[s].append(rel)

    shared_counts: dict[tuple[str, str], int] = defaultdict(int)
    for _, linked_pages in source_to_pages.items():
        if len(linked_pages) < 2:
            continue
        sorted_pages = sorted(linked_pages)
        for i in range(len(sorted_pages)):
            for j in range(i + 1, len(sorted_pages)):
                shared_counts[(sorted_pages[i], sorted_pages[j])] += 1

    candidate_pairs = set(direct_pairs) | set(shared_counts.keys())
    for u, v in candidate_pairs:
        has_direct = (u, v) in direct_pairs
        shared_n = shared_counts.get((u, v), 0)
        same_type = bool(nodes[u]["type"] and nodes[u]["type"] == nodes[v]["type"])
        base_weight = (
            (W_DIRECT_LINK if has_direct else 0.0)
            + (W_SOURCE_OVERLAP * shared_n)
            + (W_TYPE_AFFINITY if same_type else 0.0)
        )
        g.add_edge(
            u,
            v,
            weight=base_weight,
            direct_link=has_direct,
            shared_sources=shared_n,
            type_affinity=same_type,
            adamic_adar=0.0,
        )

    # Signal 3: Adamic-Adar common-neighbor weighting (x1.5)
    if g.number_of_edges() > 0:
        for u, v, aa_val in nx.adamic_adar_index(g, list(g.edges())):
            if aa_val > 0 and g.has_edge(u, v):
                g[u][v]["adamic_adar"] = round(float(aa_val), 4)
                g[u][v]["weight"] = round(float(g[u][v]["weight"]) + W_ADAMIC_ADAR * float(aa_val), 4)

    if use_cache:
        try:
            payload = {
                "fingerprint": fp,
                "nodes": nodes,
                "edges": [[u, v, dict(data)] for u, v, data in g.edges(data=True)],
            }
            write_text_atomic(cache_path, json.dumps(payload, ensure_ascii=False))
        except OSError:
            pass

    return g, nodes


def expand_from_seeds(
    vault: Path,
    seed_paths: list[str],
    max_hops: int = 2,
    decay: float = 0.5,
    top_n: int = 6,
) -> list[dict[str, Any]]:
    """Expand search seeds across up to max_hops in the 4-signal graph."""
    g, nodes = build_graph(vault)
    valid_seeds = [s for s in seed_paths if s in g]
    if not valid_seeds:
        return []

    seed_set = set(valid_seeds)
    best_scores: dict[str, float] = {}
    reasons: dict[str, set[str]] = defaultdict(set)

    # Frontier holds (node, score_accum, hop)
    frontier: list[tuple[str, float, int]] = [(s, 1.0, 0) for s in valid_seeds]
    visited_best: dict[str, float] = {s: 1.0 for s in valid_seeds}

    while frontier:
        cur, cur_score, hop = frontier.pop(0)
        if hop >= max_hops:
            continue
        for nbr in g.neighbors(cur):
            edge = g[cur][nbr]
            w_norm = min(1.0, float(edge["weight"]) / 10.0)
            step_score = cur_score * w_norm * (decay ** (hop + 1))
            if nbr not in seed_set and step_score > best_scores.get(nbr, 0.0):
                best_scores[nbr] = step_score
            if edge.get("direct_link"):
                reasons[nbr].add(f"双链:{nodes[cur]['title']}")
            if edge.get("shared_sources", 0) > 0:
                reasons[nbr].add(f"同源:{nodes[cur]['title']}")
            if step_score > visited_best.get(nbr, 0.0):
                visited_best[nbr] = step_score
                frontier.append((nbr, step_score, hop + 1))

    ranked = sorted(best_scores.items(), key=lambda item: item[1], reverse=True)[:top_n]
    return [
        {
            "path": path,
            "title": nodes[path]["title"],
            "type": nodes[path]["type"],
            "graph_score": round(score, 4),
            "reasons": sorted(reasons[path])[:3],
        }
        for path, score in ranked
    ]


def get_node_neighbors(vault: Path, page_rel_path: str) -> dict[str, Any]:
    """Inspect 1-hop neighbors and signal breakdown for a specific wiki page."""
    g, nodes = build_graph(vault)
    if page_rel_path not in g:
        raise FileNotFoundError(f"图谱中未找到页面：{page_rel_path}")
    neighbors = []
    for nbr in g.neighbors(page_rel_path):
        edge = g[page_rel_path][nbr]
        neighbors.append({
            "path": nbr,
            "title": nodes[nbr]["title"],
            "type": nodes[nbr]["type"],
            "weight": round(float(edge["weight"]), 4),
            "direct_link": bool(edge["direct_link"]),
            "shared_sources": int(edge["shared_sources"]),
            "adamic_adar": float(edge["adamic_adar"]),
            "type_affinity": bool(edge["type_affinity"]),
        })
    neighbors.sort(key=lambda item: item["weight"], reverse=True)
    return {
        "page": nodes[page_rel_path],
        "degree": g.degree(page_rel_path),
        "neighbors": neighbors,
    }


def _adjusted_rand_index(labels_a: list[int], labels_b: list[int]) -> float:
    n = len(labels_a)
    if n < 2:
        return 1.0
    comb = lambda x: x * (x - 1) / 2  # noqa: E731
    cont = Counter(zip(labels_a, labels_b))
    sum_ij = sum(comb(v) for v in cont.values())
    sum_a = sum(comb(v) for v in Counter(labels_a).values())
    sum_b = sum(comb(v) for v in Counter(labels_b).values())
    expected = sum_a * sum_b / comb(n)
    max_idx = (sum_a + sum_b) / 2
    return 1.0 if max_idx == expected else (sum_ij - expected) / (max_idx - expected)


def compute_insights(vault: Path) -> dict[str, Any]:
    """Run Louvain community detection and extract knowledge gaps & surprising links."""
    g, nodes = build_graph(vault)
    total_nodes = g.number_of_nodes()
    total_edges = g.number_of_edges()

    if total_nodes == 0:
        return {
            "stats": {"nodes": 0, "edges": 0, "communities": 0},
            "communities": [],
            "isolated_pages": [],
            "sparse_communities": [],
            "bridge_nodes": [],
            "surprising_connections": [],
        }

    if total_edges > 0:
        raw_comms = list(nx.community.louvain_communities(g, weight="weight", seed=42))
    else:
        raw_comms = [{n} for n in g.nodes()]

    raw_comms.sort(key=lambda c: len(c), reverse=True)
    node_to_comm: dict[str, int] = {}
    communities_info: list[dict[str, Any]] = []
    sparse_communities: list[dict[str, Any]] = []

    for cid, members in enumerate(raw_comms):
        for m in members:
            node_to_comm[m] = cid
        sub = g.subgraph(members)
        n_mem = len(members)
        possible = n_mem * (n_mem - 1) / 2
        cohesion = round(sub.number_of_edges() / possible, 4) if possible > 0 else 1.0
        sorted_members = sorted(members, key=lambda m: g.degree(m), reverse=True)
        entry = {
            "community_id": cid,
            "size": n_mem,
            "cohesion": cohesion,
            "top_node": nodes[sorted_members[0]]["title"],
            "members": [{"path": m, "title": nodes[m]["title"], "type": nodes[m]["type"]} for m in sorted_members],
        }
        communities_info.append(entry)
        if n_mem >= 3 and cohesion < 0.15:
            sparse_communities.append({
                "community_id": cid,
                "size": n_mem,
                "cohesion": cohesion,
                "top_node": entry["top_node"],
            })

    isolated_pages = [
        {"path": n, "title": nodes[n]["title"], "type": nodes[n]["type"], "degree": int(g.degree(n))}
        for n in sorted(g.nodes())
        if g.degree(n) <= 1
    ]

    bridge_nodes: list[dict[str, Any]] = []
    for n in g.nodes():
        nbr_comms = {node_to_comm[nbr] for nbr in g.neighbors(n)}
        if len(nbr_comms) >= 3:
            bridge_nodes.append({
                "path": n,
                "title": nodes[n]["title"],
                "type": nodes[n]["type"],
                "connected_communities": len(nbr_comms),
                "degree": int(g.degree(n)),
            })
    bridge_nodes.sort(key=lambda item: item["connected_communities"], reverse=True)

    surprising: list[dict[str, Any]] = []
    for u, v, data in g.edges(data=True):
        cross_comm = node_to_comm.get(u) != node_to_comm.get(v)
        cross_type = nodes[u]["type"] != nodes[v]["type"]
        if cross_comm:
            deg_u, deg_v = g.degree(u), g.degree(v)
            asymmetry = abs(deg_u - deg_v) / max(1, max(deg_u, deg_v))
            surprise_score = round(
                2.0
                + (1.0 if cross_type else 0.0)
                + asymmetry
                + (0.5 if data.get("direct_link") else 0.0),
                4,
            )
            surprising.append({
                "source": {"path": u, "title": nodes[u]["title"], "type": nodes[u]["type"]},
                "target": {"path": v, "title": nodes[v]["title"], "type": nodes[v]["type"]},
                "cross_community": cross_comm,
                "cross_type": cross_type,
                "surprise_score": surprise_score,
            })
    surprising.sort(key=lambda item: item["surprise_score"], reverse=True)

    louvain_stability: dict[str, Any] = {"seeds": 0, "mean_ari": 1.0 if total_nodes < 2 else None, "reliable": False}
    if total_edges > 0 and 2 <= total_nodes <= 300:
        sorted_nodes = sorted(g.nodes())
        parts: list[list[int]] = []
        for s in (42, 43, 44, 45, 46):
            comms = nx.community.louvain_communities(g, weight="weight", seed=s)
            lab = {n: i for i, c in enumerate(comms) for n in c}
            parts.append([lab[n] for n in sorted_nodes])
        aris = [
            _adjusted_rand_index(parts[i], parts[j])
            for i in range(len(parts))
            for j in range(i + 1, len(parts))
        ]
        mean_ari = sum(aris) / len(aris) if aris else 1.0
        louvain_stability = {
            "seeds": len(parts),
            "mean_ari": round(mean_ari, 4),
            "reliable": mean_ari >= 0.80 and total_nodes >= 15,
        }

    return {
        "stats": {
            "nodes": total_nodes,
            "edges": total_edges,
            "communities": len(communities_info),
        },
        "louvain_stability": louvain_stability,
        "communities": communities_info,
        "isolated_pages": isolated_pages,
        "sparse_communities": sparse_communities,
        "bridge_nodes": bridge_nodes,
        "surprising_connections": surprising[:10],
    }
