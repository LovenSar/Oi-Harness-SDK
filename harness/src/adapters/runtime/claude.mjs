/** Host-supplied factories keep native SDK dependencies and settings outside the OI kernel.
 * The trusted synchronous observer receives live SDK messages. Persist allowlisted metadata only.
 */
import { randomUUID } from 'node:crypto'
import { bindThread } from './thread.mjs'

function confirmed(response, operation) {
  if (response?.status !== 'confirmed') throw new Error(operation + ' not confirmed')
  return response.value
}

function nativeOutcome(result) {
  if (['aborted_tools', 'aborted_streaming'].includes(result.terminal_reason)) return 'aborted'
  if (result.is_error !== false || result.subtype !== 'success' || result.api_error_status != null ||
      (result.terminal_reason != null && result.terminal_reason !== 'completed')) return 'failed'
  if (result.stop_reason != null && result.stop_reason !== 'end_turn') return 'unanswered'
  return result.stop_reason === 'end_turn' || result.terminal_reason === 'completed'
    ? 'completed' : 'unanswered'
}

function deliver(binding, message, sessionId, onMessage) {
  const rootResult = message.type === 'result' && !message.parent_tool_use_id && !message.agent_id
  if (rootResult && (!sessionId || message.session_id !== sessionId ||
      !message.user_message_uuid || message.user_message_uuid !== binding.pendingId())) {
    throw new Error('unexpected result identity')
  }
  const observed = onMessage(message)
  if (observed && typeof observed.then === 'function') {
    Promise.resolve(observed).catch(() => {})
    throw new TypeError('onMessage must be synchronous')
  }
  if (rootResult) {
    binding.terminal(message.user_message_uuid, message)
  }
  return rootResult
}

/** Direct streaming SDK access with one input iterator and a single result reader. */
export function openClaude({ query, options, onMessage = () => {} }) {
  const sessionId = options.sessionId ?? randomUUID()
  let sdk, reader, next = Promise.withResolvers()
  async function* inputs() {
    while (true) {
      const draft = await next.promise
      if (draft === null) return
      next = Promise.withResolvers()
      yield { type: 'user', uuid: draft.inputId, session_id: sessionId,
              parent_tool_use_id: null, message: { role: 'user', content: draft.text } }
    }
  }

  const binding = bindThread({
    async dispatch(draft) {
      if (!sdk) {
        sdk = query({ prompt: inputs(), options: { ...options, sessionId, includePartialMessages: true } })
        reader = sdk[Symbol.asyncIterator]()
      }
      next.resolve(draft)
      while (true) {
        const { value, done } = await reader.next()
        if (done) throw new Error('SDK ended without a result')
        if (deliver(binding, value, sessionId, onMessage)) return
      }
    },
    finish: (_, __, result) => ({ outcome: nativeOutcome(result), result, facts: [] }),
    interrupt: () => sdk?.interrupt(),
    async release() {
      next.resolve(null)
      await sdk?.close()
    }
  })
  return binding.access
}

/** Cherry owns its Query. Consume its live observation instead of starting another SDK reader. */
export async function openCherry({ createClaudeCodeRuntime, runtimeOptions, options, onMessage = () => {} }) {
  const runtime = createClaudeCodeRuntime(runtimeOptions)
  let handle, observation

  async function release() {
    try {
      await observation?.stop()
    } finally {
      try {
        await handle?.release()
      } finally {
        confirmed(await runtime.shutdown(), 'shutdown')
      }
    }
  }

  const binding = bindThread({
    async dispatch(draft) {
      const receipt = await handle.input.followUp.submit(draft)
      if (receipt?.status !== 'acknowledged' || receipt.inputId !== draft.inputId) {
        throw new Error('input not acknowledged')
      }
      return receipt
    },
    async finish(inputId, receipt, result) {
      await observation.drain()
      const state = await runtime.lookupInput(handle.thread, inputId)
      if (state?.inputId !== inputId) throw new Error('unexpected input state identity')
      const native = nativeOutcome(result)
      const outcome = native !== 'completed' ? native : state.outcome ?? 'unknown'
      return { outcome, result, facts: [...(state?.facts ?? receipt.facts ?? [])] }
    },
    interrupt: () => handle.interrupt?.(),
    release
  })

  try {
    handle = confirmed(await runtime.create(options), 'create')
    if (!handle.input?.followUp?.submit) throw new Error('thread is read only')
    observation = confirmed(await handle.claude.observe(batch => {
      try {
        if (batch.events.some(event => event.type === 'gap')) {
          throw new Error('observation gap')
        }
        for (const item of batch.native) {
          if (item.source === 'live') deliver(binding, item.message, handle.thread.id, onMessage)
        }
      } catch (error) {
        binding.lost(error)
      }
    }), 'observe')
    return binding.access
  } catch (error) {
    await release()
    throw error
  }
}
