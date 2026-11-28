"""Naive greedy baseline, used only to prove the golden 'greedy is wrong' carts
really are adversarial. Not used by the application.

Greedy: repeatedly take the single claim with the biggest saving (any rule,
respecting exclusivity groups already taken), then the best order rule.
"""
from app.engine.rules import Cart, PricingContext, Rule, generate_claims, order_discount, rejection_reason


def greedy_total(cart: Cart, rules: list[Rule], ctx: PricingContext) -> int:
    rules = [r for r in rules if rejection_reason(r, ctx) is None]
    remaining = {ln.line_id: ln.qty for ln in cart.lines}
    groups: dict[str, str] = {}
    saving = 0
    while True:
        best = None
        for r in rules:
            if r.is_order_level:
                continue
            g = r.exclusivity_group
            if g and groups.get(g, r.id) != r.id:
                continue
            for c in generate_claims(r, cart, remaining):
                if best is None or c.saving > best[1].saving:
                    best = (r, c)
        if best is None:
            break
        r, c = best
        for lid, n in c.consumed:
            remaining[lid] -= n
        saving += c.saving
        if r.exclusivity_group:
            groups[r.exclusivity_group] = r.id
    net = cart.subtotal - saving
    order = max((order_discount(r, cart.subtotal, net) for r in rules if r.is_order_level
                 and (not r.exclusivity_group or groups.get(r.exclusivity_group, r.id) == r.id)), default=0)
    return net - order
