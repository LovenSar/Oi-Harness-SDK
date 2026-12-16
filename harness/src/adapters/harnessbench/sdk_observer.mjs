/** Host-side projection for Evidence.on_sdk_record. The sink is a trusted, synchronous
 * transport to Evidence, which hashes correlation IDs before persistence.
 * Never forward whole SDK objects, message bodies, tool arguments, or exception text.
 */
const counters = ['input_tokens','output_tokens','cache_read_input_tokens','cache_creation_input_tokens']

function usage(data) {
  return Object.fromEntries(counters.filter(k => Number.isSafeInteger(data?.[k]) && data[k] >= 0)
    .map(k => [k, data[k]]))
}

export function observeSdk(write) {
  const first = new Set()
  let runtimeErrors = 0

  function stream(event, parent) {
    const { type, message, delta } = event
    const row = { type }
    switch (type) {
      case 'message_start':
        first.delete(parent)
        row.message = { id: message?.id, usage: usage(message?.usage) }
        break
      case 'content_block_delta':
        if (first.has(parent)) return
        first.add(parent)
        row.delta = { type: delta?.type }
        break
      case 'message_delta':
        row.delta = { stop_reason: delta?.stop_reason }
        row.usage = usage(event.usage)
        break
      case 'message_stop':
        first.delete(parent)
        break
      default:
        return
    }
    write({ type: 'stream_event', event: row, parent_tool_use_id: parent })
  }

  function onMessage(m) {
    if (m.type === 'stream_event') return stream(m.event, m.parent_tool_use_id ?? null)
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
