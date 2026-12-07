"""The three retrieval methods compared in the project. All share one signature:

    method(conn, query, k) -> list of rows (txn_id, account_id, txn_type, amount,
                                            description, created_at, merchant, category, score)

None of them filter by user in SQL: Row-Level Security does it, inside the query and
before ranking, so a customer only ever ranks their own transactions and an admin
ranks everyone's. The same code therefore serves both roles.

  keyword  - PostgreSQL full-text search over description + merchant name, terms OR-ed,
             ranked by ts_rank. Uses the GIN index on descriptions.
  semantic - exact nearest neighbours: cosine similarity against every visible embedding.
             The ORDER BY expression is written so the HNSW index can't be used.
  hnsw     - approximate nearest neighbours through the HNSW index. Iterative scan
             (pgvector >= 0.8) keeps scanning when RLS filters out most candidates;
             without it a customer could get back only the few of the 40 default
             candidates that happen to be theirs.
"""
import time

from .. import config
from .embeddings import embed_one, to_pg

MODES = ("keyword", "semantic", "hnsw")

_COLUMNS = """t.txn_id, t.account_id, t.txn_type, t.amount, t.description, t.created_at,
              m.name AS merchant, m.category"""

KEYWORD_SQL = f"""
WITH q AS (
    -- plainto_tsquery stems and drops stop words; we OR the terms instead of AND-ing them
    -- so long natural-language queries still match something (a fairer baseline).
    SELECT NULLIF(replace(plainto_tsquery('english', %(q)s)::text, ' & ', ' | '), '')::tsquery AS tsq
)
SELECT {_COLUMNS},
       ts_rank(to_tsvector('english', coalesce(t.description, '') || ' ' || coalesce(m.name, '')),
               q.tsq) AS score
FROM q, Transactions t
LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
WHERE q.tsq IS NOT NULL
  AND (to_tsvector('english', coalesce(t.description, '')) @@ q.tsq
       OR t.merchant_id = ANY (ARRAY(SELECT merchant_id FROM Merchants
                                     WHERE to_tsvector('english', name) @@ q.tsq)))
ORDER BY score DESC, t.created_at DESC
LIMIT %(k)s
"""

EXACT_SQL = f"""
SELECT {_COLUMNS}, 1 - (te.embedding <=> %(v)s::vector) AS score
FROM Transaction_Embeddings te
JOIN Transactions t ON t.txn_id = te.txn_id
LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
WHERE te.model_name = %(model)s
ORDER BY 1 - (te.embedding <=> %(v)s::vector) DESC   -- not the indexed operator form -> exact scan
LIMIT %(k)s
"""

HNSW_SQL = f"""
SELECT {_COLUMNS}, 1 - (te.embedding <=> %(v)s::vector) AS score
FROM Transaction_Embeddings te
JOIN Transactions t ON t.txn_id = te.txn_id
LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
WHERE te.model_name = %(model)s
ORDER BY te.embedding <=> %(v)s::vector                -- indexed operator form -> HNSW
LIMIT %(k)s
"""

DOCS_SQL = """
SELECT chunk_id, doc_title, chunk_text, 1 - (embedding <=> %(v)s::vector) AS score
FROM Doc_Chunks
WHERE embedding IS NOT NULL
ORDER BY embedding <=> %(v)s::vector
LIMIT %(k)s
"""


def keyword(conn, query: str, k: int = 10):
    return conn.execute(KEYWORD_SQL, {"q": query, "k": k}).fetchall()


def semantic(conn, query: str, k: int = 10, vec=None):
    v = to_pg(vec or embed_one(query))
    return conn.execute(EXACT_SQL, {"v": v, "k": k, "model": config.EMBED_MODEL}).fetchall()


def hnsw(conn, query: str, k: int = 10, vec=None, ef_search: int = 100):
    v = to_pg(vec or embed_one(query))
    conn.execute("SELECT set_config('hnsw.ef_search', %s, true), "
                 "set_config('hnsw.iterative_scan', 'relaxed_order', true)", (str(ef_search),))
    rows = conn.execute(HNSW_SQL, {"v": v, "k": k, "model": config.EMBED_MODEL}).fetchall()
    return sorted(rows, key=lambda r: -r["score"])   # relaxed_order may be slightly out of order


def run(conn, query: str, mode: str, k: int = 10):
    """Run one method; returns (rows, milliseconds). Query embedding time is included for
    the vector methods, since a real request has to pay it too (it is cached on repeats)."""
    fn = {"keyword": keyword, "semantic": semantic, "hnsw": hnsw}[mode]
    start = time.perf_counter()
    rows = fn(conn, query, k)
    return rows, (time.perf_counter() - start) * 1000


def docs(conn, query: str, k: int = 3, vec=None):
    v = to_pg(vec or embed_one(query))
    return conn.execute(DOCS_SQL, {"v": v, "k": k}).fetchall()
