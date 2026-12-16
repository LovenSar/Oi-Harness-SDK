/** Serialized access to an already configured thread. The backend owns execution.
 * dispatch acknowledges delivery. Only finish() can attest the outcome of that input.
 * A lost observation invalidates the handle: callers must reconcile before retrying.
 */
export function bindThread({ dispatch, finish, interrupt, release }) {
  const submitted = new Set()
  let current, closing, failure

  function lost(error) {
    failure ??= error instanceof Error ? error : new Error('observation lost')
    current?.invalidate(failure)
  }

  function terminal(inputId, value) {
    if (!current || current.inputId !== inputId || current.ended) {
      lost(new Error('unexpected terminal identity'))
      return
    }
    current.ended = true
    current.resolve(value)
  }

  async function submit({ inputId, text }) {
    if (closing) throw new Error('thread closed')
    if (failure) throw failure
    if (current) throw new Error('thread busy')
    if (typeof inputId !== 'string' || !inputId.trim() || typeof text !== 'string' || !text.trim()) {
      throw new TypeError('a non-empty inputId and text are required')
    }
    if (submitted.has(inputId)) throw new Error('duplicate input')
    submitted.add(inputId)
    const wait = Promise.withResolvers()
    // Loss must also cancel the wait for an acknowledgement or final reconciliation
    // after a terminal was delivered. A settled terminal promise cannot do that.
    const invalid = Promise.withResolvers()
    current = { inputId, resolve: wait.resolve, invalidate: invalid.reject, ended: false }
    async function reconcile() {
      const receipt = await dispatch({ inputId, text })
      if (failure) throw failure
      const value = await Promise.race([wait.promise, invalid.promise])
      if (failure) throw failure
      return finish(inputId, receipt, value)
    }
    try {
      const result = await Promise.race([reconcile(), invalid.promise])
      if (failure) throw failure
      return { ...result, inputId }
    } catch (error) {
      lost(error)
      throw error
    } finally {
      current = undefined
    }
  }

  const access = {
    submit,
    interrupt: async () => current && !closing ? interrupt() : undefined,
    close() {
      if (!closing) {
        if (current) lost(new Error('closed during submission'))
        closing = Promise.resolve().then(release)
      }
      return closing
    }
  }
  return { access, terminal, lost, pendingId: () => current?.inputId }
}
