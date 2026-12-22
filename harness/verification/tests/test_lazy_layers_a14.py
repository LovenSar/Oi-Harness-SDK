"""A14 分层懒加载：第一层直接导入，重型层首次访问才加载。"""
from __future__ import annotations

import concurrent.futures
import importlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from oi_core.lazy import LazyExports, LazyModule


class LazyModuleTests(unittest.TestCase):
    def test_lazy_module_loads_once_and_proxies_attributes(self) -> None:
        calls: list[str] = []

        class FakeModule:
            answer = 42

        def loader(name: str):
            calls.append(name)
            return FakeModule()

        proxy = LazyModule("demo.module", loader=loader)
        self.assertFalse(proxy.loaded)
        self.assertEqual(proxy.answer, 42)
        self.assertTrue(proxy.loaded)
        self.assertEqual(proxy.load_count, 1)
        self.assertEqual(calls, ["demo.module"])
        self.assertEqual(proxy.answer, 42)
        self.assertEqual(proxy.load_count, 1)

    def test_lazy_module_is_thread_safe_and_rejects_bad_input(self) -> None:
        calls: list[str] = []
        gate = __import__("threading").Event()

        class FakeModule:
            value = "ready"

        def loader(name: str):
            calls.append(name)
            gate.wait(timeout=1.0)
            time.sleep(0.01)
            return FakeModule()

        proxy = LazyModule("demo.concurrent", loader=loader)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(lambda _: proxy.value, range(8)))
        self.assertEqual(values, ["ready"] * 8)
        self.assertEqual(calls, ["demo.concurrent"])
        self.assertEqual(proxy.load_count, 1)
        with self.assertRaises(AttributeError):
            _ = proxy.missing
        with self.assertRaises(ValueError):
            LazyModule("")


class LazyExportsTests(unittest.TestCase):
    def test_layers_load_only_on_first_symbol_access(self) -> None:
        exports = LazyExports("demo")
        exports.layer("base", {"Base": ".base:Base"})
        exports.layer("heavy", {"HeavyA": ".heavy:A", "HeavyB": ".heavy:B"})
        self.assertEqual(exports.declared_layers, ("base", "heavy"))
        self.assertEqual(exports.pending_layers, ("base", "heavy"))
        fake_modules = {
            "demo.base": mock.Mock(Base="base-value"),
            "demo.heavy": mock.Mock(A="heavy-a", B="heavy-b"),
        }
        with mock.patch("oi_core.lazy.importlib.import_module",
                        side_effect=lambda name: fake_modules[name]) as importer:
            self.assertEqual(exports.get("HeavyA"), "heavy-a")
            self.assertEqual(exports.loaded_layers, ("heavy",))
            self.assertEqual(exports.pending_layers, ("base",))
            self.assertEqual(importer.call_args_list[0].args, ("demo.heavy",))
            self.assertEqual(exports.get("HeavyA"), "heavy-a")
            self.assertEqual(importer.call_count, 1)
            self.assertEqual(exports.get("HeavyB"), "heavy-b")
            self.assertEqual(exports.get("Base"), "base-value")
            self.assertEqual(exports.loaded_layers, ("heavy", "base"))
            self.assertEqual([h["action"] for h in exports.history],
                             ["load", "load", "load"])
        with self.assertRaises(AttributeError):
            exports.get("Unknown")
        with self.assertRaises(KeyError):
            exports.load_layer("missing-layer")

    def test_load_layer_eagerly_loads_whole_layer_and_validates_declaration(self) -> None:
        exports = LazyExports("demo")
        exports.layer("heavy", {"A": ".heavy:A", "B": ".heavy:B"})
        fake = mock.Mock(A=1, B=2)
        with mock.patch("oi_core.lazy.importlib.import_module", return_value=fake):
            self.assertEqual(exports.load_layer("heavy"), ("A", "B"))
            self.assertEqual(exports.loaded_layers, ("heavy",))
        with self.assertRaises(ValueError):
            exports.layer("heavy", {"C": ".c:C"})
        with self.assertRaises(ValueError):
            exports.layer("other", {"A": ".x:A"})
        with self.assertRaises(ValueError):
            exports.layer("bad", {"C": "no-colon"})
        with self.assertRaises(ValueError):
            exports.layer("", {"C": ".c:C"})


class LayeredStartupTests(unittest.TestCase):
    def test_real_repo_startup_skips_optional_layers_until_accessed(self) -> None:
        script = textwrap.dedent("""
            import json, sys
            import oi_core, adapters.model
            initial = {
                "subagent": "oi_core.tasks.subagent" in sys.modules,
                "anthropic": "adapters.model.anthropic_messages" in sys.modules,
                "openai": "adapters.model.openai_chat" in sys.modules,
            }
            from oi_core.tasks import ChildRecord, SubagentDispatcher
            after_subagent = "oi_core.tasks.subagent" in sys.modules
            anthropic_cls = adapters.model.AnthropicMessagesAdapter
            after_anthropic = "adapters.model.anthropic_messages" in sys.modules
            from adapters.model.anthropic_messages import AnthropicMessagesAdapter as Direct
            print(json.dumps({
                "initial": initial,
                "after_subagent": after_subagent,
                "after_anthropic": after_anthropic,
                "same_class": anthropic_cls is Direct,
                "child_record": ChildRecord.__name__,
                "dispatcher": SubagentDispatcher.__name__,
            }))
        """)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
        output = subprocess.check_output(
            [sys.executable, "-X", "utf8", "-c", script], env=env, text=True)
        data = json.loads(output.strip().splitlines()[-1])
        self.assertEqual(data["initial"],
                         {"subagent": False, "anthropic": False, "openai": True})
        self.assertTrue(data["after_subagent"])
        self.assertTrue(data["after_anthropic"])
        self.assertTrue(data["same_class"])
        self.assertEqual(data["child_record"], "ChildRecord")
        self.assertEqual(data["dispatcher"], "SubagentDispatcher")

    def test_startup_benchmark_skips_heavy_layer_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            heavy = textwrap.dedent("""
                import time
                time.sleep(0.15)
                Heavy = "heavy-value"
            """)
            lazy_init = textwrap.dedent("""
                from oi_core.lazy import LazyExports
                _lazy = LazyExports(__name__)
                _lazy.layer("heavy", {"Heavy": ".heavy:Heavy"})
                def __getattr__(name):
                    return _lazy.get(name)
            """)
            eager_init = "from .heavy import Heavy\n"
            (root / "lazypkg").mkdir()
            (root / "lazypkg" / "__init__.py").write_text(lazy_init, encoding="utf-8")
            (root / "lazypkg" / "heavy.py").write_text(heavy, encoding="utf-8")
            (root / "eagerpkg").mkdir()
            (root / "eagerpkg" / "__init__.py").write_text(eager_init, encoding="utf-8")
            (root / "eagerpkg" / "heavy.py").write_text(heavy, encoding="utf-8")
            sys.path.insert(0, str(root))
            try:
                for name in ("lazypkg", "eagerpkg"):
                    sys.modules.pop(name, None)
                    sys.modules.pop(f"{name}.heavy", None)
                t0 = time.perf_counter()
                import lazypkg  # noqa: F401
                lazy_startup = time.perf_counter() - t0
                self.assertLess(lazy_startup, 0.10)
                self.assertNotIn("lazypkg.heavy", sys.modules)
                t1 = time.perf_counter()
                self.assertEqual(lazypkg.Heavy, "heavy-value")
                layer_cost = time.perf_counter() - t1
                self.assertGreaterEqual(layer_cost, 0.12)
                self.assertIn("lazypkg.heavy", sys.modules)

                t2 = time.perf_counter()
                import eagerpkg  # noqa: F401
                eager_startup = time.perf_counter() - t2
                self.assertGreaterEqual(eager_startup, 0.12)
                self.assertGreater(eager_startup - lazy_startup, 0.10)
            finally:
                sys.path.remove(str(root))
                for name in list(sys.modules):
                    if name.startswith(("lazypkg", "eagerpkg")):
                        del sys.modules[name]


if __name__ == "__main__":
    unittest.main()