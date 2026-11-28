"""Customer state: visit counts and once-per-N-days claims.

Where a once-per-N-days claim lives:
  * Quoting is read-only. It only *looks* at claims to decide eligibility.
  * Placing an order RESERVES the claim (status 'reserved', hold_until).
  * Confirming the order (payment done) turns it into 'confirmed'.
  * Cancelling releases it. An abandoned order needs no cleanup job: a
    reservation whose hold_until has passed is treated as free by both the
    eligibility read and the claim statement.

The claim is one INSERT ... ON CONFLICT DO UPDATE ... WHERE statement on the
(customer_id, rule_id) primary key. Two replicas racing for the same customer
serialize on that single row; exactly one gets a row back.
"""
from __future__ import annotations

HOLD_MINUTES = 15


def visit_number_in_month(conn, customer_id: str | None) -> int | None:
    if customer_id is None:
        return None
    row = conn.execute(
        """SELECT COUNT(*) AS n FROM orders
           WHERE customer_id = %s AND status = 'confirmed'
             AND confirmed_at >= date_trunc('month', now())""",
        (customer_id,)).fetchone()
    return row["n"] + 1


def blocked_rule_ids(conn, customer_id: str | None, exclude_order: str | None = None) -> frozenset[str]:
    """Rules this customer cannot use now: confirmed in-window or held by another order."""
    if customer_id is None:
        return frozenset()
    rows = conn.execute(
        """SELECT rule_id FROM customer_claims
           WHERE customer_id = %s
             AND order_id IS DISTINCT FROM %s
             AND ((status = 'confirmed' AND claimed_at > now() - make_interval(days => window_days))
               OR (status = 'reserved'  AND hold_until > now()))""",
        (customer_id, exclude_order)).fetchall()
    return frozenset(r["rule_id"] for r in rows)


def try_claim(conn, customer_id: str, rule_id: str, order_id: str, window_days: int) -> bool:
    """Atomically reserve a once-per-N-days rule for this order. True if we got it."""
    row = conn.execute(
        """INSERT INTO customer_claims
               (customer_id, rule_id, order_id, status, window_days, claimed_at, hold_until)
           VALUES (%(c)s, %(r)s, %(o)s, 'reserved', %(w)s, now(), now() + make_interval(mins => %(h)s))
           ON CONFLICT (customer_id, rule_id) DO UPDATE
              SET order_id = EXCLUDED.order_id, status = 'reserved', window_days = EXCLUDED.window_days,
                  claimed_at = now(), hold_until = EXCLUDED.hold_until
            WHERE customer_claims.order_id = EXCLUDED.order_id   -- idempotent retry by same order
               OR customer_claims.status = 'released'
               OR (customer_claims.status = 'reserved' AND customer_claims.hold_until <= now())
               OR (customer_claims.status = 'confirmed'
                   AND customer_claims.claimed_at <= now() - make_interval(days => customer_claims.window_days))
           RETURNING order_id""",
        {"c": customer_id, "r": rule_id, "o": order_id, "w": window_days, "h": HOLD_MINUTES}).fetchone()
    return row is not None


def confirm_claims(conn, order_id: str) -> None:
    conn.execute("""UPDATE customer_claims SET status = 'confirmed', claimed_at = now()
                    WHERE order_id = %s AND status = 'reserved'""", (order_id,))


def release_claims(conn, order_id: str) -> None:
    conn.execute("""UPDATE customer_claims SET status = 'released'
                    WHERE order_id = %s AND status = 'reserved'""", (order_id,))


def held_claims(conn, order_id: str) -> set[str]:
    rows = conn.execute("""SELECT rule_id FROM customer_claims
                           WHERE order_id = %s AND status = 'reserved'""", (order_id,)).fetchall()
    return {r["rule_id"] for r in rows}
