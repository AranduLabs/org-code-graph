import json

from typer.testing import CliRunner

from org_code_graph.app import open_app
from org_code_graph.cli.main import app as cli
from org_code_graph.config import load_config
from org_code_graph.db import queries
from org_code_graph.parsing import ctags
from org_code_graph.parsing.ctags import parse_file
from org_code_graph.sync.indexer import INDEX_VERSION
from tests.fixtures.gitrepo import TempRepo

runner = CliRunner()

TIMED = '''import typing as t
import collections.abc as cabc
from os import path as p
import json


class TimestampSigner:
    """Works like the regular Signer but records the time of the signing."""

    import hmac as h

    def sign(self, value):
        """Sign a value with a timestamp."""
        return value
'''


def test_ctags_drops_python_import_aliases():
    names = {s.qualified_name for s in parse_file("timed.py", TIMED.encode()).symbols}
    assert names == {"TimestampSigner", "TimestampSigner.sign"}


def test_ctags_drops_js_imports_but_keeps_namespaces():
    src = b'import { a as b } from "x";\nimport * as ns from "y";\nexport function g() {}\nnamespace Foo { }\n'
    names = {s.name for s in parse_file("b.ts", src).symbols}
    assert "g" in names and "Foo" in names and not names & {"b", "ns", "a"}


def test_is_import_tag():
    assert ctags.is_import_tag({"name": "t", "nameref": "module:typing", "pattern": "/^import typing as t$/"})
    assert ctags.is_import_tag({"name": "x", "roles": "imported", "pattern": "/^foo$/"})
    assert ctags.is_import_tag({"name": "p", "pattern": "/^from os import path as p$/"})
    assert not ctags.is_import_tag({"name": "f", "roles": "def", "pattern": "/^def f():$/"})


def _flat(text):
    return " ".join(text.split())  # rich wraps long lines


def _invoke(*args):
    result = runner.invoke(cli, [str(a) for a in args], env={"COLUMNS": "250"})
    assert result.exit_code == 0, result.output
    return result.stdout


def test_reindex_replaces_stale_symbols(tmp_path, monkeypatch):
    repo = TempRepo(tmp_path / "repos" / "signing")
    repo.commit({"timed.py": TIMED}, "init")
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text(f"database: {{path: data/graph}}\ncache_dir: data/cache\nembeddings: {{backend: hash}}\n"
                   f"sources:\n  - provider: local\n    repos: [{repo.url}]\n")

    # simulate a database built by the old parser (v1): import aliases indexed as symbols
    monkeypatch.setattr(ctags, "is_import_tag", lambda tag: False)
    _invoke("sync", "-c", cfg)
    with open_app(load_config(cfg)) as a:
        queries.set_index_version(a.db, 1)
    monkeypatch.undo()

    def names():
        with open_app(load_config(cfg)) as a:
            return {r["n"] for r in a.db.query("MATCH (s:Symbol) RETURN s.qualified_name AS n")}

    assert {"t", "cabc"} <= names()
    # a normal sync does not touch content-addressed blobs: the junk stays, and status/doctor warn
    out = runner.invoke(cli, ["sync", "-c", str(cfg)])
    assert "sync --reindex" in _flat(out.output) and {"t", "cabc"} <= names()
    st = runner.invoke(cli, ["status", "-c", str(cfg), "--json"])
    assert "sync --reindex" in _flat(st.output)
    assert json.loads(st.stdout.strip().splitlines()[-1])["index_version"] == 1
    assert "sync --reindex" in _flat(_invoke("doctor", "-c", cfg))

    report = json.loads(_invoke("sync", "-c", cfg, "--reindex", "--json"))
    assert report["reindex"] and report["blobs_indexed"] == 1 and report["branches_updated"] == 1
    assert names() == {"TimestampSigner", "TimestampSigner.sign"}
    with open_app(load_config(cfg)) as a:
        assert a.index_version == INDEX_VERSION and not a.warnings
        # CHILD_OF rebuilt for the new symbols, no dangling nodes left
        assert a.db.query("MATCH (:Symbol)-[:CHILD_OF]->(p:Symbol) RETURN p.name AS n")[0]["n"] == "TimestampSigner"
    assert "sync --reindex" not in _flat(runner.invoke(cli, ["status", "-c", str(cfg)]).output)


def test_new_database_gets_current_index_version(tmp_path):
    cfg = tmp_path / "org-code-graph.yaml"
    cfg.write_text("database: {path: g}\ncache_dir: c\nembeddings: {backend: hash}\n")
    with open_app(load_config(cfg)) as a:
        assert a.index_version == INDEX_VERSION and not a.index_outdated
        assert queries.get_index_version(a.db) == INDEX_VERSION
