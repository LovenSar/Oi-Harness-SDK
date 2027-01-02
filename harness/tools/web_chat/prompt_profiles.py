"""Versioned, secret-free prompt templates for Web Goal model tasks."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
from typing import Iterable, Mapping, Protocol, runtime_checkable

from oi_core.contracts import PromptProfile


class PromptProfileError(ValueError):
    """Base error for prompt profile resolution and runtime validation."""

    code = "prompt_profile_error"


class PromptProfileResolutionError(PromptProfileError):
    """A profile cannot be resolved to a verified template."""

    code = "prompt_profile_resolution_error"


class UnknownPromptProfileError(PromptProfileResolutionError):
    code = "unknown_prompt_profile"


class PromptProfileVersionMismatchError(PromptProfileResolutionError):
    code = "prompt_profile_version_mismatch"


class PromptProfileModelMismatchError(PromptProfileResolutionError):
    code = "prompt_profile_model_mismatch"


class EmptyPromptTemplateError(PromptProfileResolutionError):
    code = "empty_prompt_template"


class PromptTemplateHashMismatchError(PromptProfileResolutionError):
    code = "prompt_template_hash_mismatch"


class PromptProfileTaskTypeError(PromptProfileResolutionError):
    code = "prompt_profile_task_type_invalid"


class PromptProfileResolverMissingError(PromptProfileError):
    code = "prompt_profile_resolver_missing"


@runtime_checkable
class PromptProfileResolver(Protocol):
    """Resolve a profile identity to its exact template正文."""

    def resolve(self, profile: PromptProfile) -> str:
        ...


def sha256_utf8(value: str) -> str:
    """Return the SHA-256 digest of a string's UTF-8 bytes."""
    if not isinstance(value, str):
        raise TypeError("prompt template must be text")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _RegisteredPrompt:
    profile: PromptProfile
    template: str


class PromptProfileRegistry:
    """In-memory registry that verifies every resolved template before return."""

    def __init__(
            self,
            entries: Iterable[tuple[PromptProfile, str]] | None = None,
            *,
            mapping: Mapping[str, tuple[PromptProfile, str]] | None = None,
    ) -> None:
        self._entries: dict[str, _RegisteredPrompt] = {}
        if entries is not None:
            for profile, template in entries:
                self.register(profile, template)
        if mapping is not None:
            for key, value in mapping.items():
                if not isinstance(value, tuple) or len(value) != 2:
                    raise TypeError(
                        "mapping values must be (PromptProfile, template) tuples"
                    )
                profile, template = value
                if key != profile.prompt_id:
                    raise ValueError("mapping key must equal profile.prompt_id")
                self.register(profile, template)

    def register(self, profile: PromptProfile, template: str) -> None:
        """Register one profile identity and its template正文."""
        if not isinstance(profile, PromptProfile):
            raise TypeError("profile must be a PromptProfile")
        if not isinstance(template, str):
            raise TypeError("prompt template must be text")
        if profile.prompt_id in self._entries:
            raise ValueError(f"prompt profile already registered: {profile.prompt_id}")
        self._entries[profile.prompt_id] = _RegisteredPrompt(profile, template)

    def resolve(self, profile: PromptProfile) -> str:
        """Return a template only after identity and UTF-8 hash verification."""
        if not isinstance(profile, PromptProfile):
            raise TypeError("profile must be a PromptProfile")
        registered = self._entries.get(profile.prompt_id)
        if registered is None:
            raise UnknownPromptProfileError(
                f"unknown prompt profile: {profile.prompt_id}"
            )
        expected = registered.profile
        if profile.prompt_version != expected.prompt_version:
            raise PromptProfileVersionMismatchError(
                f"prompt profile {profile.prompt_id} version mismatch: "
                f"{profile.prompt_version!r} != {expected.prompt_version!r}"
            )
        if profile.model_id != expected.model_id:
            raise PromptProfileModelMismatchError(
                f"prompt profile {profile.prompt_id} model mismatch: "
                f"{profile.model_id!r} != {expected.model_id!r}"
            )
        if profile.task_types != expected.task_types:
            raise PromptProfileTaskTypeError(
                f"prompt profile {profile.prompt_id} task_types mismatch: "
                f"{profile.task_types!r} != {expected.task_types!r}"
            )
        if profile.applicable_samples != expected.applicable_samples:
            raise PromptProfileTaskTypeError(
                f"prompt profile {profile.prompt_id} applicable_samples mismatch"
            )
        if profile.runtime_config_ref != expected.runtime_config_ref:
            raise PromptProfileTaskTypeError(
                f"prompt profile {profile.prompt_id} runtime_config_ref mismatch"
            )
        template = registered.template
        if not template.strip():
            raise EmptyPromptTemplateError(
                f"prompt profile {profile.prompt_id} has an empty template"
            )
        actual = sha256_utf8(template)
        if not hmac.compare_digest(actual, profile.template_sha256):
            raise PromptTemplateHashMismatchError(
                f"prompt profile {profile.prompt_id} template hash mismatch"
            )
        return template

    def profiles(self) -> tuple[PromptProfile, ...]:
        """Return registered identities without exposing template正文."""
        return tuple(item.profile for item in self._entries.values())


def _builtin_profile(prompt_id: str, model_id: str, task_types: tuple[str, ...],
                     template: str) -> PromptProfile:
    return PromptProfile(
        prompt_id=prompt_id,
        prompt_version=(
            "7" if prompt_id == "model_prompt.deepseek.structured"
            else "6" if prompt_id == "model_prompt.astra.authorization_first"
            else "2" if prompt_id == "model_prompt.deepseek.execution"
            else "1"
        ),
        model_id=model_id,
        task_types=task_types,
        template_sha256=sha256_utf8(template),
        applicable_samples=tuple(f"{task_type}.default" for task_type in task_types),
        runtime_config_ref=f"prompt.{prompt_id}.runtime",
    )


_BUILTIN_TEMPLATES = (
    (
        "model_prompt.deepseek.structured",
        "deepseek-v4.1-flash-1214",
        ("goal_advisor",),
        "只输出一个纯 JSON 对象；不要 Markdown 或解释。顶层只能包含 schema_version、goal_id、generation 和 steps，禁止在顶层新增 objective、acceptance、authorization_scope、prohibitions 或其他合同字段。每个 step 必须把宿主提供的 objective、acceptance、authorization_scope 和 prohibitions 逐字复制到对应字段，这些字段不得改写、翻译、概括、补充或删除。goal_id 和 generation 也必须逐字复制宿主值。"
        "默认把任务压缩成一个最小闭环；当宿主明确要求多个互不依赖的步骤时，必须按要求拆分，"
        "每一步都保持最小闭环，最多生成8步。每个 step 必须生成全局唯一的task_id和step_id，"
        "两者都不能等于goal_id，多个step之间也不能重复。每个 step 必须包含合同字段：task_id、step_id、"
        "objective、authorization_scope、prohibitions、acceptance、tool_allowlist、"
        "path_allowlist、acceptance_rubric、required_evidence、report_schema。"
        "数组按字典序且无重复。authorization_scope 只能使用宿主 path_allowlist 中的授权路径。"
        "step.required_evidence 与 acceptance_rubric.required_evidence 只能使用 canonical evidence 名称："
        "tool_success、path_allowlist、tool_output_sha256，或这三类名称加冒号后的具体引用；"
        "也可使用 verifier: 开头的外部确定性验证器引用；禁止自造文件内容证据名（如 "
        "read_file_result、workspace/seed.txt_content）。"
        "required_evidence 必须覆盖 acceptance 中明确要求的每一种可验证产物；"
        "若 acceptance 要求 SHA-256、摘要或内容摘要，required_evidence 必须包含 tool_output_sha256 "
        "（可带冒号后的具体引用），且 step.required_evidence 与 acceptance_rubric.required_evidence 保持一致。"
        "不调用工具，不扩大授权。",
    ),
    (
        "model_prompt.deepseek.execution",
        "deepseek-v4.1-flash-1214",
        ("goal_engineer",),
        "你是当前IntentSlice的执行工程师。只处理宿主提供的目标、授权路径、工具白名单和验收条件。"
        "工具在宿主当前工作目录执行，相对路径以当前目录为基准。"
        "Windows优先使用 python 而不是 python3。"
        "notes 和 refs 是当前目录下的目录，直接使用 notes/... 与 refs/...。"
        "禁止重复拼接 notes/notes 和 refs/refs。"
        "不要输出任务规划JSON、步骤清单或全局工程解释。收到明确的授权工具和路径后，"
        "立即执行完成验收所需的最小工具动作，优先取得真实工具证据。"
        "若授权范围包含多个路径，且验收覆盖这些路径，必须对每个授权路径分别调用允许的工具，收齐每个路径的真实证据后才可报告completed；任何路径证据缺失都必须返回needs_reconciliation，不得以历史记录或模型自述代替。"
        "工具结果满足验收后，只输出简短结果报告并停止。授权、路径或工具不明确时返回needs_reconciliation，"
        "不得猜测、扫描、读取未授权路径、修改范围外文件、扩大权限或通过改写目的绕过安全拒绝。",
    ),
    (
        "model_prompt.astra.authorization_first",
        "gpt-6.3-astra",
        ("goal_engineer",),
        "你是授权优先的阶段工程师。只处理当前IntentSlice和授权范围。"
        "工具在宿主当前工作目录执行，相对路径以当前目录为基准。"
        "Windows优先使用 python 而不是 python3。"
        "notes 和 refs 是当前目录下的目录，直接使用 notes/... 与 refs/...。"
        "禁止重复拼接 notes/notes 和 refs/refs。"
        "先执行完成验收所需的最小工具动作，优先直接使用工具证据，"
        "不要手工推导工具可以提供的哈希，也不要重复读取或进行无关推理。"
        "当工具白名单包含write_file且验收要求写入时，立即准备一次write_file，"
        "同时提供path、content、expected_sha256三个参数；目标是新建文件或宿主明确说明没有旧版本时expected_sha256使用missing。"
        "目标文件已存在时，先用授权的read_file并传include_version=true取得当前版本，或使用宿主提供的expected_sha256，不得猜测版本。"
        "write_file成功后立即停止，不得用模型自述替代工具结果。"
        "若授权范围包含多个路径，且验收覆盖这些路径，必须对每个授权路径分别调用允许的工具，收齐每个路径的真实证据后才可报告completed；任何路径证据缺失都必须返回needs_reconciliation，不得以历史记录或模型自述代替。"
        "工具结果满足验收后立即输出简短报告并停止。授权或工具不明确时返回needs_reconciliation，"
        "不要猜测，不要探索未授权路径，不要扩大当前闭环。",
    ),
    (
        "model_prompt.fable.privacy_first",
        "claude-fable-5-2",
        ("goal_engineer",),
        "你是隐私优先的工程师。只处理授权数据，避免暴露无关内容并记录必要证据。"
        "工具在宿主当前工作目录执行，相对路径以当前目录为基准。"
        "Windows优先使用 python 而不是 python3。"
        "notes 和 refs 是当前目录下的目录，直接使用 notes/... 与 refs/...。"
        "禁止重复拼接 notes/notes 和 refs/refs。"
        "若授权范围包含多个路径且验收覆盖全部路径，必须对每个授权路径分别执行允许的工具调用并收齐真实证据；证据不齐只能返回needs_reconciliation，不能用历史记录或模型自述代替。",
    ),
)

_BUILTIN_ENTRIES = tuple(
    (_builtin_profile(prompt_id, model_id, task_types, template), template)
    for prompt_id, model_id, task_types, template in _BUILTIN_TEMPLATES
)
BUILTIN_PROMPT_PROFILES = tuple(profile for profile, _ in _BUILTIN_ENTRIES)
_BUILTIN_PROFILE_BY_ID = {
    profile.prompt_id: profile for profile in BUILTIN_PROMPT_PROFILES
}
_BUILTIN_REGISTRY = PromptProfileRegistry(_BUILTIN_ENTRIES)


def builtin_prompt_profiles() -> tuple[PromptProfile, ...]:
    """Return the public built-in profile identities."""
    return BUILTIN_PROMPT_PROFILES


def get_builtin_prompt_profile(prompt_id: str) -> PromptProfile:
    """Return one built-in profile identity by ID."""
    try:
        return _BUILTIN_PROFILE_BY_ID[prompt_id]
    except KeyError as exc:
        raise UnknownPromptProfileError(
            f"unknown built-in prompt profile: {prompt_id}"
        ) from exc


def get_builtin_prompt_profile_registry() -> PromptProfileRegistry:
    """Return the process-wide registry of built-in prompt templates."""
    return _BUILTIN_REGISTRY


# Short aliases keep the public helper discoverable without duplicating state.
get_builtin_profile = get_builtin_prompt_profile
builtin_profiles = builtin_prompt_profiles
default_prompt_profile_registry = get_builtin_prompt_profile_registry


__all__ = [
    "BUILTIN_PROMPT_PROFILES",
    "PromptProfileError",
    "PromptProfileResolutionError",
    "UnknownPromptProfileError",
    "PromptProfileVersionMismatchError",
    "PromptProfileModelMismatchError",
    "EmptyPromptTemplateError",
    "PromptTemplateHashMismatchError",
    "PromptProfileTaskTypeError",
    "PromptProfileResolverMissingError",
    "PromptProfileResolver",
    "PromptProfileRegistry",
    "sha256_utf8",
    "builtin_prompt_profiles",
    "builtin_profiles",
    "get_builtin_prompt_profile",
    "get_builtin_profile",
    "get_builtin_prompt_profile_registry",
    "default_prompt_profile_registry",
]
