# Photon sidecar

Small Node 24+ helper that bridges Hermes Agent to Photon's Spectrum SDK
(`spectrum-ts`).  Hermes is Python; Photon has no public HTTP
send-message endpoint today; replies therefore go through this sidecar.

The sidecar:

- runs `Spectrum({ projectId, projectSecret, providers: [imessage.config()] })`
- exposes a loopback-only HTTP control channel for the Python adapter
  to push send/typing requests (auth via `X-Hermes-Sidecar-Token`)
- drains the inbound message stream so `spectrum-ts` keeps its
  reconnect/heartbeat machinery alive and Hermes can receive inbound messages
  over the adapter's loopback `GET /inbound` stream

## Install

```bash
cd plugins/platforms/photon/sidecar
npm ci
```

The plugin runs `npm ci` during `hermes photon setup` and falls back to
`npm install` if it needs to resolve the lock again.

## Selector compatibility

The Open Graph scraper uses Cheerio, cheerio-select, css-select and
htmlparser2. Their domutils 3 ranges are affected by GHSA-42h4-gpjh-8xhf
and four related advisories. The sidecar passes all four consumers through
`domutils-compat`. It re-exports domutils 4.1.2 and supplies the missing
`isTag` predicate from domhandler for the selector engines.

Keep both adapter files beside the manifests in the Docker build and in
profile mirrors. The mirror timestamps a changed lock at refresh time so
an image older than the last profile install still triggers an upgrade.
Unchanged locks keep their timestamps. Run `npm ls domutils --all` after
`npm ci` and verify the registry package is at least 4.1.0. From the repo
root run `pnpm --dir tests-js exec vitest run css-what-compat.test.mjs`
to check real selectors and Open Graph metadata extraction. Remove the
adapter and its overrides once the consumers support the fixed engine.

## Run standalone

For debugging:

```bash
PHOTON_PROJECT_ID=... PHOTON_PROJECT_SECRET=... \
PHOTON_SIDECAR_PORT=8789 PHOTON_SIDECAR_TOKEN=$(openssl rand -hex 16) \
node index.mjs
```

In normal use, the Python adapter supervises this process — start,
restart on crash, kill on shutdown — and never asks the user to run
it by hand.

## Why a sidecar at all?

Photon's Spectrum send path is exposed through the TypeScript SDK's
`Space.send(...)` API. Hermes is Python, so replies go through this sidecar
until Photon ships a public HTTP send endpoint.

When Photon ships an HTTP send endpoint, the plan is to retire this
sidecar entirely and call it directly from Python.  The plugin's
outbound code path is already isolated behind small helpers
(`_sidecar_send`, `_sidecar_send_richlink`, and `_sidecar_send_attachment` in
`adapter.py`) to make that swap localized.
