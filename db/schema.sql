-- =====================================================================
-- Banking System with Semantic Search — database schema (Part 3 build)
-- CS-GY 6083 · Siddhant Sinha (ss21742) · Deekshitha Jaidi (dj2769)
--
-- Run as a superuser (the `postgres` user in the Docker container):
--   psql -v app_password=... -f db/schema.sql
--
-- Based on the Part 2 relational design. Changes for the app, all additive:
--   * Users.role defaults to 'customer'; app_user may only insert
--     (name, email, password_hash), so the web app cannot create admins.
--   * RLS added to Transfers, Chat_Retrieved_* and Doc_Chunks, so every
--     user-scoped table is protected, not just Accounts/Transactions/Chat_Logs.
--   * Admins may open accounts (balance starts at 0) and edit help articles.
--   * EXECUTE on transfer_money revoked from PUBLIC; only app_user gets it.
--   * Extra indexes: (account_id, created_at), transfer_id, full-text search.
-- =====================================================================

\set ON_ERROR_STOP on
SET client_min_messages = warning;   -- hide the cascade notices on re-runs
\if :{?app_password}
\else
  \set app_password 'app_password_dev'
\endif

-- Start from a clean slate so the script is re-runnable.
DROP SCHEMA IF EXISTS public CASCADE;
CREATE SCHEMA public;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bank_owner') THEN
        CREATE ROLE bank_owner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_user') THEN
        CREATE ROLE app_user LOGIN;
    END IF;
END $$;
ALTER ROLE app_user WITH LOGIN PASSWORD :'app_password';

ALTER SCHEMA public OWNER TO bank_owner;
GRANT USAGE ON SCHEMA public TO app_user;

CREATE EXTENSION IF NOT EXISTS vector;

-- Everything below is created by, and therefore owned by, bank_owner.
SET ROLE bank_owner;

-- ---------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------
CREATE TABLE Users (
    user_id       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          VARCHAR(100) NOT NULL,
    email         VARCHAR(255) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          VARCHAR(20) NOT NULL DEFAULT 'customer'
                  CHECK (role IN ('customer', 'admin')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE Accounts (
    account_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES Users(user_id),
    account_type VARCHAR(30) NOT NULL CHECK (account_type IN ('checking', 'savings')),
    balance      NUMERIC(15,2) NOT NULL DEFAULT 0 CHECK (balance >= 0),
    status       VARCHAR(20) NOT NULL DEFAULT 'active'
                 CHECK (status IN ('active', 'frozen', 'closed')),
    opened_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE Merchants (
    merchant_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        VARCHAR(150) NOT NULL,
    category    VARCHAR(100)
                CHECK (category IN ('transportation', 'food', 'groceries',
                                    'shopping', 'entertainment', 'utilities',
                                    'health', 'education', 'travel'))
);

CREATE TABLE Transfers (
    transfer_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    from_account_id BIGINT NOT NULL REFERENCES Accounts(account_id),
    to_account_id   BIGINT NOT NULL REFERENCES Accounts(account_id),
    amount          NUMERIC(15,2) NOT NULL CHECK (amount > 0),
    status          VARCHAR(20) NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'completed', 'failed')),
    idempotency_key UUID NOT NULL UNIQUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (from_account_id <> to_account_id)
);

CREATE TABLE Transactions (
    txn_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id  BIGINT NOT NULL REFERENCES Accounts(account_id),
    merchant_id BIGINT REFERENCES Merchants(merchant_id),
    transfer_id BIGINT REFERENCES Transfers(transfer_id),
    txn_type    VARCHAR(30) NOT NULL
                CHECK (txn_type IN ('deposit', 'withdrawal', 'payment',
                                    'transfer_in', 'transfer_out')),
    amount      NUMERIC(15,2) NOT NULL CHECK (amount > 0),
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE Chat_Logs (
    log_id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        BIGINT NOT NULL REFERENCES Users(user_id),
    question       TEXT NOT NULL,
    answer         TEXT,
    guardrail_flag BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 384 = output size of all-MiniLM-L6-v2 (free, runs locally).
CREATE TABLE Doc_Chunks (
    chunk_id   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    doc_title  VARCHAR(255) NOT NULL,
    chunk_text TEXT NOT NULL,
    embedding  VECTOR(384)
);

-- Weak entity: identified by (txn_id, model_name).
CREATE TABLE Transaction_Embeddings (
    txn_id     BIGINT NOT NULL REFERENCES Transactions(txn_id) ON DELETE CASCADE,
    model_name VARCHAR(100) NOT NULL,
    embedding  VECTOR(384) NOT NULL,
    PRIMARY KEY (txn_id, model_name)
);

CREATE TABLE Chat_Retrieved_Chunks (
    log_id           BIGINT NOT NULL REFERENCES Chat_Logs(log_id) ON DELETE CASCADE,
    chunk_id         BIGINT NOT NULL REFERENCES Doc_Chunks(chunk_id),
    similarity_score NUMERIC(8,6),
    PRIMARY KEY (log_id, chunk_id)
);

CREATE TABLE Chat_Retrieved_Transactions (
    log_id          BIGINT NOT NULL REFERENCES Chat_Logs(log_id) ON DELETE CASCADE,
    txn_id          BIGINT NOT NULL REFERENCES Transactions(txn_id),
    relevance_score NUMERIC(8,6),
    PRIMARY KEY (log_id, txn_id)
);

-- ---------------------------------------------------------------------
-- B-tree indexes (joins and filters used by the app)
-- ---------------------------------------------------------------------
CREATE INDEX idx_accounts_user           ON Accounts(user_id);
CREATE INDEX idx_transactions_account    ON Transactions(account_id);
CREATE INDEX idx_transactions_acct_date  ON Transactions(account_id, created_at DESC);
CREATE INDEX idx_transactions_date       ON Transactions(created_at);
CREATE INDEX idx_transactions_merchant   ON Transactions(merchant_id);
CREATE INDEX idx_transactions_transfer   ON Transactions(transfer_id);
CREATE INDEX idx_transfers_from          ON Transfers(from_account_id);
CREATE INDEX idx_transfers_to            ON Transfers(to_account_id);
CREATE INDEX idx_chat_logs_user          ON Chat_Logs(user_id);
CREATE INDEX idx_chat_chunks_chunk       ON Chat_Retrieved_Chunks(chunk_id);
CREATE INDEX idx_chat_transactions_txn   ON Chat_Retrieved_Transactions(txn_id);

-- Keyword baseline: full-text index on transaction descriptions.
CREATE INDEX idx_transactions_fts
    ON Transactions USING gin (to_tsvector('english', coalesce(description, '')));

-- HNSW (approximate nearest neighbour) indexes for semantic search.
-- Built after the embeddings are loaded (see embeddings/README), because
-- building HNSW on a populated table is much faster than inserting into it.
--   CREATE INDEX transaction_hnsw_idx ON Transaction_Embeddings
--       USING hnsw (embedding vector_cosine_ops);
--   CREATE INDEX doc_chunks_hnsw_idx ON Doc_Chunks
--       USING hnsw (embedding vector_cosine_ops);

-- ---------------------------------------------------------------------
-- Money transfer (the only way money moves)
-- ---------------------------------------------------------------------
CREATE FUNCTION transfer_money(p_from BIGINT, p_to BIGINT,
                               p_amount NUMERIC, p_key UUID,
                               p_description TEXT DEFAULT NULL)
RETURNS BIGINT
LANGUAGE plpgsql
SECURITY DEFINER             -- runs as bank_owner, which bypasses RLS
SET search_path = public
AS $$
DECLARE
    v_user        BIGINT := NULLIF(current_setting('app.user_id', true), '')::BIGINT;
    v_from        Accounts%ROWTYPE;
    v_to          Accounts%ROWTYPE;
    v_transfer_id BIGINT;
BEGIN
    -- Same idempotency key: return the existing transfer, do nothing again.
    SELECT transfer_id INTO v_transfer_id FROM Transfers WHERE idempotency_key = p_key;
    IF FOUND THEN
        RETURN v_transfer_id;
    END IF;

    IF p_amount IS NULL OR p_amount <= 0 THEN
        RAISE EXCEPTION 'Amount must be positive';
    END IF;

    -- Lock both accounts, always in id order, to avoid deadlocks.
    PERFORM 1 FROM Accounts WHERE account_id IN (p_from, p_to)
    ORDER BY account_id FOR UPDATE;

    SELECT * INTO v_from FROM Accounts WHERE account_id = p_from;
    SELECT * INTO v_to   FROM Accounts WHERE account_id = p_to;

    IF v_from.account_id IS NULL OR v_to.account_id IS NULL THEN
        RAISE EXCEPTION 'Account not found';
    END IF;
    IF v_user IS NULL OR v_from.user_id <> v_user THEN
        RAISE EXCEPTION 'You can only transfer from your own account';
    END IF;
    IF p_from = p_to THEN
        RAISE EXCEPTION 'Cannot transfer to the same account';
    END IF;
    IF v_from.status <> 'active' OR v_to.status <> 'active' THEN
        RAISE EXCEPTION 'Both accounts must be active';
    END IF;
    IF v_from.balance < p_amount THEN
        RAISE EXCEPTION 'Insufficient funds';
    END IF;

    INSERT INTO Transfers (from_account_id, to_account_id, amount, status, idempotency_key)
    VALUES (p_from, p_to, p_amount, 'pending', p_key)
    RETURNING transfer_id INTO v_transfer_id;

    UPDATE Accounts SET balance = balance - p_amount WHERE account_id = p_from;
    UPDATE Accounts SET balance = balance + p_amount WHERE account_id = p_to;

    INSERT INTO Transactions (account_id, transfer_id, txn_type, amount, description)
    VALUES (p_from, v_transfer_id, 'transfer_out', p_amount,
            COALESCE(p_description, 'Transfer to account ' || p_to)),
           (p_to,   v_transfer_id, 'transfer_in',  p_amount,
            COALESCE(p_description, 'Transfer from account ' || p_from));

    UPDATE Transfers SET status = 'completed' WHERE transfer_id = v_transfer_id;
    RETURN v_transfer_id;
END;
$$;

REVOKE ALL ON FUNCTION transfer_money(BIGINT, BIGINT, NUMERIC, UUID, TEXT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION transfer_money(BIGINT, BIGINT, NUMERIC, UUID, TEXT) TO app_user;

-- ---------------------------------------------------------------------
-- Privileges for the web app's login role
-- ---------------------------------------------------------------------
GRANT SELECT ON Users, Accounts, Merchants, Transactions, Transfers,
                Doc_Chunks, Transaction_Embeddings,
                Chat_Logs, Chat_Retrieved_Chunks, Chat_Retrieved_Transactions
      TO app_user;
GRANT INSERT (name, email, password_hash) ON Users TO app_user;   -- registration (always 'customer')
GRANT INSERT (user_id, account_type) ON Accounts TO app_user;     -- admins open accounts (balance 0)
GRANT UPDATE (status) ON Accounts TO app_user;                    -- admins freeze / close
GRANT INSERT ON Chat_Logs, Chat_Retrieved_Chunks, Chat_Retrieved_Transactions TO app_user;
GRANT INSERT (doc_title, chunk_text, embedding),
      UPDATE (doc_title, chunk_text, embedding) ON Doc_Chunks TO app_user;  -- admins edit help
-- app_user can never UPDATE balances or INSERT Transactions/Transfers directly.

-- ---------------------------------------------------------------------
-- Row-Level Security
-- The backend runs every request inside a transaction that does:
--   SET LOCAL app.user_id = '<id>'; SET LOCAL app.user_role = '<role>';
-- ---------------------------------------------------------------------
CREATE FUNCTION app_uid() RETURNS BIGINT LANGUAGE sql STABLE AS
$$ SELECT NULLIF(current_setting('app.user_id', true), '')::BIGINT $$;
CREATE FUNCTION app_is_admin() RETURNS BOOLEAN LANGUAGE sql STABLE AS
$$ SELECT coalesce(current_setting('app.user_role', true), '') = 'admin' $$;
GRANT EXECUTE ON FUNCTION app_uid(), app_is_admin() TO app_user;

ALTER TABLE Accounts                    ENABLE ROW LEVEL SECURITY;
ALTER TABLE Transactions                ENABLE ROW LEVEL SECURITY;
ALTER TABLE Transfers                   ENABLE ROW LEVEL SECURITY;
ALTER TABLE Chat_Logs                   ENABLE ROW LEVEL SECURITY;
ALTER TABLE Chat_Retrieved_Chunks       ENABLE ROW LEVEL SECURITY;
ALTER TABLE Chat_Retrieved_Transactions ENABLE ROW LEVEL SECURITY;
ALTER TABLE Doc_Chunks                  ENABLE ROW LEVEL SECURITY;

-- Accounts
CREATE POLICY customer_account_access ON Accounts FOR SELECT
    USING (user_id = app_uid());
CREATE POLICY admin_account_access ON Accounts FOR ALL
    USING (app_is_admin()) WITH CHECK (app_is_admin());

-- Transactions
CREATE POLICY customer_transaction_access ON Transactions FOR SELECT
    USING (EXISTS (SELECT 1 FROM Accounts a
                   WHERE a.account_id = Transactions.account_id
                     AND a.user_id = app_uid()));
CREATE POLICY admin_transaction_access ON Transactions FOR SELECT
    USING (app_is_admin());

-- Transfers: visible to the sender or the receiver
CREATE POLICY customer_transfer_access ON Transfers FOR SELECT
    USING (EXISTS (SELECT 1 FROM Accounts a
                   WHERE a.account_id IN (Transfers.from_account_id, Transfers.to_account_id)
                     AND a.user_id = app_uid()));
CREATE POLICY admin_transfer_access ON Transfers FOR SELECT
    USING (app_is_admin());

-- Chat history
CREATE POLICY customer_chat_access ON Chat_Logs FOR ALL
    USING (user_id = app_uid()) WITH CHECK (user_id = app_uid());
CREATE POLICY admin_chat_access ON Chat_Logs FOR SELECT
    USING (app_is_admin());

-- Answer sources follow the visibility of their chat log
CREATE POLICY chat_chunks_access ON Chat_Retrieved_Chunks FOR ALL
    USING (EXISTS (SELECT 1 FROM Chat_Logs c WHERE c.log_id = Chat_Retrieved_Chunks.log_id))
    WITH CHECK (EXISTS (SELECT 1 FROM Chat_Logs c WHERE c.log_id = Chat_Retrieved_Chunks.log_id));
CREATE POLICY chat_txns_access ON Chat_Retrieved_Transactions FOR ALL
    USING (EXISTS (SELECT 1 FROM Chat_Logs c WHERE c.log_id = Chat_Retrieved_Transactions.log_id))
    WITH CHECK (EXISTS (SELECT 1 FROM Chat_Logs c WHERE c.log_id = Chat_Retrieved_Transactions.log_id)
                AND EXISTS (SELECT 1 FROM Transactions t WHERE t.txn_id = Chat_Retrieved_Transactions.txn_id));

-- Help articles: everyone reads, only admins write
CREATE POLICY docs_read ON Doc_Chunks FOR SELECT USING (true);
CREATE POLICY docs_admin_insert ON Doc_Chunks FOR INSERT WITH CHECK (app_is_admin());
CREATE POLICY docs_admin_update ON Doc_Chunks FOR UPDATE
    USING (app_is_admin()) WITH CHECK (app_is_admin());

RESET ROLE;
