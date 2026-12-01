"""Benchmark streamed OpenAI-compatible chat completions through the gateway."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4


@dataclass
class Result:
    error: str | None = None
    ttft: float | None = None
    tokens: int | None = None


def sse_events(response):
    data = []
    for raw_line in response:
        line = raw_line.rstrip(b"\r\n")
        if not line:
            if data:
                yield b"\n".join(data)
                data.clear()
        elif line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))


def stream(request, timeout):
    start = time.perf_counter()
    ttft = None
    finish_reason = None
    tokens = None
    try:
        with urlopen(request, timeout=timeout) as response:
            if response.headers.get_content_type() != "text/event-stream":
                return Result(error="unexpected_content_type")
            for data in sse_events(response):
                if data.strip() == b"[DONE]":
                    if ttft is None or finish_reason not in {"stop", "length"}:
                        return Result(error="incomplete_generation")
                    return Result(ttft=ttft, tokens=tokens)

                event = json.loads(data)
                if not isinstance(event, dict):
                    return Result(error="invalid_stream")
                if "error" in event:
                    return Result(error="stream_error")

                usage = event.get("usage") or {}
                count = usage.get("completion_tokens")
                if type(count) is int and count > 0:
                    tokens = count

                for choice in event.get("choices", []):
                    delta = choice.get("delta") or {}
                    if ttft is None and any(
                        delta.get(key) for key in ("content", "reasoning_content", "reasoning")
                    ):
                        ttft = time.perf_counter() - start
                    if choice.get("finish_reason") is not None:
                        finish_reason = choice["finish_reason"]
    except HTTPError as error:
        error.close()
        return Result(error=f"http_{error.code}")
    except (TimeoutError, URLError, OSError, HTTPException) as error:
        reason = getattr(error, "reason", error)
        return Result(error="timeout" if isinstance(reason, TimeoutError) else "transport_error")
    except (ValueError, AttributeError, TypeError):
        return Result(error="invalid_stream")
    return Result(error="truncated_stream")


def run(args):
    payload = json.dumps({
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "temperature": 0,
        "max_tokens": args.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }).encode()

    def request_once(_):
        request = Request(args.url, payload, {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        })
        return stream(request, args.timeout)

    started_ns = time.time_ns()
    clock_start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        results = list(executor.map(request_once, range(args.requests)))
    elapsed = time.perf_counter() - clock_start
    ended_ns = time.time_ns()

    errors = Counter(result.error for result in results if result.error)
    completed = [result for result in results if result.error is None]
    ttfts = sorted(result.ttft for result in completed)
    missing_usage = sum(result.tokens is None for result in completed)
    tokens = None if missing_usage else sum(result.tokens for result in completed)
    metrics = {
        "completion_ratio": len(completed) / len(results),
        "completions_per_second": len(completed) / elapsed,
        "ttft_p95_seconds": ttfts[math.ceil(0.95 * len(ttfts)) - 1] if ttfts else None,
        "output_tokens_per_second": tokens / elapsed if tokens is not None else None,
    }
    run_id = uuid4().hex
    query = urlencode({
        "from": started_ns // 1_000_000 - 15_000,
        "to": ended_ns // 1_000_000 + 15_000,
        "var-run_id": run_id,
    })
    summary = {
        "run_id": run_id,
        "started_at": datetime.fromtimestamp(started_ns / 1e9, timezone.utc).isoformat(),
        "ended_at": datetime.fromtimestamp(ended_ns / 1e9, timezone.utc).isoformat(),
        "duration_seconds": elapsed,
        "model": args.model,
        "concurrency": args.concurrency,
        "max_tokens": args.max_tokens,
        "attempted": len(results),
        "completed": len(completed),
        "errors": dict(errors),
        "completion_tokens": tokens,
        "completed_without_usage": missing_usage,
        **metrics,
    }
    if args.prometheus:
        summary["grafana_url"] = f"{args.grafana_url.rstrip('/')}/d/inference-lab/inference-lab?{query}"
    print(json.dumps(summary, indent=2), flush=True)
    if args.prometheus:
        try:
            publish(args.prometheus, run_id, ended_ns, metrics)
        except (OSError, HTTPException, ValueError) as error:
            print(f"Could not publish benchmark metrics: {error}", file=sys.stderr)
            return True
    return bool(errors or missing_usage)


def publish(prometheus, run_id, timestamp_ns, metrics):
    measurements = [
        {
            "name": f"inference_benchmark_{name}",
            "gauge": {"dataPoints": [{
                "attributes": [{"key": "run_id", "value": {"stringValue": run_id}}],
                "timeUnixNano": str(timestamp_ns),
                "asDouble": value,
            }]},
        }
        for name, value in metrics.items()
        if value is not None
    ]
    payload = {"resourceMetrics": [{"scopeMetrics": [{"metrics": measurements}]}]}
    request = Request(
        f"{prometheus.rstrip('/')}/api/v1/otlp/v1/metrics",
        json.dumps(payload).encode(),
        {"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=10) as response:
        body = response.read()
        if body and json.loads(body).get("partialSuccess", {}).get("rejectedDataPoints"):
            raise ValueError("Prometheus rejected benchmark data points")


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/v1/chat/completions")
    parser.add_argument("--model", default="lab")
    parser.add_argument("--requests", type=positive_int, default=48)
    parser.add_argument("--concurrency", type=positive_int, default=8)
    parser.add_argument("--max-tokens", type=positive_int, default=96)
    parser.add_argument("--timeout", type=positive_int, default=180, help="socket timeout in seconds")
    parser.add_argument("--prompt", default="Write a numbered list of 40 ways to save energy at home.")
    parser.add_argument("--prometheus", help="Prometheus base URL with its OTLP receiver enabled")
    parser.add_argument("--grafana-url", default="http://127.0.0.1:3000")
    args = parser.parse_args()
    if args.concurrency > args.requests:
        parser.error("--concurrency must be at most --requests")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
