"""Sentence embeddings with all-MiniLM-L6-v2 (free, runs locally, 384 dimensions).

The same model must embed both the stored transactions and the search queries:
vectors from different models are not comparable. Vectors are L2-normalised, so
cosine similarity = 1 - cosine distance (pgvector's <=> operator).
"""
from functools import lru_cache

import numpy as np

from .. import config

_model = None


def model():
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer  # heavy import, load once
        _model = SentenceTransformer(f"sentence-transformers/{config.EMBED_MODEL}")
    return _model


def embed(texts, batch_size: int = 256, progress: bool = False) -> np.ndarray:
    return model().encode(list(texts), batch_size=batch_size, normalize_embeddings=True,
                          convert_to_numpy=True, show_progress_bar=progress)


@lru_cache(maxsize=4096)
def embed_one(text: str) -> tuple:
    return tuple(float(x) for x in embed([text])[0])


def to_pg(vec) -> str:
    """Python vector -> pgvector text literal, passed as a parameter and cast with ::vector."""
    return "[" + ",".join(f"{float(x):.7f}" for x in vec) + "]"


def txn_text(description: str | None, merchant: str | None) -> str:
    """The searchable text for a transaction: description plus merchant name.
    The merchant *category* is deliberately left out, for both keyword and semantic search,
    so the comparison measures what each method infers from the words themselves."""
    description = (description or "").strip()
    if merchant and merchant.lower() not in description.lower():
        return f"{description} - {merchant}" if description else merchant
    return description


def cosine(a, b) -> float:
    return float(np.dot(np.asarray(a), np.asarray(b)))
