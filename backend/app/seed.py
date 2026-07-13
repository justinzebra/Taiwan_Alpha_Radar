"""Database bootstrap & seeding.

Creates tables (if missing) and runs the pipeline once so the app has data on
first boot. Idempotent: skips the pipeline if today's analysis already exists.
Can be invoked standalone (``python -m app.seed``) or from the app lifespan.
"""
from __future__ import annotations

import logging
import threading
from datetime import date

from sqlalchemy import inspect, text

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models import DataSourceState, StockScore  # noqa: F401 - ensure models are registered
import app.models  # noqa: F401  (registers all tables on Base.metadata)
from app.services.pipeline import run_daily_pipeline, sync_universe

logger = logging.getLogger(__name__)

_seed_lock = threading.Lock()
_seed_thread: threading.Thread | None = None


def init_db() -> None:
    """Create all tables."""
    Base.metadata.create_all(bind=engine)
    _ensure_prediction_columns()
    logger.info("Database tables ensured.")


def _ensure_prediction_columns() -> None:
    """Add nullable v2 columns when an existing DB predates this schema."""
    inspector = inspect(engine)
    if "daily_predictions" not in inspector.get_table_names():
        return
    existing = {
        column["name"] for column in inspector.get_columns("daily_predictions")
    }
    columns = {
        "adjusted_score": "FLOAT",
        "market_breadth": "FLOAT",
        "market_regime": "VARCHAR(32)",
        "quality_tag": "VARCHAR(32)",
        "quality_reason": "VARCHAR(255)",
        "institutional_foreign_net": "INTEGER",
        "institutional_trust_net": "INTEGER",
        "institutional_dealer_net": "INTEGER",
        "institutional_total_net": "INTEGER",
        "institutional_intensity": "FLOAT",
        "institutional_tag": "VARCHAR(32)",
        "institutional_reason": "VARCHAR(255)",
        "is_preview": "BOOLEAN DEFAULT 0",
        "price_status": "VARCHAR(32) DEFAULT 'final_close'",
        "price_timestamp": "DATETIME",
    }
    missing = [(name, ddl) for name, ddl in columns.items() if name not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for name, ddl in missing:
            conn.execute(text(f"ALTER TABLE daily_predictions ADD COLUMN {name} {ddl}"))


def seed_if_empty() -> None:
    """Run the pipeline for today if no analysis exists yet."""
    db = SessionLocal()
    try:
        sync_universe(db)
        today = date.today()
        has_analysis = db.query(StockScore).first() is not None
        source_state = db.get(DataSourceState, "market_data_provider")
        last_run = db.get(DataSourceState, "pipeline_last_requested_date")
        source_matches = (
            source_state is not None and source_state.value == settings.data_provider
        )
        already_requested_today = (
            last_run is not None and last_run.value == today.isoformat()
        )
        if has_analysis and source_matches and already_requested_today:
            logger.info("Seed skipped: analysis for %s already present.", today)
            return
        logger.info("Seeding database with analysis for %s ...", today)
        run_daily_pipeline(db, today)
    finally:
        db.close()


def _seed_worker() -> None:
    """Run startup refresh without delaying API readiness."""
    if not _seed_lock.acquire(blocking=False):
        logger.info("Startup refresh skipped: another refresh is already running.")
        return
    try:
        seed_if_empty()
    except Exception:  # noqa: BLE001 - background failure must not stop the API
        logger.exception("Background startup refresh failed.")
    finally:
        _seed_lock.release()


def seed_in_background() -> threading.Thread | None:
    """Start an idempotent daemon refresh and return immediately."""
    global _seed_thread
    if _seed_thread is not None and _seed_thread.is_alive():
        return _seed_thread
    _seed_thread = threading.Thread(
        target=_seed_worker,
        name="startup-data-refresh",
        daemon=True,
    )
    _seed_thread.start()
    return _seed_thread


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    init_db()
    seed_if_empty()


if __name__ == "__main__":
    main()
