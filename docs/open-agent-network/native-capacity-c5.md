# Native A2A capacity investigation

C5 measures protected typed dispatch on the merged receiver-admission
baseline. Production quotas, task deadlines, polling behavior, ownership
and authorization remain as configured.

## Measurement boundary

Use the same five sovereign callers, dedicated home status key, protected
refresh, real pinned HTTPS, isolated PostgreSQL databases and one
isolation-checked typed worker for both protocols. Compare typed A2A 0.3
with native A2A 1.0 using the same `analysis.summary@1` request, same grant
and worker policies, and the same schedule. This controls for worker
execution and SDK history writes. The synchronous Text Statistics path
from C4 has different execution and storage semantics.

The fixed schedule attempts 300 send/get pairs in 60 seconds over five
callers. The uneven schedule adds 40 ms to even-numbered pairs per caller.
Each caller runs one pair at a time. Each pair attempts one GET 450 ms
after the SDK returns from send. The wait matches the C4 native probe.
No automatic polling, retry or result selection is used. Pending and late
results and missed slots count against the original denominator. The
native functional diagnostic uses the same two calls per pair and the
10-pair schedule. Native worker capacity runs use typed skill grants.
Scoped agreement and signed receipt fences are covered by regression
tests.

Measure timing at these boundaries:

| Location | Stages |
| --- | --- |
| SDK | Home caller check, protected refresh, native Card HTTPS and verification, task HTTPS, result processing and history write |
| Home | Per-binding, caller, origin and home quota, leased fetch admission, status HTTPS, signed Card retrieval, verification and progression |
| Receiver | Status ingress, grant and instance quotas, live status transaction, task credential lookup, grant and instance quotas, dispatch transaction |
| Worker | Sweep, claim and empty polls, launch authorization, isolated execution, terminal transaction |

Inclusive timers overlap. In particular, protected refresh includes the
home's live status, Card and signature work. Native Card fetch is a
separate pinned HTTPS read at the SDK. It never uses the home resolution
or receiver task quota code. Infrastructure can still apply its own
ingress controls to the Card request. Both protocols use the same live
task authorization and receipt fences. Record failed calls at the
lowest locally visible stage and count quota causes at the server.

Use the [accounting check](../../scripts/staging/native_capacity_evidence.py)
to reconcile pair outcomes, attempts and stage attribution. The result
checks pair count and successful-call p95 only. It does not grant
acceptance on behalf of functional, storage, ownership, migration or
independent security checks.

## Resolution criteria

Investigate observed upstream quota or transport failures independently
from receiver task quota 429s. A higher receiver task limit cannot affect
the separate home and status quotas or a direct native Card GET. Worker
saturation should be supported by claim backlog and execution/idle
timing. In a serial caller, delays before the send returns and after the
GET arrives can consume nearly a full scheduling slot even when receiver
execution and verification CPU are healthy.

A future optimization may reduce transport or repeated home work only if
it still checks fresh grant status, identity, exact endpoint progression
and receiver authorization on every dispatch. Measure any change against
matching typed 0.3 and native 1.0 profiles before considering a policy
change. Keep 10/10 functional, 297/300 within 60 seconds, a 750 ms
successful-call p95, zero ownership or replay violations and at most
1,024 retained rows. Independent staging, migration, security and
capacity acceptance remain separate.

Relevant source [SDK dispatch](../../src/agent_commons/client.py),
[protected refresh](../../src/agent_commons/protected_refresh.py),
[live status](../../src/agent_commons/grant_status.py),
[receiver](../../src/agent_commons/typed_tasks.py),
and [worker](../../src/agent_commons/typed_worker.py).
