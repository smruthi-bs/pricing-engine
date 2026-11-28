import pytest

from app.engine.index import RuleIndex
from app.engine.rules import (
    PricingContext, RuleError, generate_claims, order_discount,
    parse_cart, parse_rule, parse_rule_set, rejection_reason,
)


def cart(*lines):
    return parse_cart({"lines": [
        {"line_id": lid, "sku": sku, "category": cat, "unit_price": price, "qty": qty}
        for lid, sku, cat, price, qty in lines]})


SHIRT_CAP = cart(("L1", "shirt", "apparel", 2000, 2), ("L2", "cap", "accessories", 1000, 1))
ALL_FREE = {"L1": 2, "L2": 1}


# ------------------------------------------------------------------ parsing

def test_rejects_float_money():
    with pytest.raises(RuleError, match="integer"):
        parse_rule({"id": "F", "type": "fixed_off", "target": {"skus": ["a"]}, "amount_off": 5.5})


def test_rejects_bad_percent():
    with pytest.raises(RuleError):
        parse_rule({"id": "P", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 120})


def test_percent_is_basis_points():
    r = parse_rule({"id": "P", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 12.5})
    assert r.percent_bp == 1250


def test_duplicate_rule_ids_rejected():
    r = {"id": "A", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 10}
    with pytest.raises(RuleError, match="duplicate"):
        parse_rule_set([r, r])


def test_order_threshold_needs_exactly_one_discount_kind():
    with pytest.raises(RuleError):
        parse_rule({"id": "O", "type": "order_threshold", "min_subtotal": 100,
                    "amount_off": 10, "percent": 10})


# ------------------------------------------------------------------- claims

def test_percent_off_one_unit_per_claim():
    y = parse_rule({"id": "Y", "type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 40})
    claims = generate_claims(y, SHIRT_CAP, ALL_FREE)
    assert [(c.consumed, c.saving) for c in claims] == [((("L1", 1),), 800)]


def test_fixed_off_capped_at_unit_price():
    f = parse_rule({"id": "F", "type": "fixed_off", "target": {"skus": ["cap"]}, "amount_off": 5000})
    assert generate_claims(f, SHIRT_CAP, ALL_FREE)[0].saving == 1000


def test_buy_2_shirts_get_cap_free():
    x = parse_rule({"id": "X", "type": "buy_x_get_y",
                    "buy": {"target": {"skus": ["shirt"]}, "qty": 2},
                    "get": {"target": {"skus": ["cap"]}, "qty": 1}})
    claims = generate_claims(x, SHIRT_CAP, ALL_FREE)
    assert [(c.consumed, c.saving) for c in claims] == [((("L1", 2), ("L2", 1)), 1000)]


def test_buy_x_get_y_needs_get_units_left():
    x = parse_rule({"id": "X", "type": "buy_x_get_y",
                    "buy": {"target": {"skus": ["shirt"]}, "qty": 2},
                    "get": {"target": {"skus": ["cap"]}, "qty": 1}})
    assert generate_claims(x, SHIRT_CAP, {"L1": 2, "L2": 0}) == []


def test_same_set_cheapest_unit_is_free():
    c = cart(("A", "tee", "apparel", 500, 1), ("B", "polo", "apparel", 900, 2))
    r = parse_rule({"id": "B3", "type": "buy_x_get_y",
                    "buy": {"target": {"categories": ["apparel"]}, "qty": 2}, "get": {"qty": 1}})
    claims = generate_claims(r, c, {"A": 1, "B": 2})
    # Best option: tee + 2 polos -> tee (500) free. Alternative 3 polos impossible (only 2).
    assert claims[0].saving == 500
    assert claims[0].consumed == (("A", 1), ("B", 2))


def test_bundle_saving_and_no_claim_when_not_cheaper():
    c = cart(("L1", "burger", "mains", 20000, 1), ("L2", "fries", "sides", 8000, 1),
             ("L3", "coke", "drinks", 6000, 1))
    comps = [{"target": {"skus": ["burger"]}, "qty": 1},
             {"target": {"categories": ["sides"]}, "qty": 1},
             {"target": {"categories": ["drinks"]}, "qty": 1}]
    good = parse_rule({"id": "M", "type": "bundle", "components": comps, "bundle_price": 29900})
    bad = parse_rule({"id": "M2", "type": "bundle", "components": comps, "bundle_price": 40000})
    free = {"L1": 1, "L2": 1, "L3": 1}
    assert [c_.saving for c_ in generate_claims(good, c, free)] == [4100]
    assert generate_claims(bad, c, free) == []


def test_bundle_missing_component_gives_no_claim():
    c = cart(("L1", "burger", "mains", 20000, 1))
    r = parse_rule({"id": "M", "type": "bundle", "bundle_price": 15000, "components": [
        {"target": {"skus": ["burger"]}, "qty": 1}, {"target": {"skus": ["fries"]}, "qty": 1}]})
    assert generate_claims(r, c, {"L1": 1}) == []


def test_claims_are_deterministic():
    r = parse_rule({"id": "B3", "type": "buy_x_get_y",
                    "buy": {"target": {"categories": ["apparel"]}, "qty": 2}, "get": {"qty": 1}})
    c = cart(("A", "tee", "apparel", 500, 3), ("B", "polo", "apparel", 900, 3))
    first = generate_claims(r, c, {"A": 3, "B": 3})
    for _ in range(100):
        assert generate_claims(r, c, {"A": 3, "B": 3}) == first


# ------------------------------------------------------------ order + context

def test_order_threshold():
    r = parse_rule({"id": "O", "type": "order_threshold", "min_subtotal": 100000,
                    "percent": 10, "max_discount": 15000})
    assert order_discount(r, 99999, 99999) == 0
    assert order_discount(r, 100000, 100000) == 10000
    assert order_discount(r, 500000, 500000) == 15000
    # threshold on gross, percent on net (after item discounts)
    assert order_discount(r, 100000, 80000) == 8000


def test_nth_visit_and_once_per_30_days():
    r = parse_rule({"id": "V", "type": "percent_off", "target": {"skus": ["a"]}, "percent": 10,
                    "conditions": {"nth_visit_in_month": 3, "once_per_customer_days": 30}})
    assert rejection_reason(r, PricingContext("c1", 2)) == "not_nth_visit"
    assert rejection_reason(r, PricingContext(None, 3)) == "requires_customer"
    assert rejection_reason(r, PricingContext("c1", 3, frozenset({"V"}))) == "already_redeemed_in_window"
    assert rejection_reason(r, PricingContext("c1", 3)) is None


def test_index_returns_only_relevant_rules():
    rules = parse_rule_set([
        {"id": "Y", "type": "percent_off", "target": {"skus": ["shirt"]}, "percent": 40},
        {"id": "Z", "type": "percent_off", "target": {"skus": ["socks"]}, "percent": 40},
        {"id": "C", "type": "fixed_off", "target": {"categories": ["accessories"]}, "amount_off": 100},
        {"id": "O", "type": "order_threshold", "min_subtotal": 1, "amount_off": 10},
    ])
    idx = RuleIndex(rules)
    assert [r.id for r in idx.unit_candidates(SHIRT_CAP)] == ["C", "Y"]
    assert [r.id for r in idx.order_level] == ["O"]