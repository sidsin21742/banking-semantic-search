"""Search page (keyword / exact vector / HNSW, or all three side by side) and the assistant."""
from fastapi import APIRouter, Depends, Form, Request

from ..db import session
from ..services import assistant, search as svc
from ..web import render, require_customer, require_user

router = APIRouter()

EXAMPLES = ["getting around the city", "eating out", "Starbucks", "monthly bills",
            "salary", "coffee", "vacation trips", "Uber"]


@router.get("/search")
def search_page(request: Request, q: str = "", mode: str = "compare", k: int = 10,
                user=Depends(require_user)):
    q, k = q.strip()[:200], min(max(k, 1), 50)
    modes = svc.MODES if mode == "compare" else ((mode,) if mode in svc.MODES else ("semantic",))
    results = {}
    if q:
        with session(user) as conn:      # RLS scopes every method to what this user may see
            for m in modes:
                rows, ms = svc.run(conn, q, m, k)
                results[m] = {"rows": rows, "ms": ms}
        if "semantic" in results and "hnsw" in results:   # how much of the exact top-k HNSW found
            exact = {r["txn_id"] for r in results["semantic"]["rows"]}
            got = {r["txn_id"] for r in results["hnsw"]["rows"]}
            results["hnsw"]["overlap"] = len(exact & got) / len(exact) if exact else None
    return render(request, "search.html", q=q, mode=mode, k=k, results=results, examples=EXAMPLES)


@router.get("/chat")
def chat_page(request: Request, user=Depends(require_customer)):
    with session(user) as conn:
        history = conn.execute("SELECT log_id, question, answer, guardrail_flag, created_at FROM Chat_Logs "
                               "ORDER BY created_at DESC LIMIT 15").fetchall()
    return render(request, "chat.html", history=history, result=None, question="")


@router.post("/chat")
def chat(request: Request, question: str = Form(...), user=Depends(require_customer)):
    with session(user) as conn:
        ans = assistant.answer(conn, question)
        assistant.log(conn, user["id"], question, ans)
        history = conn.execute("SELECT log_id, question, answer, guardrail_flag, created_at FROM Chat_Logs "
                               "ORDER BY created_at DESC LIMIT 15").fetchall()
    return render(request, "chat.html", history=history, result=ans, question=question)
