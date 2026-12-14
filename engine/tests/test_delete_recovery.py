"""Exercise deletion and recovery only against synthetic vaults."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import cascade_delete as deletion
from page_gateway import HEADING_ANCHOR, HTML_START
from vault_ops import ConflictError, parse_frontmatter

SOURCE = "raw/sources/a.md"
SUMMARY = "wiki/sources/a.md"
NOTES = f"{HTML_START}\r\n{HEADING_ANCHOR}\r\n我的批注 ![[keep.webp]]\r\n"


@pytest.fixture
def vault(tmp_path):
    for folder in ("raw/sources", "raw/extracted", "wiki/sources", "wiki/concepts", "wiki/media"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "wiki/SCHEMA.md").write_bytes(b"schema")
    (tmp_path / SOURCE).write_bytes(b"source")
    (tmp_path / SUMMARY).write_bytes(b"---\ntype: source\nsources: [raw/sources/a.md]\n---\n\nsummary\n")
    return tmp_path


def test_protected_summary(vault):
    page = vault / SUMMARY
    page.write_bytes(page.read_bytes() + NOTES.encode())
    plan = deletion.plan_cascade_delete(vault, SOURCE)
    assert not plan["pages_to_delete"]
    assert plan["protected_pages"] == [SUMMARY]
    deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert meta["status"] == "review" and meta["sources"] == []
    assert page.read_bytes().endswith(NOTES.encode())
    assert not (vault / SOURCE).exists()


def snapshot(vault):
    return {p.relative_to(vault).as_posix(): p.read_bytes()
            for p in vault.rglob("*") if p.is_file() and ".wiki-runtime" not in p.parts}


def populate(vault):
    for name in ("one", "two"):
        (vault / f"wiki/concepts/{name}.md").write_bytes(
            b"---\ntype: concept\nsources: [raw/sources/a.md, raw/sources/b.md]\n---\n\n[[a]]\n"
        )
    (vault / "raw/extracted/a.md").write_bytes(b"---\nsource_file: raw/sources/a.md\n---\n\ntext")
    (vault / "wiki/index.md").write_bytes(b"previous index")
    (vault / "wiki/media/demo.webp").write_bytes(b"media")
    (vault / SUMMARY).write_bytes((vault / SUMMARY).read_bytes() + b"![[demo.webp]]\n")


def test_failure_on_second_update(vault, monkeypatch):
    populate(vault)
    before = snapshot(vault)
    write = deletion.PageGateway.write_page
    calls = []

    def fail_second(self, path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 2:
            raise ConflictError("second update")
        return write(self, path, *args, **kwargs)

    monkeypatch.setattr(deletion.PageGateway, "write_page", fail_second)
    with pytest.raises(ConflictError, match="second update"):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    assert len(calls) == 2
    assert snapshot(vault) == before


def test_preview_token_rejects_changed_page_and_repeat(vault):
    populate(vault)
    before = snapshot(vault)
    plan = deletion.plan_cascade_delete(vault, SOURCE)
    assert before == snapshot(vault)
    page = vault / SUMMARY
    page.write_bytes(page.read_bytes() + NOTES.encode())
    changed = snapshot(vault)
    with pytest.raises(ConflictError):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False, expected_plan=plan["plan_hash"])
    assert snapshot(vault) == changed
    deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    after = snapshot(vault)
    with pytest.raises(ValueError):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    assert snapshot(vault) == after


def cli(vault, *args):
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "wiki_cli.py"), "--vault", str(vault), "delete", *args, "--json"],
        capture_output=True, encoding="utf-8",
    )
    assert result.stdout, result.stderr
    return result.returncode, json.loads(result.stdout)


def test_interrupted_delete_blocks_apply_until_recovered(vault, monkeypatch):
    populate(vault)
    before = snapshot(vault)
    code, plan = cli(vault, SOURCE)
    assert code == 0 and snapshot(vault) == before

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(deletion, "save_manifest", interrupt)
    with pytest.raises(KeyboardInterrupt):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    assert not (vault / SOURCE).exists()
    assert cli(vault, SOURCE, "--apply", "--no-vector")[0] == 3
    assert cli(vault, "--recover") == (0, {"recovered": True, "target_source": SOURCE})
    assert snapshot(vault) == before
    assert cli(vault, SOURCE, "--apply", "--expected-plan", plan["plan_hash"], "--no-vector")[0] == 0


@pytest.mark.parametrize("failure", ["unlink", "manifest", "index", "search"])
def test_failure_restores_affected_files(vault, failure, monkeypatch):
    populate(vault)
    manifest = deletion.manifest_path(vault)
    original = b'{"sources":{"raw/sources/a.md":{}},"ingest_count":5}'
    manifest.write_bytes(original)
    before = snapshot(vault)
    if failure == "unlink":
        unlink = Path.unlink

        def fail_source(path, *args, **kwargs):
            if path == vault / SOURCE:
                raise PermissionError("injected")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", fail_source)
    else:
        name = {"manifest": "save_manifest", "index": "rebuild_index", "search": "update_search_index"}[failure]
        operation = getattr(deletion, name)

        def fail_after_write(*args, **kwargs):
            operation(*args, **kwargs)
            monkeypatch.setattr(deletion, name, operation)
            raise OSError("injected")

        monkeypatch.setattr(deletion, name, fail_after_write)
    with pytest.raises(OSError, match="injected"):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    assert snapshot(vault) == before
    assert manifest.read_bytes() == original
    assert not (manifest.parent / "delete-pending").exists()


def test_recovery_preserves_later_human_edit(vault, monkeypatch):
    populate(vault)
    changed = vault / "wiki/concepts/one.md"

    def edit_then_fail(*args, **kwargs):
        changed.write_bytes(changed.read_bytes() + NOTES.encode())
        raise OSError("disk full")

    monkeypatch.setattr(deletion, "save_manifest", edit_then_fail)
    with pytest.raises(ConflictError):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    with pytest.raises(ConflictError):
        deletion.recover_cascade_delete(vault)
    assert changed.read_bytes().endswith(NOTES.encode())
    assert (vault / SOURCE).is_file() and (vault / SUMMARY).is_file()


def test_malformed_manifest_stops_before_mutation(vault):
    populate(vault)
    manifest = deletion.manifest_path(vault)
    manifest.write_bytes(b"{bad")
    before = snapshot(vault)
    with pytest.raises(ConflictError):
        deletion.apply_cascade_delete(vault, SOURCE, use_vector=False)
    assert snapshot(vault) == before
    assert manifest.read_bytes() == b"{bad"
