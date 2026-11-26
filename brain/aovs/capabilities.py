"""Explicit, billed two-call conformance probe. No automatic provider fallback."""
from __future__ import annotations
import copy
import json
import time
from .context import profile_fingerprint
from .providers import build_request,tool_result_item
from .tools import spec,string
from .util import AppError,dumps,digest,uid,now


def probe(workbench,pid,profile_id):
    s=workbench.store;p=workbench.config.profile(profile_id)
    r=s.create_run(pid,'接口工具往返兼容性探测（合成数据）',[profile_id],max_calls=2,max_budget=max(100000,2*(p['input_budget']+p['max_output_tokens'])),max_seconds=max(300,2*p['timeout']+60))
    s.set_options(r['id'],{'strategy':'fixed','search_mode':'off'});s.update_run(r['id'],status='running')
    workbench.engine.running_clocks[r['id']]=(0.0,time.monotonic())
    nonce=uid('probe_');tools=[spec('probe_echo','必须调用一次并原样传入nonce',{'nonce':string('用户给定nonce',100)},['nonce'])]
    instructions='只做API兼容测试。调用probe_echo传入用户nonce，工具返回后仅回复其answer字段。'
    history=[{'role':'user','content':'nonce='+nonce}];result={'profile_id':profile_id,'fingerprint':profile_fingerprint(p),'tool_roundtrip_passed':False,
        'reasoning_effect_verified':False,'long_context_verified':False,'tested_at':now(),'protocol':p['protocol'],'run_id':r['id']}
    try:
        request=build_request(p,instructions,history,tools)
        first=workbench.engine._invoke(r['id'],p,request,{'capability':True,'nonce':nonce})
        if first.incomplete or first.blocked or len(first.calls)!=1:raise AppError('没有得到完整的单次工具调用；不代表此端点全部能力不支持')
        call=first.calls[0];args=json.loads(call['arguments']) if isinstance(call['arguments'],str) else call['arguments']
        if call['name']!='probe_echo' or args!={'nonce':nonce}:raise AppError('工具名称/结构/参数不符合探测契约')
        history.extend(first.native_items);history.append(tool_result_item(p['protocol'],call['id'],{'answer':'OK:'+nonce}))
        second=workbench.engine._invoke(r['id'],p,build_request(p,instructions,history,None),{'capability_finish':True,'nonce':nonce})
        result['tool_roundtrip_passed']=not second.incomplete and not second.blocked and ('OK:'+nonce) in second.text
        result['continuation_fields_preserved']=True
        result['note']='只验证该配置的一次合成工具往返；不证明参数实际生效、有效窗口或长期可靠性'
    except Exception as exc:result['error']=workbench.config.redact(str(exc))
    result['calls']=s.run(r['id'])['calls']
    s.submit_report(r['id'],'接口探测记录',dumps(result),s.project(pid)['revision']);s.update_run(r['id'],status='needs_review')
    workbench.engine.running_clocks.pop(r['id'],None)
    record=s.put_object(pid,'capability',result,r['id'],'passed' if result['tool_roundtrip_passed'] else 'failed')
    return record
