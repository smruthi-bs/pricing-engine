"""Golden cart pack: 40 hand-computed carts, 8 of them adversarial for greedy."""
import json
from pathlib import Path

import pytest

from app.engine.index import RuleIndex
from app.engine.pricer import price_cart
from app.engine.rules import PricingContext, parse_cart, parse_rule_set
from harness.greedy import greedy_total

CASES = json.loads((Path(__file__).parent.parent / "harness" / "golden_carts.json").read_text())["cases"]


def _ctx(case):
    c = case.get("context", {})
    return PricingContext(c.get("customer_id"), c.get("visit_number_in_month"),
                          frozenset(c.get("redeemed_rule_ids", [])))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden_cart(case):
    rules = parse_rule_set(case["rules"])
    cart = parse_cart(case["cart"])
    q = price_cart(cart, RuleIndex(rules), _ctx(case), version=1)
    assert q["total"] == case["expected_total"], case["note"]
    if "expected_applied" in case:
        assert [a["rule"] for a in q["trace"]["applied"]] == case["expected_applied"]
    if "expected_line_discounts" in case:
        assert [ln["discount"] for ln in q["lines"]] == case["expected_line_discounts"]
    assert sum(ln["discount"] for ln in q["lines"]) == q["total_discount"]


def test_pack_has_40_carts_and_8_adversarial():
    assert len(CASES) == 40
    assert sum(c["greedy_wrong"] for c in CASES) == 8


@pytest.mark.parametrize("case", [c for c in CASES if c["greedy_wrong"]], ids=lambda c: c["name"])
def test_greedy_really_is_wrong_on_adversarial_carts(case):
    g = greedy_total(parse_cart(case["cart"]), parse_rule_set(case["rules"]), _ctx(case))
    assert g > case["expected_total"], f"greedy got {g}, should be worse than {case['expected_total']}"
