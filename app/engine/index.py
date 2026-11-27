"""Compile a rule set into an index so pricing only looks at relevant rules.

With 500 active rules, most have nothing to do with a given cart. The index
maps sku -> rules and category -> rules once per published version, so a
quote touches only the rules whose targets appear in the cart. No database
access happens here: the index lives in memory per rule-set version.
"""
from __future__ import annotations

from collections import defaultdict

from .rules import Cart, Rule


class RuleIndex:
    def __init__(self, rules: list[Rule]):
        self.rules: dict[str, Rule] = {r.id: r for r in rules}
        self._by_sku: dict[str, set[str]] = defaultdict(set)
        self._by_category: dict[str, set[str]] = defaultdict(set)
        self.order_level: list[Rule] = sorted(
            (r for r in rules if r.is_order_level), key=lambda r: r.id)
        for r in rules:
            for t in r.targets():
                for sku in t.skus:
                    self._by_sku[sku].add(r.id)
                for cat in t.categories:
                    self._by_category[cat].add(r.id)

    def unit_candidates(self, cart: Cart) -> list[Rule]:
        """Unit-level rules that touch at least one line in the cart, sorted by id.

        This is a necessary condition only (a bundle may still be missing a
        component); claim generation does the exact check.
        """
        ids: set[str] = set()
        for ln in cart.lines:
            ids |= self._by_sku.get(ln.sku, set())
            ids |= self._by_category.get(ln.category, set())
        return [self.rules[i] for i in sorted(ids)]
