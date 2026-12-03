"""Blob indexing: ctags parse -> symbol records -> embeddings -> Relate upsert."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB
from org_code_graph.parsing.calls import extract_calls
from org_code_graph.parsing.ctags import ParsedFile, ParsedSymbol, parse_files
from org_code_graph.parsing.embeddings import Embedder


# Bump when parsing/indexing changes what gets stored for a blob; older databases then need
# `org-code-graph sync --reindex` (blobs are content-addressed, so a normal sync never re-parses them).
#   1: initial
#   2: import statements / aliases are no longer indexed as symbols
#   3: Symbol.calls (callee names extracted with tree-sitter)
INDEX_VERSION = 3


@dataclass
class BlobInput:
    sha: str
    path: str
    content: bytes


def symbol_id(blob_sha: str, sym: ParsedSymbol) -> str:
    return f"{blob_sha}:{sym.kind}:{sym.scope}:{sym.name}:{sym.start_line}"


def body_hash(lines: list[str], sym: ParsedSymbol) -> str:
    """Whitespace-insensitive hash of the symbol's source (line-number independent)."""
    body = "\n".join(lines[sym.start_line - 1 : sym.end_line])
    body = re.sub(r"\s+", " ", body).strip()
    return hashlib.sha1(f"{sym.kind}|{sym.qualified_name}|{body}".encode()).hexdigest()


def build_records(blob: BlobInput, parsed: ParsedFile) -> dict:
    lines = blob.content.decode("utf-8", "replace").splitlines()
    by_qual: dict[str, str] = {}
    symbols = []
    for sym in parsed.symbols:
        sid = symbol_id(blob.sha, sym)
        by_qual.setdefault(sym.qualified_name, sid)
        symbols.append({
            "id": sid, "name": sym.name, "kind": sym.kind, "signature": sym.signature,
            "scope": sym.scope, "qualified_name": sym.qualified_name, "language": sym.language,
            "start_line": sym.start_line, "end_line": sym.end_line, "description": sym.description,
            "body_hash": body_hash(lines, sym), "_text": sym.embedding_text(),
        })
    calls = extract_calls(blob.content, parsed.language, parsed.symbols, blob.path)
    for rec, names in zip(symbols, calls or []):
        if names:
            rec["calls"] = names
    for rec, sym in zip(symbols, parsed.symbols):
        if sym.scope and sym.scope in by_qual and by_qual[sym.scope] != rec["id"]:
            rec["parent_id"] = by_qual[sym.scope]
    return {"sha": blob.sha, "language": parsed.language, "symbols": symbols}


def index_blobs(db: GraphDB, embedder: Embedder, blobs: list[BlobInput],
                batch_size: int = 200, ctags: str | None = None, replace: bool = False) -> tuple[int, int]:
    """Parse, embed and upsert ``blobs``. Returns (blobs_indexed, symbols_indexed).

    ``replace`` deletes the blobs' previous symbols first (re-indexing with a newer parser).
    """
    n_blobs = n_syms = 0
    for i in range(0, len(blobs), batch_size):
        batch = blobs[i : i + batch_size]
        parsed = parse_files([(b.path, b.content) for b in batch], ctags=ctags)
        records = [build_records(b, p) for b, p in zip(batch, parsed)]
        all_syms = [s for r in records for s in r["symbols"]]
        vectors = embedder.embed([s.pop("_text") for s in all_syms])
        for s, v in zip(all_syms, vectors):
            s["embedding"] = v
        n_syms += db.transaction(lambda tx: queries.upsert_blobs(tx, records, replace=replace))
        n_blobs += len(batch)
    return n_blobs, n_syms
