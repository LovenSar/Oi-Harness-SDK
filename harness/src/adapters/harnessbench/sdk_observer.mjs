/** Host-side projection for Evidence.on_sdk_record. The sink is a trusted, synchronous
 * transport to Evidence, which hashes correlation IDs before persistence.
 * Never forward whole SDK objects, message bodies, tool arguments, or exception text.
 */
import { createHash } from 'node:crypto'

const counters = ['input_tokens','output_tokens','cache_read_input_tokens','cache_creation_input_tokens']
const sha256Pattern = /^[0-9a-f]{64}$/

function sha256(value) {
  return createHash('sha256').update(value, 'utf8').digest('hex')
}

function invalidArchive() {
  throw new Error('Invalid SDK archive')
}

/** Project a closed SDK session archive into a content-free tool receipt. */
export function projectArchivedTools(messages, options = {}) {
  if (!options || typeof options !== 'object' || Array.isArray(options)) invalidArchive()
  const { sessionId, inputSha } = options
  if (!Array.isArray(messages) || typeof sessionId !== 'string' || !sessionId ||
      typeof inputSha !== 'string' || !sha256Pattern.test(inputSha)) invalidArchive()

  const matchingInputs = []
  const toolBlocks = []
  for (let index = 0; index < messages.length; index++) {
    const message = messages[index]
    if (!message || typeof message !== 'object' || Array.isArray(message) ||
        message.session_id !== sessionId) invalidArchive()

    const content = message.message?.content
    const hasResult = Array.isArray(content) && content.some(block => block?.type === 'tool_result')
    if (hasResult && content.some(block => block?.type !== 'tool_result')) invalidArchive()
    if (message.type === 'user' && message.parent_tool_use_id == null &&
        message.parent_agent_id == null && message.agent_id == null &&
        (typeof content === 'string' ||
         (Array.isArray(content) && !hasResult))) {
      matchingInputs.push({ index, uuid: message.uuid })
    }

    if (!Array.isArray(content)) continue
    for (const block of content) {
      if (block?.type !== 'tool_use' && block?.type !== 'tool_result') continue
      const expectedType = block.type === 'tool_use' ? 'assistant' : 'user'
      if (message.type !== expectedType || message.parent_tool_use_id != null ||
          message.parent_agent_id != null || message.agent_id != null) {
        invalidArchive()
      }
      toolBlocks.push({ index, block })
    }
  }

  if (matchingInputs.length !== 1 || typeof matchingInputs[0].uuid !== 'string' ||
      !matchingInputs[0].uuid || sha256(matchingInputs[0].uuid) !== inputSha) invalidArchive()
  const inputIndex = matchingInputs[0].index
  const requests = new Map()
  const results = new Set()

  for (const { index, block } of toolBlocks) {
    if (index <= inputIndex) invalidArchive()
    if (block.type === 'tool_use') {
      if (typeof block.id !== 'string' || !block.id ||
          typeof block.name !== 'string' || !block.name || requests.has(block.id)) invalidArchive()
      requests.set(block.id, { callSha: sha256(block.id), nameSha: sha256(block.name) })
      continue
    }

    if (typeof block.tool_use_id !== 'string' || !block.tool_use_id ||
        !requests.has(block.tool_use_id) || results.has(block.tool_use_id)) invalidArchive()
    if (Object.hasOwn(block, 'is_error') && typeof block.is_error !== 'boolean') invalidArchive()
    results.add(block.tool_use_id)
    requests.get(block.tool_use_id).state = block.is_error === true ? 1 : 0
  }

  if (results.size !== requests.size) invalidArchive()
  const digest = createHash('sha256')
  const ordered = [...requests.values()].sort((left, right) =>
    left.callSha < right.callSha ? -1 : left.callSha > right.callSha ? 1 : 0)
  for (const call of ordered) {
    digest.update(`${call.callSha}:${call.nameSha}:${call.state}\n`, 'ascii')
  }
  return {
    version: 1,
    session_sha: sha256(sessionId),
    input_sha: inputSha,
    calls: requests.size,
    sha256: digest.digest('hex'),
  }
}

function usage(data) {
  return Object.fromEntries(counters.filter(k => Number.isSafeInteger(data?.[k]) && data[k] >= 0)
    .map(k => [k, data[k]]))
}

export function observeSdk(write) {
  const first = new Set()
  const streams = new Map()
  let runtimeErrors = 0

  const isNonEmptyString = value => typeof value === 'string' && value.length > 0

  function stream(event, parent, ttftMs) {
    const { type, message, delta, content_block } = event
    const row = { type }
    const active = streams.get(parent)
    if (active && active.firstOutputMs === undefined) {
      const hasContent =
        (type === 'content_block_start' &&
          ((content_block?.type === 'text' && isNonEmptyString(content_block.text)) ||
            (content_block?.type === 'thinking' && isNonEmptyString(content_block.thinking)) ||
            (content_block?.type === 'tool_use' && isNonEmptyString(content_block.name)))) ||
        (type === 'content_block_delta' &&
          ((delta?.type === 'text_delta' && isNonEmptyString(delta.text)) ||
            (delta?.type === 'thinking_delta' && isNonEmptyString(delta.thinking)) ||
            (delta?.type === 'input_json_delta' && isNonEmptyString(delta.partial_json))))
      if (hasContent) {
        // firstOutputMs is message_start to the first content event
        active.firstOutputMs = Math.round(performance.now() - active.start)
      }
    }
    switch (type) {
      case 'message_start': {
        const state = { start: performance.now(), counts: {text_chunks:0, text_chars:0, tool_chunks:0, tool_chars:0} }
        // ttftMs is request to message_start
        if (Number.isSafeInteger(ttftMs) && ttftMs >= 0) state.streamStartMs = ttftMs
        streams.set(parent, state)
        first.delete(parent)
        row.message = { id: message?.id, usage: usage(message?.usage) }
        break
      }
      case 'content_block_delta': {
        // Fold every fragment locally, preserving the one-delta bridge protocol.
        const state = streams.get(parent)
        if (state?.counts) {
          const key = delta?.type === 'text_delta' ? 'text'
            : delta?.type === 'input_json_delta' ? 'tool' : null
          const value = key === 'text' ? delta?.text : delta?.partial_json
          if (typeof delta !== 'object' || Array.isArray(delta) ||
              typeof delta?.type !== 'string' || (key && typeof value !== 'string')) state.counts = null
          else if (key && value.length) {
            state.counts[key + '_chunks']++
            // Count Unicode code points, matching Python len(), not UTF-16 units.
            for (const _ of value) state.counts[key + '_chars']++
          }
        }
        if (first.has(parent)) return
        first.add(parent)
        row.delta = { type: delta?.type }
        break
      }
      case 'message_delta':
        row.delta = { stop_reason: delta?.stop_reason }
        row.usage = usage(event.usage)
        break
      case 'message_stop': {
        const state = streams.get(parent)
        if (state) {
          row.sdk_observer_ms = Math.round(performance.now() - state.start)
          if (state.streamStartMs !== undefined) row.stream_start_ms = state.streamStartMs
          if (state.firstOutputMs !== undefined) row.sdk_first_output_ms = state.firstOutputMs
          if (state.counts) row.delta_counts = state.counts
          streams.delete(parent)
        }
        first.delete(parent)
        break
      }
      default:
        return
    }
    write({ type: 'stream_event', event: row, parent_tool_use_id: parent })
  }

  function onMessage(m) {
    if (m.type === 'stream_event') return stream(m.event, m.parent_tool_use_id ?? null, m.ttft_ms)
    if (m.type === 'system' && ['init','compact_boundary'].includes(m.subtype)) {
      write({ type: m.type, subtype: m.subtype, session_id: m.session_id })
    } else if (m.type === 'rate_limit_event') {
      write({ type: m.type, status: m.rate_limit_info?.status })
    } else if (['assistant','user'].includes(m.type) && Array.isArray(m.message?.content)) {
      for (const b of m.message.content) {
        if (b.type === 'tool_use') write({ type: b.type, id: b.id, name: b.name })
        if (b.type === 'tool_result') {
          write({ type: b.type, tool_use_id: b.tool_use_id, is_error: b.is_error === true })
        }
      }
    }
  }

  // Only call after submit resolves. An SDK result alone cannot attest Cherry's outcome.
  function onResult({ inputId, result, outcome, facts }) {
    if (!inputId || result?.user_message_uuid !== inputId || !result.session_id ||
        result.type !== 'result' || result.parent_tool_use_id || result.agent_id) {
      throw new Error('unexpected result identity')
    }
    first.clear()
    streams.clear()
    const { session_id, subtype, stop_reason, is_error, num_turns, duration_ms, duration_api_ms,
            api_error_status, terminal_reason } = result
    write({ type: 'result', inputId, outcome, facts, session_id, subtype, stop_reason, is_error,
            num_turns, duration_ms, duration_api_ms, api_error_status, terminal_reason,
            denials: result.permission_denials?.length ?? 0, usage: usage(result.usage) })
  }

  const hooks = {}
  for (const name of ['PreToolUse','PostToolUse','PostToolUseFailure','PreCompact','Stop']) {
    hooks[name] = [{ hooks: [async (data, id) => {
      write({ type: 'hook', hook_event_name: name, tool_name: data.tool_name,
              tool_use_id: id ?? data.tool_use_id })
      return {}
    }] }]
  }
  return { hooks, onMessage, onResult, onError() { runtimeErrors++ },
           get runtimeErrors() { return runtimeErrors } }
}
