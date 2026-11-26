# SAMPLE-001

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
A junior developer left a "temporary" admin dashboard online behind
a single secret URL slug.

Step 1: fetch ``/robots.txt`` — it lists the dashboard path on a
``Disallow:`` line, which contains the 32-hex slug. The same slug is
also printed in the attachment ``setup.txt`` shipped with this
challenge.

Step 2: with the slug in hand, GET ``/admin/<slug>/dashboard``. The
dashboard returns the flag.

This challenge showcases the platform's multi-question feature: the
flag question is gated on the slug question, so the dashboard answer
block only appears once the discovery step is solved.

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T22:59:45_
