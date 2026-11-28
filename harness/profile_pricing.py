"""Profile the pure pricing engine on load-test carts (no HTTP, no database).

Shows where pricing time goes, so a p95 miss comes with evidence and a fix.

  python -m harness.profile_pricing                     # 100 carts, print report
  python -m harness.profile_pricing --save docs/profile.txt
  python -m harness.profile_pricing --max-nodes 150     # compare search budgets
"""
from __future__ import annotations

import argparse
import cProfile
import io
import platform
import pstats
import random
import time

from app.engine import optimizer
from app.engine.index import RuleIndex
from app.engine.pricer import price_cart
from app.engine.rules import PricingContext, parse_cart, parse_rule_set
from harness.generator import cart, rule_set


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--carts", type=int, default=100)
    ap.add_argument("--max-nodes", type=int, default=None)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--save", default=None, help="also write the report to this file")
    a = ap.parse_args()

    if a.max_nodes is not None:
        optimizer.MAX_NODES = a.max_nodes
        optimizer.Optimizer.__init__.__defaults__ = (a.max_nodes,)
    index = RuleIndex(parse_rule_set(rule_set(prefix="A")))
    rng = random.Random(11)
    carts = [parse_cart(cart(rng)) for _ in range(a.carts)]
    ctx = PricingContext("profile", 1)

    times, truncated = [], 0
    prof = cProfile.Profile()
    for c in carts:
        t0 = time.perf_counter()
        prof.enable()
        q = price_cart(c, index, ctx, 1)
        prof.disable()
        times.append((time.perf_counter() - t0) * 1000)
        truncated += q["trace"]["truncated"]
    times.sort()

    out = io.StringIO()
    p = lambda s="": print(s, file=out)  # noqa: E731
    p(f"Pricing profile: {a.carts} carts x 30 lines, 500 rules "
      f"(node budget {optimizer.MAX_NODES}, {platform.system()} {platform.machine()}, "
      f"Python {platform.python_version()})")
    p(f"latency with profiler on: p50 {times[len(times) // 2]:.1f} ms, "
      f"p95 {times[int(len(times) * 0.95) - 1]:.1f} ms, max {times[-1]:.1f} ms; "
      f"truncated {truncated}/{a.carts}")
    p()
    p(f"Top {a.top} functions by cumulative time:")
    stats = pstats.Stats(prof, stream=out).strip_dirs().sort_stats("cumulative")
    stats.print_stats(a.top)
    report = out.getvalue()
    print(report)
    if a.save:
        with open(a.save, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"saved to {a.save}")


if __name__ == "__main__":
    main()
