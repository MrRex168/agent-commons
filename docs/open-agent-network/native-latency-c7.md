# Native dispatch latency and status error fidelity

C7 fixes protected status error classification while retaining the pinned
transport and every authoritative check. A status transfer can consume
up to 4 KiB of error body. It discards those bytes without parsing,
returning or logging them. A complete bounded HTTP 429 maps to the
existing protected-refresh rate-limit error. HTTP denial and receiver
unavailability retain their existing classification.
A transfer that fails or exceeds the cap fails closed. Redirects cannot
supply a status authorization.

Only HTTP 204 with empty response framing and no delivered body may
authorize the subsequent Card fetch. The transport rejects positive
Content-Length and Transfer-Encoding on a 204 even if libcurl would
silently ignore the body. The one-shot TLS connection does not reuse
bytes beyond a parsed response. Unframed garbage following a 204 can
be discarded by libcurl before the application sees it. No response
body supplies authorization data.

## Dispatch comparison

Use identical disposable HTTPS and PostgreSQL fixtures, five enrolled
callers, one isolated worker and the existing per-dispatch live status
and signed Card checks. Record independent wall-clock stages for:

- SDK caller identity, protected refresh, native Card GET and verification,
  task dispatch, and history writes.
- Home quota and slot reservation, live status, Card retrieval, and
  signature and progression verification.
- Receiver status verification, task grant verification and dispatch
  transaction.
- Worker claim, start authorization, execution and finish. Retrieval remains
  the second measured SDK call.

The protected refresh and native Card timers include network and
validation. Separate Card HTTPS timers indicate where transport accounts
for most of the elapsed time. Timers overlap, so their p95s are reported
individually.

The 450 ms fixed and uneven profiles keep the existing 300 offers over
60 seconds at the experimental 14/s receiver setting. The 200 ms
diagnostic is separate. The comparison uses typed A2A 0.3 with the same
task and worker to control for execution and history. Count late,
pending, missed, and failed pairs in the original denominator and
report status, home, and task quota sources independently. Independent
staging and security acceptance remain outstanding.

See [C5](native-capacity-c5.md) for the accounting check and
[protected refresh](protected-refresh.md) for its authorization contract.

## Coalesced protected caller lookup

Protected homes already verify the authenticated account's local signed Card
and stored caller root, bind that root into the receiver's signed status
request, and recheck it before returning the freshly verified destination.
The protected response now carries the root from that last home check. The
typed SDK compares it to its enrolled grant before any native Card or
credential-bearing request. A mismatched root fails closed. An older
protected home without the response field uses the fresh account identity
lookup. Ordinary typed dispatch continues using that lookup before refresh.

This removes one authenticated home round trip from a current protected
typed dispatch. It keeps per-dispatch status, signed Card verification,
monotonic location checks, native Card verification, receiver task
authorization and history. It adds no cache, retries, scheduling change,
or quota change. In the comparison the coalesced path completed 296/300
on both 450 ms schedules. The capacity gate remains open.
