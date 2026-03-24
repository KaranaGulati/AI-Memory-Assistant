"""Pydantic model for a Google Sheet row (note tracking record)."""

import logging
import math
from datetime import date
from typing import Optional
from pydantic import BaseModel

logger = logging.getLogger(__name__)


def _safe_float(value: str, default: float = 0.0) -> float:
    """Parse a float from a sheet cell, returning default on failure.
    Rejects NaN and Infinity values (Fix #6)."""
    if not value:
        return default
    try:
        result = float(value)
        # Fix #6: reject NaN/Infinity — they poison retention math
        if not math.isfinite(result):
            logger.warning("Non-finite float '%s' in sheet — using default %.1f", value, default)
            return default
        return result
    except (ValueError, TypeError):
        logger.warning("Could not parse float from '%s', using default %.1f", value, default)
        return default


def _safe_int(value: str, default: int = 0) -> int:
    """Parse an int from a sheet cell, returning default on failure."""
    if not value:
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        logger.warning("Could not parse int from '%s', using default %d", value, default)
        return default


def _safe_date(value: str) -> Optional[date]:
    """Parse a date from a sheet cell, returning None on failure."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (ValueError, TypeError):
        logger.warning("Could not parse date from '%s', returning None", value)
        return None


def _sanitize_for_sheets(value: str) -> str:
    """Prevent formula injection in Google Sheets (Fix #3).
    Prefixes with a single-quote if the value starts with =, +, -, or @."""
    if value and value[0] in ('=', '+', '-', '@'):
        return "'" + value
    return value


class NoteRecord(BaseModel):
    note_name: str
    date_studied: date
    session_type: str  # Study / Revision / Intensive
    confidence_level: str  # Low / Moderate / Good / High
    weak_areas: str = ""
    theoretical_score: float = 0.0
    mcq_score: float = 0.0
    next_revision_date: Optional[date] = None
    revision_count: int = 0
    status: str = "Active"  # Active / Paused / Mastered / Intensive
    model_used: str = ""
    notes_field: str = ""

    def to_sheet_row(self) -> list[str]:
        # Fix #3: sanitize user-supplied text fields to prevent formula injection
        return [
            _sanitize_for_sheets(self.note_name),
            self.date_studied.isoformat(),
            self.session_type,
            self.confidence_level,
            _sanitize_for_sheets(self.weak_areas),
            str(self.theoretical_score),
            str(self.mcq_score),
            self.next_revision_date.isoformat() if self.next_revision_date else "",
            str(self.revision_count),
            self.status,
            self.model_used,
            _sanitize_for_sheets(self.notes_field),
        ]

    @classmethod
    def from_sheet_row(cls, row: list[str]) -> "NoteRecord":
        # Pad row to expected length (copy first to avoid mutating the original)
        row = list(row)
        while len(row) < 12:
            row.append("")
        # L2 fix: skip rows with empty note names
        if not row[0].strip():
            raise ValueError("Empty note_name in sheet row")
        # Fix #8: warn when date_studied is empty/unparseable instead of silently using today()
        parsed_date = _safe_date(row[1])
        if parsed_date is None:
            logger.warning(
                "Empty/invalid date_studied for note '%s' (row[1]='%s') — falling back to today()",
                row[0], row[1],
            )
            parsed_date = date.today()
        return cls(
            note_name=row[0],
            date_studied=parsed_date,
            session_type=row[2] or "Study",
            confidence_level=row[3] or "Moderate",
            weak_areas=row[4],
            theoretical_score=_safe_float(row[5]),
            mcq_score=_safe_float(row[6]),
            next_revision_date=_safe_date(row[7]),
            revision_count=_safe_int(row[8]),
            status=row[9] or "Active",
            model_used=row[10],
            notes_field=row[11],
        )
