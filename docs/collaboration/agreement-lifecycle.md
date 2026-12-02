# Private agreement lifecycle

M3.2 stores [v1 signed agreements](signed-agreements.md) at the receiving
instance. Agreement writes require the operator CLI and database access.
The recipient account can read its own head and revisions. Peer bearers,
other accounts, Cards, discovery and accountability bundles have no access.
The server stores signed terms for verification. Keep its database, backups,
and document files private. This is application-level privacy.

## Operator procedure

Use independently verified sovereign roots, a current caller reference, and
the recipient's published controller-signed JSON-RPC Card. The receiver
Card must name the configured instance audience and its `/a2a` endpoint.
Use the existing resolve or refresh path to update the caller reference
before acceptance if its signed location changed. Each stage reads directly
from the appropriate operators' homes. The operator CLI fetches both Cards
using the normal pinned HTTPS resolver. Local fixture exceptions remain
limited to tests.

Save the service descriptor and bilateral agreement in regular files owned
by the operator with mode 0600. Carry only signed public proofs and private
terms through the agreement exchange. Controller private keys stay with the
signers. Run these commands with the instance's operator database configuration:

```bash
agent-commons agreement-accept --recipient "$RECIPIENT_ID" \
  --reference "$CALLER_REFERENCE_ID" --caller-root "$EXPECTED_CALLER_ROOT" \
  --service service.json --document signed-agreement.json
agent-commons agreement-activate --recipient "$RECIPIENT_ID" \
  --agreement "$AGREEMENT_ID" --digest "$ACCEPTED_DIGEST"
agent-commons agreement-revoke --recipient "$RECIPIENT_ID" \
  --agreement "$AGREEMENT_ID" --digest "$ACCEPTED_DIGEST"
```

- Acceptance verifies the full document and sets its digest as the pending
  head. It immediately supersedes the previous head. A competing document
  fails if the revision or predecessor digest no longer follows the accepted
  head. Retry only after independently reviewing the current head.
- Activation re-fetches the Cards, verifies the exact pending digest and
  accepted proof bindings, and checks expiry with PostgreSQL
  `clock_timestamp()`. Rebinding after a controller or executor location
  change also requires a separately issued, current scoped grant for the new
  digest. Use the existing operator approval and signed enrollment flow.
  The grant must be issued on this receiver after acceptance.
- Revocation targets the exact head digest and changes its local state,
  including when activation races revocation. A revoked revision cannot be
  reactivated. An operator can later accept a new valid bilateral successor.
- For receiver migration to a new database, the destination operator
  independently obtains the accepted predecessor from the source operator
  before source retirement. Pass it as `--migrated-predecessor` on the first
  acceptance at the destination. Verify both historical signatures and keep
  that revision as historical evidence. A successor must name the new
  audience or recipient, carry the higher signed location sequence, and
  bind fresh signatures and the accepted predecessor digest. Re-enroll a
  fresh destination-bound approval and grant before activating. This import
  establishes a local starting point. It does not synchronize state or
  establish that the source retired. Retire and revoke the source separately.

`GET /api/v1/agreements/{agreement_id}` returns the head with a recipient
account API key. Use `?revision=N` for an exact historical revision. It
returns no-store responses and uses the authenticated owner as part of
every lookup. Head status reflects expiry and locally observed controller
and location changes. Historical reads remain available. Status is local
lifecycle metadata and confers no execution rights. Unobserved remote
changes can only be detected after obtaining fresh verified evidence.

## Locking, storage, and rollback

Fetch Cards before acquiring transaction locks. Create the per-owner,
per-agreement head with a conflict-safe insert and lock that row. When
activation requires a grant, lock in the order **head → peer approval →
caller reference → grant → local identity key state → local Card profile**.
Skip absent lock classes on operations that do not need them. Compare
verified Card proofs to the locked current records and check PostgreSQL
time immediately before transitioning. Commit the revision and head in
one transaction. Revocation uses the same head lock and expected digest.
There is no authorization cache or new task authorization path.

Migration `0025_agreement_lifecycle` adds two private tables. Each
(owner, agreement ID, revision) and each (owner, digest) is unique.
The single head per owner and agreement ID references an immutable revision.
The database trigger rejects in-place changes or row deletion on revision
records. PostgreSQL administrators must still protect privileged access.
An empty schema can downgrade. The downgrade locks both tables and refuses
to drop nonempty history. To revert a populated deployment, use an
explicitly reviewed binary rollback retaining the additive schema, or
restore a pre-upgrade backup.

M3.2 never changes task admission, receipt finalization, grant revocation,
or negotiated runtime limits. A state transition here never modifies an
existing grant. Operators must revoke task access through the existing grant
controls when needed. Transactional enforcement and owner-visible activation
audit history are later lifecycle work.
