"""FastAPI entry point:  uvicorn app.main:app --reload"""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException  # also catches 404s for unknown URLs
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import config, db
from .routers import admin, auth, customer, search
from .web import render


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="Banking System with Semantic Search", lifespan=lifespan)
# Signed (not encrypted) cookie holding {id, name, role}; it can't be forged without SECRET_KEY.
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax",
                   max_age=8 * 3600, session_cookie="bank_session")
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

app.include_router(auth.router)
app.include_router(customer.router)
app.include_router(search.router)
app.include_router(admin.router)


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code in (301, 302, 303, 307) and exc.headers:     # login redirects
        from fastapi.responses import RedirectResponse
        return RedirectResponse(exc.headers["Location"], status_code=303)
    return render(request, "error.html", status_code=exc.status_code,
                  code=exc.status_code, detail=exc.detail)


@app.get("/health")
def health():
    with db.session() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}
