"""Settings, read from environment variables (or a .env file in the project root)."""
import os
from datetime import date
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:  # python-dotenv is optional
    pass

_port = os.getenv("DB_PORT", "5433")

# The web app connects as app_user, so Row-Level Security applies to every query.
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"postgresql://app_user:{os.getenv('APP_DB_PASSWORD', 'app_password_dev')}@localhost:{_port}/bank")
# Offline scripts (embedding job) connect as the superuser, which bypasses RLS.
ADMIN_DATABASE_URL = os.getenv(
    "ADMIN_DATABASE_URL",
    f"postgresql://postgres:{os.getenv('POSTGRES_PASSWORD', 'postgres')}@localhost:{_port}/bank")

SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-secret-change-me")

# Embeddings: free, local, 384-dimensional (matches VECTOR(384) in the schema).
EMBED_MODEL = os.getenv("EMBED_MODEL", "all-MiniLM-L6-v2")

# LLM: a free local model served by Ollama (https://ollama.com).
LLM_ENABLED = os.getenv("LLM_ENABLED", "1") == "1"
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "60"))

# "Today" for the assistant's date phrases ("last month"). The seed data covers
# Dec 2025 - Nov 2026; set APP_TODAY=2026-12-01 to pin demos to that window.
_today = os.getenv("APP_TODAY")


def today() -> date:
    return date.fromisoformat(_today) if _today else date.today()
