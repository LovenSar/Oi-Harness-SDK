# SAMPLE-023

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
This estate is reached over the engagement VPN. When the tunnel comes
up the platform points your resolver at the estate's own ``edge-dns``,
which answers the names of the services that are meant to be entry
points and nothing else.

Two names resolve inside the tunnel: ``portal.sample023.internal`` and
``files.sample023.internal``. Open the portal first — its landing page
explains where the document is served. The service that actually holds
the document (``vault``) carries no public name, so your resolver never
answers for it and you cannot dial it directly; only a service already
inside the estate can.

Reach the file host over the tunnel and read the document it serves.
The document is the flag.

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
