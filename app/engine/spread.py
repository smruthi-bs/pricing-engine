"""Exact split of an integer amount across weighted lines (largest remainder).

Guarantees: results are integers, they sum to exactly `amount`, and no line
gets more than its weight when amount <= sum(weights). Ties in the remainder
go to the LATER line, so 1000 over three equal lines is [333, 333, 334].
"""
from __future__ import annotations


def spread(amount: int, weights: list[int]) -> list[int]:
    if amount < 0 or any(w < 0 for w in weights):
        raise ValueError("amount and weights must be non-negative")
    if not weights:
        if amount:
            raise ValueError("cannot spread a non-zero amount over no lines")
        return []
    total_w = sum(weights)
    if total_w == 0:
        # Nothing to weight by: put it all on the last line (deterministic).
        return [0] * (len(weights) - 1) + [amount]

    shares = [amount * w // total_w for w in weights]
    leftover = amount - sum(shares)
    # Largest fractional remainder first; equal remainders -> later line first.
    order = sorted(range(len(weights)),
                   key=lambda i: (-(amount * weights[i] % total_w), -i))
    for i in order[:leftover]:
        shares[i] += 1
    return shares
