"""Persist quotes with everything needed to replay them exactly."""
from __future__ import annotations

from psycopg.types.json import Jsonb


def save_quote(conn, quote_id: str, version: int, cart_json: dict, context: dict, result: dict) -> None:
    conn.execute(
        "INSERT INTO quotes (quote_id, version, cart, context, result) VALUES (%s, %s, %s, %s, %s)",
        (quote_id, version, Jsonb(cart_json), Jsonb(context), Jsonb(result)))


def load_quote(conn, quote_id: str) -> dict | None:
    return conn.execute(
        "SELECT quote_id, version, cart, context, result, created_at FROM quotes WHERE quote_id = %s",
        (quote_id,)).fetchone()
