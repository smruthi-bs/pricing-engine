import random

from app.engine.index import RuleIndex
from app.engine.pricer import price_cart
from app.engine.rules import PricingContext, parse_cart, parse_rule_set
from app.engine.spread import spread

CTX = PricingContext(customer_id="c1", visit_number_in_month=1)


def cart(*lines):
    return parse_cart({"lines": [
        {"line_id": lid, "sku": sku, "category": cat, "unit_price": price, "qty": qty}
        for lid, sku, cat, price, qty in lines]})


def quote(rules, c, ctx=CTX, version=1):
    return price_cart(c, RuleIndex(parse_rule_set(rules)), ctx, version)


SHIRT_CAP = cart(("L1", "shirt", "apparel", 2000, 2), ("L2", "cap", "accessories", 1000, 1))
RULE_X = {"id": "X", "type": "buy_x_get_y",
          "buy": {"target": {"skus": ["shirt"]}, "qty": 2},
          "get": {"target": {"skus": ["cap"]}, "qty": 1}}
RULE_Y = {"id": "Y", "type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 40}


# ------------------------------------------------------------- the hard core

def test_greedy_is_wrong_case():
    q = quote([RULE_X, RULE_Y], SHIRT_CAP)
    assert q["total"] == 3400
    assert q["trace"]["applied"] == [{"rule": "Y", "units": ["shirt#1", "shirt#2"], "saving": 1600}]
    assert {"rule": "X", "reason": "worse_total"} in q["trace"]["rejected"]


def test_combination_beats_either_rule_alone():
    # 4 shirts + 1 cap, Y = 20% (400/shirt).
    # Y alone on 4 shirts: 1600. X alone: 1000. X on 2 shirts+cap AND Y on other 2: 1800 (best).
    c = cart(("L1", "shirt", "apparel", 2000, 4), ("L2", "cap", "accessories", 1000, 1))
    q = quote([RULE_X, {**RULE_Y, "percent": 20}], c)
    assert q["total"] == 9000 - 1000 - 800
    assert {a["rule"] for a in q["trace"]["applied"]} == {"X", "Y"}


def test_exclusivity_group_picks_better_and_traces_other():
    rules = [{"id": "P", "type": "percent_off", "target": {"categories": ["apparel"]},
              "percent": 10, "exclusivity_group": "G"},
             {"id": "Q", "type": "percent_off", "target": {"categories": ["apparel"]},
              "percent": 15, "exclusivity_group": "G"}]
    q = quote(rules, SHIRT_CAP)
    assert [a["rule"] for a in q["trace"]["applied"]] == ["Q"]
    assert {"rule": "P", "reason": "exclusive_with:Q"} in q["trace"]["rejected"]
    assert q["total"] == 5000 - 600


def test_exclusivity_across_rule_types():
    # Bundle and per-unit rule in the same group: only one may apply in the cart.
    c = cart(("L1", "burger", "mains", 20000, 1), ("L2", "fries", "sides", 8000, 1))
    rules = [{"id": "B", "type": "bundle", "bundle_price": 22000, "exclusivity_group": "G",
              "components": [{"target": {"skus": ["burger"]}, "qty": 1},
                             {"target": {"skus": ["fries"]}, "qty": 1}]},
             {"id": "F", "type": "percent_off", "target": {"skus": ["fries"]},
              "percent": 50, "exclusivity_group": "G"}]
    q = quote(rules, c)
    assert q["total"] == 22000  # bundle saves 6000 > fries 50% saves 4000
    assert {"rule": "F", "reason": "exclusive_with:B"} in q["trace"]["rejected"]


def test_tie_break_priority_then_id_and_stable():
    base = {"type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 10,
            "exclusivity_group": "G"}
    rules = [{**base, "id": "B", "priority": 5}, {**base, "id": "A", "priority": 1},
             {**base, "id": "C", "priority": 5}]
    first = quote(rules, SHIRT_CAP)
    assert [a["rule"] for a in first["trace"]["applied"]] == ["B"]  # higher prio, then lower id
    for _ in range(1000):
        assert quote(rules, SHIRT_CAP) == first


def test_order_level_threshold_and_spread():
    c = cart(("L1", "a", "x", 1000, 1), ("L2", "b", "x", 1000, 1), ("L3", "c", "x", 1000, 1))
    rules = [{"id": "O", "type": "order_threshold", "min_subtotal": 3000, "amount_off": 1000}]
    q = quote(rules, c)
    assert [ln["discount"] for ln in q["lines"]] == [333, 333, 334]
    assert q["total"] == 2000
    # partial return of the line that carried 334 refunds 1000 - 334
    assert q["lines"][2]["net"] == 666


def test_order_threshold_not_met_is_traced():
    rules = [{"id": "O", "type": "order_threshold", "min_subtotal": 99999, "amount_off": 100}]
    q = quote(rules, SHIRT_CAP)
    assert {"rule": "O", "reason": "threshold_not_met"} in q["trace"]["rejected"]


def test_once_per_30_days_rejected_when_already_redeemed():
    r = {**RULE_Y, "conditions": {"once_per_customer_days": 30}}
    ctx = PricingContext("c1", 1, frozenset({"Y"}))
    q = quote([r], SHIRT_CAP, ctx)
    assert q["total"] == 5000
    assert q["trace"]["rejected"] == [{"rule": "Y", "reason": "already_redeemed_in_window"}]


def test_nth_visit():
    r = {**RULE_Y, "conditions": {"nth_visit_in_month": 3}}
    assert quote([r], SHIRT_CAP, PricingContext("c1", 3))["total"] == 3400
    assert quote([r], SHIRT_CAP, PricingContext("c1", 2))["total"] == 5000


def test_trace_records_version():
    q = quote([RULE_Y], SHIRT_CAP, version=12)
    assert q["version"] == 12 and q["trace"]["version"] == 12


# ------------------------------------------------------------------ spread

def test_spread_examples():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]
    assert spread(0, [5, 5]) == [0, 0]
    assert spread(7, [0, 0]) == [0, 7]


def test_spread_always_exact_random():
    rng = random.Random(42)
    for _ in range(5000):
        weights = [rng.randint(0, 10_000) for _ in range(rng.randint(1, 30))]
        amount = rng.randint(0, max(sum(weights), 1))
        out = spread(amount, weights)
        assert sum(out) == amount
        if sum(weights):
            assert all(0 <= o <= w for o, w in zip(out, weights))


def test_line_discounts_sum_exactly_on_random_carts():
    rng = random.Random(7)
    skus = [(f"s{i}", f"cat{i % 4}") for i in range(12)]
    rules = [
        {"id": "P1", "type": "percent_off", "target": {"categories": ["cat0"]}, "percent": 17},
        {"id": "P2", "type": "percent_off", "target": {"categories": ["cat1"]}, "percent": 33.33},
        {"id": "F1", "type": "fixed_off", "target": {"skus": ["s5"]}, "amount_off": 123},
        {"id": "BX", "type": "buy_x_get_y", "buy": {"target": {"categories": ["cat2"]}, "qty": 2},
         "get": {"qty": 1}},
        {"id": "BN", "type": "bundle", "bundle_price": 999, "components": [
            {"target": {"categories": ["cat3"]}, "qty": 1}, {"target": {"categories": ["cat0"]}, "qty": 1}]},
        {"id": "O", "type": "order_threshold", "min_subtotal": 5000, "percent": 7},
    ]
    for _ in range(200):
        lines = []
        for i in range(rng.randint(1, 8)):
            sku, cat = rng.choice(skus)
            lines.append((f"L{i}", sku, cat, rng.randint(100, 5000), rng.randint(1, 3)))
        q = quote(rules, cart(*lines))
        assert sum(ln["discount"] for ln in q["lines"]) == q["total_discount"]
        assert q["subtotal"] - q["total_discount"] == q["total"]
        assert all(ln["net"] >= 0 for ln in q["lines"])
