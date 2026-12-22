"""分层懒加载（A14）。

方向：核心首屏只加载第一层（基础类型/主适配器），重型或可选层（如
Anthropic 适配器、子代理运行时）在首次访问对应符号时才导入。两个小工具：

* ``LazyModule``：单模块代理，线程安全，首次属性访问才 import。
* ``LazyExports``：包级导出表，按层声明符号，配合模块级 ``__getattr__``。

两者只决定“何时导入”，不改变导入后的对象身份与行为；模块缓存仍由
``sys.modules`` 负责，重复访问不会二次执行模块代码。
"""
from __future__ import annotations

import importlib
import threading
from typing import Any, Callable, Mapping


class LazyModule:
    """线程安全的懒模块代理：构造廉价，首次访问属性才真正导入。"""

    def __init__(self, module_name: str,
                 loader: Callable[[str], Any] | None = None) -> None:
        if not isinstance(module_name, str) or not module_name.strip():
            raise ValueError("module_name must be a non-empty string")
        object.__setattr__(self, "_module_name", module_name)
        object.__setattr__(self, "_loader", loader or importlib.import_module)
        object.__setattr__(self, "_lock", threading.RLock())
        object.__setattr__(self, "_module", None)
        object.__setattr__(self, "load_count", 0)

    @property
    def module_name(self) -> str:
        return object.__getattribute__(self, "_module_name")

    @property
    def loaded(self) -> bool:
        return object.__getattribute__(self, "_module") is not None

    def load(self) -> Any:
        lock = object.__getattribute__(self, "_lock")
        with lock:
            module = object.__getattribute__(self, "_module")
            if module is None:
                module = object.__getattribute__(self, "_loader")(
                    object.__getattribute__(self, "_module_name"))
                object.__setattr__(self, "_module", module)
                object.__setattr__(self, "load_count",
                                   object.__getattribute__(self, "load_count") + 1)
            return module

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        return getattr(self.load(), name)

    def __dir__(self) -> list[str]:
        if not self.loaded:
            return ["load", "loaded", "module_name", "load_count"]
        return sorted(set(super().__dir__()) | set(dir(self.load())))

    def __repr__(self) -> str:
        state = "loaded" if self.loaded else "pending"
        return f"LazyModule({self.module_name!r}, {state})"


class LazyExports:
    """包级分层的懒导出表：每个符号归属一层，首次取值时加载该层模块。

    用法（包 ``__init__.py``）::

        _lazy = LazyExports(__name__)
        _lazy.layer("heavy", {"HeavyThing": ".heavy:HeavyThing"})
        def __getattr__(name): return _lazy.get(name)
    """

    def __init__(self, package: str) -> None:
        if not isinstance(package, str) or not package.strip():
            raise ValueError("package must be a non-empty string")
        self._package = package
        self._layers: dict[str, dict[str, tuple[str, str]]] = {}
        self._symbol_layer: dict[str, str] = {}
        self._cache: dict[str, Any] = {}
        self._loaded_layers: list[str] = []
        self._history: list[dict[str, str]] = []
        self._lock = threading.RLock()

    @property
    def package(self) -> str:
        return self._package

    def layer(self, name: str, symbols: Mapping[str, str]) -> None:
        """声明一层符号；值格式为 ``".相对模块:属性名"``。"""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("layer name must be a non-empty string")
        if not isinstance(symbols, Mapping):
            raise TypeError("layer symbols must be a mapping")
        parsed: dict[str, tuple[str, str]] = {}
        for symbol, target in symbols.items():
            if not isinstance(symbol, str) or not symbol.strip():
                raise ValueError("symbol name must be a non-empty string")
            if not isinstance(target, str) or ":" not in target:
                raise ValueError(f"bad layer target for {symbol!r}: expected 'module:attr'")
            module, attr = target.split(":", 1)
            if not module or not attr:
                raise ValueError(f"bad layer target for {symbol!r}: expected 'module:attr'")
            parsed[symbol] = (module, attr)
        with self._lock:
            if name in self._layers:
                raise ValueError(f"layer {name!r} already declared")
            overlap = [s for s in parsed if s in self._symbol_layer]
            if overlap:
                raise ValueError(f"symbols already declared: {', '.join(overlap)}")
            self._layers[name] = parsed
            for symbol in parsed:
                self._symbol_layer[symbol] = name

    @property
    def declared_layers(self) -> tuple[str, ...]:
        return tuple(self._layers)

    @property
    def loaded_layers(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._loaded_layers)

    @property
    def pending_layers(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(name for name in self._layers
                         if name not in self._loaded_layers)

    @property
    def history(self) -> tuple[dict[str, str], ...]:
        with self._lock:
            return tuple(dict(item) for item in self._history)

    def symbols(self) -> tuple[str, ...]:
        return tuple(self._symbol_layer)

    def _resolve(self, module: str) -> Any:
        full = module if module.startswith(self._package) else (
            f"{self._package}{module}" if module.startswith(".") else module)
        return importlib.import_module(full)

    def load_layer(self, name: str) -> tuple[str, ...]:
        """一次性导入某层的全部符号并缓存；未知层报 KeyError。"""
        with self._lock:
            if name not in self._layers:
                raise KeyError(f"unknown lazy layer: {name}")
            loaded: list[str] = []
            for symbol, (module, attr) in self._layers[name].items():
                if symbol not in self._cache:
                    value = getattr(self._resolve(module), attr)
                    self._cache[symbol] = value
                    self._history.append({"action": "load", "layer": name,
                                          "symbol": symbol, "module": module})
                loaded.append(symbol)
            if name not in self._loaded_layers:
                self._loaded_layers.append(name)
            return tuple(loaded)

    def get(self, name: str) -> Any:
        """取符号；只触发该符号所在层的导入并缓存结果。"""
        with self._lock:
            if name in self._cache:
                return self._cache[name]
            layer = self._symbol_layer.get(name)
            if layer is None:
                raise AttributeError(f"module {self._package!r} has no attribute {name!r}")
            module, attr = self._layers[layer][name]
            value = getattr(self._resolve(module), attr)
            self._cache[name] = value
            if layer not in self._loaded_layers:
                self._loaded_layers.append(layer)
            self._history.append({"action": "load", "layer": layer,
                                  "symbol": name, "module": module})
            return value

    def names(self) -> tuple[str, ...]:
        return tuple(self._symbol_layer)