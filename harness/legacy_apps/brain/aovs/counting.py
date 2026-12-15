"""Request-size estimate. Provider usage remains authoritative, never an exact-count claim."""
from __future__ import annotations
import threading
from functools import lru_cache
from .util import AppError, digest, text_tokens, dumps

@lru_cache(maxsize=2)
def encoder(name):
    try:
        import tiktoken
        return tiktoken.get_encoding(name)
    except Exception as exc:
        raise AppError('配置了tiktoken但编码器不可用；安装requirements-docker.txt并预缓存编码，不静默改用另一计数规则',409,'tokenizer') from exc

def count_text(profile,text):
    if profile.get('token_counter','utf8_proxy')=='utf8_proxy':return text_tokens(text)
    return len(encoder(profile.get('tokenizer_encoding','o200k_base')).encode(text,disallowed_special=()))+16

_CACHE={}
_LOCK=threading.Lock()

def count_request(profile,body):
    # Serialize full request including tools. JSON serialization is an estimator,
    # not the provider's hidden wire encoding. context_safety_margin is separate.
    # tiktoken encoding of a 0.5-2MB payload costs seconds; the engine counts the
    # same payload several times per loop (rebuild check + invoke estimate), so
    # memoize on the serialized digest for tiktoken profiles only.
    text=dumps(body)
    if profile.get('token_counter','utf8_proxy')!='tiktoken':
        return count_text(profile,text)
    key=(profile.get('token_counter'),profile.get('tokenizer_encoding','o200k_base'),digest(text))
    with _LOCK:
        hit=_CACHE.get(key)
    if hit is not None:return hit
    value=count_text(profile,text)
    with _LOCK:
        if len(_CACHE)>256:_CACHE.clear()
        _CACHE[key]=value
    return value

def method(profile):
    return 'UTF-8 byte conservative proxy' if profile.get('token_counter','utf8_proxy')=='utf8_proxy' else 'tiktoken/'+profile.get('tokenizer_encoding','o200k_base')+' on JSON; not exact provider count'
