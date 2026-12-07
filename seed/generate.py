#!/usr/bin/env python3
"""Deterministic synthetic data for the banking project.

    python seed/generate.py            # writes data/*.csv (~232k transactions)
    python seed/generate.py --scale 0.1  # 10% of the customers, for a quick test

Same seed -> byte-identical CSVs on every machine, so Siddhant and Deekshitha get the
same database. Standard library only (no pip installs needed).

How balances stay consistent: every money event (deposit, payment, withdrawal,
transfer) is generated first, then all events are replayed in time order against
running balances. A debit that would overdraw is shrunk to fit or dropped, so the
final Accounts.balance always equals the sum of that account's transaction history
and never goes below zero (the CHECK constraint would reject it otherwise).
"""
import argparse
import base64
import csv
import hashlib
import os
import random
import sys
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from catalog import (BLOCKED_QUESTIONS, CATEGORY_WEIGHTS, CITIES, EMPLOYERS, FIRST_NAMES,  # noqa: E402
                     HELP_DOCS, HELP_QUESTIONS, LAST_NAMES, LINES, MERCHANTS, PLACES,
                     SPENDING_QUESTIONS)

SEED = 6083
DEMO_PASSWORD = "Password123!"
PBKDF2_ITERATIONS = 600_000
UTC = timezone.utc
START = datetime(2025, 12, 1, tzinfo=UTC)        # 12 months of history
END = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)

N_CUSTOMERS = 2000
N_ADMINS = 5
N_SAVINGS = 1010
N_TRANSFERS = 17_780
N_CHAT_LOGS = 3000
MEAN_PAYMENTS_PER_YEAR = 63
HEAVY_USER_ID = 2                   # edge case: one customer with thousands of transactions
HEAVY_USER_PAYMENTS = 2500
N_FRESH_ACCOUNTS = 12               # edge case: opened recently, zero balance, no history
N_CLOSED_ACCOUNTS = 5
N_FROZEN_ACCOUNTS = 10

P2P_NOTES = ["Rent share to roommate", "Dinner split", "Paying you back for concert tickets",
             "Utilities share", "Birthday gift", "Groceries split", "Uber split from Friday",
             "Thanks for covering lunch", "Trip deposit", "Book money", "Movie night",
             "Electric bill half", "Pizza night", "Gym class share"]
TO_SAVINGS_NOTES = ["Move to savings", "Savings top-up", "Monthly savings transfer", "Emergency fund"]
FROM_SAVINGS_NOTES = ["Transfer from savings", "Moving money to checking", "Cover rent from savings"]


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S+00")


def password_hash(password: str, salt: str) -> str:
    """Django-style pbkdf2_sha256$iterations$salt$hash; verified in the app with hashlib."""
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${base64.b64encode(dk).decode()}"


class Gen:
    def __init__(self, scale: float):
        self.rng = random.Random(SEED)
        self.n_customers = max(20, int(N_CUSTOMERS * scale))
        self.n_savings = int(N_SAVINGS * self.n_customers / N_CUSTOMERS)
        self.n_transfers = int(N_TRANSFERS * self.n_customers / N_CUSTOMERS)
        self.n_chat = int(N_CHAT_LOGS * self.n_customers / N_CUSTOMERS)

    def rand_time(self, a: datetime, b: datetime) -> datetime:
        secs = int((b - a).total_seconds())
        return a + timedelta(seconds=self.rng.randint(0, max(secs, 0)))

    def day_time(self, day: datetime, lo_h=7, hi_h=23) -> datetime:
        return day.replace(hour=self.rng.randint(lo_h, hi_h - 1), minute=self.rng.randint(0, 59),
                           second=self.rng.randint(0, 59))

    # ------------------------------------------------------------------ users
    def users(self):
        rng = self.rng
        # One hash shared by every seeded user (same demo password); computing 2,005
        # separate 600k-iteration hashes would take minutes. App-registered users get
        # their own random salt.
        demo_hash = password_hash(DEMO_PASSWORD, "seedsalt6083")
        rows, used = [], set()
        fixed = {1: ("Priya Sharma", "priya.sharma@mail.example"),
                 2: ("Liam Chen", "liam.chen@mail.example")}
        for uid in range(1, self.n_customers + 1):
            if uid in fixed:
                name, email = fixed[uid]
            else:
                first, last = rng.choice(FIRST_NAMES), rng.choice(LAST_NAMES)
                name = f"{first} {last}"
                base = f"{first}.{last}".lower().replace("'", "")
                email, k = f"{base}@mail.example", 1
                while email in used:
                    k += 1
                    email = f"{base}{k}@mail.example"
            used.add(email)
            created = self.rand_time(datetime(2025, 1, 1, tzinfo=UTC), datetime(2025, 11, 1, tzinfo=UTC))
            rows.append([uid, name, email, demo_hash, "customer", ts(created)])
        admins = [("Maya Rao", "maya.rao@bank.example"), ("Omar Haddad", "omar.haddad@bank.example"),
                  ("Grace Park", "grace.park@bank.example"), ("Ivan Petrov", "ivan.petrov@bank.example"),
                  ("Admin Demo", "admin@bank.example")]
        for i, (name, email) in enumerate(admins[:N_ADMINS]):
            rows.append([self.n_customers + 1 + i, name, email, demo_hash, "admin",
                         ts(datetime(2024, 12, 1, 9, 0, tzinfo=UTC))])
        self.user_rows = rows
        self.user_created = {r[0]: datetime.strptime(r[5], "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=UTC)
                             for r in rows}

    # --------------------------------------------------------------- accounts
    def accounts(self):
        rng = self.rng
        cust_ids = list(range(1, self.n_customers + 1))
        savings_owners = set(rng.sample(cust_ids[2:], self.n_savings - 2)) | {1, 2}
        rows, aid = [], 0
        self.acct_owner, self.acct_type = {}, {}
        self.checking_of, self.savings_of = {}, {}
        for uid in cust_ids:
            for typ in (["checking", "savings"] if uid in savings_owners else ["checking"]):
                aid += 1
                opened = self.rand_time(self.user_created[uid], self.user_created[uid] + timedelta(days=20))
                rows.append([aid, uid, typ, None, "active", ts(opened)])
                self.acct_owner[aid], self.acct_type[aid] = uid, typ
                (self.checking_of if typ == "checking" else self.savings_of)[uid] = aid
        # Edge cases on savings accounts not owned by the demo users.
        spare = [a for a in self.savings_of.values() if self.acct_owner[a] > 2]
        picked = rng.sample(spare, N_FRESH_ACCOUNTS + N_CLOSED_ACCOUNTS)
        self.fresh = set(picked[:N_FRESH_ACCOUNTS])
        self.closed = set(picked[N_FRESH_ACCOUNTS:])
        for r in rows:
            if r[0] in self.fresh:
                r[5] = ts(self.rand_time(datetime(2026, 11, 20, tzinfo=UTC), END))
            if r[0] in self.closed:
                r[4] = "closed"
        checking_pool = [a for a in self.checking_of.values() if self.acct_owner[a] > 2]
        self.frozen = set(rng.sample(checking_pool, N_FROZEN_ACCOUNTS))
        self.account_rows = rows
        self.opened = {r[0]: datetime.strptime(r[5], "%Y-%m-%d %H:%M:%S+00").replace(tzinfo=UTC) for r in rows}

    # -------------------------------------------------------------- merchants
    def merchants(self):
        rows, mid = [], 0
        self.merchant_by_cat = defaultdict(list)    # category -> [(merchant_id, templates, range)]
        self.merchant_cat = {}
        for cat, items in MERCHANTS.items():
            for name, templates, rng_amt in items:
                mid += 1
                rows.append([mid, name, cat])
                self.merchant_by_cat[cat].append((mid, templates, rng_amt))
                self.merchant_cat[mid] = cat
        self.merchant_rows = rows

    def describe(self, template: str) -> str:
        return template.format(place=self.rng.choice(PLACES), line=self.rng.choice(LINES),
                               city=self.rng.choice(CITIES))

    # ------------------------------------------------------- money events
    def events(self):
        """Every event: (time, kind, account, amount, merchant_id, description, extra)."""
        rng, ev = self.rng, []
        usable = lambda a: a not in self.fresh and a not in self.closed  # noqa: E731
        cats, weights = zip(*CATEGORY_WEIGHTS.items())

        for uid, acc in self.checking_of.items():
            start = max(START, self.opened[acc])
            ev.append((self.opened[acc], "deposit", acc, money(rng.uniform(300, 4000)), None, "Opening deposit"))
            # Income: payroll twice a month, or a monthly stipend for ~15% (students).
            if uid == HEAVY_USER_ID or rng.random() < 0.85:
                salary, employer = rng.uniform(1200, 3800), rng.choice(EMPLOYERS)
                if uid == HEAVY_USER_ID:
                    salary = 9500.0          # enough income to fund thousands of payments
                d = START
                while d <= END:
                    for day in (1, 15):
                        t = d.replace(day=day, hour=9, minute=0)
                        if start <= t <= END:
                            ev.append((t, "deposit", acc, money(salary * rng.uniform(0.97, 1.03)), None,
                                       f"Payroll direct deposit - {employer}"))
                    d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
            else:
                d = START
                while d <= END:
                    t = d.replace(day=3, hour=12, minute=0)
                    if t >= start:
                        ev.append((t, "deposit", acc, money(rng.uniform(900, 2200)), None,
                                   rng.choice(["Family support deposit", "Graduate stipend deposit",
                                               "Scholarship disbursement"])))
                    d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
            # Card payments to merchants.
            n_pay = HEAVY_USER_PAYMENTS if uid == HEAVY_USER_ID else \
                max(5, int(rng.lognormvariate(0, 0.55) * MEAN_PAYMENTS_PER_YEAR * 0.86))
            for _ in range(n_pay):
                cat = rng.choices(cats, weights)[0]
                mid, templates, (lo, hi) = rng.choice(self.merchant_by_cat[cat])
                ev.append((self.rand_time(start, END), "payment", acc, money(rng.uniform(lo, hi)), mid,
                           self.describe(rng.choice(templates))))
            # Demo user (Priya): a guaranteed commute + eating-out pattern every month, so
            # "how much did I spend getting around the city last month?" always has an answer.
            if uid == 1:
                d = START
                while d <= END:
                    for cat, n in (("transportation", 8), ("food", 8)):
                        for _ in range(n):
                            mid, templates, (lo, hi) = rng.choice(self.merchant_by_cat[cat])
                            day = d + timedelta(days=rng.randint(0, 27))
                            ev.append((self.day_time(day), "payment", acc, money(rng.uniform(lo, min(hi, 60))),
                                       mid, self.describe(rng.choice(templates))))
                    d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
            # ATM cash.
            for _ in range(rng.randint(2, 10)):
                ev.append((self.rand_time(start, END), "withdrawal", acc, money(rng.randint(1, 10) * 20), None,
                           f"ATM cash withdrawal - {rng.choice(PLACES)}"))

        for uid, acc in self.savings_of.items():
            if not usable(acc):
                continue
            ev.append((self.opened[acc], "deposit", acc, money(rng.uniform(500, 12000)), None, "Opening deposit"))
            d = START
            while d <= END:
                t = d.replace(day=28, hour=23, minute=30)
                if t >= self.opened[acc]:
                    ev.append((t, "interest", acc, None, None, "Monthly interest"))
                d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)

        # Transfers: own checking <-> own savings, and customer-to-customer.
        with_savings = [u for u, a in self.savings_of.items() if usable(a)]
        all_checking = list(self.checking_of.values())
        for _ in range(self.n_transfers):
            r = rng.random()
            if r < 0.40:
                uid = rng.choice(with_savings)
                src, dst, note = self.checking_of[uid], self.savings_of[uid], rng.choice(TO_SAVINGS_NOTES)
                amt = money(rng.uniform(100, 1500))
            elif r < 0.52:
                uid = rng.choice(with_savings)
                src, dst, note = self.savings_of[uid], self.checking_of[uid], rng.choice(FROM_SAVINGS_NOTES)
                amt = money(rng.uniform(100, 1200))
            else:
                src, dst = rng.sample(all_checking, 2)
                note, amt = rng.choice(P2P_NOTES), money(rng.uniform(10, 800))
            t = self.rand_time(max(START, self.opened[src], self.opened[dst]), END)
            ev.append((t, "transfer", src, amt, None, note, dst))
        ev.sort(key=lambda e: (e[0], e[1], e[2]))
        self.raw_events = ev

    # ----------------------------------------------------------- replay
    def replay(self):
        rng = self.rng
        bal = defaultdict(lambda: Decimal("0.00"))
        txns, transfers = [], []
        tid = 0

        def debit_amount(acc, amt):
            if bal[acc] >= amt:
                return amt
            if bal[acc] >= Decimal("5.00"):          # shrink to fit
                return money(float(bal[acc]) * rng.uniform(0.2, 0.6))
            return None                               # drop it

        for e in self.raw_events:
            t, kind, acc, amt, mid, desc = e[:6]
            if kind == "deposit":
                bal[acc] += amt
                txns.append([acc, None, None, "deposit", amt, desc, t])
            elif kind == "interest":
                amt = money(float(bal[acc]) * 0.0035)             # ~4.2% APY, monthly
                if amt > 0:
                    bal[acc] += amt
                    txns.append([acc, None, None, "deposit", amt, desc, t])
            elif kind in ("payment", "withdrawal"):
                amt = debit_amount(acc, amt)
                if amt and amt > 0:
                    bal[acc] -= amt
                    txns.append([acc, mid, None, kind, amt, desc, t])
            elif kind == "transfer":
                dst = e[6]
                amt = debit_amount(acc, amt)
                if amt and amt > 0:
                    tid += 1
                    bal[acc] -= amt
                    bal[dst] += amt
                    key = uuid.UUID(int=rng.getrandbits(128), version=4)
                    transfers.append([tid, acc, dst, amt, "completed", str(key), ts(t)])
                    txns.append([acc, None, tid, "transfer_out", amt, desc, t])
                    txns.append([dst, None, tid, "transfer_in", amt, desc, t])

        for row in self.account_rows:
            row[3] = bal[row[0]]
            if row[0] in self.frozen:
                row[4] = "frozen"
        self.txn_rows = [[i + 1] + r[:-1] + [ts(r[-1])] for i, r in enumerate(txns)]
        self.txn_time = {i + 1: r[-1] for i, r in enumerate(txns)}
        self.transfer_rows = transfers

    # ---------------------------------------------------------- chat history
    def chat(self):
        rng = self.rng
        doc_rows = [[i + 1, title, text] for i, (title, text) in enumerate(HELP_DOCS)]
        chunks_by_title = defaultdict(list)
        for cid, title, _ in doc_rows:
            chunks_by_title[title].append(cid)
        # (user, category, 'YYYY-MM') -> [(txn_id, amount)]
        spend = defaultdict(list)
        for txn_id, acc, mid, _tr, typ, amt, _d, _t in self.txn_rows:
            if typ == "payment":
                t = self.txn_time[txn_id]
                spend[(self.acct_owner[acc], self.merchant_cat[mid], t.strftime("%Y-%m"))].append((txn_id, amt))

        logs, rc, rt = [], [], []
        customers = list(range(1, self.n_customers + 1))
        for log_id in range(1, self.n_chat + 1):
            uid = rng.choice(customers)
            t = self.rand_time(datetime(2026, 9, 1, tzinfo=UTC), END)
            r = rng.random()
            if r < 0.50:
                cat = rng.choice(list(SPENDING_QUESTIONS))
                q = rng.choice(SPENDING_QUESTIONS[cat])
                prev = (t.replace(day=1) - timedelta(days=1))
                label, key = prev.strftime("%B %Y"), (uid, cat, prev.strftime("%Y-%m"))
                rows = spend.get(key, [])
                if rows:
                    total = sum(a for _, a in rows)
                    a = f"You spent ${total:,.2f} on {cat} in {label}, across {len(rows)} transaction(s)."
                    for txn_id, _ in sorted(rows, key=lambda x: -x[1])[:5]:
                        rt.append([log_id, txn_id, f"{rng.uniform(0.55, 0.92):.6f}"])
                else:
                    a = f"I couldn't find any {cat} spending in {label}."
                logs.append([log_id, uid, q, a, "false", ts(t)])
            elif r < 0.88:
                q, titles = rng.choice(HELP_QUESTIONS)
                ids = [rng.choice(chunks_by_title[x]) for x in titles]
                while len(ids) < 2:
                    c = rng.randint(1, len(doc_rows))
                    if c not in ids:
                        ids.append(c)
                scores = sorted((rng.uniform(0.45, 0.9) for _ in ids), reverse=True)
                for c, s in zip(dict.fromkeys(ids), scores):
                    rc.append([log_id, c, f"{s:.6f}"])
                first = doc_rows[ids[0] - 1][2]
                logs.append([log_id, uid, q, f"{first} (Source: {doc_rows[ids[0] - 1][1]})", "false", ts(t)])
            else:
                q, a = rng.choice(BLOCKED_QUESTIONS)
                logs.append([log_id, uid, q, a, "true", ts(t)])
        self.doc_rows, self.chat_rows, self.rc_rows, self.rt_rows = doc_rows, logs, rc, rt

    # ----------------------------------------------------------------- write
    def write(self, out: str):
        os.makedirs(out, exist_ok=True)
        files = {
            "users.csv": (["user_id", "name", "email", "password_hash", "role", "created_at"], self.user_rows),
            "accounts.csv": (["account_id", "user_id", "account_type", "balance", "status", "opened_at"], self.account_rows),
            "merchants.csv": (["merchant_id", "name", "category"], self.merchant_rows),
            "transfers.csv": (["transfer_id", "from_account_id", "to_account_id", "amount", "status",
                               "idempotency_key", "created_at"], self.transfer_rows),
            "transactions.csv": (["txn_id", "account_id", "merchant_id", "transfer_id", "txn_type", "amount",
                                  "description", "created_at"], self.txn_rows),
            "doc_chunks.csv": (["chunk_id", "doc_title", "chunk_text"], self.doc_rows),
            "chat_logs.csv": (["log_id", "user_id", "question", "answer", "guardrail_flag", "created_at"], self.chat_rows),
            "chat_retrieved_chunks.csv": (["log_id", "chunk_id", "similarity_score"], self.rc_rows),
            "chat_retrieved_transactions.csv": (["log_id", "txn_id", "relevance_score"], self.rt_rows),
        }
        for name, (header, rows) in files.items():
            with open(os.path.join(out, name), "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f, lineterminator="\n")
                w.writerow(header)
                w.writerows(rows)
            print(f"  {name:<34} {len(rows):>8,} rows")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data"))
    ap.add_argument("--scale", type=float, default=1.0, help="fraction of the full dataset (default 1.0)")
    args = ap.parse_args()
    g = Gen(args.scale)
    print(f"Generating seed data (seed={SEED}, scale={args.scale}) ...")
    g.users(); g.accounts(); g.merchants(); g.events(); g.replay(); g.chat()
    g.write(os.path.normpath(args.out))
    print(f"Done. Every seeded user's password is {DEMO_PASSWORD!r}.")


if __name__ == "__main__":
    main()
