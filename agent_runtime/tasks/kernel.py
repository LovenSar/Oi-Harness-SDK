"""Compatibility import. The implementation moved to ``oi_core.tasks.kernel``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tasks.kernel`` directly.
"""
from __future__ import annotations

from oi_core.tasks.kernel import (
    ChildRecord,
    ChildSpec,
    FORK_TOOL_PLACEHOLDER,
    FORK_WORKER_TAG,
    ForkOrigin,
    ForkPrefix,
    GLOBAL_CHILD_TOOL_DENY,
    MAX_CONCURRENT_CHILDREN,
    MAX_NESTING_DEPTH,
    RoleProfile,
    SubtaskKernel,
    SubtaskLimitError,
    _FORK_ORIGIN,
    _KIND_STATUS,
    _USAGE_FIELDS,
    child_spec_from_json,
    child_spec_to_json,
    completion_payload,
    effective_max_turns,
    filter_tools_for_profile,
    fork_origin_active,
    fork_origin_scope,
    messages_have_fork_tag,
    partition_completions,
    role_profile_from_payload,
    role_profile_payload,
)

__all__ = [
    "ChildRecord",
    "ChildSpec",
    "FORK_TOOL_PLACEHOLDER",
    "FORK_WORKER_TAG",
    "ForkOrigin",
    "ForkPrefix",
    "GLOBAL_CHILD_TOOL_DENY",
    "MAX_CONCURRENT_CHILDREN",
    "MAX_NESTING_DEPTH",
    "RoleProfile",
    "SubtaskKernel",
    "SubtaskLimitError",
    "_FORK_ORIGIN",
    "_KIND_STATUS",
    "_USAGE_FIELDS",
    "child_spec_from_json",
    "child_spec_to_json",
    "completion_payload",
    "effective_max_turns",
    "filter_tools_for_profile",
    "fork_origin_active",
    "fork_origin_scope",
    "messages_have_fork_tag",
    "partition_completions",
    "role_profile_from_payload",
    "role_profile_payload",
]
