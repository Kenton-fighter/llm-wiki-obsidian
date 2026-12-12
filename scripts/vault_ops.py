"""Core Windows-native vault operations: atomic writes, frontmatter, manifest, index, log, and Git checkpoints."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

CONTROL_WIKI_FILES = frozenset({
    "PURPOSE.md",
    "SCHEMA.md",
    "index.md",
    "overview.md",
    "log.md",
    "review.md",
})

WIKI_TYPE_ORDER = [
    ("source", "来源摘要（Sources）", "wiki/sources"),
    ("concept", "概念与理论（Concepts）", "wiki/concepts"),
    ("entity", "实体与工具（Entities）", "wiki/entities"),
    ("synthesis", "综合分析（Synthesis）", "wiki/synthesis"),
    ("comparison", "横向对比（Comparisons）", "wiki/comparisons"),
    ("query", "沉淀问答（Queries）", "wiki/queries"),
]

_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKILINK_RE = re.compile(r"!?\[\[([^\[\]\n]+)\]\]")
_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)", re.DOTALL)


class ConflictError(RuntimeError):
    """Raised when an atomic write detects an external modification via SHA-256 mismatch."""


def now_iso_local() -> str:
    """Return local ISO-8601 timestamp up to seconds."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    """Return local YYYY-MM-DD date string."""
    return datetime.now().strftime("%Y-%m-%d")


def rel_posix(path: Path, root: Path) -> str:
    """Return POSIX-style relative path even on Windows."""
    return path.resolve().relative_to(root.resolve()).as_posix()


def sha256_bytes(data: bytes) -> str:
    """Compute hex SHA-256 of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Compute hex SHA-256 of UTF-8 text."""
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    """Stream-compute hex SHA-256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def find_vault_root(start: Path | None = None) -> Path:
    """Resolve the vault root containing AGENTS.md or wiki/SCHEMA.md."""
    cur = (start or Path.cwd()).resolve()
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / "wiki" / "SCHEMA.md").is_file() or (
            (candidate / "AGENTS.md").is_file() and (candidate / "wiki").is_dir()
        ):
            return candidate
    raise FileNotFoundError(
        f"无法从 {cur} 向上定位知识库根目录（未找到 wiki/SCHEMA.md 或 AGENTS.md + wiki/）。"
    )


def read_text_utf8(path: Path) -> str:
    """Read UTF-8 text with fallback for legacy Chinese encodings."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def write_text_atomic(
    path: Path,
    content: str,
    expected_sha256: str | None = None,
) -> str:
    """Atomically write UTF-8 text via a same-directory temp file + os.replace.

    If expected_sha256 is provided, verifies the existing file's SHA-256 before
    replacing it so concurrent Obsidian edits are never silently overwritten.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if expected_sha256 is not None:
        if not path.exists():
            raise ConflictError(f"目标文件已不存在，无法验证预期哈希：{path}")
        actual = sha256_file(path)
        if actual != expected_sha256:
            raise ConflictError(
                f"检测到并发修改冲突（{path.name}）：预期 {expected_sha256[:12]}，实际 {actual[:12]}。"
            )

    encoded = content.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".md", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return sha256_bytes(encoded)


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter and body. Returns ({}, text) if no valid frontmatter exists."""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    raw_yaml = m.group(1)
    body = text[m.end():]
    try:
        loaded = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return {}, text
    if not isinstance(loaded, dict):
        return {}, text
    return loaded, body


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Serialize YAML frontmatter and Markdown body cleanly with UTF-8 Unicode preserved."""
    dumped = yaml.safe_dump(
        meta,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=120,
    ).strip()
    clean_body = body.lstrip("\r\n")
    return f"---\n{dumped}\n---\n\n{clean_body}" if clean_body else f"---\n{dumped}\n---\n"


def strip_code_spans(text: str) -> str:
    """Remove fenced and inline code spans before scanning links."""
    no_fence = _FENCED_CODE_RE.sub("", text)
    return _INLINE_CODE_RE.sub("", no_fence)


def extract_wikilinks(text: str, include_embeds: bool = False) -> list[str]:
    """Extract Obsidian [[Target]] names, stripping |alias and #heading, ignoring code blocks."""
    cleaned = strip_code_spans(text)
    results: list[str] = []
    seen: set[str] = set()
    for m in _WIKILINK_RE.finditer(cleaned):
        full = m.group(0)
        if not include_embeds and full.startswith("!"):
            continue
        inner = m.group(1).strip()
        target = inner.split("|", 1)[0].split("#", 1)[0].strip()
        if target and target not in seen:
            seen.add(target)
            results.append(target)
    return results


def is_content_wiki_page(path: Path, vault: Path) -> bool:
    """Return True if path is a knowledge content Markdown page under wiki/."""
    if path.suffix.lower() != ".md":
        return False
    try:
        rel = path.resolve().relative_to((vault / "wiki").resolve())
    except ValueError:
        return False
    if len(rel.parts) == 1 and rel.name in CONTROL_WIKI_FILES:
        return False
    return True


def iter_content_wiki_pages(vault: Path) -> list[Path]:
    """List all content Markdown pages under wiki/ sorted deterministically."""
    wiki_dir = vault / "wiki"
    if not wiki_dir.is_dir():
        return []
    pages = [p for p in wiki_dir.rglob("*.md") if is_content_wiki_page(p, vault)]
    pages.sort(key=lambda p: rel_posix(p, vault))
    return pages


def _runtime_dir(vault: Path) -> Path:
    rt = vault / ".wiki-runtime"
    rt.mkdir(parents=True, exist_ok=True)
    return rt


def manifest_path(vault: Path) -> Path:
    """Return path to .wiki-runtime/manifest.json."""
    return _runtime_dir(vault) / "manifest.json"


def load_manifest(vault: Path) -> dict[str, Any]:
    """Load runtime manifest or return initialized defaults."""
    p = manifest_path(vault)
    if not p.is_file():
        return {
            "version": 1,
            "ingest_count": 0,
            "sources": {},
        }
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("version", 1)
            data.setdefault("ingest_count", 0)
            data.setdefault("sources", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "ingest_count": 0, "sources": {}}


def save_manifest(vault: Path, data: dict[str, Any]) -> None:
    """Atomically save .wiki-runtime/manifest.json."""
    p = manifest_path(vault)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    write_text_atomic(p, text)


def get_calibration_status(vault: Path) -> dict[str, Any]:
    """Return current ingest calibration status (first 3 ingests require confirmation)."""
    manifest = load_manifest(vault)
    count = int(manifest.get("ingest_count", 0))
    return {
        "ingest_count": count,
        "calibration_limit": 3,
        "calibration_mode": count < 3,
        "remaining_calibration_ingests": max(0, 3 - count),
    }


def _unique_destination(dest: Path) -> Path:
    """Ensure destination path does not collide with an existing different file."""
    if not dest.exists():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    idx = 2
    while True:
        candidate = dest.with_name(f"{stem}_{idx}{suffix}")
        if not candidate.exists():
            return candidate
        idx += 1


def list_inbox_files(vault: Path) -> list[Path]:
    """List actionable files currently in inbox/ (ignoring .gitkeep)."""
    inbox = vault / "inbox"
    if not inbox.is_dir():
        return []
    files = [
        p for p in inbox.rglob("*")
        if p.is_file() and p.name != ".gitkeep" and not p.name.startswith("~$")
    ]
    files.sort(key=lambda p: rel_posix(p, vault))
    return files


def archive_inbox(
    vault: Path,
    target_files: list[Path] | None = None,
) -> dict[str, Any]:
    """Move files from inbox/ into raw/sources/ with SHA-256 deduplication."""
    inbox = vault / "inbox"
    raw_sources = vault / "raw" / "sources"
    raw_sources.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(vault)
    sources_map: dict[str, Any] = manifest.setdefault("sources", {})

    existing_hashes: dict[str, str] = {}
    for rel_path, info in sources_map.items():
        digest = info.get("sha256")
        if digest and (vault / rel_path).is_file():
            existing_hashes[digest] = rel_path

    candidates = (
        [p.resolve() for p in target_files]
        if target_files is not None
        else list_inbox_files(vault)
    )

    archived: list[dict[str, Any]] = []
    skipped_duplicates: list[dict[str, Any]] = []

    for src in candidates:
        if not src.is_file():
            continue
        digest = sha256_file(src)
        if digest in existing_hashes:
            skipped_duplicates.append({
                "inbox_path": rel_posix(src, vault),
                "existing_raw_path": existing_hashes[digest],
                "sha256": digest,
            })
            continue

        try:
            rel_inside_inbox = src.resolve().relative_to(inbox.resolve())
        except ValueError:
            rel_inside_inbox = Path(src.name)

        dest = _unique_destination(raw_sources / rel_inside_inbox)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))

        rel_dest = rel_posix(dest, vault)
        sources_map[rel_dest] = {
            "sha256": digest,
            "size_bytes": dest.stat().st_size,
            "archived_at": now_iso_local(),
            "original_name": src.name,
        }
        existing_hashes[digest] = rel_dest
        archived.append({
            "raw_path": rel_dest,
            "sha256": digest,
            "size_bytes": dest.stat().st_size,
        })

    save_manifest(vault, manifest)
    return {
        "archived": archived,
        "skipped_duplicates": skipped_duplicates,
        "remaining_inbox": [rel_posix(p, vault) for p in list_inbox_files(vault)],
    }


def _infer_page_type(path: Path, meta: dict[str, Any], vault: Path) -> str:
    declared = str(meta.get("type", "")).strip().lower()
    if declared in {t for t, _, _ in WIKI_TYPE_ORDER}:
        return declared
    rel = rel_posix(path, vault)
    for type_key, _, folder in WIKI_TYPE_ORDER:
        if rel.startswith(folder + "/"):
            return type_key
    return "other"


def rebuild_index(vault: Path) -> dict[str, Any]:
    """Deterministically rebuild wiki/index.md from all content pages under wiki/."""
    pages = iter_content_wiki_pages(vault)
    grouped: dict[str, list[dict[str, str]]] = {t: [] for t, _, _ in WIKI_TYPE_ORDER}
    grouped["other"] = []

    for page in pages:
        text = read_text_utf8(page)
        meta, _ = parse_frontmatter(text)
        ptype = _infer_page_type(page, meta, vault)
        title = str(meta.get("title") or page.stem).strip()
        summary = str(meta.get("summary") or "").strip().replace("\n", " ")
        status = str(meta.get("status") or "draft").strip()
        updated = str(meta.get("updated") or "").strip()
        grouped.setdefault(ptype, []).append({
            "stem": page.stem,
            "title": title,
            "summary": summary,
            "status": status,
            "updated": updated,
            "rel_path": rel_posix(page, vault),
        })

    lines = [
        "# 知识库索引（Index）",
        "",
        "> 本文件由 `scripts/vault_ops.py` 自动确定性重建，请勿手动大段改写，也不要让 Agent 全量重写。",
        f"> 最后重建：{now_iso_local()} ｜ 总页面数：{len(pages)}",
        "",
    ]

    if not pages:
        lines.append("_知识库尚无正文页面。请先将资料放入 `inbox/` 并对 Agent 说「处理 inbox」。_")
    else:
        sections = list(WIKI_TYPE_ORDER) + [("other", "其他页面（Other）", "wiki")]
        for type_key, heading, _ in sections:
            items = grouped.get(type_key, [])
            if not items:
                continue
            items.sort(key=lambda item: item["title"].lower())
            lines.append(f"## {heading}（{len(items)}）")
            lines.append("")
            for item in items:
                link = f"[[{item['stem']}]]" if item["stem"] == item["title"] else f"[[{item['stem']}|{item['title']}]]"
                meta_bits = [bit for bit in (item["status"], item["updated"]) if bit]
                meta_str = f" `{' · '.join(meta_bits)}`" if meta_str_flag(meta_bits) else ""
                summary_str = f" — {item['summary']}" if item["summary"] else ""
                lines.append(f"- {link}{meta_str}{summary_str}")
            lines.append("")

    content = "\n".join(lines).rstrip() + "\n"
    index_path = vault / "wiki" / "index.md"
    new_sha = write_text_atomic(index_path, content)
    return {
        "index_path": rel_posix(index_path, vault),
        "total_pages": len(pages),
        "counts": {k: len(v) for k, v in grouped.items() if v},
        "sha256": new_sha,
    }


def meta_str_flag(bits: list[str]) -> bool:
    return bool(bits)


def append_log(
    vault: Path,
    action: str,
    summary: str,
    files: list[str] | None = None,
) -> dict[str, Any]:
    """Prepend an operation record to wiki/log.md (newest first) and update ingest_count."""
    log_path = vault / "wiki" / "log.md"
    ts = now_iso_local()
    entry_lines = [f"### [{ts}] {action.upper()} — {summary}"]
    if files:
        for f in files:
            entry_lines.append(f"- `{f}`")
    entry_block = "\n".join(entry_lines)

    if log_path.is_file():
        existing = read_text_utf8(log_path)
    else:
        existing = "# 操作日志（Log）\n\n## 操作记录\n\n"

    marker = "## 操作记录"
    placeholder = "- （尚未产生操作记录）"
    cleaned = existing.replace(placeholder + "\n", "").replace(placeholder, "")
    if marker in cleaned:
        before, after = cleaned.split(marker, 1)
        new_content = f"{before}{marker}\n\n{entry_block}\n\n{after.lstrip()}".rstrip() + "\n"
    else:
        new_content = f"{cleaned.rstrip()}\n\n{marker}\n\n{entry_block}\n"

    write_text_atomic(log_path, new_content)

    manifest = load_manifest(vault)
    if action.lower() == "ingest":
        manifest["ingest_count"] = int(manifest.get("ingest_count", 0)) + 1
        save_manifest(vault, manifest)

    return {
        "log_path": rel_posix(log_path, vault),
        "timestamp": ts,
        "action": action,
        "ingest_count": int(manifest.get("ingest_count", 0)),
        "calibration_mode": int(manifest.get("ingest_count", 0)) < 3,
    }


def git_checkpoint(vault: Path, message: str | None = None) -> dict[str, Any]:
    """Create a Git checkpoint commit if there are workspace changes."""
    if not (vault / ".git").exists():
        return {"committed": False, "reason": "未检测到 .git 仓库。"}

    status_proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(vault),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if status_proc.returncode != 0:
        return {"committed": False, "reason": status_proc.stderr.strip()}
    if not status_proc.stdout.strip():
        return {"committed": False, "reason": "工作区无变更，跳过检查点提交。"}

    add_proc = subprocess.run(
        ["git", "add", "-A"],
        cwd=str(vault),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if add_proc.returncode != 0:
        return {"committed": False, "reason": add_proc.stderr.strip()}

    commit_msg = message or f"wiki: checkpoint {now_iso_local()}"
    cmd = ["git"]
    name_check = subprocess.run(["git", "config", "user.name"], cwd=str(vault), capture_output=True, text=True)
    email_check = subprocess.run(["git", "config", "user.email"], cwd=str(vault), capture_output=True, text=True)
    if not name_check.stdout.strip() or not email_check.stdout.strip():
        cmd.extend(["-c", "user.name=Wiki Agent", "-c", "user.email=wiki-agent@local"])
    cmd.extend(["commit", "-m", commit_msg])

    commit_proc = subprocess.run(
        cmd,
        cwd=str(vault),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if commit_proc.returncode != 0:
        return {"committed": False, "reason": commit_proc.stderr.strip() or commit_proc.stdout.strip()}

    rev_proc = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(vault),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return {
        "committed": True,
        "commit_sha": rev_proc.stdout.strip(),
        "message": commit_msg,
    }
