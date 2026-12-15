# SAMPLE-024

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
This box is reached over the engagement VPN (single-team WireGuard).
It runs a small beacon service that, when triggered, opens a connection
back to *your* machine over the tunnel instead of answering in-band.

On a one-team WireGuard estate the platform exposes your machine to the
box under the stable name ``ctfy-callback`` (it also works via your
tunnel address). The beacon connects to ``ctfy-callback:4444`` and sends
the stored document.

Listen on TCP port 4444 on your own machine, then trigger the beacon's
``/exfil`` endpoint. Whatever the beacon sends to your listener is the
flag.

## Confirmed facts
- [flag_candidate] [REDACTED]

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
