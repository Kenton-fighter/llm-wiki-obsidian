"""Safe Vault-Engine split migration tool with SHA-256 verification and Obsidian Sync guard.

Default mode is dry-run (read-only, creates zero files or directories).
Pass --apply --confirm-sync-paused to copy pure Vault contents and verify 100% SHA-256 parity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

VAULT_DIRS = ("wiki", "raw", "inbox", ".obsidian")


def sha256_file(path: Path) -> str:
    """Stream-compute hex SHA-256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_vault_manifest(src_root: Path, include_agents: bool = False) -> dict[str, dict[str, Any]]:
    """Collect deterministic POSIX relative path -> {size, sha256} for pure Vault contents."""
    entries: dict[str, dict[str, Any]] = {}
    for dname in VAULT_DIRS:
        dpath = src_root / dname
        if not dpath.is_dir():
            continue
        for fpath in sorted(dpath.rglob("*")):
            if not fpath.is_file():
                continue
            rel = fpath.relative_to(src_root).as_posix()
            entries[rel] = {
                "size": fpath.stat().st_size,
                "sha256": sha256_file(fpath),
            }
    if include_agents:
        if (src_root / "AGENTS.md").is_file():
            p = src_root / "AGENTS.md"
            entries["AGENTS.md"] = {"size": p.stat().st_size, "sha256": sha256_file(p)}
        if (src_root / ".agents").is_dir():
            for fpath in sorted((src_root / ".agents").rglob("*")):
                if fpath.is_file():
                    rel = fpath.relative_to(src_root).as_posix()
                    entries[rel] = {"size": fpath.stat().st_size, "sha256": sha256_file(fpath)}
    return entries


def check_obsidian_sync_status(src_root: Path) -> dict[str, Any]:
    """Inspect .obsidian/core-plugins.json for enabled Obsidian Sync."""
    cp = src_root / ".obsidian" / "core-plugins.json"
    sync_enabled = False
    if cp.is_file():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            sync_enabled = bool(data.get("sync", False))
        except Exception:
            pass
    return {
        "sync_plugin_enabled": sync_enabled,
        "has_sync_ignore": (src_root / ".obsidian" / "sync.json").is_file(),
    }


def run_migration(
    src_root: Path,
    dst_vault: Path,
    *,
    apply: bool = False,
    include_agents: bool = False,
    allow_sync_override: bool = False,
    manifest_out: Path | None = None,
) -> dict[str, Any]:
    """Preview or execute Vault migration with Obsidian Sync safety guard and SHA-256 verification."""
    src_root = src_root.resolve()
    dst_vault = dst_vault.resolve()
    if src_root == dst_vault:
        raise ValueError("源目录与目标 Vault 目录不能相同")
    if dst_vault.is_relative_to(src_root):
        raise ValueError("拒绝将独立 Vault 嵌套在原工作区内部")

    sync_info = check_obsidian_sync_status(src_root)
    manifest = collect_vault_manifest(src_root, include_agents=include_agents)
    total_bytes = sum(v["size"] for v in manifest.values())

    summary: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "src_root": str(src_root),
        "dst_vault": str(dst_vault),
        "include_agents": include_agents,
        "obsidian_sync_detected": sync_info,
        "total_files": len(manifest),
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "dirs_included": [d for d in VAULT_DIRS if (src_root / d).is_dir()],
        "excluded_engine_items": [
            x
            for x in ("engine", "scripts", "tests", "eval", ".venv", ".wiki-runtime", "pyproject.toml", "uv.lock", ".git")
            if (src_root / x).exists()
        ],
        "verified": False,
    }

    if manifest_out is not None:
        manifest_out.parent.mkdir(parents=True, exist_ok=True)
        manifest_out.write_text(
            json.dumps({"summary": summary, "files": manifest}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if not apply:
        summary["next_step"] = "确认已暂停/断开 Obsidian Sync 后，附加 --apply --confirm-sync-paused 执行复制与 SHA-256 校验。"
        return summary

    if sync_info["sync_plugin_enabled"] and not allow_sync_override:
        raise RuntimeError(
            "检测到 .obsidian/core-plugins.json 中 Obsidian Sync 为开启状态！"
            "请先在 Obsidian 桌面端暂停/断开 Sync 并退出桌面端，再传 --confirm-sync-paused 执行。"
        )

    if dst_vault.exists() and any(dst_vault.iterdir()):
        raise FileExistsError(f"目标 Vault 目录非空，拒绝覆盖：{dst_vault}")

    dst_vault.mkdir(parents=True, exist_ok=True)
    copied = 0
    for rel in manifest:
        src_f = src_root / rel
        dst_f = dst_vault / rel
        dst_f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_f, dst_f)
        copied += 1

    mismatches: list[dict[str, str]] = []
    missing: list[str] = []
    for rel, expected in manifest.items():
        dst_f = dst_vault / rel
        if not dst_f.is_file():
            missing.append(rel)
            continue
        actual_sha = sha256_file(dst_f)
        if actual_sha != expected["sha256"]:
            mismatches.append({"path": rel, "expected": expected["sha256"], "actual": actual_sha})

    extra_files = [
        fpath.relative_to(dst_vault).as_posix()
        for fpath in sorted(dst_vault.rglob("*"))
        if fpath.is_file() and fpath.relative_to(dst_vault).as_posix() not in manifest
    ]

    verified = (copied == len(manifest)) and not missing and not mismatches and not extra_files
    summary.update({
        "copied_files": copied,
        "missing_files": missing,
        "sha256_mismatches": mismatches,
        "extra_files": extra_files,
        "verified": verified,
    })
    if not verified:
        raise RuntimeError(
            f"迁移后 SHA-256 校验失败：missing={len(missing)}, mismatches={len(mismatches)}, extra={len(extra_files)}"
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Safe Vault-Engine split migration tool (dry-run by default)")
    parser.add_argument("--src", required=True, help="Current combined repository root")
    parser.add_argument("--dst-vault", required=True, help="Target clean Vault directory (must be outside --src)")
    parser.add_argument("--include-agents", action="store_true", help="Also copy AGENTS.md and .agents/ into Vault")
    parser.add_argument("--manifest-out", help="Optional JSON path to write SHA-256 manifest")
    parser.add_argument("--apply", action="store_true", help="Execute file copy & SHA-256 verification")
    parser.add_argument(
        "--confirm-sync-paused",
        action="store_true",
        help="Confirm Obsidian Sync has been paused/disconnected before copying",
    )
    args = parser.parse_args(argv)

    res = run_migration(
        Path(args.src),
        Path(args.dst_vault),
        apply=args.apply,
        include_agents=args.include_agents,
        allow_sync_override=args.confirm_sync_paused,
        manifest_out=Path(args.manifest_out) if args.manifest_out else None,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
