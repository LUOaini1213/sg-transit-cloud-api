# One run in a real AWS account, 2026-12-25

Region ap-south-1, driven from AWS CloudShell by `scripts/real_aws.sh`, settings in
`infra/real.tfvars`. Written by `scripts/real_evidence.py` from the JSON files next to this page;
identifiers are masked. The stack was up only for the run. "missing" means not measured.

| | |
|---|---|
| Resources created | 167 in 147 s, then 7 more in 27 s |
| Records loaded | 47,995 in 100 pages, 40.9 s, 1173.3 records/s, 0 pages in the DLQ |
| Integration tests | 14 of 14 passed |
| Permission probe (allowed and refused as expected) | 22 of 22 |
| Buckets: HTTPS allowed, plain HTTP refused | 3 of 3 |
| API Gateway's own responses | 3 of 3 |
| Encrypted with the stack's key | 4 of 4 |
| DLQ alarm | INSUFFICIENT_DATA to OK 14:43:12, OK to ALARM 14:58:12, ALARM to OK 15:08:12 (UTC) |
| p95 latency alarm | INSUFFICIENT_DATA to OK 14:42:48, OK to ALARM 15:09:44, ALARM to OK 15:10:54 (UTC); threshold lowered from 1000 to 1 ms for the test |
| Cold start, initialisation | p50 317.2 ms, p95 329.6 ms (n=10) |
| Cold start, first call | p50 1298.1 ms, p95 1333.9 ms (n=10) |
| Warm call | p50 19.7 ms, p95 23.0 ms (n=50) |
| X-Ray traces of the API | 1000 |
| KMS events read from CloudTrail | 247 |
| Publishing workflow (Step Functions, Athena) | 7 snapshots in 41.1 s, 5 queries, 20.1 MB scanned |
| Raw records counted with SQL | 43,869: 43,855 valid, 14 not; 43,855 published |
| SQL summary against the API | 49 of 49 groups equal |
| Planted records | stopped with RawCountsDiffer after 10.4 s, alarm 70.6 s later |
| Workflow checks | 8 of 8 passed |
| Resources destroyed | 174 in 163 s |
| Left behind after destroy | 1; known to stay: 2 |

API latency from CloudShell in the same region:

| Endpoint | p50 | p95 | p99 | errors |
|---|---|---|---|---|
| health | 18.7 ms | 27.4 ms | 91.9 ms | 0/200 |
| stop | 35.0 ms | 37.4 ms | 54.6 ms | 0/200 |
| nearby_300m | 194.8 ms | 215.2 ms | 218.5 ms | 0/200 |
| road_speeds | 34.9 ms | 38.1 ms | 55.1 ms | 0/200 |
| congestion | 54.8 ms | 75.3 ms | 114.6 ms | 0/200 |

API latency from a computer in Singapore:

| Endpoint | p50 | p95 | p99 | errors |
|---|---|---|---|---|
| health | 111.8 ms | 158.2 ms | 284.3 ms | 0/200 |
| stop | 127.4 ms | 197.5 ms | 228.4 ms | 0/200 |
| nearby_300m | 313.6 ms | 455.4 ms | 503.3 ms | 0/200 |
| road_speeds | 122.4 ms | 149.9 ms | 164.5 ms | 0/200 |
| congestion | 145.2 ms | 165.9 ms | 191.3 ms | 0/200 |
