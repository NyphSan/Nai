// Pure shared group-runtime policy. Keep this module free of I/O and optional
// runtime dependencies so the service can use lease policy without importing
// the worker, SQLite, transport, or model/image adapters.

function sendAuthorized(config) {
  return config?.route?.send_enabled === true
    && typeof config.route.authorization_ref === 'string'
    && !!config.route.authorization_ref.trim();
}

function nativeDrawingConfigured(config) {
  return config?.worker?.drawing_enabled === true
    && config.worker.drawing_runner === 'codex-native-v1'
    && typeof config.route?.drawing_authorization_ref === 'string'
    && !!config.route.drawing_authorization_ref.trim()
    && sendAuthorized(config);
}

export function workerLeaseGraceSeconds(config) {
  if (!nativeDrawingConfigured(config)) return 130;
  const configured = config.model?.image_timeout_seconds;
  const timeout = configured === undefined ? 300
    : Number.isInteger(configured) && configured >= 1 && configured <= 600 ? configured : 600;
  return timeout + 30;
}

export function controllerLeaseGraceSeconds(config) {
  return nativeDrawingConfigured(config) ? Math.max(300, workerLeaseGraceSeconds(config)) : 300;
}
