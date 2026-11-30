"""Tests for outsourced shuttle billing verification.

The scheduling solver is checked two ways:

* ``test_solver_matches_brute_force`` enumerates every integer assignment in
  random small domains and compares the greedy/permutation solver against the
  exhaustive answer;
* the remaining tests drive the full HTTP flow: candidate discovery, gate
  intervals, previews, unique-only booking, re-check on submit, persistence
  and ledger queries.
"""

import os
import random
import sys
from itertools import product

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shuttle import create_app  # noqa: E402
from shuttle.billing import (  # noqa: E402
    MAX_BATCH_TRIPS,
    TripDomain,
    epoch_to_iso,
    floor_iso_to_epoch,
    solve,
)


# ---------------------------------------------------------------------------
# pure solver vs exhaustive search


def _brute_force(domains, blocks):
    keys = [d.key for d in domains]
    lo = {
        d.key: {
            "start_min": 10**18,
            "start_max": -(10**18),
            "end_min": 10**18,
            "end_max": -(10**18),
        }
        for d in domains
    }
    ranges = [
        range(d.start_lo, d.start_hi + 1) for d in domains
    ], [range(d.end_lo, d.end_hi + 1) for d in domains]
    for starts in product(*ranges[0]):
        for ends in product(*ranges[1]):
            assign = {
                keys[i]: (starts[i], ends[i]) for i in range(len(domains))
            }
            ok = True
            for i, d in enumerate(domains):
                s, e = assign[d.key]
                if e <= s:
                    ok = False
                    break
                for blo, bhi in blocks:
                    if s < bhi and blo < e:
                        ok = False
                        break
                if not ok:
                    break
            if not ok:
                continue
            for i, j in product(range(len(domains)), repeat=2):
                if i == j:
                    continue
                si, ei = assign[keys[i]]
                sj, ej = assign[keys[j]]
                if si < ej and sj < ei:
                    ok = False
                    break
            if not ok:
                continue
            for key, (s, e) in assign.items():
                slot = lo[key]
                slot["start_min"] = min(slot["start_min"], s)
                slot["start_max"] = max(slot["start_max"], s)
                slot["end_min"] = min(slot["end_min"], e)
                slot["end_max"] = max(slot["end_max"], e)
    return lo


def test_solver_matches_brute_force():
    rng = random.Random(20261130)
    for case in range(60):
        n = rng.randint(1, 4)
        base = 1000 + case * 100
        domains = []
        for i in range(n):
            s0 = base + rng.randint(0, 6)
            e0 = s0 + rng.randint(1, 5)
            domains.append(
                TripDomain(
                    key=f"t{i}",
                    start_lo=s0,
                    start_hi=s0 + rng.randint(0, 3),
                    end_lo=e0,
                    end_hi=e0 + rng.randint(0, 3),
                )
            )
        blocks = []
        if rng.random() < 0.4:
            blo = base + rng.randint(0, 12)
            blocks.append((blo, blo + rng.randint(1, 3)))
        got = solve(domains, blocks)
        want = _brute_force(domains, blocks)
        for d in domains:
            g, w = got[d.key], want[d.key]
            if w["start_min"] == 10**18:
                assert g["feasible"] == 0
            else:
                assert g["feasible"] == 1
                assert g["start_min"] == w["start_min"]
                assert g["start_max"] == w["start_max"]
                assert g["end_min"] == w["end_min"]
                assert g["end_max"] == w["end_max"]


def test_solver_touching_endpoints_are_allowed():
    # A may end exactly when B starts: both permutations are feasible and the
    # shared second can appear as either endpoint.
    doms = [
        TripDomain("a", 0, 0, 5, 5),
        TripDomain("b", 5, 5, 10, 10),
    ]
    out = solve(doms)
    assert out["a"] == {"start_min": 0, "start_max": 0, "end_min": 5, "end_max": 5, "feasible": 1}
    assert out["b"]["start_min"] == 5 and out["b"]["end_max"] == 10


def test_solver_blocked_interval_forces_skip():
    # single trip, start fixed 0, end in [3..6], block [2,4): any feasible
    # interval must clear the block, so the earliest end is 4; the latest 6
    out = solve([TripDomain("a", 0, 0, 3, 6)], [(2, 4)])
    assert out["a"]["end_min"] == 4
    assert out["a"]["end_max"] == 6
    assert out["a"]["feasible"] == 1
    # a block covering the only possible start leaves no feasible interval
    out2 = solve([TripDomain("a", 0, 0, 3, 6)], [(0, 4)])
    assert out2["a"]["feasible"] == 0


def test_solver_no_solution_when_block_covers_domain():
    out = solve([TripDomain("a", 0, 0, 3, 5)], [(0, 6)])
    assert out["a"]["feasible"] == 0


def test_floor_iso_to_epoch():
    assert floor_iso_to_epoch("2026-11-30T08:00:00.750Z") == floor_iso_to_epoch(
        "2026-11-30T08:00:00Z"
    )
    assert epoch_to_iso(floor_iso_to_epoch("2026-11-30T08:00:00.999Z")) == (
        "2026-11-30T08:00:00Z"
    )


# ---------------------------------------------------------------------------
# HTTP flow


@pytest.fixture()
def app(tmp_path):
    app = create_app({
        "DATABASE": str(tmp_path / "billing.db"),
        "TESTING": True,
        "SEED": True,
    })
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def _event(order, idx, event_id=None, reported_at=None):
    return {
        "event_id": event_id or f"ev-{order['id']}-{idx}",
        "order_id": order["id"],
        "stop_idx": idx,
        "reported_at": reported_at,
    }


def _complete_trip(client, token, order, times):
    """Claim and report every stop with explicit reported_at timestamps."""
    client.post(f"/api/driver/{token}/claim", json={})
    events = [_event(order, i, f"e-{order['id']}-{i}", times[i]) for i in range(len(times))]
    res = client.post(f"/api/driver/{token}/arrivals", json={"events": events})
    assert res.status_code == 200, res.get_data(as_text=True)
    return res.get_json()["state"]


def _make_completed(client, vehicle, driver, times):
    created = client.post(
        "/api/trips", json={"vehicle": vehicle, "driver_name": driver}
    ).get_json()
    trip = next(t for t in created["trips"] if t["vehicle"] == vehicle and t["driver_name"] == driver)
    times = _expand_times(times, len(trip["order"]["stops"]))
    st = _complete_trip(client, trip["token"], trip["order"], times)
    assert st["trip"]["status"] == "completed"
    return trip["id"]


def _expand_times(endpoint_times, total_stops):
    """Spread a route's intermediate stops evenly between the given endpoints."""
    from datetime import datetime, timedelta, timezone

    first = datetime.fromisoformat(endpoint_times[0].replace("Z", "+00:00"))
    last = datetime.fromisoformat(endpoint_times[-1].replace("Z", "+00:00"))
    step = (last - first) / (total_stops - 1)
    return [
        (first + step * i)
        .replace(tzinfo=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
        for i in range(total_stops)
    ]


def _vehicles_map(client):
    return {v["vehicle"]: v for v in client.get("/api/billing/vehicles").get_json()["vehicles"]}


def test_only_completed_unbooked_trips_are_candidates(client):
    trip = client.get("/api/dispatch").get_json()["trips"][0]
    vehicle = trip["vehicle"]
    # not reported yet -> no candidate
    assert _vehicles_map(client)[vehicle]["candidate_count"] == 0

    times = [
        "2026-11-30T08:00:00.123Z",
        "2026-11-30T08:10:00.500Z",
        "2026-11-30T08:20:00Z",
        "2026-11-30T08:30:00.999Z",
        "2026-11-30T08:40:00Z",
        "2026-11-30T08:50:00Z",
    ]
    _complete_trip(client, trip["token"], trip["order"], times)
    cand = _vehicles_map(client)[vehicle]["candidates"]
    assert len(cand) == 1
    row = cand[0]
    # reported times floored to whole seconds
    assert row["start_iso"] == "2026-11-30T08:00:00Z"
    assert row["end_iso"] == "2026-11-30T08:50:00Z"
    assert row["end_epoch"] - row["start_epoch"] == 3000


def test_preview_and_book_unique_batch_persists(client):
    vehicle = "苏E·Z9001"
    t1 = _make_completed(
        client, vehicle, "外包甲",
        ["2026-11-30T08:00:00Z", "2026-11-30T08:10:00Z",
         "2026-11-30T08:20:00Z", "2026-11-30T08:30:00Z"],
    )
    t2 = _make_completed(
        client, vehicle, "外包乙",
        ["2026-11-30T09:00:00Z", "2026-11-30T09:10:00Z",
         "2026-11-30T09:20:00Z", "2026-11-30T09:30:00Z"],
    )
    preview = client.post("/api/billing/preview", json={
        "vehicle": vehicle,
        "trips": [{"trip_id": t1}, {"trip_id": t2}],
    }).get_json()
    assert preview["feasible"] is True
    assert preview["bookable"] is True
    assert all(r["unique"] for r in preview["trips"])
    by_id = {r["trip_id"]: r for r in preview["trips"]}
    assert by_id[t1]["bill_seconds_min"] == by_id[t1]["bill_seconds_max"] == 1800

    book = client.post("/api/billing/book", json={
        "vehicle": vehicle,
        "note": "11 月外包批次",
        "trips": [{"trip_id": t1}, {"trip_id": t2}],
    })
    assert book.status_code == 201, book.get_data(as_text=True)
    batch_id = book.get_json()["batch_id"]

    # candidates disappear and the ledger shows one batch with bill seconds
    vm = _vehicles_map(client)
    assert vm[vehicle]["candidate_count"] == 0
    assert vm[vehicle]["booked_count"] == 2
    ledger = client.get(f"/api/billing/ledger?vehicle={vehicle}").get_json()["batches"]
    assert len(ledger) == 1 and ledger[0]["batch_id"] == batch_id
    assert {e["trip_id"] for e in ledger[0]["entries"]} == {t1, t2}
    assert all(e["bill_seconds"] == 1800 for e in ledger[0]["entries"])
    assert ledger[0]["note"] == "11 月外包批次"


def test_gate_interval_widening_then_narrowing_to_unique(client):
    vehicle = "苏E·Z9002"
    t1 = _make_completed(
        client, vehicle, "甲",
        ["2026-11-30T08:00:00Z", "2026-11-30T08:30:00Z"],
    )
    t2 = _make_completed(
        client, vehicle, "乙",
        ["2026-11-30T08:10:00Z", "2026-11-30T08:40:00Z"],
    )
    # Widen both gate windows so either ordering is feasible: endpoints are
    # then not unique and booking is refused.  Each window still contains the
    # trip's own reported second.
    wide_gates = [
        {"trip_id": t1, "gates": {
            "start_lo": "2026-11-30T07:50:00Z", "start_hi": "2026-11-30T08:35:00Z",
            "end_lo": "2026-11-30T08:05:00Z", "end_hi": "2026-11-30T09:05:00Z",
        }},
        {"trip_id": t2, "gates": {
            "start_lo": "2026-11-30T07:50:00Z", "start_hi": "2026-11-30T08:35:00Z",
            "end_lo": "2026-11-30T08:05:00Z", "end_hi": "2026-11-30T09:05:00Z",
        }},
    ]
    wide = client.post("/api/billing/preview", json={
        "vehicle": vehicle, "trips": wide_gates,
    }).get_json()
    assert wide["feasible"] is True
    assert wide["all_unique"] is False and wide["bookable"] is False
    refused = client.post("/api/billing/book", json={
        "vehicle": vehicle, "trips": wide_gates,
    })
    assert refused.status_code == 409
    assert refused.get_json()["error"]["code"] == "endpoints_not_unique"

    # narrow back to the reported seconds: t1 [08:00,08:30], t2 [08:10,08:40]
    # overlap -> no feasible arrangement at all
    no_solution = client.post("/api/billing/preview", json={
        "vehicle": vehicle,
        "trips": [{"trip_id": t1}, {"trip_id": t2}],
    }).get_json()
    assert no_solution["feasible"] is False
    assert any(r["feasible"] is False for r in no_solution["trips"])

    # gate records fix t2 to depart after t1 arrives -> unique again
    fixed = client.post("/api/billing/preview", json={
        "vehicle": vehicle,
        "trips": [
            {"trip_id": t1},
            {"trip_id": t2, "gates": {"start_lo": "2026-11-30T08:30:00Z"}},
        ],
    }).get_json()
    assert fixed["bookable"] is True
    rows = {r["trip_id"]: r for r in fixed["trips"]}
    assert rows[t2]["start_min_iso"] == "2026-11-30T08:30:00Z"  # touching allowed


def test_gate_interval_must_contain_reported_second(client):
    vehicle = "苏E·Z9003"
    t1 = _make_completed(
        client, vehicle, "甲",
        ["2026-11-30T08:00:00Z", "2026-11-30T08:30:00Z"],
    )
    # both bounds given and the reported second sits outside the interval
    res = client.post("/api/billing/preview", json={
        "vehicle": vehicle,
        "trips": [{
            "trip_id": t1,
            "gates": {
                "start_lo": "2026-11-30T08:00:01Z",
                "start_hi": "2026-11-30T08:00:05Z",
            },
        }],
    })
    assert res.status_code == 400
    assert res.get_json()["error"]["code"] == "interval_must_contain_reported"

    # an interval that keeps the reported second is accepted
    ok = client.post("/api/billing/preview", json={
        "vehicle": vehicle,
        "trips": [{
            "trip_id": t1,
            "gates": {"start_lo": "2026-11-30T08:00:01Z"},
        }],
    })
    assert ok.status_code == 200
    gate = ok.get_json()["trips"][0]["gate"]
    assert gate["start_lo_iso"] == "2026-11-30T08:00:00Z"
    assert gate["start_hi_iso"] == "2026-11-30T08:00:01Z"


def test_booked_periods_block_new_batches(client):
    vehicle = "苏E·Z9004"
    # the first trip is reported and booked, fixing a blocked period
    # [08:30, 09:00) for every later batch of the same vehicle
    t_booked = _make_completed(
        client, vehicle, "中",
        ["2026-11-30T08:30:00Z", "2026-11-30T09:00:00Z"],
    )
    assert client.post("/api/billing/book", json={
        "vehicle": vehicle, "trips": [{"trip_id": t_booked}],
    }).status_code == 201

    # a later-reported trip whose own reported interval sits inside the booked
    # period: no gate edit can move it (the reported second must stay in every
    # interval), so the solver reports no feasible arrangement
    t_overlap = _make_completed(
        client, vehicle, "甲",
        ["2026-11-30T08:40:00Z", "2026-11-30T08:50:00Z"],
    )
    res = client.post("/api/billing/preview", json={
        "vehicle": vehicle, "trips": [{"trip_id": t_overlap}],
    })
    assert res.status_code == 200
    body = res.get_json()
    assert body["feasible"] is False
    assert body["trips"][0]["feasible"] is False
    blocks = body["blocks"]
    assert len(blocks) == 1 and blocks[0]["hi"] - blocks[0]["lo"] == 1800

    # a trip reported outside the blocked period remains bookable
    t_clear = _make_completed(
        client, vehicle, "乙",
        ["2026-11-30T09:10:00Z", "2026-11-30T09:40:00Z"],
    )
    ok = client.post("/api/billing/preview", json={
        "vehicle": vehicle, "trips": [{"trip_id": t_clear}],
    }).get_json()
    assert ok["bookable"] is True
    assert ok["trips"][0]["bill_seconds_min"] == 1800


def test_submit_rechecks_current_ledger_and_keeps_old_account(client, app):
    vehicle = "苏E·Z9005"
    t1 = _make_completed(
        client, vehicle, "甲",
        ["2026-11-30T08:00:00Z", "2026-11-30T08:30:00Z"],
    )
    t2 = _make_completed(
        client, vehicle, "乙",
        ["2026-11-30T09:00:00Z", "2026-11-30T09:30:00Z"],
    )
    # another client books t1 first
    other = app.test_client()
    assert other.post("/api/billing/book", json={
        "vehicle": vehicle, "trips": [{"trip_id": t1}],
    }).status_code == 201

    # our stale batch submission is rejected wholesale; nothing is added
    res = client.post("/api/billing/book", json={
        "vehicle": vehicle, "trips": [{"trip_id": t1}, {"trip_id": t2}],
    })
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "trip_not_bookable"
    ledger = client.get(f"/api/billing/ledger?vehicle={vehicle}").get_json()["batches"]
    assert len(ledger) == 1
    assert [e["trip_id"] for e in ledger[0]["entries"]] == [t1]


def test_vehicle_mismatch_and_payload_limits(client):
    trip = client.get("/api/dispatch").get_json()["trips"][0]
    other_vehicle = "苏E·Z9999"
    _make_completed(
        client, other_vehicle, "丙",
        ["2026-11-30T08:00:00Z", "2026-11-30T08:30:00Z"],
    )
    # completed trip under a different plate cannot be booked for this plate
    res = client.post("/api/billing/preview", json={
        "vehicle": trip["vehicle"],
        "trips": [{"trip_id": next(
            t["trip_id"] for t in _vehicles_map(client)[other_vehicle]["candidates"]
        )}],
    })
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "trip_not_bookable"

    res = client.post("/api/billing/preview", json={"vehicle": "", "trips": []})
    assert res.status_code == 400
    res = client.post("/api/billing/preview", json={
        "vehicle": other_vehicle,
        "trips": [{"trip_id": i} for i in range(MAX_BATCH_TRIPS + 1)],
    })
    assert res.status_code == 400
    assert res.get_json()["error"]["code"] == "too_many_trips"


def test_ledger_survives_restart(tmp_path):
    db_path = tmp_path / "restart.db"
    app = create_app({"DATABASE": str(db_path), "TESTING": True, "SEED": True})
    client = app.test_client()
    trip_id = _make_completed(
        client, "苏E·Z9006", "丁",
        ["2026-11-30T10:00:00Z", "2026-11-30T10:20:00Z"],
    )
    book = client.post("/api/billing/book", json={
        "vehicle": "苏E·Z9006", "note": "重启前批次", "trips": [{"trip_id": trip_id}],
    })
    assert book.status_code == 201

    app2 = create_app({"DATABASE": str(db_path), "TESTING": True, "SEED": True})
    client2 = app2.test_client()
    ledger = client2.get("/api/billing/ledger").get_json()["batches"]
    assert len(ledger) == 1
    entry = ledger[0]["entries"][0]
    assert entry["bill_seconds"] == 1200
    assert entry["start_iso"] == "2026-11-30T10:00:00Z"
    # still no longer a candidate after restart
    assert _vehicles_map(client2)["苏E·Z9006"]["candidate_count"] == 0
