"""Domain logic for trips, route versions, arrivals and handovers.

Invariants enforced here (and backed by schema constraints):

* an order is a snapshot of one route version;
* arrivals are scoped to an order, so an arrival for a superseded order can
  never advance the replacement order;
* an arrival event is applied at most once (``event_id``) and a stop is
  completed at most once per order;
* a pending handover is automatically returned as soon as the original order
  receives progress (including a start report uploaded after reconnecting);
* accepting a handover is idempotent: retries return the same new order.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from typing import Any, Iterable

from .errors import ApiError

MAX_MIDDLE_STOPS = 30
MAX_EVENTS = 200


def utcnow() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def normalize_reported_at(value: Any) -> str:
    """Accept a client-supplied offline timestamp, otherwise use server time."""
    if isinstance(value, str) and 0 < len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return utcnow()
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (
            parsed.astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    return utcnow()


# ---------------------------------------------------------------------------
# serialisation


def route_version_dict(row) -> dict:
    middle = json.loads(row["middle_stops"])
    return {
        "id": row["id"],
        "start_stop": row["start_stop"],
        "end_stop": row["end_stop"],
        "middle_stops": middle,
        "stops": [row["start_stop"], *middle, row["end_stop"]],
        "note": row["note"],
        "created_at": row["created_at"],
    }


def order_dict(row) -> dict:
    stops = json.loads(row["stops_json"])
    return {
        "id": row["id"],
        "trip_id": row["trip_id"],
        "seq": row["seq"],
        "route_version_id": row["route_version_id"],
        "stops": stops,
        "total_stops": len(stops),
        "status": row["status"],
        "handover_request_id": row["handover_request_id"],
        "created_at": row["created_at"],
    }


def request_dict(row) -> dict | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "trip_id": row["trip_id"],
        "from_order_id": row["from_order_id"],
        "status": row["status"],
        "note": row["note"],
        "requested_at": row["requested_at"],
        "resolved_at": row["resolved_at"],
        "resolved_reason": row["resolved_reason"],
        "new_order_id": row["new_order_id"],
    }


def arrival_dict(row) -> dict:
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "stop_idx": row["stop_idx"],
        "reported_at": row["reported_at"],
        "received_at": row["received_at"],
        "applied": bool(row["applied"]),
        "reason": row["reason"],
    }


# ---------------------------------------------------------------------------
# route versions


def latest_route(db):
    return db.execute(
        "SELECT * FROM route_version ORDER BY id DESC LIMIT 1"
    ).fetchone()


def create_initial_route(
    db,
    start_stop: str = "南门首末站",
    end_stop: str = "北区总站",
    middle_stops: Iterable[str] = ("研发楼", "食堂", "装配车间", "物流园"),
) -> int:
    existing = db.execute("SELECT id FROM route_version LIMIT 1").fetchone()
    if existing:
        return existing["id"]
    now = utcnow()
    cur = db.execute(
        "INSERT INTO route_version (start_stop, end_stop, middle_stops, note, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            start_stop,
            end_stop,
            json.dumps(list(middle_stops), ensure_ascii=False),
            "初始线路",
            now,
        ),
    )
    return int(cur.lastrowid)


def update_route(db, middle_stops: list[str], note: str) -> dict:
    if not isinstance(middle_stops, list) or any(
        not isinstance(s, str) for s in middle_stops
    ):
        raise ApiError(400, "invalid_stops", "中间停站必须是字符串列表")
    cleaned = [s.strip() for s in middle_stops if s and s.strip()]
    if len(cleaned) > MAX_MIDDLE_STOPS:
        raise ApiError(400, "too_many_stops", f"中间停站最多 {MAX_MIDDLE_STOPS} 个")
    latest = latest_route(db)
    if latest is None:
        raise ApiError(500, "no_route", "线路尚未初始化")
    if cleaned == json.loads(latest["middle_stops"]):
        return route_version_dict(latest)
    note = (note or "").strip()[:200]
    now = utcnow()
    cur = db.execute(
        "INSERT INTO route_version (start_stop, end_stop, middle_stops, note, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            latest["start_stop"],
            latest["end_stop"],
            json.dumps(cleaned, ensure_ascii=False),
            note or "绕行调整",
            now,
        ),
    )
    return route_version_dict(
        db.execute("SELECT * FROM route_version WHERE id = ?", (cur.lastrowid,)).fetchone()
    )


def route_history(db, limit: int = 10) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM route_version ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [route_version_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# trips and orders


def create_trip(db, vehicle: str, driver_name: str, code: str | None = None) -> dict:
    vehicle = (vehicle or "").strip()
    driver_name = (driver_name or "").strip()
    if not vehicle or not driver_name:
        raise ApiError(400, "invalid_trip", "车辆和司机姓名不能为空")
    if not code:
        number = db.execute("SELECT COUNT(*) AS n FROM trip").fetchone()["n"] + 1
        code = f"T-{number:03d}"
    code = code.strip()[:40]
    latest = latest_route(db)
    if latest is None:
        raise ApiError(500, "no_route", "线路尚未初始化")
    now = utcnow()
    token = secrets.token_urlsafe(18)
    try:
        cur = db.execute(
            "INSERT INTO trip (code, vehicle, driver_name, token, status, created_at)"
            " VALUES (?, ?, ?, ?, 'open', ?)",
            (code, vehicle[:40], driver_name[:40], token, now),
        )
    except Exception as exc:  # sqlite3.IntegrityError without importing it here
        if "UNIQUE" in str(exc):
            raise ApiError(409, "duplicate_code", "车次编号已存在") from exc
        raise
    trip_id = int(cur.lastrowid)
    stops = route_version_dict(latest)["stops"]
    order_cur = db.execute(
        "INSERT INTO trip_order (trip_id, seq, route_version_id, stops_json, status, created_at)"
        " VALUES (?, 1, ?, ?, 'active', ?)",
        (
            trip_id,
            latest["id"],
            json.dumps(stops, ensure_ascii=False),
            now,
        ),
    )
    db.execute(
        "UPDATE trip SET active_order_id = ? WHERE id = ?",
        (order_cur.lastrowid, trip_id),
    )
    return get_trip(db, trip_id)


def get_trip(db, trip_id: int):
    return db.execute("SELECT * FROM trip WHERE id = ?", (trip_id,)).fetchone()


def get_trip_by_token(db, token: str):
    return db.execute("SELECT * FROM trip WHERE token = ?", (token,)).fetchone()


def get_order(db, order_id: int):
    return db.execute("SELECT * FROM trip_order WHERE id = ?", (order_id,)).fetchone()


def active_order(db, trip):
    if trip["active_order_id"] is None:
        return None
    return get_order(db, int(trip["active_order_id"]))


def order_progress(db, order_id: int) -> dict:
    order = get_order(db, order_id)
    if order is None:
        raise ApiError(404, "order_not_found", "路单不存在")
    stops = json.loads(order["stops_json"])
    rows = db.execute(
        "SELECT * FROM arrival WHERE order_id = ? AND applied = 1 ORDER BY stop_idx",
        (order_id,),
    ).fetchall()
    applied = [arrival_dict(r) for r in rows]
    return {
        "order_id": order_id,
        "total_stops": len(stops),
        "next_index": len(applied),
        "complete": len(applied) >= len(stops),
        "applied": applied,
    }


def pending_request(db, trip_id: int):
    return db.execute(
        "SELECT * FROM handover_request WHERE trip_id = ? AND status = 'pending'"
        " ORDER BY id DESC LIMIT 1",
        (trip_id,),
    ).fetchone()


def latest_request(db, trip_id: int):
    return db.execute(
        "SELECT * FROM handover_request WHERE trip_id = ? ORDER BY id DESC LIMIT 1",
        (trip_id,),
    ).fetchone()


def claim_trip(db, trip) -> dict:
    order = active_order(db, trip)
    if order is None:
        raise ApiError(409, "no_order", "该车次没有路单")
    if trip["status"] == "completed" or order["status"] == "completed":
        raise ApiError(409, "completed", "该车次已完成")
    if trip["status"] == "open":
        now = utcnow()
        db.execute(
            "UPDATE trip SET status = 'running', claimed_at = ? WHERE id = ? AND status = 'open'",
            (now, trip["id"]),
        )
        trip = get_trip(db, trip["id"])
    return trip


# ---------------------------------------------------------------------------
# arrivals


def _insert_event(
    db,
    order,
    event: dict,
    *,
    applied: bool,
    reason: str | None,
    received_at: str,
) -> dict:
    cur = db.execute(
        "INSERT INTO arrival (order_id, event_id, stop_idx, reported_at, received_at, applied, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            order["id"],
            event["event_id"],
            event["stop_idx"],
            event["reported_at"],
            received_at,
            1 if applied else 0,
            reason,
        ),
    )
    return {
        "event_id": event["event_id"],
        "order_id": order["id"],
        "stop_idx": event["stop_idx"],
        "status": "applied" if applied else reason,
        "applied": applied,
        "message": None,
    }


def _validate_event(raw: Any) -> dict:
    if not isinstance(raw, dict):
        raise ApiError(400, "invalid_event", "到站事件格式错误")
    event_id = raw.get("event_id")
    if not isinstance(event_id, str) or not 0 < len(event_id) <= 80:
        raise ApiError(400, "invalid_event", "event_id 缺失或过长")
    try:
        stop_idx = int(raw.get("stop_idx"))
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_event", "stop_idx 必须是整数") from exc
    try:
        order_id = int(raw.get("order_id"))
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_event", "order_id 必须是整数") from exc
    if stop_idx < 0:
        raise ApiError(400, "invalid_event", "stop_idx 不能为负数")
    return {
        "event_id": event_id,
        "order_id": order_id,
        "stop_idx": stop_idx,
        "reported_at": normalize_reported_at(raw.get("reported_at")),
    }


def _auto_return_pending(db, trip_id: int, reason: str) -> bool:
    now = utcnow()
    cur = db.execute(
        "UPDATE handover_request SET status = 'returned', resolved_at = ?, resolved_reason = ?"
        " WHERE trip_id = ? AND status = 'pending'",
        (now, reason, trip_id),
    )
    return cur.rowcount > 0


def ingest_arrivals(db, trip, raw_events: Iterable[Any]) -> list[dict]:
    """Apply a batch of driver arrivals. Must run inside ``write_tx``."""
    events = [_validate_event(e) for e in raw_events]
    if len(events) > MAX_EVENTS:
        raise ApiError(413, "too_many_events", "单批最多 200 条到站")
    if trip["status"] == "open":
        raise ApiError(409, "not_claimed", "请先在司机页领单")
    results = []
    trip_id = trip["id"]
    for event in events:
        order = db.execute(
            "SELECT * FROM trip_order WHERE id = ? AND trip_id = ?",
            (event["order_id"], trip_id),
        ).fetchone()
        if order is None:
            results.append(
                {
                    "event_id": event["event_id"],
                    "order_id": event["order_id"],
                    "stop_idx": event["stop_idx"],
                    "status": "unknown_order",
                    "applied": False,
                    "message": "该路单不属于本车次",
                }
            )
            continue

        duplicate = db.execute(
            "SELECT * FROM arrival WHERE order_id = ? AND event_id = ?",
            (order["id"], event["event_id"]),
        ).fetchone()
        if duplicate is not None:
            results.append(
                {
                    "event_id": event["event_id"],
                    "order_id": order["id"],
                    "stop_idx": duplicate["stop_idx"],
                    "status": "duplicate",
                    "applied": bool(duplicate["applied"]),
                    "message": "重复事件，已忽略",
                }
            )
            continue

        received_at = utcnow()
        stops = json.loads(order["stops_json"])
        if event["stop_idx"] >= len(stops):
            results.append(
                _insert_event(
                    db,
                    order,
                    event,
                    applied=False,
                    reason="invalid_stop",
                    received_at=received_at,
                )
            )
            continue

        if order["status"] != "active":
            if order["status"] == "superseded":
                results.append(
                    _insert_event(
                        db,
                        order,
                        event,
                        applied=False,
                        reason="superseded",
                        received_at=received_at,
                    )
                )
                continue
            already = db.execute(
                "SELECT 1 FROM arrival WHERE order_id = ? AND stop_idx = ? AND applied = 1",
                (order["id"], event["stop_idx"]),
            ).fetchone()
            results.append(
                _insert_event(
                    db,
                    order,
                    event,
                    applied=False,
                    reason="already_reported" if already else "order_completed",
                    received_at=received_at,
                )
            )
            continue

        already = db.execute(
            "SELECT 1 FROM arrival WHERE order_id = ? AND stop_idx = ? AND applied = 1",
            (order["id"], event["stop_idx"]),
        ).fetchone()
        if already:
            results.append(
                _insert_event(
                    db,
                    order,
                    event,
                    applied=False,
                    reason="already_reported",
                    received_at=received_at,
                )
            )
            continue

        next_index = db.execute(
            "SELECT COUNT(*) AS n FROM arrival WHERE order_id = ? AND applied = 1",
            (order["id"],),
        ).fetchone()["n"]
        if event["stop_idx"] != next_index:
            results.append(
                _insert_event(
                    db,
                    order,
                    event,
                    applied=False,
                    reason="out_of_order",
                    received_at=received_at,
                )
            )
            continue

        results.append(
            _insert_event(
                db,
                order,
                event,
                applied=True,
                reason=None,
                received_at=received_at,
            )
        )
        # Any real progress on the original order invalidates a pending
        # handover.  This is the "upload after reconnect returns the request"
        # rule, applied even when the driver never pressed accept.
        reason = "original_started" if event["stop_idx"] == 0 else "original_progress"
        if event["stop_idx"] == len(stops) - 1:
            reason = "original_completed"
        _auto_return_pending(db, trip_id, reason)

        if event["stop_idx"] == len(stops) - 1:
            db.execute(
                "UPDATE trip_order SET status = 'completed' WHERE id = ?",
                (order["id"],),
            )
            current = get_trip(db, trip_id)
            if current["active_order_id"] == order["id"]:
                db.execute(
                    "UPDATE trip SET status = 'completed', completed_at = ? WHERE id = ?",
                    (received_at, trip_id),
                )
    return results


# ---------------------------------------------------------------------------
# handovers


def request_handover(db, trip, note: str = "") -> dict:
    order = active_order(db, trip)
    if order is None:
        raise ApiError(409, "no_order", "该车次没有路单")
    if trip["status"] == "completed" or order["status"] != "active":
        raise ApiError(409, "trip_completed" if trip["status"] == "completed" else "order_not_active",
                       "该车次已完成" if trip["status"] == "completed" else "当前路单不可换单")
    # A trip whose claim has not reached the dispatcher still shows as open;
    # the dispatcher may ask for a change there too, because the phone may be
    # offline with local progress the dispatcher cannot see yet.
    if trip["status"] not in ("open", "running"):
        raise ApiError(409, "not_claimed", "车次状态不允许换单")
    existing = pending_request(db, trip["id"])
    if existing is not None:
        raise ApiError(
            409,
            "handover_pending",
            "已有待确认的换单申请",
            {"request": request_dict(existing)},
        )
    progress = order_progress(db, order["id"])
    if progress["next_index"] > 0:
        raise ApiError(
            409,
            "driver_started",
            "司机已报到，须照原单报完，不能换单",
            {"progress": progress},
        )
    now = utcnow()
    cur = db.execute(
        "INSERT INTO handover_request (trip_id, from_order_id, status, note, requested_at)"
        " VALUES (?, ?, 'pending', ?, ?)",
        (trip["id"], order["id"], (note or "").strip()[:200], now),
    )
    return request_dict(
        db.execute(
            "SELECT * FROM handover_request WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
    )


def _accept_result(
    db, request, conflict: dict | None = None, results: list[dict] | None = None
) -> dict:
    new_order = get_order(db, int(request["new_order_id"])) if request["new_order_id"] else None
    return {
        "request": request_dict(request),
        "order": order_dict(new_order) if new_order else None,
        "conflict": conflict,
        "results": results or [],
    }


def _load_request(db, trip, request_id: int):
    request = db.execute(
        "SELECT * FROM handover_request WHERE id = ? AND trip_id = ?",
        (request_id, trip["id"]),
    ).fetchone()
    if request is None:
        raise ApiError(404, "handover_not_found", "换单申请不存在")
    return request


def _handover_conflict(request) -> dict | None:
    if request["status"] == "returned":
        return {
            "code": "handover_returned",
            "message": "换单申请已退回：司机已在本机报过站，须照原单报完",
        }
    if request["status"] == "declined":
        return {"code": "handover_declined", "message": "换单申请已被司机拒绝"}
    return None


def accept_handover(db, trip, request_id: int, pending_events: Iterable[Any] | None = None) -> dict:
    """Accept a handover. Must run inside ``write_tx``.

    Returns ``{"request", "order", "conflict", "results"}``.  A ``conflict`` is
    returned instead of raised so that writes made in this same transaction
    (uploading the driver's offline reports, auto-returning the request) are
    committed.

    Optional ``pending_events`` are applied first in the same transaction, so
    an offline start report reaches the server before the handover decision.
    """
    request = _load_request(db, trip, request_id)
    results: list[dict] = []

    # Agreeing to a handover on the phone also implies claiming the trip, even
    # if that claim never reached the dispatcher while the phone was offline.
    if trip["status"] == "open":
        trip = claim_trip(db, trip)

    if pending_events:
        # Upload local progress first, even on a retry.  A local start report
        # therefore returns the request before the driver can be handed a new
        # order, and reports queued for an already-replaced order are recorded
        # as ``superseded`` rather than silently dropped.
        results = ingest_arrivals(db, trip, pending_events)
        request = _load_request(db, trip, request_id)

    if request["status"] == "accepted":
        # Response was lost the first time: hand back the very same order.
        return _accept_result(db, request, results=results)

    conflict = _handover_conflict(request)
    if conflict is not None:
        return _accept_result(db, request, conflict, results=results)
    if request["status"] != "pending":
        return _accept_result(
            db,
            request,
            {"code": "handover_" + request["status"], "message": "换单申请已结束"},
            results=results,
        )

    from_order = get_order(db, int(request["from_order_id"]))
    if from_order is None or from_order["status"] != "active":
        return _accept_result(
            db, request, {"code": "order_not_active", "message": "原路单已不可换单"},
            results=results,
        )
    current = active_order(db, trip)
    if current is None or current["id"] != from_order["id"]:
        return _accept_result(
            db, request, {"code": "order_not_active", "message": "原路单已不是当前路单"},
            results=results,
        )
    progress = order_progress(db, from_order["id"])
    if progress["next_index"] > 0:
        _auto_return_pending(db, trip["id"], "original_started")
        request = _load_request(db, trip, request_id)
        return _accept_result(db, request, _handover_conflict(request), results=results)

    route = latest_route(db)  # newest stop table at the moment of processing
    if route is None:
        raise ApiError(500, "no_route", "线路尚未初始化")
    stops = route_version_dict(route)["stops"]
    next_seq = db.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM trip_order WHERE trip_id = ?",
        (trip["id"],),
    ).fetchone()["n"]
    now = utcnow()
    cur = db.execute(
        "INSERT INTO trip_order (trip_id, seq, route_version_id, stops_json, status, handover_request_id, created_at)"
        " VALUES (?, ?, ?, ?, 'active', ?, ?)",
        (
            trip["id"],
            next_seq,
            route["id"],
            json.dumps(stops, ensure_ascii=False),
            request_id,
            now,
        ),
    )
    new_order_id = int(cur.lastrowid)
    db.execute(
        "UPDATE trip_order SET status = 'superseded' WHERE id = ?", (from_order["id"],)
    )
    db.execute(
        "UPDATE trip SET active_order_id = ? WHERE id = ?",
        (new_order_id, trip["id"]),
    )
    db.execute(
        "UPDATE handover_request SET status = 'accepted', resolved_at = ?,"
        " resolved_reason = 'driver_accepted', new_order_id = ? WHERE id = ?",
        (now, new_order_id, request_id),
    )
    request = db.execute(
        "SELECT * FROM handover_request WHERE id = ?", (request_id,)
    ).fetchone()
    return _accept_result(db, request)


def decline_handover(db, trip, request_id: int) -> dict:
    request = db.execute(
        "SELECT * FROM handover_request WHERE id = ? AND trip_id = ?",
        (request_id, trip["id"]),
    ).fetchone()
    if request is None:
        raise ApiError(404, "handover_not_found", "换单申请不存在")
    if request["status"] == "declined":
        return request_dict(request)
    if request["status"] != "pending":
        raise ApiError(
            409,
            "handover_" + request["status"],
            "换单申请已结束，不能拒绝",
            request_dict(request),
        )
    now = utcnow()
    db.execute(
        "UPDATE handover_request SET status = 'declined', resolved_at = ?,"
        " resolved_reason = 'driver_declined' WHERE id = ?",
        (now, request_id),
    )
    return request_dict(
        db.execute("SELECT * FROM handover_request WHERE id = ?", (request_id,)).fetchone()
    )


# ---------------------------------------------------------------------------
# view models for the two pages


def driver_state(db, trip) -> dict:
    order = active_order(db, trip)
    request = latest_request(db, trip["id"])
    pending = pending_request(db, trip["id"])
    progress = order_progress(db, order["id"]) if order else None
    latest = latest_route(db)
    return {
        "server_time": utcnow(),
        "trip": {
            "id": trip["id"],
            "code": trip["code"],
            "vehicle": trip["vehicle"],
            "driver_name": trip["driver_name"],
            "status": trip["status"],
            "claimed": trip["claimed_at"] is not None,
            "claimed_at": trip["claimed_at"],
            "completed_at": trip["completed_at"],
        },
        "order": order_dict(order) if order else None,
        "progress": progress,
        "latest_route": route_version_dict(latest) if latest else None,
        "request": request_dict(request),
        "pending_request": request_dict(pending),
    }


def trip_summary(db, trip) -> dict:
    order = active_order(db, trip)
    progress = order_progress(db, order["id"]) if order else None
    pending = pending_request(db, trip["id"])
    latest = latest_request(db, trip["id"])
    orders = db.execute(
        "SELECT * FROM trip_order WHERE trip_id = ? ORDER BY seq", (trip["id"],)
    ).fetchall()
    return {
        "id": trip["id"],
        "code": trip["code"],
        "vehicle": trip["vehicle"],
        "driver_name": trip["driver_name"],
        "status": trip["status"],
        "token": trip["token"],
        "driver_url": f"/driver/{trip['token']}",
        "claimed_at": trip["claimed_at"],
        "completed_at": trip["completed_at"],
        "order": order_dict(order) if order else None,
        "progress": progress,
        "pending_request": request_dict(pending),
        "last_request": request_dict(latest),
        "orders": [order_dict(o) for o in orders],
    }


def dispatch_state(db) -> dict:
    route = latest_route(db)
    trips = db.execute("SELECT * FROM trip ORDER BY id DESC").fetchall()
    return {
        "server_time": utcnow(),
        "route": route_version_dict(route) if route else None,
        "route_history": route_history(db, limit=8),
        "trips": [trip_summary(db, t) for t in trips],
    }
