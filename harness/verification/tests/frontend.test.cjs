const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname,'../../../harness/legacy_apps/brain/aovs/static/app.js'),'utf8');
function fixture(){
  const requests=[];
  const state={pid:'a',rid:'ra',screen:'project',fingerprint:'',project:null,runData:null,runBefore:'',runPrevious:[]};
  const context=vm.createContext({S:state,viewRevision:0,refreshing:false,$:()=>({open:false}),
    api:(url)=>new Promise(resolve=>requests.push({url,resolve})),renderProject:()=>{},renderRail:()=>{},toast:()=>{},closeModal:()=>{}});
  for(const name of ['runPageUrl','selectProject','selectRun','selectRunPage','createRun','upload','refresh']){
    const start=source.search(new RegExp('^(?:async )?function '+name+'\\(','m'));
    assert.notEqual(start,-1,'missing '+name);
    const next=source.slice(start+1).search(/^(?:(?:async )?function |document\.addEventListener)/m);
    vm.runInContext(source.slice(start,next<0?source.length:start+1+next),context);
  }
  return {context,state,requests};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
test('late run fetch never overwrites a different project',async()=>{
  const f=fixture();const pending=f.context.refresh();
  f.requests.shift().resolve({id:'a'});await tick();
  const request=f.requests.shift();assert.equal(request.url,'/api/runs/ra');
  f.state.pid='b';f.state.rid='rb';request.resolve({id:'ra'});await pending;
  assert.equal(f.state.project,null);assert.equal(f.state.runData,null);
});
test('overlapping refresh is suppressed',async()=>{
  const f=fixture();const first=f.context.refresh();await f.context.refresh();
  assert.equal(f.requests.length,1);
  f.state.screen='welcome';f.requests[0].resolve({});await first;
  assert.equal(f.context.refreshing,false);
});
test('latest project selection wins',async()=>{
  const f=fixture();const a=f.context.selectProject('a');const b=f.context.selectProject('b');
  f.requests[1].resolve({id:'b',runs:[]});await b;
  f.requests[0].resolve({id:'a',runs:[]});await a;
  assert.equal(f.state.pid,'b');assert.equal(f.state.project.id,'b');
});
test('older run selection cannot overwrite the most recent selection',async()=>{
  const f=fixture();f.state.project=page(['ra']);const first=f.context.selectRun('old');const second=f.context.selectRun('new');
  f.requests[1].resolve({run:{id:'new',project_id:'a'}});await second;
  f.requests[0].resolve({run:{id:'old',project_id:'a'}});await first;
  assert.equal(f.state.rid,'new');assert.equal(f.state.runData.run.id,'new');
});
test('late run selection cannot overwrite a different project',async()=>{
  const f=fixture();f.state.project=page(['ra']);const old=f.context.selectRun('old');const project=f.context.selectProject('b');
  f.requests[1].resolve({id:'b',runs:[]});await project;
  f.requests[0].resolve({run:{id:'old',project_id:'a'}});await old;
  assert.equal(f.state.pid,'b');assert.equal(f.state.rid,'');assert.equal(f.state.runData,null);
});
const page=(ids,next=null)=>({project:{id:'a'},runs:ids.map(id=>({id,project_id:'a'})),runs_page:{limit:50,has_more:!!next,next_before:next}});
async function resolvePage(f,pending,result){
  f.requests.shift().resolve(result);await tick();
  if(result.runs.length){f.requests.shift().resolve({run:{id:result.runs[0].id,project_id:'a'}});}
  await pending;
}
test('history pagination replaces rows and supports previous and latest pages',async()=>{
  const f=fixture();f.state.project={project:{id:'a'},...page(['new','middle'],'middle')};
  let pending=f.context.selectRunPage('next');
  assert.equal(f.requests[0].url,'/api/projects/a/runs?limit=50&before=middle');
  await resolvePage(f,pending,page(['old','oldest'],'oldest'));
  assert.deepEqual(Array.from(f.state.project.runs,x=>x.id),['old','oldest']);
  assert.equal(f.state.runBefore,'middle');assert.equal(f.state.rid,'old');
  pending=f.context.selectRunPage('next');
  await resolvePage(f,pending,page(['ancient']));
  assert.equal(f.state.project.runs.length,1);
  pending=f.context.selectRunPage('previous');
  assert.equal(f.requests[0].url,'/api/projects/a/runs?limit=50&before=middle');
  await resolvePage(f,pending,page(['old','oldest'],'oldest'));
  pending=f.context.selectRunPage('latest');
  assert.equal(f.requests[0].url,'/api/projects/a/runs?limit=50&before=');
  await resolvePage(f,pending,page(['new','middle'],'middle'));
  assert.equal(f.state.runBefore,'');assert.equal(f.state.runPrevious.length,0);
});
test('refresh preserves historical page and selected run while newer runs arrive',async()=>{
  const f=fixture();f.state.runBefore='middle';f.state.runPrevious=[''];f.state.rid='oldest';
  const pending=f.context.refresh();
  f.requests.shift().resolve({project:{id:'a'},...page(['new'],'new')});await tick();
  assert.equal(f.requests[0].url,'/api/projects/a/runs?limit=50&before=middle');
  f.requests.shift().resolve(page(['old','oldest']));await tick();
  assert.equal(f.requests[0].url,'/api/runs/oldest');
  f.requests.shift().resolve({run:{id:'oldest',project_id:'a'}});await tick();
  f.requests.shift().resolve({projects:[]});await pending;
  assert.deepEqual(Array.from(f.state.project.runs,x=>x.id),['old','oldest']);
  assert.equal(f.state.rid,'oldest');assert.equal(f.state.runBefore,'middle');
});
test('late history page cannot overwrite a changed project',async()=>{
  const f=fixture();f.state.project=page(['new'],'new');
  const old=f.context.selectRunPage('next');const project=f.context.selectProject('b');
  f.requests[1].resolve({id:'b',runs:[]});await project;
  f.requests[0].resolve(page(['old']));await old;
  assert.equal(f.state.project.id,'b');assert.equal(f.state.runBefore,'');
});
test('failed page detail fetch keeps the previous page navigable',async()=>{
  const f=fixture();f.state.project=page(['new'],'new');
  f.context.api=async url=>{if(url.startsWith('/api/runs/'))throw Error('offline');return page(['old']);};
  await assert.rejects(f.context.selectRunPage('next'),/offline/);
  assert.equal(f.state.project.runs[0].id,'new');assert.equal(f.state.runBefore,'');
  assert.equal(f.state.runPrevious.length,0);
});
test('refresh selects a run created while an empty project is open',async()=>{
  const f=fixture();f.state.rid='';
  const pending=f.context.refresh();f.requests.shift().resolve(page(['new']));await tick();
  assert.equal(f.requests[0].url,'/api/runs/new');
  f.requests.shift().resolve({run:{id:'new',project_id:'a'}});await tick();
  f.requests.shift().resolve({projects:[]});await pending;
  assert.equal(f.state.rid,'new');assert.equal(f.state.runData.run.id,'new');
});
test('old project controls cannot interrupt navigation to a different project',async()=>{
  const f=fixture();f.state.project=page(['ra'],'ra');
  const navigation=f.context.selectProject('b');
  assert.equal(f.state.project,null);
  await f.context.selectRun('ra');await f.context.selectRunPage('next');
  assert.equal(f.requests.length,1);
  f.requests.shift().resolve({project:{id:'b'},runs:[{id:'rb',project_id:'b'}]});await tick();
  f.requests.shift().resolve({run:{id:'rb',project_id:'b'}});await navigation;
  assert.equal(f.state.project.project.id,'b');assert.equal(f.state.runData.run.project_id,'b');
});
test('run detail from a different project is rejected without replacing selection',async()=>{
  const f=fixture();f.state.project=page(['ra']);
  const selection=f.context.selectRun('foreign');
  f.requests.shift().resolve({run:{id:'foreign',project_id:'b'}});
  await assert.rejects(selection,/不属于当前项目/);
  assert.equal(f.state.rid,'ra');assert.equal(f.state.runData,null);
});
test('a batch upload keeps its original project when navigation changes between files',async()=>{
  const f=fixture();const input={click:()=>{},files:[1,2].map(i=>({name:i+'.txt',size:1,type:'text/plain',arrayBuffer:async()=>Uint8Array.of(i).buffer}))};
  f.context.document={createElement:()=>input};f.context.btoa=btoa;
  await f.context.upload();const pending=input.onchange();await tick();
  assert.equal(f.requests[0].url,'/api/projects/a/sources');
  f.state.pid='b';f.requests.shift().resolve({});await tick();
  assert.equal(f.requests[0].url,'/api/projects/a/sources');
  f.requests.shift().resolve({});await pending;
  assert.equal(f.requests.length,0);assert.equal(f.state.pid,'b');
});
test('a late creation response does not select its run in another project',async()=>{
  const f=fixture();f.state.project=page(['ra']);
  const creation=f.context.createRun({goal:'new run'});
  const request=f.requests.shift();assert.equal(request.url,'/api/projects/a/runs');
  const navigation=f.context.selectProject('b');
  f.requests.shift().resolve({project:{id:'b'},runs:[{id:'rb',project_id:'b'}]});await tick();
  f.requests.shift().resolve({run:{id:'rb',project_id:'b'}});await navigation;
  request.resolve({id:'new-a'});await creation;
  assert.equal(f.requests.length,0);assert.equal(f.state.rid,'rb');assert.equal(f.state.runData.run.id,'rb');
});
test('new run selection changes only when matching details have loaded',async()=>{
  const f=fixture();f.state.project=page(['ra']);f.state.runData={run:{id:'ra',project_id:'a'}};
  const creation=f.context.createRun({goal:'new run'});
  f.requests.shift().resolve({id:'new-a'});await tick();
  f.requests.shift().resolve(page(['new-a','ra']));await tick();
  assert.equal(f.requests[0].url,'/api/runs/new-a');
  assert.equal(f.state.rid,'ra');assert.equal(f.state.runData.run.id,'ra');
  f.requests.shift().resolve({run:{id:'new-a',project_id:'a'}});await creation;
  assert.equal(f.state.rid,'new-a');assert.equal(f.state.runData.run.id,'new-a');
});

test('uncertain run creation resolves through status using the same request id',async()=>{
  const requests=[],selected=[];
  const context=vm.createContext({
    S:{pid:'project-a',screen:'project',tab:'overview',runBefore:'',runPrevious:[]},
    viewRevision:0,
    api:(url,body)=>new Promise((resolve,reject)=>requests.push({url,body,resolve,reject})),
    toast:()=>{},closeModal:()=>{},selectProject:async(...args)=>selected.push(args),
  });
  const start=source.search(/^async function createRun\(/m);
  const next=source.slice(start+1).search(/^(?:(?:async )?function |document\.addEventListener)/m);
  vm.runInContext(source.slice(start,next<0?source.length:start+1+next),context);
  const pending=context.createRun({request_id:'request-17'});
  requests.shift().reject(Error('connection lost'));
  await tick();
  assert.equal(requests[0].url,'/api/run-requests?request_id=request-17');
  requests.shift().resolve({id:'run-17'});
  await pending;
  assert.deepEqual(selected,[['project-a',false,'run-17']]);
});
