# RE2: classical baselines on the root-cause service

Code `m6-done-14-g3f11033`. 270 cases from RCAEval (Hugging Face `phamquiluan/RCAEval` at `8b6c06a7`), metrics only: 10 minutes either side of inject time, prepared as RCAEval's `main.py`. Random floor seed 0. 95% bootstrap CIs over cases. A case scores at k when its root-cause service is in the method's top k services.

BARO's low AC@1 on Online Boutique and Sock Shop next to its AC@3 has one cause: `redis_diskio` and `session-db_diskio` are zero most of the time, so their IQR is 0, RCAEval treats that as a scale of 1, and their raw byte counts top the ranking. Neither is ever a root cause here. RCAEval's own code does the same, and its published BARO numbers for Train Ticket are reproduced exactly below, so this is left as is.

## By system

| System | Method | Cases | AC@1 | AC@3 | Avg@5 |
|---|---|---|---|---|---|
| Online Boutique | baro | 90 | 0.14 [0.08, 0.22] | 0.88 [0.81, 0.94] | 0.74 [0.69, 0.79] |
| Online Boutique | nsigma | 90 | 0.79 [0.70, 0.87] | 0.94 [0.89, 0.99] | 0.91 [0.86, 0.95] |
| Online Boutique | random | 90 | 0.10 [0.04, 0.17] | 0.23 [0.16, 0.32] | 0.26 [0.19, 0.33] |
| Sock Shop | baro | 90 | 0.07 [0.02, 0.12] | 0.96 [0.91, 0.99] | 0.76 [0.73, 0.79] |
| Sock Shop | nsigma | 90 | 0.86 [0.78, 0.92] | 0.96 [0.91, 0.99] | 0.94 [0.91, 0.98] |
| Sock Shop | random | 90 | 0.17 [0.09, 0.24] | 0.38 [0.28, 0.48] | 0.39 [0.31, 0.47] |
| Train Ticket | baro | 90 | 0.67 [0.57, 0.77] | 0.82 [0.74, 0.90] | 0.80 [0.72, 0.87] |
| Train Ticket | nsigma | 90 | 0.76 [0.66, 0.83] | 0.83 [0.76, 0.91] | 0.83 [0.76, 0.90] |
| Train Ticket | random | 90 | 0.04 [0.01, 0.09] | 0.08 [0.02, 0.13] | 0.08 [0.03, 0.13] |

## Avg@5 by fault

Each cell is 15 cases (5 services, 3 repetitions each), too few for a useful CI.

| System | Method | cpu | mem | disk | socket | delay | loss |
|---|---|---|---|---|---|---|---|
| Online Boutique | baro | 0.64 | 0.87 | 0.81 | 0.67 | 0.67 | 0.80 |
| Online Boutique | nsigma | 0.83 | 0.99 | 0.99 | 0.87 | 0.89 | 0.91 |
| Online Boutique | random | 0.19 | 0.19 | 0.20 | 0.36 | 0.28 | 0.32 |
| Sock Shop | baro | 0.80 | 0.83 | 0.77 | 0.71 | 0.68 | 0.80 |
| Sock Shop | nsigma | 1.00 | 0.99 | 0.95 | 0.93 | 0.84 | 0.96 |
| Sock Shop | random | 0.28 | 0.31 | 0.56 | 0.43 | 0.43 | 0.33 |
| Train Ticket | baro | 0.72 | 0.99 | 1.00 | 0.83 | 0.63 | 0.64 |
| Train Ticket | baro, RCAEval README | 0.72 | 0.99 | 1.00 | 0.83 | 0.63 | 0.64 |
| Train Ticket | nsigma | 0.92 | 1.00 | 1.00 | 0.81 | 0.55 | 0.71 |
| Train Ticket | random | 0.08 | 0.09 | 0.12 | 0.04 | 0.07 | 0.07 |
