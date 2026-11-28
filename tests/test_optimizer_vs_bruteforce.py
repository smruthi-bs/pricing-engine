"""Adversarial check: branch-and-bound must equal exhaustive search.

The brute force below tries every sequence of multi-unit claims and every
exclusivity choice with no pruning at all. If pruning or the canonical
ordering ever cut off a better plan, totals would differ.
"""
import random

from app.engine.index import RuleIndex
from app.engine.pricer import price_cart
from app.engine.rules import PricingContext, generate_claims, parse_cart, parse_rule_set

RULES = parse_rule_set([
    {"id": "X", "type": "buy_x_get_y", "buy": {"target": {"categories": ["a"]}, "qty": 2},
     "get": {"target": {"categories": ["b"]}, "qty": 1}},
    {"id": "Y", "type": "percent_off", "target": {"categories": ["a"]}, "percent": 30},
    {"id": "Z", "type": "percent_off", "target": {"categories": ["b"]}, "percent": 50,
     "exclusivity_group": "G"},
    {"id": "W", "type": "fixed_off", "target": {"categories": ["a"]}, "amount_off": 700,
     "exclusivity_group": "G"},
    {"id": "B", "type": "bundle", "bundle_price": 1500, "components": [
        {"target": {"categories": ["a"]}, "qty": 1}, {"target": {"categories": ["b"]}, "qty": 1}]},
    {"id": "S", "type": "buy_x_get_y", "buy": {"target": {"categories": ["a", "b"]}, "qty": 2},
     "get": {"qty": 1}},
])
R = {r.id: r for r in RULES}


def _unit_saving(rule, price):
    if rule.type == "percent_off":
        return (price * rule.percent_bp + 5000) // 10000
    return min(rule.amount_off, price)


def brute_force_total(cart):
    best = cart.subtotal

    def rec(rem, saving):
        nonlocal best
        for choice in (None, "Z", "W"):
            allowed = [r for r in RULES if r.type in ("percent_off", "fixed_off")
                       and (not r.exclusivity_group or r.id == choice)]
            s = saving
            for ln in cart.lines:
                n = rem[ln.line_id]
                if n:
                    s += n * max([_unit_saving(r, ln.unit_price) for r in allowed
                                  if r.target.matches(ln.sku, ln.category)] + [0])
            best = min(best, cart.subtotal - s)
        for rid in ("X", "B", "S"):
            for claim in generate_claims(R[rid], cart, rem):
                nxt = dict(rem)
                for lid, n in claim.consumed:
                    nxt[lid] -= n
                rec(nxt, saving + claim.saving)

    rec({ln.line_id: ln.qty for ln in cart.lines}, 0)
    return best


def test_branch_and_bound_matches_brute_force():
    rng = random.Random(1)
    index = RuleIndex(RULES)
    for _ in range(300):
        cart = parse_cart({"lines": [
            {"line_id": f"L{i}", "sku": f"s{i}", "category": rng.choice("ab"),
             "unit_price": rng.randint(200, 2000), "qty": rng.randint(1, 2)}
            for i in range(rng.randint(1, 4))]})
        q = price_cart(cart, index, PricingContext("c", 1), 1)
        assert q["total"] == brute_force_total(cart), cart
