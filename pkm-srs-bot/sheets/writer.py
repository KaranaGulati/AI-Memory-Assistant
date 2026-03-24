"""
Write/update session rows to SQLite database.
Replaces the previous Google Sheets writer.
All function signatures preserved for caller compatibility —
sheet_id parameter is accepted but ignored.
"""

import asyncio
import logging
from models.note_record import NoteRecord
from sheets.client import get_connection

logger = logging.getLogger(__name__)


def _write_row_sync(sheet_id: str, record: NoteRecord) -> bool:
    """Insert a new session row into the database."""
    conn = get_connection()
    try:
        conn.execute(
            """INSERT INTO sessions
               (note_name, date_studied, session_type, confidence_level,
                weak_areas, theoretical_score, mcq_score, next_revision_date,
                revision_count, status, model_used, notes_field)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.note_name,
                record.date_studied.isoformat(),
                record.session_type,
                record.confidence_level,
                record.weak_areas,
                record.theoretical_score,
                record.mcq_score,
                record.next_revision_date.isoformat() if record.next_revision_date else None,
                record.revision_count,
                record.status,
                record.model_used,
                record.notes_field,
            ),
        )
        conn.commit()
        logger.info("Session row written for '%s'", record.note_name)
        return True
    except Exception as e:
        logger.error("Database write failed for '%s': %s", record.note_name, e)
        conn.rollback()
        return False
    finally:
        conn.close()


def write_session_row(sheet_id: str, record: NoteRecord) -> bool:
    """Append a new session row to the database."""
    return _write_row_sync(sheet_id, record)


async def write_session_row_async(sheet_id: str, record: NoteRecord) -> bool:
    """Async wrapper — runs the write in a thread pool to avoid blocking."""
    return await asyncio.to_thread(_write_row_sync, sheet_id, record)


def update_note_status(sheet_id: str, note_name: str, new_status: str) -> bool:
    """Update the status on the latest row for a given note."""
    conn = get_connection()
    try:
        # Find the latest row id for this note
        row = conn.execute(
            "SELECT id FROM sessions WHERE note_name COLLATE NOCASE = ? "
            "ORDER BY id DESC LIMIT 1",
            (note_name,),
        ).fetchone()

        if row is None:
            logger.warning("Note '%s' not found in database", note_name)
            return False

        conn.execute(
            "UPDATE sessions SET status = ? WHERE id = ?",
            (new_status, row["id"]),
        )
        conn.commit()
        logger.info("Status updated to '%s' for '%s'", new_status, note_name)
        return True
    except Exception as e:
        logger.error("Status update failed for '%s': %s", note_name, e)
        conn.rollback()
        return False
    finally:
        conn.close()


def reset_note_sessions(sheet_id: str, note_name: str) -> int:
    """Delete ALL session rows for a note. Returns count deleted, or -1 on failure."""
    conn = get_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM sessions WHERE note_name COLLATE NOCASE = ?",
            (note_name,),
        )
        count = cursor.rowcount
        conn.commit()
        logger.info("Reset: deleted %d row(s) for '%s'", count, note_name)
        return count
    except Exception as e:
        logger.error("Reset failed for '%s': %s", note_name, e)
        conn.rollback()
        return -1
    finally:
        conn.close()


def update_revision_date(sheet_id: str, note_name: str, new_date: "date") -> bool:
    """Update next_revision_date for the latest row of a given note."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id FROM sessions WHERE note_name COLLATE NOCASE = ? "
            "ORDER BY id DESC LIMIT 1",
            (note_name,),
        ).fetchone()

        if row is None:
            logger.warning("Note '%s' not found for date update", note_name)
            return False

        conn.execute(
            "UPDATE sessions SET next_revision_date = ? WHERE id = ?",
            (new_date.isoformat(), row["id"]),
        )
        conn.commit()
        logger.info("Revision date updated to '%s' for '%s'", new_date.isoformat(), note_name)
        return True
    except Exception as e:
        logger.error("Revision date update failed for '%s': %s", note_name, e)
        conn.rollback()
        return False
    finally:
        conn.close()
