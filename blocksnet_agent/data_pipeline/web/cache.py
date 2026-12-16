"""Deterministic SQLite cache for Track A web search and document fetches."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Any


class WebCache:
    """Persistent local cache keyed by query/provider or URL with TTL support."""

    def __init__(self, path: str | Path = "cache/web_enrichment_cache.sqlite", ttl_days: int = 30):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl_days = ttl_days
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS search_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    query TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS document_cache (
                    url_hash TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    fetched_at TEXT NOT NULL
                )
                """
            )

    @staticmethod
    def _key(provider: str, query: str) -> str:
        return sha256(f"{provider}\0{query}".encode("utf-8")).hexdigest()

    @staticmethod
    def _url_key(url: str) -> str:
        return sha256(url.strip().encode("utf-8")).hexdigest()

    def _is_fresh(self, fetched_at: str) -> bool:
        if self.ttl_days <= 0:
            return False
        ts = datetime.fromisoformat(fetched_at)
        return datetime.now(timezone.utc) - ts <= timedelta(days=self.ttl_days)

    def get_search(self, provider: str, query: str) -> list[dict[str, Any]] | None:
        key = self._key(provider, query)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at FROM search_cache WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if not row or not self._is_fresh(row[1]):
            return None
        return json.loads(row[0])

    def set_search(self, provider: str, query: str, results: list[dict[str, Any]]) -> None:
        key = self._key(provider, query)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO search_cache (cache_key, provider, query, payload, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at
                """,
                (key, provider, query, json.dumps(results, ensure_ascii=False), now),
            )

    def get_document(self, url: str) -> dict[str, Any] | None:
        key = self._url_key(url)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at FROM document_cache WHERE url_hash = ?",
                (key,),
            ).fetchone()
        if not row or not self._is_fresh(row[1]):
            return None
        return json.loads(row[0])

    def set_document(self, url: str, document: dict[str, Any]) -> None:
        key = self._url_key(url)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO document_cache (url_hash, url, payload, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url_hash) DO UPDATE SET
                    payload = excluded.payload,
                    fetched_at = excluded.fetched_at
                """,
                (key, url, json.dumps(document, ensure_ascii=False), now),
            )
