# Banking System with Semantic Search

**CS-GY 6083 Database Systems · NYU · Fall 2026 · Track B (AI & Databases)**
Siddhant Sinha (ss21742) · Deekshitha Jaidi (dj2769)

A two-role banking web app (customer and admin). Its transaction search compares three
retrieval methods inside PostgreSQL: **keyword full-text search**, **exact vector search**
and **approximate vector search with an HNSW index**. An AI assistant answers questions
like *"How much did I spend on getting around the city last month?"*. It is built from
retrieval plus a local LLM, wrapped in guardrails that are enforced in code.

Everything runs locally and costs nothing: PostgreSQL 16 + pgvector in Docker,
the all-MiniLM-L6-v2 embedding model, and a local LLM through Ollama.

---

## Quick start

Prerequisites: **Docker Desktop** (running), **Python 3.10+**, and optionally **[Ollama](https://ollama.com)** for the LLM.

```bash
# 1. Python environment
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

# 2. Database: Postgres+pgvector in Docker, schema, ~234k rows of seed data, checks (~1 min)
./scripts/setup_db.sh

# 3. Embeddings: all-MiniLM-L6-v2 for every transaction and help article + HNSW index
#    (first run downloads the model, ~90 MB, and takes a few minutes)
python scripts/embed_all.py

# 4. Optional: the local LLM. Without it the assistant still answers, using templates.
ollama pull llama3.2:3b          # then make sure the Ollama app/server is running

# 5. Run the app
uvicorn app.main:app --reload
```

Open **http://localhost:8000**. Every seeded user's password is `Password123!`.

| Role | Login | Good for |
|---|---|---|
| Customer | `priya.sharma@mail.example` | Has checking and savings, plus regular commute and eating-out spending every month, so it's good for the assistant demo. |
| Customer | `liam.chen@mail.example` | One checking account with about 2,500 transactions (the heavy-account edge case). |
| Admin | `admin@bank.example` | Reports, customers, freezing accounts, help articles, assistant logs. |

Then run the search evaluation and the unit tests:

```bash
python eval/run_eval.py          # writes eval/results/summary.md and per_query.csv
pytest -q                        # guardrail + date-parsing tests (no DB needed)
```

---

## Architecture

One service, a **modular monolith**. Transfers need single-database ACID guarantees, and
Row-Level Security works per database connection, so splitting the app into services
would add distributed-transaction problems without any benefit at this scale. The routers
mark where the service could later be split.

```mermaid
flowchart LR
  B[Browser] -->|HTML forms| A[FastAPI app<br/>auth · customer · admin · search · assistant]
  A -->|"psycopg as app_user<br/>SET LOCAL app.user_id / app.user_role"| P[(PostgreSQL 16 + pgvector<br/>RLS on every user-scoped table)]
  A -->|query embeddings| E[all-MiniLM-L6-v2<br/>in-process]
  A -->|"context only, no tools"| L[Ollama<br/>llama3.2:3b]
  S[scripts/embed_all.py] -->|COPY vectors, build HNSW| P
```

```
app/
  main.py               FastAPI app, sessions, error pages
  db.py                 connection pool + per-request RLS session
  security.py           PBKDF2 password hashing
  web.py                templates, flash messages, login/role guards
  routers/              auth · customer · admin · search (+ assistant)
  services/
    search.py           keyword / exact vector / HNSW (the three compared methods)
    assistant.py        guardrails, intent routing, SQL-computed answers
    embeddings.py       MiniLM loading, query embedding, searchable text
    llm.py              Ollama client
  templates/, static/   server-rendered pages
db/
  schema.sql            tables, roles, grants, RLS policies, transfer_money(), indexes
  load.sql              bulk load with \copy + sequence fix
  checks.sql            20 integrity + security checks
seed/                   deterministic synthetic data generator (standard library only)
scripts/
  setup_db.sh           one-command database rebuild
  embed_all.py          embedding job (incremental) + HNSW index build
eval/
  queries.json          23 queries with rule-based ground truth
  run_eval.py           P@5, P@10, HNSW overlap, latency → eval/results/
tests/                  pytest unit tests
```

---

## Features

**Customer**: dashboard with balances, account history (date filter and paging),
transfers to their own or other customers' accounts, search, and the AI assistant.

**Admin**: bank-wide reports (deposits, volume, spending by category, assistant usage),
customer search, opening accounts, freezing, unfreezing and closing accounts, editing
help articles (re-embedded on save), reviewing assistant logs including blocked questions,
and searching across all customers.

---

## Security model

- **Row-Level Security does the access control, not the app.** The web app connects as
  `app_user`, which doesn't own the tables, so RLS applies. Each request runs in one
  transaction that starts with `SET LOCAL app.user_id` and `app.user_role`. Policies on
  Accounts, Transactions, Transfers, Chat_Logs, Chat_Retrieved_* and Doc_Chunks then
  limit every query, including the search and the assistant's retrieval, to what that
  user may see. Even a buggy query can't return another customer's rows.
- **Money only moves through `transfer_money()`.** It's a `SECURITY DEFINER` function
  that locks both accounts in id order (avoiding deadlocks) and checks ownership, active
  status and funds. It writes the transfer and both transaction legs atomically, and is
  idempotent through a per-form UUID key, so pressing Send twice sends once. `app_user`
  has no `UPDATE` on balances and no `INSERT` on transactions.
- **Least privilege.** `app_user` can register only `customer` users (the role column
  isn't insertable) and can update only `Accounts.status`.
- **Other measures:** passwords are stored as PBKDF2-SHA256 hashes, sessions use a signed
  cookie, and every SQL statement is parameterized.

## Search methods

| Method | How | Index |
|---|---|---|
| Keyword | `plainto_tsquery` terms OR-ed, matched against description + merchant name, ranked by `ts_rank` | GIN full-text |
| Semantic (exact) | cosine similarity to every visible transaction embedding | none (exact scan) |
| Semantic (HNSW) | approximate nearest neighbours, `ef_search=100`, `iterative_scan=relaxed_order` | HNSW (m=16, ef_construction=64) |

The searchable text is the description plus the merchant name. The merchant **category**
is deliberately left out of both keyword and semantic search, so the comparison measures
what each method gets from the words themselves. The search page has a *Compare all
three* mode that shows the methods side by side with latency and HNSW overlap.

## Assistant guardrails

1. **Input checks** run in code before any model sees the question: length cap,
   prompt-injection patterns, action requests (*"transfer $500…"*), other people's data
   (other customers, or account numbers the user doesn't own), and banking scope.
2. **Data boundary.** Retrieval runs on the user's RLS-scoped connection, so the LLM can
   only receive rows the user is allowed to see.
3. **No arithmetic by the model.** A spending question is matched to a category by
   embedding similarity (*"getting around the city"* → transportation), and the total is
   computed in SQL. The LLM only phrases it.
4. **Output check.** If any dollar amount in the reply doesn't appear in the context, the
   reply is thrown away and the computed answer is shown instead. Length is capped.
5. **No tools.** The LLM has no database access and cannot act. Every question, answer,
   guardrail flag and source is logged to Chat_Logs and Chat_Retrieved_*.

If Ollama isn't running, the assistant falls back to template answers and the rest of the
app works normally.

---

## Evaluation

`eval/run_eval.py` runs 23 queries in two groups. The **keyword** group uses exact words
from the data (*"Starbucks"*, *"Con Edison electric bill"*). The **semantic** group only
matches by meaning (*"getting around the city"*, *"salary"*, *"money put aside for
later"*). Ground truth is a rule per query, written in `eval/queries.json` before looking
at any results.

There are two scopes. **Admin** searches all ~234k transactions. **Customer** searches
one customer's own transactions through RLS, averaged over 25 customers. The metrics are
P@5, P@10, HNSW overlap@10 with exact search, and median latency.

Findings to watch for (and discuss in the reflection):
- **Keyword search gets lucky on stemming.** "getting around the **city**" matches
  *Citi Bike* because "city" and "Citi" stem to the same token. It finds transportation
  only by accident.
- **Keyword search confuses names.** "Uber" ranks *Uber Eats* (food delivery) first.
- **RLS blocks the GIN index.** For admin-wide keyword search Postgres does a sequential
  scan (about 0.8 s). It won't push the non-leakproof `@@` operator below an RLS
  security barrier, so the GIN index can't be used. The HNSW index still works because
  `Transaction_Embeddings` has no RLS of its own; the filter applies at the join.
- **Filtered HNSW.** For one customer, most HNSW candidates belong to other customers.
  Without `iterative_scan`, HNSW returns fewer results than asked for. With it, compare
  overlap@10 against exact search.

---

## Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `DB_PORT` | `5433` | Host port for the Docker Postgres |
| `POSTGRES_PASSWORD` / `APP_DB_PASSWORD` | `postgres` / `app_password_dev` | Superuser / app role passwords |
| `SECRET_KEY` | dev value | Signs session cookies. **Change it.** |
| `APP_TODAY` | today | Pins "today" for phrases like "last month" (the data covers Dec 2025 – Nov 2026) |
| `LLM_ENABLED`, `OLLAMA_URL`, `OLLAMA_MODEL` | `1`, `http://localhost:11434`, `llama3.2:3b` | Local LLM |

## Notes and limitations

- New transfers are keyword-searchable immediately. To make them semantically searchable,
  re-run `python scripts/embed_all.py`, which only embeds missing rows.
- The `Users` table has no RLS, because login has to look up a user by email before any
  identity is set. The app never shows other users to customers. Adding RLS there would
  need a `SECURITY DEFINER` login function.
- All data is synthetic and generated with a fixed seed, so `./scripts/setup_db.sh` gives
  identical databases on every machine.
- The HNSW queries use `hnsw.iterative_scan`, which needs pgvector 0.8 or newer. The
  `pgvector/pgvector:pg16` image includes it.
