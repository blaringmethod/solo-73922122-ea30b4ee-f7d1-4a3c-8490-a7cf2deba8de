/*
 * Driver page client.
 *
 * Design:
 *  - Every tap writes a report to localStorage *first* (event_id, order_id,
 *    stop_idx, client timestamp).  Uploading is a separate, retried step, so an
 *    already-open page keeps working with no network.
 *  - The queue is only cleared when the server answers for that event.  If the
 *    answer is lost the same event_id is sent again and the server records it
 *    once ("duplicate").
 *  - Handover acceptance is stored as an intent before the request is sent and
 *    stays until a response is applied.  While it exists reporting is paused.
 *    The server's accept is idempotent, so a retry after a lost response
 *    returns the same new order.
 *  - Locally queued reports are always tied to their order id and are never
 *    counted towards a different (new) order.
 */
(() => {
  'use strict';

  const TOKEN = window.__TOKEN__;
  const STORE_KEY = `shuttle.driver.v2.${TOKEN}`;
  const POLL_MS = 2500;
  const MAX_EVENTS = 200;

  const $ = (sel, root = document) => root.querySelector(sel);
  const app = $('#app');

  const STATUS_TEXT = { open: '待领单', running: '行驶中', completed: '已完成' };
  const REQ_TEXT = {
    pending: '待你确认', accepted: '已换新单', returned: '已退回', declined: '已拒绝',
  };
  const REQ_REASON = {
    original_started: '你已在本机报过起站，须照原单报完；补传后换单申请已退回',
    original_progress: '你已在本机报过站，须照原单报完；补传后换单申请已退回',
    original_completed: '你已按原单报完，换单申请已退回',
    driver_accepted: '你已同意换单',
    driver_declined: '你已拒绝换单',
  };

  let demoOffline = false;
  let syncing = false;
  let netDown = false;

  const nowIso = () => new Date().toISOString();
  const online = () => !demoOffline && navigator.onLine !== false;

  function loadStore() {
    try {
      const raw = localStorage.getItem(STORE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.version === 2) return parsed;
      }
    } catch (_) { /* corrupt storage is treated as empty */ }
    return {
      version: 2,
      snapshot: null,
      events: [],
      claimedLocal: false,
      claimPending: false,
      acceptIntent: null,
      loseNextResponse: false,
      lastSync: null,
      log: [],
    };
  }

  let store = loadStore();

  function save() {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify(store));
    } catch (err) {
      addLog(`本机存储失败：${err.message}`, 'bad');
    }
  }

  function addLog(text, kind = 'ok') {
    store.log.unshift({ at: nowIso(), text, kind });
    store.log = store.log.slice(0, 60);
  }

  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function fmtTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function fmtDateTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString('zh-CN', { hour12: false });
  }

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return `ev-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  // ------------------------------------------------------------------ API
  async function api(path, options = {}) {
    const res = await fetch(path, {
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      ...options,
    });
    let body = null;
    try { body = await res.json(); } catch (_) { /* non-JSON error page */ }
    if (!res.ok) {
      const err = new Error(body?.error?.message || `请求失败 (${res.status})`);
      err.status = res.status;
      err.code = body?.error?.code;
      err.body = body;
      throw err;
    }
    netDown = false;
    return body;
  }

  function isNetworkError(err) {
    return err instanceof TypeError || err?.name === 'TypeError';
  }

  // -------------------------------------------------------------- snapshot
  function applyState(state) {
    if (!state || !state.trip) return;
    store.snapshot = state;
    // Sticky: a local claim is never forgotten just because the server has not
    // received it yet.  Server confirmation only ever upgrades it.
    if (state.trip.claimed) {
      store.claimedLocal = true;
      store.claimPending = false;
    }
    if (state.request && ['returned', 'declined'].includes(state.request.status)) {
      if (store.acceptIntent && store.acceptIntent.request_id === state.request.id) {
        store.acceptIntent = null;
      }
    }
    store.lastSync = nowIso();
  }

  function currentOrder() {
    return store.snapshot?.order || null;
  }

  function localApplied(orderId) {
    const set = new Set();
    const snap = store.snapshot;
    if (snap?.order?.id === orderId && snap.progress) {
      (snap.progress.applied || []).forEach((a) => set.add(a.stop_idx));
    }
    store.events.filter((e) => e.order_id === orderId).forEach((e) => set.add(e.stop_idx));
    return set;
  }

  function localNextIndex(order) {
    if (!order) return 0;
    const set = localApplied(order.id);
    let i = 0;
    while (set.has(i)) i += 1;
    return i;
  }

  function pendingForOrder(orderId) {
    return store.events.filter((e) => e.order_id === orderId).length;
  }

  function isPaused() {
    return Boolean(store.acceptIntent);
  }

  // --------------------------------------------------------------- actions
  function reportNext() {
    const order = currentOrder();
    if (!order) return;
    if (isPaused()) return;
    if (!store.claimedLocal) return;
    if (order.status !== 'active') return;
    const idx = localNextIndex(order);
    if (idx >= order.stops.length) return;
    if (localApplied(order.id).has(idx)) return;
    const event = {
      event_id: uuid(),
      order_id: order.id,
      stop_idx: idx,
      reported_at: nowIso(),
    };
    store.events.push(event);
    store.log.unshift({
      at: event.reported_at,
      text: `报到：${order.stops[idx]}（路单 #${order.id} 第 ${idx + 1} 站）${online() ? '' : '，已存本机待补传'}`,
      kind: online() ? 'ok' : 'warn',
    });
    store.log = store.log.slice(0, 60);
    save();
    render();
    if (online()) sync();
  }

  async function claim() {
    if (!store.claimedLocal) {
      store.claimedLocal = true;
      store.claimPending = true;
      addLog('已领单，可开始逐站报到（领单会与报到一起补传）', 'ok');
      save();
      render();
    }
    if (online()) sync();
  }

  function setAcceptIntent(requestId, discardResponse) {
    store.acceptIntent = { request_id: requestId, at: nowIso(), discarded: false };
    store.loseNextResponse = Boolean(discardResponse);
    // Pause reporting immediately, before the request is even sent.
    addLog(`已同意换单 #${requestId}，暂停报站，正在领取新单…`, 'warn');
    save();
    render();
    if (online()) sync();
  }

  function decline(requestId) {
    if (!online()) {
      addLog('拒绝换单需要联网，请恢复网络后再操作', 'bad');
      save();
      render();
      return;
    }
    api(`/api/driver/${TOKEN}/handover/${requestId}/decline`, { method: 'POST', body: '{}' })
      .then((res) => {
        applyState(res.state);
        addLog(`已拒绝换单 #${requestId}，继续按原单报站`, 'ok');
        save();
        render();
      })
      .catch((err) => {
        addLog(`拒绝失败：${err.message}`, 'bad');
        save();
        render();
      });
  }

  // ---------------------------------------------------------------- syncing
  function recordResults(results, batch) {
    for (const result of results) {
      const event = batch.find((e) => e.event_id === result.event_id);
      if (!event) continue;
      const name = nameFor(event);
      if (result.status === 'applied') {
        store.log.unshift({
          at: nowIso(),
          text: `已上传：${name}（第 ${event.stop_idx + 1} 站）`,
          kind: 'ok',
        });
      } else if (result.status === 'duplicate') {
        store.log.unshift({ at: nowIso(), text: `重发去重：${name} 已记过一次`, kind: 'ok' });
      } else if (result.status === 'superseded' || result.status === 'unknown_order') {
        store.log.unshift({
          at: nowIso(), text: `未生效：${name} 属于已换下的旧单，不影响新单`, kind: 'warn',
        });
      } else if (result.status === 'already_reported') {
        store.log.unshift({ at: nowIso(), text: `已记过：${name}`, kind: 'ok' });
      } else {
        store.log.unshift({
          at: nowIso(), text: `未采纳（${result.status}）：${name}`, kind: 'warn',
        });
      }
    }
    store.log = store.log.slice(0, 60);
  }

  async function uploadEvents() {
    if (!store.events.length) return;
    const batch = store.events.slice(0, MAX_EVENTS);
    let res;
    try {
      res = await api(`/api/driver/${TOKEN}/arrivals`, {
        method: 'POST',
        body: JSON.stringify({ events: batch }),
      });
    } catch (err) {
      if (err.code === 'not_claimed') {
        // The claim was lost (or never uploaded).  Keep the local claim intent
        // so the next sync uploads it before retrying these events.
        store.claimPending = true;
      }
      throw err;
    }
    const handled = new Set();
    for (const result of res.results || []) handled.add(result.event_id);
    recordResults(res.results || [], batch);
    store.events = store.events.filter((e) => !handled.has(e.event_id));
    if (res.state) applyState(res.state);
  }

  function nameFor(event) {
    const snap = store.snapshot;
    if (snap?.order?.id === event.order_id) return snap.order.stops[event.stop_idx] || `第 ${event.stop_idx + 1} 站`;
    return `第 ${event.stop_idx + 1} 站`;
  }

  async function fetchState() {
    const state = await api(`/api/driver/${TOKEN}/state`);
    applyState(state);
  }

  async function retryAccept() {
    const intent = store.acceptIntent;
    if (!intent) return;
    let res;
    const sentEvents = store.events.slice();
    try {
      res = await api(`/api/driver/${TOKEN}/handover/${intent.request_id}/accept`, {
        method: 'POST',
        body: JSON.stringify({ pending_events: sentEvents }),
      });
    } catch (err) {
      if (isNetworkError(err)) {
        netDown = true;
        addLog('领取新单响应未收到，保持暂停，恢复后重试同一张新单', 'warn');
        save();
        return;
      }
      if (err.status === 404) {
        store.acceptIntent = null;
        addLog('换单申请不存在或已失效，继续按当前路单报站', 'bad');
        save();
        return;
      }
      throw err;
    }

    // The request was processed (accept is idempotent).  Note any queued
    // reports that were uploaded along with it.
    recordResults(res.results || [], sentEvents);

    if (res.conflict) {
      // Returned because local progress reached the server first, or the
      // request was already settled.  These writes are authoritative.
      const sentIds = new Set(sentEvents.map((e) => e.event_id));
      store.events = store.events.filter((e) => !sentIds.has(e.event_id));
      store.acceptIntent = null;
      if (res.state) applyState(res.state);
      addLog(
        res.request?.status === 'returned'
          ? '换单申请已退回：你在本机已报站，须照原单报完'
          : `换单未成立：${res.conflict.message}`,
        'warn',
      );
      save();
      return;
    }

    // A demo "lost response" discards this answer on purpose; the next sync
    // retries and receives the same order, so no second order is created.
    if (store.loseNextResponse) {
      store.loseNextResponse = false;
      intent.discarded = true;
      addLog('演练：新单响应丢失，保持暂停；重连后将领回同一张新单', 'warn');
      save();
      return;
    }

    store.events = [];
    store.acceptIntent = null;
    store.loseNextResponse = false;
    if (res.state) applyState(res.state);
    const order = res.order;
    addLog(
      order
        ? `已领到新单 #${order.id}（第 ${order.seq} 单 · 停站表 v${order.route_version_id}），恢复逐站报到`
        : '已换单，等待新路单',
      'ok',
    );
    save();
  }

  function needsLocalClaimUpload() {
    const snap = store.snapshot;
    if (!snap) return false;
    // A local claim taken while offline must be uploaded even while the page
    // is paused for a handover; otherwise the new order could never be used.
    return store.claimedLocal && !snap.trip.claimed;
  }

  async function claimRemote() {
    const state = await api(`/api/driver/${TOKEN}/claim`, { method: 'POST', body: '{}' });
    store.claimPending = false;
    applyState(state);
    addLog('领单已同步到调度页', 'ok');
  }

  async function sync() {
    if (syncing || !online()) { render(); return; }
    syncing = true;
    try {
      if (needsLocalClaimUpload()) {
        try {
          await claimRemote();
        } catch (err) {
          if (err.code === 'completed') {
            // The trip was already completed by another page/session.
            store.claimedLocal = true;
            store.claimPending = false;
            applyState(err.body?.state || (await api(`/api/driver/${TOKEN}/state`)));
            addLog('该车次已完成，无需再报到', 'warn');
            netDown = false;
            return;
          }
          throw err;
        }
      }
      if (store.acceptIntent) {
        await retryAccept();
        if (!store.acceptIntent) await fetchState().catch(() => {});
      } else {
        if (store.events.length) await uploadEvents();
        else await fetchState();
      }
      netDown = false;
    } catch (err) {
      if (isNetworkError(err)) {
        netDown = true;
      } else if (err.code === 'not_claimed') {
        netDown = false;
        addLog('报到被退回：领单尚未同步，正在补领单', 'warn');
        try { await claimRemote(); } catch (_) { /* next tick */ }
      } else {
        netDown = false;
        addLog(`同步失败：${err.message}`, 'bad');
      }
    } finally {
      syncing = false;
      save();
      render();
    }
  }

  // ---------------------------------------------------------------- render
  function statusPill() {
    const el = $('#net');
    if (demoOffline) {
      el.className = 'pill offline';
      el.textContent = '演练暂停上传';
    } else if (!online() || netDown) {
      el.className = 'pill offline';
      el.textContent = '离线 · 本机记站';
    } else {
      el.className = 'pill ok';
      el.textContent = '在线';
    }
    const q = $('#queue');
    q.hidden = store.events.length === 0;
    q.textContent = `${store.events.length} 条待补传`;
    const toggle = $('#demo-offline');
    if (toggle) toggle.checked = demoOffline;
  }

  function stopList(order) {
    if (!order) return '<p class="muted">暂无路单</p>';
    const applied = localApplied(order.id);
    const serverApplied = new Set((store.snapshot?.progress?.applied || []).map((a) => a.stop_idx));
    const next = localNextIndex(order);
    const paused = isPaused();
    return `<ol class="stop-list">${order.stops.map((stop, i) => {
      let cls = '';
      let tag = '';
      if (applied.has(i)) {
        cls = 'done';
        const queued = pendingForOrder(order.id) > 0 && !serverApplied.has(i);
        tag = queued
          ? `<em class="local">本机已报 · 待补传</em>`
          : `<em>${fmtTime((store.snapshot?.progress?.applied || []).find((a) => a.stop_idx === i)?.reported_at)}</em>`;
      } else if (i === next && order.status === 'active') {
        cls = paused ? 'paused-next' : 'next';
      }
      const fixed = (i === 0 || i === order.stops.length - 1) ? 'fixed' : '';
      return `<li class="${cls} ${fixed}">
        <span class="idx">${i + 1}</span>
        <span class="name">${esc(stop)}${i === 0 ? '<small>起点</small>' : i === order.stops.length - 1 ? '<small>终点</small>' : ''}</span>
        ${tag}
      </li>`;
    }).join('')}</ol>`;
  }

  function handoverPanel() {
    const snap = store.snapshot;
    if (!snap) return '';
    const pending = snap.pending_request;
    const last = snap.request;
    const order = snap.order;
    const local = order ? localApplied(order.id) : new Set();
    const localProgress = local.size > 0;
    const paused = isPaused();

    if (paused) {
      return `<section class="card handover paused">
        <h2>已同意换单 · 暂停报站</h2>
        <p>正在领取新单。即使响应丢失，恢复网络后也会领回<strong>同一张新单</strong>，不会重复换单。</p>
        <p class="muted">如一直无法连接，请保持此页面；恢复后自动继续。</p>
      </section>`;
    }

    if (pending) {
      const preview = snap.latest_route;
      const previewStops = preview ? preview.stops : [];
      const blocked = localProgress;
      return `<section class="card handover pending" data-request="${pending.id}">
        <h2>调度申请换单 <span class="pill warn">待你确认</span></h2>
        <p>${esc(pending.note || '前方绕行，需调整中间停站')} · ${fmtDateTime(pending.requested_at)}</p>
        <div class="route-preview">
          <span class="muted">当前最新停站表（v${preview?.id ?? '?'}）；你同意后按受理那一刻的最新版发新单：</span>
          <div class="chips">${previewStops.map((s, i) =>
            `<span class="chip ${i === 0 || i === previewStops.length - 1 ? 'fixed' : ''}">${esc(s)}</span>`,
          ).join('<span class="arrow">→</span>')}</div>
        </div>
        ${blocked
          ? `<p class="warn-text">你已在本机报过站，必须照原单报完。补传后这条换单申请会自动退回。</p>
             <button class="ghost block" disabled>不可同意（本机已有报到）</button>`
          : `<div class="row">
               <button class="primary block" id="accept-handover">同意换单</button>
               <button class="ghost block" id="decline-handover">拒绝</button>
             </div>
             <label class="demo-inline"><input type="checkbox" id="lose-response" ${store.loseNextResponse ? 'checked' : ''}> 演练：同意后丢弃新单响应</label>`}
      </section>`;
    }

    if (last && ['accepted', 'returned', 'declined'].includes(last.status)) {
      const cls = last.status === 'accepted' ? 'ok' : 'warn';
      return `<section class="card handover done ${cls}">
        <strong>换单 #${last.id} · ${REQ_TEXT[last.status]}</strong>
        <p class="muted">${esc(REQ_REASON[last.resolved_reason] || '')}</p>
      </section>`;
    }
    return '';
  }

  function render() {
    const snap = store.snapshot;
    statusPill();
    if (!snap) {
      app.innerHTML = `<section class="card error">
        <h2>无法读取路单</h2>
        <p>${online() ? '服务器暂时不可用。' : '当前无网络，且本机尚未缓存过路单。'}</p>
        <button class="primary" id="retry">重试</button>
      </section>`;
      return;
    }

    const trip = snap.trip;
    const order = snap.order;
    const claimed = store.claimedLocal || trip.claimed;
    const complete = snap.progress?.complete || order?.status === 'completed' || trip.status === 'completed';
    const next = order ? localNextIndex(order) : 0;
    const queuedHere = order ? pendingForOrder(order.id) : 0;

    let action = '';
    if (!claimed) {
      action = `<button class="primary big" id="claim">领单，开始报到</button>
        <p class="muted center">领单后按当前路单逐站报到。断网时也能点，联网后自动同步。</p>`;
    } else if (isPaused()) {
      action = `<button class="primary big" disabled>暂停报站 · 正在领取新单</button>`;
    } else if (complete) {
      action = `<div class="done-banner">全部停站已报到 ✓</div>`;
    } else if (order && order.status === 'active') {
      const stop = order.stops[next];
      action = `<button class="primary big" id="report">报到：${esc(stop)} <small>第 ${next + 1}/${order.stops.length} 站</small></button>
        ${queuedHere ? `<p class="muted center">其中 ${queuedHere} 条为本机暂存，联网后自动补传</p>` : ''}`;
    }

    const routeLine = order
      ? `<div class="meta">
           <span>路单 #${order.id} · 第 ${order.seq} 单 · 停站表 v${order.route_version_id}</span>
           <span class="pill ${trip.status === 'completed' ? 'completed' : claimed ? 'running' : 'open'}">${STATUS_TEXT[trip.status] || trip.status}${!trip.claimed && claimed ? '（待同步）' : ''}</span>
         </div>`
      : '';

    const logs = store.log.slice(0, 8).map((l) =>
      `<li class="${l.kind}"><time>${fmtTime(l.at)}</time><span>${esc(l.text)}</span></li>`,
    ).join('');

    app.innerHTML = `
      <section class="card trip-card">
        <div class="trip-title">
          <h1>${esc(trip.code)}</h1>
          <div class="muted">${esc(trip.vehicle)} · ${esc(trip.driver_name)}</div>
        </div>
        ${routeLine}
        ${handoverPanel()}
        <div class="action">${action}</div>
        <h2 class="stops-title">停站与报到进度</h2>
        ${stopList(order)}
        <p class="sync-note">最近同步：${store.lastSync ? fmtDateTime(store.lastSync) : '尚未同步'}
          ${!online() ? ' · 当前离线，报到只存本机' : netDown ? ' · 连接异常，稍后自动重试' : ''}</p>
      </section>
      <section class="card log-card">
        <h2>本机记录</h2>
        <ul class="log">${logs || '<li class="muted">暂无</li>'}</ul>
      </section>`;

    const retry = $('#retry');
    if (retry) retry.addEventListener('click', () => sync());
  }

  // --------------------------------------------------------------- events
  app.addEventListener('click', (ev) => {
    const t = ev.target.closest('button');
    if (!t) return;
    if (t.id === 'claim') claim();
    if (t.id === 'report') reportNext();
    if (t.id === 'accept-handover') {
      const pending = store.snapshot?.pending_request;
      if (!pending) return;
      const lose = $('#lose-response')?.checked || false;
      setAcceptIntent(pending.id, lose);
    }
    if (t.id === 'decline-handover') {
      const pending = store.snapshot?.pending_request;
      if (pending) decline(pending.id);
    }
  });

  document.addEventListener('change', (ev) => {
    if (ev.target.id === 'demo-offline') {
      demoOffline = ev.target.checked;
      addLog(demoOffline ? '演练：已暂停上传，报到只存本机' : '演练：恢复上传，开始补传', demoOffline ? 'warn' : 'ok');
      save();
      render();
      if (!demoOffline) sync();
    }
    if (ev.target.id === 'lose-response') {
      store.loseNextResponse = ev.target.checked;
      save();
    }
  });

  window.addEventListener('online', () => { netDown = false; addLog('网络已恢复，开始补传', 'ok'); save(); render(); sync(); });
  window.addEventListener('offline', () => { netDown = true; addLog('网络断开，报到将存本机', 'warn'); save(); render(); });

  render();
  sync();
  setInterval(sync, POLL_MS);
})();
