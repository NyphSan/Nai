const ID_PATTERN = /^[a-z][a-z0-9._-]{0,79}$/;
const VERSION_PATTERN = /^[A-Za-z0-9][A-Za-z0-9.+_-]{0,79}$/;

function pluginKey(id, version) { return `${id}@${version}`; }

function assertPluginRef(ref) {
  if (!ref || typeof ref !== 'object' || typeof ref.id !== 'string' || !ID_PATTERN.test(ref.id)
      || typeof ref.version !== 'string' || !VERSION_PATTERN.test(ref.version)) {
    const error = new TypeError('capability_plugin_ref_invalid');
    error.code = 'capability_plugin_ref_invalid';
    throw error;
  }
}

function capabilityHandlers(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const result = new Map();
  for (const [name, declaration] of Object.entries(value)) {
    if (!ID_PATTERN.test(name)) return null;
    const handler = typeof declaration === 'function' ? declaration : declaration?.run;
    if (typeof handler !== 'function') return null;
    result.set(name, handler);
  }
  return result;
}

/**
 * Registry for detachable capability providers. Lifecycle callbacks belong to
 * the host: this module never sends cancellation to an external provider.
 */
export function createCapabilityRegistry({ legacyCapabilities = null } = {}) {
  const plugins = new Map();
  let invocationSequence = 0;

  function register(plugin) {
    const { id, version } = plugin || {};
    const ref = { id, version };
    assertPluginRef(ref);
    const handlers = capabilityHandlers(plugin.capabilities);
    if (!handlers || !handlers.size) {
      const error = new TypeError('capability_plugin_invalid');
      error.code = 'capability_plugin_invalid';
      throw error;
    }
    const key = pluginKey(id, version);
    if (plugins.has(key)) {
      const error = new Error('capability_plugin_duplicate');
      error.code = 'capability_plugin_duplicate';
      throw error;
    }
    const record = { id, version, handlers, enabled: plugin.enabled !== false, inFlight: new Map() };
    plugins.set(key, record);
    return { id, version, capabilities: [...handlers.keys()], enabled: record.enabled };
  }

  if (legacyCapabilities !== null && Object.keys(legacyCapabilities).length > 0) {
    const handlers = capabilityHandlers(legacyCapabilities);
    if (!handlers) throw new TypeError('legacy_capability_map_invalid');
    register({ id: 'legacy-function-map', version: '1', capabilities: Object.fromEntries(handlers) });
  }

  function getPlugin(ref) {
    assertPluginRef(ref);
    return plugins.get(pluginKey(ref.id, ref.version)) || null;
  }

  function resolve(capability, ref = null) {
    if (typeof capability !== 'string' || !ID_PATTERN.test(capability)) return null;
    if (ref !== null) {
      const record = getPlugin(ref);
      if (!record || !record.enabled || !record.handlers.has(capability)) return null;
      return { id: record.id, version: record.version, capability, handler: record.handlers.get(capability) };
    }
    const matches = [...plugins.values()].filter(record => record.enabled && record.handlers.has(capability));
    if (matches.length !== 1) return null;
    const record = matches[0];
    return { id: record.id, version: record.version, capability, handler: record.handlers.get(capability) };
  }

  async function dispatch(capability, args, { plugin: ref = null, taskId = null } = {}) {
    const selected = resolve(capability, ref);
    if (!selected) {
      const error = new Error('capability_unavailable');
      error.code = 'capability_unavailable';
      throw error;
    }
    const record = getPlugin(selected);
    const invocationId = `cap-${++invocationSequence}`;
    const invocation = { invocationId, taskId, plugin: { id: selected.id, version: selected.version } };
    record.inFlight.set(invocationId, invocation);
    try { return await selected.handler(args); }
    finally { record.inFlight.delete(invocationId); }
  }

  function disable(id, version = null) {
    const records = version === null
      ? [...plugins.values()].filter(record => record.id === id)
      : [plugins.get(pluginKey(id, version))].filter(Boolean);
    if (!records.length) return { status: 'not_found', id, version };
    for (const record of records) record.enabled = false;
    return { status: 'disabled', id, versions: records.map(record => record.version), inFlight: records.reduce((n, r) => n + r.inFlight.size, 0) };
  }

  function enable(ref) {
    const record = getPlugin(ref);
    if (!record) return { status: 'not_found', ...ref };
    record.enabled = true;
    return { status: 'enabled', id: record.id, version: record.version };
  }

  async function detach(ref, { mode = null, host = null } = {}) {
    const record = getPlugin(ref);
    if (!record) return { status: 'not_found', ...ref };
    record.enabled = false;
    const active = [...record.inFlight.values()];
    if (active.length && mode === null) {
      return { status: 'drain_or_cancel_required', id: record.id, version: record.version, inFlight: active };
    }
    if (mode === 'drain') {
      if (typeof host?.drain !== 'function') throw new TypeError('capability_host_drain_required');
      await host.drain({ id: record.id, version: record.version, inFlight: active });
      if (record.inFlight.size) return { status: 'drain_pending', id: record.id, version: record.version,
        inFlight: [...record.inFlight.values()], providerCancellation: 'not_requested' };
    } else if (mode === 'cancel') {
      if (typeof host?.cancel !== 'function') throw new TypeError('capability_host_cancel_required');
      // Cancellation is explicitly delegated to the task host; the provider is
      // not contacted or assumed to support cancellation.
      await host.cancel({ id: record.id, version: record.version, inFlight: active });
    } else if (mode !== null) {
      throw new TypeError('capability_detach_mode_invalid');
    }
    plugins.delete(pluginKey(record.id, record.version));
    return { status: 'detached', id: record.id, version: record.version, inFlightAtDetach: active.length,
      providerCancellation: mode === 'cancel' ? 'host_requested_only' : 'not_requested' };
  }

  function list() {
    return [...plugins.values()].map(record => ({ id: record.id, version: record.version,
      capabilities: [...record.handlers.keys()], enabled: record.enabled, inFlight: record.inFlight.size }));
  }

  return Object.freeze({ register, resolve, dispatch, disable, enable, detach, list });
}
