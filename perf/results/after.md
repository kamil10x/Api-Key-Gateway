# G-4 Performance Measurement (after)

- **Timestamp:** 2026-12-04T17:37:23+00:00
- **Target rate:** 200 rps (warmup `10s`, measure `60s`)
- **Baseline route:** `/healthz`
- **Protected route:** `/v1/quote`

| Route | Achieved RPS | p50 (ms) | p95 (ms) | p99 (ms) | Error % |
|---|---:|---:|---:|---:|---:|
| Baseline | 199.1 | 12.36 | 189.55 | 0.00 | 0.00% |
| Protected | 196.8 | 40.99 | 569.25 | 0.00 | 1.36% |
| **Overhead (Protected - Baseline)** | — | **+28.63** | **+379.70** | **+0.00** | — |

**G-4 Verdict:** `FAIL (>= 10 ms)`
