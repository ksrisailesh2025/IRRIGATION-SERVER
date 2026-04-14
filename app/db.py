"""
SQLite event log.
Every watering cycle (run or skip) is written here.
DB is created automatically at first run.

All public functions are exception-safe: they log errors but never crash the
caller.  A DB failure should degrade gracefully (missing history) rather than
blocking the actual watering.
"""
import sqlite3
import os
import logging
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "irrigation.db")
logger  = logging.getLogger(__name__)


def _connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)  # wait up to 10s if DB is locked
    conn.row_factory = sqlite3.Row
    # Enable WAL for better concurrent read performance
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _migrate(conn):
    """
    Add columns introduced after the initial schema.
    SQLite does not support ADD COLUMN IF NOT EXISTS so we check manually.
    """
    cursor = conn.execute("PRAGMA table_info(events)")
    existing = {row["name"] for row in cursor.fetchall()}
    for col, defn in (
        ("rain_prob", "INTEGER"),
        ("et0_mm",    "REAL"),
    ):
        if col not in existing:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} {defn}")
            logger.info(f"DB migration: added column '{col}'")
    conn.commit()


def init_db():
    """
    Create tables if they don't exist, then apply pending migrations.
    Called at startup — raises on failure so the server refuses to start
    with a broken DB rather than silently losing history.
    """
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT    NOT NULL,
                trigger     TEXT    NOT NULL,
                temp        REAL,
                rain_mm     REAL,
                rain_prob   INTEGER,
                duration    INTEGER,
                skipped     INTEGER NOT NULL DEFAULT 0,
                skip_reason TEXT,
                esp_ok      INTEGER NOT NULL DEFAULT 0,
                et0_mm      REAL
            )
        """)
        conn.commit()
        _migrate(conn)
    logger.info(f"DB initialised at {DB_PATH}")


def log_event(
    trigger,        # 'scheduler' | 'manual'
    temp=None,
    rain_mm=None,
    rain_prob=None,
    duration=None,
    skipped=False,
    skip_reason=None,
    esp_ok=False,
    et0_mm=None,
):
    """
    Write a watering event.  Never raises — a DB failure is logged but the
    caller (scheduler, API endpoint) continues normally.
    """
    ts = datetime.now(timezone.utc).isoformat()
    try:
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO events
                  (ts, trigger, temp, rain_mm, rain_prob, duration, skipped, skip_reason, esp_ok, et0_mm)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts, trigger,
                    temp, rain_mm, rain_prob,
                    duration,
                    1 if skipped else 0,
                    skip_reason,
                    1 if esp_ok else 0,
                    et0_mm,
                ),
            )
            conn.commit()
    except sqlite3.OperationalError as e:
        # Covers: disk full, DB locked beyond timeout, read-only filesystem
        logger.error(f"log_event DB write failed (OperationalError): {e}")
    except sqlite3.DatabaseError as e:
        # Covers: corruption, schema mismatch
        logger.error(f"log_event DB write failed (DatabaseError): {e}")
    except Exception as e:
        logger.error(f"log_event unexpected error: {e}")


def get_history(limit=50):
    """
    Return last N events, newest first.
    Returns [] on any error rather than raising.
    """
    try:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError as e:
        logger.error(f"get_history DB read failed (OperationalError): {e}")
        return []
    except sqlite3.DatabaseError as e:
        logger.error(f"get_history DB read failed (DatabaseError): {e}")
        return []
    except Exception as e:
        logger.error(f"get_history unexpected error: {e}")
        return []
