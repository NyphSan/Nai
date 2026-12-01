(() => {
  'use strict';

  const body = document.body;
  const pages = Array.from(document.querySelectorAll('.space-page[data-page]'));
  const navButtons = Array.from(document.querySelectorAll('.space-nav [data-space-view]'));
  const statusPanel = document.getElementById('statusPanel');
  const statusToggle = document.getElementById('statusToggle');
  const pageNames = new Set(['night', 'day', 'work', 'memory']);
  const memoryTabs = Array.from(document.querySelectorAll('.memory-tabs [data-memory-tab]'));
  const memoryPanels = {
    memories: document.getElementById('growthGrid'),
    activity: document.getElementById('activityTimeline'),
    learning: document.getElementById('learningTimeline'),
    changes: document.getElementById('selfStateTimeline')
  };

  const wakeHomeNodes = Array.from(document.querySelectorAll('.wake-home-summary'));
  const wakeTime = value => {
    if (typeof value !== 'string' || Number.isNaN(Date.parse(value))) return null;
    const date = new Date(value);
    const day = new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(date);
    const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false}).format(date);
    return {day, clock, label: day === window.NAIWakeUI?.getHomeSummary?.().day ? clock : `${day} ${clock}`};
  };
  const wakeOutcome = roll => {
    if (!roll || !Number.isInteger(roll.point) || roll.point < 1 || roll.point > 20) return '点数与结果待核实';
    if (roll.point === 1 && roll.outcome === 'critical_low' && roll.woke === true) return '1 点 · 大失败 · 已醒来';
    if (roll.point === 20 && roll.outcome === 'critical_high' && roll.woke === true) return '20 点 · 大成功 · 已醒来';
    if (roll.point >= 2 && roll.point <= 19 && roll.outcome === 'ordinary_wake' && roll.woke === true) return `${roll.point} 点 · 普通命中 · 已醒来`;
    if (roll.point >= 2 && roll.point <= 19 && roll.outcome === 'ordinary_pass' && roll.woke === false) return `${roll.point} 点 · 普通未命中 · 未醒来`;
    return `${roll.point} 点 · 判定或醒来状态待核实`;
  };
  const eventStateText = {
    queued: '处理排队中', started: '处理已启动', settled: '处理已结束',
    interrupted: '处理中断', cancelled: '处理已取消', unknown: '处理状态待核'
  };
  function wakeReadFailure(summary) {
    if (summary?.status_error === 'authorization_required') return '会话未获授权，请重新登录';
    if (summary?.status_error) return '唤醒状态暂时读取失败';
    return '唤醒状态正在读取';
  }
  function renderWakeHome(summary = window.NAIWakeUI?.getHomeSummary?.()) {
    if (!summary || !wakeHomeNodes.length) return;
    const statusCurrent = summary.status_read_state === 'current';
    const statusUnavailable = summary.status_read_state === 'unavailable';
    const latest = summary.latest_saved_roll;
    const actual = summary.last_actual_wake;
    let latestText = '正在读取今日记录';
    if (summary.history_state === 'unrecorded') latestText = '今天尚无已保存投点';
    else if (summary.history_state === 'partial') latestText = latest
      ? `${wakeTime(latest.created_at || latest.slot_start)?.label || '时间待核'} · ${wakeOutcome(latest)} · 记录不完整`
      : '今日记录不完整，最近投点待核';
    else if (summary.history_state === 'unavailable') latestText = '今日记录暂时读不到';
    else if (latest) latestText = `${wakeTime(latest.created_at || latest.slot_start)?.label || '时间待核'} · ${wakeOutcome(latest)}`;
    else if (summary.history_state === 'recorded') latestText = '没有可核实的已保存投点';
    if (summary.history_error && latest) latestText += ' · 显示上次读取内容';

    let actualText = wakeReadFailure(summary);
    let actualDate = null;
    if (statusCurrent) {
      if (actual?.state === 'recorded') {
        const at = wakeTime(actual.occurred_at);
        actualDate = at?.day || null;
        const point = Number.isInteger(actual.point) ? ` · ${actual.point} 点` : '';
        const state = eventStateText[actual.event_state] ? ` · ${eventStateText[actual.event_state]}` : '';
        actualText = at ? `${at.label}${point}${state}` : '醒来时间待核，未关联其它事件';
      } else if (actual?.state === 'unknown') actualText = '最近实际醒来时间待核实';
      else if (actual?.state === 'unavailable') actualText = '最近实际醒来记录暂时读不到';
      else if (actual?.state === 'unrecorded') actualText = '暂无已记录的实际醒来时间';
      else actualText = '尚无可核实的实际醒来时间';
    } else if (statusUnavailable) actualText = wakeReadFailure(summary);

    let nextText = wakeReadFailure(summary);
    if (statusCurrent) {
      const next = summary.next_wake;
      if (next?.state === 'scheduled') {
        const at = wakeTime(next.next_slot_at);
        nextText = at ? `${at.label} · 计划时槽，不保证唤醒` : '已安排计划时槽，具体时间未提供';
      } else if (next?.state === 'unscheduled') nextText = '目前没有已安排的下一时槽';
      else if (next?.state === 'paused') nextText = '唤醒计划暂时暂停';
      else if (next?.state === 'disabled') nextText = '唤醒计划未启用';
      else if (next?.state === 'waiting_rules') nextText = '等待今日规则生成';
      else if (next?.state === 'unavailable') nextText = '下一计划时槽暂时读不到';
      else nextText = '下一计划时槽状态待核实';
    } else if (statusUnavailable) nextText = wakeReadFailure(summary);

    let readLabel = summary.history_state === 'recorded' ? '今日记录已读取'
      : summary.history_state === 'unrecorded' ? '今日无已保存投点'
        : summary.history_state === 'partial' ? '今日记录不完整'
          : summary.history_state === 'unavailable' ? '今日记录读取失败' : '正在读取今日记录';
    if (summary.history_error === 'authorization_required') readLabel += ' · 未获授权';
    else if (summary.history_error) readLabel += ' · 更新失败';
    if (statusUnavailable) readLabel += ` · ${wakeReadFailure(summary)}`;
    const freshness = [];
    freshness.push(summary.history_read_at
      ? `今日投点读取于 ${wakeTime(summary.history_read_at)?.label || summary.history_read_at}`
      : '今日投点读取时间未知');
    freshness.push(summary.status_observed_at
      ? `状态观察于 ${wakeTime(summary.status_observed_at)?.label || summary.status_observed_at}`
      : '状态观察时间未知');
    freshness.push(summary.status_read_at
      ? `客户端状态读取于 ${wakeTime(summary.status_read_at)?.label || summary.status_read_at}`
      : '客户端状态读取时间未知');
    freshness.push('读取与观察时间不代表醒来时间');
    if (summary.history_error) freshness.push('投点仍为上次读取内容');

    wakeHomeNodes.forEach(card => {
      const state = card.querySelector('[data-wake-history-state]');
      const saved = card.querySelector('[data-wake-latest-roll]');
      const last = card.querySelector('[data-wake-last-awake]');
      const next = card.querySelector('[data-wake-next-slot]');
      const source = card.querySelector('[data-wake-source]');
      if (state) state.textContent = readLabel;
      if (saved) { saved.textContent = latestText; saved.title = latestText; }
      if (last) { last.textContent = actualText; last.title = actualText; }
      if (next) { next.textContent = nextText; next.title = nextText; }
      if (source) { source.textContent = freshness.join('；'); source.title = source.textContent; }
    });
  }
  function openWakeFromHome(mode, button) {
    const summary = window.NAIWakeUI?.getHomeSummary?.();
    if (!summary || typeof window.NAIWakeUI?.open !== 'function') return;
    const today = summary.day;
    const actual = summary.last_actual_wake;
    const actualTime = wakeTime(actual?.occurred_at);
    let options = {day:today, view:'records'};
    if (mode === 'actual') {
      const diceId = typeof actual?.dice_id === 'string' && actual.dice_id ? actual.dice_id : null;
      if (summary.status_read_state === 'current' && actual?.state === 'recorded') {
        if (actualTime?.day) {
          options = {day:actualTime.day, view:'after', diceId};
          if (!diceId) options.notice = '最近实际醒来的事件编号缺失，未跳转到其它事件。';
        } else options = {day:today, view:'after', notice:'最近实际醒来的日期未核实，未跳转到其它事件。'};
      } else options = {day:today, view:'after'};
    }
    if (button && document.activeElement !== button) button.focus();
    window.NAIWakeUI.open(options);
  }
  document.querySelectorAll('[data-wake-open]').forEach(button => button.addEventListener('click', () => openWakeFromHome(button.dataset.wakeOpen, button)));
  window.NAIWakeUI?.subscribeHomeSummary?.(renderWakeHome);
  renderWakeHome();

  function selectMemoryTab(name, focus = false) {
    if (!Object.hasOwn(memoryPanels, name) || !memoryPanels[name]) return;
    memoryTabs.forEach(tab => {
      const selected = tab.dataset.memoryTab === name;
      tab.setAttribute('aria-selected', String(selected));
      tab.tabIndex = selected ? 0 : -1;
      tab.classList.toggle('is-active', selected);
    });
    Object.entries(memoryPanels).forEach(([key, panel]) => { if (panel) panel.hidden = key !== name; });
    if (focus) memoryTabs.find(tab => tab.dataset.memoryTab === name)?.focus();
  }

  function selectPage(name, memoryTab = null) {
    if (!pageNames.has(name)) return;
    body.dataset.spaceView = name;
    body.dataset.spaceTheme = name === 'work' ? 'warm' : ['day', 'memory'].includes(name) ? 'day' : 'night';
    pages.forEach(page => { page.hidden = page.dataset.page !== name; });
    navButtons.forEach(button => button.setAttribute('aria-current', String(button.dataset.spaceView === name)));
    if (name === 'memory' && memoryTab) selectMemoryTab(memoryTab);
  }

  navButtons.forEach(button => button.addEventListener('click', () => selectPage(button.dataset.spaceView)));
  document.querySelectorAll('[data-go]').forEach(button => button.addEventListener('click', () => {
    const tab = button.dataset.memoryTarget || null;
    selectPage(button.dataset.go, tab);
  }));
  memoryTabs.forEach(tab => tab.addEventListener('click', () => selectMemoryTab(tab.dataset.memoryTab)));
  memoryTabs.forEach(tab => tab.addEventListener('keydown', event => {
    const index = memoryTabs.indexOf(tab);
    if (index < 0) return;
    let next = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (index + 1) % memoryTabs.length;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (index + memoryTabs.length - 1) % memoryTabs.length;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = memoryTabs.length - 1;
    if (next !== null) {
      event.preventDefault();
      event.stopImmediatePropagation();
      selectMemoryTab(memoryTabs[next].dataset.memoryTab, true);
    }
  }, true));

  const focusDetail = document.getElementById('focusDetail');
  document.querySelectorAll('[data-open-focus]').forEach(button => button.addEventListener('click', () => {
    if (!focusDetail?.disabled) focusDetail.click();
    else { selectPage('day'); focusDetail?.focus(); }
  }));

  function setStatusOpen(open) {
    if (!statusPanel || !statusToggle) return;
    statusPanel.hidden = !open;
    statusPanel.inert = !open;
    statusPanel.setAttribute('aria-hidden', String(!open));
    statusToggle.setAttribute('aria-expanded', String(open));
    body.classList.toggle('space-status-open', open);
    if (open) statusPanel.querySelector('#closeStatus')?.focus();
    else statusToggle.focus();
  }
  statusToggle?.addEventListener('click', () => setStatusOpen(statusPanel?.hidden !== false));
  document.getElementById('closeStatus')?.addEventListener('click', () => setStatusOpen(false));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && statusPanel && !statusPanel.hidden) {
      if (document.querySelector('dialog[open]')) return;
      event.preventDefault();
      setStatusOpen(false);
    }
  });

  const statusTargets = ['brainStatus', 'channelStatus', 'receiptStatus', 'mood'];
  const statusCopy = Array.from(document.querySelectorAll('[data-status-copy]'));
  function syncStatusCopies() {
    const service = document.getElementById('serviceStatus');
    const summary = document.getElementById('statusSummary');
    if (summary && service) summary.textContent = service.textContent;
    statusCopy.forEach(node => {
      const source = document.getElementById(node.dataset.statusCopy);
      if (source) node.textContent = source.textContent;
    });
  }
  statusTargets.concat('serviceStatus').forEach(id => {
    const node = document.getElementById(id);
    if (node) new MutationObserver(syncStatusCopies).observe(node, { childList: true, subtree: true, characterData: true });
  });
  syncStatusCopies();

  function mirrorFocusToWorkbench() {
    const label = document.getElementById('workFocusLabel');
    const summary = document.getElementById('workFocusSummary');
    const source = document.getElementById('workFocusSource');
    const interest = document.getElementById('interestLabel');
    const thought = document.getElementById('heroThought');
    const provenance = document.getElementById('heroSource');
    if (label && interest) label.textContent = interest.textContent || '当前关注';
    if (summary && thought) summary.textContent = thought.textContent || '当前没有可核验的开放关注';
    if (source && provenance) source.textContent = provenance.textContent || '来源与时间未核实';
  }
  ['interestLabel', 'heroThought', 'heroSource'].forEach(id => {
    const target = document.getElementById(id);
    if (target) new MutationObserver(mirrorFocusToWorkbench).observe(target, { childList: true, subtree: true, characterData: true });
  });
  mirrorFocusToWorkbench();

  function mirrorRecentActivity() {
    const source = document.getElementById('activityTimeline');
    const host = document.getElementById('workRecentList');
    if (!source || !host) return;
    const make = (tag, className, text) => {
      const element = document.createElement(tag);
      if (className) element.className = className;
      if (text !== undefined && text !== null) element.textContent = String(text);
      return element;
    };
    host.replaceChildren();
    const rows = Array.from(source.querySelectorAll(':scope > .ev')).slice(0, 2);
    if (!rows.length) {
      const message = source.querySelector('.empty-state');
      host.appendChild(make('p', 'empty-state', message?.textContent || source.textContent.trim() || '目前没有可核实的近期经历。'));
      return;
    }
    rows.forEach(row => {
      const card = make('article', 'work-recent-item');
      const time = row.querySelector('.tm');
      const title = row.querySelector('.event-body > strong');
      const detail = row.querySelector('.event-detail');
      const sourceLabel = row.querySelector('.event-source');
      if (time) card.appendChild(make('time', '', time.textContent));
      if (title) card.appendChild(make('strong', '', title.textContent));
      if (detail) card.appendChild(make('p', '', detail.textContent));
      if (sourceLabel) card.appendChild(make('small', '', sourceLabel.textContent));
      host.appendChild(card);
    });
  }
  const activitySource = document.getElementById('activityTimeline');
  if (activitySource) new MutationObserver(mirrorRecentActivity).observe(activitySource, { childList: true, subtree: true });
  mirrorRecentActivity();

  function updateClock() {
    const now = new Date();
    const time = document.getElementById('spaceClockTime');
    const date = document.getElementById('spaceClockDate');
    if (time) time.textContent = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }).format(now);
    if (date) date.textContent = new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', weekday: 'short' }).format(now);
  }
  updateClock();
  window.setInterval(updateClock, 30_000);

  const kindLabels = { memory: '记忆', habit: '习惯', feeling: '感受', acquired_self: '自我变化' };
  const stateLabels = { candidate: '候选', trial: '试用', retained: '保留', rejected: '已拒绝', withdrawn: '已撤回', expired: '已过期' };
  const growthHost = document.getElementById('growthCards');
  const growthCount = document.getElementById('growthCount');
  const growthFilter = document.getElementById('growthFilter');
  const growthKind = document.getElementById('growthKind');
  let growthItems = [];
  let growthReadState = 'loading';

  const node = (tag, className, text) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  };
  function detailList(title, rows, formatter) {
    const details = node('details', 'growth-details');
    details.appendChild(node('summary', '', title));
    const list = node('ul', 'growth-detail-list');
    if (!rows.length) list.appendChild(node('li', '', '没有可展示的条目。'));
    rows.forEach(row => {
      const item = node('li');
      formatter(row, item);
      list.appendChild(item);
    });
    details.appendChild(list);
    return details;
  }
  function renderGrowthCard(item) {
    const card = node('article', 'growth-card');
    const top = node('div', 'growth-card-top');
    top.appendChild(node('span', 'growth-tag', kindLabels[item.kind] || '其它记录'));
    top.appendChild(node('span', 'growth-tag', stateLabels[item.state] || '状态未知'));
    if (item.protected === true) top.appendChild(node('span', 'growth-tag protected', '受保护记录'));
    card.appendChild(top);
    card.appendChild(node('p', 'growth-summary', item.summary));
    const metaParts = [];
    if (Number.isInteger(item.mention_count)) metaParts.push(`提及 ${item.mention_count} 次`);
    if (Number.isInteger(item.use_count)) metaParts.push(`使用记录 ${item.use_count} 次`);
    if (typeof item.recallable === 'boolean') metaParts.push(item.recallable ? '符合既有召回规则' : '未符合既有召回规则');
    if (metaParts.length) card.appendChild(node('div', 'growth-meta', metaParts.join(' · ')));
    const sources = Array.isArray(item.sources) ? item.sources : [];
    card.appendChild(detailList(`来源与语境（${sources.length}）`, sources, (source, target) => {
      const label = source.status === 'available' ? '可读来源' : '原来源暂不可读';
      const time = source.at ? ` · 来源时间 ${source.at}` : ' · 来源时间未记录';
      target.appendChild(node('b', '', `${label}${time}`));
      if (source.status === 'available' && typeof source.excerpt === 'string' && source.excerpt) target.appendChild(node('span', '', `：${source.excerpt}`));
    }));
    const history = Array.isArray(item.history) ? item.history.slice(0, 2) : [];
    card.appendChild(detailList(`最近版本（${history.length}）`, history, (revision, target) => {
      const action = typeof revision.action === 'string' ? revision.action : '动作未注明';
      const actor = typeof revision.actor === 'string' ? revision.actor : '来源未注明';
      const at = typeof revision.at === 'string' ? revision.at : '时间未记录';
      target.appendChild(node('b', '', `版本 ${revision.revision} · ${action} · ${actor} · ${at}`));
      if (typeof revision.summary === 'string' && revision.summary) target.appendChild(node('span', '', `：${revision.summary}`));
    }));
    return card;
  }
  function paintGrowth() {
    if (!growthHost || !growthCount) return;
    growthHost.replaceChildren();
    if (growthReadState !== 'ready') { growthCount.textContent = growthReadState; return; }
    const query = (growthFilter?.value || '').trim().toLocaleLowerCase();
    const kind = growthKind?.value || 'all';
    const filtered = growthItems.filter(item => {
      const kindMatch = kind === 'all' || (kind === 'other' ? !Object.hasOwn(kindLabels, item.kind) : item.kind === kind);
      const textMatch = !query || `${item.summary || ''} ${kindLabels[item.kind] || ''} ${stateLabels[item.state] || ''}`.toLocaleLowerCase().includes(query);
      return kindMatch && textMatch;
    });
    if (!growthItems.length) { growthCount.textContent = '主人会话当前没有可核实的成长记录。'; return; }
    growthCount.textContent = filtered.length === growthItems.length
      ? `显示 ${growthItems.length} 条当前记录 · 最多40条`
      : `筛选结果 ${filtered.length} 条 · 当前读取 ${growthItems.length} 条`;
    if (!filtered.length) { growthHost.appendChild(node('p', 'empty-state', '当前筛选没有匹配记录。')); return; }
    filtered.forEach(item => growthHost.appendChild(renderGrowthCard(item)));
  }
  function setGrowthError(error) {
    const status = Number(error?.status || 0);
    if (status === 404) growthReadState = '当前主人会话绑定不可用；没有显示其它来源记录。';
    else if (status === 400) growthReadState = '成长记录请求参数未被接受；当前没有可展示结果。';
    else if (status === 403) growthReadState = '登录或主人会话授权已失效。';
    else growthReadState = '主人会话成长记录读取失败；这不代表记录为空。';
    paintGrowth();
  }
  async function loadOwnerGrowth() {
    if (!growthHost || typeof window.companionRequest !== 'function') {
      growthReadState = '认证读取入口不可用；未显示本地样例。';
      paintGrowth();
      return;
    }
    try {
      const response = await window.companionRequest('/api/growth?route=owner');
      if (!response || !['ok', 'empty'].includes(response.status) || !Array.isArray(response.items)) {
        setGrowthError({ status: 503 });
        return;
      }
      if (response.items.some(item => !item || typeof item.candidate_id !== 'string' || typeof item.summary !== 'string' || typeof item.kind !== 'string' || typeof item.state !== 'string')) {
        setGrowthError({ status: 503 });
        return;
      }
      growthItems = response.items;
      growthReadState = 'ready';
      paintGrowth();
    } catch (error) { setGrowthError(error); }
  }
  growthFilter?.addEventListener('input', paintGrowth);
  growthKind?.addEventListener('change', paintGrowth);
  void loadOwnerGrowth();

  selectPage('night');
  selectMemoryTab('memories');
})();
