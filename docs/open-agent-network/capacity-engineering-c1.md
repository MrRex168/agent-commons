# Capacity engineering C1

The capacity workload still requires at least 297 of 300 send/get pairs
within 60 seconds, successful-call p95 at or below 750 ms, zero ownership
or idempotency violations, and at most 1,024 retained task rows. The
10/10 functional pilot is a separate gate. The load verdict uses the
successful-call p95. All-attempt p95 remains diagnostic. Run the ownership
and storage checks separately as described in the
[staging runbook](staging-readiness.md).

## Where the budget is spent

Each SDK send or get calls the caller's home instance to refresh the remote
Card before dispatch. The resolver fetches and verifies the signed identity
and location and checks progression against the stored reference. The SDK
then verifies the signed endpoint and checks the controller, sequences,
and endpoint against the credential binding. Native A2A 1.0 also verifies
its Card against the signed location. Dispatch uses public-address DNS/IP
pinning, TLS hostname validation and redirect rejection. The receiver
checks the applicable database-backed grant for each request.

Resolve and refresh share PostgreSQL quotas of 30 calls per minute per
home instance and 10 per caller bucket. The workload can require 600
refreshes for five callers. With one home and a single quota window,
30 refreshes support at most 15 complete pairs, even before receiver
rejections or setup traffic. A run straddling windows can see different
counts. The receiver's default 10 requests per second leaves no steady-state
headroom at five send/get pairs per second. The per-grant sustained limit
is two requests per second. Schedule jitter and window alignment matter.
The [preview acceptance report](../collaboration/public-preview-acceptance.md)
records the earlier local result of 14/300 pairs. Independent capacity
acceptance remains outstanding.

## Designs

| Design | Expected benefit | Security and capacity tradeoff |
| --- | --- | --- |
| Bounded reuse of verified authorization | Avoids repeated Card fetches across calls within a short interval. | A signed proof can still be valid after an unseen move, rotation or recovery. A TTL alone changes when a dispatch learns about that change. This requires a specified freshness contract and cross-process invalidation before any operational reuse. |
| Conditional refresh | Could save Card bytes and parsing when a verified representation is unchanged. | A remote 304 or ETag cannot independently establish current controller or location. Charging each request retains the budget bottleneck. Changing what is charged requires a reviewed load and abuse model. |
| Independent caller homes | Moves caller traffic into independently operated resolver budgets. | Five homes still allow only 10 refreshes per caller per quota window. This topology is worthwhile for independent validation, but it cannot close the capacity gap by itself. |

Keep per-dispatch refresh for C1. The verdict correction does not change
network behavior. Before pursuing reuse, the maintainer needs to decide
whether dispatch may proceed during an explicitly bounded interval after
an unobserved controller or location change. If it may not, evaluate an
authoritative per-dispatch freshness check and its quota accounting before
writing a cache. If bounded reuse is permitted, define the proof lease,
maximum exposure, and fail-closed behavior on unavailable invalidation.

Any follow-up must expire authorization no later than the signed proof
and bearer expiry, bind it to the caller, grant, audience, exact Card and
endpoint, and invalidate it on observed controller or location progression
across workers. An older proof must never overwrite newer state. Native
Card bindings must still be checked, and every credential-bearing
connection must retain public-address validation, IP pinning, TLS hostname
verification and redirect rejection. The receiver must continue checking
local grant revocation on every request. Replay, racing migration and
rotation, cross-worker invalidation failure, and noisy-neighbor tests
should precede a new capacity run. Capability evidence and local trust
remain separate from task authorization.
