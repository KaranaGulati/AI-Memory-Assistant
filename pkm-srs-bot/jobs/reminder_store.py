"""
Persistent reminder store: saves scheduled reminders to a JSON file
so they survive bot restarts. Loaded on startup and re-scheduled.
"""

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_STORE_FILE = Path(__file__).resolve().parent.parent / "data" / "pending_reminders.json"


def _load_store() -> list[dict]:
    """Load the reminder store from disk. Returns [] on corruption (Fix #5)."""
    try:
        if _STORE_FILE.exists():
            data = json.loads(_STORE_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                logger.warning("Reminder store is not a list — returning empty")
                return []
            return data
    except (json.JSONDecodeError, Exception) as e:
        logger.warning("Failed to load reminder store: %s — returning empty", e)
    return []


def _save_store(reminders: list[dict]):
    """Write the reminder store to disk atomically (Fix #5)."""
    try:
        _STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=_STORE_FILE.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(reminders, f, indent=2)
            os.replace(tmp_path, _STORE_FILE)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.warning("Failed to save reminder store: %s", e)


def persist_reminder(
    fire_at_iso: str,
    note_name: str = "",
    message: str = "",
    job_name: str = "",
):
    """Add a reminder to the persistent store."""
    reminders = _load_store()
    entry = {
        "fire_at": fire_at_iso,
        "note_name": note_name,
        "message": message,
        "job_name": job_name,
        "created": datetime.now().isoformat(),
    }
    reminders.append(entry)
    _save_store(reminders)
    logger.info("Persisted reminder: %s at %s", note_name or message[:40], fire_at_iso)


def remove_reminder(job_name: str = "", note_name: str = ""):
    """Remove a reminder from the persistent store by job name or note name."""
    reminders = _load_store()
    before = len(reminders)
    if job_name:
        reminders = [r for r in reminders if r.get("job_name") != job_name]
    elif note_name:
        reminders = [r for r in reminders if r.get("note_name", "").lower() != note_name.lower()]
    after = len(reminders)
    if before != after:
        _save_store(reminders)
        logger.info("Removed %d reminder(s) from store", before - after)


def clear_all_reminders():
    """Clear all persisted reminders."""
    _save_store([])
    logger.info("Cleared all persisted reminders")


def get_pending_reminders() -> list[dict]:
    """Get all reminders that haven't fired yet (fire_at > now)."""
    reminders = _load_store()
    now = datetime.now()
    pending = []
    expired = 0
    for r in reminders:
        try:
            fire_at = datetime.fromisoformat(r["fire_at"])
            if fire_at > now:
                pending.append(r)
            else:
                expired += 1
        except (ValueError, KeyError):
            expired += 1

    # Clean up expired entries
    if expired > 0:
        _save_store(pending)
        logger.info("Cleaned up %d expired reminders from store", expired)

    return pending
