# Routing signals: single-agent

- **When:** 2026-12-23 05:03 UTC
- **Code:** `m6-done-44-g5ae4171`
- **Data:** 1 errors in 12 runs (a top-1 miss is an error), 4 scenarios

How well each signal predicts a miss: 0.5 is chance, 1.0 is perfect. The interval resamples whole scenarios.

> **Too few errors** (1) to choose a signal by: every interval is wide. Read this as a smoke test of the data, not a result.

| Signal | AUROC | 95% CI |
|---|---|---|
| hard failure | 0.50 | [0.50, 0.50] |
| inconclusive | 0.50 | [0.50, 0.50] |
| low top confidence | 0.50 | [0.32, 0.90] |
| small margin | 0.86 | [0.70, 1.00] |
| steps used | 0.82 | [0.77, 0.94] |
