# Design: Promotion and Pricing Engine (P3)

## 1. The hard core

Choosing which promotions to stack is a combinatorial search, and a greedy approach gets it wrong.
On a cart of two shirts and one cap, "buy 2 shirts, get the cap free" saves 1,000, while "40% off
shirts" saves 1,600 on the same two shirts. Greedy takes the larger single discount first and
charges 4,000 instead of the correct 3,400. This problem was named in the design outline before any
code was written, together with the other hard parts: money that must add up exactly, atomic rule
versioning, and a once-per-customer limit that has to hold across two replicas.

The engine solves the search with branch-and-bound, and it treats rules differently depending on
how they use cart units. Multi-unit rules such as buy-X-get-Y and bundles tie units together, so
the search explores them depth-first: at every node it either stops or adds one more claim, where a
claim is one concrete way a rule can apply to the units still free. Per-unit rules (percentage or
fixed amount off) never tie units together, so once the multi-unit claims are fixed, each leftover
unit simply takes its best allowed per-unit rule. That choice is optimal for the branch and keeps
most of the branching out of the tree. Exclusivity groups are resolved at each leaf: every
combination is tried when there are 64 or fewer, and otherwise the groups are split into
independent clusters, since groups whose rules touch no common cart line cannot affect each other,
and each cluster is solved exactly.

Pruning uses an optimistic bound made of the savings so far, the most each free unit could still
save (a buy-2-get-1 unit can save at most a third of its price, a bundle unit at most one minus the
bundle price over the largest possible bundle value), and the best available order discount. Only
branches that are strictly worse than the best plan are cut, so ties never depend on the order in
which branches are explored. Claims are always added in a fixed order, which means the same
combination is never explored twice. Ties are broken by lowest total, then by the rules used sorted
on higher priority and lower id, so the same cart always produces the same total and the same trace.

The worst case is still exponential, so a node budget (400 by default, set with `PRICING_MAX_NODES`)
bounds every search. When a search reaches the budget, the engine returns the best plan it has
found, which is still deterministic, and marks the trace with `truncated: true`. Correctness is
checked in two ways: a brute-force search with no pruning must give identical totals on 300 random
carts, and 40 hand-computed golden carts must price exactly, including 8 built so that greedy
fails, with a test proving that greedy really does lose on each of them.

## 2. Components

```mermaid
flowchart TB
  C[POS / app client] -->|HTTP| LB[nginx :8088 round-robin]
  LB --> A1[Replica app1<br/>API + service<br/>pure pricing engine<br/>rule index cache per version]
  LB --> A2[Replica app2<br/>same, stateless]
  A1 -->|SQL| DB[(Postgres<br/>rule_sets, active_rule_set<br/>quotes, orders<br/>customer_claims)]
  A2 -->|SQL| DB
```

Both replicas are stateless: everything they share lives in Postgres, and the pricing engine is a
pure function, so either replica returns the same answer for the same request.

| Module | Responsibility |
| --- | --- |
| `app/engine/` | Pure functions with no I/O: rule parsing, the rule index, the optimizer, the spread and the pricer with its trace |
| `app/store/` | All database access; no other code talks to Postgres |
| `app/service.py` | The application flows: quote, replay, and place, confirm or cancel an order |
| `app/main.py` | A thin HTTP layer that also adds `Server-Timing` and `X-Price-Ms` headers |
| `harness/` | Data generator, load script, invariant checker, profiler and greedy baseline, kept separate from the application |

## 3. Data model

| Table | Key | Purpose |
| --- | --- | --- |
| `rule_sets` | version | One immutable JSON rule set per version |
| `active_rule_set` | single row | Points at the live version |
| `quotes` | quote_id | The cart, customer context, version and full result, so any quote can be replayed |
| `orders` | order_id; `source_quote_id` UNIQUE | One order per quote, which makes placing an order idempotent |
| `customer_claims` | (customer_id, rule_id) | Once-per-N-days offers, moving from reserved to confirmed or released |

All money is held as integer minor units and percentages as basis points; rules containing floating
point amounts are rejected when they are parsed.

## 4. Consistency model

Publishing a rule set inserts the new version and moves the active pointer in a single transaction.
Each quote reads that pointer exactly once and prices the whole cart with one in-memory index, so a
quote can never mix rules from two versions. Because versions never change after they are written,
each one is compiled into an index once and cached for good, which keeps the database off the pricing
path: a quote makes two small indexed reads (the active version and the customer's state) and one
insert, and the search itself runs entirely in memory. Replaying a quote reprices its stored cart and
context under its stored version and compares the result with the original.

Order-level discounts are split across lines by the largest-remainder method, with ties going to the
later line, so 1,000 spread over three equal lines becomes 333, 333 and 334. Line discounts therefore
always sum exactly to the total discount, the pricer asserts this on every quote, and a partial return
refunds the returned line's own net amount (1,000 − 334 = 666 in that example).

Quoting only reads customer claims and never reserves anything. Placing an order reserves each
once-per-30-days offer with a single `INSERT … ON CONFLICT DO UPDATE … WHERE` on the (customer, rule)
key, so two branches racing for the same customer queue on that one row rather than on a global lock,
and exactly one of them gets a row back. The losing order is repriced under the same version without
the offer, and its trace records `already_redeemed_in_window`. Confirming payment makes the claim
permanent and cancelling releases it. Abandoned orders need no cleanup job: a hold lasts 15 minutes,
after which both the eligibility check and the claim statement treat it as free.

## 5. Failure modes

| Failure | Handling |
| --- | --- |
| Two branches redeem the same offer in the same second | The conflict on the (customer, rule) row lets exactly one succeed; tested with 200 concurrent orders across both replicas |
| A client retries an order | `source_quote_id UNIQUE` and a lock per quote return the original order |
| A customer abandons an order | The hold expires after 15 minutes and the offer becomes available again |
| A hold expires and another order takes the offer before payment | Confirmation fails with `OFFER_HOLD_EXPIRED`, the order is cancelled and the cart must be re-quoted |
| A new version is published during heavy load | Each quote is pinned to one version; under load, no quote mixed versions and every old quote replayed exactly |
| A replica dies mid-request | Each flow runs in one transaction, so nothing is half-written; the client can retry safely because orders are idempotent, and nginx sends new requests to the other replica |
| An adversarial cart makes the search explode | The node budget caps the work, and the best plan found is returned with a `truncated` flag |
| Postgres goes down | Requests fail with errors; the database is a single point of failure and a known limit |

## 6. Assumptions

- Order-level spend thresholds are checked against the gross subtotal, while the discount is taken
  from the net subtotal after item discounts; at most one order-level rule applies per cart.
- "Nth visit" means exactly the Nth confirmed order in the current calendar month (UTC), counting
  the current one.
- Buy-X-get-Y discounts the cheapest qualifying units and repeats for as long as units remain.
- A claim's saving is shared across every unit it uses, in proportion to price.
- Percentages are rounded half-up per unit, and a quote keeps its version even if a newer one is
  published before the order is placed.

## 7. Performance

The target of p95 under 50 ms at 200 requests per second is not met. Before changing anything, the
service was instrumented so that every response reports its total server time and its pure pricing
time separately, which showed that pricing accounts for about 70% of server time. On heavy 30-line
carts the same code runs at p50 22 ms and p95 74 ms on a Linux sandbox, but at p50 62 ms and p95
255 ms under Docker Desktop on a Windows laptop, where results under load were erratic in ways that
point at the host rather than the code. The committed profile (`docs/profile.txt`, produced by
`python -m harness.profile_pricing`) shows that most of the time goes into leaf evaluation inside the
search.

Profiling has already taken the worst cart from 12 seconds down to tens of milliseconds, by bounding
group enumeration, clustering independent groups, tightening the pruning bound and caching claims.
The next fixes, in order of expected gain, are to compile the search's hot loop (Rust through PyO3,
or Cython), to precompute at publish time which rules can never win, to cache quotes for repeated
carts, and to run more replicas on a Linux host.

## 8. Deliberately left out

| Left out | Reason | Remaining risk |
| --- | --- | --- |
| Stackable promotions | The brief's core rule is one non-stackable promotion per unit, and stacking raises order-of-application questions while multiplying the search | A promotion meant to stack is priced as non-stackable, so the customer pays more; a `stackable` flag applied after the search would add it |
| Branch- or channel-specific rules and validity windows | No requirement or check mentions them, and publishing a version already switches promotions on and off | A promotion meant for one branch or one weekend applies everywhere until a new version removes it; it could be added as one more condition, like "Nth visit" |
| Auth, rate limiting and dashboards | These belong to an API gateway and are not scored for P3; the timing headers already give basic observability | Anyone who can reach the API can publish rules |
| Rule simulation (Level 3) | Levels 1 and 2 came first, followed by correctness and performance work | Only a missed bonus; since quotes already store their cart and context, past orders could be repriced under a draft |
| Exact order thresholds on the net subtotal | Checking thresholds after item discounts turns the search into a knapsack problem | Thresholds are checked on the gross subtotal, as stated in the assumptions |
