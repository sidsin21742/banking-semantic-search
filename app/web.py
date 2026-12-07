"""Shared web helpers: templates, flash messages, login/role guards."""
from decimal import Decimal
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _money(value) -> str:
    if value is None:
        return ""
    return f"${Decimal(value):,.2f}"


def _dt(value, fmt="%b %d, %Y %H:%M") -> str:
    return value.strftime(fmt) if value else ""


templates.env.filters["money"] = _money
templates.env.filters["dt"] = _dt


def flash(request: Request, message: str, kind: str = "info"):
    request.session.setdefault("flash", []).append({"message": message, "kind": kind})


def render(request: Request, name: str, status_code: int = 200, **context):
    context.setdefault("user", request.session.get("user"))
    context["flashes"] = request.session.pop("flash", [])
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def require_user(request: Request) -> dict:
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def require_customer(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != "customer":
        raise HTTPException(status_code=403, detail="Customers only")
    return user


def require_admin(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admins only")
    return user
