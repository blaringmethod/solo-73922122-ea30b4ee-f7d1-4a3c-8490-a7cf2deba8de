"""HTTP routes: dispatcher page, driver pages and the JSON API."""

from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request

from . import billing
from . import db as dbmod
from . import service
from .errors import ApiError

bp = Blueprint("main", __name__)


def _json_body() -> dict:
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_body", "请求体必须是 JSON 对象")
    return body


@bp.get("/")
def dispatch_page():
    return render_template("dispatch.html")


@bp.get("/driver/<token>")
def driver_page(token: str):
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        return render_template("driver_missing.html"), 404
    return render_template("driver.html", trip=trip)


@bp.get("/api/dispatch")
def api_dispatch():
    return jsonify(service.dispatch_state(dbmod.get_db()))


@bp.put("/api/route")
def api_update_route():
    body = _json_body()
    db = dbmod.get_db()
    with dbmod.write_tx(db):
        route = service.update_route(db, body.get("middle_stops"), body.get("note", ""))
    return jsonify({"route": route, "state": service.dispatch_state(db)})


@bp.post("/api/trips")
def api_create_trip():
    body = _json_body()
    db = dbmod.get_db()
    with dbmod.write_tx(db):
        service.create_trip(db, body.get("vehicle"), body.get("driver_name"), body.get("code"))
    return jsonify(service.dispatch_state(db)), 201


@bp.get("/api/trips/<int:trip_id>")
def api_trip(trip_id: int):
    db = dbmod.get_db()
    trip = service.get_trip(db, trip_id)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在")
    return jsonify(service.trip_summary(db, trip))


@bp.post("/api/trips/<int:trip_id>/handover")
def api_request_handover(trip_id: int):
    body = _json_body()
    db = dbmod.get_db()
    trip = service.get_trip(db, trip_id)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在")
    with dbmod.write_tx(db):
        req = service.request_handover(db, trip, body.get("note", ""))
    return jsonify({"request": req, "trip": service.trip_summary(db, service.get_trip(db, trip_id))}), 202


@bp.post("/api/trips/<int:trip_id>/handover/<int:request_id>/accept")
def api_accept_handover(trip_id: int, request_id: int):
    db = dbmod.get_db()
    trip = service.get_trip(db, trip_id)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在")
    with dbmod.write_tx(db):
        result = service.accept_handover(db, trip, request_id)
    return jsonify(result)


@bp.post("/api/trips/<int:trip_id>/handover/<int:request_id>/decline")
def api_decline_handover(trip_id: int, request_id: int):
    db = dbmod.get_db()
    trip = service.get_trip(db, trip_id)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在")
    with dbmod.write_tx(db):
        req = service.decline_handover(db, trip, request_id)
    return jsonify({"request": req, "trip": service.trip_summary(db, service.get_trip(db, trip_id))})


@bp.get("/api/driver/<token>/state")
def api_driver_state(token: str):
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在或链接已失效")
    return jsonify(service.driver_state(db, trip))


@bp.post("/api/driver/<token>/claim")
def api_driver_claim(token: str):
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在或链接已失效")
    try:
        with dbmod.write_tx(db):
            trip = service.claim_trip(db, trip)
    except ApiError as exc:
        exc.extra.setdefault("state", service.driver_state(db, trip))
        raise
    return jsonify(service.driver_state(db, trip))


@bp.post("/api/driver/<token>/arrivals")
def api_driver_arrivals(token: str):
    body = _json_body()
    events = body.get("events")
    if not isinstance(events, list):
        raise ApiError(400, "invalid_events", "events 必须是数组")
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在或链接已失效")
    try:
        with dbmod.write_tx(db):
            results = service.ingest_arrivals(db, trip, events)
    except ApiError as exc:
        if exc.code == "not_claimed":
            # Return the authoritative order state so an offline client can
            # re-sync without losing its queue.
            exc.extra.setdefault("state", service.driver_state(db, trip))
        raise
    state = service.driver_state(db, service.get_trip(db, trip["id"]))
    return jsonify({"results": results, "state": state})


@bp.post("/api/driver/<token>/handover/<int:request_id>/accept")
def api_driver_accept(token: str, request_id: int):
    body = _json_body()
    events = body.get("pending_events") or []
    if not isinstance(events, list):
        raise ApiError(400, "invalid_events", "pending_events 必须是数组")
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在或链接已失效")
    with dbmod.write_tx(db):
        result = service.accept_handover(db, trip, request_id, pending_events=events)
    result["state"] = service.driver_state(db, service.get_trip(db, trip["id"]))
    return jsonify(result), (409 if result.get("conflict") else 200)


@bp.post("/api/driver/<token>/handover/<int:request_id>/decline")
def api_driver_decline(token: str, request_id: int):
    db = dbmod.get_db()
    trip = service.get_trip_by_token(db, token)
    if trip is None:
        raise ApiError(404, "trip_not_found", "车次不存在或链接已失效")
    with dbmod.write_tx(db):
        req = service.decline_handover(db, trip, request_id)
    return jsonify({"request": req, "state": service.driver_state(db, trip)})


@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# outsourced shuttle billing verification


@bp.get("/api/billing/vehicles")
def api_billing_vehicles():
    return jsonify({"vehicles": billing.billing_vehicles(dbmod.get_db())})


@bp.get("/api/billing/ledger")
def api_billing_ledger():
    vehicle = request.args.get("vehicle") or None
    return jsonify({"batches": billing.billing_ledger(dbmod.get_db(), vehicle)})


@bp.post("/api/billing/preview")
def api_billing_preview():
    return jsonify(billing.preview_billing(dbmod.get_db(), _json_body()))


@bp.post("/api/billing/book")
def api_billing_book():
    body = _json_body()
    db = dbmod.get_db()
    with dbmod.write_tx(db):
        result = billing.book_billing(db, body)
    return jsonify(result), 201
