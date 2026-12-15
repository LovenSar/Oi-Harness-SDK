from __future__ import annotations
import copy
import inspect
import json
import os
import re
from dataclasses import dataclass,field
from .net import json_request
from .util import AppError,dumps,uid

try:
    from agent_runtime.gateway_headers import gateway_session_headers
except ImportError:  # 打包或缺模块时的兜底，避免硬依赖
    gateway_session_headers = None

# 进程内稳定的会话标识，让 OpenCode 网关在多轮之间保持同一会话。
_GATEWAY_SESSION_ID = os.environ.get("LLM_SESSION_ID") or uid("aovs-")


def _gateway_headers(base_url: str) -> dict:
    if gateway_session_headers is None:
        return {}
    return gateway_session_headers(base_url, _GATEWAY_SESSION_ID)

@dataclass
class ModelResult:
    text: str
    calls: list[dict]
    native_items: list[dict]
    finish: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    incomplete: bool = False
    blocked: bool = False


def build_request(profile: dict,instructions: str,history: list[dict],tools: list[dict] | None = None) -> dict:
    p=profile
    body={"model":p["model"],"stream":False}
    if p["protocol"]=="responses":
        body.update(instructions=instructions,input=copy.deepcopy(history),max_output_tokens=p["max_output_tokens"],store=False)
        if tools:
            body["tools"]=[{"type":"function","name":t["function"]["name"],"description":t["function"]["description"],
                            "parameters":t["function"]["parameters"],"strict":False} for t in tools]
        if p["reasoning_effort"]:body["reasoning"]={"effort":p["reasoning_effort"]}
        if p["provider"]=="openai":body["include"]=["reasoning.encrypted_content"]
    else:
        body["messages"]=[{"role":"system","content":instructions},*copy.deepcopy(history)]
        body[p["token_field"]]=p["max_output_tokens"]
        if tools:body["tools"]=copy.deepcopy(tools)
        if p["reasoning_effort"]:body["reasoning_effort"]=p["reasoning_effort"]
    body.update(copy.deepcopy(p["extra_body"]))
    return body


def _usage(data: dict) -> tuple[int | None,int | None]:
    u=data.get("usage") or {}
    if not isinstance(u,dict):return None,None
    i=u.get("input_tokens",u.get("prompt_tokens"))
    o=u.get("output_tokens",u.get("completion_tokens"))
    return (i if type(i) is int and i>=0 else None,o if type(o) is int and o>=0 else None)


def _tool_call(call_id, name, arguments) -> dict:
    if not isinstance(call_id,str) or not call_id.strip() or not isinstance(name,str) or not name.strip():
        raise AppError("工具调用标识和名称必须为非空字符串",502,"protocol")
    if not isinstance(arguments,str):raise AppError("工具调用 arguments 必须为字符串",502,"protocol")
    return {"id":call_id,"name":name,"arguments":arguments}


def parse_result(protocol: str,data: dict) -> ModelResult:
    if not isinstance(data,dict):raise AppError('模型响应必须为JSON对象',502,'protocol')
    if data.get("error"):
        raise AppError("模型返回 error: "+dumps(data["error"])[:1500],502,"provider_error")
    calls=[];items=[];texts=[];blocked=False
    if protocol=="responses":
        finish=data.get("status","unknown")
        if not isinstance(finish,str) or finish not in {"completed","incomplete"}:
            raise AppError("不支持的 Responses 状态: "+str(finish),502,"protocol")
        output=data.get('output',[])
        if not isinstance(output,list):raise AppError('Responses output 必须为数组',502,'protocol')
        for item in output:
            if not isinstance(item,dict):raise AppError('Responses output 条目必须为对象',502,'protocol')
            items.append(copy.deepcopy(item))
            if item.get("type")=="message":
                content=item.get('content',[])
                if not isinstance(content,list):raise AppError('Responses content 必须为数组',502,'protocol')
                for part in content:
                    if not isinstance(part,dict):raise AppError('Responses content 条目必须为对象',502,'protocol')
                    if part.get('type')=='output_text' and not isinstance(part.get('text'),str):raise AppError('输出文本无效',502,'protocol')
                    if part.get("type")=="output_text":texts.append(part.get("text",""))
                    elif part.get("type")=="refusal":
                        refusal=part.get("refusal")
                        if not isinstance(refusal,str):raise AppError("拒绝文本无效",502,"protocol")
                        texts.append(refusal);blocked=True
            elif item.get("type")=="function_call":
                calls.append(_tool_call(item.get("call_id"),item.get("name"),item.get("arguments","")))
        incomplete=finish=="incomplete"
        details=data.get("incomplete_details")
        if details is not None and not isinstance(details,dict):raise AppError("incomplete_details 必须为对象",502,"protocol")
        reason=(details or {}).get("reason","unknown")
        if not isinstance(reason,str):raise AppError("incomplete_details reason 必须为字符串",502,"protocol")
        if incomplete:finish+="/"+reason
    else:
        choices=data.get("choices")
        if not choices or not isinstance(choices,list):raise AppError("没有 choices；请核对接口协议",502,"protocol")
        choice=choices[0]
        if not isinstance(choice,dict):raise AppError('choice 必须为对象',502,'protocol')
        message=choice.get("message")
        finish=choice.get("finish_reason")
        if not isinstance(message,dict):raise AppError("message 不是对象",502,"protocol")
        if not isinstance(finish,str) or finish not in {"stop","tool_calls","length","max_tokens","content_filter"}:
            raise AppError("未知 finish_reason: "+str(finish),502,"protocol")
        # Preserve provider continuation fields and nested tool signatures. Never translate
        # these fields to another provider. UI displays text only, not these private blobs.
        native={k:copy.deepcopy(v) for k,v in message.items() if k in {"role","content","tool_calls","reasoning_content","reasoning_details","extra_content","refusal"}}
        native["role"]="assistant"
        native.setdefault("content",None)
        items=[native]
        content=message.get("content")
        if isinstance(content,str):texts.append(content)
        elif isinstance(content,list):
            for part in content:
                if not isinstance(part,dict):raise AppError("content 条目必须为对象",502,"protocol")
                if "text" in part or part.get("type")=="text":
                    if not isinstance(part.get("text"),str):raise AppError("输出文本无效",502,"protocol")
                    texts.append(part["text"])
        elif content is not None:raise AppError("content 必须为字符串、数组或 null",502,"protocol")
        refusal=message.get("refusal")
        if refusal is not None and not isinstance(refusal,str):raise AppError("拒绝文本无效",502,"protocol")
        if refusal:
            blocked=True;texts.append(refusal)
        if finish=="content_filter":blocked=True
        tool_calls=message.get('tool_calls')
        if tool_calls is None:tool_calls=[]
        if not isinstance(tool_calls,list):raise AppError('tool_calls 必须为数组',502,'protocol')
        for tc in tool_calls:
            if not isinstance(tc,dict):raise AppError('tool_call 必须为对象',502,'protocol')
            f=tc.get("function")
            if not isinstance(f,dict):raise AppError('工具 function 必须为对象',502,'protocol')
            if tc.get("type")!="function":
                raise AppError("不支持或不完整的工具调用",502,"protocol")
            calls.append(_tool_call(tc.get("id"),f.get("name"),f.get("arguments","")))
        incomplete=finish in {"length","max_tokens"}
    if len({c["id"] for c in calls})!=len(calls):raise AppError("同一响应中工具 ID 重复",502,"protocol")
    if len(calls)>12:raise AppError("单次返回超过12个工具调用；未执行",502,"protocol")
    i,o=_usage(data)
    return ModelResult("\n".join(texts),calls,items,finish,i,o,incomplete,blocked)


class Adapter:
    def __init__(self,request_fn=json_request):
        self.request_fn=request_fn

    def complete(self,profile: dict,key: str,body: dict,meta: dict | None = None,
                 *,cancel_event=None) -> ModelResult:
        if profile["protocol"]=="mock":return self.demo(meta or {})
        if not key and profile["provider"]!="local":raise AppError("未配置该模型的 API Key",400,"credential")
        headers=dict(profile["extra_headers"])
        headers.update(_gateway_headers(profile["base_url"]))
        if key:headers["Authorization"]="Bearer "+key
        endpoint="/responses" if profile["protocol"]=="responses" else "/chat/completions"
        if cancel_event is not None:
            try:
                parameters=tuple(inspect.signature(self.request_fn).parameters.values())
                supports_cancel=any(p.name=="cancel_event" or p.kind==inspect.Parameter.VAR_KEYWORD
                                    for p in parameters)
            except (TypeError,ValueError):supports_cancel=False
            if not supports_cancel:
                raise AppError("模型传输不支持运行取消",409,"invalid_request")
            data=self.request_fn(profile["base_url"]+endpoint,body,headers,profile["timeout"],
                                 cancel_event=cancel_event)
        else:
            data=self.request_fn(profile["base_url"]+endpoint,body,headers,profile["timeout"])
        return parse_result(profile["protocol"],data)

    def models(self,profile: dict,key: str) -> list[str]:
        if profile["protocol"]=="mock":return [profile["model"]]
        headers=dict(profile["extra_headers"])
        headers.update(_gateway_headers(profile["base_url"]))
        if key:headers["Authorization"]="Bearer "+key
        data=self.request_fn(profile["base_url"]+"/models",None,headers,min(profile["timeout"],60))
        if not isinstance(data,dict):raise AppError("模型列表响应必须为JSON对象",502,"protocol")
        if data.get("error"):raise AppError("模型返回 error: "+dumps(data["error"])[:1500],502,"provider_error")
        records=data.get("data")
        if not isinstance(records,list):raise AppError("模型列表 data 必须为数组",502,"protocol")
        if any(not isinstance(r,dict) or not isinstance(r.get("id"),str) or not r["id"].strip() for r in records):
            raise AppError("模型列表条目必须包含非空字符串 id",502,"protocol")
        return [r["id"] for r in records]

    @staticmethod
    def demo(meta: dict) -> ModelResult:
        """A labelled deterministic fixture, never presented as real model inference."""
        if meta.get("capability"):
            tcid=uid("call_");arguments=dumps({"nonce":meta["nonce"]})
            return ModelResult("",[{"id":tcid,"name":"probe_echo","arguments":arguments}],[{"role":"assistant","content":None,"tool_calls":[{"id":tcid,"type":"function","function":{"name":"probe_echo","arguments":arguments}}]}],"tool_calls",40,20)
        if meta.get("capability_finish"):
            text="OK:"+meta["nonce"];return ModelResult(text,[],[{"role":"assistant","content":text}],"stop",30,20)
        if meta.get("selection"):
            text=dumps({"winner":meta["candidate_ids"][0],"findings":["固定脚本选择，仅用于运行流程测试"]})
            return ModelResult(text,[],[{"role":"assistant","content":text}],"stop",80,30)
        if meta.get("branch"):
            source=meta.get("source");citation=f"[{source['id']}:L1-L1]" if source else ""
            text="【离线候选】按原文保存条件和限制；尚未真实模型验证。"+citation
            return ModelResult(text,[],[{"role":"assistant","content":text}],"stop",100,40)
        if meta.get("review"):
            return ModelResult("【离线演示审查】只演示审查记录和版本检查。未调用真实模型，未验证报告语义，也未证明性能提升。",[],[{"role":"assistant","content":"演示审查完成"}],"stop",120,60)
        step=meta.get("step",0)
        source=meta.get("source")
        if step==0:
            name,args="update_plan",{"plan":"1. 检索资料；2. 读取原文；3. 记录有条件的结论；4. 输出待审查报告。","open_questions":"这只是离线演示，尚未使用真实模型。"}
        elif step==1:
            name,args="search_sources",{"query":"上下文 证据 研究 模型","limit":4}
        elif step==2 and source:
            name,args="read_source",{"source_id":source["id"],"start_line":1,"max_lines":30}
        elif step==3 and source:
            end=min(len(source["text"].splitlines()) or 1,30)
            name,args="record_claim",{"statement":"资料要求把原始证据与临时模型上下文分开保存。","kind":"reported","scope":"离线演示资料；非实际研究结果。","limitations":"尚未真实模型联调，不构成能力提升证据。","citations":[f"[{source['id']}:L1-L{end}]"]}
        else:
            citation=f"[{source['id']}:L1-L{min(len(source['text'].splitlines()) or 1,30)}]" if source else ""
            name,args="finish_report",{"title":"离线演示：长期研究工作流验收","markdown":f"# 离线演示报告\n\n**这是一份固定脚本生成的测试产物，不是真实模型的研究成果。**\n\n## 已演示的流程\n资料存储、检索、原文读取、证据记录和报告提交已走通。演示资料建议将原文与模型临时上下文分开保存。{citation}\n\n## 未验证事项\n没有调用真实 API；没有测量模型成功率；没有验证报告结论的语义正确性。\n\n## 下一步\n在“模型接入”添加真实配置并测试连接，然后新建研究任务。"}
        tcid=uid("call_")
        native={"role":"assistant","content":None,"tool_calls":[{"id":tcid,"type":"function","function":{"name":name,"arguments":dumps(args)}}]}
        return ModelResult("",[{"id":tcid,"name":name,"arguments":dumps(args)}],[native],"tool_calls",200,100)


def tool_result_item(protocol: str,call_id: str,result: dict) -> dict:
    if protocol=="responses":return {"type":"function_call_output","call_id":call_id,"output":dumps(result)}
    return {"role":"tool","tool_call_id":call_id,"content":dumps(result)}
