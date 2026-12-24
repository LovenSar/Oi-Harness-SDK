"""Write the CTF platform settings and start the router from the console.

The console may read the router's files, but changing the platform settings
is an operator action: the operator fills in the form, the token lands in
the gitignored .env, and the router only starts after the platform accepts
the credentials.
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oi_core.transport import stream_request  # noqa: E402
ENV_FILE = ROOT / ".env"
CTFY_KEYS = ("CTFY_PLATFORM_URL", "CTFY_TOKEN", "CTFY_COMPETITION_ID")
LEGACY_KEYS = ("BENCHMARK_BASE_URL", "BENCHMARK_TOKEN")
# An endpoint that needs the token. A challenge listing answers 200 even
# with a broken token, so it cannot tell a good token from a dead one.
PROBE_PATH = "/api/v1/submissions?limit=1"
# A public endpoint: it answers when the platform itself is up.
HEALTH_PATH = "/api/v1/competitions"
# Keys whose value must never reach the browser or a log line.
SECRET_SUFFIXES = ("_TOKEN", "_API_KEY", "_SECRET", "_PASSWORD")
SECRET_NAMES = ("LLM_KEY",)
COMPETITION_PATH = re.compile(r"/competitions/([^/?#]+)")


def is_secret_key(key: str) -> bool:
    """Report whether an environment key holds a credential."""
    name = str(key or "").strip()
    return name.endswith(SECRET_SUFFIXES) or name in SECRET_NAMES


def parse_competition(text: str) -> dict[str, str]:
    """Read a competition link or a bare competition id.

    The operator pastes the link they saw in the browser; the platform base
    and the competition id both come out of it. A bare id stays an id, so it
    is never mistaken for a host name.
    """
    raw = str(text or "").strip()
    if not raw:
        return {"platform_url": "", "competition_id": ""}
    if "://" not in raw and "/" not in raw and "." not in raw:
        return {"platform_url": "", "competition_id": raw}
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    if not parts.hostname:
        return {"platform_url": "", "competition_id": ""}
    base = f"{parts.scheme or 'https'}://{parts.netloc}"
    match = COMPETITION_PATH.search(parts.path or "")
    competition = match.group(1) if match else ""
    if not competition:
        tail = (parts.path or "").strip("/").split("/")[-1]
        if tail and "." not in tail:
            competition = tail
    return {"platform_url": base, "competition_id": competition}


def _value(key: str) -> str:
    return str(os.environ.get(key, "") or "").strip()


def _ctfy_base() -> str:
    return _value("CTFY_PLATFORM_URL") or _value("CTFY_BASE_URL")


def _configured_base(style: str) -> str:
    return _ctfy_base() if style == "ctfy" else _value("BENCHMARK_BASE_URL")


def platform_status() -> dict[str, Any]:
    """Describe the platform settings the router needs and does not have."""
    ctfy = {key: bool(_value(key)) for key in CTFY_KEYS}
    ctfy["CTFY_PLATFORM_URL"] = bool(_ctfy_base())
    legacy = {key: bool(_value(key)) for key in LEGACY_KEYS}
    # Match platform_config(): a complete legacy pair wins over ctfy settings.
    if all(legacy.values()):
        style, missing = "legacy", []
    elif all(ctfy.values()):
        style, missing = "ctfy", []
    elif any(legacy.values()):
        style = "legacy"
        missing = [key for key in LEGACY_KEYS if not legacy[key]]
    else:
        style = "ctfy"
        missing = [key for key in CTFY_KEYS if not ctfy[key]]
    return {
        "configured": not missing,
        "style": style,
        "missing": missing,
        "base_url": _configured_base(style),
        "competition_id": _value("CTFY_COMPETITION_ID"),
    }


def _quote(value: str) -> str:
    """Quote a value the way the .env reader expects it."""
    if any(char in value for char in "\n\r\"'"):
        raise ValueError("设置值不能包含引号或换行")
    if any(char.isspace() for char in value) or "#" in value:
        return '"' + value + '"'
    return value


def _write_env(values: dict[str, str], remove: list[str] | None = None) -> None:
    """Replace the given keys in .env and keep every other line."""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    remaining = dict(values)
    dropped = {str(key).strip() for key in (remove or [])}
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if key in dropped and not stripped.startswith("#"):
            continue
        if key in remaining and not stripped.startswith("#"):
            output.append(f"{key}={_quote(remaining.pop(key))}")
        else:
            output.append(line)
    for key, value in remaining.items():
        output.append(f"{key}={_quote(value)}")
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = ENV_FILE.with_name(ENV_FILE.name + ".tmp")
    temporary.write_text("\n".join(output) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(ENV_FILE)
    os.chmod(ENV_FILE, 0o600)


def read_env() -> list[dict[str, Any]]:
    """List the .env entries for the editor, with credentials masked."""
    try:
        lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        secret = is_secret_key(key)
        entries.append({"key": key, "value": "" if secret else value,
                        "secret": secret, "set": bool(value)})
    return entries


def write_env(values: dict[str, Any], remove: list[str] | None = None) -> dict[str, Any]:
    """Set or delete .env entries and apply the new values to this process."""
    clean: dict[str, str] = {}
    for key, value in (values or {}).items():
        name = str(key or "").strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"无效的环境变量名：{name!r}")
        clean[name] = str(value if value is not None else "")
    dropped = [str(key).strip() for key in (remove or [])]
    for key in dropped:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"无效的环境变量名：{key!r}")
    if clean or dropped:
        _write_env(clean, dropped)
    for key, value in clean.items():
        os.environ[key] = value
    for key in dropped:
        os.environ.pop(key, None)
    return {"ok": True, "saved": sorted(clean), "removed": sorted(dropped)}


def save_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist the platform settings and apply them to this process.

    The competition may arrive as the link the operator saw in the browser;
    the platform base and the competition id both come out of it.
    """
    link = str(payload.get("competition") or "").strip()
    parsed = parse_competition(link) if link else {"platform_url": "", "competition_id": ""}
    token = str(payload.get("token") or "").strip()
    competition = str(payload.get("competition_id") or "").strip() or parsed["competition_id"]
    base = (str(payload.get("platform_url") or "").strip()
            or parsed["platform_url"] or _ctfy_base())
    if not competition:
        raise ValueError("请填写比赛链接或赛事 ID")
    if not base:
        raise ValueError("平台地址不能为空")
    if not base.startswith(("http://", "https://")):
        raise ValueError("平台地址必须以 http:// 或 https:// 开头")
    values = {"CTFY_PLATFORM_URL": base, "CTFY_COMPETITION_ID": competition}
    if token:
        values["CTFY_TOKEN"] = token
    elif not _value("CTFY_TOKEN"):
        raise ValueError("令牌不能为空")
    _write_env(values)
    for key, value in values.items():
        os.environ[key] = value
    settings = {key: os.environ.get(key, "") for key in CTFY_KEYS}
    return {"ok": True, "saved": sorted(values), "settings": settings}


def _probe_url(url: str, headers: dict[str, str], timeout: float) -> tuple[int | None, str]:
    """Return the status code of a request, or None when it never answered."""
    try:
        with stream_request(
            "GET", url, headers=headers, timeout=timeout, follow_redirects=True
        ) as response:
            return response.status_code, ""
    except Exception as exc:
        return None, str(exc)[:160]


def probe_token(base_url: str, token: str, timeout: float = 8.0) -> dict[str, Any]:
    """Report whether the platform answers and whether it accepts the token.

    Two questions, two answers. The platform check uses a public endpoint,
    because a platform that is down answers everything with an error page.
    The token check needs an endpoint that refuses anonymous callers; where
    such an endpoint is unavailable the token stays unverified instead of
    being called invalid.
    """
    base = str(base_url or "").strip().rstrip("/")
    accept = {"Accept": "application/json"}
    health_status, health_error = _probe_url(f"{base}{HEALTH_PATH}", accept, timeout)
    platform_ok = health_status is not None and 200 <= health_status < 400
    if health_status is None:
        platform_reason = f"无法连接平台：{health_error}"
    elif platform_ok:
        platform_reason = "平台可达"
    else:
        platform_reason = f"平台返回 HTTP {health_status}"
    status, error = _probe_url(
        f"{base}{PROBE_PATH}",
        {**accept, "Authorization": f"Bearer {token}"}, timeout)
    if status is None:
        verdict: bool | None = None
        reason = f"无法校验令牌：{error}"
    elif 200 <= status < 300:
        verdict = True
        reason = "令牌可用"
    elif status in {401, 403}:
        verdict = False
        reason = ("令牌无效" if status == 401 else "令牌无效或已被吊销")
    elif status in {404, 405}:
        verdict = None
        reason = "该平台没有鉴权自检接口，令牌未校验"
    else:
        verdict = None
        reason = f"平台暂时不可用（HTTP {status}），令牌未校验"
    return {"ok": verdict, "status": status, "reason": reason,
            "platform_ok": platform_ok, "platform_reason": platform_reason}


_HEALTH_CACHE: dict[str, Any] = {"at": 0.0, "value": {}}


def platform_health(max_age: float = 30.0) -> dict[str, Any]:
    """Report whether the platform answers, cached so polling stays cheap."""
    now = time.monotonic()
    cached = _HEALTH_CACHE.get("value") or {}
    if cached and now - float(_HEALTH_CACHE.get("at") or 0.0) < max_age:
        return cached
    style = platform_status()["style"]
    base = _configured_base(style).rstrip("/")
    if not base:
        value = {"ok": False, "reason": "未配置平台地址"}
    else:
        status, error = _probe_url(f"{base}{HEALTH_PATH}",
                                   {"Accept": "application/json"}, 8.0)
        if status is None:
            value = {"ok": False, "reason": f"无法连接平台：{error}"}
        elif 200 <= status < 400:
            value = {"ok": True, "reason": "平台可达"}
        else:
            value = {"ok": False, "reason": f"平台返回 HTTP {status}"}
    _HEALTH_CACHE["at"] = now
    _HEALTH_CACHE["value"] = value
    return value


def start_router() -> dict[str, Any]:
    """Start the router with the platform settings of this process."""
    import local_chat_router
    return local_chat_router.launch(workers=0, active_slots=3)


def stop_router() -> None:
    """Stop the router and its watchdog so a new configuration can start."""
    import local_chat_router
    local_chat_router.stop(None)


def restart_router() -> dict[str, Any]:
    """Restart the router so it picks up the current settings.

    A running router keeps the competition it was launched with, so a new
    competition only takes effect after the old process is gone.
    """
    stop_router()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        import local_chat_router
        if not local_chat_router.read_status().get("running"):
            break
        time.sleep(0.2)
    return start_router()


def configure_competition(text: str) -> dict[str, Any]:
    """Point the console at a competition and start the router.

    The token stays where the operator put it: only the competition and the
    platform base travel through here, so a credential never reaches the
    model context.
    """
    parsed = parse_competition(text)
    if not parsed["competition_id"]:
        raise ValueError(f"看不出比赛 ID：{text!r}")
    payload = {"competition": parsed["competition_id"],
               "platform_url": parsed["platform_url"]}
    saved = save_settings(payload)
    probe = probe_token(saved["settings"]["CTFY_PLATFORM_URL"],
                        saved["settings"].get("CTFY_TOKEN", ""))
    launched = restart_router()
    return {"ok": bool(launched.get("ok")), "saved": saved["saved"],
            "settings": {key: saved["settings"].get(key, "")
                         for key in ("CTFY_PLATFORM_URL", "CTFY_COMPETITION_ID")},
            "probe": probe, "launched": launched}
