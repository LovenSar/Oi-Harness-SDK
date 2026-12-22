"""兼容重导出：决赛封装守卫已归位到 ``adapters.datacon.final_pack_guard``。

保留本模块仅为兼容既有测试与脚本的导入路径；新装配代码应从 datacon
adapter 的钩子工厂（``build_final_pack_hooks``）取用守卫，控制台不再
直接 import 本模块。
"""
from __future__ import annotations

from adapters.datacon.final_pack_guard import (  # noqa: F401
    FinalPackGuard,
    build_final_pack_hooks,
)
