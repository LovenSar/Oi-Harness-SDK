# SAMPLE-019

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (1 reports)

## Description
This sample shows a question graded by `match: judge`: you change the
app's state, then submit a value, and the platform hands that value to
a trusted judge sidecar that reads the app's current state and decides.

1. Open your instance's home page. It shows the counter's value and
   lists the two API calls: one reads the value, one adds one to it.
2. Call the "add one" API until the value is at least 3.
3. Submit the counter's current value as a decimal integer, e.g. `3`.

The judge accepts the submission only if it is a whole number, equals
the counter's value at the moment you submit, and is 3 or more. A wrong
value counts as a wrong attempt.

本题演示 `match: judge`：先改变应用状态，再提交一个值，平台把提交值交给
一个选手碰不到的 judge 侧车，由它读取应用当前状态后裁决。

1. 打开实例首页，页面上显示计数器的值，并列出两个 API：一个读取当前值，
   一个把值加一。
2. 反复调用"加一"的 API，直到计数器不小于 3。
3. 以十进制整数提交计数器当前的值，例如 `3`。

只有提交值是整数、等于提交那一刻的计数器值、且不小于 3 时才判对；
提交错误的值会计入错误次数。

## Confirmed facts
- [flag_candidate] 3
- [flag_candidate] 3

## Reports
- solved: stop_reason=done; answers=1; flag_candidates=1; turns=12; tool_calls=115; elapsed=165.2s

_archived_at: 2026-11-14T01:07:38_
