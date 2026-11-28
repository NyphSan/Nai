const API = '/api/learning-home';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function safeList(value) { return Array.isArray(value) ? value : []; }

function labelLearningEvidence(confirmation) {
  const status = typeof confirmation === 'string' ? confirmation : confirmation?.status;
  const labels = {
    confirmed_new: '有新颖性依据',
    saved_unverified: '已保存，新增程度未核',
    review: '复习：未确认有新收获'
  };
  return labels[status] || '学习状态未核';
}

function labelOrigin(origin) {
  if (origin?.label) return origin.label;
  return ({
    self_reading: '奈自主阅读',
    self_exploration: '奈自主探索',
    owner_desktop: '主人本地桌面经历',
    qq_chat: '来自 QQ 聊天',
    tool_task: '来自工具任务',
    unknown: '来源尚未核实'
  })[origin?.type] || '来源尚未核实';
}

function labelAction(action) {
  const kind = action?.category || action?.kind || action?.type || action?.action || '';
  const labels = {
    discovery: '发现资料', link_discovery: '发现资料', agenda_follow_up_discovery: '发现资料',
    read: '阅读材料', reading: '阅读材料',
    review: '复习', revisit: '复习',
    follow_up: '继续查阅', agenda_follow_up: '继续查阅',
    retrieved: '取回记录（不代表采用）',
    planned: '后续学习计划',
    no_learning: '本次未形成新收获'
  };
  return labels[kind] || action?.label || '学习相关行动';
}

function isPlannedAction(action) {
  return action?.planned === true || action?.category === 'planned' || (['planned', 'ready', 'queued', 'pending'].includes(action?.activity_status || action?.status) && action?.actual !== true);
}

function labelLaterUse(value) {
  const labels = {
    retrieved: '已检索到（尚未证明使用）',
    prompt_assembled: '已装入提示（尚未证明使用）',
    applied: '答复有实际采用证据',
    no_opportunity: '尚未有合适机会',
    opportunity_not_seen: '尚未观察到后续使用',
    unknown: '使用状态未知'
  };
  return labels[value] || value || '使用状态未知';
}

function shanghaiDay(date = new Date()) {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(date);
}

function shanghaiTime(value) {
  if (typeof value !== 'string' || !value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(date);
}

function applicabilityText(value) {
  if (!value || typeof value !== 'object') return typeof value === 'string' ? value : '';
  const parts = [];
  if (safeList(value.speaker_ids).length) parts.push('当前发言者');
  const scenes = safeList(value.scenes).map((scene) => {
    const normalized = String(scene).toLowerCase();
    if (['private', 'dm', '私聊'].includes(normalized)) return '私聊';
    if (['group', '群聊'].includes(normalized)) return '群聊';
    return '';
  }).filter(Boolean);
  if (scenes.length) parts.push([...new Set(scenes)].join(' / '));
  const terms = safeList(value.trigger_terms).filter((term) => typeof term === 'string' && term.trim());
  if (terms.length) parts.push(`相关线索：${terms.join('、')}`);
  return parts.join('；');
}

function makeDetailList(title, entries, renderEntry) {
  const section = el('div', 'row');
  section.append(el('strong', 'row-title', title));
  const list = el('div', 'rows');
  if (!entries.length) list.append(el('div', 'row-help', '暂无记录'));
  entries.forEach((entry) => list.append(renderEntry(entry)));
  section.append(list);
  return section;
}

function sourceNode(source) {
  const line = el('div', 'row-help');
  const when = source.at ? ` · ${source.at}` : '';
  line.textContent = `${source.status ? `${source.status} · ` : ''}${source.id || '来源记录'}${when}${source.excerpt ? ` · ${source.excerpt}` : ''}`;
  if (typeof source.url === 'string') {
    try {
      const url = new URL(source.url);
      if (url.protocol === 'https:' && !url.username && !url.password) {
        const link = el('a', '', source.title || url.hostname);
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        line.append(el('span', '', ' · '), link);
      }
    } catch {}
  }
  return line;
}

function questionStateLabel(state) {
  return ({ open: '仍未解', partial: '已有部分结论，仍未解完', answered: '已有有据结论', put_aside: '暂时放下', unknown: '状态待核' })[state] || '状态待核';
}

function questionSourceLabel(source, routeKind) {
  if (source?.kind === 'exploration' || source?.source_type === 'exploration') return '奈的自主探索';
  if (source?.kind === 'agenda_result' && source?.source_type === 'public_read') return '奈的主动阅读';
  if (source?.kind === 'daily_attempt' && source?.source_type === 'public_read') return '每日阅读';
  if (source?.source_type === 'chat' || source?.source_type === 'conversation') {
    return routeKind === 'group' ? 'QQ 群聊' : routeKind === 'private' ? 'QQ 私聊' : 'QQ 聊天';
  }
  if (source?.source_type === 'tool_result') return '工具任务';
  if (source?.source_type === 'desktop') return '本地桌面经历';
  return ({ experience_event: '已核验经历事件' })[source?.kind] || '来源类型待核';
}

function questionEvidenceRoleLabel(role) {
  return ({ interest_basis: '在意依据', question_basis: '疑问依据' })[role] || '依据角色待核';
}

function safeHttpsLink(value) {
  if (typeof value !== 'string') return null;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && !url.username && !url.password ? url : null;
  } catch { return null; }
}

function questionFollowupActionMatches(question, action) {
  if (!action || action.route !== question.route || action.question_id !== question.question_id
      || action.question_revision !== question.revision || action.action_kind !== 'link_discovery'
      || !['own_question_search', 'own_question_material', 'agenda_follow_up_discovery', 'agenda_entity_follow_up', 'daily_entity_follow_up'].includes(action.source_kind)
      || action.status !== 'no_learning' || !Number.isInteger(action.attempt_count) || action.attempt_count < 1
      || typeof action.started_at !== 'string' || !action.started_at
      || !action.last_result || typeof action.last_result !== 'object'
      || action.last_result.status !== 'no_learning') return false;
  return true;
}

function questionReadFailureMatches(question, action) {
  const sha = action?.last_result?.source_sha256;
  return Boolean(action && action.route === question.route
    && action.question_id === question.question_id
    && action.question_revision === question.revision
    && ['own_question_lead', 'own_question_material', 'agenda_follow_up', 'agenda_entity_review'].includes(action.source_kind)
    && action.action_kind === 'public_read'
    && action.status === 'retryable'
    && Number.isInteger(action.attempt_count) && action.attempt_count > 0
    && typeof action.started_at === 'string' && action.started_at
    && action.last_result?.status === 'failed'
    && action.last_result?.reason === 'model_execution_failed'
    && action.last_result?.source === action.url
    && action.last_result?.question_id === action.question_id
    && action.last_result?.question_revision === action.question_revision
    && typeof sha === 'string' && /^[a-f0-9]{64}$/.test(sha)
    && safeHttpsLink(action.url));
}

function renderQuestionReadFailure(action) {
  const row = el('div', 'row');
  const when = action.activity_at || action.updated_at;
  row.append(el('div', 'row-help', `本次尝试：${when ? shanghaiTime(when) : '时间待核'}；正文已取得`));
  row.append(el('div', 'row-help', `读取来源 SHA ${action.last_result.source_sha256.slice(0, 12)}`));
  row.append(el('div', 'row-help', '随后模型判读失败（model_execution_failed）；这不是学习结论，也没有把失败写成新知识。'));
  row.append(el('div', 'row-help', '行动当前可重试（retryable）；尚未核实后续是否重试。'));
  const url = safeHttpsLink(action.url);
  if (url) {
    const line = el('div', 'row-help');
    line.append(document.createTextNode('已读正文：'));
    const link = el('a', '', url.hostname + url.pathname);
    link.href = url.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    line.append(link);
    row.append(line);
  }
  if (action.agenda_id) row.append(el('div', 'row-help', `执行记录：${action.agenda_id}`));
  return row;
}

function questionAttemptHistoryMatches(question, action, attempt) {
  return Boolean(action && attempt
    && action.route === question.route
    && action.question_id === question.question_id
    && action.question_revision === question.revision
    && ['own_question_lead', 'own_question_material', 'agenda_follow_up', 'agenda_entity_review'].includes(action.source_kind)
    && action.action_kind === 'public_read'
    && attempt.action_kind === 'public_read'
    && attempt.question_id === question.question_id
    && attempt.question_revision === question.revision
    && attempt.source === action.url
    && safeHttpsLink(attempt.source)
    && Number.isInteger(attempt.attempt_no) && attempt.attempt_no > 0
    && (attempt.trigger_id === null || (typeof attempt.trigger_id === 'string' && attempt.trigger_id))
    && (attempt.started_at === null || (typeof attempt.started_at === 'string' && attempt.started_at))
    && typeof attempt.result_hash === 'string' && /^[a-f0-9]{64}$/.test(attempt.result_hash)
    && typeof attempt.summary_hash === 'string' && /^[a-f0-9]{64}$/.test(attempt.summary_hash)
    && typeof attempt.completed_at === 'string' && attempt.completed_at
    && (attempt.source_sha256 === null || (typeof attempt.source_sha256 === 'string' && /^[a-f0-9]{64}$/.test(attempt.source_sha256))));
}

function renderQuestionAttempt(action, attempt) {
  const row = el('div', 'row');
  const when = attempt.completed_at ? shanghaiTime(attempt.completed_at) : '时间待核';
  row.append(el('div', 'row-help', `第 ${attempt.attempt_no} 次尝试记录：${when} · ${attempt.status}`));
  if (attempt.source_sha256) row.append(el('div', 'row-help', `正文来源 SHA ${attempt.source_sha256.slice(0, 12)}`));
  if (attempt.status === 'failed' && attempt.reason === 'model_execution_failed') {
    row.append(el('div', 'row-help', attempt.source_sha256
      ? '正文已取得，随后模型判读失败；这不是学习结论。'
      : '模型判读失败；没有经核实的正文读取凭据。'));
    if (attempt.model_failure?.category) row.append(el('div', 'row-help', `安全错误类别：${attempt.model_failure.category}${attempt.model_failure.phase ? ` · 阶段 ${attempt.model_failure.phase}` : ''}`));
  } else if (attempt.status === 'learned') {
    row.append(el('div', 'row-help', '该次行动返回 learned；这里仅保留执行轨迹，不据此新增或改写问题结论。'));
  } else if (attempt.status === 'no_learning') {
    row.append(el('div', 'row-help', '该次行动未形成新学习结果；问题仍按独立问题记录显示。'));
  } else if (attempt.reason) {
    row.append(el('div', 'row-help', `行动原因：${attempt.reason}`));
  }
  const url = safeHttpsLink(attempt.source);
  if (url) {
    const line = el('div', 'row-help');
    line.append(document.createTextNode('尝试来源：'));
    const link = el('a', '', url.hostname + url.pathname);
    link.href = url.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    line.append(link);
    row.append(line);
  }
  row.append(el('div', 'row-help', `结果指针 ${attempt.result_hash.slice(0, 12)} · 尝试 ${attempt.attempt_no} · 触发 ${attempt.trigger_id || '未记录'}`));
  if (action.agenda_id) row.append(el('div', 'row-help', `执行记录：${action.agenda_id}`));
  return row;
}

function questionFollowupStopReason(action) {
  const code = action?.last_result?.next_source_error;
  if (code === 'no_locally_matching_directory_link') {
    return `未找到可匹配的后续目录链接（${code}）；本次只完成目录查找，没有读取新正文。`;
  }
  return typeof code === 'string' && code
    ? `停止原因待解释：${code}`
    : '这次行动没有记录可核实的停止原因。';
}

function renderQuestionFollowup(action) {
  const row = el('div', 'row-help');
  const when = action.activity_at || action.updated_at;
  row.append(el('div', 'row-help', `实际续查：${when ? shanghaiTime(when) : '发生时间待核'}`));
  row.append(el('div', 'row-help', `行动：查找目录（未读取正文） · ${action.status}`));
  const url = safeHttpsLink(action.url);
  if (url) {
    const line = el('div', 'row-help');
    line.append(document.createTextNode('查找目录：'));
    const link = el('a', '', url.hostname + url.pathname);
    link.href = url.href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    line.append(link);
    row.append(line);
  } else row.append(el('div', 'row-help', '查找目录：链接不可用或未提供。'));
  row.append(el('div', 'row-help', `停止原因：${questionFollowupStopReason(action)}`));
  if (action.agenda_id) row.append(el('div', 'row-help', `执行记录：${action.agenda_id}`));
  return row;
}

function renderQuestion(question, actions = []) {
  const article = el('article', 'row');
  const head = el('div', 'row-head');
  head.append(el('strong', 'row-title', question.question || '（问题内容未记录）'));
  head.append(el('span', 'state', questionStateLabel(question.state)));
  article.append(head);
  if (question.why_care) article.append(el('p', 'row-help', `为什么在意：${question.why_care}`));
  const first = question.first_occurred_at ? shanghaiTime(question.first_occurred_at) : '来源日期未知';
  const registered = question.registered_at ? shanghaiTime(question.registered_at) : '纳入日期未记录';
  article.append(el('div', 'row-help', `最早来源：${first} · 纳入问题清单：${registered}`));
  article.append(el('div', 'row-help', question.last_progress_at
    ? `最近一次已记入问题的进展：${shanghaiTime(question.last_progress_at)}`
    : '尚无真实续查记录；登记时间不表示今天新产生兴趣，读取页面也不算续查。'));

  const actualFollowups = safeList(actions).filter((action) => questionFollowupActionMatches(question, action));
  const followupSection = el('div', 'row');
  followupSection.append(el('strong', 'row-title', `实际续查记录（${actualFollowups.length}）`));
  if (!actualFollowups.length) followupSection.append(el('div', 'row-help', '暂无可核实的已执行续查。'));
  actualFollowups.forEach((action) => followupSection.append(renderQuestionFollowup(action)));
  article.append(followupSection);

  const readAttempts = [];
  const readAttemptsSeen = new Set();
  let unverifiedAttemptHistory = question.attempt_history_status === 'unverified';
  safeList(question.attempt_history).forEach((record) => {
    const action = record;
    const attempt = record?.attempt;
    if (!questionAttemptHistoryMatches(question, action, attempt)) { unverifiedAttemptHistory = true; return; }
    const identity = `${attempt.attempt_no}\u0000${attempt.trigger_id ?? ''}\u0000${attempt.result_hash}`;
    if (readAttemptsSeen.has(identity)) { unverifiedAttemptHistory = true; return; }
    readAttemptsSeen.add(identity);
    readAttempts.push({ action, attempt });
  });
  const currentFailureAgendaIds = new Set();
  safeList(question.current_read_failures).forEach((action) => {
    if (!questionReadFailureMatches(question, action)) { unverifiedAttemptHistory = true; return; }
    if (typeof action.agenda_id === 'string') currentFailureAgendaIds.add(action.agenda_id);
    const alreadyInHistory = readAttempts.some(({ attempt }) => attempt
      && attempt.attempt_no === action.attempt_count
      && attempt.trigger_id === (action.last_trigger_id ?? null)
      && attempt.result_hash === action.result_hash);
    if (alreadyInHistory) return;
    const identity = 'current:' + (action.agenda_id || '') + ':' + (action.updated_at || '') + ':' + (action.last_result.source_sha256 || '');
    if (readAttemptsSeen.has(identity)) return;
    readAttemptsSeen.add(identity);
    readAttempts.push({ action, attempt: null });
  });
  safeList(actions).forEach((action) => {
    if (action?.route !== question.route || action?.question_id !== question.question_id
        || action?.question_revision !== question.revision || action?.action_kind !== 'public_read') return;
    // Older agenda rows have no history column. Keep the independently bound
    // current failure visible until its producer starts emitting history.
    if (!safeList(action.attempt_history).length && questionReadFailureMatches(question, action)) {
      if (typeof action.agenda_id === 'string' && currentFailureAgendaIds.has(action.agenda_id)) return;
      const resultHash = action.result_hash || action.last_result?.event_hash || '';
      const identity = `${action.attempt_count}\u0000${action.last_trigger_id || ''}\u0000${resultHash}`;
      if (!readAttemptsSeen.has(identity)) {
        readAttemptsSeen.add(identity);
        readAttempts.push({ action, attempt: null });
      }
    }
  });
  readAttempts.sort((left, right) => String(left.attempt?.completed_at || left.action.updated_at || '').localeCompare(String(right.attempt?.completed_at || right.action.updated_at || '')));
  const readFailureSection = el('div', 'row');
  readFailureSection.append(el('strong', 'row-title', `公开阅读尝试记录（${readAttempts.length}）`));
  if (unverifiedAttemptHistory) readFailureSection.append(el('div', 'row-help', '有尝试历史未通过绑定校验，暂不展示；这不影响其他已核实记录。'));
  if (!readAttempts.length) readFailureSection.append(el('div', 'row-help', '暂无可核实的公开阅读尝试记录。'));
  readAttempts.forEach(({ action, attempt }) => readFailureSection.append(attempt
    ? renderQuestionAttempt(action, attempt)
    : renderQuestionReadFailure(action)));
  article.append(readFailureSection);

  const refs = safeList(question.sources);
  if (refs.length) {
    const details = el('details', 'row');
    const origins = [...new Set(refs.map((source) => questionSourceLabel(source, question.route_kind)))];
    details.append(el('summary', 'row-title', `原始来源依据（${refs.length}）· ${origins.join('、')}`));
    refs.forEach((source) => {
      const parts = [questionEvidenceRoleLabel(source.evidence_role), questionSourceLabel(source, question.route_kind)];
      if (source.kind === 'daily_attempt') {
        parts.push(`原日期 ${source.day}`, `第 ${source.attempt_no} 次`, `完成于 ${shanghaiTime(source.occurred_at)}`);
      } else {
        parts.push(source.event_id || '原记录编号', source.occurred_at ? shanghaiTime(source.occurred_at) : '时间未知');
      }
      if (source.source_hash) parts.push(`SHA ${source.source_hash.slice(0, 12)}`);
      if (source.kind === 'agenda_result' && source.evidence_origin === 'internal_decision') parts.push('同次阅读决定');
      else if (source.kind === 'agenda_result' && source.evidence_origin === 'agenda_follow_up') parts.push('同次续查问题依据');
      else if (source.kind === 'daily_attempt' && source.evidence_origin === 'internal_decision') parts.push('同次每日决定');
      else if (source.kind === 'daily_attempt' && source.evidence_origin === 'daily_follow_up') parts.push('同次问题依据');
      else if (source.evidence_origin === 'internal_decision') parts.push('内部决定依据（未发言）');
      else if (source.evidence_origin === 'accepted_reply') parts.push('已发出答复依据');
      else if (source.outcome === 'silent') parts.push('本回合未发言');
      if (source.result_hash) parts.push(`阅读结果 SHA ${source.result_hash.slice(0, 12)}`);
      if (source.proof_ref) parts.push(`依据指针 ${source.proof_ref}`);
      details.append(el('div', 'row-help', parts.join(' · ')));
    });
    article.append(details);
  } else article.append(el('div', 'row-help', '原始来源指针缺失，来源依据待核。'));

  const materials = safeList(question.materials);
  const materialSection = el('div', 'row');
  materialSection.append(el('strong', 'row-title', `已写回问题的材料（${materials.length}）`));
  if (!materials.length) materialSection.append(el('div', 'row-help', '尚无已写回问题记录的材料。'));
  materials.forEach((material) => {
    const line = el('div', 'row-help');
    const parts = [material.status || '已记录'];
    if (material.daily_attempt_id) parts.push(`每日尝试 ${material.daily_attempt_id}`);
    if (material.sha256) parts.push(`SHA ${material.sha256.slice(0, 12)}`);
    if (material.occurred_at) parts.push(shanghaiTime(material.occurred_at));
    line.append(document.createTextNode(parts.join(' · ')));
    const url = safeHttpsLink(material.url);
    if (url) {
      line.append(document.createTextNode(' · '));
      const link = el('a', '', url.hostname);
      link.href = url.href;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      line.append(link);
    }
    materialSection.append(line);
  });
  article.append(materialSection);

  const findings = safeList(question.findings);
  const findingSection = el('div', 'row');
  findingSection.append(el('strong', 'row-title', '有据进展与未解部分'));
  if (!findings.length) findingSection.append(el('div', 'row-help', '尚无已核实的结论记录。'));
  findings.forEach((finding) => {
    if (typeof finding === 'string') {
      findingSection.append(el('div', 'row-help', finding));
      return;
    }
    if (finding?.text) findingSection.append(el('div', 'row-help', `结论：${finding.text}`));
    if (finding?.basis) findingSection.append(el('div', 'row-help', `依据：${finding.basis}`));
    if (finding?.unresolved) findingSection.append(el('div', 'row-help', `仍未解：${finding.unresolved}`));
    const proof = [finding?.result_status, finding?.agenda_id, finding?.source_hash ? `材料 SHA ${finding.source_hash.slice(0, 12)}` : ''].filter(Boolean);
    if (proof.length) findingSection.append(el('div', 'row-help', `核验指针：${proof.join(' · ')}`));
  });
  if (question.unknown) findingSection.append(el('div', 'row-help', `当前未解：${question.unknown}`));
  article.append(findingSection);
  return article;
}

function renderQuestions(data, host) {
  host.replaceChildren();
  const coverage = data?.question_coverage || { status: 'unavailable' };
  const questions = safeList(data?.questions);
  const actions = safeList(data?.actions);
  if (coverage.status === 'unavailable' || coverage.status === 'partial') {
    host.append(el('div', 'row-help', `${questions.length ? `可显示 ${questions.length} 条已读问题；` : ''}部分问题来源暂不可读，当前列表不能证明没有其他问题。`));
  } else if (!questions.length) {
    host.append(el('div', 'row-help', '当前没有可显示的已登记问题。'));
  }
  questions.forEach((question) => host.append(renderQuestion(question, actions)));
}

function useNode(use, candidateRevision) {
  const line = el('div', 'row-help');
  const version = use.revision ? ` · 版本 ${use.revision}` : '';
  const run = use.run_id ? ` · 回合 ${use.run_id}` : '';
  const receipt = use.receipt_id ? ` · 回执 ${use.receipt_id}` : '';
  const confirmed = use.confirmed_applied === true || (use.stage === 'accepted_reply' && use.outcome === 'applied' && typeof use.receipt_id === 'string' && use.receipt_id && Number.isInteger(use.revision) && use.revision === candidateRevision);
  const status = use.status === 'applied' && !confirmed ? 'unknown' : use.status;
  line.textContent = `${confirmed ? '答复有实际采用证据' : labelLaterUse(status)}${version}${run}${receipt}${use.basis ? ` · 依据：${use.basis}` : ''}${use.excerpt ? ` · ${use.excerpt}` : ''}`;
  return line;
}

function renderItem(item, onEdit, { duplicateReceipt = false } = {}) {
  const article = el('article', 'row');
  const head = el('div', 'row-head');
  const title = el('strong', 'row-title', item.summary || '（没有摘要）');
  const evidence = el('span', 'state', labelLearningEvidence(item.confirmation));
  head.append(title, evidence);
  if (duplicateReceipt) head.append(el('span', 'state', '重复回执'));
  article.append(head);
  article.append(el('div', 'row-help', `来源：${labelOrigin(item.origin)}${item.route_label ? ` · ${item.route_label}` : ''}`));
  if (item.created_at) article.append(el('div', 'row-help', `记录时间：${shanghaiTime(item.created_at)}`));
  if (item.confirmation?.reason) article.append(el('p', 'row-help', `新增程度依据：${item.confirmation.reason}`));
  if (item.revision !== undefined && item.revision !== null) article.append(el('div', 'row-help', `版本 ${item.revision}`));
  if (item.reason) article.append(el('p', 'row-help', `缘由：${item.reason}`));
  const applicability = applicabilityText(item.applicability);
  if (applicability) article.append(el('p', 'row-help', `适用对象/场景：${applicability}`));
  article.append(makeDetailList('出处与证据', safeList(item.sources), sourceNode));
  const history = safeList(item.history);
  if (history.length) {
    const revisions = el('details', 'row');
    revisions.append(el('summary', 'row-title', `查看 ${history.length} 条修订历史`));
    history.forEach((entry) => revisions.append(el('div', 'row-help', `版本 ${entry.revision ?? '未知'} · ${entry.action || '状态更新'}${entry.actor ? ` · ${entry.actor}` : ''}${entry.at ? ` · ${shanghaiTime(entry.at)}` : ''}${entry.summary ? ` · ${entry.summary}` : ''}`)));
    article.append(revisions);
  }
  article.append(makeDetailList('后来使用情况', safeList(item.later_use), (use) => useNode(use, item.revision)));
  const useSummary = item.later_use_status;
  if (useSummary?.status === 'applied_with_receipt') article.append(el('div', 'row-help', `同版本已接受答复采用 · 版本 ${useSummary.revision ?? '未知'} · 回执 ${useSummary.receipt_id || '未记录'}`));
  else if (useSummary?.status === 'not_confirmed') article.append(el('div', 'row-help', `有检索或准备记录，尚无同版本已接受采用回执${useSummary.reason ? ` · ${useSummary.reason}` : ''}`));
  else if (useSummary?.status === 'not_observed') article.append(el('div', 'row-help', '尚未观察到同版本的已接受采用回执。'));
  const canEdit = (item.correctable !== false && typeof item.route === 'string' && item.route && typeof item.candidate_id === 'string' && item.candidate_id && Number.isInteger(item.revision))
    || (item.correctable === true && item.correction?.kind === 'owner_experience' && item.correction.scope === 'owner_desktop' && typeof item.correction.source_id === 'string' && item.correction.source_id && Number.isInteger(item.correction.revision));
  if (canEdit) {
    const edit = el('button', 'btn small', '纠正这条');
    edit.type = 'button';
    edit.addEventListener('click', () => onEdit(item, article));
    article.append(edit);
  }
  return article;
}

function renderTool(group, onEdit) {
  const row = el('div', 'row');
  const title = group.title || group.label || group.category || group.summary || group.tool || '工具活动';
  const outcomes = Number.isFinite(group.unique_result_count) ? ` · 去重结果 ${group.unique_result_count} 项` : '';
  const unknown = Number.isFinite(group.unknown_result_count) && group.unknown_result_count > 0 ? ` · 结果数未知 ${group.unknown_result_count} 条记录` : '';
  const receipts = Number.isFinite(group.receipt_count) ? ` · 回执 ${group.receipt_count} 次` : '';
  row.append(el('strong', 'row-title', title), el('div', 'row-help', `${outcomes}${unknown}${receipts}`.replace(/^ · /, '') || '工具经历汇总'));
  const recordIds = safeList(group.record_ids);
  const duplicateGroups = safeList(group.duplicate_groups);
  const items = safeList(group.items);
  if (items.length) {
    const disclosure = el('details', 'row');
    disclosure.append(el('summary', 'row-title', `查看 ${items.length} 条原始记录`));
    if (group.is_activity_summary_only) disclosure.append(el('div', 'row-help', '这是工具活动汇总；下方仍逐条保留原候选记录。'));
    if (recordIds.length) disclosure.append(el('div', 'row-help', `关联记录：${recordIds.join('、')}`));
    if (duplicateGroups.length) disclosure.append(el('div', 'row-help', `已识别 ${duplicateGroups.length} 组可靠重复回执；原始条目仍全部保留。`));
    const list = el('div', 'rows');
    const duplicateRecordIds = new Set(duplicateGroups.flatMap((duplicate) => safeList(duplicate.record_ids)));
    items.forEach((item) => list.append(renderItem(item, onEdit, { duplicateReceipt: duplicateRecordIds.has(item.candidate_id) })));
    disclosure.append(list);
    row.append(disclosure);
  }
  return row;
}

function makeEditor(item, parent, request, refresh, { clock = () => new Date(), selectedDay = () => shanghaiDay(clock()) } = {}) {
  parent.querySelector('[data-lh-editor]')?.remove();
  const experienceCorrection = item.correctable === true && item.correction?.kind === 'owner_experience'
    && item.correction.scope === 'owner_desktop'
    && typeof item.correction.source_id === 'string' && item.correction.source_id
    && Number.isInteger(item.correction.revision);
  const growthCorrection = !experienceCorrection && item.correctable !== false
    && typeof item.route === 'string' && item.route
    && typeof item.candidate_id === 'string' && item.candidate_id
    && Number.isInteger(item.revision);
  if (!experienceCorrection && !growthCorrection) return;
  const box = el('div', 'row');
  box.dataset.lhEditor = '';
  const correctionRevision = experienceCorrection ? item.correction.revision : item.revision;
  box.append(el('div', 'row-help', `原摘要（版本 ${correctionRevision}）：${item.summary || ''}`));
  const label = el('label', 'field-label', '修订摘要');
  const input = el('textarea', 'control');
  input.value = item.summary || '';
  input.maxLength = experienceCorrection ? 500 : 4000;
  label.append(input);
  let termsLabel = null, terms = null;
  if (growthCorrection) {
    termsLabel = el('label', 'field-label', '触发词（逗号分隔，可留空）');
    terms = el('input', 'control');
    terms.type = 'text';
    terms.value = safeList(item.trigger_terms || item.applicability?.trigger_terms).join(', ');
    termsLabel.append(terms);
  }
  const actions = el('div', 'toolbar-actions');
  const save = el('button', 'btn primary small', '保存并读回');
  const cancel = el('button', 'btn small', '取消');
  save.type = cancel.type = 'button';
  const status = el('div', 'row-help');
  cancel.addEventListener('click', () => box.remove());
  save.addEventListener('click', async () => {
    const summary = input.value.trim();
    if (!summary) { status.textContent = '摘要不能为空。'; return; }
    if (experienceCorrection && summary.length > 500) { status.textContent = '本地经历纠正最多 500 字。'; return; }
    save.disabled = true;
    status.textContent = experienceCorrection ? '正在记下纠正，并核对个人首页今日读回…' : '正在保存并读取新版本…';
    let writeAccepted = false;
    try {
      if (experienceCorrection) {
        const result = await request('/api/experience-correction', {
          method: 'POST',
          body: { scope: 'owner_desktop', source_id: item.correction.source_id, revision: item.correction.revision, summary }
        });
        writeAccepted = true;
        const receipt = result?.correction || result || {};
        const sourceId = receipt.source_id || receipt.new_source_id;
        const revision = receipt.revision;
        let todayReadBack = false;
        if (typeof sourceId === 'string' && sourceId && Number.isInteger(revision)) {
          const today = shanghaiDay(clock());
          const data = await request(`${API}?day=${encodeURIComponent(today)}`);
          todayReadBack = safeList(data.items).some((entry) => {
            const desktopKind = entry.route_kind === 'owner_desktop' || entry.source_kind === 'owner_desktop' || entry.source_type === 'owner_desktop';
            const desktopScope = entry.correction?.scope === 'owner_desktop' || entry.source_kind === 'owner_desktop' || entry.source_type === 'owner_desktop';
            return entry.route === null && desktopKind && desktopScope && entry.source_id === sourceId && entry.revision === revision;
          });
        }
        await refresh();
        status.textContent = todayReadBack
          ? `更正已记入今日${selectedDay() !== shanghaiDay(clock()) ? '；当前仍显示所选历史日期' : ''}。`
          : '更正请求已返回，但个人首页今日读回未找到对应来源与版本；未确认写回。';
      } else {
        const result = await request(API, {
          method: 'POST',
          body: {
            route: item.route,
            candidate_id: item.candidate_id,
            revision: item.revision,
            action: 'modify',
            summary,
            trigger_terms: terms.value.split(',').map((term) => term.trim()).filter(Boolean)
          }
        });
        writeAccepted = true;
        const candidateId = result?.candidate_id || result?.cid;
        const revision = result?.revision;
        const created = typeof item.created_at === 'string' ? new Date(item.created_at) : null;
        const originalDay = created && Number.isFinite(created.getTime()) ? shanghaiDay(created) : selectedDay();
        let originalReadBack = false;
        if (typeof candidateId === 'string' && Number.isInteger(revision)) {
          const original = await request(`${API}?route=${encodeURIComponent(item.route)}&day=${encodeURIComponent(originalDay)}`);
          const rows = [
            ...safeList(original.items),
            ...safeList(original.tool_groups).flatMap((group) => safeList(group?.items))
          ];
          originalReadBack = rows.some((entry) => entry.candidate_id === candidateId
            && entry.revision === revision
            && entry.summary === summary
            && (typeof entry.route !== 'string' || entry.route === item.route));
        }
        await refresh();
        status.textContent = originalReadBack
          ? '已保存；原范围已读回指定版本，个人学习首页已刷新。'
          : '已保存，但原范围读回未确认；旧版本不能再次提交，请重新读取后核对。';
      }
    } catch (error) {
      status.textContent = writeAccepted
        ? (experienceCorrection ? '纠正已提交，但对应版本读回未确认；请在个人首页重新核对。' : '已保存，但原范围读回未确认；旧版本不能再次提交，请重新读取后核对。')
        : error?.status === 409 ? '版本已被其他修改更新；请刷新后再纠正。' : `保存失败：${error?.message || error}`;
      if (!writeAccepted) save.disabled = false;
    }
  });
  actions.append(save, cancel);
  box.append(label);
  if (termsLabel) box.append(termsLabel);
  box.append(actions, status);
  parent.append(box);
  input.focus();
}

function renderAction(action) {
  const row = el('article', 'row');
  const planned = isPlannedAction(action);
  row.append(el('strong', 'row-title', `${planned ? '计划中：' : ''}${labelAction(action)}`));
  if (action.at || action.activity_at || action.occurred_at) row.append(el('div', 'row-help', `时间：${shanghaiTime(action.at || action.activity_at || action.occurred_at)}`));
  const result = action.result || action.last_result;
  const detail = typeof result === 'string' ? result : result?.summary || result?.reason || result?.outcome || result?.status;
  if (action.question || action.summary || detail) row.append(el('div', 'row-help', action.summary || action.question || detail));
  if (detail && (action.summary || action.question)) row.append(el('div', 'row-help', `结果：${detail}`));
  const status = action.activity_status || action.status;
  if (status) row.append(el('div', 'row-help', planned ? `尚未执行 · ${status}` : `记录状态：${status}`));
  const actionOrigin = action.origin || { type: action.origin_type, label: action.origin_label };
  let originText = labelOrigin(actionOrigin);
  if (actionOrigin.type === 'own_question') {
    const sourceKinds = [...new Set(safeList(action.origin_sources).map((source) => questionSourceLabel(source, action.route_kind)))];
    if (sourceKinds.length) originText += ` · 原始来源：${sourceKinds.join('、')}`;
    row.append(el('div', 'row-help', `来源：${originText}${action.route_label ? ` · 执行范围：${action.route_label}` : ''}`));
  } else {
    row.append(el('div', 'row-help', `来源：${originText}${action.route_label ? ` · ${action.route_label}` : ''}`));
  }
  const source = action.source || { url: action.url, id: action.source_id, excerpt: action.source_excerpt };
  if (action.agenda_id || action.item_id || action.source_hash) row.append(el('div', 'row-help', `来源指针：${action.agenda_id || action.item_id || action.source_id || '未提供'}${action.source_hash ? ` · SHA ${action.source_hash}` : ''}`));
  if (source.url) row.append(sourceNode(source));
  return row;
}

function renderQQRoutes(host, values, onSelectQQRoute, emptyText) {
  host.replaceChildren();
  if (!values.length) { host.append(el('div', 'row-help', emptyText)); return; }
  values.forEach((entry) => {
    const row = el('div', 'row');
    const label = entry.label || entry.name || 'QQ 会话';
    row.append(el('strong', 'row-title', label));
    row.append(el('div', 'row-help', '已绑定的 QQ 配置范围'));
    const open = el('button', 'btn small', '打开 QQ 渠道设置');
    open.type = 'button';
    const route = entry.route || entry.key;
    open.disabled = typeof route !== 'string' || !route || typeof onSelectQQRoute !== 'function';
    if (!open.disabled) open.addEventListener('click', () => onSelectQQRoute({ route }));
    row.append(open);
    host.append(row);
  });
}

function coverageText(coverage) {
  if (!coverage || typeof coverage !== 'object') return '';
  const parts = [];
  for (const key of ['bound', 'read']) {
    const value = coverage[key];
    if (value === undefined || value === null || value === false || value === 0) continue;
    const labels = { bound: '已绑定来源', read: '已读取' };
    parts.push(`${labels[key]}${typeof value === 'number' ? ` ${value}` : value === true ? '' : ` ${value}`}`);
  }
  for (const key of ['unavailable', 'truncated']) {
    const value = coverage[key];
    if (!Array.isArray(value) || !value.length) continue;
    const labels = { unavailable: '暂不可读', truncated: '有截断' };
    const details = value.map((row) => typeof row === 'string' ? row : [row.label || row.route, row.reason].filter(Boolean).join('：')).filter(Boolean);
    parts.push(`${labels[key]} ${value.length}${details.length ? `（${details.join('；')}）` : ''}`);
  }
  const independent = coverage.independent_sources;
  if (independent && typeof independent === 'object' && !Array.isArray(independent)) {
    const labels = { owner_desktop: '桌面对话经历', exploration: '奈自主探索', self_exploration: '奈自主探索' };
    const states = { ok: '已读取', empty: '已读取，暂无记录', unavailable: '暂不可读', partial: '部分可读' };
    for (const [key, value] of Object.entries(independent)) {
      const label = labels[key];
      if (!label) continue;
      const state = typeof value === 'string' ? value : value?.status;
      parts.push(`${label}：${states[state] || '状态未核'}`);
    }
  } else if (Number.isFinite(independent) && independent > 0) parts.push(`非QQ独立来源 ${independent}`);
  else if (Array.isArray(independent) && independent.length) parts.push(`非QQ独立来源 ${independent.length}`);
  if (Array.isArray(coverage.unverifiable) && coverage.unverifiable.length) parts.push(`来源证据未核：${coverage.unverifiable.length} 个来源有历史未核项`);
  if (Array.isArray(coverage.errors) && coverage.errors.length) parts.push(`错误 ${coverage.errors.map((error) => typeof error === 'string' ? error : error.label || error.reason || '来源读取失败').join('；')}`);
  return parts.join(' · ');
}

function hasTruncation(value) {
  if (value === true) return true;
  if (typeof value === 'number') return value > 0;
  return Array.isArray(value) && value.length > 0;
}

export function initLearningHome({ host, request, onSelectQQRoute = null, clock = () => new Date(), refreshIntervalMs = 60_000 } = {}) {
  if (!host || typeof request !== 'function') throw new TypeError('initLearningHome requires host and request');
  const root = host.matches?.('[data-learning-home]') ? host : host.querySelector('[data-learning-home]');
  if (!root) throw new Error('learning home fragment not found in host');
  const dateSelect = root.querySelector('[data-lh-date]');
  const dayNode = root.querySelector('[data-lh-day]');
  const statusNode = root.querySelector('[data-lh-status]');
  const coverageNode = root.querySelector('[data-lh-coverage]');
  const questionsNode = root.querySelector('[data-lh-questions]');
  const itemsNode = root.querySelector('[data-lh-items]');
  const actionsNode = root.querySelector('[data-lh-actions]');
  const toolsNode = root.querySelector('[data-lh-tools]');
  const dailyNode = root.querySelector('[data-lh-daily]');
  const privateNode = root.querySelector('[data-lh-qq-private]');
  const groupsNode = root.querySelector('[data-lh-qq-groups]');
  let seq = 0;
  let today = shanghaiDay(clock());
  let availableDays = [today];

  function fillDays(values, selectedDay) {
    const uniqueDays = [...new Set([today, ...safeList(values).filter((value) => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value))])];
    availableDays = uniqueDays;
    dateSelect.replaceChildren();
    uniqueDays.forEach((value) => {
      const option = el('option', '', value === today ? `${value}（今天）` : value);
      option.value = value;
      dateSelect.append(option);
    });
    dateSelect.value = uniqueDays.includes(selectedDay) ? selectedDay : today;
  }

  async function load() {
    const observedToday = shanghaiDay(clock());
    if (observedToday !== today) {
      const followedToday = dateSelect.value === today;
      today = observedToday;
      if (followedToday) fillDays([today, ...availableDays], today);
    }
    const readSeq = ++seq;
    const queryDay = dateSelect.value || today;
    statusNode.className = 'notice';
    statusNode.textContent = '正在读取奈的学习记录…';
    try {
      const data = await request(`${API}?day=${encodeURIComponent(queryDay)}`);
      if (readSeq !== seq || queryDay !== (dateSelect.value || today)) return false;
      fillDays(data.days, queryDay);
      dayNode.textContent = `上海日期 ${data.day || queryDay} · 可选近七天`;
      if (questionsNode) renderQuestions(data, questionsNode);
      itemsNode.replaceChildren();
      const items = safeList(data.items);
      statusNode.textContent = data.status === 'partial'
        ? `${safeList(data.coverage?.unavailable).length ? '部分学习来源暂不可读' : '部分历史来源的证据尚未核实'}；本日可显示 ${items.length} 条记录，新增程度分别标明。`
        : items.length ? `奈的学习记录 ${items.length} 条。来源和后续使用情况分别列示。`
          : data.status === 'empty' ? '这一天没有可显示的学习成果。' : '目前没有可显示的学习成果。';
      if (hasTruncation(data.truncated) || hasTruncation(data.coverage?.truncated)) statusNode.textContent += ' 列表有截断，未显示项不代表不存在。';
      items.forEach((item) => itemsNode.append(renderItem(item, (candidate, parent) => makeEditor(candidate, parent, request, load, { clock, selectedDay: () => dateSelect.value || today }))));

      if (coverageNode) {
        const coverage = coverageText(data.coverage);
        coverageNode.textContent = coverage || (data.status === 'partial' ? '部分来源读取失败；具体缺口见各来源状态。' : '来源读取覆盖情况未提供。');
      }

      actionsNode.replaceChildren();
      const actions = safeList(data.actions);
      const completed = actions.filter((action) => !isPlannedAction(action));
      const planned = actions.filter(isPlannedAction);
      actionsNode.append(el('strong', 'row-title', '实际阅读、发现与复习'));
      if (!completed.length) actionsNode.append(el('div', 'row-help', '今日没有可核实的实际阅读或复习行动。'));
      completed.forEach((action) => actionsNode.append(renderAction(action)));
      const plannedSection = el('div', 'row');
      plannedSection.append(el('strong', 'row-title', '计划中的后续事项'));
      if (!planned.length) plannedSection.append(el('div', 'row-help', '暂无计划中的后续事项。'));
      planned.forEach((action) => plannedSection.append(renderAction(action)));
      actionsNode.append(plannedSection);

      const tools = data.tools || {};
      const qq = tools.qq || {};
      renderQQRoutes(privateNode, safeList(qq.private_chats), onSelectQQRoute, '没有已绑定的 QQ 私聊来源。');
      renderQQRoutes(groupsNode, safeList(qq.groups), onSelectQQRoute, '没有已绑定的 QQ 群聊来源。');
      toolsNode.replaceChildren();
      const groups = safeList(data.tool_groups || tools.other);
      if (!groups.length) toolsNode.append(el('div', 'row-help', '暂无其他工具经历。'));
      groups.forEach((group) => toolsNode.append(renderTool(group, (candidate, parent) => makeEditor(candidate, parent, request, load))));
      dailyNode.hidden = data.subject === 'nai';
      dailyNode.textContent = data.subject === 'nai' ? '' : `自主学习运行状态：${data.daily?.label || data.daily?.status || '未提供'}${data.daily?.reason ? ` · ${data.daily.reason}` : ''}${data.daily?.next_check_at ? ` · 下次检查 ${data.daily.next_check_at}` : ''}`;
      return true;
    } catch (error) {
      if (readSeq !== seq) return false;
      statusNode.className = 'notice error';
      statusNode.textContent = `学习记录暂不可读：${error?.message || error}`;
      if (coverageNode) coverageNode.textContent = '来源覆盖情况暂不可读。';
      if (questionsNode) {
        questionsNode.replaceChildren(el('div', 'row-help', '问题来源暂不可读；当前页面不能据此判断没有未解问题。'));
      }
      itemsNode.replaceChildren();
      actionsNode.replaceChildren();
      return false;
    }
  }

  dateSelect.addEventListener('change', load);
  fillDays([], today);
  void load();
  const refreshTimer = typeof window !== 'undefined' && Number.isInteger(refreshIntervalMs) && refreshIntervalMs >= 1000
    ? window.setInterval(() => { if (document.hidden) return; const page = root.closest?.('.page'); if (page && !page.classList.contains('active')) return; void load(); }, refreshIntervalMs) : null;
  return {
    refresh: load,
    setDay(value) { fillDays([...availableDays, value], value || today); void load(); },
    destroy() { seq += 1; if (refreshTimer !== null) window.clearInterval(refreshTimer); dateSelect.removeEventListener('change', load); }
  };
}
