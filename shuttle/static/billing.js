/* Outsourced shuttle billing verification panel (dispatcher console).
 *
 * The server owns all scheduling logic; this script only collects up to six
 * fully reported, not-yet-booked trips of one vehicle, lets the dispatcher
 * widen either endpoint to an inclusive whole-second gate interval, shows the
 * feasible earliest/latest range for every endpoint, and posts a batch only
 * when every endpoint is forced to a single value.
 */

const bill = {
  vehicles: [],
  vehicle: '',
  selected: new Set(),
  gates: {},          // tripId -> {start_lo, start_hi, end_lo, end_hi} input strings
  preview: null,
  ledger: [],
};

const MAX_BATCH = 6;

function pad2(n) { return String(n).padStart(2, '0'); }

function epochToInput(epoch) {
  const d = new Date(epoch * 1000);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`
    + `T${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}

function inputToEpoch(value) {
  if (!value) return null;
  const ms = Date.parse(value);
  if (Number.isNaN(ms)) return null;
  return Math.floor(ms / 1000);
}

function inputToIso(value) {
  const epoch = inputToEpoch(value);
  return epoch === null ? null : new Date(epoch * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z');
}

function fmtDuration(seconds) {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return `${pad2(h)}:${pad2(m)}:${pad2(s)}（${seconds} 秒）`;
}

function currentVehicleData() {
  return bill.vehicles.find((v) => v.vehicle === bill.vehicle) || null;
}

function renderVehicleSelect() {
  const sel = $('#billing-vehicle');
  const previous = bill.vehicle;
  sel.innerHTML = bill.vehicles.length
    ? bill.vehicles.map((v) => {
      const extra = v.candidate_count
        ? `（${v.candidate_count} 趟待核定 / 已入账 ${v.booked_count}）`
        : `（待核定 0 / 已入账 ${v.booked_count}）`;
      return `<option value="${esc(v.vehicle)}">${esc(v.vehicle)}${esc(extra)}</option>`;
    }).join('')
    : '<option value="">暂无车辆</option>';
  if (previous && bill.vehicles.some((v) => v.vehicle === previous)) {
    sel.value = previous;
  } else {
    const firstWithCandidates = bill.vehicles.find((v) => v.candidate_count > 0);
    bill.vehicle = (firstWithCandidates || bill.vehicles[0] || {}).vehicle || '';
    sel.value = bill.vehicle;
  }
}

function renderCandidates() {
  const data = currentVehicleData();
  const box = $('#billing-candidates');
  if (!data) {
    box.innerHTML = '<p class="muted">暂无车辆。</p>';
    return;
  }
  if (!data.candidates.length) {
    box.innerHTML = '<p class="muted">该车没有「已报完且未入账」的车次。</p>';
    return;
  }
  const blocks = data.blocks.length
    ? data.blocks.map((b) =>
      `${fmtDateTime(new Date(b.lo * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z'))} → `
      + `${fmtDateTime(new Date(b.hi * 1000).toISOString().replace(/\.\d{3}Z$/, 'Z'))}`).join('；')
    : '';
  const capReached = bill.selected.size >= MAX_BATCH;
  box.innerHTML = `
    <div class="billing-pick-head">
      <span>勾选本批车次（同车牌，至多 ${MAX_BATCH} 趟，已选 <strong id="bill-pick-count">${bill.selected.size}</strong> 趟）</span>
      ${blocks ? `<span class="muted">已入账占用时段：${esc(blocks)}</span>` : ''}
    </div>
    <div class="billing-pick-list">
      ${data.candidates.map((c) => {
        const checked = bill.selected.has(c.trip_id);
        const disabled = !checked && capReached;
        return `<label class="bill-pick ${disabled ? 'disabled' : ''}">
          <input type="checkbox" class="bill-pick-check" data-trip="${c.trip_id}"
            ${checked ? 'checked' : ''} ${disabled ? 'disabled' : ''}>
          <span class="bill-code">${esc(c.code)} · ${esc(c.driver_name)}</span>
          <span class="muted">${esc(c.start_stop)} ${fmtDateTime(c.start_iso)} → ${esc(c.end_stop)} ${fmtDateTime(c.end_iso)}</span>
        </label>`;
      }).join('')}
    </div>`;
}

function syncEditorsToState() {
  $$('#billing-editors .bill-editor[data-trip]').forEach((row) => {
    bill.gates[Number(row.dataset.trip)] = {
      start_lo: row.querySelector('.g-start-lo').value,
      start_hi: row.querySelector('.g-start-hi').value,
      end_lo: row.querySelector('.g-end-lo').value,
      end_hi: row.querySelector('.g-end-hi').value,
    };
  });
}

function renderEditors() {
  const data = currentVehicleData();
  const box = $('#billing-editors');
  if (!data || !bill.selected.size) {
    box.innerHTML = '';
    return;
  }
  const picked = data.candidates.filter((c) => bill.selected.has(c.trip_id));
  box.innerHTML = picked.map((c) => {
    const saved = bill.gates[c.trip_id] || {};
    const g = {
      start_lo: saved.start_lo || epochToInput(c.start_epoch),
      start_hi: saved.start_hi || epochToInput(c.start_epoch),
      end_lo: saved.end_lo || epochToInput(c.end_epoch),
      end_hi: saved.end_hi || epochToInput(c.end_epoch),
    };
    bill.gates[c.trip_id] = g;
    return `<div class="bill-editor" data-trip="${c.trip_id}">
      <div class="bill-editor-head">
        <strong>${esc(c.code)} · ${esc(c.driver_name)}</strong>
        <span class="muted">原报 ${fmtDateTime(c.start_iso)} → ${fmtDateTime(c.end_iso)}</span>
        <button type="button" class="ghost small bill-reset" data-trip="${c.trip_id}">恢复原报</button>
      </div>
      <div class="bill-grid">
        <label>起点区间（含端点）
          <span class="bill-range">
            <input type="datetime-local" step="1" class="g-start-lo" value="${esc(g.start_lo)}">
            <em>至</em>
            <input type="datetime-local" step="1" class="g-start-hi" value="${esc(g.start_hi)}">
          </span>
        </label>
        <label>终点区间（含端点）
          <span class="bill-range">
            <input type="datetime-local" step="1" class="g-end-lo" value="${esc(g.end_lo)}">
            <em>至</em>
            <input type="datetime-local" step="1" class="g-end-hi" value="${esc(g.end_hi)}">
          </span>
        </label>
      </div>
    </div>`;
  }).join('');
}

function renderPreview() {
  const box = $('#billing-preview-box');
  const p = bill.preview;
  if (!p) {
    box.hidden = true;
    box.innerHTML = '';
    $('#billing-book').disabled = true;
    return;
  }
  box.hidden = false;
  const banner = p.bookable
    ? '<p class="flash ok">每趟起终时刻在全部可行排法中均唯一，可整批入账。</p>'
    : p.feasible
      ? '<p class="flash bad">存在可行排法，但部分车次的起/终时刻不唯一：请凭门岗记录收窄区间后再试，暂不能入账。</p>'
      : '<p class="flash bad">无解：所选车次在给定区间下无法排成互不重叠、且不占用已入账时段的车程。</p>';
  box.innerHTML = `
    ${banner}
    <table class="bill-table">
      <thead><tr>
        <th>车次</th><th>原报起 / 终</th><th>起点最早 ~ 最晚</th><th>终点最早 ~ 最晚</th>
        <th>计费秒数范围</th><th>状态</th>
      </tr></thead>
      <tbody>
        ${p.trips.map((r) => {
          const status = !r.feasible
            ? '<span class="pill bad">无解</span>'
            : r.unique
              ? '<span class="pill completed">唯一</span>'
              : '<span class="pill warn">不唯一</span>';
          return `<tr class="${r.feasible ? '' : 'row-bad'}">
            <td>${esc(r.code)}<br><span class="muted">${esc(r.driver_name)}</span></td>
            <td>${fmtDateTime(r.reported_start_iso)}<br>${fmtDateTime(r.reported_end_iso)}</td>
            <td>${fmtDateTime(r.start_min_iso)}<br>${fmtDateTime(r.start_max_iso)}</td>
            <td>${fmtDateTime(r.end_min_iso)}<br>${fmtDateTime(r.end_max_iso)}</td>
            <td>${r.feasible ? `${r.bill_seconds_min} ~ ${r.bill_seconds_max} 秒` : '—'}</td>
            <td>${status}</td>
          </tr>`;
        }).join('')}
      </tbody>
    </table>`;
  $('#billing-book').disabled = !p.bookable;
}

function renderLedger() {
  const box = $('#billing-ledger');
  if (!bill.ledger.length) {
    box.innerHTML = '<p class="muted">尚无入账批次。</p>';
    return;
  }
  box.innerHTML = bill.ledger.map((b) => `
    <details class="bill-batch" ${bill.ledger[0].batch_id === b.batch_id ? 'open' : ''}>
      <summary>批次 #${b.batch_id} · ${esc(b.vehicle)} · ${fmtDateTime(b.created_at)}
        ${b.note ? `· ${esc(b.note)}` : ''} · ${b.entries.length} 趟</summary>
      <table class="bill-table">
        <thead><tr><th>车次</th><th>司机</th><th>核定起点</th><th>核定终点</th><th>计费秒数</th></tr></thead>
        <tbody>
          ${b.entries.map((e) => `<tr>
            <td>${esc(e.code)}</td><td>${esc(e.driver_name)}</td>
            <td>${fmtDateTime(e.start_iso)}</td><td>${fmtDateTime(e.end_iso)}</td>
            <td>${fmtDuration(e.bill_seconds)}</td>
          </tr>`).join('')}
        </tbody>
      </table>
    </details>`).join('');
}

function renderBilling() {
  renderVehicleSelect();
  renderCandidates();
  renderEditors();
  renderPreview();
  renderLedger();
}

function buildPayload() {
  const data = currentVehicleData();
  const picked = data.candidates.filter((c) => bill.selected.has(c.trip_id));
  return {
    vehicle: bill.vehicle,
    note: $('#billing-note').value.trim(),
    trips: picked.map((c) => {
      const g = bill.gates[c.trip_id] || {};
      const gates = {};
      [['start_lo', 'start_lo'], ['start_hi', 'start_hi'], ['end_lo', 'end_lo'], ['end_hi', 'end_hi']]
        .forEach(([field, key]) => {
          const iso = inputToIso(g[key]);
          if (iso !== null) gates[field] = iso;
        });
      return { trip_id: c.trip_id, gates };
    }),
  };
}

async function loadBilling() {
  try {
    const [vehRes, ledgerRes] = await Promise.all([
      api('/api/billing/vehicles'),
      api('/api/billing/ledger'),
    ]);
    bill.vehicles = vehRes.vehicles;
    bill.ledger = ledgerRes.batches;
    // drop selections that disappeared (booked elsewhere or no longer valid)
    const data = currentVehicleData();
    const valid = new Set((data ? data.candidates : []).map((c) => c.trip_id));
    bill.selected = new Set([...bill.selected].filter((id) => valid.has(id)));
    if (!bill.selected.size) bill.preview = null;
    renderBilling();
  } catch (err) {
    flash(`计费数据加载失败：${err.message}`, 'bad');
  }
}

$('#billing-vehicle').addEventListener('change', (ev) => {
  bill.vehicle = ev.target.value;
  bill.selected.clear();
  bill.gates = {};
  bill.preview = null;
  renderBilling();
});

$('#billing-refresh').addEventListener('click', () => { loadBilling(); });

$('#billing-candidates').addEventListener('change', (ev) => {
  const check = ev.target.closest('.bill-pick-check');
  if (!check) return;
  const id = Number(check.dataset.trip);
  if (check.checked) {
    if (bill.selected.size >= MAX_BATCH) {
      check.checked = false;
      flash(`每批最多选择 ${MAX_BATCH} 趟`, 'bad');
      return;
    }
    bill.selected.add(id);
  } else {
    bill.selected.delete(id);
    delete bill.gates[id];
  }
  bill.preview = null;
  renderCandidates();
  renderEditors();
  renderPreview();
});

$('#billing-editors').addEventListener('change', (ev) => {
  if (ev.target.matches('input[type="datetime-local"]')) {
    syncEditorsToState();
    bill.preview = null;
    renderPreview();
  }
});

$('#billing-editors').addEventListener('click', (ev) => {
  const btn = ev.target.closest('.bill-reset');
  if (!btn) return;
  const id = Number(btn.dataset.trip);
  const c = currentVehicleData().candidates.find((x) => x.trip_id === id);
  if (!c) return;
  bill.gates[id] = {
    start_lo: epochToInput(c.start_epoch),
    start_hi: epochToInput(c.start_epoch),
    end_lo: epochToInput(c.end_epoch),
    end_hi: epochToInput(c.end_epoch),
  };
  bill.preview = null;
  renderEditors();
  renderPreview();
});

$('#billing-preview').addEventListener('click', async () => {
  if (!bill.vehicle) { flash('请先选择车牌', 'bad'); return; }
  if (!bill.selected.size) { flash('请先勾选至少一个车次', 'bad'); return; }
  syncEditorsToState();
  try {
    bill.preview = await api('/api/billing/preview', {
      method: 'POST',
      body: JSON.stringify(buildPayload()),
    });
    renderPreview();
    if (bill.preview.bookable) {
      flash('试排完成：各车次起终时刻唯一，可以整批入账。');
    } else if (bill.preview.feasible) {
      flash('试排完成：存在可行排法但时刻不唯一，已列出最早/最晚范围。', 'bad');
    } else {
      flash('试排结果：无解，请调整门岗区间或车次选择。', 'bad');
    }
  } catch (err) {
    bill.preview = null;
    renderPreview();
    flash(err.message, 'bad');
  }
});

$('#billing-book').addEventListener('click', async () => {
  if (!bill.preview || !bill.preview.bookable) return;
  const count = bill.preview.trips.length;
  if (!window.confirm(`确认将所选 ${count} 趟车整批入账？提交时会按当前账目重新核对，冲突则整批退回。`)) {
    return;
  }
  try {
    const res = await api('/api/billing/book', {
      method: 'POST',
      body: JSON.stringify(buildPayload()),
    });
    flash(`已入账批次 #${res.batch_id}，共 ${res.preview.trips.length} 趟；核定时段与计费秒数已记录。`);
    bill.selected.clear();
    bill.gates = {};
    bill.preview = null;
    $('#billing-note').value = '';
    await loadBilling();
  } catch (err) {
    flash(`入账被整批退回：${err.message}（原有账目未改动）`, 'bad');
    await loadBilling();
  }
});

loadBilling();
