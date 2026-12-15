"""Spawn-safe factory for Local Chat child runtimes."""
from __future__ import annotations

import importlib
import re
from typing import Any, Mapping

from oi_core.legacy import LegacyModelAdapter
from oi_core.tasks.process_worker import WorkerProduct
from subagent_process_runtime import build_agent_runtime

_SECRET_KEY = re.compile(r"(?:api[_-]?key|access[_-]?token|password|secret|credential|authorization)",
                         re.IGNORECASE)


def validate_public_model_config(value: Any, *, path: str = "config") -> None:
    """Reject obvious credential fields from JSON launch configuration."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} keys must be strings")
            if _SECRET_KEY.search(key):
                raise ValueError(
                    f"{path} contains credential-like field {key!r}; move it to private_config")
            validate_public_model_config(item, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            validate_public_model_config(item, path=f"{path}[{index}]")
        return
    if value is None or isinstance(value, (str, bool, int, float)):
        return
    raise TypeError(f"{path} contains a non-JSON model setting: {type(value).__name__}")


def _resolve_agent_factory(name: str):
    module_name, separator, attribute = name.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError("local process model factory must use module:callable syntax")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise ValueError("local process model factory is not callable")
    return factory


def build_worker(payload: Mapping[str, Any], private_config: Any,
                 channel: Any, cancel_event: Any) -> WorkerProduct:
    """Build a LegacyModelAdapter from an importable host model factory.

    The parent agent supplies ``process_worker_descriptor()`` returning an
    importable factory name, JSON-only model settings, and separate private
    configuration. Live Agent, Chat, executor, lock, and SQLite objects never
    cross the process boundary.
    """
    if not isinstance(payload, Mapping):
        raise TypeError("local worker payload must be an object")
    if not isinstance(private_config, Mapping):
        raise TypeError("local worker private config must be an object")
    factory_name = payload.get("model_factory")
    model_config = payload.get("model_config")
    if not isinstance(factory_name, str) or not isinstance(model_config, Mapping):
        raise ValueError("local worker payload lacks its model factory descriptor")
    validate_public_model_config(model_config)
    factory = _resolve_agent_factory(factory_name)
    model_agent = factory(dict(model_config), private_config.get("model_private_config"))
    if not callable(getattr(model_agent, "llm", None)):
        raise TypeError("local model factory must return an agent with llm(messages, ...)")
    model = LegacyModelAdapter(model_agent)
    return build_agent_runtime(payload, channel, cancel_event, model)
