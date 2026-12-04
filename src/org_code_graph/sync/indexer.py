"""Blob indexing: ctags parse -> symbol records -> embeddings -> Relate upsert."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB
from org_code_graph.parsing.calls import extract_calls
from org_code_graph.parsing.contracts import extract_endpoints
from org_code_graph.parsing.ctags import ParsedFile, ParsedSymbol, parse_files
from org_code_graph.parsing.embeddings import Embedder


# Bump when parsing/indexing changes what gets stored for a blob; older databases then need
# `org-code-graph sync --reindex` (blobs are content-addressed, so a normal sync never re-parses them).
#   1: initial
#   2: import statements / aliases are no longer indexed as symbols
#   3: Symbol.calls (callee names extracted with tree-sitter)
#   4: body-aware embeddings, Symbol.shape_hash / loc (clone detection), HTTP contracts (exposes/consumes, :Endpoint)
#   5: C# methods ctags misses (multi-line attributed parameters) recovered with tree-sitter
INDEX_VERSION = 5

BODY_EXCERPT_CHARS = 700
MIN_SHAPE_TOKENS = 25  # below this a "clone" is a trivial getter/one-liner: no shape_hash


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


_TOKEN_RE = re.compile(r"""[A-Za-z_$][\w$]*|\d[\w.]*|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`[^`]*`|[^\s\w]""")
_LINE_COMMENT_RE = re.compile(r"^\s*(#|//|--\s|/\*|\*/|\*\s|\*$)")
# kept as-is in shapes (identifiers become ``I``, literals ``S`` / ``N``)
_KEYWORDS = frozenset("""
if else elif for while do return break continue switch case default try catch except finally throw throws raise
with in is not and or new delete class def function func lambda async await yield import from var let const
public private protected static final void null None nil true false True False this self super struct interface
enum go defer chan range using namespace override virtual abstract readonly
""".split())  # control flow and declarations only: words often used as identifiers (fn, type, map...) are excluded


def body_text(lines: list[str], sym: ParsedSymbol) -> str:
    return "\n".join(lines[sym.start_line - 1 : sym.end_line])


def body_excerpt(lines: list[str], sym: ParsedSymbol, limit: int = BODY_EXCERPT_CHARS) -> str:
    """The body without its first (signature) line and comment lines, whitespace-collapsed, cut at ``limit``."""
    body = [ln for ln in lines[sym.start_line : sym.end_line or sym.start_line]
            if ln.strip() and not _LINE_COMMENT_RE.match(ln)]
    return re.sub(r"\s+", " ", " ".join(body)).strip()[:limit]


def shape_hash(lines: list[str], sym: ParsedSymbol) -> str | None:
    """Hash of the body's token structure with identifiers and literals abstracted (``I``, ``S``, ``N``):
    equal for copy-pasted code whose names, strings and numbers were changed. None for tiny bodies."""
    body = [ln for ln in lines[sym.start_line - 1 : sym.end_line or sym.start_line] if not _LINE_COMMENT_RE.match(ln)]
    toks = []
    for t in _TOKEN_RE.findall("\n".join(body)):
        if t[0] in "\"'`":
            toks.append("S")
        elif t[0].isdigit():
            toks.append("N")
        elif t[0].isalpha() or t[0] in "_$":
            toks.append(t if t in _KEYWORDS else "I")
        else:
            toks.append(t)
    if len(toks) < MIN_SHAPE_TOKENS:
        return None
    return hashlib.sha1(f"{sym.kind}|{' '.join(toks)}".encode()).hexdigest()


def build_records(blob: BlobInput, parsed: ParsedFile) -> dict:
    """Symbol records of one blob; each carries ``_text`` (the text to embed, popped by the caller)."""
    lines = blob.content.decode("utf-8", "replace").splitlines()
    calls = extract_calls(blob.content, parsed.language, parsed.symbols, blob.path) or []
    endpoints = extract_endpoints(blob.content, parsed.language, parsed.symbols)
    by_qual: dict[str, str] = {}
    symbols = []
    for i, sym in enumerate(parsed.symbols):
        sid = symbol_id(blob.sha, sym)
        by_qual.setdefault(sym.qualified_name, sid)
        names = calls[i] if i < len(calls) else None
        rec = {
            "id": sid, "name": sym.name, "kind": sym.kind, "signature": sym.signature,
            "scope": sym.scope, "qualified_name": sym.qualified_name, "language": sym.language,
            "start_line": sym.start_line, "end_line": sym.end_line, "description": sym.description,
            "body_hash": body_hash(lines, sym), "shape_hash": shape_hash(lines, sym),
            "loc": max(1, (sym.end_line or sym.start_line) - sym.start_line + 1),
            "_text": sym.embedding_text(body_excerpt(lines, sym), names),
        }
        if names:
            rec["calls"] = names
        for kind in ("exposes", "consumes"):
            if endpoints[i].get(kind):
                rec[kind] = endpoints[i][kind]
        symbols.append(rec)
    for rec, sym in zip(symbols, parsed.symbols):
        if sym.scope and sym.scope in by_qual and by_qual[sym.scope] != rec["id"]:
            rec["parent_id"] = by_qual[sym.scope]
    return {"sha": blob.sha, "language": parsed.language, "symbols": symbols}


def embed_records(embedder: Embedder, records: list[dict]) -> None:
    """Pop each symbol's ``_text`` and set its ``embedding``."""
    syms = [s for r in records for s in r["symbols"]]
    vectors = embedder.embed([s.pop("_text") for s in syms])
    for s, v in zip(syms, vectors):
        s["embedding"] = v


def parse_blobs(blobs: list[BlobInput], embedder: Embedder | None = None, ctags: str | None = None,
                keep_text: bool = False) -> list[dict]:
    """Parse (and embed, when ``embedder`` is given) blobs in memory without writing them: used to review
    code that is not indexed (a working tree, a merge-base). ``keep_text`` keeps each symbol's ``_text`` so the
    caller can embed only the symbols it needs."""
    parsed = parse_files([(b.path, b.content) for b in blobs], ctags=ctags)
    records = [build_records(b, p) for b, p in zip(blobs, parsed)]
    if embedder is not None:
        embed_records(embedder, records)
    elif not keep_text:
        for r in records:
            for s in r["symbols"]:
                s.pop("_text", None)
    return records


def index_blobs(db: GraphDB, embedder: Embedder, blobs: list[BlobInput],
                batch_size: int = 200, ctags: str | None = None, replace: bool = False) -> tuple[int, int]:
    """Parse, embed and upsert ``blobs``. Returns (blobs_indexed, symbols_indexed).

    ``replace`` deletes the blobs' previous symbols first (re-indexing with a newer parser).
    """
    n_blobs = n_syms = 0
    for i in range(0, len(blobs), batch_size):
        batch = blobs[i : i + batch_size]
        records = parse_blobs(batch, embedder, ctags=ctags)
        n_syms += db.transaction(lambda tx: queries.upsert_blobs(tx, records, replace=replace))
        n_blobs += len(batch)
    return n_blobs, n_syms
