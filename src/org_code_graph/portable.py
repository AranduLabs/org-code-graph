"""Export / import a graph store so teammates can skip the initial indexing."""

from __future__ import annotations

import io
import json
import shutil
import tarfile
import tempfile
import time
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

import org_code_graph
from org_code_graph.config import Config, SourceConfig
from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB, StoreLockedError

FORMAT_VERSION = 1
MANIFEST = "manifest.json"
STORE_DIR = "graph"


class PortableError(RuntimeError):
    pass


def _relate_version() -> str:
    import relate

    return getattr(relate, "__version__", "unknown")


def _source_dict(src: SourceConfig) -> dict[str, Any]:
    defaults = SourceConfig(provider=src.provider)
    out = {}
    for f in fields(SourceConfig):
        value = getattr(src, f.name)
        if f.name == "provider" or value != getattr(defaults, f.name):
            out[f.name] = value
    return out


def _check_not_locked(db_path: str) -> dict[str, Any]:
    """Open the store as writer (fails if another process writes to it) and read its metadata."""
    try:
        db = GraphDB(db_path)
    except StoreLockedError as e:
        raise PortableError(f"the database is in use by another process (stop `watch`/`serve` first): {e}") from e
    try:
        stats = queries.stats(db)
        meta = db.query("MATCH (m:OrgCodeGraphMeta {key:'embedding'}) "
                        "RETURN m.backend AS backend, m.model AS model, m.dim AS dim")
        repos = db.query("MATCH (r:Repository) RETURN r.full_name AS full_name, r.provider AS provider, "
                         "r.last_synced_at AS last_synced_at ORDER BY full_name")
    finally:
        db.close()
    return {"stats": stats, "embedding": meta[0] if meta else None, "repositories": repos}


def export_store(cfg: Config, out: str | Path) -> dict[str, Any]:
    """Write ``out`` (.tar.gz) with the store and a manifest. Returns the manifest."""
    src = Path(cfg.db_path)
    if cfg.db_path == ":memory:" or not src.exists():
        raise PortableError(f"no database at {cfg.db_path} (run `org-code-graph sync` first)")
    info = _check_not_locked(cfg.db_path)
    if not info["stats"].get("Repository"):
        raise PortableError("the database is empty: nothing to export")
    manifest = {
        "format_version": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "org_code_graph_version": org_code_graph.__version__,
        "relate_db_version": _relate_version(),
        "store_kind": "dir" if src.is_dir() else "file",
        "embedding": info["embedding"],
        "stats": {k: (str(v) if k == "last_synced_at" and v is not None else v) for k, v in info["stats"].items()},
        "repositories": info["repositories"],
        "sources": [_source_dict(s) for s in cfg.sources],
    }
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".partial")
    with tarfile.open(tmp, "w:gz") as tar:
        data = json.dumps(manifest, indent=2, default=str).encode()
        ti = tarfile.TarInfo(MANIFEST)
        ti.size, ti.mtime = len(data), int(time.time())
        tar.addfile(ti, io.BytesIO(data))
        tar.add(src, arcname=STORE_DIR if src.is_dir() else f"{STORE_DIR}.rl")
    tmp.replace(out)
    manifest["archive_bytes"] = out.stat().st_size
    return manifest


def read_manifest(archive: str | Path) -> dict[str, Any]:
    try:
        with tarfile.open(archive, "r:gz") as tar:
            member = tar.getmember(MANIFEST)
            fh = tar.extractfile(member)
            manifest = json.loads(fh.read()) if fh else None
    except (KeyError, tarfile.TarError, json.JSONDecodeError, OSError) as e:
        raise PortableError(f"{archive} is not an org-code-graph export: {e}") from e
    if not isinstance(manifest, dict) or manifest.get("format_version") != FORMAT_VERSION:
        raise PortableError(f"unsupported export format: {manifest and manifest.get('format_version')}")
    return manifest


def _safe_members(tar: tarfile.TarFile, root: str) -> list[tarfile.TarInfo]:
    members = []
    for m in tar.getmembers():
        p = PurePosixPath(m.name)
        if m.name == MANIFEST:
            continue
        if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != root:
            raise PortableError(f"unsafe path in archive: {m.name}")
        if not (m.isfile() or m.isdir()):
            raise PortableError(f"unsupported entry in archive (links/devices are not allowed): {m.name}")
        members.append(m)
    return members


def compatibility_warnings(manifest: dict[str, Any], cfg: Config) -> list[str]:
    warnings = []
    emb = manifest.get("embedding") or {}
    expected_model = "hash" if cfg.embedding_backend == "hash" else cfg.embedding_model
    if emb and (emb.get("backend"), emb.get("model")) != (cfg.embedding_backend, expected_model):
        warnings.append(f"the export was embedded with {emb.get('backend')}/{emb.get('model')} but your config uses "
                        f"{cfg.embedding_backend}/{expected_model}: set `embeddings` in org-code-graph.yaml to match")
    if manifest.get("relate_db_version") != _relate_version():
        warnings.append(f"exported with relate-db {manifest.get('relate_db_version')}, you have {_relate_version()}")
    if manifest.get("org_code_graph_version") != org_code_graph.__version__:
        warnings.append(f"exported with org-code-graph {manifest.get('org_code_graph_version')}, "
                        f"you have {org_code_graph.__version__}")
    return warnings


def import_store(cfg: Config, archive: str | Path, force: bool = False) -> dict[str, Any]:
    """Install the store from ``archive`` at ``cfg.db_path``. Returns the manifest plus ``backup`` (if any)."""
    manifest = read_manifest(archive)
    target = Path(cfg.db_path)
    is_file = manifest.get("store_kind") == "file"
    root = f"{STORE_DIR}.rl" if is_file else STORE_DIR
    if is_file and target.suffix != ".rl":
        raise PortableError("this export is a single-file .rl store: point --db to a path ending in .rl")
    backup = None
    if target.exists() and (target.is_file() or any(target.iterdir())):
        if not force:
            raise PortableError(f"{target} already has a database: use --force to replace it (it is kept as a backup)")
        _check_not_locked(str(target))
        backup = target.with_name(f"{target.name}.bak-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        target.rename(backup)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".import-") as tmp:
        with tarfile.open(archive, "r:gz") as tar:
            members = _safe_members(tar, root)
            for m in members:
                dest = Path(tmp, *PurePosixPath(m.name).parts)
                if m.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tar.extractfile(m)
                with open(dest, "wb") as fh:
                    shutil.copyfileobj(src, fh)
        extracted = Path(tmp, root)
        if not extracted.exists():
            raise PortableError("the archive does not contain a database")
        if target.exists():  # empty dir left in place
            target.rmdir()
        extracted.rename(target)
    # sanity check: the imported store opens and has the expected content
    db = GraphDB(target)
    try:
        repos = queries.stats(db)["Repository"]
    finally:
        db.close()
    if repos != manifest.get("stats", {}).get("Repository"):
        raise PortableError(f"imported store has {repos} repositories, manifest says "
                            f"{manifest.get('stats', {}).get('Repository')}")
    return {**manifest, "backup": str(backup) if backup else None}


def config_from_manifest(manifest: dict[str, Any], db_path: str = ".org-code-graph/graph") -> str:
    """A minimal org-code-graph.yaml reproducing the exporter's sources and embedding model."""
    emb = manifest.get("embedding") or {}
    data: dict[str, Any] = {"database": {"path": db_path}, "cache_dir": ".org-code-graph"}
    if emb.get("backend"):
        data["embeddings"] = {"backend": emb["backend"]}
        if emb["backend"] != "hash":
            data["embeddings"]["model"] = emb.get("model")
    sources = []
    for s in manifest.get("sources") or []:
        s = dict(s)
        if s.get("org") and s.get("provider") == "gitlab":
            s["group"] = s.pop("org")
        sources.append(s)
    data["sources"] = sources
    header = "# generated by `org-code-graph import` from the exporter's configuration\n"
    return header + yaml.safe_dump(data, sort_keys=False)
