import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shuttle import create_app  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    app = create_app({
        "DATABASE": str(tmp_path / "test.db"),
        "TESTING": True,
        "SEED": True,
    })
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def state(client, token):
    res = client.get(f"/api/driver/{token}/state")
    assert res.status_code == 200, res.get_data(as_text=True)
    return res.get_json()


def claim(client, token):
    res = client.post(f"/api/driver/{token}/claim", json={})
    assert res.status_code == 200, res.get_data(as_text=True)
    return res.get_json()


def event(order, idx, event_id=None, reported_at=None):
    return {
        "event_id": event_id or f"ev-{order['id']}-{idx}",
        "order_id": order["id"],
        "stop_idx": idx,
        "reported_at": reported_at,
    }


def post_arrivals(client, token, events):
    return client.post(f"/api/driver/{token}/arrivals", json={"events": events})


def first_trip(client):
    data = client.get("/api/dispatch").get_json()
    return sorted(data["trips"], key=lambda t: t["id"])[0]


def dispatch_trip(client, trip_id):
    data = client.get("/api/dispatch").get_json()
    return next(t for t in data["trips"] if t["id"] == trip_id)


def test_driver_page_and_dispatch_page(client):
    trip = first_trip(client)
    assert client.get("/").status_code == 200
    page = client.get(trip["driver_url"])
    assert page.status_code == 200
    assert trip["code"] in page.get_data(as_text=True)
    assert client.get("/driver/nope").status_code == 404


def test_claim_then_report_in_order(client):
    trip = first_trip(client)
    token = trip["token"]
    st = claim(client, token)
    assert st["trip"]["claimed"] is True
    order = st["order"]

    res = post_arrivals(client, token, [event(order, 0), event(order, 1)])
    assert res.status_code == 200
    results = res.get_json()["results"]
    assert [r["status"] for r in results] == ["applied", "applied"]
    assert res.get_json()["state"]["progress"]["next_index"] == 2

    # out-of-order and duplicate guards
    res = post_arrivals(client, token, [event(order, 4, "skip"), event(order, 1)])
    statuses = [r["status"] for r in res.get_json()["results"]]
    assert statuses == ["out_of_order", "duplicate"]


def test_duplicate_event_id_recorded_once(client):
    trip = first_trip(client)
    token = trip["token"]
    order = claim(client, token)["order"]
    ev = event(order, 0, "same-id")

    r1 = post_arrivals(client, token, [ev]).get_json()
    r2 = post_arrivals(client, token, [ev]).get_json()
    assert r1["results"][0]["status"] == "applied"
    assert r2["results"][0]["status"] == "duplicate"
    assert r2["state"]["progress"]["next_index"] == 1

    # different event id for the same stop is also only applied once
    r3 = post_arrivals(client, token, [event(order, 0, "other-id")]).get_json()
    assert r3["results"][0]["status"] == "already_reported"
    assert r3["state"]["progress"]["next_index"] == 1


def test_arrivals_require_claim(client):
    trip = first_trip(client)
    order = trip["order"]
    res = post_arrivals(client, trip["token"], [event(order, 0)])
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "not_claimed"


def _running_trip(client):
    trip = client.get("/api/dispatch").get_json()["trips"]
    trip = sorted(trip, key=lambda t: t["id"])[0]
    claim(client, trip["token"])
    return dispatch_trip(client, trip["id"])


def test_route_edit_does_not_change_issued_order(client, app):
    trip = _running_trip(client)
    token = trip["token"]
    old_stops = trip["order"]["stops"]
    res = client.put("/api/route", json={"middle_stops": ["新停A", "新停B"], "note": "绕行"})
    assert res.status_code == 200
    route = res.get_json()["route"]
    assert route["stops"] == ["南门首末站", "新停A", "新停B", "北区总站"]

    st = state(client, token)
    assert st["order"]["stops"] == old_stops
    assert st["order"]["route_version_id"] == 1
    assert st["latest_route"]["id"] == route["id"]


def test_handover_full_flow_uses_latest_route(client):
    trip = _running_trip(client)
    token = trip["token"]
    old_order = trip["order"]
    # dispatcher edits the route, then requests a handover
    new_route = client.put("/api/route", json={
        "middle_stops": ["西门", "食堂", "仓库"], "note": "东侧施工",
    }).get_json()["route"]
    req = client.post(f"/api/trips/{trip['id']}/handover", json={"note": "改走西门"})
    assert req.status_code == 202
    request_id = req.get_json()["request"]["id"]

    # driver sees the request but still has the old order
    st = state(client, token)
    assert st["pending_request"]["id"] == request_id
    assert st["order"]["id"] == old_order["id"]

    accepted = client.post(f"/api/driver/{token}/handover/{request_id}/accept", json={})
    assert accepted.status_code == 200, accepted.get_data(as_text=True)
    body = accepted.get_json()
    assert body["conflict"] is None
    new_order = body["order"]
    assert new_order["id"] != old_order["id"]
    assert new_order["stops"] == new_route["stops"]
    assert new_order["route_version_id"] == new_route["id"]
    assert body["state"]["order"]["id"] == new_order["id"]

    # old order arrivals do not advance the new order
    res = post_arrivals(client, token, [event(old_order, 0, "late-old")])
    assert res.get_json()["results"][0]["status"] == "superseded"
    assert res.get_json()["state"]["progress"]["next_index"] == 0

    # new order reports advance normally
    res = post_arrivals(client, token, [event(new_order, 0, "new-0")])
    assert res.get_json()["results"][0]["status"] == "applied"
    assert res.get_json()["state"]["progress"]["next_index"] == 1


def test_accept_is_idempotent_when_response_lost(client):
    trip = _running_trip(client)
    token = trip["token"]
    client.put("/api/route", json={"middle_stops": ["甲", "乙"]})
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]

    first = client.post(f"/api/driver/{token}/handover/{request_id}/accept", json={})
    second = client.post(f"/api/driver/{token}/handover/{request_id}/accept", json={})
    assert first.status_code == second.status_code == 200
    assert first.get_json()["order"]["id"] == second.get_json()["order"]["id"]
    data = client.get("/api/dispatch").get_json()
    orders = next(t for t in data["trips"] if t["id"] == trip["id"])["orders"]
    assert len(orders) == 2


def test_offline_start_returns_handover_and_keeps_old_order(client):
    """Driver reports start locally before the request reaches the phone.

    On reconnect the queued start report is uploaded; the pending handover is
    returned and the old order must be driven to the end.
    """
    trip = _running_trip(client)
    token = trip["token"]
    old_order = trip["order"]

    # driver taps "start" while offline: only stored on the device, not sent
    local_events = [event(old_order, 0, "offline-start", "2026-11-29T08:00:00Z")]
    # dispatcher asks for a handover while the phone is offline
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["绕行A", "绕行B"]})

    # reconnect: the driver page uploads its queue
    res = post_arrivals(client, token, local_events)
    assert res.status_code == 200
    assert res.get_json()["results"][0]["status"] == "applied"
    assert res.get_json()["state"]["order"]["id"] == old_order["id"]

    summary = dispatch_trip(client, trip["id"])
    assert summary["pending_request"] is None
    assert summary["last_request"]["status"] == "returned"
    assert summary["last_request"]["resolved_reason"] == "original_started"

    # the driver continues on the old order; all stops apply
    remaining = [event(old_order, i, f"old-{i}", "2026-11-29T08:05:00Z")
                 for i in range(1, len(old_order["stops"]))]
    res = post_arrivals(client, token, remaining)
    st = res.get_json()["state"]
    assert st["progress"]["complete"] is True
    assert st["trip"]["status"] == "completed"

    # a later accept of the returned request never creates a new order
    late = client.post(f"/api/driver/{token}/handover/{request_id}/accept", json={})
    assert late.status_code == 409
    assert late.get_json()["conflict"]["code"] == "handover_returned"
    summary = dispatch_trip(client, trip["id"])
    assert len(summary["orders"]) == 1
    assert summary["order"]["id"] == old_order["id"]


def test_accept_with_pending_events_returns_request_atomically(client):
    trip = _running_trip(client)
    token = trip["token"]
    old_order = trip["order"]
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["绕行A"]})

    res = client.post(
        f"/api/driver/{token}/handover/{request_id}/accept",
        json={"pending_events": [event(old_order, 0, "queued-start")]},
    )
    assert res.status_code == 409
    body = res.get_json()
    assert body["conflict"]["code"] == "handover_returned"
    assert body["request"]["status"] == "returned"
    assert body["order"] is None
    st = state(client, token)
    assert st["order"]["id"] == old_order["id"]
    assert st["progress"]["next_index"] == 1
    assert st["trip"]["status"] == "running"


def test_decline_keeps_old_order(client):
    trip = _running_trip(client)
    token = trip["token"]
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    res = client.post(f"/api/driver/{token}/handover/{request_id}/decline", json={})
    assert res.status_code == 200
    st = res.get_json()["state"]
    assert st["request"]["status"] == "declined"
    assert st["order"]["id"] == trip["order"]["id"]
    assert len(dispatch_trip(client, trip["id"])["orders"]) == 1


def test_dispatcher_cannot_request_after_driver_progress(client):
    trip = _running_trip(client)
    token = trip["token"]
    post_arrivals(client, token, [event(trip["order"], 0)])
    res = client.post(f"/api/trips/{trip['id']}/handover", json={})
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "driver_started"


def test_offline_progress_unknown_to_dispatcher_blocks_accept(client):
    """Local progress not yet uploaded: dispatcher accept is refused and the
    request is returned once the queued start report is uploaded."""
    trip = _running_trip(client)
    token = trip["token"]
    old_order = trip["order"]
    # local-only start report, never uploaded before the dispatcher acts
    local = [event(old_order, 0, "local-only")]
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["绕行A"]})

    # dispatcher-side "accept" does not exist; only the driver accepts.
    # The upload happens first in the accept call, so the request is returned.
    res = client.post(
        f"/api/driver/{token}/handover/{request_id}/accept",
        json={"pending_events": local},
    )
    assert res.status_code == 409
    assert res.get_json()["request"]["status"] == "returned"
    st = state(client, token)
    assert st["progress"]["applied"][0]["event_id"] == "local-only"
    assert st["order"]["id"] == old_order["id"]


def test_concurrent_progress_and_accept(client):
    """If progress reaches the server before accept, accept is refused."""
    trip = _running_trip(client)
    token = trip["token"]
    old_order = trip["order"]
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["绕行A"]})
    post_arrivals(client, token, [event(old_order, 0, "race-start")])
    res = client.post(f"/api/driver/{token}/handover/{request_id}/accept", json={})
    assert res.status_code == 409
    assert res.get_json()["request"]["status"] == "returned"
    assert state(client, token)["order"]["id"] == old_order["id"]


def test_completed_order_rejects_further_reports(client):
    trip = _running_trip(client)
    token = trip["token"]
    order = trip["order"]
    events = [event(order, i, f"c-{i}") for i in range(len(order["stops"]))]
    res = post_arrivals(client, token, events)
    st = res.get_json()["state"]
    assert st["trip"]["status"] == "completed"
    res = post_arrivals(client, token, [event(order, 0, "after-done")])
    assert res.get_json()["results"][0]["status"] in {"already_reported", "order_completed"}
    assert res.get_json()["state"]["progress"]["next_index"] == len(order["stops"])


def test_handover_on_unclaimed_trip_claims_on_accept(client):
    """The driver's claim may be stuck offline; the dispatcher can still ask,
    and accepting also claims the trip."""
    data = client.get("/api/dispatch").get_json()
    trip = sorted(data["trips"], key=lambda t: t["id"])[0]
    assert trip["status"] == "open"
    res = client.post(f"/api/trips/{trip['id']}/handover", json={})
    assert res.status_code == 202, res.get_data(as_text=True)
    request_id = res.get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["甲", "乙"]})

    accepted = client.post(
        f"/api/driver/{trip['token']}/handover/{request_id}/accept", json={}
    )
    assert accepted.status_code == 200, accepted.get_data(as_text=True)
    body = accepted.get_json()
    assert body["conflict"] is None
    assert body["state"]["trip"]["claimed"] is True
    assert body["state"]["trip"]["status"] == "running"
    assert body["order"]["stops"] == ["南门首末站", "甲", "乙", "北区总站"]


def test_invalid_payloads(client):
    trip = _running_trip(client)
    token = trip["token"]
    assert client.post(f"/api/driver/{token}/arrivals", json={}).status_code == 400
    assert client.post(f"/api/driver/{token}/arrivals", json={"events": "x"}).status_code == 400
    bad = {"event_id": "", "order_id": trip["order"]["id"], "stop_idx": 0}
    assert post_arrivals(client, token, [bad]).status_code == 400
    assert client.put("/api/route", json={"middle_stops": [1, 2]}).status_code == 400


def test_accept_on_completed_trip_does_not_fail(client):
    trip = _running_trip(client)
    token = trip["token"]
    order = trip["order"]
    post_arrivals(client, token, [event(order, i, f"fin-{i}") for i in range(len(order["stops"]))])
    res = client.post(f"/api/trips/{trip['id']}/handover", json={})
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "trip_completed"


def test_parallel_duplicate_uploads_record_once(app):
    """Simulate many retries of the same event hitting several threads."""
    import threading

    client = app.test_client()
    data = client.get("/api/dispatch").get_json()
    trip = sorted(data["trips"], key=lambda t: t["id"])[0]
    claim(client, trip["token"])
    order = state(client, trip["token"])["order"]

    payload = {"events": [event(order, 0, "parallel-start")]}
    statuses = []
    lock = threading.Lock()

    def worker():
        c = app.test_client()
        res = c.post(f"/api/driver/{trip['token']}/arrivals", json=payload)
        with lock:
            statuses.append(res.status_code)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses == [200] * 8
    st = state(client, trip["token"])
    assert st["progress"]["next_index"] == 1
    assert len(st["progress"]["applied"]) == 1


def test_parallel_accept_returns_one_new_order(app):
    import threading

    client = app.test_client()
    data = client.get("/api/dispatch").get_json()
    trip = sorted(data["trips"], key=lambda t: t["id"])[0]
    claim(client, trip["token"])
    request_id = client.post(
        f"/api/trips/{trip['id']}/handover", json={}
    ).get_json()["request"]["id"]
    client.put("/api/route", json={"middle_stops": ["甲", "乙"]})

    order_ids = []
    lock = threading.Lock()

    def worker():
        c = app.test_client()
        res = c.post(f"/api/driver/{trip['token']}/handover/{request_id}/accept", json={})
        assert res.status_code == 200, res.get_data(as_text=True)
        with lock:
            order_ids.append(res.get_json()["order"]["id"])

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(order_ids)) == 1, order_ids
    summary = dispatch_trip(client, trip["id"])
    assert len(summary["orders"]) == 2
