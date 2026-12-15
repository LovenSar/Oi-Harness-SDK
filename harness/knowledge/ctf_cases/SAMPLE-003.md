# SAMPLE-003

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
The deploy team left a tiny TCP service running on the dev edge. It
ships with its own stripped binary (``healthcheckd``, downloadable as
an attachment).

Step 1: run ``strings healthcheckd`` on the binary and find the
command string that the service's ``help`` output does not list.

Step 2: connect to the service over the VPN and send that command —
it prints the host identifier, which is the flag.

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:14_
