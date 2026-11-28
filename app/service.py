"""Application flows: quote, replay, place / confirm / cancel order.

The engine (app/engine) is pure; this module is the only place that combines
it with the database.
"""
from __future__ import annotations

import time
import uuid
from contextvars import ContextVar
from dataclasses import replace

from app.engine.pricer import price_cart
from app.engine.rules import PricingContext, parse_cart
from app.store import customers, quotes
from app.store.versions import VersionCache, active_version, publish

MAX_REPRICE_ATTEMPTS = 5


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


_cache = VersionCache()

# Time spent in the pure pricing engine for the current request (ms), so the
# HTTP layer can report it separately from database time.
price_ms: ContextVar[float] = ContextVar("price_ms", default=0.0)


def _context_json(ctx: PricingContext) -> dict:
    return {"customer_id": ctx.customer_id, "visit_number_in_month": ctx.visit_number_in_month,
            "redeemed_rule_ids": sorted(ctx.redeemed_rule_ids)}


def _context_from_json(d: dict) -> PricingContext:
    return PricingContext(d.get("customer_id"), d.get("visit_number_in_month"),
                          frozenset(d.get("redeemed_rule_ids", [])))


def _price_and_save(conn, version: int, cart_json: dict, ctx: PricingContext) -> dict:
    index = _cache.get(conn, version)
    t0 = time.perf_counter()
    result = price_cart(parse_cart(cart_json), index, ctx, version)
    price_ms.set(price_ms.get() + (time.perf_counter() - t0) * 1000)
    quote_id = f"Q-{uuid.uuid4().hex[:12]}"
    quotes.save_quote(conn, quote_id, version, cart_json, _context_json(ctx), result)
    return {"quote_id": quote_id, **result}


# ------------------------------------------------------------------ rule sets

def publish_rule_set(conn, rules_json: list[dict]) -> dict:
    version = publish(conn, rules_json)
    return {"version": version}


def get_active_version(conn) -> dict:
    return {"version": active_version(conn)}


# ---------------------------------------------------------------------- quotes

def create_quote(conn, body: dict) -> dict:
    cart_json = {"lines": body.get("lines", [])}
    parse_cart(cart_json)  # validate early: 422 before any DB write
    customer_id = body.get("customer_id")
    with conn.transaction():
        version = active_version(conn)  # resolved ONCE per quote
        ctx = PricingContext(customer_id, customers.visit_number_in_month(conn, customer_id),
                             customers.blocked_rule_ids(conn, customer_id))
        return _price_and_save(conn, version, cart_json, ctx)


def get_quote(conn, quote_id: str) -> dict:
    row = quotes.load_quote(conn, quote_id)
    if row is None:
        raise ServiceError(404, "QUOTE_NOT_FOUND", f"quote {quote_id} not found")
    return {"quote_id": quote_id, **row["result"]}


def replay_quote(conn, quote_id: str) -> dict:
    row = quotes.load_quote(conn, quote_id)
    if row is None:
        raise ServiceError(404, "QUOTE_NOT_FOUND", f"quote {quote_id} not found")
    index = _cache.get(conn, row["version"])
    replayed = price_cart(parse_cart(row["cart"]), index, _context_from_json(row["context"]), row["version"])
    return {"quote_id": quote_id, "version": row["version"], "matches": replayed == row["result"],
            "original": row["result"], "replayed": replayed}


# ---------------------------------------------------------------------- orders

def _limited_rules_applied(conn, version: int, result: dict) -> dict[str, int]:
    """rule_id -> window days, for once-per-N-days rules the quote actually used."""
    index = _cache.get(conn, version)
    out = {}
    for applied in result["trace"]["applied"]:
        rule = index.rules[applied["rule"]]
        if rule.conditions.once_per_customer_days:
            out[rule.id] = rule.conditions.once_per_customer_days
    return out


def _order_view(order: dict, quote_result: dict) -> dict:
    return {"order_id": order["order_id"], "status": order["status"],
            "source_quote_id": order["source_quote_id"], "quote_id": order["quote_id"],
            "total": order["total"], "quote": quote_result}


def place_order(conn, source_quote_id: str) -> dict:
    """Reserve any once-per-N-days offers and create the order.

    If another branch already holds an offer, the cart is repriced (same rule
    version) without it, and the trace says why. Retrying with the same quote
    returns the same order.
    """
    with conn.transaction():
        # Serialize concurrent attempts on the SAME quote (idempotency), not globally.
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (source_quote_id,))
        existing = conn.execute("SELECT * FROM orders WHERE source_quote_id = %s",
                                (source_quote_id,)).fetchone()
        if existing:
            return _order_view(existing, quotes.load_quote(conn, existing["quote_id"])["result"])

        src = quotes.load_quote(conn, source_quote_id)
        if src is None:
            raise ServiceError(404, "QUOTE_NOT_FOUND", f"quote {source_quote_id} not found")

        order_id = f"O-{uuid.uuid4().hex[:12]}"
        ctx = _context_from_json(src["context"])
        quote_id, result = source_quote_id, src["result"]
        for _ in range(MAX_REPRICE_ATTEMPTS):
            needed = _limited_rules_applied(conn, src["version"], result)
            try:
                with conn.transaction():  # savepoint: a lost claim undoes the ones we got
                    lost = {rid for rid, days in sorted(needed.items())
                            if not customers.try_claim(conn, ctx.customer_id, rid, order_id, days)}
                    if lost:
                        raise _Lost(lost)
            except _Lost as e:
                # Another branch holds the offer: reprice without it under the SAME version.
                ctx = replace(ctx, redeemed_rule_ids=ctx.redeemed_rule_ids | e.rules)
                repriced = _price_and_save(conn, src["version"], src["cart"], ctx)
                quote_id = repriced.pop("quote_id")
                result = repriced
                continue
            break
        else:
            raise ServiceError(409, "REPRICE_LIMIT", "could not secure a stable price")

        conn.execute(
            """INSERT INTO orders (order_id, source_quote_id, quote_id, customer_id, status, total)
               VALUES (%s, %s, %s, %s, 'placed', %s)""",
            (order_id, source_quote_id, quote_id, ctx.customer_id, result["total"]))
        order = conn.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,)).fetchone()
        return _order_view(order, result)


class _Lost(Exception):
    def __init__(self, rules: set[str]):
        self.rules = rules


def _load_order_for_update(conn, order_id: str) -> dict:
    order = conn.execute("SELECT * FROM orders WHERE order_id = %s FOR UPDATE", (order_id,)).fetchone()
    if order is None:
        raise ServiceError(404, "ORDER_NOT_FOUND", f"order {order_id} not found")
    return order


def confirm_order(conn, order_id: str) -> dict:
    """Payment succeeded: turn reservations into confirmed redemptions."""
    with conn.transaction():
        order = _load_order_for_update(conn, order_id)
        q = quotes.load_quote(conn, order["quote_id"])
        if order["status"] == "confirmed":
            return _order_view(order, q["result"])  # idempotent
        if order["status"] == "cancelled":
            raise ServiceError(409, "ORDER_CANCELLED", "order was cancelled")
        needed = set(_limited_rules_applied(conn, q["version"], q["result"]))
        if not needed <= customers.held_claims(conn, order_id):
            # Hold expired and another order took the offer: this price is no longer valid.
            customers.release_claims(conn, order_id)
            conn.execute("UPDATE orders SET status = 'cancelled' WHERE order_id = %s", (order_id,))
            raise ServiceError(409, "OFFER_HOLD_EXPIRED",
                               "offer reservation expired and was used elsewhere; re-quote the cart")
        customers.confirm_claims(conn, order_id)
        conn.execute("UPDATE orders SET status = 'confirmed', confirmed_at = now() WHERE order_id = %s",
                     (order_id,))
        return _order_view(conn.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,)).fetchone(),
                           q["result"])


def cancel_order(conn, order_id: str) -> dict:
    """Abandoned / cancelled: release held offers so the customer can use them again."""
    with conn.transaction():
        order = _load_order_for_update(conn, order_id)
        if order["status"] == "confirmed":
            raise ServiceError(409, "ORDER_CONFIRMED", "confirmed orders cannot be cancelled here")
        customers.release_claims(conn, order_id)
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE order_id = %s", (order_id,))
        q = quotes.load_quote(conn, order["quote_id"])
        return _order_view(conn.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,)).fetchone(),
                           q["result"])