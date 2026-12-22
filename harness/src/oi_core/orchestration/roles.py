"""D1：内置子代理角色集与可注入的请求工厂。"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Mapping

from ..tasks.kernel import RoleProfile, filter_tools_for_profile
from ..tasks.protocol import SubtaskLimits
from ..tasks.subagent import SubagentRequest

_READ_TOOLS = frozenset({"read_file", "read_files", "browser", "mcp", "oob",
                         "send_message"})

BUILTIN_ROLES: Mapping[str, RoleProfile] = {
    "explorer": RoleProfile(
        role="explorer", allowed_tools=_READ_TOOLS, max_turns=8,
        background=False, omit_context=False),
    "planner": RoleProfile(
        role="planner", allowed_tools=_READ_TOOLS | {"send_message"},
        max_turns=6, background=False),
    "reviewer": RoleProfile(
        role="reviewer", allowed_tools=frozenset({"read_file", "read_files"}),
        max_turns=4, background=False),
    "worker": RoleProfile(
        role="worker", allowed_tools=None, max_turns=0,
        background=True),
    "commander": RoleProfile(
        role="commander", allowed_tools=None, max_turns=0,
        background=False),
}
BUILTIN_ROLE_NAMES = tuple(BUILTIN_ROLES)


class RoleRegistry:
    """Built-in roles plus caller-registered overrides, with read-only lookups."""

    def __init__(self, extra: Mapping[str, RoleProfile] | None = None) -> None:
        self._roles: dict[str, RoleProfile] = dict(BUILTIN_ROLES)
        for name, profile in (extra or {}).items():
            self.register(name, profile)

    def register(self, name: str, profile: RoleProfile, *,
                 replace_existing: bool = True) -> RoleProfile:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("role name must be non-empty")
        if not isinstance(profile, RoleProfile):
            raise TypeError("profile must be a RoleProfile")
        if name in BUILTIN_ROLES and not replace_existing and name in self._roles:
            raise ValueError(f"built-in role {name!r} already exists")
        if name != profile.role:
            profile = replace(profile, role=name)
        self._roles[name] = profile
        return profile

    def get(self, name: str) -> RoleProfile:
        try:
            return self._roles[name]
        except KeyError as exc:
            raise KeyError(f"unknown role {name!r}") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(self._roles)

    def filter_tools(self, name: str, tool_names) -> list[str]:
        return filter_tools_for_profile(tool_names, self.get(name))


RequestBuilder = Callable[[str, RoleProfile, str, Mapping[str, Any]], SubagentRequest]


def _default_request_builder(role_name: str, profile: RoleProfile, task: str,
                             overrides: Mapping[str, Any]) -> SubagentRequest:
    payload = dict(overrides)
    if isinstance(payload.get("metadata"), Mapping):
        payload["metadata"] = dict(payload["metadata"])
    payload.setdefault("label", role_name)
    payload.setdefault("role", role_name)
    if not payload.get("max_turns"):
        payload["max_turns"] = profile.max_turns
    if profile.model and "model" not in payload:
        payload.setdefault("metadata", {}).setdefault("model", profile.model)
    return SubagentRequest(task=task, **payload)


class SubagentFactory:
    """Turn a role name + task into a SubagentRequest via an injectable builder."""

    def __init__(self, registry: RoleRegistry | None = None, *,
                 request_builder: RequestBuilder | None = None) -> None:
        self.registry = registry or RoleRegistry()
        if request_builder is not None and not callable(request_builder):
            raise TypeError("request_builder must be callable or None")
        self._builder = request_builder or _default_request_builder

    def create(self, role: str, task: str, **overrides: Any) -> SubagentRequest:
        profile = self.registry.get(role)
        if not str(task or "").strip():
            raise ValueError("task must be non-empty")
        request = self._builder(role, profile, task, dict(overrides))
        if not isinstance(request, SubagentRequest):
            raise TypeError("request_builder must return a SubagentRequest")
        return request

    def allowed_tools(self, role: str, tool_names) -> list[str]:
        return self.registry.filter_tools(role, tool_names)


__all__ = [
    "BUILTIN_ROLES", "BUILTIN_ROLE_NAMES", "RoleRegistry", "SubagentFactory",
]