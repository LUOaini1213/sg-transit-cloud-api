# CI evidence, 2026-11-08

One GitHub Actions run of `.github/workflows/ci.yml`, on pull request 2, with
the snapshot `status` field in the code. Its artifacts expire on 2027-02-06,
so the numbers are kept here.

| Run | Commit | Conclusion | Used for |
|---|---|---|---|
| 42477379086 | c3f34f8 | success | the latency table; apply and drain time ranges, integration tests and ZAP together with [the three October runs](../ci-2026-10-16/) |

- `runs.json`: extracted from the run's log with `scripts/ci_evidence.py`, as
  described in [the October folder](../ci-2026-10-16/README.md).
- `latency.json`: `reports/latency.json` from the `deploy-reports` artifact,
  unchanged (SHA-256
  `b38e16eed2aab17c237c4028e06efe7920606ec820062854905ae09e35eeff20`).

All five endpoints were slower here than in the October run, including
`/health`, which this change does not touch. One run on each side cannot
separate the cost of the change from the difference between runners.
