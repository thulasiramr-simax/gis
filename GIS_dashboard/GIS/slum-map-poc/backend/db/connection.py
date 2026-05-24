"""Neon Postgres connection helpers.

Reads NEON_DATABASE_URL from env (loaded by main.py via dotenv). Falls back to
DATABASE_URL for compatibility with generic Postgres setups.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import psycopg


def get_database_url() -> str | None:
    url = os.getenv("NEON_DATABASE_URL", "").strip() or os.getenv("DATABASE_URL", "").strip()
    if not url or url.startswith("your_"):
        return None
    return url


def is_configured() -> bool:
    return get_database_url() is not None


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    """Yield a Neon connection. autocommit=False so callers control transactions."""
    url = get_database_url()
    if not url:
        raise RuntimeError(
            "NEON_DATABASE_URL is not configured. Add it to backend/.env. "
            "See slum-map-poc/SETUP_NEON.md for setup steps."
        )
    # Neon requires SSL — append sslmode=require if the user forgot it.
    if "sslmode=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}sslmode=require"
    conn = psycopg.connect(url, autocommit=False)
    try:
        yield conn
    finally:
        conn.close()
