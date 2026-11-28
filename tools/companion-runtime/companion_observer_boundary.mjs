/** Read-only protocol boundary for an already-owned companion thread.
 * No socket, persistence, execution or QQ authority is created here.
 */
export class ObserverBoundary {
  constructor(threadId) {
    if (typeof threadId !== 'string' || !threadId) throw new Error('thread_binding_required');
    this.threadId = threadId;
  }

  fromObserver(message) {
    if (!message || typeof message !== 'object' || Array.isArray(message)) return false;
    // Replies to server RPCs must never enter the execution connection.
    if (typeof message.method !== 'string') return false;
    const p = message.params;
    if (!p || typeof p !== 'object' || Array.isArray(p)) return false;
    if (p.threadId !== this.threadId) return false;
    if (message.method === 'thread/read') {
      return Object.keys(p).every(k => ['threadId', 'includeTurns'].includes(k)) &&
        (p.includeTurns === undefined || typeof p.includeTurns === 'boolean');
    }
    // Attach without accepting any model, permission, instruction, cwd or
    // configuration override. The owning host must already hold this thread.
    if (message.method === 'thread/resume') {
      return Object.keys(p).every(k => ['threadId', 'excludeTurns'].includes(k)) &&
        (p.excludeTurns === undefined || typeof p.excludeTurns === 'boolean');
    }
    return false;
  }

  fromHost(message) {
    if (!message || typeof message !== 'object' || Array.isArray(message)) return false;
    if (typeof message.method !== 'string') return false; // RPC replies routed separately.
    if (Object.hasOwn(message, 'id')) return false; // Never expose actionable RPCs.
    const p = message.params;
    if (!p || typeof p !== 'object') return false;
    const id = p.threadId ?? p.thread?.id;
    return id === this.threadId && /^(thread|turn|item)\//.test(message.method);
  }
}
