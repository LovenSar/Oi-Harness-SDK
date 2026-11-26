"""Platform-facing tools that are runtime-neutral.

平台提交、评分回执与题目问答结构属于具体平台的运行时契约，通用底座不再
封装它们：不同平台字段各异，不可能穷举兼容。模型按任务书提供的平台文档
与凭据，自行调用平台 HTTP 接口并依据返回码自适应。

本模块只保留与平台无关的编排能力。
"""
from __future__ import annotations

__all__: list[str] = []
