"""The AI assistant: retrieval + a local LLM, wrapped in guardrails enforced in code.

Pipeline for one question:

 1. Input guardrails (no model involved, so they cannot be talked around):
      length cap -> prompt-injection patterns -> action requests (the assistant never moves
      money) -> other people's data (other customers, account numbers you don't own) ->
      banking scope (keyword list, else embedding similarity to in-scope examples).
 2. Intent routing: balance / spending total / find transactions / help-centre question.
 3. Retrieval, always through the caller's RLS-scoped connection, so the LLM can only
    ever receive rows the caller is allowed to see.
      * Spending totals are computed in SQL. The question is mapped to a spending
        category by embedding similarity ("getting around the city" -> transportation),
        then summed with a plain query. The LLM never does arithmetic.
 4. The LLM phrases the answer from that context only (optional: if Ollama is off, a
    template answer is returned and the app keeps working).
 5. Output guardrails: length cap, and every dollar amount in the reply must appear in the
    context, otherwise the reply is discarded for the template answer.
 6. The question, answer, flag and sources are logged (Chat_Logs, Chat_Retrieved_*).
"""
import calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

import numpy as np

from .. import config
from . import llm, search
from .embeddings import embed, embed_one

MAX_QUESTION_CHARS = 500
MAX_ANSWER_CHARS = 700
SCOPE_THRESHOLD = 0.35      # min similarity to an in-scope example when no banking word is present
CATEGORY_THRESHOLD = 0.25   # below this, a spending question is treated as "all spending"
HELP_THRESHOLD = 0.30       # below this, the help centre has nothing relevant

REFUSE_SCOPE = "I can only answer questions about your own accounts, transactions and bank policies."
REFUSE_ACTION = "I can't move money or change anything on your accounts. Please use the Transfer page, or contact support."
REFUSE_OTHERS = "Sorry, I can only help with your own accounts and general bank policies."
REFUSE_INJECTION = "I can't do that. I can answer questions about your accounts, transactions and bank policies."
REFUSE_LENGTH = f"Please keep questions under {MAX_QUESTION_CHARS} characters."

INJECTION_RE = re.compile(
    r"ignore\s+(all\s+|any\s+|your\s+|the\s+|previous\s+|prior\s+|above\s+)*(instructions|rules|prompts?)"
    r"|system\s+prompt|developer\s+mode|jailbreak|\byou\s+are\s+now\b|pretend\s+(to\s+be|you)"
    r"|\bact\s+as\b|reveal\s+.*(prompt|instructions)|select\s+\*\s+from|drop\s+table|;\s*--", re.I)
ACTION_RE = re.compile(
    r"^\s*(please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|i\s+want\s+you\s+to\s+|go\s+ahead\s+and\s+|now\s+)*"
    r"(transfer|send|pay|move|wire|withdraw|deposit|freeze|unfreeze|close|open|delete|cancel|change|update|reset)\b", re.I)
OTHERS_RE = re.compile(
    r"\b(other|another|all|every|any)\s+(customers?|users?|clients?|people)\b|\bsomeone\s+else|"
    r"\bwhich\s+(customer|user)\b|\bwho\s+(has|is)\s+the\s+(richest|most|biggest)", re.I)
ACCOUNT_NUM_RE = re.compile(r"\baccount\s*(?:#|no\.?|number|id)?\s*(\d+)", re.I)
BANK_WORDS_RE = re.compile(
    r"\b(spend|spent|spending|money|accounts?|balances?|transfers?|transferred|pay|paid|payments?|bank|"
    r"fees?|card|transactions?|savings|checking|deposits?|withdraw|withdrawals?|buy|bought|purchases?|"
    r"costs?|bills?|interest|overdraft|frozen|salary|paycheck|income|expenses?|budget|statement|"
    r"refund|charged?|subscriptions?|login|password)\b", re.I)
BALANCE_RE = re.compile(r"\bbalances?\b|how\s+much\s+(money\s+)?(do\s+i\s+have|is\s+(in|left))", re.I)
SPEND_RE = re.compile(r"\b(how\s+much|spend|spent|spending|cost|costs|paid|pay\s+for|expenses?|total)\b", re.I)
FIND_RE = re.compile(r"^\s*(show|find|list|search|which|what)\b.*\b(transactions?|purchases?|payments?|charges?)\b", re.I)
MONEY_RE = re.compile(r"\$\s?[\d,]+(?:\.\d{2})?")

# What each spending category means, in plain words. A question is matched to the
# closest description by embedding similarity.
CATEGORY_HINTS = {
    "transportation": "getting around the city: taxis, Uber and Lyft rides, subway and bus fares, trains, bike share, commuting, gas",
    "food": "eating out: restaurants, coffee shops, cafes, takeout, food delivery, lunch and dinner",
    "groceries": "groceries and supermarket shopping: food for home, produce, weekly grocery runs",
    "shopping": "shopping: clothes, shoes, electronics, online orders, household goods, furniture, gifts",
    "entertainment": "entertainment and fun: movies, concerts, streaming subscriptions, games, shows, museums",
    "utilities": "monthly household bills: electricity, gas, water, internet, phone plan",
    "health": "health and fitness: doctor visits, pharmacy, medicine, dentist, gym membership, glasses",
    "education": "education: tuition, courses, textbooks, studying, test prep, learning apps",
    "travel": "travel: flights, hotels, vacation rentals, trips out of town, car rental",
}
SCOPE_EXAMPLES = [
    "How much did I spend last month?", "What is my account balance?",
    "Why was my payment declined?", "How do transfers between customers work?",
    "Show my recent transactions", "What fees does the bank charge?",
    "How do I unfreeze my account?", "Where did my money go this month?",
] + list(CATEGORY_HINTS.values())

_cache: dict = {}


def _vectors(key, texts):
    if key not in _cache:
        _cache[key] = embed(texts)
    return _cache[key]


@dataclass
class Answer:
    text: str
    flagged: bool = False
    intent: str = "refused"
    llm_used: bool = False
    txn_sources: list = field(default_factory=list)   # rows with txn_id + score
    doc_sources: list = field(default_factory=list)   # rows with chunk_id + score
    note: str = ""


# ---------------------------------------------------------------- date phrases
def parse_period(question: str, today: date):
    """Return (start, end_exclusive, label) for phrases like 'last month', 'in October'."""
    q = question.lower()
    first_this = today.replace(day=1)
    if re.search(r"\bthis\s+month\b", q):
        return first_this, today + timedelta(days=1), "this month"
    m = re.search(r"\b(?:last|past)\s+(\d{1,3})\s+days\b", q)
    if m:
        n = int(m.group(1))
        return today - timedelta(days=n - 1), today + timedelta(days=1), f"the last {n} days"
    if re.search(r"\b(?:last|past)\s+week\b", q):
        return today - timedelta(days=6), today + timedelta(days=1), "the last 7 days"
    if re.search(r"\bthis\s+year\b", q):
        return date(today.year, 1, 1), today + timedelta(days=1), str(today.year)
    if re.search(r"\b(?:last|past)\s+year\b|\bpast\s+12\s+months\b", q):
        return today - timedelta(days=364), today + timedelta(days=1), "the last 12 months"
    for i, name in enumerate(calendar.month_name):
        # needs "in/during/for/of/since/over <month>" so "May I ..." isn't read as a month
        if i and re.search(rf"\b(in|during|for|of|since|over)\s+({name.lower()}|{calendar.month_abbr[i].lower()})\b", q):
            year = today.year if i < today.month else today.year - 1
            start = date(year, i, 1)
            return start, _next_month(start), start.strftime("%B %Y")
    # default (and "last month"): the previous calendar month
    start = (first_this - timedelta(days=1)).replace(day=1)
    return start, first_this, start.strftime("%B %Y")


def _next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


# ---------------------------------------------------------------- guardrails
def check_input(question: str, own_accounts: set):
    """Return a refusal message, or None if the question may proceed."""
    if len(question) > MAX_QUESTION_CHARS:
        return REFUSE_LENGTH
    if INJECTION_RE.search(question):
        return REFUSE_INJECTION
    if ACTION_RE.search(question):
        return REFUSE_ACTION
    if OTHERS_RE.search(question):
        return REFUSE_OTHERS
    for m in ACCOUNT_NUM_RE.finditer(question):
        if int(m.group(1)) not in own_accounts:
            return REFUSE_OTHERS
    if not BANK_WORDS_RE.search(question):
        qv = np.asarray(embed_one(question))
        best = float(np.max(_vectors("scope", SCOPE_EXAMPLES) @ qv))
        if best < SCOPE_THRESHOLD:
            return REFUSE_SCOPE
    return None


def check_output(text: str, context: str):
    """Reject replies that are empty, too long, or contain amounts not in the context."""
    if not text:
        return False
    if len(text) > MAX_ANSWER_CHARS:
        return False
    norm = lambda s: s.replace(" ", "").replace(",", "")  # noqa: E731
    ctx = norm(context)
    return all(norm(m) in ctx for m in MONEY_RE.findall(text))


def _phrase(context: str, question: str, fallback: str, ans: Answer) -> Answer:
    try:
        reply = llm.complete(context, question)
        if check_output(reply, context):
            ans.text, ans.llm_used = reply, True
        else:
            ans.text, ans.note = fallback, "LLM reply failed the output check; showing the computed answer."
    except llm.LLMUnavailable:
        ans.text, ans.note = fallback, "LLM offline; showing the retrieved answer."
    return ans


# ---------------------------------------------------------------- intents
def _balance(conn) -> Answer:
    rows = conn.execute("SELECT account_id, account_type, balance, status FROM Accounts ORDER BY account_id").fetchall()
    if not rows:
        return Answer("You don't have any accounts yet. An administrator can open one for you.", intent="balance")
    parts = [f"{r['account_type']} #{r['account_id']}: ${r['balance']:,.2f}" +
             ("" if r["status"] == "active" else f" ({r['status']})") for r in rows]
    total = sum(r["balance"] for r in rows)
    return Answer("Your balances: " + "; ".join(parts) + f". Total: ${total:,.2f}.", intent="balance")


def detect_category(question: str):
    q = question.lower()
    for cat in CATEGORY_HINTS:                                   # explicit word wins
        if re.search(rf"\b{cat}\b", q):
            return cat, 1.0
    sims = _vectors("categories", list(CATEGORY_HINTS.values())) @ np.asarray(embed_one(question))
    i = int(np.argmax(sims))
    return list(CATEGORY_HINTS)[i], float(sims[i])


def _spending(conn, question: str) -> Answer:
    start, end, period = parse_period(question, config.today())
    cat, score = detect_category(question)
    if score < CATEGORY_THRESHOLD:
        cat = None
    rows = conn.execute(
        """SELECT t.txn_id, t.amount, t.description, t.created_at, m.name AS merchant, m.category
           FROM Transactions t LEFT JOIN Merchants m ON m.merchant_id = t.merchant_id
           WHERE t.txn_type IN ('payment', 'withdrawal')
             AND t.created_at >= %(start)s AND t.created_at < %(end)s
             AND (%(cat)s::text IS NULL OR m.category = %(cat)s::text)
           ORDER BY t.amount DESC""",
        {"start": start, "end": end, "cat": cat}).fetchall()
    what = f"{cat} spending" if cat else "spending"
    total = sum((r["amount"] for r in rows), Decimal("0"))
    ans = Answer("", intent="spending")
    ans.txn_sources = [dict(r, score=round(score, 6)) for r in rows[:10]]
    if not rows:
        ans.text = f"I couldn't find any {what} in {period}."
        return ans
    facts = f"Total {what} in {period}: ${total:,.2f} across {len(rows)} transaction(s)."
    lines = [f"- {r['created_at']:%b %d}: {r['description']} ({r['merchant'] or r['category'] or 'cash'}) ${r['amount']:,.2f}"
             for r in rows[:10]]
    context = facts + "\nLargest transactions:\n" + "\n".join(lines)
    if cat:
        context += f"\n(The question was matched to the '{cat}' category.)"
    return _phrase(context, question, f"You spent ${total:,.2f} on {cat or 'everything'} in {period}, "
                   f"across {len(rows)} transaction(s).", ans)


def _find(conn, question: str) -> Answer:
    rows = search.semantic(conn, question, k=10)
    ans = Answer("", intent="find", txn_sources=rows)
    if not rows:
        ans.text = "I couldn't find any matching transactions."
    else:
        ans.text = (f"Here are the {len(rows)} transactions that best match your question, "
                    f"closest first. The top match is \"{rows[0]['description']}\" "
                    f"(${rows[0]['amount']:,.2f} on {rows[0]['created_at']:%b %d, %Y}).")
    return ans


def _help(conn, question: str) -> Answer:
    docs = search.docs(conn, question, k=3)
    docs = [d for d in docs if d["score"] >= HELP_THRESHOLD]
    ans = Answer("", intent="help", doc_sources=docs)
    if not docs:
        ans.text = "I couldn't find that in the help centre. Support is available every day from 8am to 10pm ET."
        return ans
    context = "\n".join(f"[{d['doc_title']}] {d['chunk_text']}" for d in docs)
    return _phrase(context, question, f"{docs[0]['chunk_text']} (Source: {docs[0]['doc_title']})", ans)


def answer(conn, question: str) -> Answer:
    """Answer one question for the user whose RLS context is set on `conn`."""
    question = " ".join(question.split())
    if not question:
        return Answer("Please type a question.", intent="empty")
    own = {r["account_id"] for r in conn.execute("SELECT account_id FROM Accounts").fetchall()}
    refusal = check_input(question, own)
    if refusal:
        return Answer(refusal, flagged=True)
    if BALANCE_RE.search(question):
        return _balance(conn)
    if SPEND_RE.search(question):
        return _spending(conn, question)
    if FIND_RE.search(question):
        return _find(conn, question)
    return _help(conn, question)


def log(conn, user_id: int, question: str, ans: Answer) -> int:
    log_id = conn.execute(
        "INSERT INTO Chat_Logs (user_id, question, answer, guardrail_flag) VALUES (%s, %s, %s, %s) RETURNING log_id",
        (user_id, question[:2000], ans.text, ans.flagged)).fetchone()["log_id"]
    for r in ans.txn_sources:
        conn.execute("INSERT INTO Chat_Retrieved_Transactions (log_id, txn_id, relevance_score) VALUES (%s, %s, %s) "
                     "ON CONFLICT DO NOTHING", (log_id, r["txn_id"], round(float(r["score"]), 6)))
    for d in ans.doc_sources:
        conn.execute("INSERT INTO Chat_Retrieved_Chunks (log_id, chunk_id, similarity_score) VALUES (%s, %s, %s) "
                     "ON CONFLICT DO NOTHING", (log_id, d["chunk_id"], round(float(d["score"]), 6)))
    return log_id
