"""Open-loop RPS and closed-loop concurrency throughput client for WildChat Prefill sweeps."""

import argparse
import asyncio
import hashlib
import json
import math
import random
import statistics
import time
from collections import defaultdict
from pathlib import Path

import aiohttp


def request_body(prompt, model):
    payload = {
        "model": model,
        "prompt": prompt,
        "max_tokens": 1,
        "temperature": 0,
        "ignore_eos": True,
        "add_special_tokens": False,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    return json.dumps(payload, separators=(",", ":")).encode()


def load_dataset(workload, model):
    raw_bytes = workload.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    rows = []
    for line in raw_bytes.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        prompt = row.pop("prompt")
        if len(prompt) != row["prompt_tokens"]:
            raise ValueError(f"Unexpected prompt length for {row['id']}")
        row["body"] = request_body(prompt, model)
        rows.append(row)
    if not rows:
        raise ValueError(f"Empty workload: {workload}")
    if all("priority" in row for row in rows):
        rows.sort(key=lambda row: row["priority"])
    return rows, digest


class Router:
    """Route requests across one or more endpoints without static skew."""

    def __init__(self, urls, policy):
        self.urls = list(urls)
        self.policy = policy
        self.inflight_tokens = {url: 0 for url in self.urls}
        self.inflight_reqs = {url: 0 for url in self.urls}
        self.dispatched = {url: 0 for url in self.urls}
        self._rr = 0

    def acquire(self, input_tokens):
        if len(self.urls) == 1:
            url = self.urls[0]
        elif self.policy == "round-robin":
            url = self.urls[self._rr % len(self.urls)]
            self._rr += 1
        elif self.policy == "least-inflight-reqs":
            url = min(
                self.urls,
                key=lambda u: (self.inflight_reqs[u], self.inflight_tokens[u], self.dispatched[u]),
            )
        else:  # least-inflight-tokens
            url = min(
                self.urls,
                key=lambda u: (self.inflight_tokens[u], self.inflight_reqs[u], self.dispatched[u]),
            )
        self.inflight_tokens[url] += input_tokens
        self.inflight_reqs[url] += 1
        self.dispatched[url] += 1
        return url

    def release(self, url, input_tokens):
        self.inflight_tokens[url] -= input_tokens
        self.inflight_reqs[url] -= 1

    def total_inflight(self):
        return sum(self.inflight_reqs.values())


async def send_one(client, router, row, dispatch_index, cycle, record_fn):
    input_tokens = row["prompt_tokens"]
    url = router.acquire(input_tokens)
    dispatch_id = f"{row['id']}-c{cycle}-i{dispatch_index}"
    start = time.monotonic()
    reply = {
        "dispatch_index": dispatch_index,
        "id": dispatch_id,
        "source_id": row["id"],
        "endpoint": url,
        "input_tokens": input_tokens,
        "inflight_at_send": router.total_inflight(),
        "send_monotonic": start,
        "send_wall_time": time.time(),
    }
    done = False
    usage = None
    try:
        headers = {"Content-Type": "application/json", "X-Request-Id": dispatch_id}
        async with client.post(url, data=row["body"], headers=headers) as response:
            reply["http_status"] = response.status
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}: {(await response.text())[:500]}")
            if "text/event-stream" not in response.headers.get("Content-Type", ""):
                raise RuntimeError(f"Expected event stream: {(await response.text())[:500]}")
            async for line in response.content:
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    done = True
                    break
                event = json.loads(payload)
                if "error" in event:
                    raise RuntimeError(str(event["error"])[:500])
                if event.get("usage") is not None:
                    usage = event["usage"]
                for choice in event.get("choices") or ():
                    if "ttft_s" not in reply and (
                        choice.get("text") or choice.get("finish_reason") == "length"
                    ):
                        reply["ttft_s"] = time.monotonic() - start
                if usage is not None:
                    reply["server_input_tokens"] = usage["prompt_tokens"]
                    reply["output_tokens"] = usage["completion_tokens"]
        if not done or "ttft_s" not in reply or usage is None:
            raise RuntimeError("Missing first token, usage, or completed stream")
        if reply["server_input_tokens"] != input_tokens or reply["output_tokens"] != 1:
            raise RuntimeError(f"Unexpected token counts: {usage}")
        reply["status"] = "ok"
    except Exception as exc:
        reply["status"] = "error"
        reply["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        router.release(url, input_tokens)
    reply["completed_monotonic"] = time.monotonic()
    record_fn(reply)
    return reply


def percentile(values, p):
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    idx = (len(ordered) - 1) * p / 100.0
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


def summarize_results(args, digest, results):
    ok = [r for r in results if r["status"] == "ok"]
    failed = len(results) - len(ok)
    if not results:
        raise RuntimeError("No requests were sent")

    by_send = sorted(results, key=lambda r: r["send_monotonic"])
    first_send = by_send[0]["send_monotonic"]
    last_send = by_send[-1]["send_monotonic"]
    last_done = max(r["completed_monotonic"] for r in results)
    send_span = last_send - first_send
    total_elapsed = max(last_done - first_send, 1e-9)

    ok_ttft_ms = [r["ttft_s"] * 1000.0 for r in ok]
    full_metrics = {
        "sent": len(results),
        "completed": len(ok),
        "failed": failed,
        "send_span_s": send_span,
        "duration_s": total_elapsed,
        "offered_rps": (len(results) - 1) / send_span if send_span > 0 else None,
        "achieved_rps": len(ok) / total_elapsed,
        "achieved_input_tok_s": sum(r["input_tokens"] for r in ok) / total_elapsed,
        "mean_ttft_ms": statistics.fmean(ok_ttft_ms) if ok_ttft_ms else None,
        "median_ttft_ms": statistics.median(ok_ttft_ms) if ok_ttft_ms else None,
        "p95_ttft_ms": percentile(ok_ttft_ms, 95),
        "p99_ttft_ms": percentile(ok_ttft_ms, 99),
        "max_inflight": max(r["inflight_at_send"] for r in results),
        "inflight_at_last_send": sum(r["completed_monotonic"] > last_send for r in results),
    }

    # Steady-state window trims initial ramp-up (and initial response latency) and final drain.
    steady = None
    trim = args.steady_trim
    if send_span > 0 and len(ok) >= 10 and 0.0 <= trim < 0.45:
        first_done = min(r["completed_monotonic"] for r in ok)
        ws = max(first_send + trim * send_span, first_done)
        we = first_send + (1.0 - trim) * send_span
        w_dur = we - ws
        if w_dur > 0:
            sent_in_w = [r for r in ok if ws <= r["send_monotonic"] < we]
            done_in_w = [r for r in ok if ws <= r["completed_monotonic"] < we]
            inflight_start = sum(
                r["send_monotonic"] < ws <= r["completed_monotonic"] for r in results
            )
            inflight_end = sum(
                r["send_monotonic"] < we <= r["completed_monotonic"] for r in results
            )
            inflight_growth = inflight_end - inflight_start
            w_ttft_ms = [r["ttft_s"] * 1000.0 for r in sent_in_w]
            achieved_rps = len(done_in_w) / w_dur
            steady = {
                "window_s": w_dur,
                "trim_fraction": trim,
                "sent_completed_ok": len(sent_in_w),
                "completed_in_window": len(done_in_w),
                "offered_rps": len(sent_in_w) / w_dur,
                "achieved_rps": achieved_rps,
                "achieved_input_tok_s": sum(r["input_tokens"] for r in done_in_w) / w_dur,
                "mean_ttft_ms": statistics.fmean(w_ttft_ms) if w_ttft_ms else None,
                "median_ttft_ms": statistics.median(w_ttft_ms) if w_ttft_ms else None,
                "p95_ttft_ms": percentile(w_ttft_ms, 95),
                "p99_ttft_ms": percentile(w_ttft_ms, 99),
                "inflight_start": inflight_start,
                "inflight_end": inflight_end,
                "inflight_growth": inflight_growth,
                "backlog_growth_rps": inflight_growth / w_dur,
            }

    stable = failed == 0
    if args.mode == "rps" and steady is not None:
        rate_ok = abs(steady["achieved_rps"] - args.rps) / args.rps <= 0.05
        backlog_ok = steady["inflight_growth"] <= max(10, 0.10 * max(1, steady["sent_completed_ok"]))
        stable = stable and rate_ok and backlog_ok

    by_ep = defaultdict(list)
    for r in results:
        by_ep[r["endpoint"]].append(r)
    endpoints_summary = {}
    for ep, rows in sorted(by_ep.items()):
        ep_ok = [r for r in rows if r["status"] == "ok"]
        ep_ttft = [r["ttft_s"] * 1000.0 for r in ep_ok]
        endpoints_summary[ep] = {
            "sent": len(rows),
            "completed": len(ep_ok),
            "failed": len(rows) - len(ep_ok),
            "total_input_tokens": sum(r["input_tokens"] for r in ep_ok),
            "mean_input_tokens": statistics.fmean(r["input_tokens"] for r in ep_ok) if ep_ok else None,
            "mean_ttft_ms": statistics.fmean(ep_ttft) if ep_ttft else None,
            "p95_ttft_ms": percentile(ep_ttft, 95),
        }

    return {
        "mode": args.mode,
        "target_rps": args.rps if args.mode == "rps" else None,
        "arrival": args.arrival if args.mode == "rps" else None,
        "target_concurrency": args.concurrency if args.mode == "concurrency" else None,
        "routing": args.routing,
        "workload_sha256": digest,
        "stable": stable,
        "full": full_metrics,
        "steady": steady,
        "endpoints": endpoints_summary,
    }


async def run_rps_mode(args, rows, router, client, record_fn):
    planned = max(args.min_requests, int(round(args.rps * args.duration)))
    if args.max_requests > 0:
        planned = min(planned, args.max_requests)
    rng = random.Random(args.seed)
    period = 1.0 / args.rps
    tasks = []
    start = time.monotonic()
    next_send = start
    for idx in range(planned):
        if idx > 0:
            if args.arrival == "poisson":
                next_send += rng.expovariate(args.rps)
            else:
                next_send = start + idx * period
        delay = next_send - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        row = rows[idx % len(rows)]
        cycle = idx // len(rows)
        tasks.append(asyncio.create_task(send_one(client, router, row, idx, cycle, record_fn)))
    return await asyncio.gather(*tasks)


async def run_concurrency_mode(args, rows, router, client, record_fn):
    deadline = time.monotonic() + args.duration
    next_idx = 0
    results = []

    async def worker():
        nonlocal next_idx
        while True:
            if args.max_requests > 0 and next_idx >= args.max_requests:
                return
            if time.monotonic() >= deadline and next_idx >= args.min_requests:
                return
            idx = next_idx
            next_idx += 1
            row = rows[idx % len(rows)]
            cycle = idx // len(rows)
            reply = await send_one(client, router, row, idx, cycle, record_fn)
            results.append(reply)

    workers = [asyncio.create_task(worker()) for _ in range(args.concurrency)]
    await asyncio.gather(*workers)
    return results


async def run(args):
    rows, digest = load_dataset(args.workload, args.model)
    urls = [ep.rstrip("/") + "/v1/completions" for ep in args.endpoint]
    router = Router(urls, args.routing)
    args.out.mkdir(parents=True, exist_ok=False)

    with (args.out / "requests.jsonl").open("x", encoding="utf-8", buffering=1) as stream:
        def record_fn(reply):
            stream.write(json.dumps(reply, ensure_ascii=False) + "\n")

        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0),
            timeout=aiohttp.ClientTimeout(total=args.timeout),
            trust_env=False,
        ) as client:
            if args.mode == "rps":
                results = await run_rps_mode(args, rows, router, client, record_fn)
            else:
                results = await run_concurrency_mode(args, rows, router, client, record_fn)

    summary = summarize_results(args, digest, results)
    serialized = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    (args.out / "summary.json").write_text(serialized, encoding="utf-8")
    print(serialized, end="")
    if summary["full"]["failed"] > 0:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("rps", "concurrency"), required=True)
    parser.add_argument("--rps", type=float, help="Target arrival rate in req/s (--mode rps)")
    parser.add_argument("--arrival", choices=("fixed", "poisson"), default="fixed")
    parser.add_argument("--concurrency", type=int, help="In-flight concurrency (--mode concurrency)")
    parser.add_argument("--endpoint", action="append", required=True)
    parser.add_argument(
        "--routing",
        choices=("least-inflight-tokens", "least-inflight-reqs", "round-robin"),
        default="least-inflight-tokens",
    )
    parser.add_argument("--workload", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default="dsv4")
    parser.add_argument("--duration", type=float, default=240.0)
    parser.add_argument("--min-requests", type=int, default=300)
    parser.add_argument("--max-requests", type=int, default=0)
    parser.add_argument("--steady-trim", type=float, default=0.15)
    parser.add_argument("--seed", type=int, default=20261210)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    if args.mode == "rps" and (args.rps is None or args.rps <= 0):
        parser.error("--rps must be > 0 in rps mode")
    if args.mode == "concurrency" and (args.concurrency is None or args.concurrency <= 0):
        parser.error("--concurrency must be > 0 in concurrency mode")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
