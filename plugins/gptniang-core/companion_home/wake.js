(() => {
  'use strict';
  const dialog = document.getElementById('wakeHistoryDialog');
  const openButton = document.getElementById('openWakeDetails');
  const latest = document.getElementById('wakeLatest');
  if (!dialog || !openButton || typeof window.companionRequest !== 'function') return;

  dialog.innerHTML = `
    <div class="wake-dialog-frame">
      <header class="wake-dialog-head">
        <div><p class="wake-eyebrow">奈的日常节奏</p><h2 id="wakeDialogTitle">唤醒记录</h2></div>
        <div class="wake-dialog-actions"><button type="button" id="wakeRefresh">刷新</button><button type="button" id="wakeClose">关闭</button></div>
      </header>
      <div class="wake-date-tools"><button type="button" id="wakePrevious" aria-label="前一天">‹</button><label for="wakeDayPicker">查看日期</label><input id="wakeDayPicker" type="date"><button type="button" id="wakeNext" aria-label="后一天">›</button><button type="button" id="wakeToday">回今天</button></div>
      <div class="wake-tabs" role="tablist" aria-label="唤醒记录内容">
        <button type="button" id="wakeTabRecords" role="tab" aria-selected="true" aria-controls="wakePanelRecords" tabindex="0">唤醒记录</button>
        <button type="button" id="wakeTabAfter" role="tab" aria-selected="false" aria-controls="wakePanelAfter" tabindex="-1">醒来以后</button>
      </div>
      <div class="wake-dialog-scroll" id="wakeDialogScroll">
        <p class="wake-load-state" id="wakeHistoryState" role="status" aria-live="polite">正在读取上海今日记录…</p>
        <section id="wakePanelRecords" role="tabpanel" aria-labelledby="wakeTabRecords">
        <section class="wake-grid-section" aria-labelledby="wakeGridHeading">
          <div class="wake-roll-title"><h3 id="wakeGridHeading">一天的计划时槽</h3><span id="wakeDayLabel"></span></div>
          <p class="wake-grid-note">有数字表示保存了投点；空格表示没有已保存的投点，不代表没醒。未来时段会单独标出。</p>
          <div id="wakeSlotGrid" class="wake-slot-grid" role="list" aria-label="当天计划时槽"></div>
          <div class="wake-grid-legend" aria-label="投点结果图例"><span class="is-ordinary">普通命中</span><span class="is-pass">普通未命中</span><span class="is-critical-high">20 点大成功</span><span class="is-critical-low">1 点大失败</span><span class="is-empty">未记录</span><span class="is-future">未来</span></div>
        </section>
        <section class="wake-rule-section" aria-labelledby="wakeRulesHeading">
          <h3 id="wakeRulesHeading">当日规则</h3>
          <div id="wakeRuleSummary" class="wake-rule-summary">规则尚未读取</div>
          <details class="wake-rules-disclosure"><summary>展开当日规则与来源</summary><div id="wakeRuleDetails" class="wake-rule-details"></div></details>
          <p id="wakeScheduleSummary" class="wake-schedule-summary"></p>
        </section>
        <section class="wake-roll-section" aria-labelledby="wakeRollsHeading">
          <div class="wake-roll-title"><h3 id="wakeRollsHeading">每次投点</h3><span id="wakeDayLabel"></span></div>
          <ol id="wakeRolls" class="wake-rolls"><li class="wake-empty">正在读取投点记录…</li></ol>
        </section>
        </section>
        <section id="wakePanelAfter" role="tabpanel" aria-labelledby="wakeTabAfter" hidden>
          <p id="wakeAssociationState" class="wake-association-state" role="status" hidden></p>
          <p class="wake-behavior-intro">这里是否发消息与是否行动分开记录。静默不等于休息，处理结束也不等于学到了。</p>
          <ol id="wakeBehaviors" class="wake-behaviors"><li class="wake-empty">正在读取醒后记录…</li></ol>
        </section>
      </div>
      <footer class="wake-dialog-foot">计划时槽不是投点证明；没有对应记录时，不推断她是否醒来或做过什么。</footer>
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
  function dateOf(value) {
    if (typeof value !== 'string' || Number.isNaN(Date.parse(value))) return null;
    const parts = new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date(value));
    const fields = Object.fromEntries(parts.filter(part => part.type !== 'literal').map(part => [part.type, part.value]));
    return `${fields.year}-${fields.month}-${fields.day}`;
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
  function decisionRecords(action) {
    const embedded = Array.isArray(action?.actions) ? action.actions.filter(entry => entry && entry.decision).map(entry => entry.decision) : [];
    const standalone = Array.isArray(action?.decisions) ? action.decisions.filter(entry => entry && typeof entry === 'object') : [];
    const unique = new Map();
    for (const decision of [...standalone, ...embedded]) {
      const key = [decision.choice, decision.attention, decision.stance, decision.recorded_at].map(show).join('|');
      if (!unique.has(key)) unique.set(key, decision);
    }
    return [...unique.values()];
  }
  function renderDecision(parent, action, options = {}) {
    const decisions = decisionRecords(action);
    const roleSilent = action?.run_status === 'silent' && action?.delivery_status === 'not_sent';
    for (const decision of decisions) {
      const choice = actionChoiceText(decision);
      if (choice && !(options.hideSilent !== false && roleSilent && decision.choice === 'silent')) addField(parent, '她的选择', choice);
      if (hasValue(decision.attention)) addField(parent, '她当时留意', decision.attention);
      if (hasValue(decision.stance)) addField(parent, '她当时的判断', decision.stance);
    }
    if (roleSilent) addField(parent, 'QQ 对话', '这一回奈没有对 QQ 说话。');
  }
  let recordsScrollTop = 0;
  let afterScrollTop = 0;
  function activateTab(name) {
    const records = name === 'records';
    const scroll = $('#wakeDialogScroll');
    if (dialog.open && scroll) {
      if ($('#wakePanelAfter').hidden) recordsScrollTop = scroll.scrollTop;
      else afterScrollTop = scroll.scrollTop;
    }
    $('#wakeTabRecords').setAttribute('aria-selected', records ? 'true' : 'false');
    $('#wakeTabRecords').tabIndex = records ? 0 : -1;
    $('#wakeTabAfter').setAttribute('aria-selected', records ? 'false' : 'true');
    $('#wakeTabAfter').tabIndex = records ? -1 : 0;
    $('#wakePanelRecords').hidden = !records;
    $('#wakePanelAfter').hidden = records;
    $('#wakeDialogTitle').textContent = records ? '唤醒记录' : '醒来以后';
    if (scroll) scroll.scrollTop = records ? recordsScrollTop : afterScrollTop;
  }
  const behaviorNodes = new Map();
  const rollNodes = new Map();
  function jumpToBehavior(roll) {
    if (!roll?.dice_id || roll.woke !== true) return;
    selectedBehaviorByDay.set(picker.value || shanghaiDay(), roll.dice_id);
    const data = cache.get(picker.value || shanghaiDay());
    if (data) renderBehaviors(data.rolls, data.day);
    activateTab('after');
    const card = behaviorNodes.get(roll?.dice_id);
    if (card) {
      for (const node of [...rollNodes.values(), ...behaviorNodes.values()]) node.classList.remove('is-linked-target');
      card.classList.add('is-linked-target');
      card.scrollIntoView?.({block:'nearest'});
      card.focus?.();
    }
  }
  function jumpToRoll(roll) {
    activateTab('records');
    const card = rollNodes.get(roll?.dice_id);
    if (card) {
      for (const node of [...rollNodes.values(), ...behaviorNodes.values()]) node.classList.remove('is-linked-target');
      card.classList.add('is-linked-target');
      card.scrollIntoView?.({block:'nearest'});
      card.focus?.();
    }
  }
  function verifiedRollOutcome(roll) {
    const point = roll?.point;
    if (!Number.isInteger(point) || point < 1 || point > 20) return '点数或醒来结果待核实';
    if (point === 1) {
      if (roll.outcome === 'critical_low' && roll.woke === true) return '大失败：1 点触发醒来';
      if (roll.outcome === 'critical_low' && roll.woke !== false) return '1 点大失败记录，醒来状态待核实';
      return '1 点记录与判定或醒来状态不一致，结果待核实';
    }
    if (point === 20) {
      if (roll.outcome === 'critical_high' && roll.woke === true) return '大成功：20 点触发醒来';
      if (roll.outcome === 'critical_high' && roll.woke !== false) return '20 点大成功记录，醒来状态待核实';
      return '20 点记录与判定或醒来状态不一致，结果待核实';
    }
    if (roll.outcome === 'ordinary_wake' && roll.woke === true) return '普通成功：命中当日普通醒点';
    if (roll.outcome === 'ordinary_pass' && roll.woke === false) return '未命中醒点，这次没有醒来';
    if (roll.outcome === 'ordinary_wake' || roll.outcome === 'ordinary_pass') return `${point} 点记录与醒来状态不一致，结果待核实`;
    return `${point} 点结果待核实`;
  }
  function renderSlotGrid(data) {
    const host = $('#wakeSlotGrid'); host.replaceChildren();
    const grid = data.day_grid;
    if (!grid || !Array.isArray(grid.slots) || !Number.isInteger(grid.interval_minutes) || grid.interval_minutes < 1) {
      host.append(textNode('p', 'wake-grid-unavailable', '这个版本的记录没有提供可核实的计划时槽表；不会用投点时间反推其他时段。'));
      return;
    }
    const byDice = new Map((Array.isArray(data.rolls) ? data.rolls : []).map(roll => [roll.dice_id, roll]));
    const now = Date.now();
    const slots = grid.slots;
    let openGroup = 0;
    if (data.day === shanghaiDay()) {
      const hour = Number(new Intl.DateTimeFormat('en-US', {timeZone:'Asia/Shanghai',hour:'2-digit',hourCycle:'h23'}).format(new Date()));
      openGroup = Math.max(0, Math.min(Math.ceil(slots.length / 36) - 1, Math.floor(hour / 6)));
    } else {
      const latestSavedIndex = slots.reduce((latest, slot, index) => slot?.state === 'recorded' ? index : latest, -1);
      if (latestSavedIndex >= 0) openGroup = Math.floor(latestSavedIndex / 36);
    }
    const groups = [];
    for (let start = 0; start < slots.length; start += 36) {
      const end = Math.min(start + 36, slots.length);
      const details = document.createElement('details');
      details.className = 'wake-slot-group';
      details.open = Math.floor(start / 36) === openGroup;
      const first = shortTime(slots[start]?.at);
      const last = shortTime(slots[end - 1]?.at);
      const summary = textNode('summary', 'wake-slot-group-heading', `${first}–${last} · ${end - start} 个计划时槽`);
      const cells = document.createElement('div');
      cells.className = 'wake-slot-grid-cells';
      cells.setAttribute('role', 'list');
      cells.setAttribute('aria-label', `${first} 至 ${last} 的计划时槽`);
      details.append(summary, cells);
      host.append(details);
      groups.push(cells);
    }
    for (let slotIndex = 0; slotIndex < slots.length; slotIndex += 1) {
      const slot = slots[slotIndex];
      const ids = Array.isArray(slot?.dice_ids) ? slot.dice_ids : [];
      const slotRolls = ids.map(id => byDice.get(id)).filter(Boolean);
      const state = ['recorded','conflict','future','missing','unavailable'].includes(slot?.state) ? slot.state : 'unavailable';
      const roll = state === 'recorded' && ids.length === 1 ? slotRolls[0] : null;
      const linkedRoll = state === 'recorded' && ids.length === 1 && slotRolls.length === 1 && slotRolls[0].woke === true ? slotRolls[0] : null;
      let kind = state;
      let compact = state === 'future' ? '·' : state === 'missing' ? '—' : state === 'unavailable' ? '?' : state === 'conflict' ? `!${slotRolls.length || ids.length}` : '?';
      let meaning = state === 'future' ? '未来时段，尚无已保存投点'
        : state === 'missing' ? '未记录：没有已保存投点，不代表没有醒来'
          : state === 'unavailable' ? '时段结果暂时读不到'
            : state === 'conflict' ? `${slotRolls.length || ids.length} 条投点对应到同一时段，无法确定单条归属`
              : '投点关联待核实';
      if (roll && state === 'recorded') {
        const point = Number.isInteger(roll.point) ? String(roll.point) : '?';
        const outcomeText = verifiedRollOutcome(roll);
        if (outcomeText.startsWith('大失败：')) { kind = 'critical-low'; compact = '1!'; meaning = outcomeText; }
        else if (outcomeText.startsWith('大成功：')) { kind = 'critical-high'; compact = '20★'; meaning = outcomeText; }
        else if (outcomeText.startsWith('普通成功：')) { kind = 'ordinary'; compact = `✓${point}`; meaning = `${point} 点命中普通醒点`; }
        else if (outcomeText.startsWith('未命中醒点')) { kind = 'pass'; compact = `×${point}`; meaning = `${point} 点未命中普通醒点`; }
        else { kind = 'unknown'; compact = `?${point}`; meaning = outcomeText; }
      }
      const at = slot?.at;
      const time = shortTime(at);
      const isFuture = state === 'future' || (state === 'missing' && Number.isFinite(Date.parse(at)) && Date.parse(at) > now);
      if (isFuture && !roll) { kind = 'future'; compact = '·'; meaning = '未来时段，尚无已保存投点'; }
      const labelText = `${time}，${meaning}${roll ? '，已保存投点' : ''}。`;
      const cell = linkedRoll ? document.createElement('button') : document.createElement('div');
      cell.className = `wake-slot is-${kind}`;
      if (linkedRoll) {
        cell.type = 'button'; cell.setAttribute('aria-label', `${labelText}打开对应醒后记录`);
        cell.addEventListener('click', () => jumpToBehavior(linkedRoll));
      } else cell.setAttribute('aria-label', labelText);
      cell.setAttribute('role', 'listitem');
      const value = textNode('span', 'wake-slot-value', compact);
      if (kind === 'critical-low') value.append(textNode('small', 'wake-slot-short-label', '大失败'));
      else if (kind === 'critical-high') value.append(textNode('small', 'wake-slot-short-label', '大成功'));
      cell.append(textNode('time', 'wake-slot-time', time), value);
      groups[Math.floor(slotIndex / 36)]?.append(cell);
    }
    const summary = document.createElement('p'); summary.className = 'wake-grid-summary';
    const expected = grid.expectation || {};
    const savedExpectation = expected.saved_rolls_expected_hits;
    const currentExpectation = expected.current_rule_full_day_expected_hits;
    summary.textContent = `计划 ${show(grid.planned_opportunities)} 个时段；已保存投点 ${show(grid.saved_rolls)} 次，其中命中 ${show(grid.wake_hits)} 次。` +
      `已投记录按各自规则版本计算的期望命中：${typeof savedExpectation === 'number' ? savedExpectation : '不可计算（规则缺失或未知）'}。` +
      `当前规则全天理论值：${typeof currentExpectation === 'number' ? currentExpectation : '不可计算'}；${show(expected.full_day_condition) || '不代表当天实际情况。'}`;
    host.append(summary);
    if (grid.unmatched_rolls) host.append(textNode('p', 'wake-grid-summary wake-roll-uncertain', `另有 ${grid.unmatched_rolls} 条投点无法对应到时段；没有强行归格。`));
  }
  const activityKindLabels = {
    continue_question: '继续关注问题', curiosity: '延续好奇', explore: '去看看', draw: '画点东西', rest: '休息', wait: '等待',
  };
  function activityKindText(kind) { return activityKindLabels[kind] || ''; }
  function activityVerb(kind) {
    return ({continue_question:'跟进问题',curiosity:'探究',explore:'去看',draw:'画',rest:'休息',wait:'等待'})[kind] || '处理';
  }
  function activityFocusAfterVerb(value) {
    const focus = clipActivityText(value, 100).replace(/^想要?\s*/, '');
    return focus;
  }
  function clipActivityText(value, limit = 120) {
    if (typeof value !== 'string') return '';
    const chars = Array.from(value);
    return chars.length > limit ? `${chars.slice(0, limit).join('')}…` : value;
  }
  function hasTerminalPunctuation(value) { return /[。．.!！？?]$/u.test(value); }
  function inlineActivityText(value, limit) {
    return clipActivityText(value, limit).trim().replace(/[。．.!！？?]+$/u, '');
  }
  function sentenceWithText(prefix, value, limit = 100) {
    const text = clipActivityText(value, limit).trim();
    if (!text) return `${prefix}。`;
    return `${prefix}${text}${hasTerminalPunctuation(text) ? '' : '。'}`;
  }
  function taskStatusText(status) {
    const values = {
      queued: '任务已排队，尚未执行', pending: '任务等待结果', claimed: '任务已领取，执行尚未确认',
      running: '任务执行中', ready: '任务已返回结果', failed: '任务执行失败', cancelled: '任务已取消',
      unknown: '任务状态不明',
    };
    return values[status] || (status ? '任务状态待核实' : '任务状态未记录');
  }
  function receiptStateText(state) {
    const values = {
      SUCCEEDED: 'QQ发送已受理', REJECTED: 'QQ发送被拒绝', SILENT: 'QQ对话静默结束，未发送',
      FAILED: 'QQ发送失败', UNKNOWN: 'QQ发送状态未知', NOT_ATTEMPTED: '尚未尝试发送',
    };
    return values[state] || '';
  }
  function resultStatusText(result, task, decisionOutcome) {
    if (!result || typeof result !== 'object') {
      if (decisionOutcome && ['refused','failed'].includes(decisionOutcome.status)) return '行动未能开始，因此没有任务结果';
      if (task?.status === 'ready') return '任务已有返回状态，但结果内容未提供';
      if (task) return '任务结果尚未提供';
      return '没有关联任务结果记录';
    }
    const status = result.status;
    const values = {
      learned: '结果记录为形成了新理解', no_learning: '本次未得到新理解', failed: '执行失败',
      no_work: '本次没有可执行事项', source_unreadable: '来源没有读到', superseded: '事项已被更新内容取代',
      returned: '工具返回了内容，结论待核实', artifact_ready: '结果记录为文件已生成', result_unverified: '结果尚未核实',
      model_execution_failed: '模型执行失败', question_progress_invalid: '问题进度未能写回',
    };
    let text = values[status] || (status ? '结果状态待核实' : '返回结果状态未记录');
    if (result.result_verified === false) text += '，结果内容标记为未核实';
    else if (result.result_verified === true && status === 'learned') text = '结果已记录为形成了新理解';
    const summary = clipActivityText(result.summary, 160);
    if (summary) text += `：${summary}`;
    return text;
  }
  function nextActivityText(next) {
    if (!next || typeof next !== 'object') return '后续选择未记录';
    const kind = activityKindText(next.kind);
    if (!kind) return '后续选择待核实';
    const focus = clipActivityText(next.focus, 80);
    const reason = clipActivityText(next.reason, 80);
    return `后来选择${kind}${focus ? `：${focus}` : ''}${reason ? `（${reason}）` : ''}`;
  }
  function activityReasonText(value) {
    const codes = {reader_failed:'材料读取失败',source_unreadable:'来源暂时读不到',model_execution_failed:'处理没有完成',
      capability_unavailable:'相应能力暂不可用',task_submit_failed:'任务未能提交',validation_failed:'行动请求未通过核验',
      interrupted:'本次启动中断',internal_learning_execution_failed:'内部处理失败'};
    if (typeof value !== 'string') return '';
    if (codes[value]) return codes[value];
    if (/^[a-z][a-z0-9_]{0,79}$/.test(value)) return '';
    return clipActivityText(value, 100);
  }
  function legacyActivitySentence(roll) {
    const decisions = decisionRecords(roll?.action);
    const decision = decisions[0];
    const thought = clipActivityText(decision?.stance || decision?.attention, 140);
    if (thought) return `她当时的想法：${thought}。`;
    const items = Array.isArray(roll?.agenda?.items) ? roll.agenda.items : [];
    const status = items.map(item => item?.status).find(value => ['failed','no_learning','learned','queued','running','retryable'].includes(value));
    if (status === 'failed') return '这次关联事项执行失败。';
    if (status === 'no_learning') return '这次没有形成新理解。';
    if (status === 'learned' && items.some(item => item?.status === 'learned' && item?.result_verified === true)) return '同次记录显示形成了新理解。';
    if (status === 'queued') return '同次处理仍在排队。';
    if (status === 'running' || status === 'retryable') return '同次处理尚未结束。';
    const internal = roll?.internal_result;
    if (internal?.state === 'recorded' && internal.status === 'failed') return '这次内部行动执行失败。';
    if (internal?.state === 'recorded' && internal.status === 'no_work') return '这次没有可执行的内部事项。';
    if (roll?.action?.run_status === 'silent' && roll?.action?.delivery_status === 'not_sent') return '角色回合静默结束且没有发送；本人活动记录未提供，不能据此判断休息。';
    const trigger = roll?.trigger;
    if (trigger?.state === 'queued' || trigger?.state === 'running') return `醒后处理${trigger.state === 'queued' ? '排队中' : '尚未结束'}；本人活动记录尚无独立记录。`;
    return '这次醒后的想法尚无记录。';
  }
  function activitySentence(activity, roll) {
    if (!activity || typeof activity !== 'object') return legacyActivitySentence(roll);
    const kind = activityKindText(activity.kind);
    const focus = clipActivityText(activity.focus, 100);
    const reason = clipActivityText(activity.reason, 80);
    const decisionOutcome = activity.decision_outcome && typeof activity.decision_outcome === 'object' ? activity.decision_outcome : null;
    const didNotStart = decisionOutcome && ['refused','failed'].includes(decisionOutcome.status);
    const intention = kind || '这件事';
    const focusText = focus ? `：${inlineActivityText(focus, 100)}` : '';
    if (activity.kind === 'rest') return sentenceWithText(`她这次想休息${reason || focus ? '：' : ''}`, reason || focus, 80);
    if (didNotStart) {
      const why = activityReasonText(decisionOutcome.reason || decisionOutcome.code);
      return `她想${intention}${focusText}，但这次未能开始${why ? `：${why}` : ''}。`;
    }
    const task = activity.task && typeof activity.task === 'object' ? activity.task : null;
    const result = activity.result && typeof activity.result === 'object' ? activity.result : null;
    const next = activity.next_activity && typeof activity.next_activity === 'object' ? activity.next_activity : null;
    const nextKind = activityKindText(next?.kind);
    const nextFocus = inlineActivityText(next?.focus, 80);
    const nextReason = activityReasonText(next?.reason);
    const later = nextKind ? `后来决定${nextKind}${nextFocus ? `：${nextFocus}` : ''}${nextReason ? `（${inlineActivityText(nextReason, 80)}）` : ''}` : '';
    const receipt = receiptStateText(task?.receipt_state);
    const receiptTail = receipt ? `；${receipt}` : '';
    const status = result?.status;
    const resultSummary = clipActivityText(result?.summary, 120);
    if (status === 'failed' || status === 'model_execution_failed') {
      const why = activityReasonText(result?.reason);
      const read = task?.consumption_state === 'consumed' ? '；她已看过返回结果' : '';
      const target = activityFocusAfterVerb(focus);
      return `这次${activityVerb(activity.kind)}${target ? `“${target}”` : ''}失败了${why ? `：${why}` : ''}${read}${receiptTail}${later ? `；${later}` : ''}。`;
    }
    if (status === 'no_learning') {
      const viewed = task?.consumption_state === 'consumed' ? '她看过返回结果，' : '';
      const notRead = task?.consumption_state === 'pending' && result ? '返回结果尚未由她处理，' : '';
      return `${viewed}${notRead}这次没有新理解${resultSummary && resultSummary.length <= 55 ? `（${resultSummary}）` : ''}${receiptTail}${later ? `，${later}` : ''}。`;
    }
    if (task?.status === 'claimed') return `她想${intention}${focusText}，任务已领取${later ? `；${later}` : ''}。`;
    if (task?.status === 'running') return `她想${intention}${focusText}，任务正在执行${later ? `；${later}` : ''}。`;
    if (task?.status === 'queued') return `她想${intention}${focusText}，任务已排队，尚未执行${later ? `；${later}` : ''}。`;
    if (task?.status === 'failed') return `她想${intention}${focusText}，任务执行失败${later ? `；${later}` : ''}。`;
    if (task?.status === 'ready' && result) {
      const resultText = resultStatusText(result, task, decisionOutcome);
      const read = task.consumption_state === 'consumed' ? '她已看过返回结果' : task.consumption_state === 'pending' ? '返回结果尚未由她处理' : '';
      return `${resultText}${read ? `；${read}` : ''}${receiptTail}${later ? `；${later}` : ''}。`;
    }
    if (activity.kind === 'curiosity' && !task) {
      const detail = `她对${inlineActivityText(focus, 100) || '一件事'}有了好奇${reason ? `：${reason}` : ''}`;
      return `${detail}${reason && hasTerminalPunctuation(reason) ? '' : '。'}`;
    }
    if (task?.status === 'ready') return `她想${intention}${focusText}，任务已返回；结果内容暂缺。`;
    if (task?.status === 'pending') return `她想${intention}${focusText}，任务尚未返回结果。`;
    if (task?.status === 'unknown') return `她想${intention}${focusText}，任务状态不明${receiptTail}${later ? `；${later}` : ''}。`;
    if (activity.kind === 'wait') return sentenceWithText(`她选择等待${focus || reason ? '：' : ''}`, inlineActivityText(focus, 100) || reason, 80);
    if (nextKind) return `她选择${intention}${focusText}${later ? `；${later}` : ''}。`;
    const reasonText = clipActivityText(reason, 80).trim();
    const hasReasonTerminal = reasonText && hasTerminalPunctuation(reasonText);
    return `她选择${intention}${focusText}${reasonText ? `（${reasonText}）` : ''}${hasReasonTerminal ? '' : '。'}`;
  }
  function normalizeTerminalPunctuation(value) {
    const sentence = String(value || '').trim();
    if (!sentence) return '';
    const terminal = sentence.match(/([。．.!！？?]+)([”’"')）】]*)$/u);
    if (!terminal) return `${sentence}。`;
    const marks = Array.from(terminal[1]);
    const lastQuestionOrExclamation = marks.reverse().find(mark => '！？!?'.includes(mark));
    const mark = lastQuestionOrExclamation || '。';
    return `${sentence.slice(0, -terminal[0].length)}${mark}${terminal[2]}`;
  }
  function legacyChoiceSummary(roll) {
    const action = roll?.action && typeof roll.action === 'object' ? roll.action : null;
    const decision = decisionRecords(action)[0];
    const choice = actionChoiceText(decision);
    if (choice) return choice;
    if (action?.state === 'unavailable' || action?.state === 'unknown') return '醒后选择暂时待核';
    if (action?.state === 'failed') return '醒后选择读取失败';
    return '醒后选择尚无记录';
  }
  function choiceSummary(activity, roll) {
    if (!activity) return legacyChoiceSummary(roll);
    const kind = activityKindText(activity.kind);
    const focus = inlineActivityText(activity.focus, 90);
    if (!kind) return '选择内容待核实';
    const choice = `选择${kind}${focus ? `：${focus}` : ''}`;
    if (activity.decision_outcome && ['refused','failed'].includes(activity.decision_outcome.status)) return `${choice}；这次未能开始`;
    return choice;
  }
  function legacyTaskSummary(roll) {
    const processing = eventState(roll);
    return processing ? `醒后流程：${processing}` : '任务状态未记录';
  }
  function taskSummary(activity, roll) {
    const task = activity?.task;
    return task && typeof task === 'object' ? taskStatusText(task.status) : legacyTaskSummary(roll);
  }
  function actualResultSummary(activity, roll) {
    if (activity) return resultStatusText(activity.result, activity.task, activity.decision_outcome);
    const internal = roll?.internal_result;
    if (internal?.state === 'recorded') {
      const kind = actionKindText(internal.action_kind);
      const labelText = show(internal.label);
      return [kind, labelText].filter(Boolean).join(' · ') || '内务结果已记录，具体内容待核';
    }
    const agenda = roll?.agenda;
    const item = Array.isArray(agenda?.items) ? agenda.items[0] : null;
    if (item) return item.result_verified === true ? agendaStatusText(item.status) : '结果待核实';
    if (internal?.state === 'unavailable' || agenda?.state === 'unavailable') return '同次实际结果暂时读不到';
    if (agenda?.state === 'unverified') return '同次实际结果待核实';
    return '同次实际结果尚无记录';
  }
  function nextStepSummary(activity, roll) {
    if (activity?.next_activity) return nextActivityText(activity.next_activity);
    const items = Array.isArray(roll?.agenda?.items) ? roll.agenda.items : [];
    const pending = items.find(item => ['queued','running','retryable'].includes(item?.status));
    if (pending) return agendaStatusText(pending.status);
    if (roll?.agenda?.state === 'unavailable') return '后续安排暂时读不到';
    if (roll?.internal_result?.state === 'recorded' && roll.internal_result.status === 'paused') return '内务已暂停；后续安排未记录';
    return '后续选择尚无记录';
  }
  function appendWakeFacts(parent, activity, roll) {
    const grid = document.createElement('div'); grid.className = 'wake-facts-grid';
    const facts = [
      ['本人选择', choiceSummary(activity, roll)],
      ['任务状态', taskSummary(activity, roll)],
      ['实际结果', actualResultSummary(activity, roll)],
      ['下一步', nextStepSummary(activity, roll)],
    ];
    for (const [name, value] of facts) {
      const card = document.createElement('div'); card.className = 'wake-fact';
      card.append(textNode('span', 'wake-fact-label', name), textNode('strong', 'wake-fact-value', value || '记录未提供'));
      grid.append(card);
    }
    parent.append(grid);
  }
  function appendActivityDetails(parent, activity, roll, sentence) {
    let raw = '';
    try { raw = JSON.stringify({dice_id:roll?.dice_id,slot_id:roll?.slot_id,activity:activity && typeof activity === 'object' ? activity : null}, null, 2); } catch { raw = ''; }
    const details = document.createElement('details'); details.className = 'wake-activity-details';
    details.append(textNode('summary', '', '展开完整同次说明与来源'));
    details.append(textNode('p', 'wake-activity-summary', normalizeTerminalPunctuation(sentence)));
    if (raw) details.append(textNode('pre', 'wake-activity-raw', raw));
    parent.append(details);
  }
  function renderActivity(parent, activity, roll) {
    appendWakeFacts(parent, activity, roll);
    appendActivityDetails(parent, activity, roll, activitySentence(activity, roll));
  }
  function appendLegacyBehavior(parent, roll) {
    const trigger = roll.trigger && typeof roll.trigger === 'object' ? roll.trigger : null;
    const action = roll.action && typeof roll.action === 'object' ? roll.action : null;
    const roleSilent = action?.run_status === 'silent' && action?.delivery_status === 'not_sent';
    const before = parent.children.length;
    const processed = eventState(roll); if (processed) addField(parent, '醒后处理', processed);
    if (roleSilent) addField(parent, 'QQ对话', '角色回合静默结束；没有发送 QQ。静默不代表休息或没有其他活动。');
    else if (action?.run_status) addField(parent, '角色回合', label(action.run_status));
    if (trigger?.send_state && !roleSilent) addField(parent, 'QQ发送记录', label(trigger.send_state));
    const decisions = decisionRecords(action);
    if (decisions.length) renderDecision(parent, action, {hideSilent:false});
    else if (action?.state === 'unrecorded') addField(parent, '真实选择', '没有找到这次醒后的决定记录。');
    else if (action?.state === 'unavailable' || action?.state === 'unknown') addField(parent, '真实选择', '决定记录暂时无法核实。');
    else if (action?.state === 'failed') addField(parent, '真实选择', '决定处理失败，选择内容没有记录。');
    else if (!action || action.state !== 'recorded') addField(parent, '真实选择', '没有可核实的选择记录。');
    if (action?.state === 'recorded' && Array.isArray(action.actions)) {
      let actionCount = 0;
      for (const entry of action.actions) {
        if (entry?.status === 'silent' && entry?.decision?.choice === 'silent') continue;
        const kind = actionKindText(entry?.kind);
        const status = entry?.status ? (labels[entry.status] || agendaStatusText(entry.status)) : '';
        if (kind || status) { addField(parent, '实际行动', [kind, status].filter(Boolean).join(' · ')); actionCount += 1; }
      }
      if (!actionCount) addField(parent, '实际行动', '没有记录行动内容。');
    } else addField(parent, '实际行动', '没有记录行动内容。');
    renderInternal(parent, roll.internal_result);
    renderAgenda(parent, roll.agenda);
    renderNextStep(parent, roll);
    return parent.children.length > before;
  }
  function renderNextStep(parent, roll) {
    const items = Array.isArray(roll?.agenda?.items) ? roll.agenda.items : [];
    const statuses = items.map(item => item?.status).filter(Boolean);
    const pending = statuses.find(status => ['queued','running','retryable'].includes(status));
    if (pending) addField(parent, '下一步', agendaStatusText(pending));
    else if (roll?.internal_result?.state === 'recorded' && roll.internal_result.status === 'paused') addField(parent, '下一步', '内部事项因暂停未继续；之后如何处理没有记录。');
    else if (roll?.agenda?.state === 'unavailable') addField(parent, '下一步', '待办进度暂时读不到。');
    else addField(parent, '下一步', '没有找到后续安排记录。');
  }
  function renderBehavior(roll) {
    const card = document.createElement('li'); card.className = 'wake-behavior'; card.tabIndex = -1;
    const heading = document.createElement('div'); heading.className = 'wake-behavior-head';
    const point = Number.isInteger(roll.point) ? `${roll.point} 点` : '点数未记录';
    heading.append(textNode('strong', 'wake-roll-point', `${point} · ${label(roll.outcome, '命中情况待核实')}`));
    heading.append(textNode('time', 'wake-roll-time', formatDateTime(roll.created_at || roll.slot_start)));
    card.append(heading);
    const activity = roll.activity && typeof roll.activity === 'object' ? roll.activity : null;
    renderActivity(card, activity, roll);
    const legacy = document.createElement('div'); legacy.className = 'wake-legacy-behavior';
    if (appendLegacyBehavior(legacy, roll)) {
      const details = document.createElement('details'); details.className = 'wake-legacy-details';
      details.append(textNode('summary', '', '查看其他同次行为与来源记录'), legacy);
      card.append(details);
    }
    const back = textNode('button', 'wake-back-to-roll', '返回对应投点');
    back.type = 'button'; back.addEventListener('click', () => jumpToRoll(roll)); card.append(back);
    behaviorNodes.set(roll.dice_id, card);
    return card;
  }
  function renderBehaviors(rolls, day) {
    const host = $('#wakeBehaviors'); host.replaceChildren(); behaviorNodes.clear();
    const selectedId = selectedBehaviorByDay.get(day);
    if (selectedId) {
      const selected = rolls.find(roll => roll?.dice_id === selectedId);
      if (selected?.woke === true) {
        host.append(renderBehavior(selected));
        return;
      }
      host.append(textNode('li', 'wake-empty', '这一天没有找到所选投点的同次醒后记录；未替换成别次事件。'));
      return;
    }
    const hits = rolls.filter(roll => roll && roll.woke === true);
    if (!hits.length) {
      host.append(textNode('li', 'wake-empty', '这一天没有可核实的已保存命中事件；没有显示其它日期或事件的详情。'));
      return;
    }
    const prompt = document.createElement('li'); prompt.className = 'wake-empty wake-select-event';
    prompt.append(textNode('span', '', `${day} 有 ${hits.length} 次已保存命中。请从投点列表选择一条，查看同次醒后记录。`));
    const choose = textNode('button', 'wake-select-roll', '去选择投点');
    choose.type = 'button';
    choose.addEventListener('click', () => { activateTab('records'); $('#wakeTabRecords').focus(); });
    prompt.append(choose);
    host.append(prompt);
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
    item.tabIndex = -1;
    const head = document.createElement('div'); head.className = 'wake-roll-head';
    const point = Number.isInteger(roll.point) ? `${roll.point} 点` : '点数未记录';
    const awake = roll.woke === true ? '醒来' : roll.woke === false ? '没醒' : '醒来情况未记录';
    head.append(textNode('strong', 'wake-roll-point', `${point} · ${awake}`));
    head.append(textNode('time', 'wake-roll-time', formatDateTime(roll.created_at || roll.slot_start)));
    if (Number.isInteger(roll.rules_version) && roll.rules_version >= 1) head.append(textNode('span', 'wake-roll-version', `规则 v${roll.rules_version}`));
    item.append(head);
    const outcomeText = verifiedRollOutcome(roll);
    item.append(textNode('p', 'wake-roll-outcome', outcomeText));
    if (roll.woke === true) {
      const link = textNode('button', 'wake-open-behavior', '查看醒后行为');
      link.type = 'button'; link.addEventListener('click', () => jumpToBehavior(roll)); item.append(link);
    }
    rollNodes.set(roll.dice_id, item);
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
    syncToday();
    $('#wakeDayLabel').textContent = `上海时间 ${day}`;
    const isToday = day === shanghaiDay();
    $('#wakeDialogTitle').textContent = $('#wakePanelAfter').hidden ? '唤醒记录' : '醒来以后';
    $('#wakeTabRecords').textContent = `${isToday ? '今日' : day}唤醒记录`;
    $('#wakeTabAfter').textContent = `${isToday ? '今日' : day}醒来以后`;
    $('#wakeRulesHeading').textContent = `${isToday ? '今日' : day}规则`;
    $('#wakeHistoryState').textContent = data.status === 'unavailable' ? `${isToday ? '今天' : day}的唤醒记录暂时读不到。`
      : data.status === 'unrecorded' ? `${isToday ? '今天' : day}还没有已核实的投点记录。`
      : data.status === 'partial' ? `${isToday ? '今天' : day}的记录不完整；缺少的结果没有补猜。`
      : '只列出与当次投点能对上的实际记录。';
    renderRules(data);
    renderSlotGrid(data);
    const host = $('#wakeRolls'); host.replaceChildren();
    rollNodes.clear();
    const rolls = Array.isArray(data.rolls) ? [...data.rolls] : [];
    rolls.sort((a,b) => Date.parse(b?.created_at || b?.slot_start || '') - Date.parse(a?.created_at || a?.slot_start || ''));
    if (!rolls.length) host.append(textNode('li','wake-empty',data.status === 'unavailable'
      ? '暂时无法读取投点列表。' : data.status === 'partial'
        ? '当天记录不完整，不能判断是否还有其他投点。'
        : `${day === shanghaiDay() ? '今天' : day}没有已保存的投点；这不表示她没有做其他事。`));
    else rolls.forEach(roll => host.append(renderRoll(roll)));
    renderBehaviors(rolls, day);
    renderLatest(data);
  }
  const picker = $('#wakeDayPicker');
  const tabButtons = [$('#wakeTabRecords'), $('#wakeTabAfter')];
  activateTab('records');
  tabButtons.forEach((button, index) => button.addEventListener('click', () => activateTab(index === 0 ? 'records' : 'after')));
  $('#wakeTabRecords').addEventListener('keydown', event => {
    if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') { event.preventDefault(); $('#wakeTabAfter').focus(); activateTab('after'); }
  });
  $('#wakeTabAfter').addEventListener('keydown', event => {
    if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') { event.preventDefault(); $('#wakeTabRecords').focus(); activateTab('records'); }
  });
  function syncToday() {
    const today = shanghaiDay();
    picker.max = today;
    const next = $('#wakeNext');
    if (next) next.disabled = !picker.value || picker.value >= today;
    return today;
  }
  picker.value = syncToday();
  const cache = new Map();
  const requestSequences = new Map();
  const historyErrors = new Map();
  const historyReadAt = new Map();
  const selectedBehaviorByDay = new Map();
  const summaryListeners = new Set();
  let pendingNavigation = null;
  let lastOpener = openButton;
  let statusSnapshot = null;
  function latestSavedRoll(data) {
    const rolls = Array.isArray(data?.rolls) ? [...data.rolls] : [];
    rolls.sort((a,b) => Date.parse(b?.created_at || b?.slot_start || '') - Date.parse(a?.created_at || a?.slot_start || ''));
    return rolls[0] || null;
  }
  function homeSummary() {
    const day = shanghaiDay();
    const data = cache.get(day) || null;
    return Object.freeze({
      day,
      history_state: data?.status || (historyErrors.has(day) ? 'unavailable' : 'loading'),
      history_error: historyErrors.get(day) || null,
      history_read_at: historyReadAt.get(day) || null,
      latest_saved_roll: data && ['recorded','partial'].includes(data.status) ? latestSavedRoll(data) : null,
      last_actual_wake: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.last_actual_wake : null,
      next_wake: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.next_wake : null,
      status_read_state: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.read_state : 'loading',
      status_error: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.error || null : null,
      status_observed_at: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.observed_at || null : null,
      status_read_at: statusSnapshot?.schema === 'nai-wake-status-ui-v1' ? statusSnapshot.read_at || null : null,
    });
  }
  function publishHomeSummary() { const summary = homeSummary(); summaryListeners.forEach(listener => listener(summary)); }
  function receiveStatusSnapshot(snapshot) {
    statusSnapshot = snapshot && snapshot.schema === 'nai-wake-status-ui-v1' ? snapshot : null;
    publishHomeSummary();
  }
  receiveStatusSnapshot(typeof window.NAIWakeStatus?.getSnapshot === 'function' ? window.NAIWakeStatus.getSnapshot() : null);
  window.addEventListener?.('nai:wake-status', event => receiveStatusSnapshot(event?.detail));
  function showAssociationMessage(message) {
    const state = $('#wakeAssociationState');
    state.textContent = message || '';
    state.hidden = !message;
  }
  function applyPendingNavigation(data) {
    const target = pendingNavigation;
    if (!target || target.day !== data.day) return;
    pendingNavigation = null;
    activateTab(target.view);
    if (!target.diceId) return;
    const roll = (Array.isArray(data.rolls) ? data.rolls : []).find(item => item?.dice_id === target.diceId);
    if (!roll || (target.view === 'after' && roll.woke !== true)) {
      if (target.view === 'after') { selectedBehaviorByDay.delete(data.day); renderBehaviors(data.rolls || [], data.day); }
      showAssociationMessage(target.view === 'after'
        ? '这一天没有找到与该次醒来对应的醒后记录，未替换成别次事件。'
        : '这一天没有找到所选投点记录，未替换成别次事件。');
      return;
    }
    if (target.view === 'after') {
      selectedBehaviorByDay.set(data.day, target.diceId);
      renderBehaviors(data.rolls || [], data.day);
    }
    const card = target.view === 'after' ? behaviorNodes.get(target.diceId) : rollNodes.get(target.diceId);
    if (!card) {
      showAssociationMessage(target.view === 'after'
        ? '这一天没有找到与该次醒来对应的醒后记录，未替换成别次事件。'
        : '这一天没有找到所选投点记录，未替换成别次事件。');
      return;
    }
    showAssociationMessage('');
    for (const node of [...rollNodes.values(), ...behaviorNodes.values()]) node.classList.remove('is-linked-target');
    card.classList.add('is-linked-target');
    card.scrollIntoView?.({block:'nearest'});
    card.focus?.();
  }
  function openHistory(options = {}) {
    const today = syncToday();
    const requestedDay = typeof options.day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(options.day) ? options.day : today;
    const day = requestedDay <= today && !Number.isNaN(Date.parse(`${requestedDay}T00:00:00+08:00`)) ? requestedDay : today;
    const view = options.view === 'after' ? 'after' : 'records';
    const diceId = typeof options.diceId === 'string' && options.diceId ? options.diceId : null;
    if (!dialog.open) {
      lastOpener = document.activeElement && document.activeElement !== document.body ? document.activeElement : openButton;
      dialog.showModal();
      document.body.classList.add('space-wake-open');
    }
    picker.value = day;
    if (view === 'after') selectedBehaviorByDay.delete(day);
    pendingNavigation = {day, view, diceId};
    showAssociationMessage(options.notice || '');
    const cached = cache.get(day);
    if (cached) { render(cached); applyPendingNavigation(cached); }
    else {
      activateTab(view);
      $('#wakeHistoryState').textContent = `正在读取 ${day} 的记录…`;
      $('#wakeRolls').replaceChildren(textNode('li','wake-empty','正在读取投点记录…'));
      $('#wakeSlotGrid').replaceChildren(textNode('p','wake-grid-unavailable','正在读取计划时槽…'));
      $('#wakeBehaviors').replaceChildren(textNode('li','wake-empty','正在读取醒后记录…'));
    }
    void refresh(day);
  }
  window.NAIWakeUI = Object.freeze({
    getHomeSummary: homeSummary,
    subscribeHomeSummary(listener) {
      if (typeof listener !== 'function') return () => {};
      summaryListeners.add(listener);
      return () => summaryListeners.delete(listener);
    },
    open(options = {}) { openHistory(options); },
  });
  dialog.addEventListener('close', () => {
    document.body.classList.remove('space-wake-open');
    if (lastOpener && typeof lastOpener.focus === 'function') lastOpener.focus();
  });
  async function refresh(day = picker.value || syncToday()) {
    const today = syncToday();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || day > today || Number.isNaN(Date.parse(`${day}T00:00:00+08:00`))) return;
    const sequence = (requestSequences.get(day) || 0) + 1;
    requestSequences.set(day, sequence);
    const isLatestRequest = () => requestSequences.get(day) === sequence;
    const cached = cache.has(day);
    if (!cached) {
      historyErrors.delete(day);
      publishHomeSummary();
    }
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
        historyReadAt.set(day, new Date().toISOString());
        historyErrors.delete(day);
        if (picker.value === day && (dialog.open || day === today)) {
          const scroll = $('#wakeDialogScroll').scrollTop;
          render(data);
          $('#wakeDialogScroll').scrollTop = scroll;
          applyPendingNavigation(data);
        }
        else renderLatest(data);
        publishHomeSummary();
      } catch (error) {
        if (!isLatestRequest()) return;
        const unauthorized = error?.status === 403;
        historyErrors.set(day, unauthorized ? 'authorization_required' : 'request_failed');
        if (pendingNavigation?.day === day) pendingNavigation = null;
        publishHomeSummary();
        if (latest && day === shanghaiDay()) latest.textContent = '今天的记录暂时读不到';
        if (picker.value !== day) return;
        $('#wakeHistoryState').textContent = unauthorized
          ? `${day} 的唤醒记录读取未获授权，请重新登录；已显示内容不代表最新记录。`
          : `${day} 的唤醒记录暂时读不到；没有把读取失败当作空记录。`;
        if (!cached) {
          $('#wakeRolls').replaceChildren(textNode('li','wake-empty','暂时无法读取投点及醒后结果。'));
          $('#wakeBehaviors').replaceChildren(textNode('li','wake-empty', unauthorized
            ? '未获授权，醒后记录暂不可读。请重新登录后再试。'
            : '醒后记录暂时读不到；没有把读取失败当作空记录。'));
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
    pendingNavigation = null;
    selectedBehaviorByDay.delete(picker.value);
    showAssociationMessage('');
    const cached = cache.get(picker.value);
    if (cached) render(cached);
    else {
      $('#wakeHistoryState').textContent = `正在读取 ${picker.value} 的记录…`;
      $('#wakeRolls').replaceChildren(textNode('li','wake-empty','正在读取投点记录…'));
      $('#wakeSlotGrid').replaceChildren(textNode('p','wake-grid-unavailable','正在读取计划时槽…'));
      $('#wakeBehaviors').replaceChildren(textNode('li','wake-empty','正在读取醒后记录…'));
    }
    void refresh(picker.value);
  });
  $('#wakeToday').addEventListener('click', () => {
    const today = syncToday();
    picker.value = today;
    pendingNavigation = null;
    selectedBehaviorByDay.delete(today);
    showAssociationMessage('');
    const cached = cache.get(today);
    if (cached) render(cached);
    void refresh(today);
  });
  function shiftCalendarDate(day, amount) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day || '');
    if (!match || !Number.isInteger(amount)) return null;
    const year = Number(match[1]), month = Number(match[2]), dateOfMonth = Number(match[3]);
    const date = new Date(0);
    date.setUTCHours(0, 0, 0, 0);
    date.setUTCFullYear(year, month - 1, dateOfMonth);
    if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== dateOfMonth) return null;
    date.setUTCDate(date.getUTCDate() + amount);
    return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}-${String(date.getUTCDate()).padStart(2, '0')}`;
  }
  function shiftDay(amount) {
    const current = picker.value || syncToday();
    const next = shiftCalendarDate(current, amount);
    const today = syncToday();
    if (!next || next > today) return;
    picker.value = next;
    pendingNavigation = null;
    selectedBehaviorByDay.delete(next);
    showAssociationMessage('');
    const cached = cache.get(next);
    if (cached) render(cached);
    else {
      $('#wakeHistoryState').textContent = `正在读取 ${next} 的记录…`;
      $('#wakeRolls').replaceChildren(textNode('li','wake-empty','正在读取投点记录…'));
      $('#wakeSlotGrid').replaceChildren(textNode('p','wake-grid-unavailable','正在读取计划时槽…'));
      $('#wakeBehaviors').replaceChildren(textNode('li','wake-empty','正在读取醒后记录…'));
    }
    void refresh(next);
  }
  $('#wakePrevious').addEventListener('click', () => shiftDay(-1));
  $('#wakeNext').addEventListener('click', () => shiftDay(1));
  openButton.addEventListener('click', () => {
    const actual = statusSnapshot?.last_actual_wake;
    if (actual?.state === 'recorded') {
      const day = dateOf(actual.occurred_at);
      const diceId = typeof actual.dice_id === 'string' && actual.dice_id ? actual.dice_id : null;
      openHistory({day:day || syncToday(), view:'after', diceId, notice:!day || !diceId ? '最近实际醒来的日期或事件关联信息不完整，未跳转到其它事件。' : ''});
    } else openHistory({day:syncToday(), view:'after'});
  });
  dialog.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
  function currentSlotKey(intervalMinutes = 10) {
    const parts = new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).formatToParts(new Date());
    const fields = Object.fromEntries(parts.filter(part => part.type !== 'literal').map(part => [part.type, part.value]));
    const interval = Number.isInteger(intervalMinutes) && intervalMinutes > 0 ? intervalMinutes : 10;
    const minuteOfDay = Number(fields.hour) * 60 + Number(fields.minute);
    return `${fields.year}-${fields.month}-${fields.day}/${Math.floor(minuteOfDay / interval)}`;
  }
  function scheduleInterval(day) {
    const data = cache.get(day);
    const gridInterval = data?.day_grid?.interval_minutes;
    if (Number.isInteger(gridInterval) && gridInterval > 0) return gridInterval;
    const scheduleInterval = data?.schedule?.interval_minutes;
    return Number.isInteger(scheduleInterval) && scheduleInterval > 0 ? scheduleInterval : 10;
  }
  let lastSlotKey = currentSlotKey();
  void refresh(shanghaiDay());
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      const today = syncToday();
      const slotKey = currentSlotKey(scheduleInterval(today));
      if (slotKey !== lastSlotKey) { lastSlotKey = slotKey; void refresh(today); }
    }
  });
  window.setInterval(() => {
    if (document.hidden) return;
    const today = syncToday();
    const slotKey = currentSlotKey(scheduleInterval(today));
    if (slotKey !== lastSlotKey) {
      lastSlotKey = slotKey;
      void refresh(today);
    }
  }, 30000);
})();

