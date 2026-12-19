"use strict";
function scoreReading(value, digits) {
  const text = value.toFixed(digits);
  if (value === 0 || Number(text) !== 0) return text;
  if (digits === 1 && value > 0) return value < 0.01 ? '<0.01' : value.toFixed(2);
  return value.toPrecision(3);
}
let productRefresh = null;
let productReadSequence = 0;
let appliedProductRead = 0;
let productNavigation = null;
let renderedProductURL = new URL(window.location.href);
const productRefreshLabel = document.querySelector('#refresh')?.textContent || '↻ 刷新页面';
// Keep disclosures by metric/source identity, including when a new trend appears.
function disclosureStates(root) {
  const counts = new Map();
  return [...root.querySelectorAll("details")].map(detail => {
    const metric = detail.closest("[data-dashboard-metric]")?.dataset.dashboardMetric;
    const source = detail.closest(".source-item[id]")?.id;
    const base = (metric || source || detail.id || "page") + "|" + detail.className;
    const index = counts.get(base) || 0;
    counts.set(base, index + 1);
    return [base + "|" + index, detail];
  });
}
// Keep unchanged sections, including charts and opened disclosures, attached.
// Navigation/schema changes use the complete server-rendered page as before.
function applyProductSections(page) {
  const current = document.querySelector("#product");
  const oldParts = [...current.children];
  const newParts = [...page.children];
  const sameLayout = oldParts.length === newParts.length && oldParts.every((part, index) =>
    part.tagName === newParts[index].tagName && part.className === newParts[index].className);
  if (!sameLayout) {
    current.replaceWith(page);
    return;
  }
  oldParts.forEach((part, index) => {
    if (!part.isEqualNode(newParts[index])) part.replaceWith(newParts[index]);
  });
}
function revealIncidentLink() {
  const anchor = new URL(window.location.href).searchParams.get('incident');
  if (!anchor || !/^incident-[0-9a-f]{64}$/.test(anchor)) return;
  const row = document.getElementById(anchor);
  if (!row) {
    const status = document.querySelector('#quality-command-status');
    if (status) status.textContent = '当前列表未找到该事件，尚不能确认其恢复状态。请查看报告与通知中的原始记录。';
    return;
  }
  for (let parent = row.parentElement; parent; parent = parent.parentElement) {
    if (parent.tagName === 'DETAILS') parent.open = true;
  }
  const detail = row.querySelector('.incident-evidence');
  if (detail) detail.open = true;
  row.scrollIntoView({block: 'start'});
}
window.addEventListener('DOMContentLoaded', revealIncidentLink);
window.addEventListener('hashchange', revealIncidentLink);
// Re-reading the page does not enqueue collection. Preserve old content on error.
async function readProductPage(controller = new AbortController(), preserveTracking = false) {
  if (productNavigation) return false;
  const sequence = ++productReadSequence;
  const url = window.location.href;
  const response = await fetch(url, {cache: "no-store", signal: controller.signal});
  if (!response.ok) throw new Error("read failed");
  const parsed = new DOMParser().parseFromString(await response.text(), "text/html");
  const page = parsed.querySelector("#product");
  if (!page) throw new Error("invalid page");
  if (controller.signal.aborted || window.location.href !== url || sequence < appliedProductRead) return false;
  appliedProductRead = sequence;
  const open = new Map(disclosureStates(document.querySelector("#product")).map(([key, detail]) => [key, detail.open]));
  disclosureStates(page).forEach(([key, detail]) => {detail.open = open.get(key) || false;});
  const effectMode = document.querySelector('[data-score-effect-mode][aria-pressed=true]')?.dataset.scoreEffectMode;
  if (effectMode && page.querySelector('.score-effects')) setScoreEffectMode(page.querySelector('.score-effects'), effectMode);
  // A source refresh must not detach the section owned by an in-flight fee/range request.
  const tracking = preserveTracking && document.querySelector(".tracking");
  if (tracking && page.querySelector(".tracking")) page.querySelector(".tracking").replaceWith(tracking);
  applyProductSections(page);
  loadOpenEvidence();
  if (!preserveTracking) {
    trackingTarget = new URL(window.location.href);
    trackingAppliedURL = trackingTarget;
  }
  positionScoreMarkers();
  document.querySelectorAll(".fee-submit").forEach(button => {button.hidden = true;});
  document.querySelector("#refresh").disabled = Boolean(trackingRequest);
  syncSourceRefreshButtons();
  qualityButtons(qualityCommandPending);
  scheduleInspectionRead();
  return true;
}

// Reuse the existing document and delegated detail controls while switching
// assets/product tabs. Every switch still reads fresh, authoritative HTML.
async function navigateProduct(target, fromHistory = false) {
  target = new URL(target, location.href);
  const previousURL = new URL(renderedProductURL);
  productNavigation?.abort();
  productRefresh?.abort();
  productRefresh = null;
  trackingRequest?.abort();
  trackingRequest = null;
  const controller = new AbortController();
  productNavigation = controller;
  const sequence = ++productReadSequence;
  const current = document.querySelector('#product');
  current.setAttribute('aria-busy', 'true');
  document.querySelector('#refresh').disabled = true;
  document.querySelector('#refresh').textContent = '正在切换…';
  try {
    const response = await fetch(target, {cache:'no-store', signal:controller.signal});
    if (!response.ok) throw new Error('navigation read failed');
    const parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
    const next = parsed.querySelector('#product');
    if (!next) throw new Error('invalid product page');
    if (controller !== productNavigation || sequence < appliedProductRead) return;
    const resources = doc => [...doc.querySelectorAll('link[rel="stylesheet"],script[src]')]
      .map(el => el.getAttribute('href') || el.getAttribute('src')).join('|');
    // A deployment may have changed the client protocol or styles mid-session.
    if (resources(document) !== resources(parsed)) {
      location.assign(target.href);
      return;
    }
    appliedProductRead = sequence;
    applyProductSections(next);
    if (!fromHistory && target.href !== location.href) history.pushState(null, '', target);
    renderedProductURL = target;
    trackingTarget = new URL(target);
    trackingAppliedURL = trackingTarget;
    positionScoreMarkers();
    loadOpenEvidence();
    syncSourceRefreshButtons();
    qualityButtons(qualityCommandPending);
    scheduleInspectionRead();
    document.querySelectorAll('.fee-submit').forEach(button => {button.hidden = true;});
    document.querySelector('.asset-nav [aria-current=true],.product-nav [aria-current=page]')?.focus({preventScroll:true});
    window.scrollTo(0, 0);
  } catch (error) {
    if (error.name === 'AbortError' || controller !== productNavigation) return;
    if (fromHistory) history.replaceState(null, '', previousURL);
    document.querySelector('#refresh-status').textContent = '切换失败，保留原页面与日期，请重试。';
  } finally {
    if (controller === productNavigation) {
      productNavigation = null;
      document.querySelector('#product')?.removeAttribute('aria-busy');
      document.querySelector('#refresh').disabled = false;
      document.querySelector('#refresh').textContent = productRefreshLabel;
    }
  }
}

document.addEventListener('click', event => {
  const link = event.target.closest('.asset-nav a,.product-nav a');
  if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  const target = new URL(link.href);
  if (target.origin !== location.origin || target.pathname !== '/') return;
  event.preventDefault();
  if (target.href !== renderedProductURL.href) {
    navigateProduct(target);
  } else if (productNavigation) {
    productNavigation.abort();
    productNavigation = null;
    document.querySelector('#product')?.removeAttribute('aria-busy');
    document.querySelector('#refresh').disabled = false;
    document.querySelector('#refresh').textContent = productRefreshLabel;
  }
});

document.addEventListener("click", async (event) => {
  if (!event.target.closest("#refresh")) return;
  const button = document.querySelector("#refresh");
  productRefresh?.abort();
  const controller = new AbortController();
  productRefresh = controller;
  button.disabled = true;
  try {
    if (await readProductPage(controller)) document.querySelector("#refresh").focus({preventScroll: true});
  } catch (error) {
    if (error.name !== 'AbortError') {
      document.querySelector("#refresh-status").textContent = "读取失败，保留原内容及日期。";
      button.disabled = false;
    }
  } finally {
    if (productRefresh === controller) productRefresh = null;
  }
});

// Immutable report identity lives in the URL. Closed disclosures do no work;
// a failed request can be retried without starting collection or a new check.
const evidenceRequests = new WeakSet();
async function loadEvidence(detail) {
  if (!detail.open || detail.dataset.lazyLoaded || evidenceRequests.has(detail)) return;
  const url = detail.dataset.lazyUrl;
  const body = detail.querySelector('[data-lazy-body]');
  const retry = detail.querySelector('[data-lazy-retry]');
  evidenceRequests.add(detail);
  detail.setAttribute('aria-busy', 'true');
  retry.hidden = true;
  body.innerHTML = '<p role="status">正在读取核验记录…</p>';
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 30000);
  try {
    const response = await fetch(url, {cache:'no-store', signal:controller.signal});
    if (!response.ok) throw new Error('evidence unavailable');
    const html = await response.text();
    if (!detail.isConnected || detail.dataset.lazyUrl !== url) return;
    body.innerHTML = html;
    detail.dataset.lazyLoaded = 'true';
    qualityButtons(qualityCommandPending);
  } catch (_) {
    if (detail.isConnected) {
      body.innerHTML = '<p role="status">核验记录暂未读到，当前总览保留；可重试读取。</p>';
      retry.hidden = false;
    }
  } finally {
    clearTimeout(timer);
    evidenceRequests.delete(detail);
    detail.removeAttribute('aria-busy');
  }
}
function loadOpenEvidence() {
  document.querySelectorAll('details[data-lazy-url][open]').forEach(loadEvidence);
}
document.addEventListener('toggle', event => {
  if (event.target.matches('details[data-lazy-url]')) loadEvidence(event.target);
}, true);
document.addEventListener('click', event => {
  const retry = event.target.closest('[data-lazy-retry]');
  if (retry) loadEvidence(retry.closest('details[data-lazy-url]'));
});

const activeSourceRefreshes = new Set();
let sourceToastTimer;
function sourceMessage(message) {
  let toast = document.querySelector("#source-refresh-message");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "source-refresh-message";
    toast.className = "source-refresh-message";
    toast.setAttribute("role", "status");
    document.body.append(toast);
  }
  clearTimeout(sourceToastTimer);
  toast.textContent = message;
  sourceToastTimer = setTimeout(() => toast.remove(), 6500);
}
function syncSourceRefreshButtons() {
  document.querySelectorAll("[data-refresh-keys]").forEach(button => {
    const active = JSON.parse(button.dataset.refreshKeys).some(key => activeSourceRefreshes.has(key));
    button.disabled = active;
    button.classList.toggle("is-loading", active);
    button.setAttribute("aria-busy", String(active));
  });
}
async function sourceRequest(url, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch(url, {...options, cache: "no-store", signal: controller.signal});
    if (!response.ok) throw new Error("request failed");
    return await response.json();
  } finally {
    clearTimeout(timer);
  }
}

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-refresh-keys]");
  if (!button) return;
  event.preventDefault();
  event.stopPropagation();
  const keys = JSON.parse(button.dataset.refreshKeys);
  if (keys.some(key => activeSourceRefreshes.has(key))) return;
  keys.forEach(key => activeSourceRefreshes.add(key));
  syncSourceRefreshButtons();
  sourceMessage("正在检查补取状态…");
  try {
    let result = await sourceRequest("/api/display-refresh", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({keys})
    });
    const reused = result.reused_recent;
    const ids = result.requests.map(item => item.id);
    const started = Date.now();
    while (result.requests.some(item => ["queued", "running"].includes(item.state))) {
      if (Date.now() - started > 180000) throw new Error("still running");
      if (!result.worker_online && Date.now() - started > 12000) {
        sourceMessage("已排队，等待后台处理；稍后刷新页面查看。");
        return;
      }
      await new Promise(resolve => setTimeout(resolve, 1200));
      result = await sourceRequest("/api/display-refresh?keys=" + encodeURIComponent(keys.join(",")));
      if (result.requests.some((item, index) => item.id !== ids[index])) throw new Error("request changed");
    }
    // A completed tracking switch may have changed the URL while the read was pending.
    let applied = await readProductPage(new AbortController(), true);
    if (!applied) applied = await readProductPage(new AbortController(), true);
    if (!applied) {
      sourceMessage("来源已检查，页面仍在切换；稍后刷新页面查看。");
      return;
    }
    const labels = {updated: "已更新", revised: "同日修订", unchanged: "未变化", waiting_source: "等待来源",
      failed: "刷新失败", interrupted: "已中断", unverified: "待核验", cooldown: "冷却中"};
    const counts = new Map();
    result.requests.forEach(item => {
      const label = labels[item.outcome || item.state] || "待核验";
      counts.set(label, (counts.get(label) || 0) + 1);
    });
    const cooldown = result.requests.find(item => item.outcome === "cooldown");
    let message = result.requests.length === 1 ? result.requests[0].message :
      [...counts].map(([label, count]) => `${label}${count}项`).join("，");
    if (cooldown && result.requests.length > 1) message += "。" + cooldown.message;
    sourceMessage((reused && !cooldown ? "刚检查过，" : "") + message);
    const focus = document.querySelector(`[data-dashboard-metric="${CSS.escape(keys[0])}"] > details > summary`) ||
      document.querySelector(".technical .metric-note > summary") || document.querySelector("#refresh");
    if (!document.activeElement?.closest('.tracking')) focus?.focus({preventScroll:true});
  } catch (_) {
    sourceMessage("暂未确认更新结果，原数据保留；可稍后刷新页面查看。");
  } finally {
    keys.forEach(key => activeSourceRefreshes.delete(key));
    syncSourceRefreshButtons();
  }
});

let scoreContext = null;
document.addEventListener("click", (event) => {
  const openButton = event.target.closest("[data-open-score]");
  const closeButton = event.target.closest("[data-close-score]");
  const viewButton = event.target.closest("[data-score-view]");
  if (openButton) {
    scoreContext = {scroll: window.scrollY, opener: openButton};
    document.querySelector("#score-detail").showModal();
  }
  if (closeButton) document.querySelector("#score-detail").close();
  if (viewButton) {
    const dialog = viewButton.closest("dialog");
    dialog.querySelectorAll("[data-score-view]").forEach(b => b.setAttribute("aria-pressed", String(b === viewButton)));
    dialog.querySelectorAll("[data-explanation]").forEach(p => {p.hidden = p.dataset.explanation !== viewButton.dataset.scoreView;});
  }
});
document.addEventListener("close", (event) => {
  if (event.target.id === "score-detail" && scoreContext) {
    window.scrollTo(0, scoreContext.scroll);
    scoreContext.opener.focus({preventScroll: true});
  }
}, true);

function positionScoreMarkers() {
  document.querySelectorAll(".score-marker[data-position]").forEach(marker => {
    marker.style.left = marker.dataset.position + "%";
  });
}
positionScoreMarkers();

const trackingCache = new WeakMap();
function trackingData() {
  const element = document.querySelector('#tracking-data');
  if (!element) return null;
  if (!trackingCache.has(element)) trackingCache.set(element, JSON.parse(element.textContent));
  return trackingCache.get(element);
}
function showTrackingPoint(index) {
  const data = trackingData();
  if (!data) return;
  index = Math.max(0, Math.min(data.rows.length - 1, index));
  const row = data.rows[index];
  const kind = row.record_label;
  document.querySelector('#tracking-point').value = index;
  document.querySelector('#tracking-value').textContent = `${row.date} · ${row.phase === 'historical' ? '历史回测' : '定稿后模拟实盘'} · ${kind} · 单边${data.friction * 100}%`;
  document.querySelectorAll('[data-point-nav]').forEach(element => {
    const value = row.values[element.dataset.pointNav];
    element.textContent = value === null ? '缺失' : value.toFixed(4);
  });
  const cursor = document.querySelector('#tracking-cursor');
  const x = 48 + 502 * index / Math.max(1, data.rows.length - 1);
  cursor.setAttribute('x1', x);
  cursor.setAttribute('x2', x);
  cursor.removeAttribute('hidden');
  document.querySelector('.tracking-readout').hidden = false;
}
function closeTrackingPoint() {
  document.querySelector('.tracking-readout').hidden = true;
  document.querySelector('#tracking-cursor').setAttribute('hidden', '');
  document.querySelector('.tracking-chart').focus({preventScroll:true});
}
function readChartPointer(chart, clientX) {
  const data = trackingData();
  const bounds = chart.getBoundingClientRect();
  const ratio = ((clientX - bounds.left) / bounds.width * 640 - 48) / 502;
  showTrackingPoint(Math.round(ratio * (data.rows.length - 1)));
}
document.addEventListener('click', event => {
  const toggle = event.target.closest('[data-toggle-curve]');
  if (toggle) {
    const visible = toggle.getAttribute('aria-pressed') !== 'true';
    toggle.setAttribute('aria-pressed', String(visible));
    document.querySelectorAll(`[data-curve="${toggle.dataset.toggleCurve}"]`).forEach(curve => {
      if (visible) curve.removeAttribute('hidden'); else curve.setAttribute('hidden', '');
    });
    document.querySelector(`[data-result-strategy="${toggle.dataset.toggleCurve}"] .result-hidden`).hidden = visible;
  }
  if (event.target.closest('[data-close-tracking-point]')) closeTrackingPoint();
  const chart = event.target.closest('.tracking-chart');
  if (chart) readChartPointer(chart, event.clientX);
});
document.addEventListener('change', event => {
  if (event.target.matches('[data-tracking-fee] select')) switchTracking({friction: event.target.value}, 'fee');
});
document.addEventListener('input', event => {
  if (event.target.id === 'tracking-point') showTrackingPoint(Number(event.target.value));
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && event.target.closest('.tracking-chart-wrap') && !document.querySelector('.tracking-readout').hidden) {
    event.preventDefault();
    closeTrackingPoint();
    return;
  }
  if (!event.target.matches('.tracking-chart') || !['ArrowLeft','ArrowRight','Home','End','Escape'].includes(event.key)) return;
  event.preventDefault();
  if (event.key === 'Escape') {closeTrackingPoint(); return;}
  const slider = document.querySelector('#tracking-point');
  const index = event.key === 'Home' ? 0 : event.key === 'End' ? Number(slider.max) : Number(slider.value) + (event.key === 'ArrowLeft' ? -1 : 1);
  showTrackingPoint(index);
});
document.addEventListener('pointermove', event => {
  const chart = event.target.closest('.tracking-chart');
  if (chart && event.pointerType !== 'touch') readChartPointer(chart, event.clientX);
});
document.addEventListener('pointerout', event => {
  const chart = event.target.closest('.tracking-chart');
  if (!chart || event.pointerType === 'touch' || document.activeElement === chart) return;
  const next = event.relatedTarget;
  if (next && (chart.contains(next) || next.closest('.tracking-readout'))) return;
  document.querySelector('.tracking-readout').hidden = true;
  document.querySelector('#tracking-cursor').setAttribute('hidden', '');
});
// With JavaScript unavailable the fee form retains its explicit submit button.
document.querySelectorAll('.fee-submit').forEach(button => {button.hidden = true;});

let trackingRequest = null;
let trackingTarget = new URL(window.location.href);
let trackingAppliedURL = trackingTarget;
async function switchTracking(changes, focus, historyURL = null) {
  const section = document.querySelector('.tracking');
  if (!section) return;
  productNavigation?.abort();
  productNavigation = null;
  document.querySelector('#product')?.removeAttribute('aria-busy');
  document.querySelector('#refresh').textContent = productRefreshLabel;
  const target = historyURL ? new URL(historyURL) : new URL(trackingTarget);
  Object.entries(changes).forEach(([key, value]) => target.searchParams.set(key, value));
  trackingTarget = target;
  trackingRequest?.abort();
  productRefresh?.abort();
  productRefresh = null;
  const controller = new AbortController();
  trackingRequest = controller;
  section.setAttribute('aria-busy', 'true');
  const status = section.querySelector('.tracking-switch-status');
  status.textContent = '正在切换…当前曲线仍为上次读取结果。';
  const refresh = document.querySelector('#refresh');
  refresh.disabled = true;
  try {
    const response = await fetch(target, {cache:'no-store', signal:controller.signal});
    if (!response.ok) throw new Error('read failed');
    const parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
    const next = parsed.querySelector('.tracking');
    if (!next || (!next.querySelector('#tracking-data') && !next.querySelector('[data-tracking-unavailable]'))) throw new Error('invalid tracking');
    if (controller !== trackingRequest || !section.isConnected) return;
    section.querySelectorAll('details').forEach(detail => {
      const matching = next.querySelector(`.${detail.className}`);
      if (matching) matching.open = detail.open;
    });
    section.querySelectorAll('[data-toggle-curve][aria-pressed=false]').forEach(button => {
      const strategy = button.dataset.toggleCurve;
      const matching = next.querySelector(`[data-toggle-curve="${strategy}"]`);
      if (!matching) return;
      matching.setAttribute('aria-pressed','false');
      next.querySelectorAll(`[data-curve="${strategy}"]`).forEach(curve => curve.setAttribute('hidden',''));
      next.querySelector(`[data-result-strategy="${strategy}"] .result-hidden`).hidden = false;
    });
    next.querySelector('.fee-submit').hidden = true;
    section.replaceWith(next);
    if (!historyURL && target.href !== location.href) history.pushState(null, '', target);
    trackingAppliedURL = target;
    renderedProductURL = new URL(target);
    const selector = focus === 'fee' ? '[data-tracking-fee] select' : focus === 'research' ? '.research-link' : '.tracking-range a[aria-current=true]';
    next.querySelector(selector)?.focus({preventScroll:true});
  } catch (error) {
    if (error.name === 'AbortError' || controller !== trackingRequest) return;
    section.removeAttribute('aria-busy');
    status.textContent = '切换失败，保留原曲线、日期及费用；请重试。';
    const data = trackingData();
    if (data) section.querySelector('[data-tracking-fee] select').value = String(data.friction);
    else section.querySelector('[data-tracking-fee] select').selectedIndex = 0;
    history.replaceState(null, '', trackingAppliedURL);
    trackingTarget = new URL(trackingAppliedURL);
  } finally {
    if (controller === trackingRequest) {
      trackingRequest = null;
      document.querySelector("#refresh").disabled = false;
    }
  }
}
document.addEventListener('click', event => {
  const qualityLink = event.target.closest('.quality-assets a, .quality-root-links a, .daily-calendar a');
  if (qualityLink && event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
    const target = document.getElementById(qualityLink.hash.slice(1));
    if (target) {
      event.preventDefault();
      for (let parent = target.parentElement; parent; parent = parent.parentElement) {
        if (parent.tagName === 'DETAILS') parent.open = true;
      }
      target.open = true;
      target.querySelector('summary').focus({preventScroll:true});
      target.scrollIntoView({block:'start'});
      history.replaceState(null, '', qualityLink.href);
    }
  }
  const link = event.target.closest('.tracking-range a, .research-link');
  if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  const url = new URL(link.href);
  const research = link.matches('.research-link');
  switchTracking(research ? {tracking_view:url.searchParams.get('tracking_view')} : {range:url.searchParams.get('range')}, research ? 'research' : 'range');
});
document.addEventListener('submit', event => {
  if (!event.target.matches('[data-tracking-fee]')) return;
  event.preventDefault();
  switchTracking({friction:event.target.querySelector('select').value}, 'fee');
});
window.addEventListener('popstate', () => {
  const query = new URL(location.href).searchParams;
  const asset = document.querySelector('[data-tracking-fee] input[name=asset]');
  if (!asset || (query.get('asset') || 'QQQM') !== asset.value || (query.get('tab') || 'assistant') !== 'assistant') {
    navigateProduct(location.href, true);
    return;
  }
  switchTracking({}, 'range', location.href);
});


let qualityCommandPending = false;
let inspectionTimer;
function scheduleInspectionRead() {
  clearTimeout(inspectionTimer);
  const marker = document.querySelector('[data-running-inspection]');
  if (!marker || document.hidden) return;
  inspectionTimer = setTimeout(async () => {
    try {
      if (!qualityCommandPending && !productNavigation && marker.isConnected && !document.hidden) {
        const state = await sourceRequest('/api/inspection-status?run_id=' + encodeURIComponent(marker.dataset.runningInspection));
        if (state.status !== 'running' && marker.isConnected && !document.hidden) {
          await readProductPage(new AbortController(), true);
        }
      }
    } catch (_) {
      // A transient read error leaves the last verified report on screen.
    } finally {
      scheduleInspectionRead();
    }
  }, 10000);
}
document.addEventListener('visibilitychange', scheduleInspectionRead);
scheduleInspectionRead();
function qualityMessage(message) {
  const target = document.querySelector('#quality-command-status');
  if (target) target.textContent = message;
}
function qualityButtons(pending) {
  document.querySelectorAll('[data-quality-action]').forEach(button => { button.disabled = pending; });
}
async function watchQualityCommand(id) {
  const started = Date.now();
  const onCurrentOverview = () => document.querySelector('.daily-overview [data-quality-action="check"]');
  while (onCurrentOverview()) {
    if (document.hidden) {
      await new Promise(resolve => setTimeout(resolve, 10000));
      continue;
    }
    let result;
    try {
      result = await sourceRequest('/api/quality-commands');
    } catch (_) {
      qualityMessage('正在等待后台检查回执。');
      await new Promise(resolve => setTimeout(resolve, 10000));
      continue;
    }
    if (!onCurrentOverview()) return;
    const command = result.requests.find(item => item.id === id);
    if (!command) throw new Error('missing command');
    if (!['queued', 'running'].includes(command.state)) {
      const check = command.action === 'check' && !command.automation && command.state === 'finished' && command.report_id;
      qualityMessage(check ? '检查完成，正在读取本次结果。' : command.message);
      if (await readProductPage(new AbortController(), true).catch(() => false)) {
        const page = document.querySelector('.daily-overview');
        if (check) {
          qualityMessage(page?.dataset.checkReport === command.report_id && page.dataset.checkFeedback
            ? page.dataset.checkFeedback : '本次检查已完成，请从逐日记录查看对应报告。');
        } else {
          qualityMessage(command.message);
        }
        document.querySelector('[data-quality-action="check"]')?.focus({preventScroll:true});
      } else if (check && onCurrentOverview()) {
        qualityMessage('本次检查已完成，当前页面尚未核实这份报告。');
      }
      return;
    }
    qualityMessage(command.message + (!result.worker_online && command.state === 'queued' ? '；后台暂未在线，稍后会继续处理。' : ''));
    const delay = result.worker_online && Date.now() - started < 30000 ? 1500 : 10000;
    await new Promise(resolve => setTimeout(resolve, delay));
  }
}
document.addEventListener('click', async event => {
  const button = event.target.closest('[data-quality-action]');
  if (!button || qualityCommandPending) return;
  const payload = {action:button.dataset.qualityAction};
  if (payload.action === 'repair') Object.assign(payload,{incident_id:button.dataset.incident,run_id:button.dataset.report});
  qualityCommandPending = true;
  qualityButtons(true);
  qualityMessage('正在提交后台请求…');
  try {
    const result = await sourceRequest('/api/quality-commands',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    const command = result.requests.find(item => item.action === payload.action && (payload.action !== 'repair' || item.incident_id === payload.incident_id));
    await watchQualityCommand(command.id);
  } catch (_) {
    qualityMessage('未能确认检查结果；原数据保留，请稍后刷新查看。');
  } finally {
    qualityCommandPending = false;
    qualityButtons(false);
  }
});

// Reloading observes durable progress; it never submits another command.
if (document.querySelector('.daily-overview')) {
  sourceRequest('/api/quality-commands').then(async result => {
    const active = result.requests.find(item => ['queued', 'running'].includes(item.state));
    if (!active || qualityCommandPending) return;
    qualityCommandPending = true;
    qualityButtons(true);
    try { await watchQualityCommand(active.id); }
    finally { qualityCommandPending = false; qualityButtons(false); }
  }).catch(() => {});
}

function revealHistoryPoint(panel, fraction) {
  const chart = panel.querySelector('.history-chart');
  if (chart && chart.scrollWidth > chart.clientWidth) {
    chart.scrollLeft = (44 + 900 * fraction) / 970 * chart.scrollWidth - chart.clientWidth / 2;
  }
}

document.addEventListener('toggle', (event) => {
  const panel = event.target;
  if (!panel.matches('.score-history:not(.history-trend)') || !panel.open) return;
  const slider = panel.querySelector('[data-score-history-point]');
  if (slider) revealHistoryPoint(panel, Number(slider.value) / Math.max(1, Number(slider.max)));
}, true);

document.addEventListener('input', (event) => {
  const slider = event.target.closest('[data-score-history-point]');
  if (!slider || slider.closest('.history-trend')) return;
  const panel = slider.closest('.score-history');
  const points = JSON.parse(panel.querySelector('.score-history-data').textContent);
  const p = points[Number(slider.value)];
  const x = 44 + 900 * Number(slider.value) / Math.max(1, points.length - 1);
  const cursor = panel.querySelector('[data-score-history-cursor]');
  cursor.setAttribute('x1', String(x)); cursor.setAttribute('x2', String(x)); cursor.setAttribute('visibility', 'visible');
  const dot = panel.querySelector('[data-score-history-selected]');
  dot.setAttribute('cx', String(x)); dot.setAttribute('cy', String(200 - 16 * (p.score || 0))); dot.setAttribute('visibility', p.score === null ? 'hidden' : 'visible');
  historyReadout(panel, p);
  revealHistoryPoint(panel, Number(slider.value) / Math.max(1, points.length - 1));
});

function historyReadout(panel, p) {
  const label = p.record_kind === 'historical_rebuild' ? '历史回测' : p.record_kind === 'original' ? '实盘观察' : p.record_kind === 'missing' ? '缺失' : p.record_kind === 'reconstructed' ? '事后补算' : '受控记录';
  panel.querySelector('[data-history-date]').textContent = p.date;
  panel.querySelector('[data-history-kind]').textContent = label;
  panel.querySelector('[data-history-value]').textContent = p.score === null ? '缺分' : scoreReading(p.score, 4);
  panel.querySelector('[data-history-unit]').textContent = p.score === null ? '' : '分';
  const note = [];
  if (p.raw_score != null) note.push('未截断 ' + scoreReading(p.raw_score, 4));
  if (p.reconstructed_at) note.push('事后补算于 ' + new Date(p.reconstructed_at).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }) + '（北京时间），仅供回顾。模拟成交沿用当时记录');
  if (p.observed_at) note.push('实际保存于 ' + new Date(p.observed_at).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }) + '（北京时间）');
  panel.querySelector('[data-history-note]').textContent = note.join(' · ');
}

// The full record list stays immutable. Ranges affect only the chart, never the report.
function mountScoreTrend(panel) {
  const points = JSON.parse(panel.querySelector('.score-history-data').textContent);
  const spark = panel.querySelector('.history-spark');
  const chart = panel.querySelector('.history-chart');
  const slider = panel.querySelector('[data-score-history-point]');
  const readout = panel.querySelector('.score-history-readout');
  const buttons = panel.querySelectorAll('.history-ranges button');
  let start = 0;
  let geometry;
  let cursor;
  let dot;
  function svgNode(parent, tag, attrs, text) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    if (text != null) el.textContent = text;
    parent.append(el);
    return el;
  }
  function draw() {
    const mini = !panel.open;
    const box = mini ? spark : chart;
    const w = box.clientWidth, h = box.clientHeight;
    if (!w || !h) return;
    const first = mini ? 0 : start;
    const last = points.length - 1;
    const endLabel = points[last].score == null ? '' : scoreReading(points[last].score, 1);
    const labelWidth = endLabel.length > 4 ? 48 : 36;
    const left = mini ? 3 : 27, right = w - (mini ? 3 : labelWidth + 10);
    const top = mini ? 3 : 14, bottom = h - (mini ? 3 : 31);
    const x = i => last === first ? right : left + (right - left) * (i - first) / (last - first);
    let mid = 5, span = 10;
    if (mini) {
      let low = 10, high = 0;
      for (const {score} of points) {
        if (score == null) continue;
        low = Math.min(low, score);
        high = Math.max(high, score);
      }
      mid = (low + high) / 2;
      span = Math.max(4, high - low);
    }
    const y = v => (top + bottom) / 2 - (bottom - top) * (v - mid) / span;
    const fragment = document.createDocumentFragment();
    const svg = svgNode(fragment, 'svg', {viewBox: '0 0 ' + w + ' ' + h, role:'img',
      'aria-label': '逐日量化评分，' + points[first].date + ' 至 ' + points[last].date});
    if (!mini) {
      geometry = {left, right, x, y};
      svgNode(svg, 'rect', {x:left, y:y(6), width:right-left, height:y(4)-y(6), fill:'#f1f7f6'});
      for (const v of [0, 2, 4, 6, 8, 10]) {
        svgNode(svg, 'text', {x:left-12, y:y(v)+4, 'text-anchor':'end'}, v);
        svgNode(svg, 'line', {x1:left, x2:right, y1:y(v), y2:y(v), stroke:'#e4eaed'});
      }
      const ticks = Math.min(last-first+1, w<315 ? 2 : w<430 ? 3 : w<600 ? 4 : 5);
      for (let j=0; j<ticks; j++) {
        const i = first + Math.round((last-first)*j/Math.max(1,ticks-1));
        const date = points[i].date;
        const label = i===first || i===last ? date : last-first<260 ? date.slice(5) : date.slice(0,7);
        const anchor = i===last ? 'end' : i===first ? 'start' : 'middle';
        svgNode(svg, 'text', {x:i===last ? w-1 : x(i), y:h-5, 'text-anchor':anchor}, label);
      }
    }
    const green = '#197566';
    for (let i=first; i<=last;) {
      const kind = points[i].record_kind;
      if (points[i].score == null) { i++; continue; }
      const run = [];
      while (i<=last && points[i].score != null && points[i].record_kind === kind) {
        const cx = x(i), cy = y(points[i].score);
        if (kind === 'reconstructed') {
          svgNode(svg, 'path', {d:'M'+cx+' '+(cy-4)+'l4 4 -4 4 -4 -4Z', fill:'white', stroke:'#9a7b43'});
        } else {
          run.push(cx.toFixed(2) + ',' + cy.toFixed(2));
          if (!mini && kind==='original') svgNode(svg, 'circle', {cx,cy,r:2.2,fill:green});
        }
        i++;
      }
      if (run.length>1) {
        svgNode(svg, 'polyline', {points:run.join(' '), stroke:green, fill:'none',
          'stroke-width':mini?1.35:2, 'stroke-linecap':'round', 'stroke-linejoin':'round',
          'stroke-dasharray':!mini && kind==='historical_rebuild' ? '5.5 3.7' : 'none'});
      } else if (run.length===1) {
        svgNode(svg, 'circle', {cx:x(i-1), cy:y(points[i-1].score),r:2,fill:green});
      }
    }
    const end = points[last];
    if (end.score != null && end.record_kind !== 'reconstructed') {
      const cy = y(end.score);
      if (!mini) {
        svgNode(svg,'circle',{cx:right,cy,r:8.5,fill:green,'fill-opacity':.13});
        svgNode(svg,'rect',{x:right+10,y:cy-12,width:labelWidth,height:24,rx:5,fill:green});
        svgNode(svg,'text',{x:right+10+labelWidth/2,y:cy+4.5,'text-anchor':'middle',class:'history-end'},endLabel);
      }
      svgNode(svg,'circle',{cx:right,cy,r:mini?2.4:4.6,fill:green,stroke:mini?'none':'white','stroke-width':1.6});
    }
    if (!mini) {
      cursor = svgNode(svg,'line',{y1:top,y2:bottom,stroke:'#718b93','stroke-dasharray':'3 3'});
      dot = svgNode(svg,'circle',{r:4,fill:'white',stroke:green,'stroke-width':2});
      hidePoint();
    }
    box.replaceChildren(fragment);
  }
  function hidePoint() {
    cursor.setAttribute('visibility','hidden');
    dot.setAttribute('visibility','hidden');
    readout.hidden = true;
  }
  function showPoint() {
    if (!geometry || !panel.open) return;
    const i = Number(slider.value), point = points[i], x = geometry.x(i);
    cursor.setAttribute('x1', x);
    cursor.setAttribute('x2', x);
    cursor.setAttribute('visibility','visible');
    dot.setAttribute('cx', x);
    dot.setAttribute('cy', geometry.y(point.score ?? 0));
    dot.setAttribute('visibility',point.score == null ? 'hidden' : 'visible');
    historyReadout(panel, point);
    readout.hidden = false;
    readout.classList.toggle('at-left', x > chart.clientWidth/2);
    slider.setAttribute('aria-valuetext', readout.textContent);
  }
  function pointAt(event) {
    if (!geometry) return;
    const fraction = (event.clientX-chart.getBoundingClientRect().left-geometry.left)/(geometry.right-geometry.left);
    slider.value = start + Math.round(fraction * (points.length-1-start));
    showPoint();
  }
  chart.addEventListener('pointermove', pointAt);
  chart.addEventListener('pointerdown', pointAt);
  chart.addEventListener('pointerleave', e => { if (e.pointerType==='mouse') hidePoint(); });
  slider.addEventListener('focus', showPoint);
  slider.addEventListener('input', showPoint);
  slider.addEventListener('blur', hidePoint);
  panel.addEventListener('keydown', e => { if (e.key==='Escape') hidePoint(); });
  for (const button of buttons) button.addEventListener('click', () => {
    const months = Number(button.dataset.months);
    const cutoff = new Date(points.at(-1).date);
    const day = cutoff.getUTCDate();
    cutoff.setUTCMonth(cutoff.getUTCMonth()-months+1, 0);
    cutoff.setUTCDate(Math.min(day,cutoff.getUTCDate()));
    const from = cutoff.toISOString().slice(0,10);
    start = months ? points.findIndex(p => p.date >= from) : 0;
    for (const b of buttons) b.setAttribute('aria-pressed', String(b===button));
    slider.min = start;
    slider.value = slider.max;
    slider.removeAttribute('aria-valuetext');
    draw();
  });
  panel.classList.add('trend-ready');
  panel.addEventListener('toggle',draw);
  const observer = new ResizeObserver(draw);
  observer.observe(spark);
  observer.observe(chart);
  draw();
}
document.querySelectorAll('.history-trend').forEach(mountScoreTrend);


// Evidence tabs do not alter strategy windows, accounts or the URL.
function setScoreEffectMode(root, mode) {
  root.querySelectorAll('[data-score-effect-mode]').forEach(button => button.setAttribute('aria-pressed', String(button.dataset.scoreEffectMode === mode)));
  root.querySelectorAll('[data-score-effect-panel]').forEach(panel => {panel.hidden = panel.dataset.scoreEffectPanel !== mode;});
}
document.addEventListener('click', event => {
  const button = event.target.closest('[data-score-effect-mode]');
  if (button) setScoreEffectMode(button.closest('.score-effects'), button.dataset.scoreEffectMode);
});

const factorPreview = document.querySelector('[data-factor-preview]');
if (factorPreview) {
  const showCatalogue = async () => {
    try {
      const response = await fetch('/api/factor-library?view=summary');
      if (!response.ok) throw new Error('目录未取到');
      const catalogue = await response.json();
      if (!catalogue.version) {
        factorPreview.textContent = '该时点尚无已发布目录。';
        return;
      }
      const note = document.createElement('p');
      const exceptions = catalogue.production.runs.filter(run => run.status !== '已出分');
      const status = exceptions.length === 1
        ? [exceptions[0].asset, exceptions[0].use, exceptions[0].status].join(' ')
        : exceptions.length + ' 笔需查看';
      const notes = [catalogue.production.period];
      if (exceptions.length) notes.push(status);
      if (catalogue.production.outside) notes.push('资格外实用 '+catalogue.production.outside+' 项');
      if (catalogue.production.unverified) notes.push('资格证据不足 '+catalogue.production.unverified+' 项');
      note.textContent = notes.join(' · ');
      const table = document.createElement('table');
      const heading = table.createTHead().insertRow();
      for (const label of ['层级','特征数','主要类别','数据来源举例']) {
        const th = document.createElement('th');
        th.scope = 'col';
        th.textContent = label;
        heading.append(th);
      }
      const tbody = table.createTBody();
      for (const layer of catalogue.levels) {
        const tr = tbody.insertRow();
        const link = document.createElement('a');
        link.href = '/factor-library#list?' + new URLSearchParams({l:layer.level});
        link.textContent = layer.level + ' ' + layer.name;
        tr.insertCell().append(link);
        const countLink = document.createElement('a');
        countLink.href = link.href;
        countLink.textContent = Number(layer.count).toLocaleString('zh-CN');
        countLink.setAttribute('aria-label', layer.level + ' ' + countLink.textContent + ' 个特征');
        tr.insertCell().append(countLink);
        tr.insertCell().textContent = layer.topics.join('、');
        tr.insertCell().textContent = layer.sources.join('、');
      }
      factorPreview.replaceChildren(note,table);
    } catch {
      factorPreview.textContent = '暂时无法读取因子目录。';
    }
  };
  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting)) {
      observer.disconnect();
      showCatalogue();
    }
  }, { rootMargin: '150px' });
  observer.observe(factorPreview.parentElement);
}
