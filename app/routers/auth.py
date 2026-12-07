"""Login, registration, logout."""
import re

import psycopg
from fastapi import APIRouter, Form, Request

from ..db import session
from ..security import hash_password, verify_password
from ..web import flash, redirect, render

router = APIRouter()
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@router.get("/")
def home(request: Request):
    user = request.session.get("user")
    if not user:
        return redirect("/login")
    return redirect("/admin" if user["role"] == "admin" else "/dashboard")


@router.get("/login")
def login_page(request: Request):
    return render(request, "login.html")


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...)):
    with session() as conn:   # anonymous: Users has no RLS, it is the login lookup
        row = conn.execute("SELECT user_id, name, role, password_hash FROM Users WHERE email = %s",
                           (email.strip().lower(),)).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        flash(request, "Wrong email or password.", "error")       # same message either way
        return render(request, "login.html", status_code=401, email=email)
    request.session.clear()
    request.session["user"] = {"id": row["user_id"], "name": row["name"], "role": row["role"]}
    return redirect("/")


@router.get("/register")
def register_page(request: Request):
    return render(request, "register.html")


@router.post("/register")
def register(request: Request, name: str = Form(...), email: str = Form(...), password: str = Form(...)):
    name, email = name.strip(), email.strip().lower()
    error = None
    if not (1 <= len(name) <= 100):
        error = "Please enter your name (up to 100 characters)."
    elif not EMAIL_RE.match(email) or len(email) > 255:
        error = "Please enter a valid email address."
    elif len(password) < 8:
        error = "Password must be at least 8 characters."
    if error:
        flash(request, error, "error")
        return render(request, "register.html", status_code=400, name=name, email=email)
    try:
        with session() as conn:
            # app_user may only insert these three columns; role defaults to 'customer'.
            uid = conn.execute("INSERT INTO Users (name, email, password_hash) VALUES (%s, %s, %s) RETURNING user_id",
                               (name, email, hash_password(password))).fetchone()["user_id"]
    except psycopg.errors.UniqueViolation:
        flash(request, "An account with that email already exists.", "error")
        return render(request, "register.html", status_code=409, name=name, email=email)
    request.session.clear()
    request.session["user"] = {"id": uid, "name": name, "role": "customer"}
    flash(request, "Welcome! An administrator can open your first bank account.", "success")
    return redirect("/dashboard")


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return redirect("/login")
