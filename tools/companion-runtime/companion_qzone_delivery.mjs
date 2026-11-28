import path from 'node:path';
import { pathToFileURL } from 'node:url';

const ALLOWED_VISIBILITY = new Set([1, 4, 16, 64, 128]);
const UIN = /^[1-9]\d{0,19}$/;

function result(status, reason, receipt) {
  return {
    status,
    ...(receipt ? { receipt } : {}),
    ...(reason ? { reason } : {}),
  };
}

function validateTarget(target, requestBotId) {
  if (!target || target.kind !== 'qzone' || typeof target.botId !== 'string' || !UIN.test(target.botId)) {
    return 'invalid_qzone_target';
  }
  if (!requestBotId || target.botId !== requestBotId) return 'bot_mismatch';
  if (!Number.isInteger(target.visibility) || !ALLOWED_VISIBILITY.has(target.visibility)) {
    return 'explicit_visibility_required';
  }
  if (target.visibility === 16 || target.visibility === 128) {
    if (!Array.isArray(target.targetUins) || target.targetUins.length === 0
      || target.targetUins.some((uin) => typeof uin !== 'string' || !UIN.test(uin))) {
      return 'visible_uins_required';
    }
  } else if (target.targetUins !== undefined) {
    return 'target_uins_only_allowed_for_selected_visibility';
  }
  return null;
}

function imageFileUrl(imagePath) {
  if (imagePath === undefined || imagePath === null) return null;
  if (typeof imagePath !== 'string' || !path.isAbsolute(imagePath)) return null;
  // The caller owns artifact existence/provenance validation. This adapter only encodes
  // the supplied local path in the file:// form accepted by SnowLuma's action.
  return pathToFileURL(imagePath).href;
}

function responseFailure(response) {
  return response?.status === 'failed'
    || (Number.isInteger(response?.retcode) && response.retcode !== 0);
}

/**
 * Create a single-attempt adapter for SnowLuma's OneBot raw action transport.
 * request must be bound to an authenticated bot and expose that bot's ID as request.botId.
 * Set readBack=true to issue one read-only get_qzone_msg_detail for the returned tid.
 */
export function createQzoneDelivery({ request, readBack = false } = {}) {
  if (typeof request !== 'function') {
    return async () => result('unavailable', 'request_unavailable');
  }

  const requestBotId = typeof request.botId === 'string' && UIN.test(request.botId)
    ? request.botId
    : null;

  return async ({ target, text, imagePath } = {}) => {
    if (!requestBotId) return result('unavailable', 'request_bot_identity_unavailable');

    const targetError = validateTarget(target, requestBotId);
    if (targetError) return result('rejected', targetError);

    if (typeof text !== 'string' || !text.trim()) return result('rejected', 'text_required');
    const image = imageFileUrl(imagePath);
    if (imagePath !== undefined && imagePath !== null && !image) {
      return result('rejected', 'image_path_must_be_absolute_local_path');
    }

    const params = {
      content: text,
      ugc_right: target.visibility,
      ...(target.targetUins ? { target_uins: [...target.targetUins] } : {}),
      ...(image ? { images: [image] } : {}),
    };

    let response;
    try {
      // Exactly one mutating request. Any thrown transport error is ambiguous and is never retried.
      response = await request('send_qzone_msg', params);
    } catch {
      return result('unknown', 'send_transport_result_unknown');
    }

    if (responseFailure(response)) {
      const code = response.retcode;
      if (code === 1404) return result('unavailable', 'qzone_action_unavailable');
      if ([1400, 1401, 1403, 1413].includes(code)) return result('rejected', `retcode_${code}`);
      // SnowLuma maps any handler exception to 100, including errors after dispatch.
      return result('unknown', 'send_failure_effect_unconfirmed');
    }
    if (response?.status !== 'ok' || response?.retcode !== 0
      || typeof response?.data?.tid !== 'string' || !response.data.tid.trim()) {
      return result('unknown', 'send_response_did_not_confirm_tid');
    }

    const receipt = {
      tid: response.data.tid,
      ...(Number.isSafeInteger(response.data.time) ? { time: response.data.time } : {}),
    };

    if (readBack === true) {
      try {
        const detail = await request('get_qzone_msg_detail', {
          tid: receipt.tid,
          target_uin: target.botId,
          pos: 0,
          num: 1,
        });
        receipt.readBack = detail?.status === 'ok' && detail?.retcode === 0
          && detail?.data?.tid === receipt.tid
          ? 'confirmed'
          : responseFailure(detail) ? 'rejected' : 'unknown';
      } catch {
        receipt.readBack = 'unknown';
      }
    }

    return result('accepted', undefined, receipt);
  };
}
