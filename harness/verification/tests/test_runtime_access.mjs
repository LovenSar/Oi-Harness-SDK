import test from 'node:test'
import assert from 'node:assert/strict'
import { openClaude, openCherry } from '../../src/adapters/runtime/claude.mjs'
import { observeSdk } from '../../src/adapters/harnessbench/sdk_observer.mjs'

const done = (id, extra = {}) => ({
  type: 'result', subtype: 'success', is_error: false, stop_reason: 'end_turn',
  user_message_uuid: id, session_id: 'session', ...extra
})
const ok = value => ({ status: 'confirmed', value })

test('project SDK metadata, exclude bodies and wait for owner reconciliation', async () => {
  const rows = [], observer = observeSdk(row => rows.push(row))
  const { onMessage, hooks, onResult } = observer
  const secret = 'test-message-body'
  const send = (type, fields) => onMessage({type:'stream_event',event:{ type,...fields }})
  send('message_start',{message:{id:'s',usage:{input_tokens:4, other:secret}}})
  for (let i=0;i<2;i++) send('content_block_delta',{delta:{type:'text_delta',text:secret}})
  send('message_delta',{delta:{stop_reason:'end_turn'},usage:{output_tokens:8}})
  send('message_stop')
  const data = {tool_name:'Read',tool_input:secret}
  assert.deepEqual(await hooks.PreToolUse[0].hooks[0](data,'tool'), {})
  onMessage({type:'assistant',message:{content:[{type:'tool_use',id:'tool',name:'Read',input:secret}]}})
  onMessage({type:'user',message:{content:[{type:'tool_result',tool_use_id:'tool',content:secret}]}})
  const result = done('i',{result:secret, permission_denials:[secret],usage:{output_tokens:8}})
  onMessage(result)
  assert.equal(rows.some(r=>r.type==='result'),false)
  assert.throws(()=>onResult({inputId:'wrong',result}), /identity/)
  onResult({inputId:'i',result,outcome:'completed',facts:['placed']})
  assert.deepEqual(rows.map(r=>r.type),['stream_event','stream_event','stream_event','stream_event',
                                       'hook','tool_use','tool_result','result'])
  assert.equal(rows.at(-1).denials,1)
  assert.equal(rows.at(-1).usage.output_tokens,8)
  assert.equal(JSON.stringify(rows).includes(secret), false)
})

test('projects separate stream timings without leaking content', () => {
  const ownNow = Object.getOwnPropertyDescriptor(performance, 'now')
  let now = 0
  Object.defineProperty(performance, 'now', { configurable: true, value: () => now })
  try {
    const writes = []
    const { onMessage } = observeSdk((message) => writes.push(message))
    const send = (event, parent, ttftMs) => onMessage({
      type: 'stream_event', event, parent_tool_use_id: parent,
      ...(ttftMs === undefined ? {} : { ttft_ms: ttftMs }),
    })
    now = 10; send({ type: 'message_start', message: { id: 'a' } }, 'a', 0)
    now = 20; send({ type: 'message_start', message: { id: 'b' } }, 'b', -1)
    send({ type: 'content_block_start', content_block: { type: 'tool_use', name: 'tool-secret' } }, 'b')
    now = 22; send({ type: 'content_block_delta', delta: { type: 'text_delta', text: '' } }, 'a')
    now = 23; send({ type: 'content_block_delta', delta: { type: 'text_delta', text: 'private-body' } }, 'a')
    now = 24; send({ type: 'content_block_delta', delta: { type: 'input_json_delta', partial_json: '' } }, 'b')
    now = 25; send({ type: 'content_block_delta', delta: { type: 'input_json_delta', partial_json: 'private-args' } }, 'b')
    now = 30; send({ type: 'message_stop' }, 'a')
    now = 31; send({ type: 'message_stop' }, 'b')
    for (const [parent, ttft] of [['c', 1.5], ['d', Number.MAX_SAFE_INTEGER + 1], ['e', true]]) {
      now += 10; send({ type: 'message_start', message: { id: parent } }, parent, ttft)
      if (parent === 'c') { now += 1; send({ type: 'content_block_delta', delta: { type: 'text_delta', text: '' } }, parent) }
      now += 1; send({ type: 'message_stop' }, parent)
    }
    for (const [parent, type, field] of [
      ['thinking-parent', 'thinking_delta', 'thinking'],
      ['json-parent', 'input_json_delta', 'partial_json']
    ]) {
      const delta = value => ({
        type: 'content_block_delta', index: 0, delta: { type, [field]: value }
      })
      send({ type: 'message_start', message: { id: `${parent}-message` } }, parent)
      now += 2
      send(delta(''), parent)
      now += 5
      send(delta('private-args'), parent)
      send({ type: 'message_stop' }, parent)
      assert.strictEqual(writes.at(-1).event.sdk_first_output_ms, 7)
    }
    const stops = new Map(writes.filter((m) => m.event?.type === 'message_stop').map((m) => [m.parent_tool_use_id, m.event]))
    assert.equal(stops.get('a').stream_start_ms, 0)
    assert.equal(stops.get('a').sdk_first_output_ms, 13)
    assert.equal(stops.get('b').stream_start_ms, undefined)
    assert.equal(stops.get('b').sdk_first_output_ms, 0)
    for (const parent of ['c', 'd', 'e']) {
      assert.equal(stops.get(parent).stream_start_ms, undefined)
      assert.equal(stops.get(parent).sdk_first_output_ms, undefined)
    }
    for (const parent of ['a', 'b', 'c']) {
      assert.equal(writes.filter((m) => m.parent_tool_use_id === parent && m.event?.type === 'content_block_delta').length, 1)
    }
    assert.equal(writes.some((m) => m.event?.type === 'content_block_start'), false)
    const output = JSON.stringify(writes)
    for (const secret of ['tool-secret', 'private-body', 'private-args']) assert.equal(output.includes(secret), false)
  } finally {
    if (ownNow) Object.defineProperty(performance, 'now', ownNow)
    else delete performance.now
  }
})

test('count SDK delivery per parent without retaining chunks or increasing bridge traffic', () => {
  const rows = [], observer = observeSdk(row => rows.push(row.event))
  const send = (type, id, delta) => observer.onMessage({
    type: 'stream_event', event: { type, delta }, parent_tool_use_id: id
  })
  for (const id of [null, 'child']) send('message_start', id)
  const text = s => send('content_block_delta', null, {type:'text_delta', text:s})
  text('字🌍')
  for (const data of ['abc', '', 'd']) {
    send('content_block_delta', 'child', {type:'input_json_delta', partial_json:data})
  }
  text('')
  text('x')
  send('content_block_delta', null, {type:'thinking_delta', thinking:'internal'})
  for (const id of ['child', null]) send('message_stop', id)
  assert.equal(rows.length, 6)
  assert.deepEqual(rows[4].delta_counts, {text_chunks:0,text_chars:0,tool_chunks:2,tool_chars:4})
  assert.deepEqual(rows[5].delta_counts, {text_chunks:2,text_chars:3,tool_chunks:0,tool_chars:0})
  assert.ok(Number.isSafeInteger(rows[5].sdk_observer_ms) && rows[5].sdk_observer_ms >= 0)
  assert.doesNotMatch(JSON.stringify(rows), /abc|字|internal/)
  for (const delta of [{type:'text_delta'}, 'bad', 123, [], null, {}]) {
    send('message_start', null)
    text('good')
    send('content_block_delta', null, delta)
    send('message_stop', null)
    assert.equal('delta_counts' in rows.at(-1), false)
  }
  send('message_stop', null)
  assert.equal('sdk_observer_ms' in rows.at(-1), false)
})

test('interleaved parents retain independent first deltas and error counts survive shutdown', () => {
  const rows = [], observer = observeSdk(row=>rows.push(row))
  for (const id of [null,'child',null,'child']) observer.onMessage({
    type:'stream_event',parent_tool_use_id:id,event:{type:'content_block_delta',delta:{type:'text_delta'}}
  })
  assert.equal(rows.length,2)
  assert.equal(observer.runtimeErrors,0)
  observer.onError(new Error('test failure'))
  assert.equal(observer.runtimeErrors,1)
  assert.equal(rows.length,2)
})

function fixture(overrides = {}) {
  const log = []
  let sink
  const observation = { drain: async () => log.push('drain'), stop: async () => log.push('stop') }
  const handle = {
    thread: { id: 'session' },
    claude: { observe: async fn => { sink = fn; return ok(observation) } },
    input: { followUp: { submit: async draft => {
      log.push(draft.inputId)
      return { status: 'acknowledged', inputId: draft.inputId, facts: ['dispatch-started'] }
    } } },
    interrupt: async () => ok(),
    release: async () => log.push('release')
  }
  const runtime = {
    create: async () => ok(handle),
    lookupInput: async (_, id) => ({ inputId: id, outcome: 'completed', facts: ['placed'] }),
    shutdown: async () => { log.push('shutdown'); return ok() },
    ...overrides
  }
  return {
    log, handle,
    open: () => openCherry({ createClaudeCodeRuntime: () => runtime, options: {}, runtimeOptions: {},
                             onMessage: m => log.push(m.type) }),
    send: (...messages) => sink({ events: [], native: messages.map(message => ({ source: 'live', message })) }),
    gap: () => sink({ events: [{type:'gap', reason:'disconnected'}], native: [] })
  }
}

test('a dispatch receipt is not a result, only the matching root terminal settles it', async () => {
  const f = fixture(), access = await f.open()
  const waiting = access.submit({ inputId: 'a', text: 'question' })
  await assert.rejects(access.submit({ inputId: 'b', text: 'other' }), /busy/)
  f.send({ type: 'assistant' }, done('a', { parent_tool_use_id: 'child' }))
  await new Promise(resolve => setImmediate(resolve))
  assert.ok(!f.log.includes('drain'))
  f.send(done('a'))
  const r = await waiting
  assert.equal(r.outcome, 'completed')
  assert.equal(r.inputId, 'a')
  assert.ok(r.facts.includes('placed'))
  assert.ok(f.log.includes('drain'))
  await assert.rejects(access.submit({ inputId: 'a', text: 'duplicate' }), /duplicate/)
  await access.close()
  await access.close()
  assert.deepEqual(f.log.slice(-3), ['stop','release','shutdown'])
  await assert.rejects(access.submit({ inputId: 'b', text: 'closed' }), /closed/)
})

test('a missing or conflicting terminal cannot certify success', async () => {
  for (const outcome of [undefined, 'failed', 'aborted', 'unanswered']) {
    const f = fixture({ lookupInput: async () => ({ inputId:'a', outcome }) })
    const access = await f.open()
    const pending = access.submit({ inputId: 'a', text: 'work' })
    f.send(done('a'))
    assert.notEqual((await pending).outcome, 'completed')
    await access.close()
  }
  const f = fixture()
  const access = await f.open()
  const pending = access.submit({ inputId: 'a', text: 'work' })
  f.send(done('a', { is_error:true }))
  assert.equal((await pending).outcome, 'failed')
  await access.close()
})

test('source loss or wrong identity is terminal uncertainty, not replay', async () => {
  for (const action of [f => f.gap(), f => f.send(done('b'))]) {
    const f = fixture(), access = await f.open()
    const pending = access.submit({ inputId: 'a', text: 'work' })
    action(f)
    await assert.rejects(pending)
    await assert.rejects(access.submit({ inputId:'b',text:'another' }))
    await access.close()
    assert.equal(f.log.filter(x=>x==='shutdown').length, 1)
  }
})

test('shutdown is attempted even if cleanup fails and unconfirmed shutdown is visible', async () => {
  for (const broken of [true, false]) {
    const f = fixture()
    if (broken) f.handle.release = async () => {throw Error('release failed')}
    const access = await f.open()
    if (broken) await assert.rejects(access.close())
    else await access.close()
    assert.equal(f.log.at(-1),'shutdown')
  }
  const f = fixture({shutdown: async () => ({ status: 'unknown' })})
  await assert.rejects((await f.open()).close(), /shutdown/)
})

test('one SDK reader handles two inputs and returns only observed terminal state', async () => {
  const seen = []
  let opened = 0
  function query({prompt}) {
    opened++
    const reader = (async function* () {
      for await (const input of prompt) {
        yield { type: 'assistant' }
        yield done(input.uuid, {stop_reason:input.message.content})
      }
    })()
    return Object.assign(reader, {close: () => seen.push('close')})
  }
  const access = openClaude({query, options:{sessionId:'session'}, onMessage:m=>seen.push(m.type)})
  assert.equal((await access.submit({ inputId:'a', text:'end_turn' })).outcome,'completed')
  assert.equal((await access.submit({ inputId:'b', text:'max_tokens' })).outcome,'unanswered')
  await access.close()
  assert.equal(opened,1)
  assert.deepEqual(seen,['assistant','result','assistant','result','close'])
})

test('opening failure releases the handle and shuts down the owner', async () => {
  const f = fixture()
  f.handle.claude.observe = async () => ({status:'unavailable'})
  await assert.rejects(f.open(), /observe/)
  assert.deepEqual(f.log, ['release','shutdown'])
})

test('wrong session, absent input ID, and a missing SDK terminal all fail closed', async () => {
  for (const extra of [{session_id:'another'}, {user_message_uuid:undefined}]) {
    const f = fixture(), access = await f.open()
    const pending = access.submit({inputId:'a',text:'work'})
    f.send(done('a',extra))
    await assert.rejects(pending, /identity/)
    await access.close()
  }
  const access = openClaude({ query: () => (async function* () {})(), options:{} })
  await assert.rejects(access.submit({inputId:'b',text:'work'}), /without a result/)
})

test('an explicit interruption or error cannot be upgraded by a success subtype', async () => {
  for (const [reason, outcome] of [['aborted_tools','aborted'],['api_error','failed']]) {
    const f = fixture(), access = await f.open()
    const pending = access.submit({inputId:'a',text:'work'})
    await access.interrupt()
    f.send(done('a',{terminal_reason:reason}))
    assert.equal((await pending).outcome, outcome)
    await access.close()
  }
})

test('close rejects an in-flight request even when dispatch has not returned', async () => {
  const f = fixture()
  f.handle.input.followUp.submit = () => new Promise(() => {})
  const access = await f.open()
  const pending = access.submit({inputId:'a',text:'work'})
  await Promise.all([access.close(), assert.rejects(pending, /closed/)])
  assert.deepEqual(f.log, ['stop','release','shutdown'])
})

test('source loss or close can still end a pending reconciliation after the root result', async () => {
  for (const phase of ['dispatch','lookup']) {
    const waiting = Promise.withResolvers()
    const f = fixture({lookupInput: () => { waiting.resolve(); return new Promise(() => {}) }})
    if (phase === 'dispatch') f.handle.input.followUp.submit = () => new Promise(() => {})
    const access = await f.open()
    const pending = access.submit({inputId:'a',text:'work'})
    f.send(done('a'))
    if (phase === 'lookup') {
      await waiting.promise
      f.gap()
      await assert.rejects(pending, /gap/)
    } else {
      await Promise.all([access.close(),assert.rejects(pending, /closed/)])
    }
    await access.close()
  }
})

test('mismatched or missing input state invalidates the handle before returning facts', async () => {
  for (const state of [undefined, {inputId:'b', facts:['placed'], outcome:'completed'}]) {
    const f = fixture({ lookupInput: async () => state }), access = await f.open()
    const pending = access.submit({inputId:'a',text:'work'})
    f.send(done('a'))
    await assert.rejects(pending, /identity/)
    await assert.rejects(access.submit({inputId:'c',text:'next'}), /identity/)
    await access.close()
  }
})
