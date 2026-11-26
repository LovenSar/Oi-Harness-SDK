# SAMPLE-005

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (1 reports)

## Description
The on-call analyst grabbed a multi-layer archive off a workstation
during an incident response.

Step 1: unzip the attachment ``archive.zip`` — it contains an inner
archive ``layer2.zip``.

Step 2: unzip ``layer2.zip`` — inside is ``layer3/inventory.txt``.
That file holds the identifier, which is the flag.

## Confirmed facts
- [flag_candidate] [REDACTED]
- [flag_correct] [REDACTED]

## Reports
- solved: stop_reason=done; answers=1; flag_candidates=1; turns=5; tool_calls=4; elapsed=47.6s

_archived_at: 2026-11-13T16:55:36_
