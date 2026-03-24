"""
Read note history, due notes, and overdue notes from SQLite database.
Replaces the previous Google Sheets reader.
All function signatures preserved for caller compatibility —
sheet_id parameter is accepted but ignored (SQLite is local).
"""

import logging
from datetime import date
from models.note_record import NoteRecord
from sheets.client import get_connection

logger = logging.getLogger(__name__)


def _invalidate_cache():
    """No-op — kept for API compatibility.
    SQLite reads are fast enough that no caching layer is needed."""
    pass


def _row_to_record(row) -> NoteRecord:
    """Convert a sqlite3.Row to a NoteRecord."""
    from models.note_record import _safe_float, _safe_int, _safe_date

    return NoteRecord(
        note_name=row["note_name"],
        date_studied=_safe_date(row["date_studied"]) or date.today(),
        session_type=row["session_type"] or "Study",
        confidence_level=row["confidence_level"] or "Moderate",
        weak_areas=row["weak_areas"] or "",
        theoretical_score=_safe_float(row["theoretical_score"]),
        mcq_score=_safe_float(row["mcq_score"]),
        next_revision_date=_safe_date(row["next_revision_date"]),
        revision_count=_safe_int(row["revision_count"]),
        status=row["status"] or "Active",
        model_used=row["model_used"] or "",
        notes_field=row["notes_field"] or "",
    )


def get_all_records(sheet_id: str) -> list[NoteRecord]:
    """Read all session records from the database."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY date_studied, id"
        ).fetchall()
        records = []
        for row in rows:
            try:
                records.append(_row_to_record(row))
            except Exception as e:
                logger.warning("Skipping malformed row id=%s: %s", row["id"], e)
        return records
    finally:
        conn.close()


def _get_latest_by_note(sheet_id: str) -> dict[str, NoteRecord]:
    """Get the latest record per note (case-insensitive).
    Uses the row with the highest id for each note_name to pick the latest."""
    conn = get_connection()
    try:
        # Subquery: get the max id for each note (case-insensitive)
        rows = conn.execute("""
            SELECT s.* FROM sessions s
            INNER JOIN (
                SELECT MAX(id) as max_id
                FROM sessions
                GROUP BY note_name COLLATE NOCASE
            ) latest ON s.id = latest.max_id
        """).fetchall()

        result: dict[str, NoteRecord] = {}
        for row in rows:
            try:
                record = _row_to_record(row)
                result[record.note_name.lower()] = record
            except Exception as e:
                logger.warning("Skipping malformed row: %s", e)
        return result
    finally:
        conn.close()


def get_note_history(sheet_id: str, note_name: str) -> list[NoteRecord]:
    """Get all session records for a specific note, ordered by date."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE note_name COLLATE NOCASE = ? "
            "ORDER BY date_studied, id",
            (note_name,),
        ).fetchall()
        return [_row_to_record(row) for row in rows]
    finally:
        conn.close()


def get_latest_record(sheet_id: str, note_name: str) -> NoteRecord | None:
    """Get the most recent session record for a note."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE note_name COLLATE NOCASE = ? "
            "ORDER BY id DESC LIMIT 1",
            (note_name,),
        ).fetchone()
        return _row_to_record(row) if row else None
    finally:
        conn.close()


def get_due_notes(sheet_id: str, target_date: date) -> list[NoteRecord]:
    """Get all notes with next_revision_date == target_date and status Active/Intensive."""
    latest_by_note = _get_latest_by_note(sheet_id)
    return [
        r for r in latest_by_note.values()
        if r.status in ("Active", "Intensive")
        and r.next_revision_date is not None
        and r.next_revision_date == target_date
    ]


def get_overdue_notes(sheet_id: str, today: date | None = None) -> list[NoteRecord]:
    """Get all notes with next_revision_date < today and status Active/Intensive."""
    if today is None:
        today = date.today()
    latest_by_note = _get_latest_by_note(sheet_id)
    return [
        r for r in latest_by_note.values()
        if r.status in ("Active", "Intensive")
        and r.next_revision_date is not None
        and r.next_revision_date < today
    ]


def get_active_notes(sheet_id: str) -> list[NoteRecord]:
    """Get latest record for all notes with status Active/Intensive."""
    latest_by_note = _get_latest_by_note(sheet_id)
    return [r for r in latest_by_note.values() if r.status in ("Active", "Intensive")]


def get_daily_load(sheet_id: str, target_date: date) -> int:
    """Count how many notes are scheduled for a given date."""
    return len(get_due_notes(sheet_id, target_date))


def get_week_due_notes(
    sheet_id: str, start_date: date = None,
) -> dict[date, list[NoteRecord]]:
    """Get due notes for each day in the next 7 days."""
    from datetime import timedelta

    if start_date is None:
        start_date = date.today()

    end_date = start_date + timedelta(days=6)
    latest_by_note = _get_latest_by_note(sheet_id)
    result: dict[date, list[NoteRecord]] = {}

    for record in latest_by_note.values():
        if (
            record.status in ("Active", "Intensive")
            and record.next_revision_date is not None
            and start_date <= record.next_revision_date <= end_date
        ):
            day = record.next_revision_date
            result.setdefault(day, []).append(record)

    return result
