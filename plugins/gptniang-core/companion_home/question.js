(() => {
  'use strict';
  const dialog = document.getElementById('questionDetail');
  const trigger = document.getElementById('focusDetail');
  if (!dialog || !trigger || !window.companionRequest) return;
  dialog.setAttribute('aria-labelledby', 'focusTitle');
  dialog.innerHTML = `
    <header><h2 id="focusTitle">奈在关注</h2><button type="button" data-close>关闭</button></header>
    <p data-question></p><h3>怎么在意起来的</h3><p data-care></p>
    <h3>后来查到哪了</h3><p data-journey></p><ul data-materials></ul><p data-progress></p>
    <section data-revisit-section hidden><h3>她后来怎么打算的</h3><ul data-revisits></ul></section>
    <h3>我留过的线索</h3><ul data-list></ul>
    <form><label for="clueText">给她留条线索</label>
      <textarea id="clueText" maxlength="600" placeholder="你想让奈留意什么？"></textarea>
      <footer><a href="/config?page=overview">看完整经历</a><button type="submit">留给奈</button></footer>
      <output aria-live="polite"></output>
    </form>`;
  const find = (s) => dialog.querySelector(s);
  const field = find('textarea'), save = find('[type=submit]'), notice = find('output'), clueForm = find('form');
  let current = null, active = null, loading = 0, pending = false;
  let draftKey = '', requestId = null;
  const labels = {pending:'等奈自己看', adopted:'奈决定参考', deferred:'奈暂时搁下了'};
  function select(question) {
    current = question;
    trigger.disabled = !question?.question_id;
    if (dialog.open && question && active && active.route === question.route &&
        active.question_id === question.question_id && active.revision === question.revision) {
      active = question;
      renderQuestion(question);
      if (!pending && !document.hidden) void read(question);
    }
  }
  select(window.naiFocusQuestion);
  window.addEventListener('nai:focus', (e) => select(e.detail));
  function identity(q) {
    return {route_id:q.route, question_id:q.question_id, revision:q.revision};
  }
  function message(text) { notice.textContent = text; }
  function updateClueControl(q) {
    const answered = q?.state === 'answered';
    field.disabled = answered || pending;
    save.disabled = answered || pending || !field.value.trim();
    clueForm.classList.toggle('clue-closed', answered);
    if (answered) message('这道题已有答案，不能再留复议线索。');
    else if (q?.state === 'put_aside') message('这只是留条复议线索，不会自动恢复问题；下次由奈决定是否继续。');
    else message('留线索后，由奈自己决定何时看、要不要用。');
  }
  const dateFormat = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', month:'numeric',
    day:'numeric', hour:'2-digit', minute:'2-digit', hour12:false});
  function when(value) {
    const at = typeof value === 'string' ? Date.parse(value) : NaN;
    return Number.isFinite(at) ? dateFormat.format(at) : '';
  }
  function renderQuestion(q) {
    updateClueControl(q);
    find('[data-question]').textContent = q.question;
    find('[data-care]').textContent = [when(q.first_occurred_at), q.why_care].filter(Boolean).join(' · ');
    const state = {open:'还没弄明白', partial:'弄明白了一部分', answered:'已有答案', put_aside:'奈决定先放下'};
    find('[data-journey]').textContent = [when(q.last_progress_at), state[q.state]].filter(Boolean).join(' · ');
    const list = find('[data-materials]');
    list.replaceChildren();
    for (const material of (q.materials || []).slice(-3)) {
      let url;
      try { url = new URL(material.url); } catch { continue; }
      if (url.protocol !== 'https:' || url.username || url.password) continue;
      const item = document.createElement('li'), link = document.createElement('a');
      link.href = url.href;
      link.target = '_blank'; link.rel = 'noreferrer noopener';
      const slug = url.pathname.split('/').filter(Boolean).pop()?.replace(/[-_]+/g, ' ');
      link.textContent = [when(material.read_at || material.occurred_at), url.hostname, slug].filter(Boolean).join(' · ');
      item.append(link); list.append(item);
    }
    const lastRead = (q.materials || []).at(-1);
    find('[data-progress]').textContent = lastRead?.remaining_unknown || q.unknown || '';
    const reviews = [...(q.revisits || [])].sort((a,b) => Date.parse(b.recorded_at) - Date.parse(a.recorded_at));
    const reviewList = find('[data-revisits]');
    reviewList.replaceChildren();
    const outcomes = {wait_for_evidence:'想等一等', put_aside:'决定先搁下', fade:'兴趣淡了'};
    for (const review of reviews) {
      const row = document.createElement('li');
      row.textContent = [when(review.recorded_at), outcomes[review.outcome], review.reason,
        review.next_angle, review.waiting_for].filter(Boolean).join(' · ');
      reviewList.append(row);
    }
    if (q.revisit_status === 'unavailable' && !reviews.length) {
      const row = document.createElement('li');
      row.textContent = '暂时读不到奈后来的打算。'; reviewList.append(row);
    }
    find('[data-revisit-section]').hidden = !reviewList.children.length;
  }
  function listMessage(text) {
    const item = document.createElement('li');
    item.textContent = text;
    find('[data-list]').replaceChildren(item);
  }
  async function read(q) {
    const seq = ++loading;
    try {
      const result = await window.companionRequest('/api/question-clue?' + new URLSearchParams(identity(q)));
      if (seq !== loading || !dialog.open) return;
      const entries = result.clues;
      if (!Array.isArray(entries)) throw new Error('invalid_response');
      if (!entries.length) return listMessage('还没有留下线索。');
      const items = entries.map((entry) => {
        const item = document.createElement('li');
        const reason = entry.decision?.reason;
        item.textContent = entry.text + ' · ' + (labels[entry.status] || '状态待核对')
          + (typeof reason === 'string' && reason ? '。' + reason : '');
        return item;
      });
      find('[data-list]').replaceChildren(...items);
    } catch {
      if (seq === loading && dialog.open) listMessage('暂时读不到已有线索。');
    }
  }
  trigger.addEventListener('click', () => {
    if (!current) return;
    active = current;
    const key = JSON.stringify(identity(active));
    if (key !== draftKey) { field.value = ''; requestId = null; draftKey = key; }
    renderQuestion(active);
    listMessage('正在读…');
    dialog.showModal();
    updateClueControl(active);
    void read(active);
  });
  find('[data-close]').onclick = () => dialog.close();
  field.oninput = () => { requestId = null; updateClueControl(active); };
  find('form').onsubmit = async (event) => {
    event.preventDefault();
    const q = active, text = field.value.trim();
    if (!q || !text || pending) return;
    if (q.state === 'answered') { updateClueControl(q); return; }
    pending = true; field.disabled = true; save.disabled = true;
    requestId ||= crypto.randomUUID();
    const submittedId = requestId;
    try {
      await window.companionRequest('/api/question-clue', {method:'POST',
        body:{...identity(q), text, request_id:submittedId}});
      if (requestId === submittedId) {
        field.value = ''; requestId = null;
        message(q.state === 'put_aside'
          ? '复议线索已留在这道题旁；问题没有恢复。下次由奈决定是否继续。'
          : '线索已留在这道题旁，由奈自己决定何时看、要不要用。');
      }
      if (dialog.open && draftKey === JSON.stringify(identity(q))) await read(q);
    } catch (error) {
      if (error.body?.reason === 'clue_limit_reached') message('这道题的线索已满。');
      else if (error.status === 409) message('这道题已有变化，请刷新首页再打开。');
      else message('还没确认保存。可以保留原文再试。');
    } finally {
      pending = false;
      const answered = active?.state === 'answered';
      field.disabled = answered;
      save.disabled = answered || !field.value.trim();
      clueForm.classList.toggle('clue-closed', answered);
    }
  };
})();
