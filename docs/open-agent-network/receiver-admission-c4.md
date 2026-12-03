# Receiver admission capacity investigation

The C4 baseline is [the protected refresh merge](https://github.com/MrRex168/agent-commons/commit/8ff7ea2).
This investigation changes tests only. The existing receiver configuration
still defaults to ten task calls per rolling second. The experimental
comparisons set `AGENT_COMMONS_PREVIEW_TASKS_PER_SECOND` only on a disposable
receiver. The per-grant rate (2/s, burst 5), public resolver, protected
refresh, and status quotas keep their existing settings.

## Admission and attribution

- Legacy A2A authenticates the grant against PostgreSQL, then advances its
  per-grant theoretical arrival time in PostgreSQL. For an allowed task
  RPC, it locks the instance's `tasks` quota row in a separate transaction,
  removes entries at or before database time minus one second, and admits
  only if space remains. An instance rejection can still consume the
  already-committed grant reservation. Submissions serialize their storage
  checks and writes separately.
- Native typed dispatch also authenticates independently. Its dispatch
  transaction uses the task-table admission lock for send/cancel, the
  live grant and applicable policy locks, and the same per-grant and
  instance quota mechanisms. Authenticated quota denials and storage
  failures take different paths. The authorization and receipt fences
  remain in place.
- The experiment traces actual 429s at the boundaries of the two consuming
  functions. The status and home-refresh limits are measured separately.
  Timed SQL cursor calls cover receiver `FOR UPDATE` and explicit table
  locks. Their latency includes query and driver time, so it is an upper
  bound on lock wait. Record lock-timeout, statement-timeout and deadlock
  SQLSTATEs separately. Receiver overload 503s and missed client schedules
  are not attributed to quota buckets.
- The legacy workload schedules five pairs per second across five callers
  for 60 seconds. A send's reply determines when its get arrives. Even at
  ten calls per second on average, the two phases can place more than ten
  arrivals in a rolling window. Jitter and staggered TLS/verification
  latency can cause rejections even when the receiver has spare workers
  and the database completes requests quickly.

Sources [HTTP receiver](../../src/agent_commons/a2a_tasks.py),
[typed admission](../../src/agent_commons/typed_tasks.py),
[PostgreSQL quota](../../src/agent_commons/preview_limits.py),
[staging driver](../../scripts/staging/validate.py).

## Comparison

| Option | Benefit | Limitations |
| --- | --- | --- |
| Configure 12 or 14 instance calls/s | Direct rolling-window headroom with unchanged task and grant semantics. The existing operator setting suffices. | Raises aggregate task admission across every grant by 20% or 40%. Measure competing callers, storage and worker pressure. A higher task ceiling cannot repair status, refresh or client deadline misses. |
| Pace or smooth admissions at 10/s | Can move eligible bursts into later available slots while retaining the long-run receiver rate. | Adds waiting near a hard deadline and can consume HTTP worker capacity. At 594 required successful calls the quota has only six calls of nominal headroom in 60 seconds. Any server-side queue must be bounded, fair across callers and fail closed on storage errors. Recheck revocation, expiry and current authorization after waiting and at dispatch. No auto-retries or early quota reservation that bypasses those checks. |
| Smooth only at the client | Can reduce self-inflicted burst patterns for one client. | Cannot coordinate independent callers without additional shared state. The existing benchmark offsets and goal stay intact. |

The [deterministic model](../../tests/test_receiver_capacity_model.py)
assumes successful refresh, empty quotas, fixed 60 ms replies and either
fixed 60 ms arrivals or alternating 40/80 ms arrival delays. It models
the grant reservation before instance metering. Fixed timing completes
299 pairs at each limit because the final pair crosses the deadline.
Uneven timing completes 270 at 10/s and 300 at both 12/s and 14/s.
These numbers demonstrate sensitivity to window alignment; they do not
establish real-world capacity.

## Measurement and decision rules

Use disposable isolated HTTPS fixtures with separate PostgreSQL databases
and roles, the existing protected status and signed Card path, and real
SDK task requests. Keep the fixed schedule intact. The uneven variant
adds 40 ms to even-numbered pairs per caller. Keep all attempted calls,
429s and misses in the report. Verify duplicate groups and retained rows
with a receiver-side read-only query. After the quota cooldown, exercise
idempotent replay and cross-owner denial with all five grants. If trials
overlap on one host, report their results separately from serial trials.
Use a separate native A2A 1.0 sample with actual typed worker execution
and retrieval. Native processing adds Card verification, database fences
and worker latency, so legacy load does not qualify native throughput.

Recommend only the smallest configuration that passes repeated fixed
and uneven runs. Preserve the 10/10 functional gate, at least 297/300
pairs in 60 seconds, successful-call p95 at or below 750 ms, zero
ownership and idempotency violations, and at most 1,024 retained rows.
Independent staging and security acceptance still require their own
evidence. If no tested candidate passes repeatably, preserve the current
default and address the next observed bottleneck in a separate review.

The security regressions exercise a noisy grant against another caller
through two real HTTPS workers, race the final instance slot at 10, 12
and 14, and hold the instance row in a separate database transaction to
verify a 503 without task insertion or an unbounded queue.
