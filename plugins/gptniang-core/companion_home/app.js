(() => {
  'use strict';

  const TOKEN_KEY = `gptniang-panel-token:1.1.9:${location.origin}`;
  const VALID_TOKEN = /^[A-Za-z0-9_-]{32,128}$/;
  const allowedLegacyHashes = new Set(['task-results', 'repair-results']);

  function recoverToken() {
    const fragment = location.hash.slice(1);
    if (VALID_TOKEN.test(fragment)) {
      try {
        sessionStorage.setItem(TOKEN_KEY, fragment);
        history.replaceState(null, '', location.pathname + location.search);
      } catch (_) {}
      return fragment;
    }
    let cached = '';
    try {
      if (fragment && !allowedLegacyHashes.has(fragment)) sessionStorage.removeItem(TOKEN_KEY);
      cached = sessionStorage.getItem(TOKEN_KEY) || '';
    } catch (_) {}
    if (VALID_TOKEN.test(cached)) return cached;
    location.replace('/login');
    return '';
  }

  const token = recoverToken();
  if (!token) return;
  function openLegacyResults() {
    if (!allowedLegacyHashes.has(location.hash.slice(1))) return false;
    location.replace('/admin' + location.hash);
    return true;
  }
  if (openLegacyResults()) return;
  window.addEventListener('hashchange', openLegacyResults);

  async function companionRequest(path, options = {}) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) {
      throw new Error('此请求需要使用本机面板接口。');
    }
    const headers = {
      Authorization: `Bearer ${token}`,
      'X-CSRF-Token': token,
      ...(options.headers || {})
    };
    let body = options.body;
    if (body !== undefined && body !== null && typeof body !== 'string' && !(body instanceof FormData)) {
      body = JSON.stringify(body);
      if (!Object.keys(options.headers || {}).some(key => key.toLowerCase() === 'content-type')) {
        headers['Content-Type'] = 'application/json';
      }
    }
    let response;
    try {
      response = await fetch(url, { ...options, headers, body, redirect: 'error' });
    } catch (error) {
      throw Object.assign(new Error(error?.message || '连接本机服务失败。'), { status: 0, cause: error });
    }
    let data;
    try { data = await response.json(); }
    catch (_) { data = { error: 'invalid_response', message: '服务返回内容无法读取。' }; }
    if (response.status === 403 && data?.error === 'unauthorized') {
      try { sessionStorage.removeItem(TOKEN_KEY); } catch (_) {}
      location.replace('/login');
      throw Object.assign(new Error('登录已失效，请重新登录。'), { status: 403, body: data });
    }
    if (!response.ok) {
      throw Object.assign(new Error(data?.message || data?.error || `请求失败（HTTP ${response.status}）`), {
        status: response.status,
        body: data
      });
    }
    return data;
  }

  window.companionRequest = companionRequest;

  const $ = selector => document.querySelector(selector);
  const $$ = selector => Array.from(document.querySelectorAll(selector));
  const themeNames = ['cloud', 'night', 'dawn', 'stardust'];
  const themeKey = 'nai-companion-theme';
  const labels = { cloud: '云海', night: '夜色', dawn: '晨光', stardust: '星尘' };
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function toast(message) {
    const host = $('#toasts');
    if (!host) return;
    const item = document.createElement('div');
    item.className = 'toast';
    item.textContent = message;
    host.append(item);
    window.setTimeout(() => item.remove(), 2200);
  }

  function setTheme(theme, announce = false) {
    if (!themeNames.includes(theme)) return;
    document.body.dataset.theme = theme;
    $$('#themePick button').forEach(button => {
      const active = button.dataset.theme === theme;
      button.classList.toggle('on', active);
      button.setAttribute('aria-pressed', String(active));
    });
    try { localStorage.setItem(themeKey, theme); } catch (_) {}
    if (announce) toast(`背景已切换：${labels[theme]}`);
  }

  let preferredTheme = 'cloud';
  try {
    const saved = localStorage.getItem(themeKey);
    if (themeNames.includes(saved)) preferredTheme = saved;
  } catch (_) {}
  setTheme(preferredTheme);
  $$('#themePick button').forEach(button => button.addEventListener('click', () => setTheme(button.dataset.theme, true)));

  // Decorative particles are static when reduced motion is preferred.
  const particleHost = $('#particles');
  if (particleHost && !reducedMotion) {
    for (let index = 0; index < 18; index += 1) {
      const particle = document.createElement('i');
      const size = 2 + Math.random() * 3;
      particle.className = 'p';
      particle.style.cssText = `left:${Math.random() * 100}%;top:${22 + Math.random() * 78}%;width:${size}px;height:${size}px;animation-duration:${12 + Math.random() * 12}s;animation-delay:${-Math.random() * 18}s`;
      particleHost.append(particle);
    }
  }

  const slot = $('#slot');
  const placeholder = $('#expressionControl');
  const expressionImages = placeholder ? Array.from(placeholder.querySelectorAll('img')) : [];
  const expressionNames = ['idle', 'curious', 'blink'];
  let expressionIndex = 0;
  let slotIsEmpty = false;
  function setExpression(name) {
    if (slotIsEmpty) return;
    expressionImages.forEach(image => image.classList.toggle('active', image.dataset.expr === name));
    expressionIndex = Math.max(0, expressionNames.indexOf(name));
    if (placeholder) placeholder.setAttribute('aria-label', `切换奈的立绘表情（当前：${{ idle: '默认', curious: '好奇', blink: '眨眼' }[name] || '默认'}）`);
  }
  if (placeholder) {
    placeholder.addEventListener('click', () => {
      if (slotIsEmpty) return;
      expressionIndex = (expressionIndex + 1) % expressionNames.length;
      setExpression(expressionNames[expressionIndex]);
    });
  }

  function setSlot(empty) {
    slotIsEmpty = Boolean(empty);
    if (slot) slot.classList.toggle('empty', slotIsEmpty);
    if (placeholder) placeholder.disabled = slotIsEmpty;
    const state = $('#slotState');
    const toggle = $('#slotToggle');
    if (state) state.textContent = slotIsEmpty ? '插槽已让出' : '立绘占位';
    if (toggle) {
      toggle.textContent = slotIsEmpty ? '恢复立绘占位' : '让出立绘插槽';
      toggle.setAttribute('aria-pressed', String(slotIsEmpty));
    }
  }
  $('#slotToggle')?.addEventListener('click', () => {
    setSlot(!slotIsEmpty);
    toast(slotIsEmpty ? '立绘插槽已让出' : '立绘占位已恢复');
  });

  function mountLive2D(element) {
    const mount = $('#live2dMount');
    if (!element || !mount) return false;
    setSlot(true);
    element.classList.add('live2d');
    mount.append(element);
    const state = $('#slotState');
    if (state) state.textContent = 'Live2D 已接入';
    return true;
  }
  function unmountLive2D() {
    const mount = $('#live2dMount');
    if (!mount) return;
    Array.from(mount.children).forEach(child => {
      if (child !== placeholder) child.remove();
    });
    setSlot(false);
  }

  const historyTabs = [
    { button: $('#historyTab'), panel: $('#activityTimeline') },
    { button: $('#learningTab'), panel: $('#learningTimeline') }
  ];
  function selectHistoryTab(index, moveFocus = false) {
    historyTabs.forEach((item, current) => {
      if (!item.button || !item.panel) return;
      const selected = current === index;
      item.button.classList.toggle('on', selected);
      item.button.setAttribute('aria-selected', String(selected));
      item.button.tabIndex = selected ? 0 : -1;
      item.panel.hidden = !selected;
      if (selected && moveFocus) item.button.focus();
    });
  }
  historyTabs.forEach((item, index) => {
    if (!item.button) return;
    item.button.addEventListener('click', () => selectHistoryTab(index));
    item.button.addEventListener('keydown', event => {
      let next = null;
      if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = (index + 1) % historyTabs.length;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = (index + historyTabs.length - 1) % historyTabs.length;
      if (event.key === 'Home') next = 0;
      if (event.key === 'End') next = historyTabs.length - 1;
      if (next !== null) {
        event.preventDefault();
        selectHistoryTab(next, true);
      }
    });
  });
  selectHistoryTab(0);

  window.NAI = {
    setTheme,
    mountLive2D,
    unmountLive2D,
    get theme() { return document.body.dataset.theme; },
    get layout() { return document.body.dataset.layout; }
  };

  const dataScript = document.createElement('script');
  dataScript.src = '/companion/data.js';
  dataScript.async = false;
  dataScript.onerror = () => {
    ['serviceStatus', 'brainStatus', 'channelStatus', 'receiptStatus', 'mood', 'wakeStatus', 'wakeNext', 'heroThought', 'heroSource', 'heroCaption', 'heroCaptionSource', 'generatedAt']
      .forEach(id => { const element = document.getElementById(id); if (element) element.textContent = '数据暂不可读取'; });
    ['capabilities', 'activityTimeline', 'learningTimeline'].forEach(id => {
      const element = document.getElementById(id);
      if (element) element.textContent = '数据模块暂不可读取。请稍后重试，或进入配置查看详情。';
    });
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => document.body.append(dataScript), { once: true });
  } else {
    document.body.append(dataScript);
  }
})();
