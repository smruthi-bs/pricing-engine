"""Load test: 30-line carts, 500 active rules, target rate, p95 report.

Open-loop: requests are SENT on schedule whether or not earlier ones have
returned, so a slow server shows up as latency instead of being hidden.
Uses asyncio (one thread), which keeps the generator itself cheap.

Reports two latencies:
  client  = what the caller saw (network + load balancer + queueing + app)
  server  = time inside the app, from the Server-Timing response header
  price   = time inside the pure pricing engine (X-Price-Ms); server - price = DB + HTTP
A big gap between them means the bottleneck is outside the application.

Optionally publishes a NEW rule-set version halfway through and checks that
no quote mixed rules from two versions and that old quotes replay exactly.

  python -m harness.load                          # 200 rps for 30 s via nginx
  python -m harness.load --rps 200 --seconds 30 --publish-mid-load
  python -m harness.load --urls http://localhost:8001,http://localhost:8002
"""
from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time

import httpx

from harness.generator import cart, rule_set


def percentile(sorted_ms: list[float], p: float) -> float:
    if not sorted_ms:
        return float("nan")
    k = min(len(sorted_ms) - 1, int(round(p / 100 * (len(sorted_ms) - 1))))
    return sorted_ms[k]


def server_ms(resp: httpx.Response) -> float | None:
    header = resp.headers.get("server-timing", "")
    if "dur=" in header:
        try:
            return float(header.split("dur=")[1].split(";")[0].split(",")[0])
        except ValueError:
            return None
    return None


async def run(urls: list[str], rps: int, seconds: int, publish_mid_load: bool, seed: int = 11) -> dict:
    limits = httpx.Limits(max_connections=512, max_keepalive_connections=512)
    async with httpx.AsyncClient(timeout=10, limits=limits) as client:
        v1 = (await client.post(f"{urls[0]}/rulesets", json={"rules": rule_set(prefix="A")})).json()["version"]
        print(f"published v{v1} (500 rules, ids A000..A499)", flush=True)

        rng = random.Random(seed)
        carts = [cart(rng) for _ in range(200)]
        total = rps * seconds
        results: list[tuple[float, float | None, dict]] = []
        errors: list[str] = []
        prices: list[float] = []
        published: dict[str, int] = {}

        async def one(i: int) -> None:
            body = {**carts[i % len(carts)], "customer_id": f"load-{i % 50}"}
            t0 = time.perf_counter()
            try:
                r = await client.post(f"{urls[i % len(urls)]}/quotes", json=body)
                ms = (time.perf_counter() - t0) * 1000
                if r.status_code != 201:
                    errors.append(f"{r.status_code} {r.text[:120]}")
                    return
                price = r.headers.get("x-price-ms")
                prices.append(float(price)) if price else None
                results.append((ms, server_ms(r), r.json()))
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        tasks = []
        start = time.perf_counter()
        for i in range(total):
            delay = start + i / rps - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            if publish_mid_load and i == total // 2:
                r = await client.post(f"{urls[-1]}/rulesets", json={"rules": rule_set(seed=4, prefix="B")})
                published["v2"] = r.json()["version"]
                print(f"published v{published['v2']} mid-load (ids B000..B499)", flush=True)
            tasks.append(asyncio.create_task(one(i)))
            if (i + 1) % max(1, total // 10) == 0:
                print(f"  sent {i + 1}/{total}, completed {len(results) + len(errors)}", flush=True)
        print("  all sent; waiting for in-flight requests...", flush=True)
        await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - start

        lat = sorted(ms for ms, _, _ in results)
        srv = sorted(s for _, s, _ in results if s is not None)
        report = {
            "requests": total, "ok": len(results), "errors": len(errors),
            "achieved_rps": round(len(results) / elapsed, 1),
            "client_p50_ms": round(percentile(lat, 50), 1),
            "client_p95_ms": round(percentile(lat, 95), 1),
            "client_p99_ms": round(percentile(lat, 99), 1),
            "server_p50_ms": round(percentile(srv, 50), 1),
            "server_p95_ms": round(percentile(srv, 95), 1),
            "price_p50_ms": round(percentile(sorted(prices), 50), 1),
            "price_p95_ms": round(percentile(sorted(prices), 95), 1),
            "truncated_quotes": sum(q["trace"]["truncated"] for _, _, q in results),
        }

        prefix_of = {v1: "A", published.get("v2"): "B"}
        mixed = bad_sum = 0
        for _, _, q in results:
            rules_used = [a["rule"] for a in q["trace"]["applied"]] + [x["rule"] for x in q["trace"]["rejected"]]
            want = prefix_of.get(q["version"], "?")
            if q["trace"]["version"] != q["version"] or any(not rid.startswith(want) for rid in rules_used):
                mixed += 1
            if sum(ln["discount"] for ln in q["lines"]) != q["total_discount"]:
                bad_sum += 1
        report["quotes_mixing_versions"] = mixed
        report["quotes_with_bad_line_sum"] = bad_sum

        if publish_mid_load:
            print("  replaying 200 old quotes...", flush=True)
            old = [q for _, _, q in results if q["version"] == v1]
            sample = random.Random(1).sample(old, min(200, len(old)))
            replays = await asyncio.gather(*(client.get(f"{urls[0]}/quotes/{q['quote_id']}/replay")
                                             for q in sample))
            report["old_quotes_replayed"] = len(sample)
            report["replay_mismatches"] = sum(not r.json()["matches"] for r in replays)
            report["versions_seen"] = sorted({q["version"] for _, _, q in results})
        if errors:
            report["first_errors"] = errors[:3]
        return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--urls", default="http://localhost:8088")
    ap.add_argument("--rps", type=int, default=200)
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--publish-mid-load", action="store_true")
    a = ap.parse_args()
    if sys.platform == "win32":
        # The default Proactor loop prints noisy tracebacks on closed sockets.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    report = asyncio.run(run(a.urls.split(","), a.rps, a.seconds, a.publish_mid_load))
    print()
    for k, v in report.items():
        print(f"{k:28} {v}")
    print(f"\nclient p95 under 50 ms: {'PASS' if report['client_p95_ms'] < 50 else 'FAIL'}")


if __name__ == "__main__":
    main()