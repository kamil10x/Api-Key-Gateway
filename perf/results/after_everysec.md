# G-4 Performance Measurement (after_everysec)

- **Timestamp:** 2026-12-05T15:51:56+00:00
- **Network:** `api-key-gateway_default` -> `http://nginx:80`
- **Target rate:** 200 rps (warmup `10s`, measure `60s`, 1 alternating pairs)
- **Baseline route:** `/v1/quote/baseline`
- **Protected route:** `/v1/quote`

## Median Summary

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline (median) | 200.0 | 2.81 | 3.60 | 4.35 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Protected (median) | 200.0 | 5.91 | 7.52 | 11.50 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| **Median Overhead (Prot - Base)** | — | **+3.10** | **+3.91** | **+7.15** | — | — | — |

**G-4 Verdict:** `PASS (< 10 ms)`

## Individual Pairs

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Pair 1 Baseline | 200.0 | 2.81 | 3.60 | 4.35 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 1 Protected | 200.0 | 5.91 | 7.52 | 11.50 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
