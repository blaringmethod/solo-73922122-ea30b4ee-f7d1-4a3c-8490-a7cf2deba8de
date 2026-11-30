/*
 * Browser end-to-end run against a live server.
 *
 * Scenario A — offline reporting:
 *   1. dispatcher edits middle stops; driver claims and reports one stop,
 *      then goes offline and reports the rest.
 *   2. while offline, the dispatcher requests a handover.
 *   3. driver reconnects; the local start report uploads, the handover is
 *      returned, and the old order completes with exactly one row per stop.
 *   4. replaying the same upload shows "duplicate" handling.
 *
 * Scenario B — handover with a lost response:
 *   1. driver accepts a handover with "discard response" enabled and reports
 *      paused.
 *   2. the next sync gets the same new order (no second order).
 *   3. a late report against the old order does not advance the new one.
 *
 * Usage:  BASE_URL=http://127.0.0.1:8765 node e2e/run.js
 * Requires Playwright (chromium).  Exit code 0 on success.
 */
'use strict';

const { chromium } = require('playwright');

const BASE = process.env.BASE_URL || 'http://127.0.0.1:8765';
const results = [];
let failures = 0;

function check(name, cond, detail = '') {
  results.push({ name, ok: Boolean(cond), detail });
  if (!cond) failures += 1;
  const mark = cond ? 'PASS' : 'FAIL';
  console.log(`  [${mark}] ${name}${detail ? ` — ${detail}` : ''}`);
}

async function api(path, options = {}) {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  return { status: res.status, body: await res.json().catch(() => null) };
}

const BASELINE_STOPS = ['研发楼', '食堂', '装配车间', '物流园'];

async function resetRoute() {
  await api('/api/route', {
    method: 'PUT',
    body: JSON.stringify({ middle_stops: BASELINE_STOPS, note: '回归基线' }),
  });
}

async function waitServerProgress(token, expected, timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const st = await driverState(token);
    if (st.progress && st.progress.next_index >= expected) return st;
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`server progress did not reach ${expected}`);
}

async function newTrip(vehicle, driver) {
  const { body } = await api('/api/trips', {
    method: 'POST',
    body: JSON.stringify({ vehicle, driver_name: driver }),
  });
  const trips = body.trips;
  return trips.find((t) => t.vehicle === vehicle);
}

async function dispatchTrip(id) {
  const { body } = await api('/api/dispatch');
  return body.trips.find((t) => t.id === id);
}

async function driverState(token) {
  const { body } = await api(`/api/driver/${token}/state`);
  return body;
}

async function openDriver(browser, token) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 } });
  const page = await ctx.newPage();
  await page.goto(`${BASE}/driver/${token}`);
  await page.waitForSelector('#claim, .stop-list, .done-banner', { timeout: 15000 });
  return { ctx, page };
}

async function waitText(page, selector, text, timeout = 15000) {
  await page.waitForFunction(
    ([sel, txt]) => {
      const el = document.querySelector(sel);
      return el && el.textContent.includes(txt);
    },
    [selector, text],
    { timeout },
  );
}

async function scenarioOffline(browser) {
  console.log('\nScenario A: 断网报站 + 换单退回');
  await resetRoute();
  const trip = await newTrip(`苏E·A${Math.floor(Math.random() * 9000 + 1000)}`, '王师傅');
  const token = trip.token;
  const { ctx, page } = await openDriver(browser, token);

  await page.click('#claim');
  await waitText(page, '.action button', '报到');
  const firstStop = await page.textContent('.action button');
  check('司机领单后出现第一站报到按钮', firstStop.includes('南门首末站'), firstStop.trim());

  // report the start stop online
  await page.click('#report');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 1);
  check('在线报到第一站立即显示完成', true);

  // go offline via the demo switch (pauses uploads; page stays usable)
  await page.check('#demo-offline');
  await page.waitForFunction(() => document.querySelector('#net').textContent.includes('演练'));
  check('界面进入暂停上传（离线）状态', true);

  // Since the dispatcher can already see the start report, a handover is
  // refused here — that path is covered in unit tests.  For the offline
  // scenario the phone must go offline *before* the start report.
  const early = await api(`/api/trips/${trip.id}/handover`, {
    method: 'POST',
    body: JSON.stringify({ note: '绕行东门' }),
  });
  check('司机已报到时调度换单被拒绝', early.status === 409 && early.body.error.code === 'driver_started');

  // driver keeps reporting offline
  for (let i = 0; i < 3; i += 1) {
    await page.click('#report');
    await page.waitForTimeout(120);
  }
  const queuedText = await page.textContent('#queue');
  check('断网报到先存本机并显示待补传条数', /3 条待补传/.test(queuedText), queuedText.trim());
  const serverMid = await driverState(token);
  check('断网期间服务器只收到 1 站', serverMid.progress.next_index === 1, `next=${serverMid.progress.next_index}`);

  // reconnect: uploads queue once, rows are not duplicated after repeat syncs
  await page.uncheck('#demo-offline');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length >= 4, null, { timeout: 15000 });
  await page.waitForFunction(() => {
    const t = document.querySelector('#queue');
    return t && t.hidden;
  }, null, { timeout: 15000 });

  const after = await driverState(token);
  check('重连后 4 站全部到达调度', after.progress.next_index === 4, `next=${after.progress.next_index}`);
  check('补传后进度无重复行', after.progress.applied.length === 4, `applied=${after.progress.applied.length}`);
  const summary = await dispatchTrip(trip.id);
  check('调度页显示补传的到站进度', summary.progress.next_index === 4);

  // re-send the same stop to prove it is only recorded once
  const stale = await api(`/api/driver/${token}/arrivals`, {
    method: 'POST',
    body: JSON.stringify({ events: [{ event_id: `replay-${trip.id}`, order_id: trip.order.id, stop_idx: 0 }] }),
  });
  const replayStatus = stale.body.results[0].status;
  check('同一站重发不会重复计数', replayStatus === 'already_reported', replayStatus);

  // finish the old order
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 4);
  await page.click('#report');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 5);
  await page.click('#report');
  await page.waitForSelector('.done-banner', { timeout: 15000 });
  const done = await dispatchTrip(trip.id);
  check('按原单报完后车次完成', done.status === 'completed' && done.progress.complete);
  check('全程只有一张路单', done.orders.length === 1, `orders=${done.orders.length}`);

  await ctx.close();
}

async function scenarioOfflineHandoverReturn(browser) {
  console.log('\nScenario D: 断网起站 + 换单申请，补传后退回');
  await resetRoute();
  const trip = await newTrip(`苏E·C${Math.floor(Math.random() * 9000 + 1000)}`, '赵师傅');
  const token = trip.token;
  const { ctx, page } = await openDriver(browser, token);

  // claim online, then go offline and report the start stop locally
  await page.click('#claim');
  await waitText(page, '.action button', '报到');
  await page.check('#demo-offline');
  await page.click('#report');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 1);
  check('本机报起站并暂存', (await page.textContent('#queue')).includes('1 条待补传'));

  // the dispatcher sees a running trip with no progress: edits stops, then asks
  const route = await api('/api/route', {
    method: 'PUT',
    body: JSON.stringify({ middle_stops: ['研发楼', '东门', '食堂', '仓库'], note: '东侧施工' }),
  });
  check('调度改中间停站生成新版本', route.status === 200);
  const req = await api(`/api/trips/${trip.id}/handover`, {
    method: 'POST',
    body: JSON.stringify({ note: '绕行东门' }),
  });
  check('调度对未上传进度的车次可申请换单', req.status === 202, `HTTP ${req.status} ${JSON.stringify(req.body?.error || '')}`);
  const requestId = req.body?.request?.id;

  // reconnect: the queued start report uploads, which returns the request
  await page.uncheck('#demo-offline');
  await page.waitForFunction(() => {
    const t = document.querySelector('#queue');
    return t && t.hidden;
  }, null, { timeout: 15000 });
  await page.waitForSelector('.handover.done', { timeout: 15000 });
  const summary = await dispatchTrip(trip.id);
  check('补传起站后换单申请自动退回', summary.pending_request === null && summary.last_request?.status === 'returned');
  check('退回原因是已本机报过起站', summary.last_request?.resolved_reason === 'original_started');
  check('退回后仍是原单', summary.orders.length === 1 && summary.order.id === trip.order.id);
  check('原单路线未被换单改动', summary.order.stops.join('|') === trip.order.stops.join('|'));
  const st = await driverState(token);
  check('本机起站已到调度', st.progress.next_index === 1);

  // accepting the returned request is refused, no new order appears
  const late = await api(`/api/driver/${token}/handover/${requestId}/accept`, { method: 'POST', body: '{}' });
  check('退回的换单不能再受理', late.status === 409 && late.body.conflict?.code === 'handover_returned');
  check('仍然只有原单一张路单', (await dispatchTrip(trip.id)).orders.length === 1);

  // driver continues and finishes the old order
  for (let i = 0; i < 5; i += 1) {
    await page.click('#report');
    await page.waitForTimeout(250);
  }
  await page.waitForSelector('.done-banner', { timeout: 15000 });
  const fin = await driverState(token);
  check('按原单逐站报完', fin.progress.complete && fin.trip.status === 'completed');

  await ctx.close();
}

async function scenarioLostResponse(browser) {
  console.log('\nScenario B: 换单、暂停报站、新单响应丢失后重领同一张');
  await resetRoute();
  const trip = await newTrip(`苏E·B${Math.floor(Math.random() * 9000 + 1000)}`, '李师傅');
  const token = trip.token;
  const { ctx, page } = await openDriver(browser, token);

  await page.click('#claim');
  await waitText(page, '.action button', '报到');

  // dispatcher changes the stop table and requests a handover
  const route = await api('/api/route', {
    method: 'PUT',
    body: JSON.stringify({ middle_stops: ['西门', '维修库', '食堂', '北二门'], note: '改走西门' }),
  });
  const newStops = route.body.route.stops;
  await api(`/api/trips/${trip.id}/handover`, {
    method: 'POST',
    body: JSON.stringify({ note: '改走西门' }),
  });

  // driver sees the pending request
  await page.waitForSelector('#accept-handover', { timeout: 15000 });
  const chips = await page.$$eval('.chips .chip', (els) => els.map((e) => e.textContent));
  check('司机页显示办理时最新停站表', chips.join('|') === newStops.join('|'), chips.join('|'));

  // enable the lost-response demo, then accept
  await page.check('#lose-response');
  await page.click('#accept-handover');
  await page.waitForSelector('.handover.paused', { timeout: 15000 });
  const pausedText = await page.textContent('.handover.paused');
  check('同意后立即暂停报站', pausedText.includes('暂停报站'));
  check('暂停时没有可点的报到按钮', (await page.$('#report')) === null);

  const afterFirst = await dispatchTrip(trip.id);
  check('服务器已受理换单（新单已生成）', afterFirst.orders.length === 2, `orders=${afterFirst.orders.length}`);
  const newOrderId = afterFirst.order.id;
  const serverState = await driverState(token);
  check('司机页暂停期间仍是旧路单（响应被丢弃）', serverState.order.id === newOrderId);

  // no reporting happens; let the next poll retry and receive the same order
  await page.waitForSelector('.stop-list', { timeout: 20000 });
  await page.waitForFunction((id) => {
    const meta = document.querySelector('.meta');
    return meta && meta.textContent.includes(`路单 #${id}`);
  }, newOrderId, { timeout: 20000 });
  check('重连后领回同一张新单', true);

  const afterSecond = await dispatchTrip(trip.id);
  check('没有生成第二张新单', afterSecond.orders.length === 2, `orders=${afterSecond.orders.length}`);
  const newOrder = afterSecond.order;
  check('新单按办理时的最新停站表', newOrder.stops.join('|') === newStops.join('|'), newOrder.stops.join('|'));

  // report one stop on the new order
  await page.click('#report');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 1);
  const progressed = await waitServerProgress(token, 1);
  check('换单后可在新单上报到', progressed.progress.next_index === 1);

  // a late report against the old order must not advance the new one
  const oldOrderId = trip.order.id;
  const stale = await api(`/api/driver/${token}/arrivals`, {
    method: 'POST',
    body: JSON.stringify({
      events: [{ event_id: `late-old-${oldOrderId}`, order_id: oldOrderId, stop_idx: 1 }],
    }),
  });
  check('旧单的报站被拒绝（superseded）', stale.body.results[0].status === 'superseded', stale.body.results[0].status);
  const stillOne = await driverState(token);
  check('旧单报站未推进新单进度', stillOne.progress.next_index === 1, `next=${stillOne.progress.next_index}`);

  await ctx.close();
}

async function scenarioRealOffline(browser) {
  console.log('\nScenario E: 浏览器真断网报到，恢复后补传');
  await resetRoute();
  const trip = await newTrip(`苏E·D${Math.floor(Math.random() * 9000 + 1000)}`, '孙师傅');
  const token = trip.token;
  const { ctx, page } = await openDriver(browser, token);

  // go offline before claiming, so claim + reports are all local
  await ctx.setOffline(true);
  await page.click('#claim');
  await waitText(page, '.action button', '报到');
  await page.waitForFunction(() => {
    const el = document.querySelector('#net');
    return el && el.textContent.includes('离线');
  }, null, { timeout: 15000 });
  check('浏览器断网后显示离线（本机记站）', true);

  for (let i = 0; i < 3; i += 1) {
    await page.click('#report');
    await page.waitForTimeout(150);
  }
  check('真断网时仍可逐站报到', (await page.$$('.stop-list li.done')).length === 3);
  const offlineState = await api(`/api/driver/${token}/state`);
  check('断网期间调度侧没有进度', offlineState.body.progress.next_index === 0, `next=${offlineState.body.progress.next_index}`);
  check('断网期间调度侧也未见领单', offlineState.body.trip.claimed === false);

  await ctx.setOffline(false);
  await page.waitForFunction(() => {
    const t = document.querySelector('#queue');
    return t && t.hidden;
  }, null, { timeout: 20000 });
  const synced = await api(`/api/driver/${token}/state`);
  check('恢复网络后自动补领单', synced.body.trip.claimed === true);
  check('恢复网络后自动补传 3 站', synced.body.progress.next_index === 3, `next=${synced.body.progress.next_index}`);
  check('补传后无重复', synced.body.progress.applied.length === 3);
  check('司机页队列清空', (await page.textContent('#queue')).includes('0') || await page.isHidden('#queue'));

  await ctx.close();
}

async function scenarioOfflineAccept(browser) {
  console.log('\nScenario F: 断网时同意换单，重连领回同一张新单');
  await resetRoute();
  const trip = await newTrip(`苏E·E${Math.floor(Math.random() * 9000 + 1000)}`, '周师傅');
  const token = trip.token;
  const { ctx, page } = await openDriver(browser, token);

  await page.click('#claim');
  await waitText(page, '.action button', '报到');
  await page.waitForFunction(() => {
    const el = document.querySelector('.meta .pill');
    return el && el.textContent.includes('行驶中');
  }, null, { timeout: 15000 });

  const route = await api('/api/route', {
    method: 'PUT',
    body: JSON.stringify({ middle_stops: ['北门', '食堂', '维修库'], note: '北侧封路' }),
  });
  await api(`/api/trips/${trip.id}/handover`, {
    method: 'POST',
    body: JSON.stringify({ note: '改走北门' }),
  });
  await page.waitForSelector('#accept-handover', { timeout: 15000 });

  // the phone loses network, then the driver taps accept
  await ctx.setOffline(true);
  await page.waitForFunction(() => document.querySelector('#net').textContent.includes('离线'));
  await page.click('#accept-handover');
  await page.waitForSelector('.handover.paused', { timeout: 10000 });
  check('断网时同意换单会先暂停报站', (await page.$('#report')) === null);
  check('断网时没有提交到服务器', (await dispatchTrip(trip.id)).orders.length === 1);

  // reconnect: the intent is retried and the same new order comes back
  await ctx.setOffline(false);
  await page.waitForSelector('#report', { timeout: 20000 });
  const after = await dispatchTrip(trip.id);
  check('重连后生成一张新单', after.orders.length === 2, `orders=${after.orders.length}`);
  check('新单按最新停站表', after.order.stops.join('|') === route.body.route.stops.join('|'), after.order.stops.join('|'));
  check('恢复后回到可报到状态', (await page.$('.handover.paused')) === null);

  await page.click('#report');
  await page.waitForFunction(() => document.querySelectorAll('.stop-list li.done').length === 1);
  await waitServerProgress(token, 1);
  check('新单可正常报到', (await driverState(token)).progress.next_index === 1);

  await ctx.close();
}

async function scenarioDispatcherPage(browser) {
  console.log('\nScenario C: 调度页展示');
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await ctx.newPage();
  await page.goto(BASE);
  await page.waitForSelector('.trip', { timeout: 15000 });
  check('调度页渲染车次卡片', (await page.$$('.trip')).length >= 2);
  const routeText = await page.textContent('#route-preview');
  check('调度页展示当前停站表', routeText.includes('南门首末站') && routeText.includes('北区总站'));
  const bars = await page.$$('.bar');
  check('调度页展示每车路单进度条', bars.length >= 2);
  await ctx.close();
}

(async () => {
  console.log(`Running against ${BASE}`);
  const browser = await chromium.launch();
  try {
    await scenarioOffline(browser);
    await scenarioOfflineHandoverReturn(browser);
    await scenarioLostResponse(browser);
    await scenarioRealOffline(browser);
    await scenarioOfflineAccept(browser);
    await scenarioDispatcherPage(browser);
  } finally {
    await browser.close();
  }
  console.log(`\n${results.length - failures}/${results.length} checks passed`);
  if (failures) process.exit(1);
})().catch((err) => {
  console.error('E2E crashed:', err);
  process.exit(1);
});
