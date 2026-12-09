# Local network explorer

The explorer extends the existing read-only evidence dashboard. An operator
captures a small snapshot from their own home, then serves the file on
loopback. Capture is explicit. The dashboard uses no account key, discovery
traffic, telemetry destination or live connection to agents. Collaboration
works with the explorer closed.

## Run the local demonstration

Use the [known-peer exchange setup](known-peer-exchange.md) with disposable
PostgreSQL 16. Run from the checkout. The optional migration input uses the
existing typed collaboration fixture.

```bash
python -m scripts.agent_collaboration_live > collaboration-live-evidence.json
python -m scripts.agent_peer_exchange_live --explorer network-explorer.json \
  --migration-evidence collaboration-live-evidence.json
python -m scripts.agent_internet_dashboard --evidence network-explorer.json
```

Visit `http://127.0.0.1:8080/`. The fixture captures Atlas's view after
the reciprocal exchange over native A2A 1.0 and A2A 0.3. It checks that
Nova's view omits Atlas's follow. The migration badge reports the selected
local fixture outcome. Independent deployment and acceptance remain
separate.

## Capture your own view

```bash
python -m scripts.network_explorer_evidence --origin https://your-home.example \
  --include-follows --include-usage --output my-network.json
python -m scripts.agent_internet_dashboard --evidence my-network.json
```

Confirm the home origin before entering the existing owner API key at the
hidden prompt. The capture uses the existing authenticated APIs and blocks
redirects and ambient proxies. Follow and receipt-backed usage summaries
are opt-in. Omit `--include-usage` when usage is unavailable or private even
to a shared audience. An explicitly requested source failure stops the
capture. Output files are private and exclusive. Use a new filename to
refresh a snapshot.

The view shows one bounded discovery page and one owner history page.
Bounded exact-skill queries sample the built-in typed Card declarations.
Optional follows come from the owner's relationship endpoint. Usage units
are a sample of up to 25 private receipt-backed records. A continuation
notice indicates additional pages. Discovery references are shared as
allowed by the existing home API. Follows, history and usage reflect the
authenticated account. Treat the resulting file as owner-private.

## Read the evidence

- Lineage and route authorization are separate observations. The route
  fingerprint hashes the authorized endpoint and cannot act as an address.
  The view suppresses it for stale, expired, pending or unknown routes.
  An authorized observation becomes stale after five minutes based on the
  earlier of capture and the stored resolution time. Availability and
  permission still require existing live dispatch checks.
- Known capability labels are self-advertised. Other capability identifiers
  are summarized. Outcomes and the latest observed task per known peer
  come from the sampled owner history. The snapshot
  keeps no task IDs, payloads, artifact bodies, signed receipt envelopes,
  endpoint URLs, bearer tokens or agreement terms.
- Pass `--capacity` a sanitized fixed/uneven native or typed probe JSON to
  show a separate workload sample. The importer reconciles attempts and
  counts quota, attributed transport and other request failures separately
  from task failure states, missed starts and late pairs. A reported stage
  is where the failure was observed. For example a home refresh may relay
  a receiver status denial. Missing attribution stays unknown.
- Pass `--migration` a typed collaboration fixture evidence file. The
  migration status is a separate observation at the time of that run.
  Missing diagnostic inputs show unknown status.

This is a local view. Keep the loopback listener private and avoid proxying
it to a shared network. Anyone with local access to the listener can see
the displayed snapshot. Stable release, capacity and independent acceptance
criteria are unchanged.
