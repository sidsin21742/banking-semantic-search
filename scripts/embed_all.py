#!/usr/bin/env python3
"""Fill Transaction_Embeddings and Doc_Chunks.embedding with all-MiniLM-L6-v2, then build
the HNSW indexes.

    python scripts/embed_all.py             # incremental: only rows without an embedding
    python scripts/embed_all.py --rebuild   # wipe and re-embed everything

Runs as the database superuser (ADMIN_DATABASE_URL) because it writes for every customer.
Takes a few minutes the first time on a laptop. Re-run it after new transfers to make
them searchable semantically (the keyword search sees them immediately).

Speed trick: many transactions share the exact same text ("Subway fare - MTA Subway"),
so each distinct text is embedded once and the vector is reused.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import psycopg  # noqa: E402

from app import config  # noqa: E402
from app.services.embeddings import embed, to_pg, txn_text  # noqa: E402

BATCH_ROWS = 20_000


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="delete existing embeddings first")
    ap.add_argument("--skip-index", action="store_true", help="don't (re)build the HNSW indexes")
    args = ap.parse_args()
    model = config.EMBED_MODEL
    t0 = time.time()

    with psycopg.connect(config.ADMIN_DATABASE_URL, autocommit=True) as conn:
        if args.rebuild:
            conn.execute("DROP INDEX IF EXISTS transaction_hnsw_idx")
            conn.execute("DELETE FROM Transaction_Embeddings WHERE model_name = %s", (model,))
            conn.execute("UPDATE Doc_Chunks SET embedding = NULL")

        # ---- help-centre passages
        docs = conn.execute("SELECT chunk_id, doc_title, chunk_text FROM Doc_Chunks "
                            "WHERE embedding IS NULL ORDER BY chunk_id").fetchall()
        if docs:
            vecs = embed([f"{title}. {text}" for _, title, text in docs])
            with conn.transaction():
                for (cid, _, _), v in zip(docs, vecs):
                    conn.execute("UPDATE Doc_Chunks SET embedding = %s::vector WHERE chunk_id = %s", (to_pg(v), cid))
        print(f"Help passages embedded: {len(docs)}")

        # ---- transactions
        rows = conn.execute(
            """SELECT t.txn_id, t.description, m.name
               FROM Transactions t LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
               WHERE NOT EXISTS (SELECT 1 FROM Transaction_Embeddings te
                                 WHERE te.txn_id = t.txn_id AND te.model_name = %s)
               ORDER BY t.txn_id""", (model,)).fetchall()
        texts = [txn_text(desc, merchant) for _, desc, merchant in rows]
        unique = sorted(set(texts))
        print(f"Transactions to embed: {len(rows):,} ({len(unique):,} distinct texts)")
        if rows:
            vec_text = dict(zip(unique, (to_pg(v) for v in embed(unique, progress=True))))
            for i in range(0, len(rows), BATCH_ROWS):
                with conn.transaction(), conn.cursor().copy(
                        "COPY Transaction_Embeddings (txn_id, model_name, embedding) FROM STDIN") as copy:
                    for (txn_id, _, _), text in zip(rows[i:i + BATCH_ROWS], texts[i:i + BATCH_ROWS]):
                        copy.write_row((txn_id, model, vec_text[text]))
                print(f"  written {min(i + BATCH_ROWS, len(rows)):,}/{len(rows):,}")

        # ---- HNSW indexes (built after loading: much faster than inserting into an index)
        if not args.skip_index:
            print("Building HNSW indexes (can take a few minutes)...")
            conn.execute("SET maintenance_work_mem = '1GB'")
            conn.execute("CREATE INDEX IF NOT EXISTS transaction_hnsw_idx ON Transaction_Embeddings "
                         "USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)")
            conn.execute("CREATE INDEX IF NOT EXISTS doc_chunks_hnsw_idx ON Doc_Chunks "
                         "USING hnsw (embedding vector_cosine_ops)")
        conn.execute("ANALYZE Transaction_Embeddings")
        conn.execute("ANALYZE Doc_Chunks")
        n = conn.execute("SELECT COUNT(*) FROM Transaction_Embeddings WHERE model_name = %s", (model,)).fetchone()[0]
    print(f"Done in {time.time() - t0:.0f}s. Transaction_Embeddings now has {n:,} rows for {model}.")


if __name__ == "__main__":
    main()
