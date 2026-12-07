-- Sanity + security checks. Run after load as superuser:  psql -f db/checks.sql
-- Every line of output should say PASS.
\set ON_ERROR_STOP on
\pset footer off

\echo '--- data integrity ---'
-- 1. Each balance equals the account's transaction history.
SELECT CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END || ' balances match history (' || COUNT(*) || ' mismatches)'
FROM (
  SELECT a.account_id, a.balance,
         COALESCE(SUM(CASE WHEN t.txn_type IN ('deposit','transfer_in') THEN t.amount ELSE -t.amount END), 0) AS calc
  FROM Accounts a LEFT JOIN Transactions t ON t.account_id = a.account_id
  GROUP BY a.account_id, a.balance
  HAVING a.balance <> COALESCE(SUM(CASE WHEN t.txn_type IN ('deposit','transfer_in') THEN t.amount ELSE -t.amount END), 0)
) x;

-- 2. Every transfer has exactly one out and one in row, same amount.
SELECT CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END || ' transfers have one out + one in leg'
FROM (
  SELECT tr.transfer_id
  FROM Transfers tr JOIN Transactions t ON t.transfer_id = tr.transfer_id
  GROUP BY tr.transfer_id, tr.amount
  HAVING COUNT(*) <> 2
      OR COUNT(*) FILTER (WHERE t.txn_type = 'transfer_out' AND t.account_id = tr.from_account_id) <> 1
      OR COUNT(*) FILTER (WHERE t.txn_type = 'transfer_in'  AND t.account_id = tr.to_account_id)   <> 1
      OR MAX(t.amount) <> tr.amount OR MIN(t.amount) <> tr.amount
) x;

-- 3. Payments always have a merchant; nothing else does.
SELECT CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END || ' merchant set iff payment'
FROM Transactions WHERE (txn_type = 'payment') <> (merchant_id IS NOT NULL);

-- 4. Edge cases exist.
SELECT CASE WHEN COUNT(*) FILTER (WHERE balance = 0) >= 12
             AND COUNT(*) FILTER (WHERE status = 'frozen') = 10
             AND COUNT(*) FILTER (WHERE status = 'closed') = 5
            THEN 'PASS' ELSE 'FAIL' END || ' edge-case accounts (zero / frozen / closed)'
FROM Accounts;
SELECT CASE WHEN MAX(n) > 2000 THEN 'PASS' ELSE 'FAIL' END || ' heavy account has ' || MAX(n) || ' txns'
FROM (SELECT COUNT(*) n FROM Transactions GROUP BY account_id) x;

\echo '--- row-level security (as app_user) ---'
SET ROLE app_user;

BEGIN;
SET LOCAL app.user_id = '1'; SET LOCAL app.user_role = 'customer';
SELECT CASE WHEN COUNT(*) = 2 AND bool_and(user_id = 1) THEN 'PASS' ELSE 'FAIL' END
       || ' customer 1 sees only own accounts (' || COUNT(*) || ')' FROM Accounts;
SELECT CASE WHEN COUNT(*) > 0 AND COUNT(*) = COUNT(*) FILTER (WHERE account_id IN (1, 2))
            THEN 'PASS' ELSE 'FAIL' END || ' customer 1 sees only own transactions (' || COUNT(*) || ')'
FROM Transactions;
SELECT CASE WHEN bool_and(from_account_id IN (1,2) OR to_account_id IN (1,2)) THEN 'PASS' ELSE 'FAIL' END
       || ' customer 1 sees only own transfers' FROM Transfers;
SELECT CASE WHEN bool_and(user_id = 1) IS NOT FALSE THEN 'PASS' ELSE 'FAIL' END
       || ' customer 1 sees only own chat logs' FROM Chat_Logs;
SELECT CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END || ' customer cannot see account 3'
FROM Accounts WHERE account_id = 3;
COMMIT;

BEGIN;
SELECT CASE WHEN COUNT(*) = 0 THEN 'PASS' ELSE 'FAIL' END || ' no session -> sees nothing' FROM Accounts;
COMMIT;

BEGIN;
SET LOCAL app.user_id = '2001'; SET LOCAL app.user_role = 'admin';
SELECT CASE WHEN COUNT(*) = 3010 THEN 'PASS' ELSE 'FAIL' END || ' admin sees all accounts' FROM Accounts;
COMMIT;

-- Direct balance update must be impossible for app_user.
DO $$ BEGIN
  PERFORM set_config('app.user_id', '1', true);
  UPDATE Accounts SET balance = 1000000 WHERE account_id = 1;
  RAISE NOTICE 'FAIL direct balance update was allowed';
EXCEPTION WHEN insufficient_privilege THEN RAISE NOTICE 'PASS direct balance update rejected';
END $$;

-- A customer cannot register an admin (role column not insertable).
DO $$ BEGIN
  INSERT INTO Users (name, email, password_hash, role) VALUES ('x', 'x@x', 'x', 'admin');
  RAISE NOTICE 'FAIL app_user created an admin';
EXCEPTION WHEN insufficient_privilege THEN RAISE NOTICE 'PASS cannot self-register as admin';
END $$;

\echo '--- transfer_money ---'
-- Successful transfer moves money atomically and is idempotent.
BEGIN;
SET LOCAL app.user_id = '1'; SET LOCAL app.user_role = 'customer';
CREATE TEMP TABLE before ON COMMIT DROP AS SELECT balance FROM Accounts WHERE account_id = 1;
SELECT transfer_money(1, 2, 1.00, '00000000-0000-4000-8000-000000000001', 'checks.sql test') AS t1 \gset
SELECT transfer_money(1, 2, 1.00, '00000000-0000-4000-8000-000000000001', 'checks.sql test') AS t2 \gset
SELECT CASE WHEN :t1 = :t2 THEN 'PASS' ELSE 'FAIL' END || ' same idempotency key returns same transfer';
SELECT CASE WHEN a.balance = b.balance - 1.00 THEN 'PASS' ELSE 'FAIL' END || ' debited exactly once'
FROM Accounts a, before b WHERE a.account_id = 1;
ROLLBACK;

DO $$ DECLARE other BIGINT; BEGIN
  PERFORM set_config('app.user_id', '1', true);
  BEGIN
    PERFORM transfer_money(1, 2, 99999999, gen_random_uuid());
    RAISE NOTICE 'FAIL overdraft allowed';
  EXCEPTION WHEN raise_exception THEN RAISE NOTICE 'PASS insufficient funds rejected (%)', SQLERRM; END;
  BEGIN
    PERFORM transfer_money(3, 1, 1, gen_random_uuid());
    RAISE NOTICE 'FAIL stole from another customer';
  EXCEPTION WHEN raise_exception THEN RAISE NOTICE 'PASS cannot send from another customer''s account (%)', SQLERRM; END;
  BEGIN
    PERFORM transfer_money(1, 2, -5, gen_random_uuid());
    RAISE NOTICE 'FAIL negative amount allowed';
  EXCEPTION WHEN raise_exception THEN RAISE NOTICE 'PASS negative amount rejected (%)', SQLERRM; END;
  PERFORM set_config('app.user_role', 'admin', true);      -- just to look up a frozen account id
  SELECT account_id INTO other FROM Accounts WHERE status = 'frozen' LIMIT 1;
  PERFORM set_config('app.user_role', 'customer', true);
  BEGIN
    PERFORM transfer_money(1, other, 1, gen_random_uuid());
    RAISE NOTICE 'FAIL sent to frozen account';
  EXCEPTION WHEN raise_exception THEN RAISE NOTICE 'PASS frozen account rejected (%)', SQLERRM; END;
END $$;

RESET ROLE;
