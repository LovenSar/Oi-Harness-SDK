"""Compatibility import. The CTF provider adapters moved to ``adapters.ctf.provider``.

This module stays so existing imports keep working while the adapter owns the
code.  New code should import ``adapters.ctf.provider`` directly.

平台回执解析（``PlatformVerifier`` / ``platform_decision`` /
``receipt_is_correct``）已移除：平台提交与回执字段属于运行时契约，由模型按
平台文档自行适配，通用底座不再解释任何平台的返回体。
"""
from __future__ import annotations

from adapters.ctf.provider import CTFModelAdapter, CTFToolExecutor

__all__ = [
    "CTFModelAdapter",
    "CTFToolExecutor",
]
