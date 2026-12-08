# C8 capacity acceptance feasibility

Baseline [merge of PR #90](https://github.com/MrRex168/agent-commons/commit/8229c2d6c7aec9153eb3351c863737e9a218bb79). This audit leaves the runtime, workloads, quotas and acceptance criteria unchanged.

## What the workload measures

The C7 typed probe uses the staging [fixed offer schedule](../../scripts/staging/validate.py), with five callers and 60 offers each. The native and typed A2A 0.3 probes use one fully verified SDK SEND, a 450 ms wait after the SDK returns, and one fully verified SDK GET. The standard staging Text Statistics workload uses synchronous SEND/GET without that artificial dwell, so its latency cannot be substituted for the typed probe. The [C5 probe contract](native-capacity-c5.md) defines the typed comparison.

For caller index `c` from 0 to 4 and sequence `n` from 0 to 59, the fixed offer is at `1000*n + 200*c` ms. Uneven adds 40 ms for even `n`. Callers run independently, with pairs serialized within each caller. A caller starts no earlier than its offer and its previous completion. A wakeup more than 800 ms after the offer is a miss. The completed response must be classified by 60,000 ms, inclusive. A task can finish in the worker before that cutoff while the SDK sees its completed result afterward. C7 separates these late SDK results from missed starts.

For every offered pair, let `O` be the scheduled offset and `A` the actual start. The earliest possible classification is `O + 450` ms. The total non-dwell budget is `60000 - O - 450` ms. Scheduler slip `A - O`, SDK SEND, any dwell oversleep, SDK GET and outcome bookkeeping all draw from that budget. Continuing a serialized caller after slow work consumes later offers' budgets too.

| Last offer, both schedules | Earliest result | Non-dwell budget |
| ---: | ---: | ---: |
| 59,000 ms | 59,450 ms | 550 ms |
| 59,200 ms | 59,650 ms | 350 ms |
| 59,400 ms | 59,850 ms | 150 ms |
| 59,600 ms | 60,050 ms | −50 ms |
| 59,800 ms | 60,250 ms | −250 ms |

The 295 offers before second 59 have at least 710 ms of non-dwell budget on either schedule. Two late results are unavoidable if every pair is attempted and completes. To reach 297, at most one additional pair may be late or otherwise fail. If all 295 earlier offers pass, at least two of the first three final-second offers must pass.

### Deterministic envelope

The [integer-millisecond model](../../scripts/staging/capacity_envelope.py) replays the offer offsets, caller serialization, slip limit and inclusive cutoff. Each row assumes constant SEND plus GET and other non-dwell overhead, successful tasks and perfect wakeups. A 100 ms row is illustrative, with 50 ms for each request and no other overhead. It makes no claim about achievable network latency.

| Non-dwell overhead per pair | On time, fixed and uneven | Late |
| ---: | ---: | ---: |
| 0 ms | 298 | 2 |
| 100 ms | 298 | 2 |
| 150 ms | 298 | 2 |
| 151 ms | 297 | 3 |
| 350 ms | 297 | 3 |
| 351 ms | 296 | 4 |

The [boundary regressions](../../tests/test_capacity_envelope.py) cross-check fixed offers against staging, test the uneven tail, verify equality and one millisecond past both relevant boundaries, and cover serialization misses. Actual time varies by call and by caller. Summing request p95s neither predicts a pair deadline nor distinguishes contention from the cutoff.

## Original C7 evidence

The [C7 PR report](https://github.com/MrRex168/agent-commons/pull/90) and final JSONs contain aggregate outcome and stage accounting. They contain no per-pair clocks or caller-to-late-pair mapping. Historical timestamps cannot be reconstructed from percentiles and elapsed run time. The instrumented C8 reruns below provide new timestamps on the merged code and preserve the C7 totals as separate evidence.

| C7 run | Scheduled | By cutoff | After cutoff | Failed requests | Missed starts | Pending or rejected |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Native fixed 450 ms | 300 | 296 | 4 | 0 | 0 | 0 |
| Native uneven 450 ms | 300 | 296 | 4 | 0 | 0 | 0 |
| Native functional | 10 | 10 | 0 | 0 | 0 | 0 |
| Native diagnostic 200 ms | 300 | 297 | 3 | 0 | 0 | 0 |
| Typed 0.3 fixed comparison, before caller-root optimization | 300 | 296 | 4 | 0 | 0 | 0 |

## Merged-baseline replays

Each replay used fixture HTTPS, isolated PostgreSQL 16 databases, a real typed worker and five callers. The receiver ran at the same experimental 14/s used for C7. The four profiles ran serially. The probe recorded monotonic offsets and classified every original offer. Ownership and idempotency probes ran after each measurement window. The result is local evidence.

| Replay | By cutoff | After cutoff | Failed | Missed | Pending or rejected | Success / all p95 | Median observed non-dwell | Rows / duplicate groups |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| native-fixed | 296 | 4 | 0 | 0 | 0 | 301.94 / 301.94 ms | 506.25 ms | 300 / 0 |
| native-uneven | 292 | 7 | 1 | 0 | 0 | 327.99 / 327.27 ms | 552.99 ms | 300 / 0 |
| legacy-fixed | 263 | 3 | 34 | 0 | 0 | 238.64 / 237.97 ms | 401.56 ms | 281 / 0 |
| legacy-uneven | 296 | 4 | 0 | 0 | 0 | 225.77 / 225.77 ms | 383.24 ms | 300 / 0 |

If the measured median overhead were constant, the model would project 296 for native fixed, 295 for native uneven, and 296 for each typed 0.3 schedule. Actual replays include quota failures and variable queueing. These projections isolate the timing budget and cannot replace the measured outcomes.

### Late-pair clocks from C8

All values are monotonic seconds from workload start, rounded to milliseconds. Caller indices and sequence numbers start at zero. SEND and GET completion are SDK boundaries, including local history. Dwell completion is the GET start boundary. The raw traces retain the distinct classification tick used for the verdict.

| Replay | Caller | Sequence | Offer | Actual start | SEND returned | Dwell ended | GET returned | Classified | Cutoff |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| native-fixed | 1 | 59 | 59.200 | 59.202 | 59.462 | 59.912 | 60.146 | 60.146 | 60.000 |
| native-fixed | 2 | 59 | 59.400 | 59.400 | 59.677 | 60.127 | 60.352 | 60.352 | 60.000 |
| native-fixed | 3 | 59 | 59.600 | 59.600 | 59.904 | 60.354 | 60.583 | 60.583 | 60.000 |
| native-fixed | 4 | 59 | 59.800 | 59.800 | 60.031 | 60.481 | 60.699 | 60.699 | 60.000 |
| native-uneven | 0 | 59 | 59.000 | 59.136 | 59.540 | 59.990 | 60.361 | 60.361 | 60.000 |
| native-uneven | 1 | 59 | 59.200 | 59.547 | 59.898 | 60.348 | 60.639 | 60.639 | 60.000 |
| native-uneven | 2 | 59 | 59.400 | 59.639 | 60.054 | 60.504 | 60.795 | 60.795 | 60.000 |
| native-uneven | 3 | 58 | 58.640 | 58.862 | 59.250 | 59.700 | 60.063 | 60.063 | 60.000 |
| native-uneven | 3 | 59 | 59.600 | 60.063 | 60.447 | 60.898 | 61.211 | 61.211 | 60.000 |
| native-uneven | 4 | 58 | 58.840 | 58.981 | 59.346 | 59.797 | 60.158 | 60.158 | 60.000 |
| native-uneven | 4 | 59 | 59.800 | 60.160 | 60.530 | 60.980 | 61.251 | 61.251 | 60.000 |
| legacy-fixed | 1 | 59 | 59.200 | 59.200 | 59.407 | 59.858 | 60.080 | 60.080 | 60.000 |
| legacy-fixed | 3 | 59 | 59.600 | 59.600 | 59.794 | 60.244 | 60.433 | 60.433 | 60.000 |
| legacy-fixed | 4 | 59 | 59.800 | 59.800 | 60.006 | 60.456 | 60.602 | 60.602 | 60.000 |
| legacy-uneven | 1 | 59 | 59.200 | 59.200 | 59.405 | 59.855 | 60.047 | 60.047 | 60.000 |
| legacy-uneven | 2 | 59 | 59.400 | 59.400 | 59.591 | 60.041 | 60.237 | 60.237 | 60.000 |
| legacy-uneven | 3 | 59 | 59.600 | 59.600 | 59.781 | 60.232 | 60.411 | 60.411 | 60.000 |
| legacy-uneven | 4 | 59 | 59.800 | 59.800 | 59.973 | 60.423 | 60.593 | 60.593 | 60.000 |

The native uneven GET failure was a genuine receiver grant-status instance 429 for caller 1, sequence 1. The SDK attributed it to protected refresh and the receiver task-dispatch quota recorded no rejection for it. The late 58.640 and 58.840 offers in that run show how per-caller serialization and slow requests can move losses earlier than the final second.

Typed A2A 0.3 skipped the extra native Card read and showed lower successful-call latency. Its fixed results include 34 rejections from the receiver grant-status grant bucket (19 SEND and 15 GET). That bucket hashes grant identifiers into a shared bounded key space. The probe used fresh enrollments for each replay and did not record the receiver grant shard assignment. Shared-shard contention is plausible, but the trace does not distinguish it from arrival timing. The earlier C7 typed fixed comparison had no 429s. The latency samples and quota outcomes do not establish a stable advantage for either protocol. The C8 sample gives no basis for raising the status or dispatch quotas.

The evidence archive includes the probe, a trace reconciliation tool, the original C7 aggregates and 1,200 C8 offer rows. Each trace accounts for every scheduled pair, SDK attempt and failure. The following hashes identify the unmodified C8 JSON files.

| Trace | SHA-256 |
| --- | --- |
| `native-fixed.json` | `5d9dbc9cd187cd2152fc99a4dabe87bd676b842da21c5c59f889cc49bf69167c` |
| `native-uneven.json` | `fd1e635f18aaeaf4e54477a00419fd4b58a085769796496a1e1a4c2764e212f7` |
| `legacy-fixed.json` | `8fd19d3b8b75102d12be5ae87baa3da9aea6a37c050141a038c5b5ba45e786d0` |
| `legacy-uneven.json` | `f64e6723d4c6af3f7f8a660df00bb771f3910249d9c7c1b1c7c34990d9c6c9d3` |

## Decision

**The 297/300 gate is mathematically feasible and remains empirically unverified for native A2A 1.0 at 450 ms.** At the fixed run's 59.200 offer, observed non-dwell overhead was 496 ms against 350 ms of slack. The start was just 2 ms late. Returning that pair by the cutoff would have required roughly 146 ms less end-to-end latency. Its SEND and GET each spent hundreds of milliseconds on the fully verified SDK path. Adding a 750 ms single-call p95 bound does not imply that a final pair can finish in its much shorter budget. In the uneven run, serialization and one independent status quota rejection compounded the boundary losses.

The least invasive targeted follow-up is to benchmark consolidating the home reservation's repeated quota database exchanges into one ordered submission within the existing transaction. In the native fixed replay, home reservation was 32.14 ms p95 per dispatch, inside 189.12 ms p95 for protected refresh. The separate native Card HTTPS read was 54.11 ms p95. Reservation is a measured, repeated local cost that can be examined independently of network verification. A prototype must preserve exact counters, bucket order, database-authoritative time, failure rollback, quota-before-egress, fetch slots, and live checks. Measure both per-pair improvement and lock hold times before proposing it. Recovering the whole measured reservation stage alone would be unlikely to close a 146 ms observed gap across two calls, so this is a targeted experiment with no claimed capacity win.

The gate measures both sustained service and the tail boundary. For diagnosis, report steady-state completion and rejection rates alongside the existing 300-offer verdict and the final-second budgets. Keep all 300 offers and the original cutoff for acceptance. The 200 ms diagnostic supplies no acceptance evidence. Independent functional, capacity, security and migration gates remain outstanding. No acceptance methodology change is proposed for this feasible schedule.
