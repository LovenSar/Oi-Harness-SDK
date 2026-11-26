"""Budget-aware evidence selection; objective is an explicit heuristic, not optimal MI."""
from __future__ import annotations
import math
import re
from collections import Counter
from .util import AppError,dumps,digest

QUALIFIERS=re.compile(r'(?i)(限制|条件|反例|成本|未验证|未复现|没有|仅在|局限|不适用|不保证|limitation|condition|caveat|counterexample|budget|cost|not verified|only |not tested|however)')


def bm25_search(store,pid,query,limit=6,run_id=None,scan_cap=24):
    terms=store.terms(query)
    with store.connect() as c:
        rows=c.execute('SELECT ch.*,s.title,s.sha,s.uri FROM chunks ch JOIN sources s ON ch.source_id=s.id WHERE s.project_id=? AND s.active=1 ORDER BY ch.id',(pid,)).fetchall()
    if not rows:return []
    docs=[];df=Counter()
    for row in rows:
        tokens=store.terms(row['text']) if len(row['text'])<300 else re.findall(r'[a-z0-9_]{2,}|[\u3400-\u9fff]{2}',row['text'].lower())
        body=row['text'].lower();counts={t:body.count(t)+2*row['title'].lower().count(t) for t in terms}
        df.update(t for t,n in counts.items() if n)
        docs.append((row,counts,max(1,len(tokens))))
    avg=sum(x[2] for x in docs)/len(docs);scored=[]
    for row,counts,length in docs:
        score=0.0
        for t in terms:
            tf=counts[t]
            if tf:score+=math.log(1+(len(docs)-df[t]+.5)/(df[t]+.5))*(tf*2.2)/(tf+1.2*(.25+.75*length/avg))
        if score or not terms:scored.append((score,row))
    scored.sort(key=lambda x:(-x[0],x[1]['id']))
    out=[]
    for score,row in scored[:max(1,min(limit,scan_cap))]:
        try:item=store.read_source(pid,row['source_id'],row['start_line'],row['end_line']-row['start_line']+1,run_id)
        except AppError:continue
        item['score']=round(score,6);out.append(item)
    return out


def evidence_packages(store,run,options,candidate_limit=16):
    pid=run['project_id'];packages=[];terms=set(store.terms(run['goal']))
    explicit=[]
    if hasattr(store,'objects'):
        for obj in store.objects(pid,'bundle',True):
            try:b=store.bundle_content(pid,obj)
            except AppError:continue
            text=dumps(b);score=sum(min(text.lower().count(t),4) for t in terms)
            if score or b.get('mandatory'):explicit.append({'id':obj['id'],'body':b,'score':score+5,'mandatory':bool(b.get('mandatory')),
                'refs':b['refs'],'terms':sorted(t for t in terms if t in text.lower()),'origin':'explicit_bundle'})
    packages.extend(explicit)
    hits=bm25_search(store,pid,run['goal'][:1000],candidate_limit,scan_cap=candidate_limit)
    for sid in options.get('critical_sources',[]):
        if not any(h['source_id']==sid for h in hits):hits.insert(0,store.read_source(pid,sid,1,60))
    seen=set()
    for hit in hits:
        sid=hit['source_id']
        if sid in seen:continue
        seen.add(sid);source=store.source(pid,sid);lines=source['text'].splitlines() or [source['text']]
        if len(source['text'].encode())<9000:
            spans=[(1,len(lines))]
        else:
            # Preserve qualifying passages with their surrounding lines; no LLM summarization.
            indices=set(range(max(1,hit['start_line']-2),min(len(lines),hit['end_line']+2)+1))
            anchors=[i for i,s in enumerate(lines,1) if QUALIFIERS.search(s)]
            # Bound work explicitly. The note below is carried with the selected package.
            for anchor in anchors[:12]:indices.update(range(max(1,anchor-1),min(len(lines),anchor+2)+1))
            spans=[]
            for line in sorted(indices):
                if spans and line==spans[-1][1]+1:spans[-1]=(spans[-1][0],line)
                else:spans.append((line,line))
        excerpts=[];refs=[]
        for lo,hi in spans:
            refs.append({'source_id':sid,'start_line':lo,'end_line':hi,'sha':source['sha']})
            excerpts.append({**refs[-1],'citation':f'[{sid}:L{lo}-L{hi}]','text':'\n'.join(f'L{i}: {v}' for i,v in enumerate(lines[lo-1:hi],lo))})
        body={'bundle_id':'auto:'+sid,'title':source['title'][:180],'excerpts':excerpts,
              'conditions':'见同组原文；未自动证明已提取全部条件','limitations':'自动规则邻域，不保证语义完整；大文档最多扫描12处限制锚点',
              'whole_source_included':spans==[(1,len(lines))], 'semantic_verified':False}
        text=dumps(body)
        packages.append({'id':'auto:'+sid,'body':body,'refs':refs,'score':hit.get('score',1)+2*sum(bool(QUALIFIERS.search(x['text'])) for x in excerpts),
                         'mandatory':sid in options.get('critical_sources',[]),'terms':sorted(t for t in terms if t in text.lower()),'origin':'automatic_neighborhood'})
    return packages


def select_packages(packages,capacity,size_fn):
    """All-or-none bundle selection using marginal query coverage per byte.

    Mandatory bundles are never partially inserted; callers fail closed if they
    cannot fit. Nonmandatory bundles may be deferred with exact IDs recorded.
    """
    selected=[];omitted=[];used=0;covered=set()
    mandatory=[p for p in packages if p['mandatory']]
    optional=[p for p in packages if not p['mandatory']]
    costs={id(p):size_fn(p['body']) for p in packages}
    for p in mandatory:
        cost=costs[id(p)]
        if used+cost>capacity:raise AppError('关键证据组合无法完整放入当前模型预算；增加预算、换模型或由用户重新划定组合，不能静默截断。',409,'context')
        selected.append(p);used+=cost;covered.update(p['terms'])
    while optional:
        ranked=[]
        for p in optional:
            cost=costs[id(p)];novel=len(set(p['terms'])-covered)
            utility=(p['score']+3*novel)/(max(1,cost)**.72)
            ranked.append((utility,p['id'],p,cost))
        _,_,p,cost=max(ranked,key=lambda x:(x[0],x[1]));optional.remove(p)
        if used+cost<=capacity:
            selected.append(p);used+=cost;covered.update(p['terms'])
        else:omitted.append(p['id'])
    return selected,omitted,{'bytes':used,'covered_query_terms':sorted(covered),'objective':'marginal query coverage + condition anchors per byte; heuristic, not mutual information'}
