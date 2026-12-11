"""Idempotent schema setup: constraints, vector and full-text indexes."""

from __future__ import annotations

from org_code_graph.db.client import GraphDB

EMBEDDING_DIM = 384
VECTOR_INDEX = "symbol_embedding"
FULLTEXT_INDEX = "symbol_text"

_UNIQUE = [
    ("org_id", "Organization", "id"),
    ("repo_id", "Repository", "id"),
    ("branch_id", "Branch", "id"),
    ("blob_sha", "FileBlob", "sha"),
    ("symbol_id", "Symbol", "id"),
    ("language_name", "ProgrammingLanguage", "name"),
    ("topic_name", "Topic", "name"),
    ("endpoint_key", "Endpoint", "key"),
    ("callname_name", "CallName", "name"),
]


def schema_statements(dim: int = EMBEDDING_DIM) -> list[str]:
    stmts = [
        f"CREATE CONSTRAINT {name} IF NOT EXISTS FOR (n:{label}) REQUIRE n.{prop} IS UNIQUE"
        for name, label, prop in _UNIQUE
    ]
    stmts.append(
        f"CREATE VECTOR INDEX {VECTOR_INDEX} IF NOT EXISTS FOR (s:Symbol) ON (s.embedding) "
        f"OPTIONS {{indexConfig: {{`vector.dimensions`: {dim}, `vector.similarity_function`: 'cosine'}}}}"
    )
    stmts.append(
        f"CREATE FULLTEXT INDEX {FULLTEXT_INDEX} IF NOT EXISTS FOR (s:Symbol) "
        f"ON EACH [s.name, s.description]"
    )
    # range index: call resolution looks symbols up by plain name (trace_calls); SIMILAR_TO edges are
    # traversed from symbols by id (unique constraint) and filtered by score at query time
    stmts.append("CREATE INDEX symbol_name IF NOT EXISTS FOR (s:Symbol) ON (s.name)")
    stmts.append("CREATE INDEX callname_name IF NOT EXISTS FOR (c:CallName) ON (c.name)")
    # clone detection (review_changes, find_consolidation_candidates) and overlap
    stmts.append("CREATE INDEX symbol_shape IF NOT EXISTS FOR (s:Symbol) ON (s.shape_hash)")
    stmts.append("CREATE INDEX symbol_body IF NOT EXISTS FOR (s:Symbol) ON (s.body_hash)")
    return stmts


def ensure_schema(db: GraphDB, dim: int = EMBEDDING_DIM) -> None:
    if db.read_only:
        return
    for stmt in schema_statements(dim):
        db.query(stmt)
