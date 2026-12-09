# Agreement-Bound Collaboration Live

This local demonstration runs Atlas, Nova, and Orion on separate disposable
PostgreSQL databases and loopback HTTPS origins. Atlas and Nova sign the same
agreement with their own keys. Orion verifies the exported evidence against
separately received terms and locally resolved signed locations. Orion imports
only the capability proof and evaluates it under Orion's policy.

## Run locally

Use Python 3.11+, Linux with libseccomp 2, PostgreSQL 16, and Git. Follow the
[Trust Live setup](agent-trust-live.md#local-quickstart) and point the demo
environment variable at the disposable local PostgreSQL admin database.
Run from the repository checkout.

```bash
umask 077
python -m scripts.agent_agreement_live > agent-agreement-live.json
python -m scripts.agent_trust_acceptance --agreement --demo agent-agreement-live.json > agreement-acceptance.json
python -m scripts.agent_trust_acceptance --agreement --demo agent-agreement-live.json --markdown > agreement-acceptance.md
```

Report generation verifies that evidence matches the checkout commit. Use
the same checkout for the demo and report. To include complete automation
evidence, pass `--automation workflow.json` with GitHub Actions metadata
(`gh run view RUN_ID --json headSha,status,conclusion,url`). The run must
refer to the reviewed commit. On pull requests, the demo may run on a
synthetic merge checkout. Use the corresponding evidence for that checkout
and verify the PR workflow status separately.

## What the checks establish

1. Atlas resolves Nova's sovereign Card and independently verifies signed
   capability evidence and schema digests. The service descriptor is supplied
   out of band and parsed against those digests. There is no remote service
   descriptor discovery endpoint in this profile.
2. Atlas and Nova each parse and sign the immutable serialized terms.
   Nova's operator accepts and activates the exact revision using the CLI.
   The recipient account can read the agreement, while unauthenticated and
   foreign-instance credentials fail.
3. The operator uses `peer-approve --require-agreement` with the exact digest.
   Atlas enrolls a bound scoped grant through the SDK, submits tasks over
   A2A 0.3 and native A2A 1.0, and verifies the signed execution receipts.
   The test checks negotiated input rejection, budget and authority binding.
4. Orion resolves both parties independently, verifies the separately
   received agreement and receipt contexts, and evaluates selected evidence
   under its own policy. Orion's account credential cannot fetch peer tasks.
5. Nova revokes the agreement while another result awaits signing.
   The same grant cannot submit new work. The pending signature cannot
   publish an artifact or receipt. A completed result and its receipt
   remain retrievable, and an exact replay returns the historical result.

The JSON contains the tested commit, fixed check outcomes, and protocol
identifiers. Signed terms, task payloads, IDs, origins, keys and credentials
stay within the disposable fixture. The operator files are private and
temporary. The local resolver exception applies only to the existing
provisioned loopback fixture.

Run with `--usage` for the [optional usage accounting demonstration](usage-accounting.md).

## Security and acceptance boundaries

Run protocol, lifecycle, execution, receipt and accountability regressions
against a dedicated PostgreSQL test database.

```bash
pytest -q tests/test_agreements.py tests/test_agreement_lifecycle.py \
  tests/test_agreement_execution.py tests/test_execution_receipts.py \
  tests/test_accountability.py tests/test_agent_trust_acceptance.py
```

These tests cover malformed or invalid signatures, stale controllers, wrong
recipient and agreement bindings, expired terms, incompatible grants, replay,
and revocation races. The full workflow also runs migration, backup/restore,
legacy and native A2A SDK checks, packaging, and Docker tests.

The acceptance report tracks PASS, FAIL, BLOCKED and NOT RUN separately.
The integrated signed agreement migration/successor demo is **NOT RUN**.
The existing lifecycle tests cover signed successors and fresh destination
grants, and the existing collaboration demo covers sovereign migration.
Combining those requires provisioning and retiring another agreement-enabled
receiver. The independent staging, security, and capacity gates remain
**BLOCKED** without independent operator evidence. Local success does not
establish public interoperability or production readiness.

[Agreement execution and rollout](agreement-bound-execution.md) · [Stable gates](public-preview-acceptance.md)
