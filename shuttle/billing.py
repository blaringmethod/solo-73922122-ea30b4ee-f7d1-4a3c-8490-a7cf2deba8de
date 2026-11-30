"""Billing verification for outsourced shuttle vehicles.

A dispatcher picks up to six fully reported, not yet booked trips of one
vehicle and verifies billable time for them as one batch.

Time model
----------
All scheduling happens on a discrete whole-second UTC timeline (integer
epoch seconds).  A trip's start/end default to the *reported* times of the
first/last stop of its current (completed) order, floored to the second.
When gate records are available either endpoint may be widened to an
inclusive integer-second interval; the chosen point must stay inside it, and
the original reported (floored) second must stay inside too.

Constraints
-----------
* every trip departs before it arrives (``end > start``);
* two trips of the same vehicle cannot overlap, but one trip's end may equal
  the next one's start (intervals are treated as half-open ``[start, end)``);
* no trip may overlap a period already booked for that vehicle;
* the batch can only be posted when every endpoint is forced to a single
  value; otherwise the preview stays a "trial arrangement" only.

The solver enumerates every permutation of the picked trips (at most
``6! = 720``) and, per permutation, runs a forward/backward greedy pass.
The passes are difference-constraint propagation specialised to the chain
plus fixed blocked intervals, and return the component-wise earliest /
latest feasible assignment of that permutation.  Taking min/max across the
permutations yields each endpoint's earliest and latest value over *all*
feasible arrangements.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from .errors import ApiError

MAX_BATCH_TRIPS = 6
# Guard against absurd gate ranges while staying far above any real shift.
MAX_INTERVAL_WIDTH = 24 * 3600


# ---------------------------------------------------------------------------
# time helpers


def floor_iso_to_epoch(iso: str) -> int:
    """Parse a stored ISO-8601 timestamp and floor it to a whole second."""
    parsed = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp())


def epoch_to_iso(epoch: int) -> str:
    return (
        datetime.fromtimestamp(int(epoch), tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def parse_epoch(value: Any, field: str) -> int:
    """Accept either an integer epoch second or an ISO-8601 string."""
    if isinstance(value, bool):
        raise ApiError(400, "invalid_interval", f"{field} 时间格式错误")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ApiError(400, "invalid_interval", f"{field} 时间格式错误") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.astimezone(timezone.utc).timestamp())
    raise ApiError(400, "invalid_interval", f"{field} 时间格式错误")


# ---------------------------------------------------------------------------
# pure scheduling core


@dataclass(frozen=True)
class TripDomain:
    """Feasible inclusive ranges for one trip's two endpoints."""

    key: str
    start_lo: int
    start_hi: int
    end_lo: int
    end_hi: int


@dataclass(frozen=True)
class Assignment:
    key: str
    start: int
    end: int


def _merge_blocks(blocks: tuple[tuple[int, int], ...]) -> list[tuple[int, int]]:
    ordered = sorted((int(lo), int(hi)) for lo, hi in blocks if hi > lo)
    merged: list[tuple[int, int]] = []
    for lo, hi in ordered:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _earliest_for_order(
    order: tuple[TripDomain, ...], blocks: list[tuple[int, int]]
) -> list[Assignment] | None:
    """Component-wise earliest feasible assignment for one permutation.

    For each trip pick the smallest feasible start, then the smallest feasible
    end after it.  An interval may straddle booked blocks (start in an earlier
    free area, end in a later one), so only the endpoints and interior must
    avoid overlapping a block; they are pushed past any block they meet.
    """
    prev_end: int | None = None
    out: list[Assignment] = []
    for dom in order:
        start = max(dom.start_lo, prev_end if prev_end is not None else dom.start_lo)
        if start > dom.start_hi:
            return None
        for lo, hi in blocks:  # push the start out of any block it sits in
            if lo <= start < hi:
                start = hi
        end = max(dom.end_lo, start + 1)
        for lo, hi in blocks:  # an end inside (lo, hi] must jump past the block
            if lo < end <= hi:
                end = hi
        # a block strictly inside [start, end) pushes the end to its far edge
        changed = True
        while changed:
            changed = False
            for lo, hi in blocks:
                if start <= lo < end and hi > end:
                    end, changed = hi, True
        if start > dom.start_hi or end > dom.end_hi or end <= start:
            return None
        out.append(Assignment(dom.key, start, end))
        prev_end = end
    return out


def _latest_for_order(
    order: tuple[TripDomain, ...], blocks: list[tuple[int, int]]
) -> list[Assignment] | None:
    """Component-wise latest feasible assignment for one permutation."""
    next_start: int | None = None
    out: list[Assignment] | None = [None] * len(order)  # type: ignore[list-item]
    for k in range(len(order) - 1, -1, -1):
        dom = order[k]
        end = min(dom.end_hi, next_start if next_start is not None else dom.end_hi)
        if end < dom.end_lo:
            return None
        for lo, hi in blocks:  # end inside (lo, hi] is blocked; end == lo ok
            if lo < end <= hi:
                end = lo
        start = min(dom.start_hi, end - 1)
        for lo, hi in blocks:  # start inside [lo, hi) is blocked; start == hi ok
            if lo <= start < hi:
                start = lo - 1
                end = min(end, lo)
        # a block whose far edge lies strictly inside [start, end) pulls the
        # start to its near edge; start == lo only touches the boundary safely
        changed = True
        while changed:
            changed = False
            for lo, hi in blocks:
                if start < hi < end and lo < start:
                    start, changed = lo, True
        if start < dom.start_lo or end < dom.end_lo or end <= start:
            return None
        out[k] = Assignment(dom.key, start, end)
        next_start = start
    return out


def solve(
    domains: Iterable[TripDomain],
    blocks: Iterable[tuple[int, int]] = (),
) -> dict[str, dict[str, int]]:
    """Return earliest/latest feasible value for every endpoint.

    Result shape::

        {key: {"start_min", "start_max", "end_min", "end_max", "feasible"}}

    ``feasible`` is False when no arrangement exists for that trip.
    """
    doms = tuple(domains)
    block_tuple = _merge_blocks(tuple((int(lo), int(hi)) for lo, hi in blocks))
    result: dict[str, dict[str, int]] = {
        dom.key: {
            "start_min": 10**18,
            "start_max": -(10**18),
            "end_min": 10**18,
            "end_max": -(10**18),
            "feasible": 0,
        }
        for dom in doms
    }
    for perm in itertools.permutations(doms):
        early = _earliest_for_order(perm, block_tuple)
        if early is None:
            continue
        late = _latest_for_order(perm, block_tuple)
        if late is None:  # pragma: no cover - same feasibility, defensive
            continue
        for a in early:
            slot = result[a.key]
            slot["start_min"] = min(slot["start_min"], a.start)
            slot["end_min"] = min(slot["end_min"], a.end)
            slot["feasible"] += 1
        for a in late:
            slot = result[a.key]
            slot["start_max"] = max(slot["start_max"], a.start)
            slot["end_max"] = max(slot["end_max"], a.end)
    for dom in doms:
        slot = result[dom.key]
        if slot["feasible"] == 0:
            slot["feasible"] = 0
            slot["start_min"] = slot["start_max"] = dom.start_lo
            slot["end_min"] = slot["end_max"] = dom.end_lo
        else:
            slot["feasible"] = 1
    return result


# ---------------------------------------------------------------------------
# database-backed billing service


def _completed_order(db, trip) -> dict | None:
    """The current order with both first and last stop reported (applied)."""
    if trip["active_order_id"] is None:
        return None
    order = db.execute(
        "SELECT * FROM trip_order WHERE id = ?", (trip["active_order_id"],)
    ).fetchone()
    if order is None or order["status"] != "completed":
        return None
    stops = json.loads(order["stops_json"])
    first = db.execute(
        "SELECT reported_at FROM arrival WHERE order_id = ? AND stop_idx = 0 AND applied = 1",
        (order["id"],),
    ).fetchone()
    last = db.execute(
        "SELECT reported_at FROM arrival WHERE order_id = ? AND stop_idx = ? AND applied = 1",
        (order["id"], len(stops) - 1),
    ).fetchone()
    if first is None or last is None:
        return None
    return {
        "order_id": order["id"],
        "stops": stops,
        "start_epoch": floor_iso_to_epoch(first["reported_at"]),
        "end_epoch": floor_iso_to_epoch(last["reported_at"]),
    }


def booked_blocks(db, vehicle: str) -> list[dict[str, int]]:
    """All booked periods of a vehicle, merged into disjoint half-open blocks."""
    rows = db.execute(
        "SELECT e.start_epoch AS lo, e.end_epoch AS hi"
        " FROM billing_entry e JOIN trip t ON t.id = e.trip_id"
        " WHERE t.vehicle = ? ORDER BY e.start_epoch, e.end_epoch",
        (vehicle,),
    ).fetchall()
    merged: list[dict[str, int]] = []
    for row in rows:
        lo, hi = int(row["lo"]), int(row["hi"])
        if merged and lo <= merged[-1]["hi"]:
            merged[-1]["hi"] = max(merged[-1]["hi"], hi)
        else:
            merged.append({"lo": lo, "hi": hi})
    return merged


def is_trip_booked(db, trip_id: int) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM billing_entry WHERE trip_id = ? LIMIT 1", (trip_id,)
        ).fetchone()
        is not None
    )


def billing_candidates(db, vehicle: str) -> list[dict]:
    """Trips of one vehicle that are fully reported and not booked yet."""
    rows = db.execute(
        "SELECT * FROM trip WHERE vehicle = ? ORDER BY id", (vehicle,)
    ).fetchall()
    out: list[dict] = []
    for trip in rows:
        if is_trip_booked(db, trip["id"]):
            continue
        order_info = _completed_order(db, trip)
        if order_info is None:
            continue
        out.append(
            {
                "trip_id": trip["id"],
                "code": trip["code"],
                "vehicle": trip["vehicle"],
                "driver_name": trip["driver_name"],
                "order_id": order_info["order_id"],
                "start_stop": order_info["stops"][0],
                "end_stop": order_info["stops"][-1],
                "start_epoch": order_info["start_epoch"],
                "end_epoch": order_info["end_epoch"],
                "start_iso": epoch_to_iso(order_info["start_epoch"]),
                "end_iso": epoch_to_iso(order_info["end_epoch"]),
            }
        )
    return out


def billing_vehicles(db) -> list[dict]:
    rows = db.execute(
        "SELECT vehicle, COUNT(*) AS n FROM trip GROUP BY vehicle ORDER BY vehicle"
    ).fetchall()
    out = []
    for row in rows:
        candidates = billing_candidates(db, row["vehicle"])
        blocks = booked_blocks(db, row["vehicle"])
        out.append(
            {
                "vehicle": row["vehicle"],
                "trip_count": row["n"],
                "candidate_count": len(candidates),
                "booked_count": sum(
                    1 for _ in db.execute(
                        "SELECT 1 FROM billing_entry e JOIN trip t ON t.id = e.trip_id"
                        " WHERE t.vehicle = ?",
                        (row["vehicle"],),
                    ).fetchall()
                ),
                "blocks": blocks,
                "candidates": candidates,
            }
        )
    return out


def _gate_bounds(
    raw: dict | None, candidate: dict, prefix: str, base: int
) -> tuple[int, int]:
    """Resolve one endpoint's inclusive interval from the request payload.

    Missing values default to the reported (floored) second.  The interval
    must contain that reported second and stay a sane width.
    """
    lo = hi = base
    if isinstance(raw, dict):
        has_lo = raw.get(f"{prefix}_lo") is not None
        has_hi = raw.get(f"{prefix}_hi") is not None
        # an unspecified bound stays pinned to the reported second
        lo = parse_epoch(raw[f"{prefix}_lo"], f"{prefix}_lo") if has_lo else base
        hi = parse_epoch(raw[f"{prefix}_hi"], f"{prefix}_hi") if has_hi else base
    if lo > hi:
        lo, hi = hi, lo
    if not (lo <= base <= hi):
        raise ApiError(
            400,
            "interval_must_contain_reported",
            f"车次 {candidate['code']} 的门岗区间必须包含原报整秒 {epoch_to_iso(base)}",
        )
    if hi - lo > MAX_INTERVAL_WIDTH:
        raise ApiError(400, "interval_too_wide", f"车次 {candidate['code']} 的门岗区间过宽")
    return lo, hi


def _resolve_request(db, body: dict) -> tuple[str, list[dict], list[dict]]:
    """Validate a preview/book request and resolve domains against the DB."""
    vehicle = (body.get("vehicle") or "").strip()
    if not vehicle:
        raise ApiError(400, "invalid_vehicle", "请选择车牌")
    raw_trips = body.get("trips")
    if not isinstance(raw_trips, list) or not raw_trips:
        raise ApiError(400, "no_trips", "请至少选择一个车次")
    if len(raw_trips) > MAX_BATCH_TRIPS:
        raise ApiError(400, "too_many_trips", f"每批最多 {MAX_BATCH_TRIPS} 趟")

    by_id = {c["trip_id"]: c for c in billing_candidates(db, vehicle)}
    picked: list[dict] = []
    seen: set[int] = set()
    for item in raw_trips:
        try:
            trip_id = int(item.get("trip_id")) if isinstance(item, dict) else int(item)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ApiError(400, "invalid_trip", "trip_id 必须是整数") from exc
        if trip_id in seen:
            raise ApiError(400, "duplicate_trip", "同一车次不能重复选择")
        seen.add(trip_id)
        candidate = by_id.get(trip_id)
        if candidate is None:
            raise ApiError(
                409,
                "trip_not_bookable",
                "存在未报完、不属于该车牌或已入账的车次，请刷新后重试",
            )
        gates = item.get("gates") if isinstance(item, dict) else None
        start_lo, start_hi = _gate_bounds(
            gates if isinstance(gates, dict) else None,
            candidate,
            "start",
            candidate["start_epoch"],
        )
        end_lo, end_hi = _gate_bounds(
            gates if isinstance(gates, dict) else None,
            candidate,
            "end",
            candidate["end_epoch"],
        )
        picked.append(
            {
                **candidate,
                "start_lo": start_lo,
                "start_hi": start_hi,
                "end_lo": end_lo,
                "end_hi": end_hi,
            }
        )
    return vehicle, picked, booked_blocks(db, vehicle)


def preview_billing(db, body: dict) -> dict:
    vehicle, picked, blocks = _resolve_request(db, body)
    domains = [
        TripDomain(
            key=str(p["trip_id"]),
            start_lo=p["start_lo"],
            start_hi=p["start_hi"],
            end_lo=p["end_lo"],
            end_hi=p["end_hi"],
        )
        for p in picked
    ]
    solved = solve(domains, [(b["lo"], b["hi"]) for b in blocks])
    rows = []
    all_feasible = True
    all_unique = True
    for p in picked:
        slot = solved[str(p["trip_id"])]
        feasible = bool(slot["feasible"])
        unique = (
            feasible
            and slot["start_min"] == slot["start_max"]
            and slot["end_min"] == slot["end_max"]
        )
        all_feasible &= feasible
        all_unique &= unique
        rows.append(
            {
                "trip_id": p["trip_id"],
                "code": p["code"],
                "driver_name": p["driver_name"],
                "start_stop": p["start_stop"],
                "end_stop": p["end_stop"],
                "reported_start_epoch": p["start_epoch"],
                "reported_end_epoch": p["end_epoch"],
                "reported_start_iso": p["start_iso"],
                "reported_end_iso": p["end_iso"],
                "gate": {
                    "start_lo": p["start_lo"],
                    "start_hi": p["start_hi"],
                    "end_lo": p["end_lo"],
                    "end_hi": p["end_hi"],
                    "start_lo_iso": epoch_to_iso(p["start_lo"]),
                    "start_hi_iso": epoch_to_iso(p["start_hi"]),
                    "end_lo_iso": epoch_to_iso(p["end_lo"]),
                    "end_hi_iso": epoch_to_iso(p["end_hi"]),
                },
                "feasible": feasible,
                "unique": unique,
                "start_min": slot["start_min"],
                "start_max": slot["start_max"],
                "end_min": slot["end_min"],
                "end_max": slot["end_max"],
                "start_min_iso": epoch_to_iso(slot["start_min"]),
                "start_max_iso": epoch_to_iso(slot["start_max"]),
                "end_min_iso": epoch_to_iso(slot["end_min"]),
                "end_max_iso": epoch_to_iso(slot["end_max"]),
                "bill_seconds_min": slot["end_min"] - slot["start_max"],
                "bill_seconds_max": slot["end_max"] - slot["start_min"],
            }
        )
    return {
        "vehicle": vehicle,
        "max_trips": MAX_BATCH_TRIPS,
        "blocks": blocks,
        "feasible": all_feasible,
        "all_unique": all_unique,
        "bookable": all_feasible and all_unique,
        "trips": rows,
    }


def _utcnow_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def book_billing(db, body: dict) -> dict:
    """Post a batch. Must run inside ``write_tx``.

    Everything is re-derived and re-checked against the current ledger: any
    overlap or trip booked in the meantime fails the whole batch without
    touching existing rows.
    """
    preview = preview_billing(db, body)
    if not preview["feasible"]:
        raise ApiError(409, "no_feasible_schedule", "存在无解车次，整批不能入账")
    if not preview["all_unique"]:
        raise ApiError(
            409,
            "endpoints_not_unique",
            "部分车次的起/终时刻在可行排法中不唯一，请凭门岗记录收窄区间后再入账",
            {"preview": preview},
        )
    now = _utcnow_iso()
    note = (body.get("note") or "").strip()[:200]
    cur = db.execute(
        "INSERT INTO billing_batch (vehicle, note, created_at) VALUES (?, ?, ?)",
        (preview["vehicle"], note, now),
    )
    batch_id = int(cur.lastrowid)
    for row in preview["trips"]:
        start, end = row["start_min"], row["end_min"]
        db.execute(
            "INSERT INTO billing_entry"
            " (batch_id, trip_id, start_epoch, end_epoch, bill_seconds,"
            "  start_lo_epoch, start_hi_epoch, end_lo_epoch, end_hi_epoch, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                row["trip_id"],
                start,
                end,
                end - start,
                row["gate"]["start_lo"],
                row["gate"]["start_hi"],
                row["gate"]["end_lo"],
                row["gate"]["end_hi"],
                now,
            ),
        )
    return {"batch_id": batch_id, "created_at": now, "preview": preview}


def billing_ledger(db, vehicle: str | None = None) -> list[dict]:
    sql = (
        "SELECT b.id AS batch_id, b.vehicle, b.note, b.created_at,"
        " e.trip_id, e.start_epoch, e.end_epoch, e.bill_seconds,"
        " e.start_lo_epoch, e.start_hi_epoch, e.end_lo_epoch, e.end_hi_epoch,"
        " t.code, t.driver_name"
        " FROM billing_batch b"
        " JOIN billing_entry e ON e.batch_id = b.id"
        " JOIN trip t ON t.id = e.trip_id"
    )
    params: tuple = ()
    if vehicle:
        sql += " WHERE b.vehicle = ?"
        params = (vehicle,)
    sql += " ORDER BY b.id DESC, e.id"
    rows = db.execute(sql, params).fetchall()
    batches: dict[int, dict] = {}
    order: list[int] = []
    for r in rows:
        bid = r["batch_id"]
        if bid not in batches:
            batches[bid] = {
                "batch_id": bid,
                "vehicle": r["vehicle"],
                "note": r["note"],
                "created_at": r["created_at"],
                "entries": [],
            }
            order.append(bid)
        batches[bid]["entries"].append(
            {
                "trip_id": r["trip_id"],
                "code": r["code"],
                "driver_name": r["driver_name"],
                "start_epoch": r["start_epoch"],
                "end_epoch": r["end_epoch"],
                "start_iso": epoch_to_iso(r["start_epoch"]),
                "end_iso": epoch_to_iso(r["end_epoch"]),
                "bill_seconds": r["bill_seconds"],
                "gate": {
                    "start_lo": r["start_lo_epoch"],
                    "start_hi": r["start_hi_epoch"],
                    "end_lo": r["end_lo_epoch"],
                    "end_hi": r["end_hi_epoch"],
                },
            }
        )
    return [batches[bid] for bid in order]
