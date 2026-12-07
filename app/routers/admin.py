"""Admin use cases: reports, customers, accounts (open / freeze / close), help articles, chat review."""
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request

from .. import config
from ..db import session
from ..services.embeddings import embed_one, to_pg
from ..web import flash, redirect, render, require_admin

router = APIRouter(prefix="/admin")
PAGE_SIZE = 50


@router.get("")
def reports(request: Request, user=Depends(require_admin)):
    first_this = config.today().replace(day=1)
    last_start = (first_this - timedelta(days=1)).replace(day=1)
    with session(user) as conn:
        totals = conn.execute(
            """SELECT (SELECT COUNT(*) FROM Users WHERE role = 'customer') AS customers,
                      (SELECT COUNT(*) FROM Accounts) AS accounts,
                      (SELECT COALESCE(SUM(balance), 0) FROM Accounts) AS deposits_held,
                      (SELECT COUNT(*) FROM Accounts WHERE status = 'frozen') AS frozen,
                      COUNT(*) AS txns, COALESCE(SUM(amount), 0) AS volume, COALESCE(AVG(amount), 0) AS avg_amount
               FROM Transactions""").fetchone()
        by_category = conn.execute(
            """SELECT m.category, COUNT(*) AS n, SUM(t.amount) AS total
               FROM Transactions t JOIN Merchants m ON m.merchant_id = t.merchant_id
               WHERE t.created_at >= %s AND t.created_at < %s
               GROUP BY m.category ORDER BY total DESC""", (last_start, first_this)).fetchall()
        chat = conn.execute(
            """SELECT COUNT(*) AS questions, COUNT(DISTINCT user_id) AS users,
                      COUNT(*) FILTER (WHERE guardrail_flag) AS flagged FROM Chat_Logs""").fetchone()
        transfers = conn.execute(
            """SELECT transfer_id, from_account_id, to_account_id, amount, status, created_at
               FROM Transfers ORDER BY created_at DESC, transfer_id DESC LIMIT 10""").fetchall()
    return render(request, "admin_reports.html", totals=totals, by_category=by_category, chat=chat,
                  transfers=transfers, month=last_start.strftime("%B %Y"))


@router.get("/customers")
def customers(request: Request, q: str = "", page: int = 1, user=Depends(require_admin)):
    page = max(page, 1)
    with session(user) as conn:
        rows = conn.execute(
            """SELECT u.user_id, u.name, u.email, u.created_at,
                      COUNT(a.account_id) AS n_accounts, COALESCE(SUM(a.balance), 0) AS total_balance
               FROM Users u LEFT JOIN Accounts a ON a.user_id = u.user_id
               WHERE u.role = 'customer'
                 AND (%(q)s = '' OR u.name ILIKE %(like)s OR u.email ILIKE %(like)s
                      OR u.user_id::text = %(q)s)
               GROUP BY u.user_id ORDER BY u.user_id
               LIMIT %(lim)s OFFSET %(off)s""",
            {"q": q.strip(), "like": f"%{q.strip()}%", "lim": PAGE_SIZE + 1,
             "off": (page - 1) * PAGE_SIZE}).fetchall()
    return render(request, "admin_customers.html", rows=rows[:PAGE_SIZE], q=q, page=page,
                  has_next=len(rows) > PAGE_SIZE)


@router.get("/customers/{user_id}")
def customer_detail(request: Request, user_id: int, user=Depends(require_admin)):
    with session(user) as conn:
        cust = conn.execute("SELECT user_id, name, email, role, created_at FROM Users WHERE user_id = %s",
                            (user_id,)).fetchone()
        if not cust or cust["role"] != "customer":
            raise HTTPException(404, "Customer not found")
        accounts = conn.execute(
            """SELECT a.account_id, a.account_type, a.balance, a.status, a.opened_at,
                      (SELECT COUNT(*) FROM Transactions t WHERE t.account_id = a.account_id) AS n_txns
               FROM Accounts a WHERE a.user_id = %s ORDER BY a.account_id""", (user_id,)).fetchall()
    return render(request, "admin_customer.html", cust=cust, accounts=accounts)


@router.post("/customers/{user_id}/accounts")
def open_account(request: Request, user_id: int, account_type: str = Form(...), user=Depends(require_admin)):
    if account_type not in ("checking", "savings"):
        raise HTTPException(400, "Invalid account type")
    with session(user) as conn:
        cust = conn.execute("SELECT role FROM Users WHERE user_id = %s", (user_id,)).fetchone()
        if not cust or cust["role"] != "customer":
            raise HTTPException(404, "Customer not found")
        aid = conn.execute("INSERT INTO Accounts (user_id, account_type) VALUES (%s, %s) RETURNING account_id",
                           (user_id, account_type)).fetchone()["account_id"]
    flash(request, f"Opened {account_type} account #{aid} with a $0.00 balance.", "success")
    return redirect(f"/admin/customers/{user_id}")


@router.post("/accounts/{account_id}/status")
def set_status(request: Request, account_id: int, status: str = Form(...), user=Depends(require_admin)):
    if status not in ("active", "frozen", "closed"):
        raise HTTPException(400, "Invalid status")
    with session(user) as conn:
        acct = conn.execute("SELECT user_id, balance, status FROM Accounts WHERE account_id = %s FOR UPDATE",
                            (account_id,)).fetchone()
        if not acct:
            raise HTTPException(404, "Account not found")
        if status == "closed" and acct["balance"] != 0:
            flash(request, "Move the remaining balance out before closing the account.", "error")
        elif acct["status"] == "closed":
            flash(request, "Closed accounts cannot be reopened.", "error")
        else:
            conn.execute("UPDATE Accounts SET status = %s WHERE account_id = %s", (status, account_id))
            flash(request, f"Account #{account_id} is now {status}.", "success")
    return redirect(f"/admin/customers/{acct['user_id']}")


@router.get("/docs")
def docs(request: Request, user=Depends(require_admin)):
    with session(user) as conn:
        rows = conn.execute("SELECT chunk_id, doc_title, chunk_text, embedding IS NOT NULL AS embedded "
                            "FROM Doc_Chunks ORDER BY doc_title, chunk_id").fetchall()
    return render(request, "admin_docs.html", rows=rows)


@router.post("/docs")
def save_doc(request: Request, doc_title: str = Form(...), chunk_text: str = Form(...),
             chunk_id: str = Form(""), user=Depends(require_admin)):
    chunk_id = int(chunk_id) if chunk_id.strip().isdigit() else None
    title, text = doc_title.strip()[:255], chunk_text.strip()
    if not title or not text:
        flash(request, "Title and text are required.", "error")
        return redirect("/admin/docs")
    vec = to_pg(embed_one(f"{title}. {text}"))     # re-embed so semantic help search sees the edit
    with session(user) as conn:
        if chunk_id:
            conn.execute("UPDATE Doc_Chunks SET doc_title = %s, chunk_text = %s, embedding = %s::vector "
                         "WHERE chunk_id = %s", (title, text, vec, chunk_id))
            flash(request, f"Updated help passage #{chunk_id}.", "success")
        else:
            cid = conn.execute("INSERT INTO Doc_Chunks (doc_title, chunk_text, embedding) VALUES (%s, %s, %s::vector) "
                               "RETURNING chunk_id", (title, text, vec)).fetchone()["chunk_id"]
            flash(request, f"Added help passage #{cid}.", "success")
    return redirect("/admin/docs")


@router.get("/chats")
def chats(request: Request, flagged: int = 0, user=Depends(require_admin)):
    with session(user) as conn:
        rows = conn.execute(
            """SELECT c.log_id, c.user_id, u.name, c.question, c.answer, c.guardrail_flag, c.created_at
               FROM Chat_Logs c JOIN Users u ON u.user_id = c.user_id
               WHERE NOT %s OR c.guardrail_flag
               ORDER BY c.created_at DESC LIMIT 100""", (bool(flagged),)).fetchall()
    return render(request, "admin_chats.html", rows=rows, flagged=flagged)
