# C9 protected dispatch and receiver status quotas

Base [merge of PR #91](https://github.com/MrRex168/agent-commons/commit/023bea6). C9 retains the existing 297/300 cutoff, 450 ms dwell and verification requirements. Local runs use the existing experimental receiver task limit of 14/s.

## Receiver status collision

The status handler uses three rolling windows independently of task RPC. It charges ingress at 24/s, `grant-status-grant:{shard(grant_id)}` at 4/s, and the status instance bucket at 12/s. The one-byte SHA-256 shard gives 256 grant buckets. Distinct grants can therefore share the same four-request window. This is independent of the monotonic nonce check and of task-dispatch quotas.

The PostgreSQL regression enrolls two valid grants for different recipient agents. It fills the first grant's status bucket with four test timestamps, then authenticates the second grant for the first time. The second grant receives 429 if the IDs share a shard and 204 when they do not. The shared ingress and instance windows remain below their limits. Aging the seeded timestamps restores access. This demonstrates cross-grant contention and separates it from one grant's legitimate rolling limit. The workload probe records that quota bucket's counts and the number of distinct grant shards, without emitting grant IDs.

### Separate proposed migration

Use one exact status window per `peer_grants.id`, with a foreign key and cascading deletion. The stored window would have at most four timestamps. Admit under a row lock using PostgreSQL time and the existing one-second window, then charge the unchanged instance bucket in the same transaction and lock order. Keep the separate pre-verification ingress quota unchanged. Handle reissuance would retain the same grant counter. Rotation creates a distinct grant and each credential remains subject to the existing overlap and revocation rules. Denied, expired and invalidated status credentials would remain ineligible before charging exact windows.

Implementation needs an additive migration and coordinated cutover so old workers cannot continue using separate shard counters during a rolling deploy. Drain status traffic and wait for the one-second windows to expire before starting workers on the new implementation. Review deletion or bounded cleanup for expired and revoked grants, along with total active grant and row limits. Tests should include concurrent admission at the fourth/fifth request, expiry and reissuance, exact independence, instance and ingress preservation, rollback, and revoked or migrated identities. C9 leaves the receiver counter and all quota policy unchanged.

## Home admission candidate

The prototype groups warmed caller, origin and home minute/second bucket locks into one ordered SELECT, then batches the six updates. It takes PostgreSQL time after acquiring the shared locks and applies all six rolling windows to that admission instant. The exact binding counter retains its own existing check. A single snapshot detects missing rows without locking a partial set, then uses the original ordered insert path. A partial result after locking fails closed. The exact counter, shared counters and slot reservation still commit or roll back together, before any egress. The slot lease and all live identity, grant and signed-Card checks stay in place.

The candidate does not remove any verification and does not cache positive status. Its single shared timestamp changes when warmed bucket windows are sampled under contention. Window lengths, budget limits and order are preserved. All six rows remain locked until transaction end. Earlier rows can be locked for less time, while later locks are taken before the window checks.

## Measurement and decision

Follow the [C8 typed probe](capacity-feasibility-c8.md) with native 1.0 and typed 0.3 on matched fixed and uneven schedules. Use real fixture HTTPS, disposable PostgreSQL 16, five callers, one typed worker and the unchanged 300-offer denominator. Run each profile twice per variant. For first-round native results, the fixed baseline and candidate produced 294 and 296 on-time pairs. The uneven results were 281 and 295. The candidate eliminated missed starts in these matched runs. Successful-call p95 moved from 328.77 to 293.45 ms fixed and from 374.43 to 310.39 ms uneven. At p95, reservation cursor calls moved from 37 to 10 for both profiles. Native fixed admission-transaction p95 moved from 39.77 to 25.61 ms and native uneven from 63.09 to 26.74 ms.

The SQL counter tracks driver invocations, with a batched update counted once. It is an application-level proxy for database exchanges. The lock-statement timer includes execution and any lock wait. It cannot isolate bare wait time. Transaction timing starts at the home identity and reference check and ends at commit, excluding the initial timeout setup. The trace records PostgreSQL errors separately. The warm-path tests exercise two independent sessions racing for one remaining shared budget slot and a real lock timeout that denies egress and rolls back the exact counter. The existing cold, revocation and signed location tests still apply.

The measured application and database improvement supports retaining the batch. The completed-pair gate is independent of the latency improvement. Both first-round native profiles missed 297/300 despite large reductions in transaction p95, and verified network work remains. The PR report carries the full repeat results and separate typed 0.3 comparison. Independent acceptance remains outstanding. No rollback migration is required for the home change.
