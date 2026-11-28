import {ObserverBoundary} from './companion_observer_boundary.mjs';

/** One observer connection, with its own authenticated host socket.
 * The owner socket is never passed here. The caller owns socket handshake and
 * closes only these two observer endpoints when this relay closes.
 */
export class ObserverRelay {
  constructor({threadId, sendHost, sendObserver, maxPending = 32}) {
    this.boundary = new ObserverBoundary(threadId);
    this.sendHost = sendHost;
    this.sendObserver = sendObserver;
    this.maxPending = maxPending;
    this.pending = new Map();
    this.sequence = 0;
    this.closed = false;
  }

  observer(message) {
    if (this.closed) return;
    const hasId = Object.hasOwn(message ?? {}, 'id');
    if (!this.boundary.fromObserver(message) || !hasId ||
        !['string', 'number'].includes(typeof message.id)) {
      if (hasId && typeof message?.method === 'string') this.sendObserver({
        id:message.id, error:{code:-32601,message:'companion_observer_read_only'},
      });
      return;
    }
    if (this.pending.size >= this.maxPending) {
      this.sendObserver({id:message.id,error:{code:-32000,message:'companion_observer_busy'}});
      return;
    }
    const id = `companion-observer-${++this.sequence}`;
    this.pending.set(id,message.id);
    try { this.sendHost({...message,id}); }
    catch {
      this.pending.delete(id);
      this.sendObserver({id:message.id,error:{code:-32000,message:'companion_observer_disconnected'}});
    }
  }

  host(message) {
    if (this.closed || !message || typeof message !== 'object') return;
    if (typeof message.method === 'string') {
      if (this.boundary.fromHost(message)) this.sendObserver(message);
      return;
    }
    if (!this.pending.has(message.id)) return;
    const id = this.pending.get(message.id);
    this.pending.delete(message.id);
    this.sendObserver({...message,id});
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    for (const id of this.pending.values()) this.sendObserver({
      id,error:{code:-32000,message:'companion_observer_disconnected'},
    });
    this.pending.clear();
  }
}
