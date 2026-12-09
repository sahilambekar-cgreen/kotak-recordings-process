"""Database access helpers for account authentication."""

import os

import psycopg
from psycopg.rows import dict_row


class DatabaseNotConfigured(RuntimeError):
    pass


def connect():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise DatabaseNotConfigured(
            "DATABASE_URL is missing. Add your PostgreSQL connection URL to .env."
        )
    return psycopg.connect(url, connect_timeout=5, row_factory=dict_row)
