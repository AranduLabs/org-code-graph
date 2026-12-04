import io
import json
import tarfile

import pytest
from typer.testing import CliRunner

from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.db.client import GraphDB
from org_code_graph.portable import PortableError, export_store, import_store, read_manifest
from tests.test_phase4_cli_mcp import invoke, seeded, workspace  # noqa: F401 (fixtures)

runner = CliRunner()


def test_export_import_roundtrip_skips_reindexing(seeded, tmp_path, monkeypatch):
    archive = tmp_path / "share" / "graph.tgz"
    out = invoke("export", archive, "-c", seeded)
    assert archive.exists() and "3 symbols" in " ".join(out.split())  # rich wraps long tmp paths
    manifest = read_manifest(archive)
    assert manifest["stats"]["Repository"] == 1 and manifest["embedding"]["backend"] == "hash"
    assert manifest["sources"][0]["provider"] == "local"
    assert "token" not in json.dumps(manifest).lower().replace("token_env", "")

    mate = tmp_path / "coworker"
    mate.mkdir()
    monkeypatch.chdir(mate)
    out = invoke("import", archive)
    assert "imported 1 repos" in out and (mate / "org-code-graph.yaml").exists()
    cfg = load_config(mate / "org-code-graph.yaml")
    assert cfg.embedding_backend == "hash" and cfg.db_path == str(mate / ".org-code-graph/graph")

    st = json.loads(invoke("status", "--json"))
    assert st["Symbol"] == 3 and st["Branch"] == 2
    report = json.loads(invoke("sync", "--json"))
    assert report["blobs_indexed"] == 0 and report["branches_unchanged"] == 2 and not report["errors"]


def test_import_refuses_to_overwrite_without_force(seeded, tmp_path):
    archive = tmp_path / "g.tgz"
    cfg = load_config(seeded)
    export_store(cfg, archive)
    with pytest.raises(PortableError, match="already has a database"):
        import_store(cfg, archive)
    result = import_store(cfg, archive, force=True)
    assert result["backup"] and (tmp_path / result["backup"]).exists()
    with GraphDB(cfg.db_path) as db:
        assert db.query("MATCH (s:Symbol) RETURN count(s) AS n")[0]["n"] == 3


def test_export_refuses_while_store_is_in_use(seeded, tmp_path):
    cfg = load_config(seeded)
    with GraphDB(cfg.db_path):
        with pytest.raises(PortableError, match="in use"):
            export_store(cfg, tmp_path / "g.tgz")
    assert runner.invoke(cli, ["export", str(tmp_path / "x.tgz"), "-c", str(tmp_path / "missing.yaml")]).exit_code == 2


def test_import_rejects_unsafe_or_foreign_archives(seeded, tmp_path):
    cfg = load_config(seeded)
    good = tmp_path / "good.tgz"
    export_store(cfg, good)
    manifest = read_manifest(good)

    evil = tmp_path / "evil.tgz"
    with tarfile.open(evil, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        ti = tarfile.TarInfo("manifest.json")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
        payload = tarfile.TarInfo("graph/../../escape.txt")
        payload.size = 1
        tar.addfile(payload, io.BytesIO(b"x"))
    target = load_config(seeded)
    target.db_path = str(tmp_path / "fresh" / "graph")
    with pytest.raises(PortableError, match="unsafe path"):
        import_store(target, evil)
    assert not (tmp_path / "escape.txt").exists()

    junk = tmp_path / "junk.tgz"
    with tarfile.open(junk, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("readme.txt"), io.BytesIO(b""))
    with pytest.raises(PortableError, match="not an org-code-graph export"):
        read_manifest(junk)


def test_import_warns_on_model_mismatch(seeded, tmp_path, monkeypatch):
    archive = tmp_path / "g.tgz"
    export_store(load_config(seeded), archive)
    mate = tmp_path / "mate"
    mate.mkdir()
    (mate / "org-code-graph.yaml").write_text("embeddings: {backend: fastembed}\nsources: []\n")
    monkeypatch.chdir(mate)
    result = runner.invoke(cli, ["import", str(archive)])
    assert result.exit_code == 0
    assert "embedded with hash/hash" in result.output
