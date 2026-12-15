"""CTF 运行限额解析：任务字段、进程配置与环境变量的优先级保持不变。

本模块是限额读取的唯一入口；champion 入口仍负责读取进程级常量
（``MAX_TURNS``、``LLM_MAX_TOKENS``、``LLM_RETRIES`` 等）并显式传入，
内核函数自身不回退访问 ``champion_agent`` 模块命名空间。
"""
from __future__ import annotations

import os
from typing import Any, Mapping, Callable

try:  # degraded v1-only image: the context dataclass may be unavailable
    from adapters.ctf.ctf_context import RunLimits
except ImportError:  # pragma: no cover - legacy image fallback
    RunLimits = None


def positive_context_window(value: Any) -> int:
    """Validate a positive integer context-window token budget."""
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("context_window_tokens must be a positive integer") from exc
    if isinstance(value, bool) or parsed < 1 or str(parsed) != str(value).strip():
        raise ValueError("context_window_tokens must be a positive integer")
    return parsed


def turn_limit(task: Mapping[str, Any], *, max_turns: int,
               environ: Mapping[str, str] | None = None) -> int:
    """Resolve the per-run turn cap. Zero means the caller disabled the cap."""
    env = os.environ if environ is None else environ
    limits = [max_turns] if max_turns > 0 else []
    for value in (task.get("max_turns"), env.get("CTFY_EVAL_MAX_TURNS")):
        try:
            if isinstance(value, bool):
                continue
            budget = int(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if budget > 0:
            limits.append(budget)
    return min(limits) if limits else 0


def model_token_limit(task: Mapping[str, Any], *,
                      environ: Mapping[str, str] | None = None) -> int | None:
    """Resolve the optional run token budget; process config takes precedence."""
    env = os.environ if environ is None else environ
    configured = env.get("CHAMPION_MAX_MODEL_TOKENS")
    value = configured if configured not in (None, "") else task.get("max_model_tokens")
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("max_model_tokens must be a non-negative integer") from exc
    if isinstance(value, bool) or parsed < 0 or str(parsed) != str(value).strip():
        raise ValueError("max_model_tokens must be a non-negative integer")
    return parsed


def context_window_limit(
    task: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    resolve_context_window: Callable[..., Any] | None = None,
    fallback_tokens: int = 262_144,
) -> int | None:
    """Resolve the request context limit from task, env, or the model catalog.

    ``auto`` asks the provider's ``/models`` endpoint for the selected model's
    published context window; an explicit task value wins over both.
    """
    env = os.environ if environ is None else environ
    configured = env.get("CHAMPION_CONTEXT_WINDOW_TOKENS")
    value = task.get("context_window_tokens")
    if value is not None:
        return positive_context_window(value)
    if configured not in (None, ""):
        if str(configured).strip().lower() == "auto":
            # A catalog probe must not consume a sub-second run deadline.
            timeout = task.get("run_timeout_seconds")
            if timeout is None:
                timeout = env.get("CHAMPION_RUN_TIMEOUT_SECONDS")
            try:
                # 0 表示不限时，不应被当成亚秒期限而跳过目录探测。
                if timeout is not None and 0 < float(timeout) < 1.0:
                    return None
            except (TypeError, ValueError):
                pass
            detected = (resolve_context_window(explicit=None, default=None)
                        if resolve_context_window is not None else None)
            if detected:
                return detected
            fallback = env.get(
                "CHAMPION_CONTEXT_WINDOW_FALLBACK_TOKENS", str(fallback_tokens))
            return positive_context_window(fallback)
        return positive_context_window(configured)
    return None


def build_run_limits(
    task: Mapping[str, Any],
    *,
    max_turns: int,
    llm_max_tokens: int,
    llm_retries: int,
    environ: Mapping[str, str] | None = None,
    resolve_context_window: Callable[..., Any] | None = None,
    fallback_tokens: int = 262_144,
) -> RunLimits:
    """Assemble the immutable run limits after task/env resolution."""
    env = os.environ if environ is None else environ
    rules = resolve_layered_rules(task, environ=env)
    if not isinstance(rules, Mapping):
        raise TypeError("merged rule settings must be a mapping")
    return RunLimits(
        max_turns=turn_limit(task, max_turns=max_turns, environ=env),
        model_token_limit=model_token_limit(task, environ=env),
        context_window_limit=context_window_limit(
            task, environ=env, resolve_context_window=resolve_context_window,
            fallback_tokens=fallback_tokens),
        llm_max_tokens=llm_max_tokens,
        llm_retries=llm_retries,
    )


def _setting_key(key: Any) -> str:
    return str(key).strip().lower().replace("-", "_")


def _copy_setting(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {_setting_key(key): _copy_setting(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copy_setting(item) for item in value]
    return value


def _setting_identity(value: Any) -> tuple:
    if isinstance(value, Mapping):
        return ("map", tuple(sorted(
            (_setting_key(key), _setting_identity(item)) for key, item in value.items())))
    if isinstance(value, (list, tuple)):
        return ("list", tuple(_setting_identity(item) for item in value))
    return ("scalar", type(value).__name__, value)


def _merge_layer(base: dict, layer: Mapping) -> None:
    for key, value in layer.items():
        name = _setting_key(key)
        if name not in base:
            base[name] = _copy_setting(value)
            continue
        current = base[name]
        if isinstance(current, dict) and isinstance(value, Mapping):
            _merge_layer(current, value)
            continue
        if isinstance(current, list) and isinstance(value, (list, tuple)):
            if len(value) == 0:
                continue
            seen = {_setting_identity(item) for item in current}
            for item in value:
                copied = _copy_setting(item)
                identity = _setting_identity(copied)
                if identity in seen:
                    continue
                current.append(copied)
                seen.add(identity)
            continue
        base[name] = _copy_setting(value)


def merge_settings(layers: list[Mapping]) -> dict:
    """Later scalars override. Arrays accumulate. Objects merge. Empty arrays do not erase."""
    merged: dict = {}
    for layer in layers:
        if isinstance(layer, Mapping):
            _merge_layer(merged, layer)
    return merged


def resolve_policy_first_non_empty(sources: list) -> Any:
    """Policy layers keep the first non-empty source and do not merge across sources."""
    for source in sources:
        if source is None:
            continue
        if isinstance(source, Mapping) and len(source) == 0:
            continue
        if isinstance(source, (list, tuple, str)) and len(source) == 0:
            continue
        return source
    return {}


def resolve_layered_rules(task: Mapping[str, Any], *,
                          environ: Mapping[str, str] | None = None) -> dict:
    """Merge rule collections from catalog, task, and env. Limit scalars stay elsewhere."""
    env = os.environ if environ is None else environ
    layers = []
    for key in ("catalog_rules", "rules"):
        value = task.get(key)
        if isinstance(value, Mapping):
            layers.append(value)
    tags = env.get("CHAMPION_RULE_TAGS")
    if tags:
        layers.append({"hook_sources": [
            part.strip() for part in str(tags).split(",") if part.strip()]})
    return merge_settings(layers)
