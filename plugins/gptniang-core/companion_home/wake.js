(() => {
  'use strict';
  const dialog = document.getElementById('wakeHistoryDialog');
  const openButton = document.getElementById('openWakeDetails');
  const latest = document.getElementById('wakeLatest');
  if (!dialog || !openButton || typeof window.companionRequest !== 'function') return;

  dialog.innerHTML = `
    <div class="wake-dialog-frame">
      <header class="wake-dialog-head">
        <div><p class="wake-eyebrow">奈的日常节奏</p><h2 id="wakeDialogTitle">规则与唤醒记录</h2></div>
        <div class="wake-dialog-actions"><button type="button" id="wakeRefresh">刷新</button><button type="button" id="wakeClose">关闭</button></div>
      </header>
      <div class="wake-dialog-scroll" id="wakeDialogScroll">
        <p class="wake-load-state" id="wakeHistoryState" role="status" aria-live="polite">正在读取上海今日记录…</p>
        <div class="wake-date-tools"><label for="wakeDayPicker">查看日期</label><input id="wakeDayPicker" type="date"><button type="button" id="wakeToday">回今天</button></div>
        <section class="wake-rule-section" aria-labelledby="wakeRulesHeading">
          <h3 id="wakeRulesHeading">当日规则</h3>
          <div id="wakeRuleSummary" class="wake-rule-summary">规则尚未读取</div>
          <div id="wakeRuleDetails" class="wake-rule-details"></div>
          <p id="wakeScheduleSummary" class="wake-schedule-summary"></p>
        </section>
        <section class="wake-roll-section" aria-labelledby="wakeRollsHeading">
          <div class="wake-roll-title"><h3 id="wakeRollsHeading">每次投点</h3><span id="wakeDayLabel"></span></div>
          <ol id="wakeRolls" class="wake-rolls"><li class="wake-empty">正在读取投点记录…</li></ol>
        </section>
      </div>
      <footer class="wake-dialog-foot">没醒来与没对 QQ 说话是两回事。没有记录的部分不会补猜。</footer>
    </div>`;

  const $ = selector => dialog.querySelector(selector);
  const labels = {
    critical_low: '大失败：1 点触发醒来', critical_high: '大成功：20 点触发醒来',
    ordinary_wake: '普通成功：命中当日普通醒点', ordinary_pass: '未命中醒点，这次没有醒来',
    not_created: '没有建立醒后流程', queued: '已排队等待处理', settled: '处理已结束', running: '醒后仍在处理', unknown: '处理情况待确认',
    not_applicable: '没有适用的醒后决定', recorded: '已有醒后决定', unrecorded: '醒后决定尚未记录', unavailable: '醒后决定暂时读不到',
    reply: '选择回复', silent: '选择不对 QQ 说话', task: '选择做一件事', continue_learning: '选择继续学习', stop_learning: '选择先停下学习',
    sent: '已发送', delivered: '已送达', not_sent: '没有发送', not_started: '没有开始发送', unknown_receipt: '发送情况待确认',
    completed: '已完成', failed: '失败', interrupted: '中断', pending: '待处理', processing: '正在处理', partial: '记录不完整',
    ready: '规则已准备好', awaiting_day: '今日规则尚未生成', awaiting_worker: '等待今日记录生成',
    generation_interrupted: '生成中断', model_execution_failed: '执行未完成', internal_error: '处理未完成', reply_too_long: '结果没有通过长度检查',
    learned: '形成了新的理解', no_learning: '没有形成新理解', review: '复习，没有新增理解', no_relevant_link: '没有找到相关材料',
    reader_failed: '材料没有读完', source_unreadable: '材料暂时读不到',
  };
  const show = value => typeof value === 'string' || typeof value === 'number' ? String(value) : '';
  const hasValue = value => value !== null && value !== undefined && value !== '';
  function shanghaiDay(date = new Date()) {
    const parts = new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(date);
    const fields = Object.fromEntries(parts.filter(part => part.type !== 'literal').map(part => [part.type, part.value]));
    return `${fields.year}-${fields.month}-${fields.day}`;
  }
  function shortTime(value) {
    if (!value || Number.isNaN(Date.parse(value))) return '时间未核实';
    return new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value));
  }
  function formatDateTime(value) {
    if (!value || Number.isNaN(Date.parse(value))) return '时间未核实';
    return new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value));
  }
  function formatProbability(value) {
    return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
      ? new Intl.NumberFormat('zh-CN', {style:'percent',maximumFractionDigits:1}).format(value)
      : '';
  }
  function textNode(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    node.textContent = value;
    return node;
  }
  function label(value, fallback = '状态待核实') { return labels[value] || (value ? '记录有结果，具体含义待核对' : fallback); }
  function addField(parent, name, value, className = '') {
    if (!hasValue(value)) return;
    const row = document.createElement('p'); row.className = `wake-field ${className}`.trim();
    const term = document.createElement('strong'); term.textContent = `${name}：`;
    const detail = document.createElement('span'); detail.textContent = show(value);
    row.append(term, detail); parent.append(row);
  }
  function renderRules(data) {
    const host = $('#wakeRuleDetails'); host.replaceChildren();
    const rules = data.rules || {};
    const rawState = rules.status || rules.state;
    const ready = ['ready', 'recorded', 'complete', 'fallback'].includes(rawState) ||
      ['recorded', 'complete', 'fallback'].includes(rules.state) || (data.status === 'recorded' && !rawState);
    const ordinaryPoints = Array.isArray(rules.points) ? rules.points.filter(point => Number.isInteger(point) && point >= 2 && point <= 19) : [];
    const probability = rules.probability && typeof rules.probability === 'object' ? rules.probability : null;
    if (ready) {
      $('#wakeRuleSummary').textContent = '投点范围为 1 至 20；三类醒点分别记录。';
      addField(host, '当前规则版本', `规则 v${show(rules.version) || '未记录'}`);
      addField(host, '大失败点', '1 点');
      addField(host, '大成功点', '20 点');
      addField(host, '普通成功点', ordinaryPoints.length ? `${ordinaryPoints.join('、')} 点` : '无');
      if (Number.isInteger(Number(rules.version)) && Number(rules.version) >= 2) {
        addField(host, '普通成功点的选择', '正常情况下，模型按心情选择 1 至 5 个普通成功点。');
      }
      const history = Array.isArray(rules.history) ? rules.history.filter(entry => entry && typeof entry === 'object') : [];
      const currentHistory = history.find(entry => Number(entry.version) === Number(rules.version));
      addField(host, '当前规则生效时间', currentHistory && hasValue(currentHistory.effective_from) ? formatDateTime(currentHistory.effective_from) : '起点不详');
      if (probability && Number.isFinite(probability.numerator) && Number.isFinite(probability.denominator)) {
        addField(host, '任一醒点触发比例', `${probability.numerator} / ${probability.denominator}`);
        if (Array.isArray(probability.wake_points)) addField(host, '有效醒点', probability.wake_points.filter(Number.isInteger).join('、'));
      }
      const ordinaryProbability = formatProbability(rules.ordinary_probability);
      const failureProbability = formatProbability(rules.critical_failure_probability);
      const successProbability = formatProbability(rules.critical_success_probability);
      if (ordinaryProbability) addField(host, '普通成功概率', ordinaryProbability);
      if (failureProbability) addField(host, '大失败概率', failureProbability);
      if (successProbability) addField(host, '大成功概率', successProbability);
      for (const entry of history) {
        if (Number(entry.version) === Number(rules.version)) continue;
        const points = Array.isArray(entry.points) ? entry.points.filter(point => Number.isInteger(point) && point >= 2 && point <= 19) : [];
        const start = hasValue(entry.effective_from) ? formatDateTime(entry.effective_from) : '起点不详';
        const end = hasValue(entry.effective_until) ? formatDateTime(entry.effective_until) : '结束时间未记录';
        addField(host, `旧规则 v${show(entry.version) || '?'}`, `普通成功点：${points.length ? points.join('、') : '无'}；${start} 至 ${end}`);
      }
      if (rules.fallback === true) addField(host, '规则说明', '这天使用了回退规则。');
      else if (rules.fallback === false) addField(host, '规则说明', '按这天已保存的规则计算。');
      if (hasValue(rules.initial_mood)) addField(host, '开始时的心情记录', show(rules.initial_mood));
      if (hasValue(rules.reason)) addField(host, '当时给出的理由', show(rules.reason));
      if (rules.mood_effects && typeof rules.mood_effects === 'object') {
        const effects = rules.mood_effects;
        if (hasValue(effects['1']) || hasValue(effects['20'])) {
          addField(host, '点数对心情的影响', `1 点：${show(effects['1']) || '未记录'}；20 点：${show(effects['20']) || '未记录'}；其他点：${show(effects.other) || '未记录'}`);
        }
      }
    } else {
      const status = ['unavailable'].includes(rawState) || data.status === 'unavailable' ? '今天的规则暂时读不到。'
        : ['awaiting_day', 'awaiting_worker', 'unrecorded'].includes(rawState) || data.status === 'unrecorded' ? '今天还没有已核实的规则。'
        : data.status === 'partial' ? '今天的规则记录不完整。'
        : '今天的规则尚未核实。';
      $('#wakeRuleSummary').textContent = status;
      if (hasValue(rules.initial_mood)) addField(host, '开始时的心情记录', show(rules.initial_mood));
      if (hasValue(rules.reason)) addField(host, '当时给出的理由', show(rules.reason));
    }
    const schedule = data.schedule || {};
    const interval = Number.isFinite(schedule.interval_minutes) ? `大约每 ${schedule.interval_minutes} 分钟有一次自然时段` : '';
    const triesPerSlot = Number.isFinite(schedule.rolls_per_slot) ? schedule.rolls_per_slot : schedule.tries_per_slot;
    const tries = Number.isFinite(triesPerSlot) ? `每个时段最多投 ${triesPerSlot} 次` : '';
    const scheduleParts = [interval, tries].filter(Boolean);
    $('#wakeScheduleSummary').textContent = scheduleParts.length
      ? `${scheduleParts.join('；')}。有时段不代表一定投点或醒来。`
      : '目前读不到时段安排；不会补算没有记录的投点。';
  }
  function eventState(roll) {
    const trigger = roll.trigger && typeof roll.trigger === 'object' ? roll.trigger : null;
    if (!trigger) return '';
    if (trigger.state === 'queued') return labels.queued;
    if (trigger.state === 'running') return labels.running;
    if (trigger.state === 'unknown') return labels.unknown;
    if (trigger.state === 'not_created') return roll.woke === false ? '' : '没有找到对应的醒后流程';
    if (trigger.state === 'settled') {
      if (trigger.execution_state === 'failed' || trigger.execution_state === 'generation_interrupted' || trigger.execution_state === 'model_execution_failed') return '醒后处理没有完成';
      if (trigger.execution_state === 'completed') return '醒后处理已结束';
      if (trigger.execution_state === 'dice_not_selected') return '已醒，但没有选中后续动作';
      if (trigger.execution_state) return '后续处理状态未核实';
      return '醒后处理已结束';
    }
    if (trigger.state === 'failed') return '醒后处理失败，结果待确认';
    return '';
  }
  function actionKindText(kind) {
    const kinds = {public_read:'阅读材料',link_discovery:'寻找相关材料',trial_reconcile:'复核试用',
      question_clue_review:'核对你留下的线索',question_revisit:'想起原来的问题'};
    return kinds[kind] || '';
  }
  function actionChoiceText(decision) { return decision?.choice ? label(decision.choice) : ''; }
  function agendaStatusText(status) {
    const values = {read:'读完材料',no_learning:'没有形成新理解',failed:'处理失败',source_unreadable:'材料暂时读不到',
      retryable:'还可接着处理',learned:'形成了新理解',no_work:'当次没有可继续的事项',queued:'等待处理',running:'正在处理',
      completed:'已完成',stale:'暂时没有新进展'};
    return values[status] || '进度待核实';
  }
  function agendaReasonText(reason) {
    const values = {model_execution_failed:'本次处理未完成',source_changed:'材料来源有变化',link_discovery:'正在找相关材料',
      no_relevant_link:'没有找到相关材料',clue_reviewed:'已看过你留下的线索',source_unreadable:'材料暂时读不到',
      source_changed_before_finish:'完成前材料来源发生变化',stale:'记录已过期',result_unverified:'结果尚未核实',
      cross_scope_result_unavailable:'没有可用的同范围结果',no_ready_verified_item:'没有找到可继续的已核实事项'};
    return values[reason] || '';
  }
  function renderDecision(parent, action) {
    const actions = Array.isArray(action?.actions) ? action.actions : [];
    const decisions = actions.filter(entry => entry && entry.decision).map(entry => entry.decision);
    const roleSilent = action?.run_status === 'silent' && action?.delivery_status === 'not_sent';
    if (decisions.length) {
      for (const decision of decisions) {
        const choice = actionChoiceText(decision);
        if (choice && !(roleSilent && decision.choice === 'silent')) addField(parent, '她的选择', choice);
        if (hasValue(decision.attention)) addField(parent, '她当时留意', decision.attention);
        if (hasValue(decision.stance)) addField(parent, '她当时的判断', decision.stance);
      }
    } else if (action?.state === 'unrecorded' && !roleSilent) addField(parent, '醒后选择', '没有找到与这次投点对应的决定记录。');
    else if (action?.state === 'unavailable') addField(parent, '醒后选择', '决定记录暂时读不到。');
    else if (action?.state === 'unknown') addField(parent, '醒后选择', '决定是否记录还未核实。');
    else if (action?.state === 'failed') addField(parent, '醒后选择', '对应的决定处理失败，内容待查。');
    if (roleSilent) addField(parent, 'QQ 对话', '这一回奈没有对 QQ 说话。');
  }
  function renderInternal(parent, record) {
    if (!record || record.state === 'not_applicable') return;
    if (record.state === 'recorded') {
      const kind = actionKindText(record.action_kind);
      const labelText = show(record.label);
      if (kind || labelText) addField(parent, '奈的内务', [kind, labelText].filter(Boolean).join(' · '));
      return;
    }
    if (record.state === 'unrecorded') addField(parent, '奈的内务', '没有找到与这次投点对应的内务结果。');
    else if (record.state === 'unavailable') addField(parent, '奈的内务', '内务结果暂时读不到。');
    else if (record.state === 'unknown') addField(parent, '奈的内务', '内务结果尚未核实。');
  }
  function renderAgenda(parent, agenda) {
    if (!agenda || agenda.state === 'not_applicable') return;
    const items = Array.isArray(agenda.items) ? agenda.items : [];
    if (items.length) {
      for (const item of items) {
        const kind = actionKindText(item.action_kind);
        const status = agendaStatusText(item.status);
        const resultText = item.result_verified === true ? `${kind || '待办'} · ${status}`
          : `${kind || '待办'} · 结果待核实`;
        addField(parent, '奈自己安排的事', resultText);
        const source = item.source && typeof item.source === 'object' ? item.source : null;
        if (source?.label) addField(parent, '材料来源', source.label);
        if (item.reason_recorded && item.reason) {
          const reason = agendaReasonText(item.reason);
          if (reason) addField(parent, '进度', reason);
        }
      }
    } else if (agenda.state === 'unrecorded') addField(parent, '奈自己安排的事', '没有找到与这次投点对应的待办结果。');
    else if (agenda.state === 'unavailable' || agenda.state === 'unverified') addField(parent, '奈自己安排的事', '对应的待办结果暂未核实。');
  }
  function renderRoll(roll) {
    const item = document.createElement('li'); item.className = 'wake-roll';
    const head = document.createElement('div'); head.className = 'wake-roll-head';
    const point = Number.isInteger(roll.point) ? `${roll.point} 点` : '点数未记录';
    const awake = roll.woke === true ? '醒来' : roll.woke === false ? '没醒' : '醒来情况未记录';
    head.append(textNode('strong', 'wake-roll-point', `${point} · ${awake}`));
    head.append(textNode('time', 'wake-roll-time', formatDateTime(roll.created_at || roll.slot_start)));
    if (Number.isInteger(roll.rules_version) && roll.rules_version >= 1) head.append(textNode('span', 'wake-roll-version', `规则 v${roll.rules_version}`));
    item.append(head);
    let outcomeText = label(roll.outcome, roll.woke === false ? '这次没有醒来' : '投点结果待核实');
    if (roll.point === 1) outcomeText = '大失败：1 点触发醒来';
    else if (roll.point === 20) outcomeText = '大成功：20 点触发醒来';
    else if (Number.isInteger(roll.point) && roll.point >= 2 && roll.point <= 19 && roll.outcome === 'ordinary_wake') outcomeText = '普通成功：命中当日普通醒点';
    item.append(textNode('p', 'wake-roll-outcome', outcomeText));
    const processed = eventState(roll); if (processed) addField(item, '醒后情况', processed);
    const trigger = roll.trigger && typeof roll.trigger === 'object' ? roll.trigger : null;
    const action = roll.action && typeof roll.action === 'object' ? roll.action : null;
    renderDecision(item, action);
    renderInternal(item, roll.internal_result);
    renderAgenda(item, roll.agenda);

    const send = trigger?.send_state;
    const verifiedSilentChoice = Array.isArray(action?.actions) && action.actions.some(entry => entry?.decision?.choice === 'silent');
    const roleSilent = action?.run_status === 'silent' && action?.delivery_status === 'not_sent';
    if (verifiedSilentChoice && !roleSilent) {
      if (send === 'not_sent') addField(item, 'QQ消息', '她选择不对 QQ 说话；这次没有发出 QQ 消息。');
      else if (send === 'not_started') addField(item, 'QQ消息', '她选择不对 QQ 说话；这次没有进入 QQ 发送流程。');
      else if (send) addField(item, 'QQ消息', `她选择不对 QQ 说话；发送情况：${label(send)}。其他行动按上面的来源与结果单独显示。`);
      else addField(item, 'QQ消息', '她选择不对 QQ 说话；这不代表她没有做其他事。');
    } else if (roleSilent) {
      // The owner run already proves there was no QQ speech. FIFO send state is a separate phase.
    } else if (send === 'not_sent') addField(item, 'QQ消息', '这次没有发出 QQ 消息。');
    else if (send === 'not_started') addField(item, 'QQ消息', '这次没有进入 QQ 发送流程。');
    else if (send === 'sent' || send === 'delivered') addField(item, 'QQ消息', label(send));
    else if (send === 'unknown' || send === 'unknown_receipt') addField(item, 'QQ消息', '发送情况还不清楚。');
    else if (send === 'failed' || send === 'send_failed') addField(item, 'QQ消息', '发送失败。');
    return item;
  }
  function renderLatest(data) {
    if (!latest || data.day !== shanghaiDay()) return;
    const rolls = Array.isArray(data.rolls) ? [...data.rolls] : [];
    rolls.sort((a,b) => Date.parse(b?.created_at || b?.slot_start || '') - Date.parse(a?.created_at || a?.slot_start || ''));
    const last = rolls[0];
    latest.textContent = last
      ? `${Number.isInteger(last.point) ? `${last.point} 点` : '点数未记录'} · ${last.woke === true ? '醒来' : last.woke === false ? '没醒' : '结果待核实'} · ${label(last.outcome, '')} · ${shortTime(last.created_at || last.slot_start)}`
      : data.status === 'unavailable' ? '今天的记录暂时读不到' : data.status === 'partial' ? '今天记录不完整' : '今天尚无已保存投点';
  }
  function render(data) {
    const day = data.day || shanghaiDay();
    const picker = $('#wakeDayPicker');
    if (picker && picker.value !== day) picker.value = day;
    $('#wakeDayLabel').textContent = `上海时间 ${day}`;
    const isToday = day === shanghaiDay();
    $('#wakeDialogTitle').textContent = `${isToday ? '今日' : day}规则与唤醒记录`;
    $('#wakeRulesHeading').textContent = `${isToday ? '今日' : day}规则`;
    $('#wakeHistoryState').textContent = data.status === 'unavailable' ? `${isToday ? '今天' : day}的唤醒记录暂时读不到。`
      : data.status === 'unrecorded' ? `${isToday ? '今天' : day}还没有已核实的投点记录。`
      : data.status === 'partial' ? `${isToday ? '今天' : day}的记录不完整；缺少的结果没有补猜。`
      : '只列出与当次投点能对上的实际记录。';
    renderRules(data);
    const host = $('#wakeRolls'); host.replaceChildren();
    const rolls = Array.isArray(data.rolls) ? [...data.rolls] : [];
    rolls.sort((a,b) => Date.parse(b?.created_at || b?.slot_start || '') - Date.parse(a?.created_at || a?.slot_start || ''));
    if (!rolls.length) host.append(textNode('li','wake-empty',data.status === 'unavailable'
      ? '暂时无法读取投点列表。' : data.status === 'partial'
        ? '当天记录不完整，不能判断是否还有其他投点。'
        : `${day === shanghaiDay() ? '今天' : day}没有已保存的投点；这不表示她没有做其他事。`));
    else rolls.forEach(roll => host.append(renderRoll(roll)));
    renderLatest(data);
  }
  const picker = $('#wakeDayPicker');
  function syncToday() {
    const today = shanghaiDay();
    picker.max = today;
    return today;
  }
  picker.value = syncToday();
  const cache = new Map();
  const requestSequences = new Map();
  async function refresh(day = picker.value || syncToday()) {
    const today = syncToday();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || day > today || Number.isNaN(Date.parse(`${day}T00:00:00+08:00`))) return;
    const sequence = (requestSequences.get(day) || 0) + 1;
    requestSequences.set(day, sequence);
    const isLatestRequest = () => requestSequences.get(day) === sequence;
    const cached = cache.has(day);
    void (async () => {
      if (dialog.open && picker.value === day) {
        $('#wakeHistoryState').textContent = cached ? `正在更新 ${day}；已显示内容仍可继续查看。` : `正在读取 ${day} 的记录…`;
      }
      try {
        const data = await window.companionRequest(`/api/wake-history?day=${encodeURIComponent(day)}`);
        if (!data || data.schema !== 'nai-wake-history-v1' || !['recorded','unrecorded','partial','unavailable'].includes(data.status)
          || data.day !== day || !Array.isArray(data.rolls) || !data.rules || typeof data.rules !== 'object') throw new Error('响应结构无法核实');
        if (!isLatestRequest()) return;
        cache.set(day, data);
        if (picker.value === day && (dialog.open || day === today)) {
          const scroll = $('#wakeDialogScroll').scrollTop;
          render(data);
          $('#wakeDialogScroll').scrollTop = scroll;
        }
        else renderLatest(data);
      } catch (error) {
        if (error?.status === 403 || !isLatestRequest()) return;
        if (latest && day === shanghaiDay()) latest.textContent = '今天的记录暂时读不到';
        if (picker.value !== day) return;
        $('#wakeHistoryState').textContent = `${day} 的唤醒记录暂时读不到；没有把读取失败当作空记录。`;
        if (!cached) {
          $('#wakeRolls').replaceChildren(textNode('li','wake-empty','暂时无法读取投点及醒后结果。'));
          $('#wakeRuleSummary').textContent = '这一天的规则暂时读不到。';
          $('#wakeRuleDetails').textContent = '没有从读取失败中推断规则。';
          $('#wakeScheduleSummary').textContent = '时段安排暂不可读。';
        }
      }
    })();
  }
  $('#wakeClose').addEventListener('click', () => dialog.close());
  $('#wakeRefresh').addEventListener('click', () => { void refresh(); });
  picker.addEventListener('change', () => {
    const cached = cache.get(picker.value);
    if (cached) render(cached);
    else {
      $('#wakeHistoryState').textContent = `正在读取 ${picker.value} 的记录…`;
      $('#wakeRolls').replaceChildren(textNode('li','wake-empty','正在读取投点记录…'));
    }
    void refresh(picker.value);
  });
  $('#wakeToday').addEventListener('click', () => {
    const today = syncToday();
    picker.value = today;
    const cached = cache.get(today);
    if (cached) render(cached);
    void refresh(today);
  });
  openButton.addEventListener('click', () => {
    if (!dialog.open) dialog.showModal();
    const today = syncToday();
    if (!picker.value || picker.value > today) picker.value = today;
    const selectedDay = picker.value;
    const cached = cache.get(selectedDay);
    if (cached) render(cached);
    else {
      $('#wakeHistoryState').textContent = `正在读取 ${selectedDay} 的记录…`;
      $('#wakeRolls').replaceChildren(textNode('li','wake-empty','正在读取投点记录…'));
    }
    void refresh(selectedDay);
  });
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  function currentSlotKey() {
    const parts = new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).formatToParts(new Date());
    const fields = Object.fromEntries(parts.filter(part => part.type !== 'literal').map(part => [part.type, part.value]));
    return `${fields.year}-${fields.month}-${fields.day}/${fields.hour}-${Math.floor(Number(fields.minute)/10)}`;
  }
  let lastSlotKey = currentSlotKey();
  void refresh(shanghaiDay());
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      const today = syncToday();
      const slotKey = currentSlotKey();
      if (slotKey !== lastSlotKey) { lastSlotKey = slotKey; void refresh(today); }
    }
  });
  window.setInterval(() => {
    if (document.hidden) return;
    const today = syncToday();
    const slotKey = currentSlotKey();
    if (slotKey !== lastSlotKey) {
      lastSlotKey = slotKey;
      void refresh(today);
    }
  }, 30000);
})();

