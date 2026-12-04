"""Reusable Cypher (Relate dialect): upserts, pruning, vector search, overlap."""

from __future__ import annotations

import re
from typing import Any, Iterable

from org_code_graph.db.client import GraphDB, Tx
from org_code_graph.db.schema import VECTOR_INDEX, FULLTEXT_INDEX

CHUNK = 500


def _chunks(items: list, size: int = CHUNK) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def clean_props(d: dict[str, Any]) -> dict[str, Any]:
    """Relate rejects null in MERGE patterns and null/mixed lists in properties."""
    out = {}
    for k, v in d.items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            v = [x for x in v if x is not None]
        out[k] = v
    return out


# -- organizations / repositories / branches -------------------------------------
def upsert_organization(tx: Tx, org_id: str, name: str, provider: str) -> None:
    tx.run("MERGE (o:Organization {id:$id}) SET o.name=$name, o.provider=$provider",
           {"id": org_id, "name": name, "provider": provider})


def upsert_repository(tx: Tx, repo: dict[str, Any], org_id: str | None = None) -> None:
    props = clean_props({k: v for k, v in repo.items() if k != "id"})
    tx.run("MERGE (r:Repository {id:$id}) SET r += $props", {"id": repo["id"], "props": props})
    if org_id:
        tx.run("MATCH (o:Organization {id:$o}), (r:Repository {id:$r}) MERGE (o)-[:OWNS]->(r)",
               {"o": org_id, "r": repo["id"]})


def set_repo_languages(tx: Tx, repo_id: str, languages: list[dict[str, Any]]) -> None:
    """languages: [{name, percentage (0-100), bytes?}] — replaces previous links."""
    tx.run("MATCH (r:Repository {id:$r})-[u:USES_LANGUAGE]->() DELETE u", {"r": repo_id})
    rows = [clean_props({"name": l["name"], "percentage": float(l.get("percentage", 0)),
                         "bytes": l.get("bytes")}) for l in languages if l.get("name")]
    if rows:
        tx.run("MATCH (r:Repository {id:$r}) UNWIND $rows AS l "
               "MERGE (p:ProgrammingLanguage {name:l.name}) "
               "CREATE (r)-[u:USES_LANGUAGE]->(p) SET u.percentage=l.percentage, u.bytes=l.bytes",
               {"r": repo_id, "rows": rows})


def set_repo_topics(tx: Tx, repo_id: str, topics: list[str], source: str = "provider") -> None:
    """Replace topics of one ``source`` ("provider" | "inferred")."""
    tx.run("MATCH (r:Repository {id:$r})-[h:HAS_TOPIC]->() WHERE h.source=$s DELETE h",
           {"r": repo_id, "s": source})
    names = sorted({t.strip().lower() for t in topics if t and t.strip()})
    if names:
        tx.run("MATCH (r:Repository {id:$r}) UNWIND $names AS n MERGE (t:Topic {name:n}) "
               "MERGE (r)-[h:HAS_TOPIC]->(t) SET h.source = coalesce(h.source, $s)",
               {"r": repo_id, "names": names, "s": source})


def get_branches(db: GraphDB, repo_id: str) -> dict[str, dict[str, Any]]:
    rows = db.query("MATCH (:Repository {id:$r})-[:HAS_BRANCH]->(b:Branch) "
                    "RETURN b.id AS id, b.name AS name, b.commit_sha AS commit_sha, b.is_default AS is_default",
                    {"r": repo_id})
    return {r["name"]: r for r in rows}


def upsert_branch(tx: Tx, repo_id: str, branch: dict[str, Any]) -> str:
    branch_id = f"{repo_id}@{branch['name']}"
    props = clean_props({k: v for k, v in branch.items() if k != "id"})
    tx.run("MATCH (r:Repository {id:$r}) MERGE (b:Branch {id:$id}) SET b += $props "
           "MERGE (r)-[:HAS_BRANCH]->(b)", {"r": repo_id, "id": branch_id, "props": props})
    return branch_id


def set_branch_files(tx: Tx, branch_id: str, files: list[dict[str, str]]) -> None:
    """files: [{path, sha}] — the blobs must already exist. Replaces the file set."""
    tx.run("MATCH (:Branch {id:$b})-[c:CONTAINS_FILE]->() DELETE c", {"b": branch_id})
    for chunk in _chunks(files, 2000):
        tx.run("MATCH (b:Branch {id:$b}) UNWIND $files AS f MATCH (blob:FileBlob {sha:f.sha}) "
               "CREATE (b)-[:CONTAINS_FILE {path:f.path}]->(blob)", {"b": branch_id, "files": chunk})


def delete_branch(tx: Tx, branch_id: str) -> None:
    tx.run("MATCH (b:Branch {id:$b}) DETACH DELETE b", {"b": branch_id})


def prune_orphans(tx: Tx) -> dict[str, int]:
    """Delete FileBlobs no branch references, and their Symbols."""
    syms = tx.run("MATCH (f:FileBlob)-[:DEFINES]->(s:Symbol) "
                  "WHERE NOT EXISTS { MATCH (:Branch)-[:CONTAINS_FILE]->(f) } "
                  "DETACH DELETE s RETURN count(*) AS n")
    blobs = tx.run("MATCH (f:FileBlob) WHERE NOT EXISTS { MATCH (:Branch)-[:CONTAINS_FILE]->(f) } "
                   "DETACH DELETE f RETURN count(*) AS n")
    tx.run("MATCH (e:Endpoint) WHERE NOT EXISTS { MATCH (e)<-[:EXPOSES|CONSUMES]-(:Symbol) } DELETE e")
    return {"symbols": syms[0]["n"] if syms else 0, "blobs": blobs[0]["n"] if blobs else 0}


# -- blobs / symbols ---------------------------------------------------------------
def existing_blob_shas(db: GraphDB, shas: Iterable[str]) -> set[str]:
    found: set[str] = set()
    shas = list(set(shas))
    for chunk in _chunks(shas, 5000):
        rows = db.query("UNWIND $shas AS s MATCH (f:FileBlob {sha:s}) RETURN f.sha AS sha", {"shas": chunk})
        found.update(r["sha"] for r in rows)
    return found


def upsert_blobs(tx: Tx, blobs: list[dict[str, Any]], replace: bool = False) -> int:
    """blobs: [{sha, language, symbols: [{id, name, kind, ..., embedding, parent_id?}]}].

    ``replace`` first deletes every Symbol the blobs defined before (re-index). Returns the number of symbols written.
    """
    if not blobs:
        return 0
    if replace:
        tx.run("UNWIND $shas AS sha MATCH (:FileBlob {sha:sha})-[:DEFINES]->(s:Symbol) DETACH DELETE s",
               {"shas": [b["sha"] for b in blobs]})
    tx.run("UNWIND $blobs AS b MERGE (f:FileBlob {sha:b.sha}) SET f += b.props",
           {"blobs": [{"sha": b["sha"], "props": clean_props({"language": b.get("language")})} for b in blobs]})
    langs = [{"sha": b["sha"], "language": b["language"]} for b in blobs if b.get("language")]
    for chunk in _chunks(langs):
        tx.run("UNWIND $rows AS r MATCH (f:FileBlob {sha:r.sha}) "
               "MERGE (l:ProgrammingLanguage {name:r.language}) MERGE (f)-[:WRITTEN_IN]->(l)", {"rows": chunk})
    syms, children, links = [], [], []
    for b in blobs:
        for s in b.get("symbols", []):
            props = clean_props({k: v for k, v in s.items() if k not in {"id", "parent_id"}})
            syms.append({"id": s["id"], "blob": b["sha"], "props": props})
            if s.get("parent_id"):
                children.append({"child": s["id"], "parent": s["parent_id"]})
            for rel in ("exposes", "consumes"):
                for key in s.get(rel) or []:
                    method, _, path = key.partition(" ")
                    links.append({"id": s["id"], "key": key, "method": method, "path": path, "rel": rel})
    for chunk in _chunks(syms, 200):
        tx.run("UNWIND $rows AS r MATCH (f:FileBlob {sha:r.blob}) MERGE (s:Symbol {id:r.id}) "
               "SET s += r.props MERGE (f)-[:DEFINES]->(s)", {"rows": chunk})
    for chunk in _chunks(children):
        tx.run("UNWIND $rows AS r MATCH (c:Symbol {id:r.child}), (p:Symbol {id:r.parent}) "
               "MERGE (c)-[:CHILD_OF]->(p)", {"rows": chunk})
    for rel, label in (("exposes", "EXPOSES"), ("consumes", "CONSUMES")):
        rows = [l for l in links if l["rel"] == rel]
        for chunk in _chunks(rows):
            tx.run("UNWIND $rows AS r MATCH (s:Symbol {id:r.id}) "
                   "MERGE (e:Endpoint {key:r.key}) SET e.method = r.method, e.path = r.path "
                   f"MERGE (s)-[:{label}]->(e)", {"rows": chunk})
    return len(syms)


# -- search ------------------------------------------------------------------------
_SEARCH_FILTERS = """
MATCH (f:FileBlob)-[:DEFINES]->(s)
MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f)
WHERE ($repo IS NULL OR r.id = $repo OR r.full_name = $repo OR r.name = $repo)
  AND ($language IS NULL OR toLower(f.language) = toLower($language))
  AND ($topic IS NULL OR EXISTS { MATCH (r)-[:HAS_TOPIC]->(t:Topic) WHERE t.name = toLower($topic) })
"""

_RETURN = """
RETURN s.id AS id, s.name AS name, s.kind AS kind, s.signature AS signature, s.scope AS scope,
       s.qualified_name AS qualified_name, s.description AS description,
       s.start_line AS start_line, s.end_line AS end_line, f.language AS language, score,
       r.full_name AS repo, b.name AS branch, b.is_default AS is_default, b.author AS author,
       b.updated_at AS updated_at, b.commit_sha AS commit_sha, c.path AS path
"""


def _filter_params(repo, language, topic) -> dict[str, Any]:
    return {"repo": repo, "language": language, "topic": topic}


def _group(rows: list[dict[str, Any]], top_k: int) -> list[dict[str, Any]]:
    """Collapse rows into one hit per (repo, qualified_name, kind): the same symbol on several branches,
    or in different versions of the file (different blobs), is one result with a list of locations.

    The hit carries the best-scoring version's id/lines/signature; a location whose version starts
    on another line carries its own ``start_line``. Rows must come ordered by score desc.
    """
    hits: dict[tuple, dict[str, Any]] = {}
    for r in rows:
        key = (r["repo"], r["qualified_name"], r["kind"])
        hit = hits.get(key)
        if hit is None:
            hit = {k: r[k] for k in ("id", "name", "kind", "signature", "scope", "qualified_name",
                                     "description", "start_line", "end_line", "language", "repo")}
            hit["score"] = round(float(r["score"]), 4)
            hit["locations"] = []
            hit["_seen"] = set()
            hits[key] = hit
        if (r.get("branch"), r.get("path")) in hit["_seen"]:
            continue  # e.g. a property getter and its setter
        hit["_seen"].add((r.get("branch"), r.get("path")))
        loc = {k: r.get(k) for k in ("branch", "path", "is_default", "author", "updated_at", "commit_sha")}
        if "status" in r:
            loc["status"] = r["status"]
        if r["start_line"] != hit["start_line"]:
            loc["start_line"] = r["start_line"]
        hit["locations"].append(loc)
    for h in hits.values():
        del h["_seen"]
    ordered = sorted(hits.values(), key=lambda h: -h["score"])
    for h in ordered:
        h["locations"].sort(key=lambda l: (not l["is_default"], l["branch"] or ""))
    return ordered[:top_k]


def find_similar_implementations(db: GraphDB, vector: list[float], top_k: int = 10, repo: str | None = None,
                                 language: str | None = None, topic: str | None = None,
                                 include_feature_branches: bool = True, branches: str | None = None,
                                 oversample: int = 8) -> list[dict[str, Any]]:
    """Vector search over Symbols, filtered through the graph.

    ``branches``: "all" | "main" (default branches only) | "non-default".
    """
    if branches is None:
        branches = "all" if include_feature_branches else "main"
    q = (f"MATCH (s:Symbol) SEARCH s IN (VECTOR INDEX {VECTOR_INDEX} FOR $v LIMIT $k) SCORE AS score "
         f"WITH s, score {_SEARCH_FILTERS}"
         "  AND ($branches = 'all' OR ($branches = 'main' AND b.is_default) "
         "       OR ($branches = 'non-default' AND NOT b.is_default)) "
         f"{_RETURN} ORDER BY score DESC")
    params = {"v": vector, "k": max(top_k * oversample, 50), "branches": branches,
              **_filter_params(repo, language, topic)}
    return _group(db.query(q, params), top_k)


def branch_globs_to_regex(globs: Iterable[str] | None) -> list[str]:
    """Shell-style branch patterns (``stable``, ``*-maintenance``, ``release/*``) -> anchored regexes for ``=~``."""
    out = []
    for g in globs or []:
        g = g.strip()
        if g:
            out.append("^" + "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in g) + "$")
    return out


def check_branch_overlap(db: GraphDB, vector: list[float], top_k: int = 10, repo: str | None = None,
                         language: str | None = None, topic: str | None = None,
                         min_score: float = 0.0, oversample: int = 10,
                         ignore_branches: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """Symbols that exist on a non-default branch but not (identically) on the repo's default branch.

    ``status`` is "modified" when the default branch has a symbol with the same qualified name
    but a different body, else "new". ``ignore_branches`` are glob patterns of long-lived branches
    (e.g. ``stable``, ``*-maintenance``) that are not work in progress.
    """
    q = (f"MATCH (s:Symbol) SEARCH s IN (VECTOR INDEX {VECTOR_INDEX} FOR $v LIMIT $k) SCORE AS score "
         f"WITH s, score WHERE score >= $min_score {_SEARCH_FILTERS}"
         "  AND NOT b.is_default AND NONE(p IN $ignore WHERE b.name =~ p) "
         "  AND NOT EXISTS { MATCH (r)-[:HAS_BRANCH]->(d:Branch)-[:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s2:Symbol) "
         "                   WHERE d.is_default AND s2.body_hash = s.body_hash } "
         "WITH s, score, f, r, b, c, "
         "     CASE WHEN EXISTS { MATCH (r)-[:HAS_BRANCH]->(d:Branch)-[:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s3:Symbol) "
         "                        WHERE d.is_default AND s3.qualified_name = s.qualified_name AND s3.kind = s.kind } "
         "          THEN 'modified' ELSE 'new' END AS status "
         f"{_RETURN}, status ORDER BY score DESC")
    params = {"v": vector, "k": max(top_k * oversample, 50), "min_score": min_score,
              "ignore": branch_globs_to_regex(ignore_branches), **_filter_params(repo, language, topic)}
    return _group(db.query(q, params), top_k)


def fulltext_search(db: GraphDB, text: str, top_k: int = 10) -> list[dict[str, Any]]:
    q = (f"MATCH (s:Symbol) SEARCH s IN (FULLTEXT INDEX {FULLTEXT_INDEX} FOR $q LIMIT $k) SCORE AS score "
         "MATCH (f:FileBlob)-[:DEFINES]->(s) "
         "MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f) "
         f"{_RETURN} ORDER BY score DESC")
    return _group(db.query(q, {"q": text, "k": top_k * 4}), top_k)


# -- discovery -----------------------------------------------------------------------
def discover_repos(db: GraphDB, language: str | None = None, topic: str | None = None) -> list[dict[str, Any]]:
    q = """
    MATCH (r:Repository)
    WHERE ($language IS NULL OR EXISTS {
             MATCH (r)-[:USES_LANGUAGE]->(l:ProgrammingLanguage) WHERE toLower(l.name) = toLower($language) }
           OR EXISTS {
             MATCH (r)-[:HAS_BRANCH]->(:Branch)-[:CONTAINS_FILE]->(:FileBlob)-[:WRITTEN_IN]->(l2:ProgrammingLanguage)
             WHERE toLower(l2.name) = toLower($language) })
      AND ($topic IS NULL OR EXISTS { MATCH (r)-[:HAS_TOPIC]->(t:Topic) WHERE t.name = toLower($topic) })
    OPTIONAL MATCH (o:Organization)-[:OWNS]->(r)
    OPTIONAL MATCH (r)-[:HAS_BRANCH]->(b:Branch)
    WITH r, o, count(DISTINCT b) AS branches
    OPTIONAL MATCH (r)-[u:USES_LANGUAGE]->(l:ProgrammingLanguage)
    WITH r, o, branches, collect(DISTINCT {name: l.name, percentage: u.percentage}) AS languages
    OPTIONAL MATCH (r)-[:HAS_TOPIC]->(t:Topic)
    RETURN r.id AS id, r.full_name AS full_name, r.name AS name, r.url AS url, r.description AS description,
           r.default_branch AS default_branch, r.last_synced_at AS last_synced_at, o.name AS organization,
           branches, languages, collect(DISTINCT t.name) AS topics
    ORDER BY full_name
    """
    rows = db.query(q, {"language": language, "topic": topic})
    for r in rows:
        r["languages"] = sorted([l for l in r["languages"] if l.get("name")],
                                key=lambda l: -(l.get("percentage") or 0))
        r["topics"] = sorted(t for t in r["topics"] if t)
    return rows


def resolve_repo(db: GraphDB, repo: str) -> dict[str, Any] | None:
    rows = db.query("MATCH (r:Repository) WHERE r.id = $x OR r.full_name = $x OR r.name = $x "
                    "RETURN r.id AS id, r.full_name AS full_name, r.default_branch AS default_branch "
                    "ORDER BY r.full_name LIMIT 1", {"x": repo})
    return rows[0] if rows else None


_TEST_DIRS = {"test", "tests", "__tests__", "testing", "spec", "specs"}
_TEST_FILE_RE = re.compile(r"^(test_.*\.py|conftest\.py|.*_test\.[^.]+|.*\.(spec|test)\.[^.]+)$")
STRUCTURE_DETAILS = ("files", "outline", "full")


def is_test_path(path: str) -> bool:
    """Heuristic: a ``test``/``tests`` directory, or ``test_*.py`` / ``*_test.*`` / ``*.spec.*`` / ``*.test.*``."""
    parts = path.split("/")
    return any(p.lower() in _TEST_DIRS for p in parts[:-1]) or bool(_TEST_FILE_RE.match(parts[-1]))


def get_repo_structure(db: GraphDB, repo: str, branch: str | None = None, max_files: int = 500,
                       path_prefix: str | None = None, include_tests: bool = True,
                       detail: str = "outline") -> dict[str, Any] | None:
    """Files of one branch with their symbols.

    ``detail``: "files" (path, language, symbol count) | "outline" (top-level classes/functions with
    signatures) | "full" (methods too, nested under their class in ``members``).
    """
    if detail not in STRUCTURE_DETAILS:
        raise ValueError(f"detail must be one of {', '.join(STRUCTURE_DETAILS)}")
    info = resolve_repo(db, repo)
    if info is None:
        return None
    if branch is None:
        rows = db.query("MATCH (:Repository {id:$r})-[:HAS_BRANCH]->(b:Branch) "
                        "RETURN b.name AS name ORDER BY b.is_default DESC, b.name LIMIT 1", {"r": info["id"]})
        branch = rows[0]["name"] if rows else info.get("default_branch")
    branches = db.query("MATCH (:Repository {id:$r})-[:HAS_BRANCH]->(b:Branch) "
                        "RETURN b.name AS name, b.is_default AS is_default, b.author AS author, "
                        "b.updated_at AS updated_at, b.commit_sha AS commit_sha ORDER BY b.name",
                        {"r": info["id"]})
    prefix = (path_prefix or "").lstrip("/")
    files = db.query("MATCH (:Branch {id:$b})-[c:CONTAINS_FILE]->(f:FileBlob) WHERE c.path STARTS WITH $prefix "
                     "RETURN c.path AS path, f.language AS language, f.sha AS sha ORDER BY path",
                     {"b": f"{info['id']}@{branch}", "prefix": prefix})
    if not include_tests:
        files = [f for f in files if not is_test_path(f["path"])]
    total = len(files)
    files = files[:max_files]
    shas = list({f["sha"] for f in files})
    if detail == "files":
        counts: dict[str, int] = {}
        for chunk in _chunks(shas, 2000):
            for r in db.query("UNWIND $shas AS sha MATCH (:FileBlob {sha:sha})-[:DEFINES]->(s:Symbol) "
                              "RETURN sha, count(s) AS n", {"shas": chunk}):
                counts[r["sha"]] = r["n"]
        for f in files:
            f["symbols"] = counts.get(f.pop("sha"), 0)
    else:
        by_sha: dict[str, list[dict[str, Any]]] = {}
        top_only = "" if detail == "full" else "WHERE s.scope IS NULL OR s.scope = '' "
        for chunk in _chunks(shas, 2000):
            for r in db.query("UNWIND $shas AS sha MATCH (:FileBlob {sha:sha})-[:DEFINES]->(s:Symbol) "
                              f"{top_only}RETURN sha, s.name AS name, s.kind AS kind, s.signature AS signature, "
                              "s.start_line AS line, s.scope AS scope", {"shas": chunk}):
                by_sha.setdefault(r.pop("sha"), []).append(r)
        for f in files:
            f["symbols"] = _nest(sorted(by_sha.get(f.pop("sha"), []), key=lambda s: s.get("line") or 0))
    out = {"repo": info["full_name"], "branch": branch, "branches": branches, "files": files}
    if total > len(files):
        out["truncated"] = True
        out["total_files"] = total
    return out


def _nest(symbols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach symbols to their enclosing symbol (``members``) by qualified name; drop ``scope``."""
    by_qual: dict[str, dict[str, Any]] = {}
    roots: list[dict[str, Any]] = []
    for s in symbols:
        scope = s.pop("scope", None) or ""
        qual = f"{scope}.{s['name']}" if scope else s["name"]
        parent = by_qual.get(scope) if scope else None
        if parent is not None:
            parent.setdefault("members", []).append(s)
        else:
            roots.append(s)
        by_qual.setdefault(qual, s)
    return roots


# -- index metadata -------------------------------------------------------------------
def get_index_version(db: GraphDB) -> int | None:
    """Parser/index version the stored symbols were built with (None: empty database without metadata)."""
    rows = db.query("MATCH (m:OrgCodeGraphMeta {key:'index'}) RETURN m.version AS v")
    if rows and rows[0]["v"] is not None:
        return int(rows[0]["v"])
    # databases created before the version was tracked
    return 1 if db.query("MATCH (s:Symbol) RETURN count(s) AS n")[0]["n"] else None


def set_index_version(db: GraphDB, version: int) -> None:
    db.query("MERGE (m:OrgCodeGraphMeta {key:'index'}) SET m.version = $v", {"v": version})


def symbol_locations(db: GraphDB, symbol_id: str) -> list[dict[str, Any]]:
    """The symbol's properties plus every (repo, branch, path) that contains its blob; default branches first."""
    return db.query("""
        MATCH (f:FileBlob)-[:DEFINES]->(s:Symbol {id:$id})
        OPTIONAL MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(f)
        RETURN s.id AS id, s.name AS name, s.kind AS kind, s.qualified_name AS qualified_name,
               s.signature AS signature, s.start_line AS start_line, s.end_line AS end_line,
               coalesce(s.language, f.language) AS language, f.sha AS blob_sha,
               r.id AS repo_id, r.full_name AS repo, r.provider AS provider,
               b.name AS branch, b.is_default AS is_default, c.path AS path
        ORDER BY b.is_default DESC, repo, branch
    """, {"id": symbol_id})


def find_symbol_id(db: GraphDB, repo: str, path: str, name: str, branch: str | None = None) -> str | None:
    """Id of the symbol named ``name`` (qualified, e.g. ``Flask.route``, or plain) in ``repo``:``path``.

    Prefers an exact qualified-name match, the default branch (or ``branch`` when given) and the longest
    definition (the implementation rather than ``@overload`` stubs or a property's setter).
    """
    rows = db.query("""
        MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol)
        WHERE (r.id = $repo OR r.full_name = $repo OR r.name = $repo) AND c.path = $path
          AND (s.qualified_name = $name OR s.name = $name) AND ($branch IS NULL OR b.name = $branch)
        RETURN s.id AS id, s.qualified_name = $name AS exact, b.is_default AS is_default, s.start_line AS line,
               s.end_line - s.start_line AS span
        ORDER BY exact DESC, is_default DESC, span DESC, line LIMIT 1
    """, {"repo": repo, "path": path.lstrip("/"), "name": name, "branch": branch})
    return rows[0]["id"] if rows else None


# -- call graph (resolved at query time) -------------------------------------------------
# Symbols are shared by blob across branches and repositories, so CALLS edges cannot be materialized:
# each Symbol stores the plain names it calls (``calls``) and they are resolved against the definitions
# of one branch when asked.
CALL_DIRECTIONS = ("callees", "callers", "both")
MAX_CALL_DEPTH = 3
MAX_CANDIDATES = 5
_NOT_CALLABLE = {"module", "namespace", "impl"}

_NODE_RETURN = ("s.id AS id, s.name AS name, s.qualified_name AS qualified_name, s.kind AS kind, "
                "s.start_line AS start_line, s.end_line AS end_line, c.path AS path")


def _dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per symbol id (a blob present at two paths of the branch keeps its first path)."""
    out: dict[str, dict[str, Any]] = {}
    for r in sorted(rows, key=lambda r: (r["path"] or "", r["start_line"] or 0)):
        out.setdefault(r["id"], r)
    return list(out.values())


def branch_symbol(db: GraphDB, branch_id: str, symbol_id: str) -> dict[str, Any] | None:
    rows = db.query("MATCH (:Branch {id:$b})-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol {id:$id}) "
                    f"RETURN {_NODE_RETURN}, s.signature AS signature, s.calls AS calls ORDER BY path LIMIT 1",
                    {"b": branch_id, "id": symbol_id})
    return rows[0] if rows else None


def branch_definitions(db: GraphDB, branch_id: str, names: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Callable symbols of a branch whose plain name is in ``names``, grouped by name."""
    names = sorted(set(names))
    out: dict[str, list[dict[str, Any]]] = {}
    for chunk in _chunks(names, 1000):
        rows = db.query("MATCH (:Branch {id:$b})-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol) "
                        f"WHERE s.name IN $names RETURN {_NODE_RETURN}, s.calls AS calls",
                        {"b": branch_id, "names": chunk})
        for r in _dedupe_rows(rows):
            if r["kind"] not in _NOT_CALLABLE:
                out.setdefault(r["name"], []).append(r)
    return out


def branch_callers(db: GraphDB, branch_id: str, names: Iterable[str]) -> list[dict[str, Any]]:
    """Symbols of a branch that call any of ``names``; ``hits`` lists which."""
    names = sorted(set(names))
    if not names:
        return []
    rows = db.query("MATCH (:Branch {id:$b})-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s:Symbol) "
                    "WHERE any(n IN $names WHERE n IN s.calls) "
                    f"RETURN {_NODE_RETURN}, [n IN s.calls WHERE n IN $names] AS hits",
                    {"b": branch_id, "names": names})
    return _dedupe_rows(rows)


def _node(row: dict[str, Any]) -> dict[str, Any]:
    return {k: row.get(k) for k in ("id", "name", "qualified_name", "kind", "path", "start_line", "end_line")}


def _resolve(name: str, from_path: str, defs: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Definitions a call to ``name`` from ``from_path`` may target: the same file's if any, else the branch's."""
    cands = defs.get(name, [])
    local = [d for d in cands if d["path"] == from_path]
    return local or cands


def trace_calls(db: GraphDB, symbol_id: str, branch_id: str, direction: str = "callees", depth: int = 1,
                max_nodes: int = 60) -> dict[str, Any] | None:
    """Call tree of one symbol on one branch, resolved by name.

    ``callees``: for every name the symbol calls, the branch's definitions with that name (same file first);
    names defined more than once get ``ambiguous`` (the number of candidates, at most MAX_CANDIDATES listed),
    names defined nowhere on the branch are listed in ``external`` (stdlib, third party, builtins).
    ``callers``: symbols of the branch whose calls include the symbol's name, except those whose own file
    defines another symbol with that name (the call resolves there). ``depth`` 1..3 repeats the hop for the
    nodes found; a node already in the tree is listed again with ``seen`` and not expanded. At most
    ``max_nodes`` nodes are expanded (``truncated`` when the cap cut the tree).
    Returns None when the symbol is not on the branch.
    """
    if direction not in CALL_DIRECTIONS:
        raise ValueError(f"direction must be one of {', '.join(CALL_DIRECTIONS)}")
    depth = max(1, min(int(depth), MAX_CALL_DEPTH))
    root_row = branch_symbol(db, branch_id, symbol_id)
    if root_row is None:
        return None
    root = {**_node(root_row), "signature": root_row.get("signature")}
    state = {"count": 1, "truncated": False}

    def add_child(parent_list: list, row: dict[str, Any], seen: set[str], extra: dict[str, Any]) -> dict | None:
        child = {**_node(row), **extra}
        parent_list.append(child)
        if row["id"] in seen:
            child["seen"] = True
            return None
        if state["count"] >= max_nodes:
            state["truncated"] = True
            child["not_expanded"] = True
            return None
        seen.add(row["id"])
        state["count"] += 1
        return child

    if direction in ("callees", "both"):
        seen = {root["id"]}
        frontier = [(root, root_row.get("calls") or [])]
        for _ in range(depth):
            defs = branch_definitions(db, branch_id, {n for _, calls in frontier for n in calls})
            nxt = []
            for node, calls in frontier:
                node["callees"], external = [], []
                for name in calls:
                    cands = _resolve(name, node["path"], defs)
                    if not cands:
                        external.append(name)
                        continue
                    extra = {"ambiguous": len(cands)} if len(cands) > 1 else {}
                    for row in cands[:MAX_CANDIDATES]:
                        child = add_child(node["callees"], row, seen, extra)
                        if child is not None:
                            nxt.append((child, row.get("calls") or []))
                if external:
                    node["external"] = external
            frontier = nxt
            if not frontier:
                break

    if direction in ("callers", "both"):
        seen = {root["id"]}
        frontier = [root]
        for _ in range(depth):
            names = {n["name"] for n in frontier}
            rows = branch_callers(db, branch_id, names)
            defs = branch_definitions(db, branch_id, names)
            nxt = []
            for node in frontier:
                node["callers"] = []
                for row in rows:
                    if node["name"] not in row["hits"]:
                        continue
                    cands = _resolve(node["name"], row["path"], defs)
                    if node["id"] not in {c["id"] for c in cands}:
                        continue  # the caller's file defines its own symbol with that name
                    extra = {"ambiguous": len(cands)} if len(cands) > 1 else {}
                    child = add_child(node["callers"], row, seen, extra)
                    if child is not None:
                        nxt.append(child)
            frontier = nxt
            if not frontier:
                break

    out: dict[str, Any] = {"direction": direction, "depth": depth, "root": root, "nodes": state["count"]}
    if state["truncated"]:
        out["truncated"] = True
    return out


def stats(db: GraphDB) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for label in ("Organization", "Repository", "Branch", "FileBlob", "Symbol", "ProgrammingLanguage", "Topic"):
        out[label] = db.query(f"MATCH (n:{label}) RETURN count(n) AS n")[0]["n"]
    rows = db.query("MATCH (r:Repository) RETURN max(r.last_synced_at) AS t")
    out["last_synced_at"] = rows[0]["t"] if rows else None
    return out


# -- review / consolidation / contracts helpers ----------------------------------------------
_SYMBOL_FIELDS = ("s.id AS id, s.name AS name, s.qualified_name AS qualified_name, s.kind AS kind, "
                  "s.signature AS signature, s.start_line AS start_line, s.end_line AS end_line, "
                  "s.body_hash AS body_hash, s.shape_hash AS shape_hash, s.loc AS loc, s.calls AS calls, "
                  "s.exposes AS exposes, s.consumes AS consumes, s.scope AS scope, s.description AS description")


def blob_symbols(db: GraphDB, shas: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Symbols of indexed blobs, by blob sha (blobs that are not indexed are absent)."""
    out: dict[str, list[dict[str, Any]]] = {}
    shas = sorted(set(shas))
    for chunk in _chunks(shas, 1000):
        for sha in [r["sha"] for r in db.query("UNWIND $shas AS sha MATCH (f:FileBlob {sha:sha}) "
                                                "WHERE f.binary IS NULL RETURN f.sha AS sha", {"shas": chunk})]:
            out[sha] = []
        for r in db.query("UNWIND $shas AS sha MATCH (:FileBlob {sha:sha})-[:DEFINES]->(s:Symbol) "
                          f"RETURN sha, {_SYMBOL_FIELDS} ORDER BY s.start_line", {"shas": chunk}):
            out.setdefault(r.pop("sha"), []).append(r)
    return out


def symbol_embeddings(db: GraphDB, ids: Iterable[str]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for chunk in _chunks(sorted(set(ids)), 500):
        for r in db.query("UNWIND $ids AS i MATCH (s:Symbol {id:i}) RETURN s.id AS id, s.embedding AS v",
                          {"ids": chunk}):
            if r["v"] is not None:
                out[r["id"]] = list(r["v"])
    return out


def shape_matches(db: GraphDB, hashes: Iterable[str], default_only: bool = True) -> dict[str, list[dict[str, Any]]]:
    """Symbols (with their repo/branch/path) whose ``shape_hash`` is in ``hashes``: structural clones."""
    out: dict[str, list[dict[str, Any]]] = {}
    hashes = sorted({h for h in hashes if h})
    for chunk in _chunks(hashes, 500):
        rows = db.query("UNWIND $h AS h MATCH (s:Symbol {shape_hash:h}) "
                        "MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch)-[c:CONTAINS_FILE]->(:FileBlob)-[:DEFINES]->(s) "
                        "WHERE NOT $default_only OR b.is_default "
                        "RETURN h, s.id AS id, s.qualified_name AS qualified_name, s.kind AS kind, "
                        "s.signature AS signature, s.start_line AS start_line, s.end_line AS end_line, "
                        "s.body_hash AS body_hash, r.full_name AS repo, b.name AS branch, c.path AS path",
                        {"h": chunk, "default_only": default_only})
        for r in rows:
            out.setdefault(r.pop("h"), []).append(r)
    return out


def default_branch_symbols(db: GraphDB, repo: str | None = None, kinds: Iterable[str] = (), min_loc: int = 1,
                           with_embedding: bool = True) -> list[dict[str, Any]]:
    """Every symbol of the default branches (one row per repo/path), optionally scoped to one repository."""
    emb = ", s.embedding AS embedding" if with_embedding else ""
    return db.query(
        "MATCH (r:Repository)-[:HAS_BRANCH]->(b:Branch {is_default:true})-[c:CONTAINS_FILE]->(f:FileBlob)"
        "-[:DEFINES]->(s:Symbol) "
        "WHERE ($repo IS NULL OR r.id = $repo OR r.full_name = $repo OR r.name = $repo) "
        "  AND (size($kinds) = 0 OR s.kind IN $kinds) AND coalesce(s.loc, s.end_line - s.start_line + 1) >= $min_loc "
        "RETURN s.id AS id, s.name AS name, s.qualified_name AS qualified_name, s.kind AS kind, "
        "s.signature AS signature, s.start_line AS start_line, s.end_line AS end_line, "
        "coalesce(s.loc, s.end_line - s.start_line + 1) AS loc, s.body_hash AS body_hash, "
        f"s.shape_hash AS shape_hash, coalesce(s.language, f.language) AS language, r.full_name AS repo, "
        f"b.name AS branch, c.path AS path{emb}",
        {"repo": repo, "kinds": list(kinds), "min_loc": min_loc})


def endpoint_links(db: GraphDB, rel: str = "EXPOSES", default_only: bool = True) -> list[dict[str, Any]]:
    """(endpoint, symbol, repo, branch, path) rows for ``EXPOSES`` or ``CONSUMES``."""
    if rel not in ("EXPOSES", "CONSUMES"):
        raise ValueError("rel must be EXPOSES or CONSUMES")
    rows = db.query(
        f"MATCH (e:Endpoint)<-[:{rel}]-(s:Symbol)<-[:DEFINES]-(:FileBlob)<-[c:CONTAINS_FILE]-(b:Branch)"
        "<-[:HAS_BRANCH]-(r:Repository) WHERE NOT $default_only OR b.is_default "
        "RETURN e.key AS key, e.method AS method, e.path AS endpoint_path, s.id AS id, "
        "s.qualified_name AS qualified_name, s.kind AS kind, s.start_line AS start_line, s.end_line AS end_line, "
        "r.full_name AS repo, b.name AS branch, b.is_default AS is_default, c.path AS path "
        "ORDER BY key, repo, path", {"default_only": default_only})
    seen, out = set(), []
    for r in rows:
        k = (r["key"], r["id"], r["repo"], r["branch"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def repositories(db: GraphDB) -> list[dict[str, Any]]:
    return db.query("MATCH (r:Repository) RETURN r.id AS id, r.full_name AS full_name, r.name AS name, "
                    "r.url AS url, r.provider AS provider, r.default_branch AS default_branch ORDER BY full_name")
