const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../../../harness/legacy_apps/brain/aovs/static/lab.js'),'utf8').replace(/\nstart\(\);\s*$/,'');
const page=(ids,next=null)=>({runs:ids.map(id=>({id,goal:'Goal '+id,status:'paused'})),runs_page:{limit:50,has_more:!!next,next_before:next}});
const data=(pid,ids=['new'],next='new')=>({project:{id:pid,title:pid},sources:[],objects:[],graph:{edges:[]},profiles:[],...page(ids,next)});
function fixture(){
  const elements=new Map(),requests=[],notices=[];
  const element=selector=>{if(!elements.has(selector))elements.set(selector,{innerHTML:'',textContent:'',value:'',open:false,disabled:false,
    classList:{add(){},remove(){}},showModal(){this.open=true;},close(){this.open=false;},addEventListener(){}});return elements.get(selector);};
  const context=vm.createContext({URLSearchParams,location:{hash:'',search:'',pathname:'/lab'},
    sessionStorage:{getItem(){return '';},setItem(){}},history:{replaceState(){}},
    document:{querySelector:element,addEventListener(){}},setTimeout:()=>1,clearTimeout(){},
    FormData:class{constructor(form){this.values=form.values||{};}get(key){return this.values[key]||'';}has(key){return key in this.values;}}});
  vm.runInContext(source,context);
  context.api=(url,body)=>new Promise((resolve,reject)=>requests.push({url,body,resolve,reject}));
  context.render=()=>{};context.notify=message=>notices.push(message);
  const state=vm.runInContext('L',context);state.pid='a';state.data=data('a');
  return {context,state,element,requests,notices,session:()=>vm.runInContext('activeDialog',context),
    submit:values=>element('#form').onsubmit({preventDefault(){},target:{values}})};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));

test('run picker replaces pages and requires a fresh explicit choice',async()=>{
  const f=fixture();await f.context.act('check');const session=f.session();
  session.picker.selected='new';let pending=f.context.selectRunPage('next');
  assert.equal(f.requests[0].url,'/api/projects/a/runs?limit=50&before=new');
  f.requests.shift().resolve(page(['old','older'],'older'));await pending;
  assert.deepEqual(Array.from(session.picker.rows,r=>r.id),['old','older']);assert.equal(session.picker.selected,'');
  await f.submit({run_id:'',suite_id:'suite'});assert.equal(f.requests.length,0);assert.match(f.element('#form-error').textContent,/明确选择/);
  pending=f.context.selectRunPage('next');f.requests.shift().resolve(page(['ancient']));await pending;
  assert.equal(session.picker.rows.length,1);assert.equal(session.picker.previous.length,2);
  pending=f.context.selectRunPage('previous');assert.match(f.requests[0].url,/before=new$/);f.requests.shift().resolve(page(['old','older'],'older'));await pending;
  pending=f.context.selectRunPage('latest');assert.match(f.requests[0].url,/before=$/);f.requests.shift().resolve(page(['new'],'new'));await pending;
  assert.equal(session.picker.before,'');assert.equal(session.picker.previous.length,0);
});

test('failed page fetch retains previous rows and selected task',async()=>{
  const f=fixture();await f.context.act('ledger');const session=f.session();session.picker.selected='new';
  const pending=f.context.selectRunPage('next');f.requests.shift().reject(Error('page unavailable'));await pending;
  assert.equal(session.picker.rows[0].id,'new');assert.equal(session.picker.selected,'new');assert.equal(session.picker.before,'');
  assert.equal(session.picker.loading,false);assert.match(f.element('#form-error').textContent,/page unavailable/);
});

test('cancelled page response cannot update a replacement dialog',async()=>{
  const f=fixture();await f.context.act('check');const pending=f.context.selectRunPage('next');const old=f.requests.shift();
  f.context.closeDialog();await f.context.act('ledger');const replacement=f.session();old.resolve(page(['old']));await pending;
  assert.equal(f.session(),replacement);assert.equal(replacement.picker.rows[0].id,'new');assert.equal(f.element('#dialog').open,true);
});

test('project switch invalidates pending page and forbids stale project rows',async()=>{
  const f=fixture();await f.context.act('check');const pending=f.context.selectRunPage('next');const old=f.requests.shift();
  const change=f.context.selectProject('b');assert.equal(f.state.data,null);assert.equal(f.element('#dialog').open,false);
  assert.throws(()=>f.context.runDialog('choose','',()=>{}),/项目正在切换/);
  f.requests.shift().resolve(data('b',['b-run'],null));await change;old.resolve(page(['old']));await pending;
  assert.equal(f.state.pid,'b');assert.equal(f.state.data.runs[0].id,'b-run');assert.equal(f.session(),null);
  f.state.data=data('a');assert.throws(()=>f.context.runDialog('choose','',()=>{}),/项目正在切换/);
});

test('submitting a task captures project and run and never closes a newer dialog',async()=>{
  const f=fixture();await f.context.act('check');const submitted=f.submit({run_id:'new',suite_id:'suite'});
  const request=f.requests.shift();assert.equal(request.url,'/api/projects/a/research/check_acceptance');assert.equal(request.body.run_id,'new');
  f.context.closeDialog();f.state.pid='b';f.state.data=data('b',['b-run'],null);await f.context.act('ledger');const replacement=f.session();
  request.resolve({passed:true});await submitted;
  assert.equal(f.session(),replacement);assert.equal(f.element('#dialog').open,true);assert.equal(f.requests.length,0);assert.deepEqual(f.notices,[]);
});

test('cancelled ledger response cannot write details or close a new dialog',async()=>{
  const f=fixture();await f.context.act('ledger');const pending=f.submit({run_id:'new'});const request=f.requests.shift();
  assert.equal(request.url,'/api/runs/new/research');f.context.closeDialog();await f.context.act('check');const replacement=f.session();
  request.resolve({run:{id:'new',project_id:'a'},metrics:[],options:{},causal_events:[]});await pending;
  assert.equal(f.state.detail,undefined);assert.equal(f.session(),replacement);assert.equal(f.element('#dialog').open,true);
});

test('all run actions use the paginated picker and reject off-page IDs',async()=>{
  const f=fixture();for(const action of ['check','docker','validate-skill','ledger']){
    await f.context.act(action,'skill');assert.ok(f.session().picker);await f.submit({run_id:'off-page',suite_id:'suite'});
    assert.equal(f.requests.length,0);assert.match(f.element('#form-error').textContent,/明确选择/);f.context.closeDialog();
  }
});

test('latest refresh wins and earlier projects cannot overwrite it',async()=>{
  const f=fixture();const first=f.context.refresh();const second=f.context.refresh();f.requests[1].resolve(data('a',['newer']));await second;
  f.requests[0].resolve(data('a',['stale']));await first;assert.equal(f.state.data.runs[0].id,'newer');
  f.requests.length=0;const old=f.context.refresh();f.state.pid='b';f.requests[0].resolve(data('a'));await old;assert.equal(f.state.data.runs[0].id,'newer');
});

test('login may select the initial project and still close its own dialog',async()=>{
  const f=fixture();f.state.pid='';f.state.data=null;const boot=f.context.start();f.requests.shift().reject(Error('login required'));await boot;
  const pending=f.submit({token:'local-token'});f.requests.shift().resolve({projects:[{id:'a',title:'a'}]});await tick();
  f.requests.shift().resolve(data('a'));await tick();
  assert.equal(f.element('#dialog').open,false);assert.equal(f.session(),null);
  f.requests.shift().resolve(data('a'));await pending;assert.equal(f.state.pid,'a');
});

test('failed login replacement remains open after the earlier submit completes',async()=>{
  const f=fixture();f.state.pid='';const boot=f.context.start();f.requests.shift().reject(Error('login required'));await boot;
  const original=f.session(),pending=f.submit({token:'invalid'});f.requests.shift().reject(Error('still unauthorized'));await pending;
  assert.notEqual(f.session(),original);assert.equal(f.element('#dialog').open,true);assert.equal(f.element('#submit').disabled,false);
});
