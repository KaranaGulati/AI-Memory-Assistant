"""
Intensive study mode: deadline-driven folder registration, aggressive scheduling,
exam date shifts, cleanup, and auto-detection.
"""

import logging
from datetime import date, timedelta
from pathlib import Path

from rapidfuzz import fuzz

from config import load_intensive_folders, save_intensive_folders
from core.note_parser import search_vault_folders
from models.note_record import NoteRecord
from sheets.writer import write_session_row, update_note_status
from sheets.reader import get_note_history, _invalidate_cache

logger = logging.getLogger(__name__)

# ── Aggressive interval tiers ──
# Each tier is a list of intervals (in days) indexed by revision_count.
# revision_count 0 → first interval, 1 → second, etc.
# If revision_count exceeds the list, use the last value.

_INTERVALS = {
    "relaxed":    [1, 2, 4, 7, 10, 14],   # >14 days remaining
    "compressed": [1, 2, 3, 5, 7],         # 7–14 days
    "high_freq":  [1, 1, 2, 3],            # 3–7 days
    "daily":      [1],                      # <3 days
}


def get_intensive_interval(days_remaining: int, revision_count: int) -> int:
    """
    Return the next revision interval (in days) based on urgency tier.
    The interval is capped so the next revision doesn't exceed the exam date.
    """
    if days_remaining <= 0:
        return 1  # Exam day or past — cram

    if days_remaining < 3:
        tier = _INTERVALS["daily"]
    elif days_remaining <= 7:
        tier = _INTERVALS["high_freq"]
    elif days_remaining <= 14:
        tier = _INTERVALS["compressed"]
    else:
        tier = _INTERVALS["relaxed"]

    idx = min(revision_count, len(tier) - 1)
    interval = tier[idx]

    # Never schedule past the exam
    return min(interval, days_remaining)


def search_vault_folders_fuzzy(vault_path: str, query: str) -> list[dict]:
    """Thin wrapper around note_parser.search_vault_folders."""
    return search_vault_folders(vault_path, query, threshold=60)


def preview_intensive_folder(
    vault_path: str,
    folder_query: str,
    exam_date_str: str,
) -> dict:
    """
    Preview what would happen if we registered a folder for intensive study.
    Does NOT actually register anything — just finds the folder, counts notes,
    and returns a summary for user confirmation.

    Returns: {"folder_name": ..., "folder_path": ..., "note_count": N, "exam_date": ...,
              "note_names": [...], "already_registered": bool}
             or {"error": "..."} on failure.
    """
    # Validate exam date
    try:
        exam_date = date.fromisoformat(exam_date_str)
    except (ValueError, TypeError):
        return {"error": f"Invalid exam date: '{exam_date_str}'. Please use YYYY-MM-DD format."}

    if exam_date <= date.today():
        return {"error": f"Exam date {exam_date_str} is today or in the past. Please provide a future date."}

    # Find the folder
    matches = search_vault_folders_fuzzy(vault_path, folder_query)
    if not matches:
        return {"error": f"Could not find a folder matching '{folder_query}' in your vault."}

    best = matches[0]
    folder_name = best["name"]
    folder_path = best["path"]

    # Check for duplicate registration
    folders = load_intensive_folders()
    already_registered = False
    for existing in folders:
        if existing["folder_name"].lower() == folder_name.lower():
            already_registered = True
            break

    # Count .md files
    folder = Path(folder_path)
    md_files = list(folder.rglob("*.md"))
    note_names = [f.stem for f in md_files]

    if not md_files:
        return {"error": f"Folder '{folder_name}' exists but contains no .md files."}

    days_left = (exam_date - date.today()).days

    return {
        "folder_name": folder_name,
        "folder_path": folder_path,
        "note_count": len(note_names),
        "note_names": note_names,
        "exam_date": exam_date_str,
        "days_remaining": days_left,
        "already_registered": already_registered,
    }


def register_intensive_folder(
    vault_path: str,
    folder_query: str,
    exam_date_str: str,
    sheet_id: str,
) -> dict:
    """
    Register a vault folder for intensive study.

    Steps:
    1. Fuzzy-match the folder in the vault
    2. Validate the exam date
    3. Find all .md files inside
    4. Write each as an Intensive note in the sheet (or update existing Active ones)
    5. Save to intensive_folders.json

    Returns: {"folder_name": ..., "notes_registered": N, "exam_date": ...}
             or {"error": "..."} on failure.
    """
    # Validate exam date
    try:
        exam_date = date.fromisoformat(exam_date_str)
    except (ValueError, TypeError):
        return {"error": f"Invalid exam date: '{exam_date_str}'. Please use YYYY-MM-DD format."}

    if exam_date <= date.today():
        return {"error": f"Exam date {exam_date_str} is today or in the past. Please provide a future date."}

    # Find the folder
    matches = search_vault_folders_fuzzy(vault_path, folder_query)
    if not matches:
        return {"error": f"Could not find a folder matching '{folder_query}' in your vault."}

    best = matches[0]
    folder_name = best["name"]
    folder_path = best["path"]

    # Check for duplicate registration
    folders = load_intensive_folders()
    for existing in folders:
        if existing["folder_name"].lower() == folder_name.lower():
            # Update exam date instead of duplicating
            existing["exam_date"] = exam_date_str
            save_intensive_folders(folders)
            logger.info(
                "Updated existing intensive folder '%s' exam date to %s",
                folder_name, exam_date_str,
            )
            return {
                "folder_name": folder_name,
                "notes_registered": len(existing.get("notes", [])),
                "exam_date": exam_date_str,
                "updated": True,
            }

    # Find all .md files in the folder
    folder = Path(folder_path)
    md_files = list(folder.rglob("*.md"))

    if not md_files:
        return {"error": f"Folder '{folder_name}' exists but contains no .md files."}

    # Register each note
    note_names = []
    for md_file in md_files:
        note_name = md_file.stem
        note_names.append(note_name)

        # Check if already tracked
        history = get_note_history(sheet_id, note_name)
        if history:
            latest = history[-1]
            if latest.status == "Active":
                # Update to Intensive
                update_note_status(sheet_id, note_name, "Intensive")
                logger.info("Upgraded '%s' from Active to Intensive.", note_name)
            elif latest.status == "Intensive":
                logger.info("'%s' is already Intensive — skipping.", note_name)
            # If Paused/Mastered, still re-register as Intensive
            elif latest.status in ("Paused", "Mastered"):
                days_left = (exam_date - date.today()).days
                # H6 fix: count actual study sessions, not all rows
                actual_revisions = [r for r in history if r.session_type in ("Study", "Revision", "Intensive")]
                interval = get_intensive_interval(days_left, len(actual_revisions))
                next_rev = date.today() + timedelta(days=interval)

                record = NoteRecord(
                    note_name=note_name,
                    date_studied=date.today(),
                    session_type="Registered",
                    confidence_level="—",
                    status="Intensive",
                    next_revision_date=next_rev,
                    revision_count=len(actual_revisions),
                )
                write_session_row(sheet_id, record)
        else:
            # Brand new note — register with aggressive first revision
            days_left = (exam_date - date.today()).days
            interval = get_intensive_interval(days_left, 0)
            next_rev = date.today() + timedelta(days=interval)

            record = NoteRecord(
                note_name=note_name,
                date_studied=date.today(),
                session_type="Registered",
                confidence_level="—",
                status="Intensive",
                next_revision_date=next_rev,
            )
            write_session_row(sheet_id, record)

    _invalidate_cache()

    # Save to JSON
    new_folder = {
        "folder_name": folder_name,
        "folder_path": folder_path,
        "exam_date": exam_date_str,
        "registered_on": date.today().isoformat(),
        "notes": note_names,
    }
    folders.append(new_folder)
    save_intensive_folders(folders)

    logger.info(
        "Registered intensive folder '%s' with %d notes, exam %s.",
        folder_name, len(note_names), exam_date_str,
    )
    return {
        "folder_name": folder_name,
        "notes_registered": len(note_names),
        "exam_date": exam_date_str,
    }


def is_note_in_intensive_folder(vault_path: str, note_name: str) -> dict | None:
    """
    Check if a note file lives inside any registered intensive folder.
    Returns {"is_intensive": True, "folder_name": ..., "exam_date": ...} or None.
    """
    folders = load_intensive_folders()
    if not folders:
        return None

    vault = Path(vault_path)

    # Find all matching note files in the vault (don't stop at first match)
    for md_file in vault.rglob("*.md"):
        if md_file.stem.lower() == note_name.lower():
            resolved_note = md_file.resolve()
            # Check if it's inside any intensive folder
            for f in folders:
                try:
                    resolved_folder = Path(f["folder_path"]).resolve()
                    if resolved_note.is_relative_to(resolved_folder):
                        return {
                            "is_intensive": True,
                            "folder_name": f["folder_name"],
                            "exam_date": f["exam_date"],
                        }
                except (ValueError, OSError):
                    continue
            # This file matched the name but isn't in any intensive folder;
            # keep looking for other files with the same stem (M19 fix)
            continue

    return None


def add_note_to_folder(folder_name: str, note_name: str):
    """Add a note to an existing intensive folder's notes list."""
    folders = load_intensive_folders()
    for f in folders:
        if f["folder_name"].lower() == folder_name.lower():
            existing_lower = [n.lower() for n in f.get("notes", [])]  # L5 fix: case-insensitive
            if note_name.lower() not in existing_lower:
                f.setdefault("notes", []).append(note_name)
                save_intensive_folders(folders)
                logger.info("Added '%s' to intensive folder '%s'.", note_name, folder_name)
            return
    logger.warning("Folder '%s' not found when adding note '%s'.", folder_name, note_name)


def shift_exam_date(
    folder_query: str,
    new_date_str: str,
    sheet_id: str,
) -> dict:
    """
    Update the exam date for an intensive folder and recalculate schedules.
    Returns {"message": "..."} or {"error": "..."}.
    """
    try:
        new_date = date.fromisoformat(new_date_str)
    except (ValueError, TypeError):
        return {"error": f"Invalid date: '{new_date_str}'. Please use YYYY-MM-DD."}

    if new_date <= date.today():
        return {"error": f"New exam date {new_date_str} is today or in the past."}

    folders = load_intensive_folders()
    target = None
    for f in folders:
        score = fuzz.token_sort_ratio(folder_query.lower(), f["folder_name"].lower())
        if score >= 60:
            target = f
            break

    if target is None:
        return {"error": f"No intensive folder matching '{folder_query}'."}

    old_date = target["exam_date"]
    target["exam_date"] = new_date_str
    save_intensive_folders(folders)

    # Recalculate schedules for all notes in this folder
    recalculated = 0
    for note_name in target.get("notes", []):
        history = get_note_history(sheet_id, note_name)
        if history:
            latest = history[-1]
            if latest.status == "Intensive":
                days_left = (new_date - date.today()).days
                # H6 fix: count actual study sessions, not all rows
                actual_revisions = [r for r in history if r.session_type in ("Study", "Revision", "Intensive")]
                interval = get_intensive_interval(days_left, len(actual_revisions))
                next_rev = date.today() + timedelta(days=interval)

                record = NoteRecord(
                    note_name=note_name,
                    date_studied=date.today(),
                    session_type="Reschedule",
                    confidence_level=latest.confidence_level,
                    weak_areas=latest.weak_areas,
                    theoretical_score=latest.theoretical_score,
                    mcq_score=latest.mcq_score,
                    next_revision_date=next_rev,
                    revision_count=latest.revision_count,
                    status="Intensive",
                )
                write_session_row(sheet_id, record)
                recalculated += 1

    _invalidate_cache()

    logger.info(
        "Shifted '%s' exam date from %s to %s. Recalculated %d notes.",
        target["folder_name"], old_date, new_date_str, recalculated,
    )
    return {
        "message": (
            f"Exam date for '{target['folder_name']}' shifted from {old_date} to {new_date_str}. "
            f"Recalculated schedules for {recalculated} note(s)."
        )
    }


def cleanup_intensive_folder(
    folder_query: str,
    sheet_id: str,
) -> dict:
    """
    Remove an intensive folder: set all its notes to Mastered and remove from JSON.
    Returns {"message": "..."} or {"error": "..."}.
    """
    folders = load_intensive_folders()
    target_idx = None
    for i, f in enumerate(folders):
        score = fuzz.token_sort_ratio(folder_query.lower(), f["folder_name"].lower())
        if score >= 60:
            target_idx = i
            break

    if target_idx is None:
        return {"error": f"No intensive folder matching '{folder_query}'."}

    target = folders[target_idx]
    folder_name = target["folder_name"]

    # Set all notes to Mastered
    cleaned = 0
    for note_name in target.get("notes", []):
        success = update_note_status(sheet_id, note_name, "Mastered")
        if success:
            cleaned += 1

    _invalidate_cache()

    # Remove from JSON
    folders.pop(target_idx)
    save_intensive_folders(folders)

    logger.info(
        "Cleaned up intensive folder '%s'. %d notes set to Mastered.",
        folder_name, cleaned,
    )
    return {
        "message": (
            f"Removed intensive folder '{folder_name}'. "
            f"{cleaned} note(s) have been marked as Mastered."
        )
    }


def list_intensive_folders() -> list[dict]:
    """Return all registered intensive folders with computed days remaining."""
    folders = load_intensive_folders()
    result = []
    today = date.today()
    for f in folders:
        try:
            exam = date.fromisoformat(f["exam_date"])
            days_left = (exam - today).days
        except (ValueError, TypeError):
            days_left = -1

        result.append({
            "folder_name": f["folder_name"],
            "exam_date": f["exam_date"],
            "days_remaining": days_left,
            "notes": f.get("notes", []),
            "note_count": len(f.get("notes", [])),
        })
    return result


def rescan_intensive_folder(
    folder_query: str,
    sheet_id: str,
) -> dict:
    """
    Re-scan a registered intensive folder for new .md files that weren't
    previously registered. Registers any new notes with Intensive status
    and aggressive scheduling.

    Returns: {"folder_name": ..., "new_notes": [...], "total_notes": N}
             or {"error": "..."} on failure.
    """
    folders = load_intensive_folders()
    target = None
    target_idx = None
    for i, f in enumerate(folders):
        score = fuzz.token_sort_ratio(folder_query.lower(), f["folder_name"].lower())
        if score >= 60:
            target = f
            target_idx = i
            break

    if target is None:
        return {"error": f"No intensive folder matching '{folder_query}'. Use /intensive to register one first."}

    folder_path = Path(target["folder_path"])
    if not folder_path.exists():
        return {"error": f"Folder path '{folder_path}' no longer exists on disk."}

    # Validate exam date
    try:
        exam_date = date.fromisoformat(target["exam_date"])
    except (ValueError, TypeError):
        return {"error": f"Invalid exam date in folder config: '{target.get('exam_date')}'."}

    if exam_date <= date.today():
        return {"error": f"Exam date {target['exam_date']} has passed. Consider removing this intensive folder."}

    # Scan current .md files
    current_md_files = list(folder_path.rglob("*.md"))
    current_note_names = {f.stem for f in current_md_files}
    previously_registered = {n.lower() for n in target.get("notes", [])}

    # Find truly new notes (case-insensitive comparison)
    new_notes = []
    for md_file in current_md_files:
        note_name = md_file.stem
        if note_name.lower() not in previously_registered:
            # Check if already tracked in sheet
            history = get_note_history(sheet_id, note_name)
            if history:
                latest = history[-1]
                if latest.status in ("Active", "Paused", "Mastered"):
                    # Upgrade to Intensive
                    update_note_status(sheet_id, note_name, "Intensive")
                    logger.info("Upgraded '%s' to Intensive during rescan.", note_name)
                # else: already Intensive, skip
            else:
                # Brand new note — register
                days_left = (exam_date - date.today()).days
                interval = get_intensive_interval(days_left, 0)
                next_rev = date.today() + timedelta(days=interval)

                record = NoteRecord(
                    note_name=note_name,
                    date_studied=date.today(),
                    session_type="Registered",
                    confidence_level="—",
                    status="Intensive",
                    next_revision_date=next_rev,
                )
                write_session_row(sheet_id, record)

            new_notes.append(note_name)
            target.setdefault("notes", []).append(note_name)

    if new_notes:
        save_intensive_folders(folders)
        _invalidate_cache()
        logger.info(
            "Rescan of '%s': found %d new note(s): %s",
            target["folder_name"], len(new_notes), ", ".join(new_notes),
        )

    return {
        "folder_name": target["folder_name"],
        "new_notes": new_notes,
        "new_count": len(new_notes),
        "total_notes": len(target.get("notes", [])),
        "exam_date": target["exam_date"],
    }


def get_expired_intensive_folders() -> list[dict]:
    """Return folders whose exam date has passed."""
    folders = load_intensive_folders()
    today = date.today()
    expired = []
    for f in folders:
        try:
            exam = date.fromisoformat(f["exam_date"])
            if exam < today:
                expired.append(f)
        except (ValueError, TypeError):
            pass
    return expired
