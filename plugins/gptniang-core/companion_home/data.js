/* Read-only live data for the NAI companion home. */
(function (root) {
  'use strict';

  const TZ = 'Asia/Shanghai';
  const STATUS_LABELS = {
    running: '运行中', stale: '心跳过期', stopped: '已停止', failed: '已退出',
    ready: '已就绪', not_ready: '待连接', unavailable: '暂不可读', unknown: '未观测', unrecorded: '没有记录',
    scheduled: '已排定检查机会', paused: '已暂停', disabled: '已关闭', recorded: '有记录',
    accepted: '已受理', silent: '选择留白', attempting: '正在尝试', unknown_receipt: '回执未知',
    enabled: '已启用', disabled_plugin: '已停用', detached: '未安装', authorized: '已授权',
    authorization_required: '需要授权', configured: '已配置', declared: '实现已声明', not_configured: '未配置',
    not_running: '未运行', not_observed: '尚未观察', partial: '部分可读', empty: '暂无记录',
    confirmed_new: '新增', review: '复习', saved_unverified: '已保存 · 新增未核',
    applied_with_receipt: '同版本已有采用回执', not_confirmed: '有使用记录 · 采用未确认',
    not_observed: '还没用过', not_observed_use: '还没用过',
  };

  const text = (value, fallback = '') => typeof value === 'string' && value.trim() ? value.trim() : fallback;
  const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  const validTime = value => {
    if (typeof value !== 'string' || !value) return false;
    const time = Date.parse(value);
    return Number.isFinite(time);
  };
  const timeMs = value => validTime(value) ? Date.parse(value) : -Infinity;
  function formatTime(value, {date = true, seconds = false} = {}) {
    if (!validTime(value)) return '时间未核实';
    try {
      return new Intl.DateTimeFormat('zh-CN', {
        timeZone: TZ,
        ...(date ? {year: 'numeric', month: '2-digit', day: '2-digit'} : {}),
        hour: '2-digit', minute: '2-digit', ...(seconds ? {second: '2-digit'} : {}), hour12: false,
      }).format(new Date(value));
    } catch (_) { return '时间未核实'; }
  }
  function stateLabel(record) {
    if (!isObject(record)) return '未观测';
    return text(record.status_label, text(record.label, STATUS_LABELS[record.state] || STATUS_LABELS[record.status] || '状态未核实'));
  }
  function setText(id, value, fallback = '未观测') {
    const node = document.getElementById(id);
    if (node) node.textContent = text(value, fallback);
  }
  function appendLine(parent, className, parts) {
    const line = document.createElement('div');
    line.className = className;
    parts.forEach(part => {
      if (!part || !part.value) return;
      const span = document.createElement('span');
      if (part.className) span.className = part.className;
      span.textContent = part.value;
      line.appendChild(span);
    });
    parent.appendChild(line);
    return line;
  }
  function clearAndMessage(id, message) {
    const node = document.getElementById(id);
    if (!node) return;
    node.replaceChildren();
    const p = document.createElement('p');
    p.className = 'empty-state';
    p.textContent = message;
    node.appendChild(p);
  }
  function resetList(id) {
    const node = document.getElementById(id);
    if (node) node.replaceChildren();
    return node;
  }
  function todayString() {
    try {
      const parts = new Intl.DateTimeFormat('en-CA', {timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date());
      const map = Object.fromEntries(parts.filter(p => p.type !== 'literal').map(p => [p.type, p.value]));
      return `${map.year}-${map.month}-${map.day}`;
    } catch (_) { return ''; }
  }
  function sameShanghaiDay(value, day) {
    if (!validTime(value) || !/^\d{4}-\d{2}-\d{2}$/.test(day || '')) return false;
    try {
      const parts = new Intl.DateTimeFormat('en-CA', {timeZone: TZ, year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date(value));
      const map = Object.fromEntries(parts.filter(p => p.type !== 'literal').map(p => [p.type, p.value]));
      return `${map.year}-${map.month}-${map.day}` === day;
    } catch (_) { return false; }
  }
  function pluginStatus(plugin) {
    if (!isObject(plugin)) return '状态未核实';
    if (plugin.status === 'enabled') return plugin.available === false ? '已启用；当前插件不可用' : '已启用';
    if (plugin.status === 'disabled') return '已停用';
    if (plugin.status === 'detached') return '已移除';
    if (plugin.status === 'paused') return '已暂停';
    if (plugin.status === 'authorized') return '已授权';
    if (plugin.status === 'authorization_required') return '需要授权';
    return STATUS_LABELS[plugin.status] || '未观测';
  }
  function capabilityRows(status, plugins) {
    const tools = Array.isArray(status?.tools) ? status.tools : [];
    const pluginItems = Array.isArray(plugins?.plugins) ? plugins.plugins : [];
    const toolMap = new Map(tools.filter(isObject).map(item => [item.id, item]));
    const pluginMap = new Map(pluginItems.filter(isObject).map(item => [item.id, item]));
    const definitions = [
      {id: 'qq-chat', label: 'QQ', tool: 'qq-chat'},
      {id: 'codex', label: 'Codex', connection: true},
      {id: 'bilibili', label: 'B 站', tool: 'bilibili', plugin: 'bilibili'},
      {id: 'drawing', label: '绘画', tool: 'drawing', plugin: 'nai-drawing'},
      {id: 'vision', label: '视觉', plugin: 'nai-vision'},
      {id: 'voice', label: '语音', plugin: 'voice'},
    ];
    return definitions.map(def => {
      const tool = toolMap.get(def.tool);
      const plugin = pluginMap.get(def.plugin);
      const record = def.connection ? status?.brain?.connection : plugin || tool;
      const raw = plugin ? pluginStatus(plugin) : def.connection
        ? record?.state === 'ready' ? '执行入口就绪' : record?.state === 'not_ready' ? '待连接' : '未观测'
        : record ? stateLabel(record) : '未观测';
      const state = plugin ? (plugin.available === false && plugin.id !== 'bilibili' && plugin.status === 'enabled' ? 'unavailable' : plugin.status) : record?.state;
      return {id: def.id, label: def.label, value: shortCapability(raw), stateClass: capabilityClass(state), detail: plugin?.reason || tool?.detail || record?.detail || '',
        source: plugin ? '插件状态接口' : text(tool?.source, def.connection ? '当前 Codex 执行入口状态' : '能力状态接口')};
    });
  }
  function capabilityClass(state) {
    if (['ready', 'running', 'enabled', 'authorized'].includes(state)) return 'is-ready';
    if (state === 'partial') return 'is-partial';
    if (['configured', 'pending', 'authorization_required'].includes(state)) return 'is-pending';
    if (['disabled', 'paused', 'stopped', 'detached', 'not_configured'].includes(state)) return 'is-off';
    return 'is-unknown';
  }
  function shortChannel(record) {
    if (!isObject(record)) return '状态未知';
    if (record.state === 'ready') return '就绪';
    if (record.state === 'not_ready' || record.state === 'not_running') return '待连接';
    if (record.state === 'disabled' || record.state === 'stopped') return '已停用';
    return '未知';
  }
  function shortCapability(value) {
    const replacements = [
      [/本地运行器支持.*/, '已声明'], [/declared/i, '已声明'], [/未就绪|not_ready/i, '待连接'], [/已停用|disabled/i, '已停用'],
      [/unavailable|暂不可读|未观测|状态未核实/i, '未观测'], [/待确认/, '待确认'], [/部分/, '部分可用'],
      [/configured|已配置/, '已配置'], [/detached|已移除/i, '未安装'], [/已启用/, '已启用'], [/已就绪|就绪/, '已就绪'],
    ];
    for (const [pattern, replacement] of replacements) if (pattern.test(value)) return value.replace(pattern, replacement);
    return value || '未观测';
  }
  function indicator(id, state) {
    const field = document.getElementById(id);
    const node = field?.closest('.st-row')?.querySelector('.k .sm') || document.getElementById(`${id}Indicator`);
    if (!node) return;
    node.classList.remove('unknown', 'none', 'pend', 'off');
    if (['ready', 'running', 'recorded', 'scheduled', 'sent', 'delivered'].includes(state)) return;
    if (['accepted', 'attempting', 'partial', 'configured'].includes(state)) { node.classList.add('pend'); return; }
    node.classList.add(['disabled', 'stopped', 'not_configured', 'silent', 'not_sent'].includes(state) ? 'off' : 'unknown');
  }
  function actualReceipt(status) {
    const wake = status?.persona?.last_actual_wake;
    if (isObject(wake) && wake.state === 'recorded') {
      if (wake.role_choice === 'silent' && wake.delivery_status === 'not_sent') {
        return '最近唤醒 · 留白';
      }
      if (wake.role_status === 'accepted') {
        return `最近唤醒 · 已受理${wake.delivery_status ? ` / ${wake.delivery_status}` : ' / 投递未知'}`;
      }
      if (wake.role_status === 'unknown' || wake.send_state === 'unknown') {
        return '最近唤醒 · 回执未知';
      }
      if (wake.role_status) return `最近唤醒 · ${wake.role_status}`;
      return '最近唤醒 · 回执未知';
    }
    const last = status?.brain?.last_decision?.last_outcome;
    if (isObject(last) && isObject(last.outcome)) {
      const outcome = last.outcome;
      const receipt = text(outcome.send_state, text(outcome.status));
      return `主人私聊上次动作：${receipt || 'unknown'} · ${formatTime(last.recorded_at)}`;
    }
    return '尚无可核实的实际动作回执';
  }
  function thought(status, learning) {
    const persona = status?.persona || {};
    const feeling = persona.last_feeling;
    if (isObject(feeling) && feeling.state === 'recorded' && text(feeling.detail)) {
      return {value: feeling.detail, source: `${text(feeling.source, '奈的探索自述')} · ${formatTime(feeling.source_occurred_at || feeling.observed_at)}`};
    }
    const interest = persona.interest;
    if (isObject(interest) && !['unrecorded', 'unknown', 'unavailable'].includes(interest.state) && text(interest.label)) {
      return {value: interest.label, source: `${text(interest.source, '奈的关注记录')} · ${formatTime(interest.source_occurred_at || interest.updated_at || interest.observed_at)}`};
    }
    const question = focusedQuestion(learning);
    if (question) {
      return {value: question.why_care, source: `原问题记录中的在意依据 · ${formatTime(question.first_occurred_at || question.registered_at)}`,
        question, questionSource: question.sources?.find(row => isObject(row) && row.evidence_role === 'interest_basis')};
    }
    return {value: '当前没有可核验的奈自述或关注依据。', source: '未把运行状态或历史台词当作奈此刻的想法。'};
  }
  function lastRevisit(q) {
    const latestRead = Math.max(-Infinity, ...(q?.materials || []).map(m => timeMs(m?.read_at || m?.occurred_at)));
    return [...(q?.revisits || [])].filter(r => validTime(r?.recorded_at) && timeMs(r.recorded_at) >= latestRead)
      .sort((a, b) => timeMs(b.recorded_at) - timeMs(a.recorded_at))[0];
  }
  function focusedQuestion(learning) {
    return (Array.isArray(learning?.questions) ? learning.questions : [])
      .filter(q => isObject(q) && ['open', 'partial'].includes(q.state) && text(q.why_care)
        && Array.isArray(q.sources) && q.sources.some(row => isObject(row) && row.evidence_role === 'interest_basis'))
      .sort((a, b) => {
        const resting = q => ['put_aside', 'fade'].includes(lastRevisit(q)?.outcome);
        return Number(resting(a)) - Number(resting(b))
          || timeMs(b.updated_at || b.first_occurred_at) - timeMs(a.updated_at || a.first_occurred_at);
      })[0] || null;
  }
  function activityRows(learning, status) {
    const rows = [];
    const seen = new Set();
    const actions = Array.isArray(learning?.actions) ? learning.actions : [];
    for (const action of actions) {
      if (!isObject(action)) continue;
      if (action.activity_status === 'planned' || action.category === 'planned') continue;
      const at = action.activity_at || action.updated_at || action.started_at;
      if (!sameShanghaiDay(at, learning?.day)) continue;
      const stable = action.agenda_id || action.item_id || action.source_id || action.event_id;
      const key = stable ? `action:${action.route || ''}:${stable}`
        : `action:${action.route || ''}:${action.category || ''}:${at}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const label = action.activity_status === 'planned' ? '排定' : action.activity_status === 'in_progress' ? '进行中'
        : action.category === 'exploration' ? '自主探索记录' : action.category === 'reading' ? '阅读'
        : action.category === 'discovery' ? '寻找材料' : action.category === 'review' ? '复习'
          : action.action_kind === 'question_revisit' ? '想起原来的问题'
          : action.action_kind === 'question_clue_review' ? '考虑了一条线索'
          : action.category === 'in_progress' ? '进行中' : text(action.status, '活动记录');
      const reason = text(action.last_result?.reason, text(action.last_result?.next_source_error));
      rows.push({key, at, title: `${text(action.route_label, text(action.origin?.label, '个人活动'))} · ${label}`,
        detail: reason ? humanReason(reason) : text(action.result_claim, text(action.last_result?.status, '原记录未提供结论')),
        source: text(action.origin?.label, text(action.route_label, '原活动记录')),
        kind: 'activity', dedupeUrl: text(action.url, text(action.last_result?.source, ''))});
    }
    const items = Array.isArray(learning?.items) ? learning.items : [];
    const linkedCandidates = new Set(items.map(item => item?.candidate_id).filter(value => typeof value === 'string'));
    for (let index = rows.length - 1; index >= 0; index -= 1) {
      // Learning outcomes appear in the learning tab; do not repeat the same candidate as a second activity.
      const action = actions.find(item => item?.agenda_id && rows[index].key === `action:${item.route || ''}:${item.agenda_id}`);
      if (action && linkedCandidates.has(action.last_result?.candidate_id)) rows.splice(index, 1);
    }
    for (const item of items) {
      if (!isObject(item) || !sameShanghaiDay(item.created_at, learning?.day)) continue;
      const key = `candidate:${item.route || ''}:${item.candidate_id || item.source_id || item.created_at}`;
      if (seen.has(key)) continue;
      seen.add(key);
      rows.push({key, at: item.created_at,
        title: `${text(item.route_label, text(item.origin?.label, '奈的经历'))} · ${confirmationLabel(item.confirmation?.status)}`,
        detail: text(item.summary, item.summary_status === 'withheld_original_message' ? '原消息已隐藏；此处不展示正文。' : '没有可展示的经历摘要。'),
        source: text(item.origin?.label, text(item.source_type, '来源未核实')),
        kind: 'experience', candidate: item});
    }
    for (const question of Array.isArray(learning?.questions) ? learning.questions : []) {
      if (!isObject(question) || !Array.isArray(question.materials)) continue;
      for (const material of question.materials) {
        if (!isObject(material)) continue;
        const at = material.read_at || material.occurred_at;
        const url = text(material.url, '');
        const hash = text(material.sha256, '');
        if (!validTime(at) || !url || !/^https:\/\//i.test(url)) continue;
        const duplicate = rows.some(row => row.dedupeUrl === url && Math.abs(timeMs(row.at) - timeMs(at)) < 1000);
        if (duplicate) continue;
        const key = `question-material:${question.question_id || ''}:${hash || url}:${at}`;
        if (seen.has(key)) continue;
        seen.add(key);
        let host = '公开网页';
        try { host = new URL(url).hostname; } catch (_) {}
        rows.push({key, at, title: '奈留下的问题 · 实际读过材料', detail: `材料来源 ${host}；问题本身仍按原记录显示。`,
          source: `奈的问题材料 · ${formatTime(question.first_occurred_at || question.registered_at)}`, kind: 'question-material', dedupeUrl: url});
      }
    }
    const wake = status?.persona?.last_actual_wake;
    if (isObject(wake) && wake.state === 'recorded' && validTime(wake.occurred_at)) {
      const key = `wake:${text(wake.event_id, `${wake.run_id || ''}:${wake.occurred_at}`)}`;
      if (!seen.has(key)) {
        const quiet = wake.role_choice === 'silent' && wake.delivery_status === 'not_sent';
        const choice = quiet ? '本次选择不向QQ发言；醒后行动见详情'
          : wake.role_status === 'accepted' ? `已受理 · ${text(wake.delivery_status, '投递未知')}`
          : wake.role_status === 'unknown' || wake.send_state === 'unknown' ? '回执未知'
          : text(wake.role_status, '角色选择未核实');
        rows.push({key, at: wake.occurred_at, title: '独立人格唤醒机会', detail: quiet ? choice : `${choice}；此记录不代表 QQ 消息投递。`,
          source: '同范围心情唤醒与角色回执',
          sourceDetail: `role_choice=${text(wake.role_choice, '未记录')}; role_status=${text(wake.role_status, '未记录')}; delivery_status=${text(wake.delivery_status, '未记录')}`, kind: 'wake'});
      }
    }
    rows.sort((a, b) => timeMs(b.at) - timeMs(a.at) || a.key.localeCompare(b.key));
    return rows;
  }
  function humanReason(reason) {
    const map = {no_locally_matching_directory_link: '未找到与该问题匹配的公开目录链接',
      daily_attempt_not_terminal_read: '当前阅读结果尚未完成核验', model_execution_failed: '模型执行未完成，原问题仍待接续',
      clue_reviewed:'已留下对这条线索的看法', question_revisited:'她的打算记录在原问题旁',
      brain_stop_learning:'这次阅读告一段落', no_relevant_link:'没有找到能接着读的相关资料',
      source_unreadable: '原材料暂时无法读取', reader_failed: '资料读取失败', reflection_not_supported: '本次材料没有形成有据的新理解'};
    return map[reason] || reason.replaceAll('_', ' ');
  }
  function confirmationLabel(value) {
    return STATUS_LABELS[value] || '已记录，新增性未核实';
  }
  function learnedRows(learning) {
    const rows = (Array.isArray(learning?.items) ? learning.items : []).filter(item => isObject(item) && sameShanghaiDay(item.created_at, learning?.day))
      .map(item => ({item, at: item.created_at, key: `candidate:${item.route || ''}:${item.candidate_id || item.source_id || item.created_at}`}));
    const candidates = new Set(rows.map(row => row.item.candidate_id).filter(Boolean));
    for (const action of Array.isArray(learning?.actions) ? learning.actions : []) {
      if (!isObject(action) || action.activity_status === 'planned' || action.activity_status === 'in_progress'
          || !sameShanghaiDay(action.activity_at || action.updated_at || action.started_at, learning?.day)) continue;
      const last = action.last_result;
      const isReview = action.category === 'review' || last?.novelty?.kind === 'review';
      const at = action.activity_at || action.updated_at || action.started_at;
      const sameExisting = candidates.has(last?.candidate_id) || rows.some(row => row.item?.route === action.route && row.at === at);
      if (!isReview || sameExisting) continue;
      rows.push({at, key: `review:${action.route || ''}:${action.agenda_id || action.item_id || action.last_trigger_id || at}`,
        review: true,
        item: {revision: last?.revision, confirmation: {status: 'review', reason: '今日复习原有理解，没有新增候选。'},
          later_use_status: {status: 'not_observed'},
          summary: text(action.question, text(action.origin?.label, '复习了已登记的问题；没有新增候选。')),
          route_label: text(action.route_label, '个人复习记录'), origin: action.origin, source_type: 'review'}});
    }
    const unique = new Map();
    for (const row of rows) unique.set(row.key, row);
    return [...unique.values()].sort((a, b) => timeMs(b.at) - timeMs(a.at));
  }
  function dailyToday(learning) {
    const day = learning?.day;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day || '') || day !== todayString()) return false;
    return true;
  }
  function projectHomeData(status, learning, plugins, acquiredSelf) {
    const statusOk = isObject(status) && status.schema === 'nai-persona-status-v1';
    const learningOk = isObject(learning) && learning.subject === 'nai' && typeof learning.day === 'string';
    const pluginOk = isObject(plugins) && Array.isArray(plugins.plugins);
    const selfOk = isObject(acquiredSelf) && typeof acquiredSelf.status === 'string'
      && ['ok', 'empty', 'partial', 'not_released'].includes(acquiredSelf.status)
      && Array.isArray(acquiredSelf.items);
    const runtime = statusOk ? status.brain?.runtime : null;
    const connection = statusOk ? status.brain?.connection : null;
    const channels = statusOk && Array.isArray(status.channels) ? status.channels : [];
    const privateChannel = channels.find(item => item?.id === 'qq-private');
    const next = statusOk ? status.persona?.next_wake : null;
    const thoughtRow = thought(statusOk ? status : {}, learningOk ? learning : {});
    const activities = learningOk ? activityRows(learning, statusOk ? status : null) : statusOk ? activityRows({}, status) : [];
    const learned = learningOk ? learnedRows(learning) : [];
    const focusQuestion = learningOk ? focusedQuestion(learning) : null;
    const exactToday = learningOk && dailyToday(learning);
    const uses = learned.map(({item}) => ({item, usage: item.later_use_status || {status: 'not_observed'}}));
    return {
      observedAt: statusOk ? status.observed_at : null,
      service: statusOk ? `${stateLabel(runtime)}${runtime?.detail ? ` · ${runtime.detail}` : ''}` : '运行状态暂不可读',
      brain: statusOk ? (runtime?.state === 'running' ? '运行中' : stateLabel(runtime)) : '未观测',
      brainState: runtime?.state || 'unknown',
      channel: statusOk ? `${shortChannel(connection)}${privateChannel ? ` · QQ私聊${shortChannel(privateChannel)}` : ''}` : '连接状态暂不可读',
      channelState: connection?.state || 'unknown',
      receipt: statusOk ? actualReceipt(status) : '实际回执暂不可读',
      receiptState: statusOk ? (status.persona?.last_actual_wake?.role_status || status.persona?.last_actual_wake?.delivery_status || status.brain?.last_decision?.last_outcome?.outcome?.send_state || 'unknown') : 'unknown',
      receiptTitle: statusOk && status.persona?.last_actual_wake?.state === 'recorded'
        ? `独立人格唤醒（不代表QQ消息投递）· 选择=${text(status.persona.last_actual_wake.role_choice, 'unknown')} · 角色结果=${text(status.persona.last_actual_wake.role_status, 'unknown')} · 发送=${text(status.persona.last_actual_wake.delivery_status, 'unknown')} · ${formatTime(status.persona.last_actual_wake.occurred_at)}`
        : statusOk ? '没有可核实的独立人格唤醒回执；不把 QQ 状态或历史发言代作回执。' : '状态接口暂不可读。',
      mood: statusOk ? stateLabel(status.persona?.mood) : '心情状态暂不可读',
      moodState: statusOk ? (status.persona?.mood?.state || 'unknown') : 'unknown',
      wake: statusOk ? stateLabel(next) : '唤醒安排暂不可读',
      wakeNext: statusOk && validTime(next?.next_slot_at) ? formatTime(next.next_slot_at, {date: false})
        : statusOk && validTime(next?.next_tick_at) ? formatTime(next.next_tick_at, {date: false})
        : statusOk ? '—:—' : '暂不可读',
      wakeMeta: statusOk && validTime(next?.next_slot_at) ? `可能唤醒 · ${formatTime(next.next_slot_at)} · 不保证触发`
        : statusOk && validTime(next?.next_tick_at) ? `下次内部检查 · ${formatTime(next.next_tick_at)} · 不代表会开口`
        : statusOk ? text(next?.detail, '没有已核实的下一次机会') : '唤醒安排暂不可读',
      capabilities: statusOk || pluginOk ? capabilityRows(statusOk ? status : {}, pluginOk ? plugins : {}) : null,
      thought: thoughtRow,
      activities: learningOk && exactToday ? activities : [],
      recentActivities: activities,
      activityReadable: learningOk || statusOk,
      learned: learningOk && exactToday ? learned : [],
      focusQuestion,
      hasToday: exactToday,
      learningDay: learningOk ? learning.day : null,
      learningStatus: learningOk ? learning.status : 'unavailable',
      learningCoverage: learningOk ? learning.coverage : null,
      uses,
      acquiredSelf: selfOk ? acquiredSelf : {status: 'unavailable', released: false, items: []},
      errors: {status: statusOk ? null : '状态接口返回结构不可用', learning: learningOk ? null : '学习接口返回结构不可用', plugins: pluginOk ? null : '插件状态暂不可读', acquiredSelf: selfOk ? null : '自我变化记录暂不可读'},
    };
  }
  function renderAcquiredSelf(model) {
    const host = resetList('selfStateTimeline');
    if (!host) return;
    const projection = model.acquiredSelf || {};
    if (model.errors.acquiredSelf) return clearAndMessage('selfStateTimeline', '自我变化记录暂不可读；未知状态不会显示为空。');
    if (projection.status === 'not_released' || projection.released === false) {
      return clearAndMessage('selfStateTimeline', '这项记录功能尚未开放；这里不会用旧习惯或临时心情代填。');
    }
    if (!projection.items.length) return clearAndMessage('selfStateTimeline', '目前没有可核实的自我变化记录。');
    const dimensions = {understanding: '理解', preference: '偏好', expression: '表达'};
    const stability = {tentative: '暂定', established: '已建立'};
    for (const item of projection.items.slice(0, 12)) {
      const card = document.createElement('article');
      card.className = 'self-state-entry';
      if (item.sync_status !== 'ok' || typeof item.statement !== 'string' || !item.statement.trim()) {
        const warning = document.createElement('p'); warning.className = 'self-state-warning';
        warning.textContent = '这条记录的摘要与自我状态字段不一致，暂不提供纠正入口。'; card.appendChild(warning);
        host.appendChild(card); continue;
      }
      const title = document.createElement('strong'); title.className = 'self-state-title';
      title.textContent = `${dimensions[item.dimension] || '状态'} · ${stability[item.stability] || '稳定性未核实'}`;
      card.appendChild(title);
      const statement = document.createElement('p'); statement.className = 'self-state-statement';
      statement.textContent = item.statement; card.appendChild(statement);
      const meta = document.createElement('p'); meta.className = 'self-state-meta';
      meta.textContent = `修订 ${Number.isInteger(item.revision) ? item.revision : '未核实'} · ${formatTime(item.updated_at)} · ${item.visibility === 'persona' ? '已核验为奈可见' : item.visibility === 'source_scope' ? '限定在原来源范围' : '可见范围未核实'}`;
      card.appendChild(meta);
      const histories = Array.isArray(item.history) ? item.history : [];
      if (histories.length) {
        const history = document.createElement('p'); history.className = 'self-state-history';
        const latest = histories[0];
        const prior = histories.find(entry => entry.revision === item.revision - 1 && typeof entry.summary === 'string');
        history.textContent = prior && prior.summary !== item.statement
          ? `上次记录：${prior.summary} · 修订 ${prior.revision} → ${item.revision}`
          : `最近修订：${latest.action || '记录更新'} · ${formatTime(latest.at)}`;
        card.appendChild(history);
      }
      const sources = Array.isArray(item.basis) ? item.basis : [];
      const basis = document.createElement('div'); basis.className = 'self-state-basis';
      const basisTitle = document.createElement('strong'); basisTitle.textContent = '依据'; basis.appendChild(basisTitle);
      if (!sources.length) {
        const unavailable = document.createElement('span'); unavailable.textContent = '没有可核的来源摘要。'; basis.appendChild(unavailable);
      } else for (const source of sources.slice(0, 4)) {
        const line = document.createElement('span');
        line.textContent = source.status === 'available'
          ? `${formatTime(source.at)} · ${text(source.excerpt, '原来源可读，未提供摘要。')}`
          : '来源暂不可核';
        basis.appendChild(line);
      }
      card.appendChild(basis);
      const adoption = document.createElement('p'); adoption.className = 'self-state-adoption';
      const uses = Array.isArray(item.later_use) ? item.later_use.filter(use => use.revision === item.revision) : [];
      const adopted = uses.some(use => use.stage === 'accepted_reply' && use.outcome === 'positive' && use.receipt === true);
      adoption.textContent = adopted
        ? '当前修订有同版本的正向后续使用回执；装配本身仍不等于采用。'
        : uses.length ? '当前修订有后续使用记录，但没有同版本正向采用回执；装配不等于采用。'
          : '当前修订尚无可核的后续使用记录；记录或装配不等于采用。';
      card.appendChild(adoption);
      const edit = document.createElement('details'); edit.className = 'self-state-edit';
      const summary = document.createElement('summary'); summary.textContent = '纠正这条记录'; edit.appendChild(summary);
      const form = document.createElement('form'); form.className = 'self-state-correction'; form.dataset.stateId = item.state_id || ''; form.dataset.revision = String(item.revision || '');
      const label = document.createElement('label'); label.textContent = '修正后的表述';
      const input = document.createElement('textarea'); input.maxLength = 240; input.required = true; input.value = item.statement; label.appendChild(input);
      const save = document.createElement('button'); save.type = 'submit'; save.textContent = '保存修正';
      const message = document.createElement('span'); message.className = 'self-state-save-message'; message.setAttribute('role', 'status');
      form.append(label, save, message); edit.appendChild(form); card.appendChild(edit); host.appendChild(card);
      form.addEventListener?.('submit', async event => {
        event.preventDefault();
        if (typeof root.companionRequest !== 'function') { message.textContent = '认证请求入口暂不可用。'; return; }
        save.disabled = true; message.textContent = '正在保存并核对新修订…';
        try {
          const receipt = await root.companionRequest('/api/acquired-self', {
            method: 'POST', body: {state_id: form.dataset.stateId, revision: Number(form.dataset.revision), summary: input.value.trim()}
          });
          message.textContent = `已保存修订 ${Number.isInteger(receipt.revision) ? receipt.revision : '完成'}；正在读取回执。`;
          await init();
        } catch (error) {
          const code = error?.body?.error;
          if (code === 'acquired_self_not_released') message.textContent = '这项记录功能尚未开放，当前更正没有保存。';
          else if (error?.status === 409) message.textContent = '记录已变化或暂不可纠正，正在刷新；请核对后再试。';
          else message.textContent = `保存失败：${text(error?.message, '接口暂不可用')}`;
          if (error?.status === 409) await init();
        } finally { save.disabled = false; }
      });
    }
    if (projection.status === 'partial') {
      const note = document.createElement('p'); note.className = 'self-state-warning'; note.textContent = '部分来源暂不可读，以上只显示已核实记录。'; host.prepend(note);
    }
  }
  function addTimelineRow(parent, row, learning = false) {
    const entry = document.createElement('div');
    entry.className = `ev ${learning ? 'learning-entry' : 'activity-entry'}`;
    const tm = document.createElement('span');
    tm.className = 'tm'; tm.textContent = formatTime(row.at, {date: true}); entry.appendChild(tm);
    const body = document.createElement('span'); body.className = 'event-body';
    const title = document.createElement('strong'); title.textContent = row.title; body.appendChild(title);
    const detail = document.createElement('span'); detail.className = 'event-detail'; detail.textContent = row.detail; body.appendChild(detail);
    const source = document.createElement('span'); source.className = 'event-source'; source.textContent = `来源：${row.source}`; body.appendChild(source);
    if (row.sourceDetail) source.title = row.sourceDetail;
    if (row.candidate) {
      const confirmation = row.candidate.confirmation || {};
      const use = row.candidate.later_use_status || {};
      const facts = document.createElement('span'); facts.className = 'event-evidence';
      const applied = use.status === 'applied_with_receipt' && use.revision === row.candidate.revision && use.receipt_id;
      const useLabel = applied ? '同版本已有采用回执' : use.status === 'not_confirmed' ? '有使用记录 · 采用未确认' : use.status === 'opportunity_not_seen' || use.status === 'not_observed' ? '还没用过（尚无采用记录）' : '采用状态未观测';
      facts.textContent = `${confirmationLabel(confirmation.status)} · ${useLabel}`;
      body.appendChild(facts);
    }
    entry.appendChild(body); parent.appendChild(entry);
  }
  function render(model) {
    const runtimeState = model.brainState;
    const topStatus = document.querySelector('.topbar .status');
    if (topStatus) {
      topStatus.classList.remove('is-ready', 'is-warning', 'is-unavailable');
      topStatus.classList.add(runtimeState === 'running' ? 'is-ready' : runtimeState === 'unknown' ? 'is-unavailable' : 'is-warning');
    }
    setText('serviceStatus', model.brain, '运行状态暂不可读');
    setText('brainStatus', model.brain, '未观测');
    setText('channelStatus', model.channel, '连接状态暂不可读');
    setText('receiptStatus', model.receipt, '实际回执暂不可读');
    const receiptNode = document.getElementById('receiptStatus');
    if (receiptNode) receiptNode.title = model.receiptTitle;
    renderWake(model);
    setText('mood', model.mood, '心情状态暂不可读');
    indicator('brainStatus', runtimeState);
    indicator('channelStatus', model.channelState);
    indicator('receiptStatus', model.receiptState);
    indicator('mood', model.moodState);
    const revisit = lastRevisit(model.focusQuestion);
    setText('interestLabel', {wait_for_evidence:'在等线索', put_aside:'暂时放下', fade:'曾经关注'}[revisit?.outcome] || '正在关注');
    setText('heroThought', model.focusQuestion?.question, model.errors.learning ? '关注记录暂不可读' : '当前没有已核实的开放问题');
    setText('heroSource', model.focusQuestion ? `奈留下的问题 · ${formatTime(model.focusQuestion.first_occurred_at || model.focusQuestion.registered_at)}` : '来源与时间未核实');
    setText('heroCaption', model.thought.value, '当前没有可核验的奈自述或关注依据。');
    setText('heroCaptionSource', model.thought.source, '来源与时间未核实');
    root.naiFocusQuestion = model.focusQuestion || null;
    if (typeof root.dispatchEvent === 'function' && typeof root.CustomEvent === 'function') {
      root.dispatchEvent(new root.CustomEvent('nai:focus', {detail: model.focusQuestion || null}));
    }
    const focusButton = document.getElementById('focusDetail');
    if (focusButton) {
      focusButton.disabled = !model.focusQuestion;
      if (model.focusQuestion) {
        focusButton.dataset.questionId = model.focusQuestion.question_id;
        focusButton.dataset.revision = String(model.focusQuestion.revision);
      } else {
        delete focusButton.dataset.questionId;
        delete focusButton.dataset.revision;
      }
    }
    setText('generatedAt', model.observedAt ? `状态读取 ${formatTime(model.observedAt)}` : '状态读取时间未核实');

    const capNode = resetList('capabilities');
    if (capNode) {
      if (model.capabilities === null) clearAndMessage('capabilities', model.errors.plugins || model.errors.status || '能力状态暂不可读');
      else if (!model.capabilities.length) clearAndMessage('capabilities', '没有可核实的能力条目');
      else for (const item of model.capabilities) {
        const line = appendLine(capNode, `row capability-row ${item.stateClass}`, [
          {value: item.label, className: 'capability-name'}, {value: item.value, className: 'capability-state'},
        ]);
        line.title = [item.source, item.detail].filter(Boolean).join(' · ');
      }
    }
    const activityNode = resetList('activityTimeline');
    if (activityNode) {
      if (!model.activityReadable) clearAndMessage('activityTimeline', '最近经历暂不可读；没有把未知当作空记录。');
      else if (!model.recentActivities.length) clearAndMessage('activityTimeline', '还没有可核实的近期经历。');
      else model.recentActivities.slice(0, 3).forEach(row => addTimelineRow(activityNode, row));
    }
    const learningNode = resetList('learningTimeline');
    if (learningNode) {
      if (model.errors.learning) clearAndMessage('learningTimeline', '学习记录暂不可读；没有把未知当作没有学习。');
      else if (!model.hasToday) clearAndMessage('learningTimeline', `今天（${model.learningDay || '上海日期未核实'}）的学习读取状态或日期无法核实。`);
      else if (!model.learned.length) clearAndMessage('learningTimeline', '今天没有可核实的学习记录。');
      else model.learned.slice(0, 8).forEach(row => addTimelineRow(learningNode, {
        at: row.at,
        title: `${confirmationLabel(row.item.confirmation?.status)} · ${text(row.item.route_label, text(row.item.origin?.label, '奈的经历'))}`,
        detail: text(row.item.summary, row.item.summary_status === 'withheld_original_message' ? '原始消息已隐藏。' : '没有可展示的理解摘要。'),
        source: text(row.item.origin?.label, text(row.item.source_type, '来源待核实')),
        candidate: row.item,
      }, true));
    }
    renderAcquiredSelf(model);
  }
  function renderWake(model) {
    setText('wakeNext', model.wakeNext, '—:—');
    const host = document.getElementById('wakeStatus');
    if (host) {
      host.replaceChildren();
      const state = document.createElement('span');
      state.textContent = model.wake;
      host.appendChild(state);
      const meta = document.createElement('span');
      meta.textContent = model.wakeMeta;
      host.appendChild(meta);
      host.title = model.wakeMeta;
    }
  }
  async function request(path) {
    const value = await root.companionRequest(path);
    if (isObject(value) && value.status >= 400) throw Object.assign(new Error('接口读取失败'), {status: value.status});
    return value;
  }
  const WAKE_STATUS_SCHEMA = 'nai-wake-status-ui-v1';
  const WAKE_RECORD_STATES = new Set(['recorded', 'unknown', 'unrecorded', 'unavailable', 'empty', 'not_observed']);
  const WAKE_NEXT_STATES = new Set(['scheduled', 'unscheduled', 'paused', 'disabled', 'unavailable', 'unknown', 'not_observed']);
  const WAKE_EVENT_STATES = new Set(['queued', 'started', 'settled', 'interrupted', 'cancelled']);
  const WAKE_ERRORS = new Set(['authorization_required', 'request_failed', 'invalid_response']);
  const boundedWakeToken = (value, allowed) => typeof value === 'string' && allowed.has(value) ? value : 'unknown';
  const boundedWakeId = value => {
    const candidate = typeof value === 'string' ? value : Number.isSafeInteger(value) ? String(value) : '';
    return candidate.length <= 128 && /^[A-Za-z0-9._:-]+$/.test(candidate) ? candidate : null;
  };
  function freezeSnapshot(value) {
    if (value && typeof value === 'object' && !Object.isFrozen(value)) {
      Object.values(value).forEach(freezeSnapshot);
      Object.freeze(value);
    }
    return value;
  }
  function projectWakeStatus(status, readState = 'current', error = null, readAt = new Date().toISOString()) {
    const ok = readState === 'current' && isObject(status) && status.schema === 'nai-persona-status-v1'
      && isObject(status.persona);
    const wake = ok && isObject(status.persona.last_actual_wake) ? status.persona.last_actual_wake : null;
    const next = ok && isObject(status.persona.next_wake) ? status.persona.next_wake : null;
    const occurredAt = validTime(wake?.occurred_at) ? wake.occurred_at : null;
    const nextSlotAt = validTime(next?.next_slot_at) ? next.next_slot_at : null;
    const nextTickAt = validTime(next?.next_tick_at) ? next.next_tick_at : null;
    return freezeSnapshot({
      schema: WAKE_STATUS_SCHEMA,
      read_state: readState === 'loading' ? 'loading' : ok ? 'current' : 'unavailable',
      error: readState === 'loading' ? null : ok ? null : (WAKE_ERRORS.has(error) ? error : 'invalid_response'),
      observed_at: ok && validTime(status.observed_at) ? status.observed_at : null,
      read_at: validTime(readAt) ? readAt : null,
      source: 'persona-status',
      last_actual_wake: {
        state: boundedWakeToken(wake?.state, WAKE_RECORD_STATES),
        dice_id: boundedWakeId(wake?.dice_id),
        occurred_at: occurredAt,
        point: Number.isInteger(wake?.point) && wake.point >= 1 && wake.point <= 20 ? wake.point : null,
        event_state: boundedWakeToken(wake?.event_state, WAKE_EVENT_STATES),
        ...(boundedWakeId(wake?.event_id) ? {event_id: boundedWakeId(wake.event_id)} : {}),
      },
      next_wake: {
        state: boundedWakeToken(next?.state, WAKE_NEXT_STATES),
        next_slot_at: nextSlotAt,
      },
      next_tick_at: nextTickAt,
    });
  }
  let wakeStatusSnapshot = projectWakeStatus(null, 'loading');
  function publishWakeStatus(snapshot) {
    wakeStatusSnapshot = snapshot;
    if (typeof root.dispatchEvent === 'function' && typeof root.CustomEvent === 'function') {
      root.dispatchEvent(new root.CustomEvent('nai:wake-status', {detail: snapshot}));
    }
  }
  function wakeStatusFailure(result) {
    if (result?.status !== 'rejected') return 'invalid_response';
    const status = result.reason?.status;
    return status === 401 || status === 403 ? 'authorization_required' : 'request_failed';
  }
  let loading = false;
  async function init() {
    if (loading) return;
    if (typeof root.companionRequest !== 'function' || typeof document === 'undefined') return;
    loading = true;
    if (wakeStatusSnapshot.read_state !== 'current') publishWakeStatus(projectWakeStatus(null, 'loading'));
    const paths = ['/api/persona-status', '/api/learning-home', '/api/admin-plugins', '/api/acquired-self'];
    try {
      const results = await Promise.allSettled(paths.map(request));
      const unpack = index => results[index].status === 'fulfilled' ? results[index].value : null;
      const statusResult = results[0];
      const statusValue = statusResult.status === 'fulfilled' ? statusResult.value : null;
      const statusSchemaOk = isObject(statusValue) && statusValue.schema === 'nai-persona-status-v1' && isObject(statusValue.persona);
      publishWakeStatus(statusSchemaOk
        ? projectWakeStatus(statusValue, 'current')
        : projectWakeStatus(null, 'unavailable', wakeStatusFailure(statusResult)));
      const model = projectHomeData(unpack(0), unpack(1), unpack(2), unpack(3));
      if (results[0].status === 'rejected') model.errors.status = '个人状态暂不可读';
      if (results[1].status === 'rejected') model.errors.learning = '学习与关注记录暂不可读';
      if (results[2].status === 'rejected') model.errors.plugins = '插件状态暂不可读';
      if (results[3].status === 'rejected') model.errors.acquiredSelf = '自我变化记录暂不可读';
      render(model);
    } finally { loading = false; }
  }

  function bindGrowthTab() {
    const entries = [
      [document.getElementById('historyTab'), document.getElementById('activityTimeline')],
      [document.getElementById('learningTab'), document.getElementById('learningTimeline')],
      [document.getElementById('selfStateTab'), document.getElementById('selfStateTimeline')],
    ].filter(([button, panel]) => button && panel);
    if (entries.length !== 3) return;
    const select = (index, focus = false) => entries.forEach(([button, panel], current) => {
      const active = current === index;
      button.classList.toggle('on', active);
      button.setAttribute('aria-selected', String(active));
      button.tabIndex = active ? 0 : -1;
      panel.hidden = !active;
      if (active && focus) button.focus();
    });
    entries.forEach(([button], index) => {
      button.addEventListener('click', () => select(index));
      button.addEventListener('keydown', event => {
        let next = null;
        if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (index + 1) % entries.length;
        if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (index + entries.length - 1) % entries.length;
        if (event.key === 'Home') next = 0;
        if (event.key === 'End') next = entries.length - 1;
        if (next !== null) { event.preventDefault(); select(next, true); }
      });
    });
  }

  root.NAIWakeStatus = Object.freeze({getSnapshot: () => wakeStatusSnapshot});
  root.NAIHomeData = {projectHomeData, render, renderAcquiredSelf, formatTime, init, projectWakeStatus};
  if (typeof document !== 'undefined') {
    bindGrowthTab();
    init();
    let timer = null;
    const startRefresh = () => {
      if (timer !== null || document.hidden) return;
      timer = root.setInterval(() => { if (!document.hidden) init(); }, 30000);
    };
    const stopRefresh = () => { if (timer !== null) { root.clearInterval(timer); timer = null; } };
    document.addEventListener('visibilitychange', () => document.hidden ? stopRefresh() : startRefresh());
    startRefresh();
  }
})(typeof window !== 'undefined' ? window : globalThis);
