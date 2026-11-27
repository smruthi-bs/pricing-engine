# Design: Promotion and Pricing Engine (P3)

## 1. The hard core (named before coding)
- Best-price stacking is a combinatorial search. Greedy is wrong
  (2 shirts + cap: 'buy 2 get cap free' = 4000 vs '40% off shirts' = 3400).
  Plan: index rules by SKU/category, then branch-and-bound with an optimistic bound,
  deterministic tie-break (priority, then rule ID), and a node/time cap.
- Exact discount spread: largest-remainder in integer minor units, ties to last line.
- Versioned rule sets: immutable versions, one atomic 'active version' pointer; quotes store version; replay reprices under it.
- Once-per-30-days limit across replicas: claim reserved atomically in Postgres at redemption, released/expired if order abandoned.

## 2. Assumptions
TBD

## 3. Component diagram
TBD

## 4. Data model
TBD

## 5. Consistency model
TBD

## 6. Failure modes and handling
TBD

## 7. Deliberately left out
TBD
