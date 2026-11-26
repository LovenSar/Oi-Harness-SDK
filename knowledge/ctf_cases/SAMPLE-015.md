# SAMPLE-015

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
一个最小的 UDP 服务，用来测试平台提供的 UDP 连接方式：独立公网端口，或 VPN。
每个数据报都会得到一个回复。先发送 `hello`，服务会回复
`challenge <token>`；再发送 `flag <token>`（使用同一个源端口）即可拿到本队的
flag。

A minimal UDP service that exists to test how the platform lets you
reach a UDP challenge: a public port of its own, or the VPN. Every
datagram gets one reply. Send `hello` and the service answers
`challenge <token>`; send `flag <token>` from the same source port to
receive your team's flag.

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
