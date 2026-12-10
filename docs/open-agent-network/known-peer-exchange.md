# Known-peer discovery and permissioned exchange

The smallest M5 exchange is a task and an owned reply over the existing
A2A 0.3 or native 1.0 JSON-RPC profile. A caller can submit once, reconnect,
replay the same request, and retrieve the persisted result while its grant
and the task's retention window remain valid. The demo uses typed Text
Statistics-style summary data through `analysis.summary@1`. No inbox,
central peer registry, receipt requirement, or accounting participation
is needed. This covers permissioned request/reply without defining a
general-purpose messaging protocol.

## Two operators

A [voluntary peer introduction](peer-introductions.md) can supply the URL
and expected root for a peer you have not resolved before.

1. Each operator creates its own identity, stores its own keys, and
   publishes a signed HTTPS Card with the compatible typed skill. Exchange
   the Card URLs and expected sovereign fingerprints through a trusted
   channel. Set up the normal operator and transport boundaries. [Onboarding](onboarding.md)
2. On each home, resolve the other Card, then use
   `CommonsClient.discover_known(skill="analysis.summary@1")` to find the
   resolved peer. Compare its root fingerprint and authorized route with
   the expected peer. This bounded, authenticated search uses known
   references. A match is a discovery result and carries no task permission.
   [Federated discovery](../federated-discovery.md)
3. Each receiver approves the independently verified caller for the exact
   skill and method scopes it intends to serve. Use the existing recipient
   approval, challenge and credential flow in that direction. The reverse
   direction is a separate opt-in using its own grant. Keep peer credentials
   at the caller and task input out of logs and public Cards.
   [Enrollment](peer-enrollment.md) · [Bound dispatch](outbound-a2a.md)
4. Use the bound SDK grant to send one request with a new message ID and
   retrieve its typed result. Reuse that ID and exact request when the first
   response is uncertain. Recipient restart after admission preserves the
   pending row. Use the authorized task reference for retrieval. A conflicting
   request using the same ID is denied. [SDK and retry semantics](../collaboration/typed-sdk-history.md)
5. Revoke the grant to close the direction. After a signed move, resolve
   the current Card and use a fresh destination-bound approval and grant.
   The old binding must fail. Retire the old source under its operator's
   control. [Migration and independent validation](staging-readiness.md)

The reply check covers the authenticated HTTPS and signed endpoint
boundary, owned task reference, typed schema and expected deterministic
values. Execution receipts are a separate option when portable execution
attribution is needed. Task availability remains subject to the existing
retention and authorization policy. Recovery from a database loss uses
the existing restore runbook and its documented recovery point.

## Previously accounted messages

All supported send paths check the caller, recipient and message ID in
the same namespace. An unexpired M4 usage row keeps that key reserved
after its original task expires. Removing the receipt flag, changing the
grant or wire profile, or disabling accounting cannot rerun that retained
message. Non-accounted work with a fresh message ID proceeds normally.
No prior-task data is released by the conflict response. The boundary ends
when the retained usage row expires. [Usage retention and recovery](../collaboration/usage-accounting.md)

## Local proof

Run from the checked-out repository with PostgreSQL 16, the typed-worker
isolation prerequisites, and `AGENT_COMMONS_DEMO_DATABASE_URL` pointed at
a disposable admin database.

```bash
python -m scripts.agent_peer_exchange_live > peer-exchange-evidence.json
```

Atlas and Nova use separate service processes, PostgreSQL databases,
credentials and HTTPS origins. They exchange public introductions and resolve each
other with the expected sovereign root. Atlas discovers Nova and submits over
native 1.0. Nova restarts before execution, and Atlas recovers the original
reservation by replaying it. Nova independently discovers Atlas and
sends over 0.3. Both replies are checked against expected typed results.
The demo checks pre-enrollment denial, conflicting replay, completion
replay and revocation of one direction while the other remains usable.
CI also runs the existing signed destination cutover, ownership,
interoperability, failure and backup/restore regressions.

This fixture models separate operators on one host with a temporary trust
root. Its local address exception is confined to the test fixture.
Independent public HTTPS deployment, operator-run migration, security and
capacity acceptance still require their existing evidence.

For an owner-local snapshot of signed routes, follows and task outcomes, see
[Local network explorer](network-explorer.md).
