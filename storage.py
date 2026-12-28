"""Trip history in SQLite (stdlib only, no server to run).

Completed plans are stored as JSON so they survive restarts and can be
reopened from the UI without running the agents again.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trips (
    id              TEXT PRIMARY KEY,
    created_at      TEXT NOT NULL,
    destination     TEXT NOT NULL,
    days            INTEGER NOT NULL,
    budget          REAL NOT NULL,
    total           REAL NOT NULL,
    currency        TEXT NOT NULL,
    final_answer    TEXT NOT NULL,
    payload         TEXT NOT NULL
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.trips_db_path()))
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    return conn


def save_trip(result: dict[str, Any]) -> None:
    """Insert or update one completed trip keyed by thread id."""
    trip = result.get("trip") or {}
    report = result.get("budget_report") or {}
    thread_id = result.get("thread_id") or "unknown"
    created_at = result.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO trips (id, created_at, destination, days, budget, total, currency, final_answer, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                created_at = excluded.created_at,
                destination = excluded.destination,
                days = excluded.days,
                budget = excluded.budget,
                total = excluded.total,
                currency = excluded.currency,
                final_answer = excluded.final_answer,
                payload = excluded.payload
            """,
            (
                thread_id,
                created_at,
                trip.get("destination_city") or trip.get("destination_iata") or "Unknown",
                int(trip.get("days") or 0),
                float(trip.get("budget") or 0),
                float(report.get("total") or 0),
                trip.get("currency") or "",
                result.get("answer") or "",
                json.dumps(result, default=str),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "destination": row["destination"],
        "days": row["days"],
        "budget": row["budget"],
        "total": row["total"],
        "currency": row["currency"],
    }


def list_trips(limit: int = 20) -> list[dict[str, Any]]:
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT * FROM trips ORDER BY created_at DESC LIMIT ?", (max(1, limit),)
        ).fetchall()
        return [_summary(row) for row in rows]
    finally:
        conn.close()


def get_trip(trip_id: str) -> dict[str, Any] | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            payload = {}
        payload.setdefault("thread_id", row["id"])
        payload.setdefault("created_at", row["created_at"])
        payload.setdefault("answer", row["final_answer"])
        payload.setdefault("status", "completed")
        return payload
    finally:
        conn.close()
