-- Bulk-load the generated CSVs (run from the project root, as superuser):
--   psql -f db/load.sql
-- Parents before children so every foreign key exists when a row arrives.
-- Embeddings are not loaded here: the embedding pipeline (component 3) fills them.

\set ON_ERROR_STOP on
BEGIN;

\copy Users (user_id, name, email, password_hash, role, created_at) FROM 'data/users.csv' WITH (FORMAT csv, HEADER true)
\copy Accounts (account_id, user_id, account_type, balance, status, opened_at) FROM 'data/accounts.csv' WITH (FORMAT csv, HEADER true)
\copy Merchants (merchant_id, name, category) FROM 'data/merchants.csv' WITH (FORMAT csv, HEADER true)
\copy Transfers (transfer_id, from_account_id, to_account_id, amount, status, idempotency_key, created_at) FROM 'data/transfers.csv' WITH (FORMAT csv, HEADER true)
\copy Transactions (txn_id, account_id, merchant_id, transfer_id, txn_type, amount, description, created_at) FROM 'data/transactions.csv' WITH (FORMAT csv, HEADER true)
\copy Doc_Chunks (chunk_id, doc_title, chunk_text) FROM 'data/doc_chunks.csv' WITH (FORMAT csv, HEADER true)
\copy Chat_Logs (log_id, user_id, question, answer, guardrail_flag, created_at) FROM 'data/chat_logs.csv' WITH (FORMAT csv, HEADER true)
\copy Chat_Retrieved_Chunks (log_id, chunk_id, similarity_score) FROM 'data/chat_retrieved_chunks.csv' WITH (FORMAT csv, HEADER true)
\copy Chat_Retrieved_Transactions (log_id, txn_id, relevance_score) FROM 'data/chat_retrieved_transactions.csv' WITH (FORMAT csv, HEADER true)

-- Move every identity sequence past the loaded IDs so new app rows don't collide.
SELECT setval(pg_get_serial_sequence('users', 'user_id'),         (SELECT MAX(user_id) FROM Users));
SELECT setval(pg_get_serial_sequence('accounts', 'account_id'),   (SELECT MAX(account_id) FROM Accounts));
SELECT setval(pg_get_serial_sequence('merchants', 'merchant_id'), (SELECT MAX(merchant_id) FROM Merchants));
SELECT setval(pg_get_serial_sequence('transfers', 'transfer_id'), (SELECT MAX(transfer_id) FROM Transfers));
SELECT setval(pg_get_serial_sequence('transactions', 'txn_id'),   (SELECT MAX(txn_id) FROM Transactions));
SELECT setval(pg_get_serial_sequence('doc_chunks', 'chunk_id'),   (SELECT MAX(chunk_id) FROM Doc_Chunks));
SELECT setval(pg_get_serial_sequence('chat_logs', 'log_id'),      (SELECT MAX(log_id) FROM Chat_Logs));

COMMIT;
ANALYZE;

SELECT 'users' AS table_name, COUNT(*) AS row_count FROM Users
UNION ALL SELECT 'accounts', COUNT(*) FROM Accounts
UNION ALL SELECT 'merchants', COUNT(*) FROM Merchants
UNION ALL SELECT 'transfers', COUNT(*) FROM Transfers
UNION ALL SELECT 'transactions', COUNT(*) FROM Transactions
UNION ALL SELECT 'doc_chunks', COUNT(*) FROM Doc_Chunks
UNION ALL SELECT 'chat_logs', COUNT(*) FROM Chat_Logs
UNION ALL SELECT 'chat_retrieved_chunks', COUNT(*) FROM Chat_Retrieved_Chunks
UNION ALL SELECT 'chat_retrieved_transactions', COUNT(*) FROM Chat_Retrieved_Transactions;
