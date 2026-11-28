"""Best-price search: branch-and-bound over multi-unit promotion claims.

Why not greedy: applying the biggest-looking discount first can lock units
into a worse promotion (2 shirts + cap: "buy 2 shirts get cap free" saves
1000, but 40% off each shirt saves 1600).

How the search is split:
  * Multi-unit rules (buy_x_get_y, bundle) couple units together, so they are
    searched with depth-first branch-and-bound.
  * Per-unit rules (percent_off, fixed_off) never couple units. Once the
    multi-unit claims are fixed, each leftover unit simply takes its best
    allowed per-unit rule, which is optimal for that leaf.
  * Exclusivity groups couple rules, so at each leaf we enumerate which rule
    (if any) each still-free group uses.
  * Order-level rules: the threshold is checked on the GROSS subtotal and the
    discount is computed on the subtotal after item discounts (design-doc
    assumption). At most one order-level rule applies.

Pruning: an optimistic bound (every free unit gets its best conceivable
saving, plus the best order discount). If even that cannot reach the best
total found so far, the branch is cut. Equal totals are NOT cut, so the
tie-break never depends on exploration order.

Tie-break (deterministic): lower total; then the plan whose rules sorted by
(higher priority, lower id) is lexicographically first; then the claims.

Search bound: MAX_NODES nodes and MAX_GROUP_COMBOS group combinations per
leaf. If either is hit, the best plan so far is returned and the trace says
`truncated: true`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import product

from .rules import Cart, Claim, Rule, generate_claims, order_discount

MULTI_TYPES = {"buy_x_get_y", "bundle"}
PER_UNIT_TYPES = {"percent_off", "fixed_off"}
MAX_NODES = 50_000
MAX_GROUP_COMBOS = 64


def rank(rule: Rule) -> tuple[int, str]:
    """Sort key: higher priority first, then lower id."""
    return (-rule.priority, rule.id)


@dataclass(frozen=True)
class Plan:
    total: int
    item_discount: int
    claims: tuple[Claim, ...]          # multi-unit claims, then per-unit claims
    order_rule: str | None
    order_discount: int
    groups: dict = field(default_factory=dict)  # exclusivity group -> rule id used
    truncated: bool = False

    def rule_ids(self) -> set[str]:
        ids = {c.rule_id for c in self.claims}
        if self.order_rule:
            ids.add(self.order_rule)
        return ids


class Optimizer:
    def __init__(self, cart: Cart, unit_rules: list[Rule], order_rules: list[Rule],
                 max_nodes: int = MAX_NODES):
        self.cart = cart
        self.max_nodes = max_nodes
        self.rules = {r.id: r for r in [*unit_rules, *order_rules]}
        self.multi = sorted((r for r in unit_rules if r.type in MULTI_TYPES), key=rank)
        self.per_unit = sorted((r for r in unit_rules if r.type in PER_UNIT_TYPES), key=rank)
        self.order = sorted(order_rules, key=rank)
        self.gross = cart.subtotal

        # Per-unit saving of each per-unit rule on each line (only where > 0).
        self.unit_saving: dict[str, dict[str, int]] = {}
        for r in self.per_unit:
            per_line = {}
            for ln in cart.lines:
                if r.target.matches(ln.sku, ln.category):
                    s = (min(r.amount_off, ln.unit_price) if r.type == "fixed_off"
                         else (ln.unit_price * r.percent_bp + 5_000) // 10_000)
                    if s > 0:
                        per_line[ln.line_id] = s
            self.unit_saving[r.id] = per_line

        # Optimistic per-unit cap for the bound.
        multi_lines = {ln.line_id for ln in cart.lines for r in self.multi
                       for t in r.targets() if t.matches(ln.sku, ln.category)}
        self.unit_cap = {}
        for ln in cart.lines:
            best_pu = max((self.unit_saving[r.id].get(ln.line_id, 0) for r in self.per_unit), default=0)
            self.unit_cap[ln.line_id] = ln.unit_price if ln.line_id in multi_lines else best_pu
        self.order_cap = max((order_discount(r, self.gross, self.gross) for r in self.order), default=0)

        # Leaf-level group structure.
        leaf_rules = [*self.per_unit, *self.order]
        self.ungrouped_leaf = [r for r in leaf_rules if not r.exclusivity_group]
        self.ungrouped_ids = {r.id for r in self.ungrouped_leaf}
        self.leaf_groups: dict[str, list[Rule]] = {}
        for r in leaf_rules:
            if r.exclusivity_group:
                self.leaf_groups.setdefault(r.exclusivity_group, []).append(r)

        # For each line: every per-unit option, best first (saving, priority, id).
        self.line_options: dict[str, list[tuple[int, Rule]]] = {}
        for ln in cart.lines:
            opts = [(self.unit_saving[r.id][ln.line_id], r) for r in self.per_unit
                    if ln.line_id in self.unit_saving[r.id]]
            opts.sort(key=lambda o: (-o[0], *rank(o[1])))
            self.line_options[ln.line_id] = opts

        self.best: Plan | None = None
        self.best_key = None
        self.nodes = 0
        self.truncated = False

    # ------------------------------------------------------------ search

    def solve(self) -> Plan:
        remaining = {ln.line_id: ln.qty for ln in self.cart.lines}
        self._dfs(0, remaining, 0, [], {}, (-1, ()))
        plan = self.best
        return Plan(plan.total, plan.item_discount, plan.claims, plan.order_rule,
                    plan.order_discount, plan.groups, self.truncated)

    def _bound(self, remaining: dict[str, int], savings: int) -> int:
        optimistic = sum(self.unit_cap[lid] * n for lid, n in remaining.items())
        return self.gross - savings - optimistic - self.order_cap

    def _dfs(self, start, remaining, savings, claims, groups, last_key):
        self.nodes += 1
        if self.nodes > self.max_nodes:
            self.truncated = True
            return
        # Option 1: stop adding multi-unit claims here.
        self._leaf(remaining, savings, claims, groups)
        # Option 2: add one more multi-unit claim. Claims are added in
        # non-decreasing (rule index, units) order so each combination is
        # explored once, not once per permutation.
        for j in range(start, len(self.multi)):
            rule = self.multi[j]
            g = rule.exclusivity_group
            if g and groups.get(g, rule.id) != rule.id:
                continue
            for claim in generate_claims(rule, self.cart, remaining):
                key = (j, claim.consumed)
                if key < last_key:
                    continue
                new_rem = dict(remaining)
                for lid, n in claim.consumed:
                    new_rem[lid] -= n
                new_sav = savings + claim.saving
                if self.best is not None and self._bound(new_rem, new_sav) > self.best.total:
                    continue  # cannot beat (or tie) the best plan: prune
                new_groups = {**groups, g: rule.id} if g else groups
                self._dfs(j, new_rem, new_sav, [*claims, claim], new_groups, key)
                if self.truncated:
                    return

    def _leaf(self, remaining, multi_savings, multi_claims, groups):
        if self.best is not None and self._bound(remaining, multi_savings) > self.best.total:
            return  # even the optimistic finish loses: skip this leaf
        # Only groups that are still free AND have a rule that can save something here.
        free = [g for g in sorted(self.leaf_groups) if g not in groups
                and any(self._relevant(r, remaining) for r in self.leaf_groups[g])]
        options = [[None, *(r for r in sorted(self.leaf_groups[g], key=rank)
                            if self._relevant(r, remaining))] for g in free]

        n_combos = 1
        for opts in options:
            n_combos *= len(opts)
        if n_combos <= MAX_GROUP_COMBOS:
            for combo in product(*options):  # exact: try every combination
                self._evaluate(remaining, multi_savings, multi_claims, groups, free, combo)
            return

        # Too many combinations: deterministic local search (coordinate descent).
        # Start with nothing chosen, then repeatedly let each group switch to its
        # best option given the others, until a full pass changes nothing.
        self.truncated = True  # result is best found, not proven optimal
        combo = [None] * len(free)
        for _ in range(5):
            changed = False
            for i, opts in enumerate(options):
                best_opt, best_key = combo[i], None
                for opt in opts:
                    trial = [*combo[:i], opt, *combo[i + 1:]]
                    k = self._evaluate(remaining, multi_savings, multi_claims, groups, free, trial)
                    if best_key is None or k < best_key:
                        best_opt, best_key = opt, k
                if best_opt is not combo[i]:
                    combo[i], changed = best_opt, True
            if not changed:
                break

    def _relevant(self, rule: Rule, remaining) -> bool:
        if rule.is_order_level:
            return self.order_cap > 0 and order_discount(rule, self.gross, self.gross) > 0
        return any(remaining[lid] for lid in self.unit_saving[rule.id])

    def _evaluate(self, remaining, multi_savings, multi_claims, groups, free, combo):
        chosen = {r.id for r in combo if r is not None}
        allowed_ids = self.ungrouped_ids | chosen
        picks = []  # (line_id, n, saving_per_unit, rule)
        item = multi_savings
        for ln in self.cart.lines:
            n = remaining[ln.line_id]
            if n == 0:
                continue
            # line_options is pre-sorted best-first: first allowed rule wins.
            for s, rule in self.line_options[ln.line_id]:
                if rule.id in allowed_ids:
                    picks.append((ln.line_id, n, s, rule))
                    item += s * n
                    break

        net = self.gross - item
        order_choice = None
        for r in self.order:
            if r.id in allowed_ids:
                d = order_discount(r, self.gross, net)
                if d > 0 and (order_choice is None or (-d, *rank(r)) < (-order_choice[1], *rank(order_choice[0]))):
                    order_choice = (r, d)
        o_rule, o_disc = order_choice if order_choice else (None, 0)

        total = net - o_disc
        if self.best is not None and total > self.best.total:
            return (total,)  # strictly worse: no need to build the full plan
        claims = [*multi_claims, *(Claim(r.id, ((lid, n),), s * n) for lid, n, s, r in picks)]

        # Only keep groups whose rule actually applied (for exclusivity traces).
        used = {c.rule_id for c in claims} | ({o_rule.id} if o_rule else set())
        all_groups = {**groups, **{g: r.id for g, r in zip(free, combo) if r}}
        plan = Plan(net - o_disc, item, tuple(claims), o_rule.id if o_rule else None, o_disc,
                    {g: rid for g, rid in all_groups.items() if rid in used})
        key = (plan.total,
               tuple(sorted(rank(self.rules[rid]) for rid in plan.rule_ids())),
               tuple((c.rule_id, c.consumed) for c in plan.claims))
        if self.best_key is None or key < self.best_key:
            self.best, self.best_key = plan, key
        return key
