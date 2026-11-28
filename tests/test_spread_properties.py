"""Property-based tests for the exact-sum discount spread (Hypothesis).

Instead of hand-picked examples, Hypothesis generates thousands of inputs
(and shrinks any failure to the smallest one) to check properties that must
hold for EVERY input:

  1. integers that sum exactly to the amount
  2. no line gets more than its weight (a discount never exceeds a line)
  3. proportional: each share is within 1 minor unit of the exact share
  4. deterministic: same input, same output
  5. ties go to the later line (1000 over three equal lines -> 333, 333, 334)
"""
from fractions import Fraction

from hypothesis import given, settings
from hypothesis import strategies as st

from app.engine.spread import spread

weights_st = st.lists(st.integers(min_value=0, max_value=1_000_000), min_size=1, max_size=40)


@st.composite
def amount_and_weights(draw):
    weights = draw(weights_st)
    total = sum(weights)
    amount = draw(st.integers(min_value=0, max_value=total if total else 10_000))
    return amount, weights


@settings(max_examples=2000)
@given(amount_and_weights())
def test_shares_sum_exactly(case):
    amount, weights = case
    shares = spread(amount, weights)
    assert sum(shares) == amount
    assert all(isinstance(s, int) and s >= 0 for s in shares)


@settings(max_examples=2000)
@given(amount_and_weights())
def test_no_line_gets_more_than_its_weight(case):
    amount, weights = case
    if sum(weights) == 0:
        return  # nothing to weight by: documented "all on the last line" case
    assert all(s <= w for s, w in zip(spread(amount, weights), weights))


@settings(max_examples=2000)
@given(amount_and_weights())
def test_each_share_within_one_unit_of_exact(case):
    amount, weights = case
    total = sum(weights)
    if total == 0:
        return
    for s, w in zip(spread(amount, weights), weights):
        exact = Fraction(amount * w, total)
        assert abs(s - exact) < 1


@given(amount_and_weights())
def test_deterministic(case):
    amount, weights = case
    assert spread(amount, weights) == spread(amount, list(weights))


@given(st.integers(min_value=1, max_value=50), st.integers(min_value=1, max_value=10_000))
def test_equal_weights_remainder_goes_to_last_lines(n, w):
    amount = n * w - 1 if n * w > 1 else 0
    shares = spread(amount, [w] * n)
    assert sorted(shares) == shares  # extra units sit on the later lines
    assert max(shares) - min(shares) <= 1
