# Design: Promotion and Pricing Engine (P3)

<!-- FACT SHEET: rewrite every paragraph in your own words before submitting. -->

## 1. The hard core

Best-price stacking is a combinatorial search. Greedy (biggest discount first) is wrong:
2 shirts + 1 cap, "buy 2 shirts get the cap free" saves 1,000 but "40% off shirts" saves 1,600
on the same shirts. Everything else (versioning, exact money, customer limits) must also hold
across two replicas.

**Approach.** Branch-and-bound over *multi-unit* claims (buy X get Y, bundles). Per-unit rules
(% / fixed off) never couple units, so at each leaf every leftover unit takes its best allowed
per-unit rule, which is optimal for that leaf. Exclusivity groups are chosen at the leaf:
exhaustively when ≤ 64 combinations, otherwise split into independent clusters (groups whose
rules touch no common cart line cannot affect each other) and each cluster solved exactly.

- **Pruning:** optimistic bound = savings so far + each free unit's largest possible saving
  (a buy-2-get-1 unit at most 1/3, a bundle unit at most 1 − price ÷ max bundle value) + best
  order discount. Only *strictly* worse branches are cut, so ties never depend on search order.
- **No duplicate branches:** claims are added in non-decreasing (rule, units) order.
- **Tie-break:** lowest total → rules sorted by (higher priority, lower id) → claims.
- **Cost bound:** a node budget (default 400, `PRICING_MAX_NODES`). Past it the best plan found
  is returned, still deterministic, and the trace says `truncated: true`.
- **Proof it works:** brute force with no pruning matches on 300 random carts; 40 hand-computed
  golden carts (8 adversarial for greedy, with a test proving greedy loses on them).

## 2. Components

```mermaid
flowchart TB
  C[POS / app client] -->|HTTP| LB[nginx :8088 round-robin]
  LB --> A1[Replica app1<br/>API + service<br/>pure pricing engine<br/>rule index cache per version]
  LB --> A2[Replica app2<br/>same, stateless]
  A1 -->|SQL| DB[(Postgres<br/>rule_sets, active_rule_set<br/>quotes, orders<br/>customer_claims)]
  A2 -->|SQL| DB
```

| Module | Role |
| --- | --- |
| `app/engine/` | Pure functions, no I/O: rule parsing, index, optimizer, spread, pricer + trace |
| `app/store/` | The only code that talks to Postgres |
| `app/service.py` | Flows: quote, replay, place / confirm / cancel order |
| `app/main.py` | Thin HTTP layer; `Server-Timing` and `X-Price-Ms` headers |
| `harness/` | Generator, load script, invariant checker, greedy baseline (outside the app) |

## 3. Data model

| Table | Key | Purpose |
| --- | --- | --- |
| `rule_sets` | version | Immutable JSON rule set per version |
| `active_rule_set` | single row | Pointer to the live version |
| `quotes` | quote_id | Cart, customer context, version and full result, for replay |
| `orders` | order_id; `source_quote_id` UNIQUE | One order per quote (idempotent) |
| `customer_claims` | (customer_id, rule_id) | Once-per-N-days offers: reserved → confirmed / released |

Money is integer minor units everywhere; percentages are basis points; floats are rejected.

## 4. Consistency model

- **Publish is atomic:** insert version N and move the pointer in one transaction. A quote reads
  the pointer once, then prices with one in-memory index, so it cannot mix versions.
- **Pricing never touches the DB:** compiled indexes are cached per version (versions never change).
  A quote does two small indexed reads (active version, customer state) and one insert.
- **Replay:** reprice the stored cart + context under the stored version and compare.
- **Exact spread:** largest remainder, ties to the later line (1,000 over three lines → 333/333/334),
  so line discounts always sum to the total and partial returns refund correctly.
- **Once per 30 days:** quoting is read-only. Placing an order *reserves* the claim with one
  `INSERT … ON CONFLICT DO UPDATE … WHERE` on (customer, rule): two branches serialize on that one
  row, not a global lock, and exactly one gets a row back. The loser is repriced under the same
  version without the offer (trace: `already_redeemed_in_window`). Confirm makes it permanent;
  cancel releases it; an abandoned hold expires after 15 minutes with no cleanup job.

## 5. Failure modes

| Failure | Handling |
| --- | --- |
| Two branches redeem the same offer in the same second | Row-level conflict on (customer, rule); exactly one wins (tested: 200 concurrent, 2 replicas) |
| Order placed twice (retry) | `source_quote_id UNIQUE` + advisory lock per quote → same order returned |
| Order abandoned | Hold expires (15 min); treated as free by both the eligibility read and the claim |
| Hold expired and offer taken before payment | Confirm fails with `OFFER_HOLD_EXPIRED`; order cancelled; re-quote |
| New version published mid-load | Each quote pins one version; tested: 0 quotes mixed, old quotes replay exactly |
| Replica dies mid-request | Every flow is one transaction: nothing half-written; the client retries (orders are idempotent per quote) and nginx sends new requests to the other replica |
| Search explodes on an adversarial cart | Node budget; best-found answer, flagged `truncated` |
| Postgres down | Requests fail with errors; single point of failure (known limit) |

## 6. Assumptions

- Order-level spend thresholds are checked on the **gross** subtotal; the discount is taken from
  the net subtotal after item discounts. At most one order-level rule applies.
- "Nth visit" = exactly the Nth confirmed order this calendar month (UTC), counting this one.
- Buy X get Y: the cheapest Y qualifying units are discounted; it repeats while units remain.
- A claim's saving is split across all units it used, weighted by price.
- Percentages round half-up per unit. A quote honours its version even if a newer one is published.

## 7. Performance

Pricing is ~70% of server time. Same code: Linux 2-vCPU sandbox p50 22 ms / p95 74 ms (engine);
on my Windows laptop under Docker Desktop p50 62 ms / p95 255 ms at 10 rps, with erratic results
under load. **p95 under 50 ms at 200 rps is not met.** Profile-driven fixes already made:
12 s → tens of ms (group enumeration, clustering, tighter bounds, claim cache).
The committed profile (`docs/profile.txt`, `python -m harness.profile_pricing`) shows most time in
leaf evaluation (`_evaluate`, `_leaf_decomposed`) inside the search.
Next fixes: compiled hot loop (Rust/Cython), rule dominance precomputed at publish, quote cache,
more replicas on a Linux host.

## 8. Deliberately left out

Stackable promotions; branch/channel-specific rules and validity windows; auth and rate limiting;
rule simulation on past orders (Level 3); exact handling of order thresholds on net subtotal
(a knapsack problem).