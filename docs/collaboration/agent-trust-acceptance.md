# Agent Trust Live acceptance matrix

The historical acceptance criteria in this document are retained for context.
See the [current public v1.0 release policy](release-readiness.md).

Record PASS, FAIL, BLOCKED, or NOT RUN for each criterion, together with
tested commit, environment, procedure, actual result, evidence location,
and limitations. Keep independent results separate from local results.
The local report generator never upgrades independent gates. Tests below
identify automated evidence to inspect. They do not attest to staging.

| Independent criterion | Repository evidence | Independent evidence to collect |
| --- | --- | --- |
| Identity substitution, rotation and recovery | `tests/test_identity_lineage.py`, `tests/test_remote_agent_resolution.py`, `tests/test_remote_identity_refresh.py` | Expected roots from each operator and signed lineage before and after transition. Record refusal of a substituted controller or stale Card. |
| DNS, TLS, destination restrictions, SSRF, redirects and credential isolation | `tests/test_outbound_https.py`, `tests/test_outbound_a2a.py` | Trusted resolver answers, certificate hostname result, rejection of unsafe destinations and redirects, and sanitized egress captures. Use operator-approved destinations and test only isolated staging systems. |
| Third-destination migration and preserved reference/follow | `tests/test_cross_instance_migration.py`, `tests/test_agent_collaboration_live.py`, `tests/test_outbound_a2a.py` | Existing `capture`, migration and `cutover` reports with source and destination dispositions. |
| Capability signature, skill and schema, expiry, historical key, capability alone | `tests/test_capability_evidence.py`, `tests/test_local_trust.py::test_positive_evaluation_never_authorizes_or_restores_bearer` | Result for each negative proof and successful attribution of a valid proof. Separate credential-free A2A rejection. |
| Scoped caller, recipient, audience, resource, purpose and skill | `tests/test_peer_grants.py`, `tests/test_scoped_authority.py::test_operator_rejects_wrong_policy`, `test_scoped_bearer_authorization_and_shared_quota` | Operator approval and rejection records without token or proof bodies. |
| Scoped expiry, re-enrollment after revocation, ownership, replay, and legacy isolation | `tests/test_scoped_authority.py`, `tests/test_a2a_native.py` | HTTP results plus owner/retention audit and stable idempotent task IDs. Confirm a legacy grant cannot use native scope. |
| Admission, reads, revocation and terminal races | `tests/test_scoped_authority.py::test_terminal_lock_order_and_expiry`, `test_scoped_read_revocation_order`, `test_revoked_task_cannot_publish` | Revocation commit order, subsequent 401s, and no post-revocation result publication. Record authorized in-flight reads separately. |
| Signature, receipt context, owner-only signing, controller change, revocation during signing and atomic publish | `tests/test_execution_receipts.py::test_owner_signs_and_peer_verifies_receipt`, `test_signing_cannot_publish_after_fence`, `test_rotation_preserves_history_and_invalidates_pending_receipt` | A working read before signature, an atomic result/receipt after approval, and failed signatures or stale attempts with no success artifact. |
| Duplicate signatures, unavailable signer and signing-wait pressure | `tests/test_execution_receipts.py::test_only_one_concurrent_signature_commits`, `test_receipts_are_opt_in_and_expire_without_signing`, local Agent Trust Live profile | One successful commit at most, bounded waiting, recovery after signing, and deadline expiry with no success. |
| Restore, rollback, database failure and operational noise | `tests/test_preview_restore.py`, `tests/test_staging_tools.py`, `tests/test_execution_receipts.py::test_signing_cannot_publish_after_fence` | Restore into separate staging database, manifest for compatibility checks, receiver 503, row counts, recovery pair, and noise profile. |
| Local trust invalid/stale/conflicting evidence and owner/policy independence | `tests/test_local_trust.py` | Two independent owner verdicts for the same evidence, rejected foreign reads, evidence conflict and freshness status. Positive appraisal still requires a separate grant. |
| Bundle integrity, missing context, export isolation, private data and partial import | `tests/test_accountability.py` | Offline verification with and without context, tamper rejection, cross-owner denial, sanitized bundle inspection, partial storage failure and deterministic retry. Confirm no execution permission after import. |

Unqualified `test_…` names in a row refer to the most recently named test
file in that row. For CI, use the existing full regression step, separate
upstream SDK steps, restore and migration jobs, and the uploaded local
`agent-trust-live` evidence. For independent operation, preserve case-level
results even if some cases are blocked. A passing local case never satisfies
the corresponding independent row.

## Produce the release evidence

After the PR workflow completes, export its metadata and regenerate both
reports from the exact reviewed checkout. Keep the independent operator
reports separate and attach them only after they are actually available.

```sh
gh run view "$RUN_ID" --json headSha,status,conclusion,url > workflow.json
python -m scripts.agent_trust_acceptance --demo agent-trust-live.json \
  --automation workflow.json > trust-acceptance.json
python -m scripts.agent_trust_acceptance --demo agent-trust-live.json \
  --automation workflow.json --markdown > trust-acceptance.md
```

The local input must match the reviewed commit. An absent workflow or demo
is NOT RUN. CI's own artifact records the actual checkout commit and the
local demo outcome only. Its overall verdict is supplied after CI completes.
A PR may use a synthetic merge checkout. Generate the combined report from
a local demonstration at the branch head that matches the workflow metadata.

## Independent capacity measurements

Run the existing default `functional` and approved `load` profiles
separately. Preserve 10/10 for the independent functional pilot and the
existing stable acceptance gate of at least 297/300 in 60 seconds,
successful-call p95 at most 750 ms, zero ownership or duplicate violations,
and at most 1,024 retained rows. Existing resolver and receiver quotas
continue to apply. Report a real limit or failure at the approved settings.

Keep the harness's successful and failed pairs, throughput, successful and
all-attempt latency, resolver and receiver 429s, and missed schedules.
Attach per-status HTTP counts and a latency histogram from the operator's
proxy with no URLs, headers, or payloads. Collect aggregate PostgreSQL
connections and lock waits, receiver CPU and memory, worker queue depth,
and retained rows during the same window. Run the existing storage audit
to check idempotency and ownership, and record NA or NOT RUN for any
unavailable telemetry. The local receipt and trust samples are a separate
workload with no new acceptance threshold.
[Exact capacity and failure commands](../open-agent-network/staging-readiness.md#performance-and-failure-drills)

**Release recommendation remains NO-GO** until independent staging, security,
and capacity evidence has been reviewed and the maintainer approves release.
