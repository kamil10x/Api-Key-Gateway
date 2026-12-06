"""Run the G-4 200 rps k6 benchmark (3 alternating pairs) inside the Compose network.

cmd:
  set ADMIN_TOKEN=<value from .env>
  python scripts\\run_g4.py --label before
  python scripts\\run_g4.py --label after
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import statistics
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
PERF_DIR = Path("perf")
RESULTS_DIR = PERF_DIR / "results"


def _compose_network() -> str:
    """Detect the Docker network attached to the compose nginx container."""
    cid = subprocess.run(
        ["docker", "compose", "ps", "-q", "nginx"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if not cid:
        raise SystemExit("nginx container not running (run docker compose up -d)")
    net = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}",
            cid,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return net


def _create_bench_key() -> str:
    if not ADMIN_TOKEN:
        raise SystemExit("Set ADMIN_TOKEN before running.")
    admin = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    suffix = uuid.uuid4().hex[:8]
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        plan = client.post(
            "/admin/plans",
            headers=admin,
            json={
                "name": f"g4-{suffix}",
                "rate_limit_per_second": 10_000,
                "burst": 10_000,
                "monthly_quota": 5_000_000,
            },
        )
        plan.raise_for_status()
        org = client.post(
            "/admin/orgs",
            headers=admin,
            json={"name": f"g4-{suffix}", "plan_id": plan.json()["id"]},
        )
        org.raise_for_status()
        key = client.post(f"/admin/orgs/{org.json()['id']}/keys", headers=admin, json={})
        key.raise_for_status()
        return str(key.json()["api_key"])


def _run_k6(
    *,
    network: str,
    name: str,
    target_path: str,
    api_key: str,
    rate: int,
    warmup: str,
    duration: str,
) -> dict[str, Any]:
    summary_file = RESULTS_DIR / f"_{name}_summary.json"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        network,
        "-v",
        f"{PERF_DIR.resolve()}:/perf",
        "-e",
        "BASE_URL=http://nginx:80",
        "-e",
        f"TARGET_PATH={target_path}",
        "-e",
        f"API_KEY={api_key}",
        "-e",
        f"RATE={rate}",
        "-e",
        f"WARMUP={warmup}",
        "-e",
        f"DURATION={duration}",
        "grafana/k6:latest",
        "run",
        "--summary-export",
        f"/perf/results/_{name}_summary.json",
        "/perf/k6_200rps.js",
    ]
    print(
        f"\n>>> Running k6 [{name}] {target_path} @ {rate} rps "
        f"(warmup={warmup}, measure={duration}, net={network})"
    )
    proc = subprocess.run(cmd, check=False)
    if proc.returncode not in (0, 99):
        raise SystemExit(f"k6 failed with exit code {proc.returncode}")
    data: dict[str, Any] = json.loads(summary_file.read_text(encoding="utf-8"))
    summary_file.unlink(missing_ok=True)
    return data


def _parse_seconds(dur: str) -> float:
    dur = dur.strip().lower()
    if dur.endswith("m"):
        return float(dur[:-1]) * 60.0
    if dur.endswith("s"):
        return float(dur[:-1])
    return float(dur)


def _extract(summary: dict[str, Any], measure_seconds: float) -> dict[str, float]:
    m = summary["metrics"]
    dur = m["http_req_duration{phase:measure}"]
    reqs = m["http_reqs{phase:measure}"]
    failed = m["http_req_failed{phase:measure}"]
    dropped = m.get("dropped_iterations", {}).get("count", 0)
    return {
        "p50": float(dur["med"]),
        "p95": float(dur["p(95)"]),
        "p99": float(dur["p(99)"]),
        "rps": float(reqs["count"]) / measure_seconds,
        "err_pct": float(failed["value"]) * 100.0,
        "dropped": float(dropped),
        "s200": float(m.get("status_200", {}).get("count", 0)),
        "s429": float(m.get("status_429", {}).get("count", 0)),
        "s503": float(m.get("status_503", {}).get("count", 0)),
        "sother": float(m.get("status_other", {}).get("count", 0)),
    }


def _median_stats(runs: list[dict[str, float]]) -> dict[str, float]:
    keys = runs[0].keys()
    return {k: statistics.median(r[k] for r in runs) for k in keys}


def _row(label: str, s: dict[str, float]) -> str:
    codes = f"200:{int(s['s200'])} 429:{int(s['s429'])} 503:{int(s['s503'])} oth:{int(s['sother'])}"
    return (
        f"| {label} | {s['rps']:.1f} | {s['p50']:.2f} | {s['p95']:.2f} | "
        f"{s['p99']:.2f} | {s['err_pct']:.2f}% | {int(s['dropped'])} | `{codes}` |\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="after", help="Output filename stem")
    parser.add_argument("--baseline-path", default="/v1/quote/baseline")
    parser.add_argument("--protected-path", default="/v1/quote")
    parser.add_argument("--rate", type=int, default=200)
    parser.add_argument("--warmup", default="10s")
    parser.add_argument("--duration", default="60s")
    parser.add_argument("--pairs", type=int, default=3)
    args = parser.parse_args()

    network = _compose_network()
    api_key = _create_bench_key()
    measure_s = _parse_seconds(args.duration)

    base_runs: list[dict[str, float]] = []
    prot_runs: list[dict[str, float]] = []
    pair_lines: list[str] = []

    for i in range(1, args.pairs + 1):
        b = _extract(
            _run_k6(
                network=network,
                name=f"base_{i}",
                target_path=args.baseline_path,
                api_key="",
                rate=args.rate,
                warmup=args.warmup,
                duration=args.duration,
            ),
            measure_s,
        )
        p = _extract(
            _run_k6(
                network=network,
                name=f"prot_{i}",
                target_path=args.protected_path,
                api_key=api_key,
                rate=args.rate,
                warmup=args.warmup,
                duration=args.duration,
            ),
            measure_s,
        )
        base_runs.append(b)
        prot_runs.append(p)
        pair_lines.append(_row(f"Pair {i} Baseline", b))
        pair_lines.append(_row(f"Pair {i} Protected", p))

    b_med = _median_stats(base_runs)
    p_med = _median_stats(prot_runs)
    d50 = p_med["p50"] - b_med["p50"]
    d95 = p_med["p95"] - b_med["p95"]
    d99 = p_med["p99"] - b_med["p99"]
    verdict = "PASS (< 10 ms)" if d95 < 10.0 else "FAIL (>= 10 ms)"
    stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")

    header = (
        "| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |\n"
        "|---|---:|---:|---:|---:|---:|---:|---|\n"
    )
    delta_row = (
        f"| **Median Overhead (Prot - Base)** | — | **{d50:+.2f}** | "
        f"**{d95:+.2f}** | **{d99:+.2f}** | — | — | — |\n"
    )

    report = (
        f"# G-4 Performance Measurement ({args.label})\n\n"
        f"- **Timestamp:** {stamp}\n"
        f"- **Network:** `{network}` -> `http://nginx:80`\n"
        f"- **Target rate:** {args.rate} rps (warmup `{args.warmup}`, "
        f"measure `{args.duration}`, {args.pairs} alternating pairs)\n"
        f"- **Baseline route:** `{args.baseline_path}`\n"
        f"- **Protected route:** `{args.protected_path}`\n\n"
        "## Median Summary\n\n"
        f"{header}"
        f"{_row('Baseline (median)', b_med)}"
        f"{_row('Protected (median)', p_med)}"
        f"{delta_row}\n"
        f"**G-4 Verdict:** `{verdict}`\n\n"
        "## Individual Pairs\n\n"
        f"{header}" + "".join(pair_lines)
    )

    out = RESULTS_DIR / f"{args.label}.md"
    out.write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"Saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
