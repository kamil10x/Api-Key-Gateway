"""Run the G-4 200 rps k6 benchmark (baseline vs protected) and save results.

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
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8080")
DOCKER_BASE_URL = os.environ.get("DOCKER_BASE_URL", "http://host.docker.internal:8080")
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
PERF_DIR = Path("perf")
RESULTS_DIR = PERF_DIR / "results"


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
                "monthly_quota": 1_000_000,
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
        "-v",
        f"{PERF_DIR.resolve()}:/perf",
        "-e",
        f"BASE_URL={DOCKER_BASE_URL}",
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
        f"(warmup={warmup}, measure={duration})"
    )
    proc = subprocess.run(cmd, check=False)
    if proc.returncode not in (0, 99):  # 99 = threshold crossed, summary still written
        raise SystemExit(f"k6 failed with exit code {proc.returncode}")
    data: dict[str, Any] = json.loads(summary_file.read_text(encoding="utf-8"))
    summary_file.unlink(missing_ok=True)
    return data


def _extract(summary: dict[str, Any]) -> dict[str, float]:
    m = summary["metrics"]
    dur = m.get("http_req_duration{phase:measure}") or m["http_req_duration"]
    reqs = m.get("http_reqs{phase:measure}") or m["http_reqs"]
    failed = m.get("http_req_failed{phase:measure}") or m["http_req_failed"]
    return {
        "p50": float(dur["med"]),
        "p95": float(dur["p(95)"]),
        "p99": float(dur.get("p(99)", 0.0)),
        "avg": float(dur["avg"]),
        "rps": float(reqs["rate"]),
        "err_pct": float(failed["value"]) * 100.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="before", help="Output filename stem (before / after)")
    parser.add_argument("--baseline-path", default="/v1/quote/baseline")
    parser.add_argument("--protected-path", default="/v1/quote")
    parser.add_argument("--rate", type=int, default=200)
    parser.add_argument("--warmup", default="10s")
    parser.add_argument("--duration", default="60s")
    args = parser.parse_args()

    api_key = _create_bench_key()
    base = _extract(
        _run_k6(
            name="baseline",
            target_path=args.baseline_path,
            api_key="",
            rate=args.rate,
            warmup=args.warmup,
            duration=args.duration,
        )
    )
    prot = _extract(
        _run_k6(
            name="protected",
            target_path=args.protected_path,
            api_key=api_key,
            rate=args.rate,
            warmup=args.warmup,
            duration=args.duration,
        )
    )

    delta_p50 = prot["p50"] - base["p50"]
    delta_p95 = prot["p95"] - base["p95"]
    delta_p99 = prot["p99"] - base["p99"]
    verdict = "PASS (< 10 ms)" if delta_p95 < 10.0 else "FAIL (>= 10 ms)"
    stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")

    base_row = (
        f"| Baseline | {base['rps']:.1f} | {base['p50']:.2f} | "
        f"{base['p95']:.2f} | {base['p99']:.2f} | {base['err_pct']:.2f}% |\n"
    )
    prot_row = (
        f"| Protected | {prot['rps']:.1f} | {prot['p50']:.2f} | "
        f"{prot['p95']:.2f} | {prot['p99']:.2f} | {prot['err_pct']:.2f}% |\n"
    )
    delta_row = (
        f"| **Overhead (Protected - Baseline)** | — | **{delta_p50:+.2f}** | "
        f"**{delta_p95:+.2f}** | **{delta_p99:+.2f}** | — |\n\n"
    )

    report = (
        f"# G-4 Performance Measurement ({args.label})\n\n"
        f"- **Timestamp:** {stamp}\n"
        f"- **Target rate:** {args.rate} rps (warmup `{args.warmup}`, measure `{args.duration}`)\n"
        f"- **Baseline route:** `{args.baseline_path}`\n"
        f"- **Protected route:** `{args.protected_path}`\n\n"
        "| Route | Achieved RPS | p50 (ms) | p95 (ms) | p99 (ms) | Error % |\n"
        "|---|---:|---:|---:|---:|---:|\n"
        f"{base_row}{prot_row}{delta_row}"
        f"**G-4 Verdict:** `{verdict}`\n"
    )

    out = RESULTS_DIR / f"{args.label}.md"
    out.write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"Saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
