# 园区接驳车 · 临时绕行调度台

Flask + SQLite 的小系统，用于园区接驳车临时绕行时的调度：

- **调度页 `/`**：改中间停站表（起讫站固定）、新增车次、查看每台车的路单、已收到的到站进度、
  待确认的换单申请。
- **司机页 `/driver/<token>`**：每车次一个链接；司机领单后按单逐站报到。页面离线可用，
  断网时把到站先记在本机，恢复网络后自动补传，重发只记一次。
- **换单**：调度发起申请 → 司机同意 → 才按「受理那一刻」的最新停站表生成新路单。
  司机已在本机报过起站（即使还没传到调度）时，补传会退回换单申请，必须照原单报完。
  司机同意后立即暂停报站；若新单响应丢失，重连仍领回同一张新单。旧单的报站不会推进新单。

## 快速启动（Docker Compose）

```bash
docker compose up --build
```

打开：

- 调度台：<http://localhost:8000/>
- 司机页：调度台每个车次卡片右侧的「司机页 ↗」链接（形如 `/driver/<token>`）

首次启动会自动建库并预置两辆车（T-001 / T-002）。

本地不带 Docker 运行：

```bash
python3 -m pip install -r requirements.txt
SHUTTLE_DB=./data/shuttle.db python3 -m shuttle      # http://127.0.0.1:8000
```

## 演示：断网报站遇上换单

1. 调度台点某车次的**司机页**，司机点「领单，开始报到」。
2. 司机页底部勾选 **演练：暂停上传**（模拟断网）。此时点「报到」仍能逐站记录，
   顶部显示「N 条待补传」。
3. 在此期间回到调度台：该车进度仍是 0（看不到司机的本机报到）。
   修改中间停站并点「保存为新版本」，再点该车次的「申请换单」。
4. 在司机页取消勾选 **演练：暂停上传**。页面自动补传：
   - 调度台的到站进度立刻出现；
   - 因为补传里包含起站，换单申请被自动**退回**，该车必须按原单继续报完。
5. 另一种换单路径：司机在线且未报站时，调度申请换单 → 司机页出现「同意换单」。
   勾选 **演练：同意后丢弃新单响应** 再同意：页面进入暂停，调度侧已生成新单；
   页面下一次同步会领回**同一张新单**并恢复报到。
6. 在司机页继续按新单报站；旧单此时已作废，任何旧单迟到报站都会被拒绝且不影响新单进度。

## 关键规则与实现

| 规则 | 实现 |
| --- | --- |
| 路单 = 某一版停站表的快照 | `trip_order.stops_json`，修改线路只新增 `route_version`，不动已发路单 |
| 每站只记一次 | `arrival` 上 `UNIQUE(order_id, event_id)` 与部分唯一索引 `UNIQUE(order_id, stop_idx) WHERE applied=1` |
| 断网补传、重发只记一次 | 客户端事件带 `event_id`，服务端命中重复返回 `duplicate`，不重复落库 |
| 按顺序报到 | 只接受 `stop_idx == 已应用站数`；跳站返回 `out_of_order` |
| 起站报过就不能换单 | 任何原单的真实进度都会把 `pending` 申请置为 `returned`（同事务） |
| 换单状态机 | `pending → accepted / returned / declined`，`UNIQUE INDEX ... WHERE status='pending'` 保证每车同时只有一个待确认 |
| 同意可重试 | 已 `accepted` 的申请再次受理直接返回同一 `new_order_id` |
| 同意后暂停 | 司机端把「同意意图」先写本机，存在期间不渲染报到按钮，直到拿到新单或收到退回 |
| 旧单不得推进新单 | 到站写入按 `order_id` 判定；`superseded` 路单只留审计记录（`applied=0`） |
| 并发安全 | 所有写操作走 `BEGIN IMMEDIATE`；gunicorn 单 worker 多线程 + WAL |

## 测试

服务端逻辑（无需浏览器）：

```bash
python3 -m pip install pytest
python3 -m pytest -q
```

浏览器端到端（需安装 Node 与 Playwright Chromium）：

```bash
npm install && npx playwright install chromium
SHUTTLE_DB=/tmp/e2e.db python3 -m shuttle &   # 默认 8000
BASE_URL=http://127.0.0.1:8000 node e2e/run.js
```

`e2e/run.js` 覆盖六个场景 51 项断言：断网报到与去重、断网起站补传后退回换单、
换单后暂停报站与新单响应丢失重领、浏览器真断网（含断网领单）后补传、
断网时同意换单重连领取、调度页展示。

## 目录

```
shuttle/
  __init__.py      应用工厂、建库与演示数据
  db.py            SQLite 连接、事务、表结构
  service.py       路单/到站/换单状态机与快照序列化
  routes.py        页面与 JSON API
  templates/       dispatch.html, driver.html, driver_missing.html
  static/          driver.js（离线队列）、dispatch.js、style.css
tests/test_flow.py 服务端规则测试
e2e/run.js         Playwright 端到端脚本
Dockerfile, docker-compose.yml
```

## 说明与边界

- 鉴权：司机页链接使用随机 token；调度页没有登录，仅适合内网演示。生产需加认证与 HTTPS。
- 单实例部署：SQLite 文件 + WAL，所有写操作 `BEGIN IMMEDIATE` 串行化，`docker-compose` 默认单 worker；
  多 worker 也可启动（已测 2/4 worker），但会话量更大时应换 PostgreSQL。
- 时间：客户端离线时间原样保存为 `reported_at`，服务器另记 `received_at`，调度页可区分补传。
