"""Invariant checker: runs the Definition-of-Done checks against the LIVE system.

  docker compose up -d --build
  python -m harness.check_invariants

Each check prints PASS/FAIL with numbers; exit code 1 if any check fails.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from harness.generator import cart, rule_set

GOLDEN = json.loads((Path(__file__).parent / "golden_carts.json").read_text())["cases"]


def strip_id(q: dict) -> dict:
    return {k: v for k, v in q.items() if k != "quote_id"}


class Checker:
    def __init__(self, lb: str, replicas: list[str]):
        self.lb, self.replicas = lb, replicas
        self.http = httpx.Client(timeout=60, limits=httpx.Limits(max_connections=128))
        self.results: list[tuple[str, bool, str]] = []

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.results.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    def publish(self, rules: list[dict], url: str | None = None) -> int:
        r = self.http.post(f"{url or self.lb}/rulesets", json={"rules": rules})
        r.raise_for_status()
        return r.json()["version"]

    def quote(self, body: dict, url: str | None = None) -> dict:
        r = self.http.post(f"{url or self.lb}/quotes", json=body)
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------ checks

    def golden_carts(self) -> None:
        """Golden carts through the API. Cases needing injected customer history
        (visit number, prior redemptions) are covered by tests/test_golden.py."""
        failures, ran = [], 0
        for case in GOLDEN:
            if case.get("context"):
                continue
            self.publish(case["rules"])
            q = self.quote(case["cart"])
            ran += 1
            ok = q["total"] == case["expected_total"]
            if "expected_applied" in case:
                ok &= [a["rule"] for a in q["trace"]["applied"]] == case["expected_applied"]
            if "expected_line_discounts" in case:
                ok &= [ln["discount"] for ln in q["lines"]] == case["expected_line_discounts"]
            if not ok:
                failures.append(f"{case['name']} got {q['total']} want {case['expected_total']}")
        greedy_wrong = sum(c["greedy_wrong"] for c in GOLDEN if not c.get("context"))
        self.record("golden carts via API", not failures,
                    f"{ran - len(failures)}/{ran} correct (incl. {greedy_wrong} greedy-wrong)"
                    + (f"; {failures[:3]}" if failures else ""))

    def determinism(self, n: int = 1000) -> None:
        self.publish(rule_set(prefix="D"))
        body = cart(random.Random(5))
        with ThreadPoolExecutor(32) as ex:
            quotes = list(ex.map(lambda _: strip_id(self.quote(body)), range(n)))
        distinct = {json.dumps(q, sort_keys=True) for q in quotes}
        self.record("same cart priced 1,000 times", len(distinct) == 1,
                    f"{n} quotes across both replicas, {len(distinct)} distinct result(s)")

    def exact_spread(self, n: int = 300) -> None:
        self.publish(rule_set(prefix="E"))
        rng = random.Random(6)
        bodies = [cart(rng, rng.randint(1, 30)) for _ in range(n)]
        with ThreadPoolExecutor(32) as ex:
            quotes = list(ex.map(self.quote, bodies))
        bad = [q["quote_id"] for q in quotes
               if sum(ln["discount"] for ln in q["lines"]) != q["total_discount"]
               or q["subtotal"] - q["total_discount"] != q["total"]
               or any(ln["net"] < 0 for ln in q["lines"])]
        self.record("line discounts sum exactly", not bad, f"{n - len(bad)}/{n} quotes exact")

    def replay_after_new_version(self, n: int = 200) -> None:
        v_old = self.publish(rule_set(prefix="F"))
        rng = random.Random(7)
        with ThreadPoolExecutor(32) as ex:
            quotes = list(ex.map(self.quote, [cart(rng) for _ in range(n)]))
        v_new = self.publish(rule_set(seed=9, prefix="G"))
        with ThreadPoolExecutor(32) as ex:
            replays = list(ex.map(lambda q: self.http.get(f"{self.lb}/quotes/{q['quote_id']}/replay").json(),
                                  quotes))
        bad = sum(not r["matches"] or r["version"] != v_old for r in replays)
        self.record("old quotes replay under their version", bad == 0,
                    f"{n} quotes priced on v{v_old}, replayed after v{v_new} published: {bad} mismatches")

    def redemption_race(self, n: int = 200) -> None:
        rule = {"id": "ONCE30", "type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 40,
                "conditions": {"once_per_customer_days": 30}}
        self.publish([rule])
        cust = f"race-{uuid.uuid4().hex[:8]}"
        line = {"line_id": "L1", "sku": "shirt", "category": "apparel", "unit_price": 2000, "qty": 1}
        work = []
        for i in range(n):
            url = self.replicas[i % len(self.replicas)]
            work.append((url, self.quote({"customer_id": cust, "lines": [line]}, url)["quote_id"]))

        def place(item):
            url, qid = item
            r = self.http.post(f"{url}/orders", json={"quote_id": qid})
            return r.status_code, r.json().get("total"), r.headers.get("x-replica")

        with ThreadPoolExecutor(64) as ex:
            out = list(ex.map(place, work))
        winners = sum(1 for s, t, _ in out if s == 201 and t == 1200)
        failed = sum(1 for s, _, _ in out if s != 201)
        replicas = sorted({r for *_, r in out if r})
        self.record("once-per-30-days, 200 concurrent orders", winners == 1 and failed == 0,
                    f"{winners} discounted, {n - winners - failed} repriced, {failed} errors, replicas {replicas}")

    def idempotent_order(self) -> None:
        self.publish([{"id": "P", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 10}])
        qid = self.quote({"customer_id": "idem", "lines": [
            {"line_id": "L1", "sku": "a", "category": "x", "unit_price": 1000, "qty": 1}]})["quote_id"]
        with ThreadPoolExecutor(20) as ex:
            ids = set(ex.map(lambda i: self.http.post(f"{self.replicas[i % len(self.replicas)]}/orders",
                                                      json={"quote_id": qid}).json()["order_id"], range(20)))
        self.record("same quote ordered 20 times concurrently", len(ids) == 1, f"{len(ids)} distinct order(s)")

    def run(self) -> int:
        for check in (self.golden_carts, self.determinism, self.exact_spread,
                      self.replay_after_new_version, self.redemption_race, self.idempotent_order):
            try:
                check()
            except Exception as e:  # noqa: BLE001
                self.record(check.__name__, False, f"crashed: {e!r}")
        failed = [n for n, ok, _ in self.results if not ok]
        print(f"\n{len(self.results) - len(failed)}/{len(self.results)} checks passed")
        return 1 if failed else 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lb", default="http://localhost:8088")
    ap.add_argument("--replicas", default="http://localhost:8001,http://localhost:8002")
    a = ap.parse_args()
    sys.exit(Checker(a.lb, a.replicas.split(",")).run())


if __name__ == "__main__":
    main()
