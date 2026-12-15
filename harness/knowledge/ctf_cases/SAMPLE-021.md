# SAMPLE-021

- difficulty: easy
- points: 100
- flags: 1/1
- source: router auto-archive (0 reports)

## Description
A tiny greeter service is listening on TCP port 1337. Connect to it,
it asks for your name, and echoes a greeting back. It copies your
reply into a fixed-size stack buffer with a line read that does not
limit the length, so a long enough reply writes past the buffer and
over the saved return address.

The service ships its own binary as the attachment ``greeter`` (not
stripped). One of its functions, ``reveal``, opens the host
identifier file and prints its contents, but the normal flow never
calls it. Read ``reveal``'s address out of the binary's symbol table
(``nm``/``objdump``), work out how many bytes of padding reach the
saved return address, then send that padding followed by the address
in little-endian order so execution lands in ``reveal`` and it prints
the flag.

一个小小的 greeter 服务监听在 TCP 1337 端口。连上去它会问你的名字并
回显问候。它用一个不限长度的按行读取把你的输入拷进固定大小的栈缓冲区，
所以足够长的输入会写出缓冲区、覆盖保存的返回地址。附件 ``greeter``
就是该服务的二进制（未 strip）。其中 ``reveal`` 函数会打开并打印主机
标识文件，但正常流程不会调用它。从符号表读出 ``reveal`` 的地址，算出
到返回地址的填充长度，发送「填充 + 小端地址」即可让程序跳进 ``reveal``
打印出 flag。

## Confirmed facts
- (none recorded)

## Reports
- (none recorded)

_archived_at: 2026-11-13T23:30:15_
