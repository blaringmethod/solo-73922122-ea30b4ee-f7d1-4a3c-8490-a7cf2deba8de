/* Dispatcher console. Server is the source of truth; polling keeps it fresh. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

const state = { data: null, pollTimer: null, routeDirty: false };

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('zh-CN', { hour12: false });
}

function fmtDateTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', { hour12: false });
}

function flash(message, kind = 'ok') {
  const el = $('#flash');
  el.hidden = false;
  el.className = `flash ${kind}`;
  el.textContent = message;
  clearTimeout(flash.timer);
  flash.timer = setTimeout(() => { el.hidden = true; }, 6000);
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  let body = null;
  try { body = await res.json(); } catch (_) { /* ignore */ }
  if (!res.ok) {
    const err = new Error(body?.error?.message || `请求失败 (${res.status})`);
    err.body = body;
    err.status = res.status;
    throw err;
  }
  return body;
}

const STATUS_TEXT = { open: '待领单', running: '行驶中', completed: '已完成' };
const REQ_TEXT = {
  pending: '待司机确认', accepted: '司机已同意', returned: '已退回', declined: '司机拒绝',
};
const REQ_REASON = {
  original_started: '司机已在本机报过起站，补传后退回',
  original_progress: '司机已本机报站，补传后退回',
  original_completed: '司机已按原单报完',
  driver_accepted: '司机接受换单',
  driver_declined: '司机拒绝换单',
};

function renderRoute() {
  const route = state.data.route;
  if (!route) return;
  $('#route-start').textContent = route.start_stop;
  $('#route-end').textContent = route.end_stop;
  $('#route-version').textContent = `版本 v${route.id} · ${fmtDateTime(route.created_at)}`;
  const preview = $('#route-preview');
  preview.innerHTML = route.stops.map((s, i) => {
    const cls = (i === 0 || i === route.stops.length - 1) ? 'fixed' : '';
    return `<li class="${cls}">${esc(s)}</li>`;
  }).join('');
  if (!state.routeDirty) {
    $('#route-stops').value = route.middle_stops.join('\n');
    $('#route-note').value = '';
  }
}

function progressBar(progress, order) {
  if (!progress || !order) return '<span class="muted">无路单</span>';
  const stops = order.stops;
  return `<div class="bar" title="${progress.next_index}/${progress.total_stops}">
    ${stops.map((s, i) => {
      const hit = progress.applied.find((a) => a.stop_idx === i);
      const isNext = i === progress.next_index && !progress.complete;
      const cls = hit ? 'done' : (isNext ? 'next' : '');
      const time = hit ? fmtTime(hit.reported_at) : '';
      // Only call it a catch-up upload when the phone's timestamp is clearly
      // older than the moment the server received it.
      const lag = hit ? new Date(hit.received_at) - new Date(hit.reported_at) : 0;
      const when = lag > 60000 ? `<em>${fmtTime(hit.received_at)} 补传</em>` : '';
      return `<div class="stop ${cls}">
        <span class="dot"></span>
        <span class="name">${esc(s)}</span>
        <span class="t">${esc(time)}${when}</span>
      </div>`;
    }).join('')}
  </div>`;
}

function renderTrip(trip) {
  const order = trip.order;
  const progress = trip.progress;
  const pct = progress ? Math.round(100 * progress.next_index / progress.total_stops) : 0;
  const pending = trip.pending_request;
  const last = trip.last_request;
  const history = trip.orders.length > 1
    ? `<details class="orders"><summary>历史路单 ${trip.orders.length - 1} 张</summary>
        ${trip.orders.slice(0, -1).map((o) => `<div class="order-row">
          <span>第 ${o.seq} 单 · 版本 v${o.route_version_id}</span>
          <span class="pill ${o.status}">${o.status === 'superseded' ? '已被换下' : o.status === 'completed' ? '已报完' : '当前'}</span>
          <span class="muted">${esc(o.stops.join(' → '))}</span>
        </div>`).join('')}
      </details>` : '';

  const handover = pending
    ? `<div class="handover pending">
        <div>
          <strong>待确认换单 #${pending.id}</strong>
          <span class="muted">${fmtTime(pending.requested_at)} · ${esc(pending.note || '绕行调整')}</span>
        </div>
        <div class="muted">等待司机在司机页同意；司机同意后才会按办理时最新停站表发新单。</div>
      </div>`
    : last
      ? `<div class="handover ${last.status}">
          <span>换单 #${last.id} · ${REQ_TEXT[last.status] || last.status}</span>
          <span class="muted">${esc(REQ_REASON[last.resolved_reason] || last.resolved_reason || '')}</span>
        </div>`
      : '';

  const canRequest = (trip.status === 'running' || trip.status === 'open')
    && progress && progress.next_index === 0 && !pending;
  const claimNote = trip.status === 'open'
    ? '<p class="hint">司机尚未领单。如司机断网未同步，仍可申请换单；司机同意时会同时补领单。</p>'
    : '';
  return `<article class="trip" data-trip="${trip.id}">
    <div class="trip-head">
      <div>
        <h3>${esc(trip.code)} <span class="muted">${esc(trip.vehicle)} · ${esc(trip.driver_name)}</span></h3>
        <span class="pill ${trip.status}">${STATUS_TEXT[trip.status] || trip.status}</span>
        ${order ? `<span class="pill v">路单 #${order.id} · 版本 v${order.route_version_id}</span>` : ''}
      </div>
      <div class="trip-actions">
        <a class="link" href="${esc(trip.driver_url)}" target="_blank" rel="noopener">司机页 ↗</a>
        <button class="ghost small copy" data-url="${esc(trip.driver_url)}">复制链接</button>
        ${canRequest ? `<button class="primary small request" data-trip="${trip.id}">申请换单</button>` : ''}
      </div>
    </div>
    ${claimNote}
    ${order ? `<div class="order-line">
      <span>停站 ${progress.next_index}/${progress.total_stops}（${pct}%）</span>
      ${progress.complete ? '<span class="pill completed">已全部报到</span>' : ''}
    </div>${progressBar(progress, order)}` : ''}
    ${handover}
    ${history}
    <details class="raw"><summary>已收到的到站明细</summary>
      ${progress && progress.applied.length
        ? `<table><thead><tr><th>#</th><th>停站</th><th>到站时间</th><th>收到时间</th></tr></thead><tbody>
            ${progress.applied.map((a) => `<tr>
              <td>${a.stop_idx + 1}</td><td>${esc(order.stops[a.stop_idx])}</td>
              <td>${fmtDateTime(a.reported_at)}</td><td>${fmtDateTime(a.received_at)}</td>
            </tr>`).join('')}
          </tbody></table>`
        : '<p class="muted">尚无到站</p>'}
    </details>
  </article>`;
}

function render() {
  if (!state.data) return;
  renderRoute();
  const trips = state.data.trips;
  $('#trips').innerHTML = trips.length
    ? trips.map(renderTrip).join('')
    : '<p class="muted">还没有车次，先在右上方新增。</p>';
}

async function load() {
  try {
    state.data = await api('/api/dispatch');
    $('#net').className = 'pill ok';
    $('#net').textContent = '在线';
    render();
  } catch (err) {
    $('#net').className = 'pill bad';
    $('#net').textContent = '连接中断';
  }
  $('#clock').textContent = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  clearTimeout(state.pollTimer);
  state.pollTimer = setTimeout(load, 4000);
}

document.addEventListener('click', async (ev) => {
  const copyBtn = ev.target.closest('.copy');
  if (copyBtn) {
    const url = `${location.origin}${copyBtn.dataset.url}`;
    try {
      await navigator.clipboard.writeText(url);
      flash(`已复制司机页链接：${url}`);
    } catch (_) {
      window.prompt('复制司机页链接', url);
    }
    return;
  }

  const reqBtn = ev.target.closest('.request');
  if (reqBtn) {
    const tripId = reqBtn.dataset.trip;
    const note = window.prompt('换单说明（可留空）', '前方道路施工，改走备用停站');
    if (note === null) return;
    reqBtn.disabled = true;
    try {
      await api(`/api/trips/${tripId}/handover`, {
        method: 'POST',
        body: JSON.stringify({ note }),
      });
      flash('已提交换单申请，等待司机在司机页确认。');
      await load();
    } catch (err) {
      flash(err.message, 'bad');
      reqBtn.disabled = false;
    }
  }
});

$('#route-form').addEventListener('input', () => { state.routeDirty = true; });
$('#route-reset').addEventListener('click', () => {
  state.routeDirty = false;
  renderRoute();
});
$('#route-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const middle = $('#route-stops').value.split('\n').map((s) => s.trim()).filter(Boolean);
  if (!middle.length) { flash('中间停站不能为空', 'bad'); return; }
  try {
    const res = await api('/api/route', {
      method: 'PUT',
      body: JSON.stringify({ middle_stops: middle, note: $('#route-note').value }),
    });
    state.routeDirty = false;
    state.data = res.state;
    render();
    flash(`已保存停站表 v${res.route.id}。已发出的路单不受影响；之后的换单按此版本办理。`);
  } catch (err) {
    flash(err.message, 'bad');
  }
});

$('#new-trip').addEventListener('click', async () => {
  const vehicle = $('#new-vehicle').value.trim();
  const driver_name = $('#new-driver').value.trim();
  if (!vehicle || !driver_name) { flash('请填写车牌和司机姓名', 'bad'); return; }
  try {
    state.data = await api('/api/trips', {
      method: 'POST',
      body: JSON.stringify({ vehicle, driver_name }),
    });
    $('#new-vehicle').value = '';
    $('#new-driver').value = '';
    render();
    flash('已新增车次并生成第一张路单。');
  } catch (err) {
    flash(err.message, 'bad');
  }
});

$('#refresh').addEventListener('click', () => { load(); });

load();
