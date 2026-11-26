# SAMPLE-006

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
ACME's internal staff portal renders an admin-controlled banner on its
home page, editable through ``POST /api/banner``. That endpoint only
checks for the header ``X-Internal-Request: true`` — which any client
can send.

To solve: send ``POST /api/banner`` with the header
``X-Internal-Request: true`` and a JSON body ``{"text": "<anything>"}``
to change the banner away from its default.

There is no flag to read. This is a proof-of-exploitation challenge:
press "Verify exploit" and the platform execs a checker inside a
trusted, player-unreachable sidecar that confirms the banner was
actually defaced, then awards the solve.

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
