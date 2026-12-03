import pytest

from org_code_graph.db.client import GraphDB
from org_code_graph.db.schema import ensure_schema
from org_code_graph.parsing.embeddings import HashEmbedder


@pytest.fixture
def db(tmp_path):
    g = GraphDB(tmp_path / "graph")
    ensure_schema(g)
    yield g
    g.close()


@pytest.fixture
def embedder():
    return HashEmbedder()
