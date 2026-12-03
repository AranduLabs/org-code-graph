import pytest

from codegraph.db.client import GraphDB
from codegraph.db.schema import ensure_schema
from codegraph.parsing.embeddings import HashEmbedder


@pytest.fixture
def db(tmp_path):
    g = GraphDB(tmp_path / "graph")
    ensure_schema(g)
    yield g
    g.close()


@pytest.fixture
def embedder():
    return HashEmbedder()
