#!/usr/bin/env python3
"""Search-quality evaluation: keyword vs exact vector vs HNSW.

    python eval/run_eval.py                 # admin scope (all data) + 25 customers
    python eval/run_eval.py --customers 50

For every query in eval/queries.json, each method returns its top 10, and we measure:
  * P@5, P@10 - fraction of the top k that is relevant. When fewer than k relevant
    transactions exist (common for one customer), the denominator is min(k, |relevant|),
    so a perfect ranking always scores 1.0.
  * overlap@10 (HNSW only) - share of the exact top 10 that HNSW also returned: the
    recall cost of the approximate index.
  * latency - median milliseconds per query, query embedding included.
Two scopes: "admin" searches all 234k transactions; "customer" searches one customer's
own transactions through RLS (the realistic case), averaged over N customers, skipping a
query for a customer who has nothing relevant.

Writes eval/results/per_query.csv and eval/results/summary.md.
"""
import argparse
import csv
import json
import os
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import db  # noqa: E402
from app.services import search  # noqa: E402
from app.services.embeddings import embed_one  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
K = 10
ADMIN = {"id": 0, "role": "admin"}


def relevant_ids(conn, spec) -> set:
    conds, params = [], []
    if "categories" in spec:
        conds.append("m.category = ANY(%s)"); params.append(spec["categories"])
    if "merchants" in spec:
        conds.append("m.name = ANY(%s)"); params.append(spec["merchants"])
    if "txn_types" in spec:
        conds.append("t.txn_type = ANY(%s)"); params.append(spec["txn_types"])
    if "description_regex" in spec:
        conds.append("t.description ~* %s"); params.append(spec["description_regex"])
    sql = ("SELECT t.txn_id FROM Transactions t LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id WHERE "
           + " AND ".join(conds))
    return {r["txn_id"] for r in conn.execute(sql, params).fetchall()}


def precision(ranked, rel, k):
    if not rel:
        return None
    return sum(1 for t in ranked[:k] if t in rel) / min(k, len(rel))


def evaluate(conn, scope, user_id, q, out):
    rel = relevant_ids(conn, q["relevant"])          # RLS: a customer's relevant set is their own
    if not rel:
        return
    exact_ids = None
    for mode in search.MODES:
        rows, ms = search.run(conn, q["query"], mode, K)
        ids = [r["txn_id"] for r in rows]
        if mode == "semantic":
            exact_ids = ids
        overlap = (len(set(ids) & set(exact_ids)) / len(exact_ids)
                   if mode == "hnsw" and exact_ids else None)
        out.append({"scope": scope, "user_id": user_id, "query_id": q["id"], "group": q["group"],
                    "query": q["query"], "method": mode, "n_relevant": len(rel), "returned": len(ids),
                    "p_at_5": precision(ids, rel, 5), "p_at_10": precision(ids, rel, 10),
                    "overlap_at_10": overlap, "ms": round(ms, 2)})


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def summarize(rows):
    lines = ["# Search quality: keyword vs semantic (exact) vs semantic (HNSW)", ""]
    for scope in ("admin", "customer"):
        sub = [r for r in rows if r["scope"] == scope]
        if not sub:
            continue
        lines += [f"## Scope: {scope}", "",
                  "| Group | Method | P@5 | P@10 | HNSW overlap@10 | median ms | n |",
                  "|---|---|---|---|---|---|---|"]
        for group in ("keyword", "semantic", "all"):
            for method in search.MODES:
                g = [r for r in sub if r["method"] == method and (group == "all" or r["group"] == group)]
                if not g:
                    continue
                ov = mean(r["overlap_at_10"] for r in g)
                lines.append(f"| {group} | {method} | {mean(r['p_at_5'] for r in g):.3f} | "
                             f"{mean(r['p_at_10'] for r in g):.3f} | {'' if ov is None else f'{ov:.3f}'} | "
                             f"{statistics.median(r['ms'] for r in g):.1f} | {len(g)} |")
        lines += ["", "Per query (P@10):", "", "| Query | Group | keyword | semantic | hnsw |", "|---|---|---|---|---|"]
        per = defaultdict(dict)
        for r in sub:
            per[(r["query_id"], r["query"], r["group"])].setdefault(r["method"], []).append(r["p_at_10"])
        for (qid, text, group), m in per.items():
            lines.append(f"| {qid} {text} | {group} | " + " | ".join(f"{mean(m.get(x, [])):.2f}" for x in search.MODES) + " |")
        lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--customers", type=int, default=25, help="how many customers (ids 1..N) for customer scope")
    args = ap.parse_args()
    queries = json.load(open(os.path.join(HERE, "queries.json")))["queries"]
    db.open_pool()
    print("Embedding queries...")
    for q in queries:
        embed_one(q["query"])                       # warm the cache so latency is search time
    rows = []
    with db.session(ADMIN) as conn:
        for q in queries:
            evaluate(conn, "admin", None, q, rows)
            print(f"  admin    {q['id']:<4} {q['query']}")
    for uid in range(1, args.customers + 1):
        with db.session({"id": uid, "role": "customer"}) as conn:
            for q in queries:
                evaluate(conn, "customer", uid, q, rows)
        print(f"  customer {uid} done")
    db.close_pool()

    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    with open(os.path.join(HERE, "results", "per_query.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    md = summarize(rows)
    with open(os.path.join(HERE, "results", "summary.md"), "w") as f:
        f.write(md)
    print("\n" + md)
    print("\nWrote eval/results/per_query.csv and eval/results/summary.md")


if __name__ == "__main__":
    main()
