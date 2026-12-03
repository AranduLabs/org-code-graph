import threading

import pytest

from org_code_graph.db import queries
from org_code_graph.db.client import GraphDB, StoreLockedError
from org_code_graph.parsing.ctags import parse_file, parse_files
from org_code_graph.parsing.embeddings import FastEmbedder
from org_code_graph.sync.indexer import BlobInput, index_blobs

PY = b'''import time


class PaymentClient:
    """Client for the payments gateway."""

    def retry_payment(self, payment_id: str, attempts: int = 3) -> bool:
        """Retry a failed payment with exponential backoff."""
        for i in range(attempts):
            time.sleep(2 ** i)
        return True


# Parse a CSV file into rows of dictionaries.
def parse_csv(path):
    return []
'''

TS = b'''/**
 * Send a welcome email to a newly registered user.
 */
export async function sendWelcomeEmail(user: User): Promise<void> {
  await mailer.send(user.email);
}

export class InvoiceService {
  // Compute invoice totals including taxes
  computeTotal(items: Item[]): number {
    return items.reduce((a, b) => a + b.price, 0);
  }
}

export const formatCurrency = (amount: number, currency: string) => `${amount} ${currency}`;
'''


def by_name(parsed):
    return {s.name: s for s in parsed.symbols}


def test_parse_python_symbols_and_docstrings():
    parsed = parse_file("billing/client.py", PY)
    assert parsed.language == "Python"
    syms = by_name(parsed)
    assert syms["PaymentClient"].kind == "class"
    assert syms["PaymentClient"].description == "Client for the payments gateway."
    retry = syms["retry_payment"]
    assert retry.kind == "method" and retry.scope == "PaymentClient"
    assert retry.signature.startswith("(self, payment_id: str, attempts: int = 3)")
    assert retry.description == "Retry a failed payment with exponential backoff."
    assert retry.start_line == 7 and retry.end_line == 11
    assert syms["parse_csv"].description == "Parse a CSV file into rows of dictionaries."
    assert "retry_payment" in retry.embedding_text() and "backoff" in retry.embedding_text()


def test_parse_typescript_symbols_and_comments():
    parsed = parse_file("src/mail.ts", TS)
    assert parsed.language == "TypeScript"
    syms = by_name(parsed)
    assert syms["sendWelcomeEmail"].kind == "function"
    assert syms["sendWelcomeEmail"].description == "Send a welcome email to a newly registered user."
    assert syms["sendWelcomeEmail"].signature.startswith("(user: User)")
    assert syms["computeTotal"].kind == "method" and syms["computeTotal"].scope == "InvoiceService"
    assert syms["computeTotal"].description == "Compute invoice totals including taxes"
    assert syms["formatCurrency"].kind == "function"
    assert syms["sendWelcomeEmail"].end_line >= 6


def test_parse_batch_keeps_order_and_handles_unknown_files():
    out = parse_files([("a.py", PY), ("notes.txt", b"hello"), ("b.ts", TS)])
    assert [f.language for f in out] == ["Python", None, "TypeScript"]
    assert out[1].symbols == []


def _seed_branch(db, files):
    def work(tx):
        queries.upsert_repository(tx, {"id": "local:acme/pay", "name": "pay", "full_name": "acme/pay"})
        bid = queries.upsert_branch(tx, "local:acme/pay", {"name": "main", "is_default": True, "commit_sha": "c1"})
        queries.set_branch_files(tx, bid, files)
    db.transaction(work)


def test_index_and_vector_search(db, embedder):
    blobs = [BlobInput("sha-py", "billing/client.py", PY), BlobInput("sha-ts", "src/mail.ts", TS)]
    n_blobs, n_syms = index_blobs(db, embedder, blobs)
    assert n_blobs == 2 and n_syms >= 7
    _seed_branch(db, [{"path": b.path, "sha": b.sha} for b in blobs])

    # CHILD_OF + WRITTEN_IN
    rows = db.query("MATCH (m:Symbol {name:'retry_payment'})-[:CHILD_OF]->(c:Symbol) RETURN c.name AS n")
    assert rows == [{"n": "PaymentClient"}]
    rows = db.query("MATCH (:FileBlob {sha:'sha-ts'})-[:WRITTEN_IN]->(l) RETURN l.name AS n")
    assert rows == [{"n": "TypeScript"}]

    hits = queries.find_similar_implementations(db, embedder.embed_query("retry failed payment"), top_k=3)
    assert hits[0]["name"] == "retry_payment"
    assert hits[0]["locations"][0]["path"] == "billing/client.py"
    hits = queries.find_similar_implementations(db, embedder.embed_query("send welcome email"),
                                                top_k=3, language="typescript")
    assert hits[0]["name"] == "sendWelcomeEmail"
    assert all(h["language"] == "TypeScript" for h in hits)

    ft = queries.fulltext_search(db, "invoice", top_k=3)
    assert ft and ft[0]["name"] in {"InvoiceService", "computeTotal"}


def test_reindex_is_idempotent(db, embedder):
    blobs = [BlobInput("sha-py", "a.py", PY)]
    index_blobs(db, embedder, blobs)
    index_blobs(db, embedder, blobs)
    assert db.query("MATCH (s:Symbol) RETURN count(s) AS n")[0]["n"] == 3
    assert db.query("MATCH (:FileBlob)-[d:DEFINES]->() RETURN count(d) AS n")[0]["n"] == 3


def test_db_usable_from_many_threads(db):
    errors = []

    def worker(i):
        try:
            db.query("MERGE (t:Topic {name:$n})", {"n": f"t{i % 5}"})
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert db.query("MATCH (t:Topic) RETURN count(t) AS n")[0]["n"] == 5


def test_transaction_rolls_back(db):
    def boom(tx):
        tx.run("CREATE (:Topic {name:'x'})")
        raise ValueError("fail")

    with pytest.raises(ValueError):
        db.transaction(boom)
    assert db.query("MATCH (t:Topic) RETURN count(t) AS n")[0]["n"] == 0


def test_second_writer_is_locked(db):
    with pytest.raises(StoreLockedError):
        GraphDB(db.path)


@pytest.mark.slow
def test_fastembed_real_model():
    emb = FastEmbedder()
    vecs = emb.embed(["retry a failed payment", "send welcome email"])
    assert len(vecs) == 2 and len(vecs[0]) == 384
    assert abs(sum(x * x for x in vecs[0]) - 1.0) < 1e-4
    q = emb.embed_query("payment retries")
    sim = [sum(a * b for a, b in zip(q, v)) for v in vecs]
    assert sim[0] > sim[1]
