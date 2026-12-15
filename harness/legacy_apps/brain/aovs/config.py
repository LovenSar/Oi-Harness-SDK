from __future__ import annotations
import copy
import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit
from .util import AppError, atomic_json, integer, require_text

PRESETS = {
    "openai": {"name":"OpenAI", "base_url":"https://api.openai.com/v1", "protocol":"responses", "api_key_env":"OPENAI_API_KEY", "token_field":"max_completion_tokens"},
    "deepseek": {"name":"DeepSeek", "base_url":"https://api.deepseek.com/v1", "protocol":"chat", "api_key_env":"DEEPSEEK_API_KEY", "token_field":"max_tokens"},
    "gemini": {"name":"Gemini · OpenAI 兼容", "base_url":"https://generativelanguage.googleapis.com/v1beta/openai", "protocol":"chat", "api_key_env":"GEMINI_API_KEY", "token_field":"max_tokens"},
    "claude": {"name":"Claude · OpenAI 兼容", "base_url":"https://api.anthropic.com/v1", "protocol":"chat", "api_key_env":"ANTHROPIC_API_KEY", "token_field":"max_tokens"},
    "qwen": {"name":"Qwen · 百炼（核对地域）", "base_url":"https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "protocol":"chat", "api_key_env":"DASHSCOPE_API_KEY", "token_field":"max_tokens"},
    "grok": {"name":"Grok", "base_url":"https://api.x.ai/v1", "protocol":"chat", "api_key_env":"XAI_API_KEY", "token_field":"max_tokens"},
    "local": {"name":"本地 OpenAI 兼容服务", "base_url":"http://127.0.0.1:11434/v1", "protocol":"chat", "api_key_env":"LOCAL_MODEL_API_KEY", "token_field":"max_tokens"},
    "custom": {"name":"自定义兼容端点", "base_url":"https://example.com/v1", "protocol":"chat", "api_key_env":"CUSTOM_MODEL_API_KEY", "token_field":"max_tokens"},
}
DEFAULT_PROFILE = dict(id="demo", name="离线演示 · 非真实模型", provider="demo", protocol="mock", model="scripted-demo-v1",
                       base_url="", api_key_env="", context_window=32768, max_output_tokens=4096,
                       input_budget=16000, timeout=180, reasoning_effort="", token_field="max_tokens", extra_body={}, extra_headers={}, rebuild_every=4, vision=False, input_price_per_million=None, output_price_per_million=None,
                       reasoning_policy="configured", supported_reasoning_efforts=[], capability_source="",
                       token_counter="utf8_proxy", tokenizer_encoding="o200k_base", context_safety_margin=1024,
                       retrieval_candidates=16)
DEFAULT_CTFY = dict(base_url="https://ctfy.tsinghua.edu.cn", competition_id="", api_key_env="CTFY_TOKEN")
PROFILE_KEYS = set(DEFAULT_PROFILE)
BLOCKED_EXTRA = {"model", "messages", "input", "tools", "tool_choice", "stream", "store", "previous_response_id", "max_tokens", "max_completion_tokens", "max_output_tokens", "reasoning_effort", "reasoning"}


def validate_ctfy(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) - set(DEFAULT_CTFY):
        raise AppError("ctfy 配置字段无效")
    p = {**copy.deepcopy(DEFAULT_CTFY), **value}
    u = urlsplit(p["base_url"])
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in {"", "/"}:
        raise AppError("ctfy base_url 必须是无路径的 HTTPS 地址")
    if u.path == "/":
        p["base_url"] = u.scheme + "://" + u.netloc
    p["competition_id"] = require_text(p["competition_id"], "ctfy competition_id", 200, True)
    if p["competition_id"] and not all(c.isalnum() or c in "-_." for c in p["competition_id"]):
        raise AppError("ctfy competition_id 含非法字符")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*|", p["api_key_env"]):
        raise AppError("ctfy 密钥环境变量名无效")
    return p


def validate_endpoint(url: str) -> str:
    u = urlsplit(url)
    if u.scheme not in {"http", "https"} or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise AppError("Base URL 必须是无用户名、查询参数和片段的 HTTP(S) 地址")
    if u.scheme == "http" and u.hostname not in {"localhost", "127.0.0.1", "::1"} and u.hostname not in {h.strip() for h in os.getenv("AOVS_TRUSTED_HTTP_MODEL_HOSTS", "").split(",") if h.strip()}:
        raise AppError("远程模型默认须HTTPS；容器内可信HTTP模型须由操作员设置AOVS_TRUSTED_HTTP_MODEL_HOSTS精确名单（凭据明文风险）")
    if url.rstrip("/").endswith(("/chat/completions", "/responses", "/models")):
        raise AppError("Base URL 不要包含 /chat/completions、/responses 或 /models")
    try:
        _ = u.port
    except ValueError:
        raise AppError("端口无效")
    return url.rstrip("/")


def validate_profile(value: dict) -> dict:
    if not isinstance(value, dict):
        raise AppError("模型配置必须是对象")
    unknown = set(value) - PROFILE_KEYS
    if unknown:
        raise AppError("未知模型配置字段: " + ", ".join(sorted(unknown)))
    p = {**copy.deepcopy(DEFAULT_PROFILE), **value}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", p["id"]):
        raise AppError("模型配置 ID 仅允许字母、数字、下划线和连字符")
    for key, cap in [("name",120),("model",200),("provider",60)]:
        require_text(p[key], key, cap)
    if p["protocol"] not in {"chat", "responses", "mock"}:
        raise AppError("protocol 只能是 chat / responses / mock")
    if p["protocol"] != "mock":
        p["base_url"] = validate_endpoint(p["base_url"])
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*|", p["api_key_env"]):
        raise AppError("环境变量名无效")
    integer(p["context_window"], "context_window", 4096, 4_000_000)
    integer(p["max_output_tokens"], "max_output_tokens", 128, 500_000)
    integer(p["input_budget"], "input_budget", 2048, 3_000_000)
    integer(p["timeout"], "timeout", 10, 21600)
    integer(p["rebuild_every"], "rebuild_every", 1, 30)
    integer(p['context_safety_margin'],'context_safety_margin',1024,200000)
    integer(p['retrieval_candidates'],'retrieval_candidates',1,5000)
    if p['token_counter'] not in {'utf8_proxy','tiktoken'}:raise AppError('token_counter 应为 utf8_proxy / tiktoken')
    if p['tokenizer_encoding'] not in {'o200k_base','cl100k_base'}:raise AppError('请显式选择已安装的tokenizer编码')
    if p['reasoning_policy'] not in {'configured','highest'}:raise AppError('reasoning_policy 无效')
    levels=['none','minimal','low','medium','high','xhigh','max']
    supported=p['supported_reasoning_efforts']
    if not isinstance(supported,list) or any(not isinstance(x,str) or x not in levels for x in supported):raise AppError('supported_reasoning_efforts 必须是已核对档位数组')
    require_text(p['capability_source'],'capability_source',2000,True)
    if p['reasoning_policy']=='highest':
        if not supported or not p['capability_source'].strip():raise AppError('最高档位模式要求填写支持档位及能力依据，不猜测或降级')
        highest=max(supported,key=levels.index)
        if levels.index(highest)<levels.index('high'):raise AppError('最高研究档位至少需要high')
        if p['reasoning_effort'] and p['reasoning_effort']!=highest:raise AppError('reasoning_effort 与声明的最高档位冲突')
        p['reasoning_effort']=highest
    if p["input_budget"] + p["max_output_tokens"] + p['context_safety_margin'] > p["context_window"]:
        raise AppError("输入预算＋最大输出＋安全余量不能超过模型的实际窗口")
    if p["token_field"] not in {"max_tokens", "max_completion_tokens"}:
        raise AppError("Chat 输出字段必须为 max_tokens 或 max_completion_tokens")
    require_text(p["reasoning_effort"], "reasoning_effort", 30, True)
    if type(p["vision"]) is not bool:raise AppError("vision 必须为布尔值")
    for price_key in ("input_price_per_million","output_price_per_million"):
        value=p[price_key]
        if value is not None and (isinstance(value,bool) or not isinstance(value,(int,float)) or not 0<=value<=100000):raise AppError("价格必须为非负数或null；不会自动查询价格")
    if p["provider"] == "claude" and p["reasoning_effort"]:
        raise AppError("Claude 的 OpenAI 兼容层不提供等价 reasoning_effort；留空，或使用支持该能力的其他网关")
    for key in ("extra_body", "extra_headers"):
        if not isinstance(p[key], dict) or len(json.dumps(p[key], ensure_ascii=False)) > 16000:
            raise AppError(f"{key} 必须是小于16KB的对象")
    if set(p["extra_body"]) & BLOCKED_EXTRA:
        raise AppError("extra_body 不能覆盖协议、工具、模型或预算字段")
    for key, val in p["extra_headers"].items():
        if (not isinstance(val,str) or not re.fullmatch(r"[A-Za-z0-9-]+",key)
            or any(c in val for c in "\r\n") or key.lower() in {"authorization","host","content-length","content-type","cookie","x-api-key"}):
            raise AppError("扩展请求头无效；密钥只能通过专用输入/环境变量配置")
    return p


def check_research_profile(p):
    if p['context_window']<1_000_000:raise AppError('严格研究模式要求模型实际支持至少1M上下文')
    if p.get('reasoning_policy')!='highest':raise AppError('严格研究模式要求reasoning_policy=highest，不使用提供方默认档位')
    if not p.get('capability_source'):raise AppError('缺少模型能力依据')
    if p['provider']=='claude':raise AppError('Claude官方兼容层忽略reasoning_effort，不能保证最高档位；请选择有明确映射的接口')
    if p['input_budget']<int((p['context_window']-p['max_output_tokens']-p.get('context_safety_margin',1024))*.9):raise AppError('输入预算过小，未开放至少90%的可用窗口；核对输出预留及输入配置')
    return {'status':'declared_not_provider_certified','effective_effort':p['reasoning_effort'],'context_window':p['context_window']}


def credential_from_env(name):
    value=os.environ.get(name,'') if name else ''
    file=os.environ.get(name+'_FILE','') if name else ''
    if value:return value
    if not file:return ''
    try:
        data=Path(file).read_text('utf-8').strip()
    except OSError as exc:raise AppError('无法读取配置的密钥文件，请检查Docker secret挂载',400,'credential') from exc
    if len(data)>8192 or '\n' in data or '\r' in data:raise AppError('密钥文件格式无效',400,'credential')
    return data


def validate_credential(value, label='API key', allow_empty=True):
    require_text(value,label,8192,allow_empty)
    if '\n' in value or '\r' in value:raise AppError(label+' 不能包含换行')
    return value


def validate_search(provider, env):
    if provider not in {'arxiv','tavily','disabled'}:raise AppError('检索提供方必须为 arxiv / tavily / disabled')
    if not isinstance(env,str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',env):raise AppError('检索密钥环境变量无效')
    return {'provider':provider,'api_key_env':env}


def validate_saved_config(data, persisted):
    if not isinstance(data,dict) or type(data.get('schema_version')) is not int or data['schema_version']!=1:
        raise AppError('不支持的配置版本；请勿直接覆盖升级')
    data=copy.deepcopy(data)
    if not isinstance(data.get('profiles'),dict):raise AppError('模型配置集合无效')
    profiles={key:validate_profile(value) for key,value in data['profiles'].items()}
    if any(key!=value['id'] for key,value in profiles.items()):raise AppError('模型配置ID与存储名称不一致')
    data['profiles']=profiles
    data['ctfy']=validate_ctfy(data.get('ctfy') or {})
    search=data.get('search')
    if not isinstance(search,dict):raise AppError('检索配置无效')
    data['search']=validate_search(search.get('provider'),search.get('api_key_env'))
    if not isinstance(persisted,dict):raise AppError('密钥文件必须是对象')
    for key,value in persisted.items():
        if not isinstance(key,str):raise AppError('密钥名称无效')
        validate_credential(value,'持久密钥')
    return data,copy.deepcopy(persisted)


class Config:
    def __init__(self, directory: Path):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "config.json"
        self.secret_path = directory / "secrets.json"
        self.transaction_path = directory / 'config-transaction.json'
        self.lock = threading.RLock()
        self.ephemeral: dict[str,str] = {}
        self._write_failed=False
        self._pending_keys=[]
        # A committed journal rolls forward both files before any credential is used.
        # It contains only keys explicitly authorized for persistence, never session keys.
        if self.transaction_path.exists():
            try:
                journal=json.loads(self.transaction_path.read_text('utf-8'))
                if (not isinstance(journal,dict) or type(journal.get('schema')) is not int
                        or journal['schema']!=1 or set(journal)!={'schema','config','secrets'}):
                    raise AppError('配置保存记录无效；请保留文件并恢复备份')
                data,persisted=validate_saved_config(journal['config'],journal['secrets'])
                self._finish_transaction(data,persisted)
            except (OSError,ValueError,KeyError,TypeError) as exc:
                raise AppError('未完成配置保存无法恢复；请保留配置文件并检查磁盘或恢复备份',503,'configuration_unavailable') from exc
        if not self.path.exists():
            atomic_json(self.path, {"schema_version":1, "profiles":{"demo":DEFAULT_PROFILE}, "search":{"provider":"arxiv","api_key_env":"TAVILY_API_KEY"}, "ctfy":DEFAULT_CTFY})
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            self.persisted = json.loads(self.secret_path.read_text(encoding="utf-8")) if self.secret_path.exists() else {}
        except (OSError, json.JSONDecodeError) as exc:
            raise AppError(f"无法读取配置文件，请恢复备份: {exc}")
        self.data,self.persisted=validate_saved_config(self.data,self.persisted)

    def _check_ready(self):
        if self._write_failed:
            raise AppError('配置保存未完成，已停止使用配置；请检查磁盘后重启服务以恢复并核对',503,'configuration_unavailable')

    def _finish_transaction(self,data,persisted):
        atomic_json(self.secret_path,persisted)
        atomic_json(self.path,data)
        self.transaction_path.unlink()
        if os.name=='posix':
            fd=os.open(self.directory,os.O_RDONLY|getattr(os,'O_DIRECTORY',0))
            try:os.fsync(fd)
            finally:os.close(fd)

    def _commit(self,data,persisted,ephemeral):
        self._check_ready()
        self._pending_keys=list(persisted.values())+list(ephemeral.values())
        try:
            atomic_json(self.transaction_path,{'schema':1,'config':data,'secrets':persisted})
            self._finish_transaction(data,persisted)
        except OSError as exc:
            # Even fsync may fail after replace: do not continue with ambiguous files.
            self._write_failed=True
            raise AppError('配置保存未完成，已停止使用配置；请检查磁盘后重启服务以恢复并核对',503,'configuration_unavailable') from exc
        self.data,self.persisted,self.ephemeral=data,persisted,ephemeral
        self._pending_keys=[]

    def profile(self, profile_id: str) -> dict:
        with self.lock:
            self._check_ready()
            if profile_id not in self.data["profiles"]:
                raise AppError("模型配置不存在",404)
            return copy.deepcopy(self.data["profiles"][profile_id])

    def key(self, profile: dict) -> str:
        with self.lock:
            self._check_ready()
            active=self.data['profiles'].get(profile['id'])
            if active and any(profile.get(k)!=active.get(k) for k in ('protocol','base_url','api_key_env','extra_headers')):
                raise AppError('模型连接配置已更改，请重新读取配置后再调用；没有向旧连接发送新密钥',409,'configuration_changed')
            return self.ephemeral.get(profile["id"], "") or credential_from_env(profile.get("api_key_env", "")) or self.persisted.get(profile["id"], "")

    def public(self) -> dict:
        with self.lock:
            self._check_ready()
            result = copy.deepcopy(self.data)
            result["profiles"] = [dict(p, credential_present=bool(self.key(p)), credential_persisted=p["id"] in self.persisted) for p in result["profiles"].values()]
            result["search"]["credential_present"] = bool(os.getenv(result["search"].get("api_key_env", ""),"") or self.ephemeral.get("__search", "") or self.persisted.get("__search", ""))
            ctfy = copy.deepcopy(self.data["ctfy"])
            ctfy["credential_present"] = bool(credential_from_env(ctfy["api_key_env"]) or self.ephemeral.get("__ctfy", "") or self.persisted.get("__ctfy", ""))
            result["ctfy"] = ctfy
            result["presets"] = PRESETS
            return result

    def save_profile(self, value: dict, api_key: str | None = None, persist: bool = False) -> dict:
        p = validate_profile(value)
        if p["id"] == "demo" and p["protocol"] != "mock":
            raise AppError("demo 是保留的演示配置")
        if type(persist) is not bool:raise AppError('persist 必须为布尔值')
        if api_key is not None:validate_credential(api_key)
        with self.lock:
            self._check_ready()
            data=copy.deepcopy(self.data);persisted=self.persisted.copy();ephemeral=self.ephemeral.copy()
            data["profiles"][p["id"]] = p
            if api_key is not None:
                if api_key:
                    ephemeral[p["id"]] = api_key
                    if persist:
                        persisted[p["id"]] = api_key
                    else:
                        persisted.pop(p["id"],None)
                # Empty input means keep existing credential; deletion is a separate explicit action.
            self._commit(data,persisted,ephemeral)
        return copy.deepcopy(p)

    def forget_key(self, key: str) -> None:
        with self.lock:
            self._check_ready()
            persisted=self.persisted.copy();ephemeral=self.ephemeral.copy()
            ephemeral.pop(key,None);persisted.pop(key,None)
            self._commit(copy.deepcopy(self.data),persisted,ephemeral)

    def save_search(self, provider: str, env: str, key: str = "", persist: bool = False) -> None:
        search=validate_search(provider,env)
        validate_credential(key,'搜索密钥')
        if type(persist) is not bool:raise AppError('persist 必须为布尔值')
        with self.lock:
            self._check_ready()
            data=copy.deepcopy(self.data);persisted=self.persisted.copy();ephemeral=self.ephemeral.copy()
            data['search']=search
            if key:
                ephemeral["__search"] = key
                if persist:
                    persisted["__search"] = key
                else:
                    persisted.pop("__search",None)
            self._commit(data,persisted,ephemeral)

    def search_settings(self) -> tuple[dict,str]:
        with self.lock:
            self._check_ready()
            s = copy.deepcopy(self.data["search"])
            key = self.ephemeral.get("__search", "") or os.getenv(s["api_key_env"],"") or self.persisted.get("__search", "")
            return s,key

    def ctfy_settings(self) -> tuple[dict,str]:
        with self.lock:
            self._check_ready()
            s = copy.deepcopy(self.data["ctfy"])
            if os.getenv('AOVS_CTFY_BASE_URL'):
                s['base_url']=os.environ['AOVS_CTFY_BASE_URL']
                s=validate_ctfy(s)
            competition = os.getenv("AOVS_CTFY_COMPETITION", "")
            if competition:
                if not all(c.isalnum() or c in "-_." for c in competition):
                    raise AppError("AOVS_CTFY_COMPETITION 含非法字符")
                s["competition_id"] = competition
            key = self.ephemeral.get("__ctfy", "") or credential_from_env(s["api_key_env"]) or self.persisted.get("__ctfy", "")
            return s,key

    def redact(self, text: str) -> str:
        with self.lock:
            keys = list(self.ephemeral.values()) + list(self.persisted.values()) + self._pending_keys
            for p in self.data['profiles'].values():
                try:keys.append(credential_from_env(p.get('api_key_env','')))
                except AppError:pass
            keys += [os.getenv(self.data["search"].get("api_key_env",""),"")]
            try:keys.append(credential_from_env("AOVS_CHAMPION_TOKEN"))
            except AppError:pass
        try:
            with self.lock:
                keys.append(credential_from_env(self.data["ctfy"].get("api_key_env","")))
            if self.ephemeral.get("__ctfy"):
                keys.append(self.ephemeral["__ctfy"])
            if self.persisted.get("__ctfy"):
                keys.append(self.persisted["__ctfy"])
        except AppError:
            pass
        for key in sorted(set(keys), key=len, reverse=True):
            if key:
                text = text.replace(key,"[REDACTED]")
        return re.sub(r"(?i)(Bearer\s+)[^\s\"']+",r"\1[REDACTED]",text)
