"""Production tests for Vault-Engine physical split, fail-closed resolution, external runtime,
dual/monorepo git checkpoint boundaries, and SHA-256 dry-run migration.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from migrate_vault import collect_vault_manifest, run_migration
from vault_ops import (
    VaultResolutionError,
    git_checkpoint,
    resolve_models_dir,
    resolve_runtime_dir,
    resolve_vault_root,
)


def _init_git(path: Path, msg: str = "init") -> None:
    subprocess.run(["git", "init"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=str(path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=str(path), check=True, capture_output=True)


def _make_sample_combined_repo(root: Path) -> None:
    for d in ("wiki/concepts", "wiki/sources", "raw/sources", "raw/extracted", "inbox", ".obsidian", "scripts", "tests"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (root / "wiki" / "PURPOSE.md").write_text("# PURPOSE\n", encoding="utf-8")
    (root / "wiki" / "concepts" / "测试概念.md").write_text(
        "---\ntitle: 测试概念\ntype: concept\nstatus: mature\ncreated: 2026-12-13\nupdated: 2026-12-13\ntags: [领域/测试]\nsources: [raw/sources/a.md]\nsummary: 测试\n---\n关联 [[来源A]]。\n",
        encoding="utf-8",
    )
    (root / "wiki" / "sources" / "a.md").write_text(
        "---\ntitle: 来源A\ntype: source\nstatus: mature\ncreated: 2026-12-13\nupdated: 2026-12-13\ntags: [领域/测试]\nsources: [raw/sources/a.md]\nsummary: 来源A\n---\n讨论 [[测试概念]]。\n",
        encoding="utf-8",
    )
    (root / "raw" / "sources" / "a.md").write_text("source a", encoding="utf-8")
    (root / "inbox" / "pending.md").write_text("pending inbox doc", encoding="utf-8")
    (root / ".obsidian" / "core-plugins.json").write_text(json.dumps({"sync": True}), encoding="utf-8")
    (root / ".obsidian" / "app.json").write_text(json.dumps({"attachmentFolderPath": "wiki/media"}), encoding="utf-8")
    (root / "scripts" / "stub.py").write_text("# engine\n", encoding="utf-8")
    (root / ".wiki-runtime" / "models").mkdir(parents=True, exist_ok=True)


def test_fail_closed_vault_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WIKI_VAULT", raising=False)
    engine = tmp_path / "engine"
    engine.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()

    with pytest.raises(VaultResolutionError):
        resolve_vault_root(start=engine, engine_root=engine)
    with pytest.raises(VaultResolutionError):
        resolve_vault_root(cli_vault=str(engine))
    with pytest.raises(VaultResolutionError):
        resolve_vault_root(cli_vault=str(empty))

    vault = tmp_path / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")

    # .wiki-vault.json pointer resolution
    (engine / ".wiki-vault.json").write_text(json.dumps({"vault_path": str(vault)}), encoding="utf-8")
    assert resolve_vault_root(start=engine, engine_root=engine) == vault.resolve()
    assert resolve_vault_root(cli_vault=str(vault), start=engine) == vault.resolve()

    # Broken pointer fails closed
    (engine / ".wiki-vault.json").write_text(json.dumps({"vault_path": str(empty)}), encoding="utf-8")
    with pytest.raises(VaultResolutionError):
        resolve_vault_root(start=engine, engine_root=engine)


def test_pointer_isolation_does_not_leak_to_other_vaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WIKI_VAULT", raising=False)
    monkeypatch.delenv("WIKI_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("WIKI_MODELS_DIR", raising=False)

    engine = tmp_path / "engine"
    (engine / "wiki").mkdir(parents=True)
    # Simulate legacy backup wiki/ still sitting inside engine dir
    (engine / "wiki" / "SCHEMA.md").write_text("# LEGACY\n", encoding="utf-8")

    real_vault = tmp_path / "real_vault"
    (real_vault / "wiki").mkdir(parents=True)
    (real_vault / "wiki" / "SCHEMA.md").write_text("# REAL\n", encoding="utf-8")

    other_vault = tmp_path / "other_vault"
    (other_vault / "wiki").mkdir(parents=True)
    (other_vault / "wiki" / "SCHEMA.md").write_text("# OTHER\n", encoding="utf-8")

    ext_rt = tmp_path / "ext_rt"
    (engine / ".wiki-vault.json").write_text(
        json.dumps({"vault_path": str(real_vault), "runtime_dir": str(ext_rt), "models_dir": str(ext_rt / "models")}),
        encoding="utf-8",
    )

    monkeypatch.chdir(engine)
    # Even with legacy wiki/ in engine, .wiki-vault.json wins
    assert resolve_vault_root(start=engine, engine_root=engine) == real_vault.resolve()
    # Matching vault uses external runtime & models
    assert resolve_runtime_dir(real_vault) == ext_rt.resolve()
    assert resolve_models_dir(real_vault) == (ext_rt / "models").resolve()
    # Unrelated temp vault NEVER leaks into ext_rt!
    assert resolve_runtime_dir(other_vault) == (other_vault / ".wiki-runtime").resolve()


def test_migrate_vault_dry_run_sync_guard_and_sha256_parity(tmp_path: Path) -> None:
    combined = tmp_path / "combined"
    _make_sample_combined_repo(combined)
    dst_vault = tmp_path / "clean_vault"

    dry = run_migration(combined, dst_vault, apply=False)
    assert dry["mode"] == "dry_run"
    assert dry["obsidian_sync_detected"]["sync_plugin_enabled"] is True
    assert not dst_vault.exists()

    with pytest.raises(RuntimeError, match="Obsidian Sync"):
        run_migration(combined, dst_vault, apply=True, allow_sync_override=False)

    applied = run_migration(combined, dst_vault, apply=True, allow_sync_override=True)
    assert applied["verified"] is True
    assert applied["sha256_mismatches"] == []
    assert not (dst_vault / "scripts").exists()
    assert not (dst_vault / ".wiki-runtime").exists()
    assert collect_vault_manifest(combined) == collect_vault_manifest(dst_vault)


def test_dual_cwd_cli_and_external_runtime_and_git_boundaries(tmp_path: Path) -> None:
    combined = tmp_path / "combined"
    _make_sample_combined_repo(combined)
    vault = tmp_path / "vault"
    run_migration(combined, vault, apply=True, allow_sync_override=True)
    _init_git(vault, "init clean vault")

    engine = Path(__file__).resolve().parent.parent
    runtime = tmp_path / "ext_runtime"
    models = tmp_path / "ext_models"

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["WIKI_RUNTIME_DIR"] = str(runtime)
    env["WIKI_MODELS_DIR"] = str(models)

    def run_cli(cwd: Path, args: list[str], extra_env: dict[str, str] | None = None) -> dict:
        e = env.copy()
        if extra_env:
            e.update(extra_env)
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "wiki_cli.py"), *args],
            cwd=str(cwd),
            env=e,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"CLI failed ({args}): {proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout)

    # View 1: CWD = engine/, --vault <vault>
    st1 = run_cli(engine, ["--vault", str(vault), "status", "--json"])
    assert Path(st1["vault_root"]).resolve() == vault.resolve()
    assert st1["wiki_page_count"] == 2

    # View 2: CWD = engine/, WIKI_VAULT=<vault>
    st2 = run_cli(engine, ["status", "--json"], extra_env={"WIKI_VAULT": str(vault)})
    assert Path(st2["vault_root"]).resolve() == vault.resolve()

    # View 3: CWD = vault/, auto-resolved
    idx = run_cli(vault, ["index", "--no-vector", "--json"])
    assert idx["wiki_index"]["total_pages"] == 2
    srch = run_cli(vault, ["search", "测试概念", "--no-vector", "--json"])
    assert len(srch["results"]) >= 1
    lint_res = run_cli(vault, ["lint", "--json"])
    assert lint_res["healthy"] is True

    # Ensure vault/.wiki-runtime was NEVER created
    assert not (vault / ".wiki-runtime").exists()
    assert (runtime / "search.db").is_file()
    assert (runtime / "graph_cache.json").is_file()

    # Dual-repo git checkpoint commits only vault
    log_res = run_cli(vault, ["log", "--action", "init", "--summary", "test log", "--json"])
    assert log_res["log_path"] == "wiki/log.md"
    ckpt = run_cli(vault, ["checkpoint", "-m", "wiki: split test", "--json"])
    assert ckpt["committed"] is True
    assert ckpt["layout"] == "dual_repo"

    # Unmarked ancestor git repo (not tracking sub_vault) refuses silent commit
    parent_repo = tmp_path / "parent_repo"
    parent_repo.mkdir(parents=True)
    (parent_repo / "unrelated.txt").write_text("parent", encoding="utf-8")
    _init_git(parent_repo, "init parent")
    (parent_repo / "sub_vault" / "wiki").mkdir(parents=True)
    (parent_repo / "sub_vault" / "wiki" / "SCHEMA.md").write_text("# S\n", encoding="utf-8")
    (parent_repo / "sub_vault" / "wiki" / "note.md").write_text("new", encoding="utf-8")
    refused = git_checkpoint(parent_repo / "sub_vault")
    assert refused["committed"] is False
    assert "拒绝" in refused["reason"]

    # Marked monorepo commits ONLY sub_vault paths (even with unrelated staged files in engine/)
    (parent_repo / ".wiki-monorepo").write_text("vault=sub_vault\n", encoding="utf-8")
    (parent_repo / "engine_dirty.py").write_text("# dirty\n", encoding="utf-8")
    (parent_repo / "engine").mkdir(exist_ok=True)
    (parent_repo / "engine" / "staged_outside.py").write_text("# staged outside vault\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "engine/staged_outside.py"],
        cwd=str(parent_repo),
        check=True,
        capture_output=True,
    )
    mono_ckpt = git_checkpoint(parent_repo / "sub_vault")
    assert mono_ckpt["committed"] is True
    assert mono_ckpt["layout"] == "monorepo_subdir"
    mono_st = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=str(parent_repo), capture_output=True, text=True).stdout
    assert "engine_dirty.py" in mono_st
    assert "A  engine/staged_outside.py" in mono_st


def test_1b_monorepo_engine_and_vault_subdirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WIKI_VAULT", raising=False)
    monkeypatch.delenv("WIKI_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("WIKI_MODELS_DIR", raising=False)

    repo = tmp_path / "mono_1b"
    (repo / "engine" / "scripts").mkdir(parents=True)
    (repo / "vault" / "wiki").mkdir(parents=True)
    (repo / "vault" / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (repo / ".wiki-monorepo").write_text("vault=vault\nengine=engine\n", encoding="utf-8")
    (repo / ".wiki-vault.json").write_text(
        json.dumps({"vault_path": "vault", "runtime_dir": ".wiki-runtime", "models_dir": ".wiki-runtime/models"}),
        encoding="utf-8",
    )

    expected_vault = (repo / "vault").resolve()
    expected_rt = (repo / ".wiki-runtime").resolve()

    for cwd in (repo, repo / "engine", repo / "vault", repo / "vault" / "wiki"):
        monkeypatch.chdir(cwd)
        resolved = resolve_vault_root(start=cwd, engine_root=repo / "engine")
        assert resolved == expected_vault
        assert resolve_runtime_dir(resolved) == expected_rt
    assert not (repo / "vault" / ".wiki-runtime").exists()


def test_nested_dual_repo_without_monorepo_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """G2: Nested dual-repo isolates outer open-source engine git from inner vault/.git."""
    monkeypatch.delenv("WIKI_VAULT", raising=False)
    outer = tmp_path / "outer_engine"
    (outer / "engine" / "scripts").mkdir(parents=True)
    (outer / ".gitignore").write_text("/vault/\n.wiki-vault.json\n", encoding="utf-8")
    (outer / "engine" / "scripts" / "cli.py").write_text("# engine\n", encoding="utf-8")
    _init_git(outer, "init outer engine")

    vault = outer / "vault"
    (vault / "wiki").mkdir(parents=True)
    (vault / "wiki" / "SCHEMA.md").write_text("# SCHEMA\n", encoding="utf-8")
    (vault / "wiki" / "note.md").write_text("note\n", encoding="utf-8")

    # Without vault/.git and without .wiki-monorepo, git_checkpoint MUST refuse fail-closed
    refused = git_checkpoint(vault)
    assert refused["committed"] is False
    assert "拒绝" in refused["reason"]

    # With inner vault/.git initialized, checkpoint commits strictly to vault/.git and keeps outer clean
    _init_git(vault, "init inner vault")
    (vault / "wiki" / "note2.md").write_text("new page\n", encoding="utf-8")
    ckpt = git_checkpoint(vault, message="vault: add note2")
    assert ckpt["committed"] is True
    assert ckpt["layout"] == "dual_repo"
    assert Path(ckpt["repo_root"]).resolve() == vault.resolve()
    outer_st = subprocess.run(["git", "status", "--porcelain"], cwd=str(outer), capture_output=True, text=True).stdout
    assert outer_st.strip() == ""
