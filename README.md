# Aptos P3: Promotion and Pricing Engine

Prices a cart at the **lowest valid total** under versioned JSON promotion rules, explains every
rule applied or rejected, splits discounts across lines to the exact paise, and enforces
once-per-30-days offers safely across replicas.

Design and reasoning: [`docs/design.md`](docs/design.md).

## Run it

Requirements: Docker (Docker Desktop on Windows/macOS). Python 3.10+ only for tests and harness.

```bash
docker compose up -d --build
docker compose ps          # app1 and app2 should be (healthy)
```

| Service | Address |
| --- | --- |
| nginx (round-robin over both replicas) | http://localhost:8088 |
| Replica app1 / app2 directly | http://localhost:8001 / http://localhost:8002 |
| Postgres | localhost:5433 (user/password `postgres`, db `pricing`) |

Busy ports or tuning, set before `docker compose up` (PowerShell: `$env:LB_PORT=9090`):

| Variable | Default | Meaning |
| --- | --- | --- |
| `LB_PORT` / `DB_PORT` | 8088 / 5433 | Host ports |
| `WORKERS` | 2 | Processes per replica |
| `DB_POOL` | 5 | DB connections per process (keep 2 × WORKERS × DB_POOL < 100) |
| `PRICING_MAX_NODES` | 400 | Search budget per quote (deterministic) |

Postgres is on host port 5433 because a locally installed Postgres often already owns 5432.

## Try it

```bash
curl -X POST localhost:8088/rulesets -H "Content-Type: application/json" -d '{"rules":[
  {"id":"X","type":"buy_x_get_y","buy":{"target":{"skus":["shirt"]},"qty":2},"get":{"target":{"skus":["cap"]},"qty":1}},
  {"id":"Y","type":"percent_off","target":{"skus":["shirt"]},"percent":40}]}'

curl -X POST localhost:8088/quotes -H "Content-Type: application/json" -d '{"customer_id":"c1","lines":[
  {"line_id":"L1","sku":"shirt","category":"apparel","unit_price":2000,"qty":2},
  {"line_id":"L2","sku":"cap","category":"accessories","unit_price":1000,"qty":1}]}'
# -> total 3400: Y on both shirts; X rejected as worse_total (greedy would pick X and charge 4000)
```

| Endpoint | Purpose |
| --- | --- |
| `POST /rulesets` | Publish a new immutable version (atomic) |
| `GET /rulesets/active` | Live version |
| `POST /quotes` | Price a cart (read-only) |
| `GET /quotes/{id}` / `GET /quotes/{id}/replay` | Fetch / reprice under its original version |
| `POST /orders` `{"quote_id"}` | Reserve once-per-N-days offers, create order (idempotent per quote) |
| `POST /orders/{id}/confirm` / `/cancel` | Make offers permanent / release them |
| `GET /health` | Health check |

Rule types: `percent_off`, `fixed_off`, `buy_x_get_y`, `bundle`, `order_threshold`, with optional
`priority`, `exclusivity_group`, and `conditions` (`nth_visit_in_month`, `once_per_customer_days`).
All money is integer minor units (paise). Examples: `harness/golden_carts.json`.

**Partial returns:** every quote line carries its own `discount` and `net`, and line discounts sum
exactly to the total discount. Refund for a returned line = that line's `net` (e.g. a 1,000 line
carrying 334 of an order discount refunds 666).

## Tests

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m pytest -q        # 89 tests; API tests need `docker compose up` (else skipped)
```

| Test file | Covers |
| --- | --- |
| `test_golden.py` | 40 hand-computed carts; 8 where greedy is wrong, plus proof greedy loses on them |
| `test_optimizer_vs_bruteforce.py` | Branch-and-bound equals exhaustive search on 300 random carts |
| `test_pricing.py` | Exclusivity, tie-breaks (1,000 identical runs), spread, conditions |
| `test_spread_properties.py` | Property-based (Hypothesis): exact sum, bounds, proportionality |
| `test_api.py` | Publish/replay, once-per-30-days flow, 200 concurrent redemptions → exactly 1 |

## Harness (against the running system)

```bash
python -m harness.check_invariants                      # 6 Definition-of-Done checks, exit 1 on failure
python -m harness.load --rps 200 --seconds 30 --publish-mid-load
```

`check_invariants`: golden carts via the API, same cart 1,000× → one result, exact line sums,
old quotes replay after a new version, 200 concurrent redemptions across both replicas → exactly
one discounted, same quote ordered 20× → one order. Last run: **6/6 pass**.

`load` reports client latency, server latency (`Server-Timing`) and pure pricing time
(`X-Price-Ms`), and checks version mixing, line sums and replay.

```bash
python -m harness.profile_pricing --save docs/profile.txt   # where pricing time goes (cProfile)
```

Harness contents: `generator.py` (seeded carts and 500-rule sets), `load.py`, `check_invariants.py`,
`profile_pricing.py`, `golden_carts.json`, `greedy.py` (naive baseline). **No mock services:** P3
calls no external systems (no payment provider etc.), so there is nothing to mock.

## Known limits

- **p95 under 50 ms at 200 rps is not met.** Pricing (pure Python search) is ~70% of server time:
  p50 22 ms / p95 74 ms on Linux, slower and erratic under Docker Desktop on Windows.
  Profile: `docs/profile.txt` (most time is leaf evaluation in the search). Next fixes: `docs/design.md`.
- Large adversarial carts can hit the search budget; the answer is the best found and flagged
  `truncated: true` in the trace.
- Order thresholds are checked on the gross subtotal (assumption, see design doc).
- Postgres is a single point of failure; no auth or rate limiting.
- Golden carts that need customer history (visit number, prior redemptions) run in pytest, not via the API checker.

## What I would do next with another week

1. Compile the optimizer's hot loop (Rust via PyO3 or Cython) and benchmark on Linux.
2. Precompute rule dominance at publish time to shrink the search.
3. Stackable promotions and branch/channel/date-scoped rules.
4. Rule simulation: "what would last week's orders cost under this draft?"
5. Per-rule metrics (applied / rejected counts, savings) and a Postgres read replica for quotes.

## Layout

```
app/engine/   pure pricing engine (no I/O)
app/store/    Postgres access
app/service.py, app/main.py
harness/      generator, load, invariant checker, golden carts, greedy baseline
tests/        unit, property-based and integration tests
docs/design.md
```
