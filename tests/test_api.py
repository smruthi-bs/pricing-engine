"""Integration tests against a real Postgres (skipped if none is reachable).

Run Postgres first:  docker compose up -d db
"""
import os
import threading
import uuid

import psycopg
import pytest

DB = os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/pricing")


def _db_up() -> bool:
    try:
        psycopg.connect(DB, connect_timeout=2).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_up(), reason="Postgres not reachable (docker compose up -d db)")

if _db_up():
    from fastapi.testclient import TestClient

    from app import service
    from app.main import app
    from app.store.db import get_pool


@pytest.fixture(scope="module")
def client():
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS customer_claims, orders, quotes, active_rule_set, rule_sets CASCADE")
    with TestClient(app) as c:
        yield c


SHIRT = {"line_id": "L1", "sku": "shirt", "category": "apparel", "unit_price": 2000, "qty": 2}
CAP = {"line_id": "L2", "sku": "cap", "category": "accessories", "unit_price": 1000, "qty": 1}
RULE_Y = {"id": "Y", "type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 40}


def publish(client, rules):
    r = client.post("/rulesets", json={"rules": rules})
    assert r.status_code == 201, r.text
    return r.json()["version"]


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_invalid_rule_set_rejected(client):
    r = client.post("/rulesets", json={"rules": [{"id": "bad", "type": "nope"}]})
    assert r.status_code == 422


def test_quote_and_replay_after_new_version(client):
    v1 = publish(client, [RULE_Y])
    q = client.post("/quotes", json={"lines": [SHIRT, CAP]}).json()
    assert q["version"] == v1 and q["total"] == 3400

    v2 = publish(client, [{**RULE_Y, "percent": 10}])
    assert v2 == v1 + 1
    assert client.post("/quotes", json={"lines": [SHIRT, CAP]}).json()["total"] == 4600

    replay = client.get(f"/quotes/{q['quote_id']}/replay").json()
    assert replay["matches"] is True and replay["version"] == v1
    assert replay["replayed"]["total"] == 3400


def test_once_per_30_days_flow(client):
    publish(client, [{**RULE_Y, "conditions": {"once_per_customer_days": 30}}])
    cust = f"c-{uuid.uuid4().hex[:6]}"
    q1 = client.post("/quotes", json={"customer_id": cust, "lines": [SHIRT]}).json()
    q2 = client.post("/quotes", json={"customer_id": cust, "lines": [SHIRT]}).json()
    assert q1["total"] == q2["total"] == 2400  # quoting is read-only: both see the offer

    o1 = client.post("/orders", json={"quote_id": q1["quote_id"]}).json()
    o2 = client.post("/orders", json={"quote_id": q2["quote_id"]}).json()
    assert o1["total"] == 2400
    assert o2["total"] == 4000  # repriced without the offer
    assert {"rule": "Y", "reason": "already_redeemed_in_window"} in o2["quote"]["trace"]["rejected"]

    # Idempotent: same quote -> same order
    assert client.post("/orders", json={"quote_id": q1["quote_id"]}).json()["order_id"] == o1["order_id"]

    # Cancel releases the offer; a new quote gets it again.
    client.post(f"/orders/{o1['order_id']}/cancel")
    q3 = client.post("/quotes", json={"customer_id": cust, "lines": [SHIRT]}).json()
    o3 = client.post("/orders", json={"quote_id": q3["quote_id"]}).json()
    assert o3["total"] == 2400
    assert client.post(f"/orders/{o3['order_id']}/confirm").json()["status"] == "confirmed"

    # Confirmed: later quotes no longer get it.
    q4 = client.post("/quotes", json={"customer_id": cust, "lines": [SHIRT]}).json()
    assert q4["total"] == 4000


def test_concurrent_redemptions_exactly_one_wins(client):
    """200 orders for the same customer and offer, placed concurrently."""
    publish(client, [{**RULE_Y, "conditions": {"once_per_customer_days": 30}}])
    cust = f"c-{uuid.uuid4().hex[:6]}"
    quote_ids = [client.post("/quotes", json={"customer_id": cust, "lines": [SHIRT]}).json()["quote_id"]
                 for _ in range(200)]
    results, errors = [], []
    barrier = threading.Barrier(20)

    def worker(chunk):
        barrier.wait()
        for qid in chunk:
            try:
                with get_pool().connection() as conn:
                    results.append(service.place_order(conn, qid))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

    threads = [threading.Thread(target=worker, args=(quote_ids[i::20],)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    winners = [r for r in results if r["total"] == 2400]
    assert len(results) == 200 and len(winners) == 1