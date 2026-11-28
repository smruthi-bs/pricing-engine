"""Promotion rules: data model, JSON parsing, eligibility, and claim generation.

Money is always integer minor units (paise). Percentages are stored as basis
points (40% -> 4000) so no float ever touches money.

A *claim* is one concrete way a rule could be applied to the units still free
in the cart: which units it consumes and how much it saves. The optimizer
(optimizer.py) searches over claims; this module only says what is possible.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterator

UNIT_RULE_TYPES = {"percent_off", "fixed_off", "buy_x_get_y", "bundle"}
ORDER_RULE_TYPES = {"order_threshold"}
RULE_TYPES = UNIT_RULE_TYPES | ORDER_RULE_TYPES

# Search bound: max distinct claims generated for one rule from one cart state.
# Documented in the design doc as a deliberate cap on combinatorial blow-up.
MAX_CLAIMS_PER_RULE = 256

BP_FULL = 10_000  # 100% in basis points


class RuleError(ValueError):
    """Raised when a rule or cart JSON is invalid."""


# ---------------------------------------------------------------- data model


@dataclass(frozen=True)
class Target:
    skus: frozenset[str] = frozenset()
    categories: frozenset[str] = frozenset()

    def matches(self, sku: str, category: str) -> bool:
        return sku in self.skus or category in self.categories


@dataclass(frozen=True)
class Component:
    target: Target | None  # None = "same set as the buy side" (buy_x_get_y only)
    qty: int


@dataclass(frozen=True)
class Conditions:
    nth_visit_in_month: int | None = None
    once_per_customer_days: int | None = None


@dataclass(frozen=True)
class Rule:
    id: str
    type: str
    priority: int = 0
    exclusivity_group: str | None = None
    # percent_off / fixed_off (per unit)
    target: Target | None = None
    percent_bp: int = 0
    amount_off: int = 0
    # buy_x_get_y
    buy: Component | None = None
    get: Component | None = None
    get_percent_bp: int = BP_FULL
    # bundle
    components: tuple[Component, ...] = ()
    bundle_price: int = 0
    # order_threshold
    min_subtotal: int = 0
    max_discount: int | None = None
    conditions: Conditions = Conditions()

    @property
    def is_order_level(self) -> bool:
        return self.type in ORDER_RULE_TYPES

    def targets(self) -> list[Target]:
        """Every target this rule looks at (used by the index)."""
        out = [self.target] if self.target else []
        for comp in (self.buy, self.get, *self.components):
            if comp is not None and comp.target is not None:
                out.append(comp.target)
        return out


@dataclass(frozen=True)
class Line:
    line_id: str
    sku: str
    category: str
    unit_price: int
    qty: int


@dataclass(frozen=True)
class Cart:
    lines: tuple[Line, ...]

    def line(self, line_id: str) -> Line:
        for ln in self.lines:
            if ln.line_id == line_id:
                return ln
        raise KeyError(line_id)

    @property
    def subtotal(self) -> int:
        return sum(ln.unit_price * ln.qty for ln in self.lines)


@dataclass(frozen=True)
class PricingContext:
    """Per-customer facts the caller supplies (looked up from the store)."""
    customer_id: str | None = None
    visit_number_in_month: int | None = None  # this visit, 1-based
    redeemed_rule_ids: frozenset[str] = frozenset()  # once-per-N-days rules already used


@dataclass(frozen=True, order=True)
class Claim:
    rule_id: str
    consumed: tuple[tuple[str, int], ...]  # (line_id, units), sorted by line_id
    saving: int


# ------------------------------------------------------------------- parsing


def _int(d: dict, key: str, *, minimum: int = 0, required: bool = True) -> int | None:
    if key not in d:
        if required:
            raise RuleError(f"missing '{key}'")
        return None
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, int):
        raise RuleError(f"'{key}' must be an integer (minor units), got {v!r}")
    if v < minimum:
        raise RuleError(f"'{key}' must be >= {minimum}")
    return v


def _percent_bp(d: dict, key: str) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise RuleError(f"'{key}' must be a number")
    try:
        bp = Decimal(str(v)) * 100
    except InvalidOperation:
        raise RuleError(f"'{key}' is not a number: {v!r}") from None
    if bp != bp.to_integral_value() or not (0 < bp <= BP_FULL):
        raise RuleError(f"'{key}' must be in (0, 100] with at most 2 decimals")
    return int(bp)


def _target(d: dict | None, *, required: bool = True) -> Target | None:
    if d is None:
        if required:
            raise RuleError("missing 'target'")
        return None
    skus = frozenset(d.get("skus", []))
    cats = frozenset(d.get("categories", []))
    if not skus and not cats:
        raise RuleError("target needs at least one sku or category")
    return Target(skus, cats)


def _component(d: dict | None, *, target_required: bool = True) -> Component:
    if not isinstance(d, dict):
        raise RuleError("component must be an object")
    return Component(_target(d.get("target"), required=target_required),
                     _int(d, "qty", minimum=1))


def parse_rule(d: dict) -> Rule:
    rid = d.get("id")
    if not isinstance(rid, str) or not rid:
        raise RuleError("rule 'id' must be a non-empty string")
    rtype = d.get("type")
    if rtype not in RULE_TYPES:
        raise RuleError(f"rule {rid}: unknown type {rtype!r}")
    try:
        cond = d.get("conditions") or {}
        common = dict(
            id=rid,
            type=rtype,
            priority=_int(d, "priority", minimum=-(10**6), required=False) or 0,
            exclusivity_group=d.get("exclusivity_group"),
            conditions=Conditions(
                nth_visit_in_month=_int(cond, "nth_visit_in_month", minimum=1, required=False),
                once_per_customer_days=_int(cond, "once_per_customer_days", minimum=1, required=False),
            ),
        )
        if rtype == "percent_off":
            return Rule(**common, target=_target(d.get("target")), percent_bp=_percent_bp(d, "percent"))
        if rtype == "fixed_off":
            return Rule(**common, target=_target(d.get("target")),
                        amount_off=_int(d, "amount_off", minimum=1))
        if rtype == "buy_x_get_y":
            get_pct = _percent_bp(d, "get_percent") if "get_percent" in d else BP_FULL
            return Rule(**common, buy=_component(d.get("buy")),
                        get=_component(d.get("get"), target_required=False),
                        get_percent_bp=get_pct)
        if rtype == "bundle":
            comps = d.get("components")
            if not isinstance(comps, list) or not comps:
                raise RuleError("bundle needs a non-empty 'components' list")
            return Rule(**common, components=tuple(_component(c) for c in comps),
                        bundle_price=_int(d, "bundle_price"))
        # order_threshold
        has_amt, has_pct = "amount_off" in d, "percent" in d
        if has_amt == has_pct:
            raise RuleError("order_threshold needs exactly one of 'amount_off' or 'percent'")
        return Rule(**common, min_subtotal=_int(d, "min_subtotal"),
                    amount_off=_int(d, "amount_off", minimum=1) if has_amt else 0,
                    percent_bp=_percent_bp(d, "percent") if has_pct else 0,
                    max_discount=_int(d, "max_discount", minimum=1, required=False))
    except RuleError as e:
        raise RuleError(f"rule {rid}: {e}") from None


def parse_rule_set(items: list[dict]) -> list[Rule]:
    rules = [parse_rule(d) for d in items]
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise RuleError("duplicate rule ids in rule set")
    return rules


def parse_cart(d: dict) -> Cart:
    lines = []
    for ln in d.get("lines", []):
        lid = ln.get("line_id")
        if not isinstance(lid, str) or not lid:
            raise RuleError("line_id must be a non-empty string")
        lines.append(Line(lid, str(ln["sku"]), str(ln.get("category", "")),
                          _int(ln, "unit_price"), _int(ln, "qty", minimum=1)))
    if len({ln.line_id for ln in lines}) != len(lines):
        raise RuleError("duplicate line_id in cart")
    return Cart(tuple(lines))


# --------------------------------------------------------------- eligibility


def rejection_reason(rule: Rule, ctx: PricingContext) -> str | None:
    """Return why a rule cannot apply to this customer, or None if it can."""
    c = rule.conditions
    if c.nth_visit_in_month is not None and ctx.visit_number_in_month != c.nth_visit_in_month:
        return "not_nth_visit"
    if c.once_per_customer_days is not None:
        if ctx.customer_id is None:
            return "requires_customer"
        if rule.id in ctx.redeemed_rule_ids:
            return "already_redeemed_in_window"
    return None


# ---------------------------------------------------------- claim generation


def _round_bp(amount: int, bp: int) -> int:
    """amount * bp / 10000, rounded half-up, integers only."""
    return (amount * bp + BP_FULL // 2) // BP_FULL


def _matching(cart: Cart, target: Target) -> list[tuple[str, int]]:
    """Lines matching a target as (line_id, unit_price), cheapest first. Cached per cart."""
    cache = cart.__dict__.get("_match_cache")
    if cache is None:
        cache = {}
        object.__setattr__(cart, "_match_cache", cache)  # frozen dataclass: cache only
    found = cache.get(target)  # by value: an id() can be reused after garbage collection
    if found is None:
        found = sorted(((ln.line_id, ln.unit_price) for ln in cart.lines
                        if target.matches(ln.sku, ln.category)), key=lambda p: (p[1], p[0]))
        cache[target] = found
    return found


def _pool(cart: Cart, remaining: dict[str, int], target: Target) -> list[tuple[str, int, int]]:
    """Free units matching target as (line_id, available, unit_price), cheapest first."""
    return [(lid, remaining[lid], price) for lid, price in _matching(cart, target)
            if remaining.get(lid, 0) > 0]


def rule_lines(rule: Rule, cart: Cart) -> tuple[str, ...]:
    """Every line any of the rule's targets can touch (claims depend only on these)."""
    return tuple(sorted({lid for t in rule.targets() for lid, _ in _matching(cart, t)}))


def _multisets(pool: list[tuple[str, int, int]], k: int) -> Iterator[dict[str, int]]:
    """Every way to pick k units from the pool (as line_id -> count)."""
    def rec(i: int, left: int, picked: dict[str, int]) -> Iterator[dict[str, int]]:
        if left == 0:
            yield dict(picked)
            return
        if i == len(pool):
            return
        lid, avail, _ = pool[i]
        for take in range(min(avail, left), -1, -1):
            if take:
                picked[lid] = take
            yield from rec(i + 1, left - take, picked)
            picked.pop(lid, None)
    yield from rec(0, k, {})


def _cheapest(pool: list[tuple[str, int, int]], k: int) -> dict[str, int] | None:
    picked, left = {}, k
    for lid, avail, _ in pool:  # pool is already cheapest-first
        take = min(avail, left)
        if take:
            picked[lid] = take
            left -= take
        if left == 0:
            return picked
    return None


def _minus(remaining: dict[str, int], used: dict[str, int]) -> dict[str, int]:
    return {lid: n - used.get(lid, 0) for lid, n in remaining.items()}


def _merge(*parts: dict[str, int]) -> tuple[tuple[str, int], ...]:
    total: dict[str, int] = {}
    for p in parts:
        for lid, n in p.items():
            total[lid] = total.get(lid, 0) + n
    return tuple(sorted(total.items()))


def _value(cart: Cart, units: dict[str, int]) -> int:
    return sum(cart.line(lid).unit_price * n for lid, n in units.items())


def generate_claims(rule: Rule, cart: Cart, remaining: dict[str, int]) -> list[Claim]:
    """All distinct ways `rule` can apply once to the free units in `remaining`.

    Returned sorted by (-saving, consumed) so the order is deterministic and
    the optimizer tries the most valuable option first.
    """
    if rule.is_order_level:
        return []
    claims: set[Claim] = set()

    def add(units: dict[str, int], saving: int) -> None:
        if saving > 0 and len(claims) < MAX_CLAIMS_PER_RULE:
            claims.add(Claim(rule.id, _merge(units), saving))

    if rule.type in ("percent_off", "fixed_off"):
        # One unit per claim; the optimizer may apply the rule again to more units.
        for lid, _, price in _pool(cart, remaining, rule.target):
            saving = (_round_bp(price, rule.percent_bp) if rule.type == "percent_off"
                      else min(rule.amount_off, price))
            add({lid: 1}, saving)

    elif rule.type == "buy_x_get_y":
        x, y = rule.buy.qty, rule.get.qty
        if rule.get.target is None:
            # Same set: pick x+y qualifying units, the cheapest y are discounted.
            for units in _multisets(_pool(cart, remaining, rule.buy.target), x + y):
                prices = sorted(p for lid, n in units.items()
                                for p in [cart.line(lid).unit_price] * n)
                add(units, _round_bp(sum(prices[:y]), rule.get_percent_bp))
        else:
            # Separate sets: pick the x buy units, then the cheapest y get units left.
            for buy_units in _multisets(_pool(cart, remaining, rule.buy.target), x):
                get_units = _cheapest(_pool(cart, _minus(remaining, buy_units), rule.get.target), y)
                if get_units is not None:
                    claims_units = {lid: n for lid, n in _merge(buy_units, get_units)}
                    add(claims_units, _round_bp(_value(cart, get_units), rule.get_percent_bp))

    elif rule.type == "bundle":
        def rec(i: int, rem: dict[str, int], used: dict[str, int]) -> None:
            if len(claims) >= MAX_CLAIMS_PER_RULE:
                return
            if i == len(rule.components):
                add(used, _value(cart, used) - rule.bundle_price)
                return
            comp = rule.components[i]
            for pick in _multisets(_pool(cart, rem, comp.target), comp.qty):
                rec(i + 1, _minus(rem, pick), dict(_merge(used, pick)))
        rec(0, dict(remaining), {})

    return sorted(claims, key=lambda c: (-c.saving, c.consumed))


def order_discount(rule: Rule, gross_subtotal: int, net_subtotal: int) -> int:
    """Discount from an order-level rule.

    The spend threshold is checked on the gross subtotal (before item
    discounts); the discount itself is taken from the net subtotal (after item
    discounts) and never exceeds it. See design doc, assumptions.
    """
    if gross_subtotal < rule.min_subtotal or net_subtotal <= 0:
        return 0
    d = rule.amount_off if rule.amount_off else _round_bp(net_subtotal, rule.percent_bp)
    if rule.max_discount is not None:
        d = min(d, rule.max_discount)
    return min(d, net_subtotal)