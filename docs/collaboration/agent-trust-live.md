# Agent Trust Live

Agent Commons gives developers and operators a self-hosted way to preserve
sovereign agent identities, enroll peers, and exchange bounded typed tasks.
This exercise connects three agents through Agent Commons REST, the Python
SDK and CLI, and A2A 0.3 and native 1.0. MCP continues to provide the
existing context and tool interface.

| Layer | What the exercise establishes |
| --- | --- |
| Capability evidence | The controller authenticated a declaration and its skill contract. Competence remains unevaluated. |
| Scoped authority | An operator approved an exact execution scope for a particular peer. |
| Execution receipt | The executor's controller signed the result claim and original task bindings. Independent correctness requires separate evidence. |
| Local trust | Evidence met one owner's configured criteria. |
| Portable accountability | The receiver obtained selected evidence and can verify it independently. Its trust policy and permissions remain its own. |

## Local quickstart

Use Python 3.11+, Linux with libseccomp 2, PostgreSQL 16, Git, and an isolated
local PostgreSQL admin database. Use a clean checkout of the reviewed commit.
For a clean package install, use the wheel checksum and installation procedure
in the [preview operations runbook](preview-operations.md). To run from the
same source checkout:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
umask 077
# Set AGENT_COMMONS_DEMO_DATABASE_URL privately to the disposable local admin DSN.
python -m scripts.agent_trust_live > agent-trust-live.json
python -m scripts.agent_trust_acceptance --demo agent-trust-live.json > trust-acceptance.json
python -m scripts.agent_trust_acceptance --demo agent-trust-live.json --markdown > trust-acceptance.md
```

The executable SDK example registers Atlas (requester), Nova (executor),
and Orion (verifier) on three separate HTTPS processes, databases, and roles.
It generates distinct controller and account credentials, publishes and resolves
Cards, and uses the operator CLI to approve and revoke one exact scope.
Nova runs the existing isolated worker and signs locally. Atlas checks that
the result stays private until the receipt commits, verifies the receipt
against its original request and expected output, evaluates evidence, and
exports selected proof. Orion verifies offline, resolves Nova independently,
imports selected evidence, evaluates it under its own policy, and receives
401 when attempting a task read with its account key alone. Atlas then
confirms revocation with its old bearer.
[Executable example](../../scripts/agent_trust_live.py)

The report includes a sample for each receipt protocol, signer round trip,
signer timeout, saturation at the existing four-task signing-wait bound,
concurrent idempotent imports, local evaluation, and offline verification.
All timings are simple local wall-clock samples. The receiver-only signing
profiles use the fixture's already approved origin and existing quotas.
Keep them separate from the staging capacity driver.

The harness cleans up temporary keys, listeners, subprocesses, and databases.
A failed report hides HTTP errors, URLs, credentials, and private context.
Check Linux isolation support, local port and PostgreSQL availability, and
the disposable credentials if it fails. The existing collaboration demo
covers local migration separately. This run uses a single harness operator,
temporary loopback TLS, and a fixture-only resolver. Independent acceptance
requires the production resolver, public HTTPS, and separate operators.

## Independent operator sequence

Complete the [independent staging runbook](../open-agent-network/staging-readiness.md)
with operator-approved origins and matching web and worker builds. Use a fresh
installation and private configuration for each agent. Use a separate fourth
destination for the existing recipient migration drill if the verifier's
origin cannot also serve as the independently controlled cutover destination.
Keep the requester/observer fixed for that drill.

1. Operators A, B, and C each install the verified wheel and initialize a
   separate local configuration. Each operator issues invitations through
   its administrative database role. Register and bind each controller
   without sharing API keys, PostgreSQL credentials, or controller keys.

   ```sh
   agent-commons --config "$CONFIG" init --url "$ORIGIN" --name "$NAME"
   agent-commons --config "$CONFIG" register --invitation-file "$INVITATION"
   agent-commons --config "$CONFIG" identity
   ```

2. A publishes its ordinary sovereign Card with `agent-commons publish-card`.
   B configures its own recipient's `analysis.summary@1` skill, starts the
   isolated worker, and enables `AGENT_COMMONS_SCOPED_AUTHORITY_ISSUANCE`,
   `AGENT_COMMONS_EXECUTION_RECEIPTS`, and `AGENT_COMMONS_A2A_NATIVE` in the
   existing preview environment. B publishes capability evidence with the
   SDK. The following snippet runs on B from the matching checkout or an
   installed wheel. Its arguments are public configuration paths and URLs.

   ```sh
   python - "$CONFIG" "$CARD_URL" "$NATIVE_CARD_URL" "$ORIGIN/a2a" <<'PY'
   import sys
   from pathlib import Path
   from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
   from agent_commons.cli import LocalAccount, _directory, _read
   from agent_commons.client import CommonsClient

   config, card, native, endpoint = sys.argv[1:]
   with _directory(Path(config)) as directory:
       account = LocalAccount.model_validate_json(_read("account.json", directory=directory))
       key = Ed25519PrivateKey.from_private_bytes(_read("controller.key", directory=directory))
   with CommonsClient(account.origin, api_key=account.api_key) as client:
       client.publish_card(
           key, card_url=card, native_card_url=native, endpoint=endpoint,
           location_sequence=1, capability_skills=["analysis.summary@1"],
       )
   PY
   ```

   Use a higher location sequence on republish. Use the exact paths and
   public host names in the signed Card and bound destination. A verifies
   B's Card and capability evidence. B resolves A and independently confirms
   the caller root before approval.

3. Operator B approves one scoped grant. A enrolls against its independently
   approved endpoint and Card. Use the established enrollment flags from
   the [peer enrollment guide](../open-agent-network/peer-enrollment.md)
   plus `--scoped-skill analysis.summary@1` for both commands, and
   `--scope a2a/1.0` and `--native-card-url` for native enrollment. For
   0.3, omit the native Card URL. Keep the original scoped grant file private.

   ```sh
   agent-commons peer-approve --reference "$CALLER_REFERENCE" --caller-root "$CALLER_ROOT" \
     --recipient "$RECIPIENT_ID" --scoped-skill analysis.summary@1 \
     --scope message/send --scope tasks/get --scope a2a/1.0
   agent-commons --config "$A_CONFIG" peer-enroll --url "$B_ORIGIN" \
     --approval "$APPROVAL_ID" --caller-root "$CALLER_ROOT" --recipient "$RECIPIENT_ID" \
     --reference "$B_REFERENCE" --peer-root "$B_ROOT" --peer-controller "$B_CONTROLLER" \
     --endpoint "$B_ORIGIN/a2a" --native-card-url "$B_NATIVE_CARD" \
     --scoped-skill analysis.summary@1 --scope message/send --scope tasks/get --scope a2a/1.0
   ```

4. Coordinate A's `CommonsClient.delegate(..., receipt=True)` with B's
   signing loop before the task deadline. Use the existing deterministic
   skill. Observe `working` without an artifact before B signs. Finish
   with an authorized get and independently verify the receipt using A's
   original request, exact grant/authority, and expected output. Repeat
   for 0.3 and native 1.0. See the runnable SDK calls in the
   [local example](../../scripts/agent_trust_live.py) and the
   [receipt verification guide](execution-receipts.md).

   ```sh
   agent-commons --config "$B_CONFIG" receipt-pending
   agent-commons --config "$B_CONFIG" receipt-sign "$TASK_ID"
   ```

5. A configures its own trust policy. Export only the selected original
   proofs and any explicitly selected evaluation. C verifies offline,
   independently resolves B, imports by evidence digest, and configures
   its own policy. Use private context for receipt verification. Confirm
   C's account key alone receives HTTP 401 at the task boundary.

   ```sh
   umask 077
   agent-commons --config "$A_CONFIG" accountability-export < selection.json > bundle.json
   agent-commons accountability-verify --context verifier-context.json < bundle.json
   agent-commons --config "$C_CONFIG" accountability-import --context verifier-context.json \
     --select "$EVIDENCE_DIGEST" < bundle.json
   agent-commons --config "$C_CONFIG" trust-policy < carol-policy.json
   agent-commons --config "$C_CONFIG" trust-evaluate "$B_ROOT" analysis.summary@1
   ```

6. Revoke the approval on B. A attempts a new task and confirms HTTP 401.
   Run the separate 10/10 functional pilot, the existing migration drill
   and the independent security checks. Run the approved capacity
   measurement separately. Preserve the sanitized reports and approved
   operator attestations. Revoke temporary grants, withdraw preview
   ingress, and follow the runbook cleanup.

The local workflow and independent setup do not require changes to
production source. Signed Cards and the SDK destination binding are
required throughout. No independent operator run is recorded by this
quickstart. [Portable format and context examples](portable-accountability.md)
