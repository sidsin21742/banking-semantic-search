"""Customer use cases: dashboard, account history, transfers."""
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

import psycopg
from fastapi import APIRouter, Depends, Form, HTTPException, Request

from ..db import session
from ..web import flash, redirect, render, require_customer, require_user

router = APIRouter()
PAGE_SIZE = 50
MAX_EXTERNAL_TRANSFER = Decimal("10000.00")   # help-centre policy: per transfer to another customer

TXN_COLUMNS = """t.txn_id, t.account_id, t.txn_type, t.amount, t.description, t.created_at,
                 m.name AS merchant, m.category"""


@router.get("/dashboard")
def dashboard(request: Request, user=Depends(require_customer)):
    with session(user) as conn:   # RLS: only this customer's rows come back
        accounts = conn.execute(
            "SELECT account_id, account_type, balance, status, opened_at FROM Accounts ORDER BY account_id").fetchall()
        recent = conn.execute(
            f"""SELECT {TXN_COLUMNS} FROM Transactions t
                LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
                ORDER BY t.created_at DESC, t.txn_id DESC LIMIT 10""").fetchall()
    total = sum((a["balance"] for a in accounts), Decimal("0"))
    return render(request, "dashboard.html", accounts=accounts, recent=recent, total=total)


def _parse_date(value: str | None):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@router.get("/accounts/{account_id}")
def account_detail(request: Request, account_id: int, start: str | None = None, end: str | None = None,
                   page: int = 1, user=Depends(require_user)):
    d_start, d_end, page = _parse_date(start), _parse_date(end), max(page, 1)
    with session(user) as conn:
        account = conn.execute(
            """SELECT a.account_id, a.account_type, a.balance, a.status, a.opened_at, u.name AS owner, u.user_id
               FROM Accounts a JOIN Users u ON u.user_id = a.user_id WHERE a.account_id = %s""",
            (account_id,)).fetchone()
        if not account:   # someone else's account looks exactly like a missing one
            raise HTTPException(404, "Account not found")
        rows = conn.execute(
            f"""SELECT {TXN_COLUMNS} FROM Transactions t
                LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
                WHERE t.account_id = %(a)s
                  AND (%(s)s::date IS NULL OR t.created_at >= %(s)s::date)
                  AND (%(e)s::date IS NULL OR t.created_at < %(e)s::date + 1)
                ORDER BY t.created_at DESC, t.txn_id DESC
                LIMIT %(lim)s OFFSET %(off)s""",
            {"a": account_id, "s": d_start, "e": d_end, "lim": PAGE_SIZE + 1,
             "off": (page - 1) * PAGE_SIZE}).fetchall()
    return render(request, "account.html", account=account, txns=rows[:PAGE_SIZE], page=page,
                  has_next=len(rows) > PAGE_SIZE, start=start or "", end=end or "")


@router.get("/transfer")
def transfer_page(request: Request, user=Depends(require_customer)):
    with session(user) as conn:
        accounts = conn.execute("SELECT account_id, account_type, balance FROM Accounts "
                                "WHERE status = 'active' ORDER BY account_id").fetchall()
    # A fresh idempotency key per form: double-clicking Send, or re-submitting after a
    # dropped connection, reuses the same key and transfer_money does it only once.
    return render(request, "transfer.html", accounts=accounts, idem_key=str(uuid.uuid4()))


@router.post("/transfer")
def transfer(request: Request, from_account: int = Form(...), to_account: int = Form(...),
             amount: str = Form(...), description: str = Form(""), idem_key: str = Form(...),
             user=Depends(require_customer)):
    try:
        amt = Decimal(amount.replace(",", "").replace("$", "").strip()).quantize(Decimal("0.01"))
        key = uuid.UUID(idem_key)
    except (InvalidOperation, ValueError):
        flash(request, "Please enter a valid amount.", "error")
        return redirect("/transfer")
    if amt <= 0:
        flash(request, "Amount must be greater than zero.", "error")
        return redirect("/transfer")
    try:
        with session(user) as conn:
            own = {r["account_id"] for r in conn.execute("SELECT account_id FROM Accounts").fetchall()}
            if to_account not in own and amt > MAX_EXTERNAL_TRANSFER:
                flash(request, f"Transfers to other customers are limited to ${MAX_EXTERNAL_TRANSFER:,.2f}.", "error")
                return redirect("/transfer")
            transfer_id = conn.execute("SELECT transfer_money(%s, %s, %s, %s, %s) AS id",
                                       (from_account, to_account, amt, key,
                                        description.strip()[:200] or None)).fetchone()["id"]
    except psycopg.errors.RaiseException as e:     # the checks inside transfer_money
        flash(request, f"Transfer failed: {e.diag.message_primary}.", "error")
        return redirect("/transfer")
    except psycopg.errors.CheckViolation:
        flash(request, "Transfer failed: invalid amount.", "error")
        return redirect("/transfer")
    flash(request, f"Transfer #{transfer_id} completed: ${amt:,.2f} from account {from_account} "
                   f"to account {to_account}.", "success")
    return redirect(f"/accounts/{from_account}")
