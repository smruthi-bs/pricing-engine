"""Price a cart: eligibility -> search -> line allocation -> trace.

Pure function of (cart, rule index, customer context, version). No I/O, so
the same inputs always give the same quote, and replay is just calling it
again with the stored version's index.
"""
from __future__ import annotations

from .index import RuleIndex
from .optimizer import Optimizer, rank
from .rules import Cart, PricingContext, generate_claims, order_discount, rejection_reason
from .spread import spread


def price_cart(cart: Cart, index: RuleIndex, ctx: PricingContext, version: int) -> dict:
    rejected: list[dict] = []
    unit_rules, order_rules = [], []
    for rule in [*index.unit_candidates(cart), *index.order_level]:
        reason = rejection_reason(rule, ctx)
        if reason:
            rejected.append({"rule": rule.id, "reason": reason})
        elif rule.is_order_level:
            order_rules.append(rule)
        else:
            unit_rules.append(rule)

    plan = Optimizer(cart, unit_rules, order_rules).solve()

    # ---- line-level discounts (exact, integer) ---------------------------
    line_ids = [ln.line_id for ln in cart.lines]
    line_disc = {lid: 0 for lid in line_ids}
    for claim in plan.claims:
        lids = [lid for lid, _ in claim.consumed]
        weights = [cart.line(lid).unit_price * n for lid, n in claim.consumed]
        for lid, amt in zip(lids, spread(claim.saving, weights)):
            line_disc[lid] += amt
    if plan.order_discount:
        nets = [cart.line(lid).unit_price * cart.line(lid).qty - line_disc[lid] for lid in line_ids]
        for lid, amt in zip(line_ids, spread(plan.order_discount, nets)):
            line_disc[lid] += amt

    lines = []
    for ln in cart.lines:
        gross = ln.unit_price * ln.qty
        lines.append({"line_id": ln.line_id, "sku": ln.sku, "gross": gross,
                      "discount": line_disc[ln.line_id], "net": gross - line_disc[ln.line_id]})

    # ---- trace -------------------------------------------------------------
    applied: dict[str, dict] = {}
    unit_counter: dict[str, int] = {}
    for claim in plan.claims:
        entry = applied.setdefault(claim.rule_id, {"rule": claim.rule_id, "units": [], "saving": 0})
        for lid, n in claim.consumed:
            sku = cart.line(lid).sku
            for _ in range(n):
                unit_counter[sku] = unit_counter.get(sku, 0) + 1
                entry["units"].append(f"{sku}#{unit_counter[sku]}")
        entry["saving"] += claim.saving
    if plan.order_rule:
        applied[plan.order_rule] = {"rule": plan.order_rule, "units": ["order"],
                                    "saving": plan.order_discount}

    full = {ln.line_id: ln.qty for ln in cart.lines}
    net_after_items = cart.subtotal - plan.item_discount
    used = plan.rule_ids()
    for rule in sorted([*unit_rules, *order_rules], key=rank):
        if rule.id in used:
            continue
        g = rule.exclusivity_group
        if g and g in plan.groups:
            reason = f"exclusive_with:{plan.groups[g]}"
        elif rule.is_order_level:
            reason = ("threshold_not_met" if cart.subtotal < rule.min_subtotal
                      else "worse_total" if order_discount(rule, cart.subtotal, net_after_items) else "no_saving")
        elif not generate_claims(rule, cart, full):
            reason = "no_matching_units"
        else:
            reason = "worse_total"
        rejected.append({"rule": rule.id, "reason": reason})

    total_discount = plan.item_discount + plan.order_discount
    assert sum(ln["discount"] for ln in lines) == total_discount, "line discounts must sum exactly"
    assert cart.subtotal - total_discount == plan.total

    return {
        "version": version,
        "subtotal": cart.subtotal,
        "item_discount": plan.item_discount,
        "order_discount": plan.order_discount,
        "total_discount": total_discount,
        "total": plan.total,
        "lines": lines,
        "trace": {
            "version": version,
            "applied": list(applied.values()),
            "rejected": sorted(rejected, key=lambda r: r["rule"]),
            "truncated": plan.truncated,
        },
    }
