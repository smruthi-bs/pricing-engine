"""Deterministic generators for load and invariant tests (seeded, so runs repeat)."""
from __future__ import annotations

import random

N_CATEGORIES = 100
N_SKUS = 1000


def catalog(seed: int = 3) -> list[tuple[str, str, int]]:
    """(sku, category, unit_price) for N_SKUS items."""
    rng = random.Random(seed)
    cats = [f"c{i}" for i in range(N_CATEGORIES)]
    return [(f"s{i}", rng.choice(cats), rng.randint(100, 3000)) for i in range(N_SKUS)]


def rule_set(n: int = 500, seed: int = 3, prefix: str = "R") -> list[dict]:
    """A realistic mix of all rule types. `prefix` lets two versions have disjoint ids."""
    rng = random.Random(seed)
    cats = [f"c{i}" for i in range(N_CATEGORIES)]
    skus = [s for s, _, _ in catalog()]
    rules = []
    for i in range(n):
        tgt = {"categories": [rng.choice(cats)]} if rng.random() < 0.5 else {"skus": [rng.choice(skus)]}
        t = rng.random()
        if t < 0.45:
            r = {"type": "percent_off", "target": tgt, "percent": rng.choice([5, 10, 15, 20, 25])}
        elif t < 0.65:
            r = {"type": "fixed_off", "target": tgt, "amount_off": rng.randint(50, 500)}
        elif t < 0.80:
            r = {"type": "buy_x_get_y", "buy": {"target": tgt, "qty": rng.randint(1, 3)}, "get": {"qty": 1}}
        elif t < 0.95:
            r = {"type": "bundle", "bundle_price": rng.randint(500, 3000), "components": [
                {"target": {"categories": [rng.choice(cats)]}, "qty": 1},
                {"target": {"categories": [rng.choice(cats)]}, "qty": 1}]}
        else:
            r = {"type": "order_threshold", "min_subtotal": rng.randint(1000, 20000),
                 "percent": rng.choice([5, 10])}
        r["id"] = f"{prefix}{i:03d}"
        r["priority"] = rng.randint(0, 5)
        if rng.random() < 0.3:
            r["exclusivity_group"] = f"g{i % 15}"
        rules.append(r)
    return rules


def cart(rng: random.Random, lines: int = 30) -> dict:
    items = catalog()
    out = []
    for i in range(lines):
        sku, cat, price = rng.choice(items)
        out.append({"line_id": f"L{i}", "sku": sku, "category": cat, "unit_price": price,
                    "qty": rng.randint(1, 2)})
    return {"lines": out}
