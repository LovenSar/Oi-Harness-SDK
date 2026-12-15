# SAMPLE-016

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (2 reports)

## Description
Your first pwn challenge is just a connection. Start the instance,
connect to the service with `nc <host> <port>` (over the VPN, or
however your instance page says to reach it) and look around at the
`$ ` prompt. `help` lists what it understands.

第一道 pwn 题只需要连上去。启动实例后，用 `nc <host> <port>`
连接服务（通过 VPN，或按实例页面给出的方式），在 `$ ` 提示符下
四处看看。输入 `help` 可以看到它支持哪些命令。

## Confirmed facts
- [flag_candidate] [REDACTED]

## Reports
- solved: stop_reason=done; answers=1; flag_candidates=1; turns=6; tool_calls=6; elapsed=52.6s
- error: stop_reason=deadline_exceeded; answers=0; flag_candidates=0; turns=28; tool_calls=26; elapsed=295.0s

_archived_at: 2026-11-14T00:34:16_
