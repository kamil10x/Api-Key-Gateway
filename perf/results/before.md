# G-4 Performance Measurement (before)

- **Timestamp:** 2026-12-04T17:27:54+00:00
- **Target rate:** 200 rps (warmup `10s`, measure `60s`)
- **Baseline route:** `/healthz`
- **Protected route:** `/v1/quote`

| Route | Achieved RPS | p50 (ms) | p95 (ms) | p99 (ms) | Error % |
|---|---:|---:|---:|---:|---:|
| Baseline | 197.4 | 69.91 | 413.66 | 0.00 | 0.00% |
| Protected | 190.8 | 148.85 | 789.67 | 0.00 | 6.61% |
| **Overhead (Protected - Baseline)** | — | **+78.94** | **+376.02** | **+0.00** | — |

**G-4 Verdict:** `FAIL (>= 10 ms)`
