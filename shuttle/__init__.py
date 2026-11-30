"""Flask application factory for the shuttle detour dispatcher."""

from __future__ import annotations

import os
import time

from flask import Flask, jsonify

from . import db as dbmod
from .errors import ApiError
from .routes import bp as api_bp
from .service import create_initial_route


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.update(
        DATABASE=os.environ.get("SHUTTLE_DB", os.path.join(os.getcwd(), "data", "shuttle.db")),
        JSON_AS_ASCII=False,
        MAX_CONTENT_LENGTH=1024 * 1024,
        SEED=os.environ.get("SHUTTLE_SEED", "1") == "1",
    )
    if config:
        app.config.update(config)
    app.json.ensure_ascii = False

    dbmod.init_app(app)

    @app.errorhandler(ApiError)
    def handle_api_error(exc: ApiError):
        return jsonify(exc.payload()), exc.status

    @app.errorhandler(404)
    def handle_404(exc):
        return jsonify({"error": {"code": "not_found", "message": "页面或接口不存在"}}), 404

    @app.errorhandler(405)
    def handle_405(exc):
        return jsonify({"error": {"code": "method_not_allowed", "message": "请求方法不支持"}}), 405

    @app.errorhandler(413)
    def handle_413(exc):
        return jsonify({"error": {"code": "too_large", "message": "请求体过大"}}), 413

    app.register_blueprint(api_bp)

    with app.app_context():
        conn = dbmod.get_db()
        # Several gunicorn workers may boot at the same time; retry briefly if
        # another worker is holding the schema lock.
        for attempt in range(10):
            try:
                dbmod.init_schema(conn)
                break
            except Exception:
                if attempt == 9:
                    raise
                time.sleep(0.2 * (attempt + 1))
        # Seeding is idempotent and runs inside the write lock so that several
        # gunicorn workers booting at once cannot create duplicates.
        with dbmod.write_tx(conn):
            create_initial_route(conn)
            if app.config.get("SEED"):
                seed_demo_trips(conn)

    return app


def seed_demo_trips(conn) -> None:
    """Create a couple of named demo trips once, so the pages are not empty.

    Must be called inside a write transaction; the row count check is repeated
    inside that lock so concurrent workers do not seed twice.
    """
    existing = conn.execute("SELECT COUNT(*) AS n FROM trip").fetchone()["n"]
    if existing:
        return
    from .service import create_trip

    create_trip(conn, "苏E·A1023", "王师傅", code="T-001")
    create_trip(conn, "苏E·B2087", "李师傅", code="T-002")
