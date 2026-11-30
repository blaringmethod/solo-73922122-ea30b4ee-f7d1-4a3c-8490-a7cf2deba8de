"""SQLite access helpers.

The application uses one connection per request, autocommit mode and explicit
``BEGIN IMMEDIATE`` transactions for all writes.  That keeps the small demo
deployment safe with gunicorn's threaded worker while still making the
exactly-once / handover decisions atomic.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS route_version (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    start_stop    TEXT NOT NULL,
    end_stop      TEXT NOT NULL,
    middle_stops  TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trip (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    vehicle         TEXT NOT NULL,
    driver_name     TEXT NOT NULL,
    token           TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'running', 'completed')),
    active_order_id INTEGER,
    claimed_at      TEXT,
    completed_at    TEXT,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trip_order (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id             INTEGER NOT NULL REFERENCES trip(id),
    seq                 INTEGER NOT NULL,
    route_version_id    INTEGER NOT NULL REFERENCES route_version(id),
    stops_json          TEXT NOT NULL,
    status              TEXT NOT NULL
                        CHECK (status IN ('active', 'superseded', 'completed')),
    handover_request_id INTEGER,
    created_at          TEXT NOT NULL,
    UNIQUE (trip_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_order_handover
    ON trip_order(handover_request_id)
    WHERE handover_request_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS handover_request (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id           INTEGER NOT NULL REFERENCES trip(id),
    from_order_id     INTEGER NOT NULL REFERENCES trip_order(id),
    status            TEXT NOT NULL
                      CHECK (status IN ('pending', 'accepted', 'returned', 'declined')),
    note              TEXT NOT NULL DEFAULT '',
    requested_at      TEXT NOT NULL,
    resolved_at       TEXT,
    resolved_reason   TEXT,
    new_order_id      INTEGER,
    client_request_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_handover_one_pending
    ON handover_request(trip_id)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS arrival (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES trip_order(id),
    event_id    TEXT NOT NULL,
    stop_idx    INTEGER NOT NULL,
    reported_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    applied     INTEGER NOT NULL DEFAULT 1,
    reason      TEXT,
    UNIQUE (order_id, event_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_arrival_one_per_stop
    ON arrival(order_id, stop_idx)
    WHERE applied = 1;
CREATE INDEX IF NOT EXISTS ix_arrival_order ON arrival(order_id);

CREATE INDEX IF NOT EXISTS ix_order_trip ON trip_order(trip_id);
CREATE INDEX IF NOT EXISTS ix_handover_trip ON handover_request(trip_id);

-- Outsourced shuttle billing batches.  A batch books several fully reported,
-- not-yet-booked trips of one vehicle at once.  All times are whole UTC
-- seconds stored as integers; billable seconds are end_epoch - start_epoch.
CREATE TABLE IF NOT EXISTS billing_batch (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle     TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_billing_batch_vehicle ON billing_batch(vehicle);

CREATE TABLE IF NOT EXISTS billing_entry (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id          INTEGER NOT NULL REFERENCES billing_batch(id),
    trip_id           INTEGER NOT NULL REFERENCES trip(id),
    start_epoch       INTEGER NOT NULL,
    end_epoch         INTEGER NOT NULL,
    bill_seconds      INTEGER NOT NULL,
    -- the gate-record intervals supplied when the batch was verified
    start_lo_epoch    INTEGER NOT NULL,
    start_hi_epoch    INTEGER NOT NULL,
    end_lo_epoch      INTEGER NOT NULL,
    end_hi_epoch      INTEGER NOT NULL,
    created_at        TEXT NOT NULL,
    CHECK (end_epoch > start_epoch),
    CHECK (bill_seconds = end_epoch - start_epoch),
    CHECK (start_lo_epoch <= start_epoch AND start_epoch <= start_hi_epoch),
    CHECK (end_lo_epoch <= end_epoch AND end_epoch <= end_hi_epoch)
);
-- a trip can be booked at most once
CREATE UNIQUE INDEX IF NOT EXISTS ux_billing_entry_trip ON billing_entry(trip_id);
CREATE INDEX IF NOT EXISTS ix_billing_entry_batch ON billing_entry(batch_id);
"""


def connect(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=15,
        isolation_level=None,  # explicit transactions
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(_exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


@contextmanager
def write_tx(db: sqlite3.Connection):
    """Serialise a write and roll it back on any exception."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def init_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
