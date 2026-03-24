"""
Database client — SQLite connection management.
Replaces the previous Google Sheets client with a local SQLite database.
"""

import logging
import sqlite3
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = DB_DIR / "pkm_srs.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    note_name       TEXT    NOT NULL,
    date_studied    TEXT    NOT NULL,
    session_type    TEXT    NOT NULL DEFAULT 'Study',
    confidence_level TEXT   DEFAULT '',
    weak_areas      TEXT    DEFAULT '',
    theoretical_score REAL  DEFAULT 0.0,
    mcq_score       REAL    DEFAULT 0.0,
    next_revision_date TEXT,
    revision_count  INTEGER DEFAULT 0,
    status          TEXT    DEFAULT 'Active',
    model_used      TEXT    DEFAULT '',
    notes_field     TEXT    DEFAULT '',
    created_at      TEXT    DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_sessions_note_name
    ON sessions (note_name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_sessions_next_revision_date
    ON sessions (next_revision_date);
CREATE INDEX IF NOT EXISTS idx_sessions_status
    ON sessions (status);
"""

_initialized = False
_init_lock = threading.Lock()


def _ensure_db():
    """Create the data directory and database table if they don't exist."""
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:  # Double-check after acquiring lock
            return
        DB_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(DB_PATH))
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.close()
        _initialized = True
        logger.info("SQLite database ready at %s", DB_PATH)


def get_connection() -> sqlite3.Connection:
    """Get a new SQLite connection. Each call returns a fresh connection
    for thread safety. Caller is responsible for closing it."""
    _ensure_db()
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def reset_client():
    """No-op — kept for API compatibility. SQLite doesn't need client reset."""
    pass
