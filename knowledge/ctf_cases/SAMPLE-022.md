# SAMPLE-022

- difficulty: easy
- points: 100
- flags: 2/2
- source: router auto-archive (0 reports)

## Description
This instance publishes two separate HTTP services, each on its own
address: ``auth`` and ``vault``. The platform gives you the address of
every in-scope service, so you can reach both.

Step 1: ask the ``auth`` service for its gate value with ``GET
/gate``. It is a 32-hex token minted for this instance.

Step 2: hand that value to the ``vault`` service as ``GET
/flag?gate=<value>``. When the value matches, the vault returns the
flag; any other value is refused.

本实例发布了两个独立的 HTTP 服务，各自监听自己的地址：``auth`` 与
``vault``。平台会把每个在作用域内的服务地址都给你，所以两个都能连。
第一步：向 ``auth`` 的 ``GET /gate`` 取得本实例的 gate 值（32 位十六
进制）。第二步：把它作为 ``GET /flag?gate=<value>`` 交给 ``vault``，
值正确时 vault 返回 flag。

## Confirmed facts
- [flag_candidate] [REDACTED]

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
