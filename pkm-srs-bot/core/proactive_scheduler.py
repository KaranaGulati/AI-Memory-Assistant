"""
Proactive scheduling brain: manages sleep/wake state, daily plans,
smart note recommendations, weekly views, and cross-day rescheduling.

Persistent state stored in data/scheduler_state.json.
"""

import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from config import SCHEDULER_STATE_PATH, load_env_settings, load_intensive_folders
from sheets.reader import (
    get_due_notes,
    get_overdue_notes,
    get_note_history,
    get_active_notes,
    _get_latest_by_note,
)
from core.retention import estimate_retention

logger = logging.getLogger(__name__)

# Grace period (minutes) after a slot time before marking it as missed
_MISSED_GRACE_MINUTES = 60


# ── State persistence ──

def load_scheduler_state() -> dict:
    """Load the scheduler state from disk. Returns defaults on corruption."""
    try:
        if SCHEDULER_STATE_PATH.exists():
            data = json.loads(SCHEDULER_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (json.JSONDecodeError, Exception) as e:
        logger.warning("Failed to load scheduler state: %s — using defaults", e)
    return _default_state()


def save_scheduler_state(state: dict):
    """Write the scheduler state to disk atomically."""
    try:
        SCHEDULER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            dir=SCHEDULER_STATE_PATH.parent, suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp_path, SCHEDULER_STATE_PATH)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.warning("Failed to save scheduler state: %s", e)


def _default_state() -> dict:
    return {
        "is_awake": True,
        "sleep_at": None,
        "wake_at": datetime.now().isoformat(),
        "scheduled_wake": None,
        "daily_plan": None,
    }


# ── Sleep/Wake ──

def mark_asleep(scheduled_wake_iso: str = "") -> dict:
    """Mark user as sleeping. Optionally set auto-wake time.

    scheduled_wake_iso can be:
      - "07:00" or "7am" (time today/tomorrow)
      - "2026-03-05T07:00:00" (full ISO)
      - "" (no scheduled wake)
    """
    state = load_scheduler_state()
    state["is_awake"] = False
    state["sleep_at"] = datetime.now().isoformat()

    if scheduled_wake_iso:
        wake_dt = _parse_wake_time(scheduled_wake_iso)
        state["scheduled_wake"] = wake_dt.isoformat() if wake_dt else None
    else:
        state["scheduled_wake"] = None

    save_scheduler_state(state)
    logger.info(
        "User marked as sleeping. Scheduled wake: %s",
        state["scheduled_wake"] or "none",
    )
    return state


def mark_awake() -> dict:
    """Mark user as awake. Clear scheduled wake."""
    state = load_scheduler_state()
    state["is_awake"] = True
    state["wake_at"] = datetime.now().isoformat()
    state["scheduled_wake"] = None
    save_scheduler_state(state)
    logger.info("User marked as awake.")
    return state


def is_user_awake() -> bool:
    """Check if the user is currently awake."""
    state = load_scheduler_state()
    return state.get("is_awake", True)


def _parse_wake_time(time_str: str) -> Optional[datetime]:
    """Parse a wake time string into a datetime.

    Handles: "7am", "07:00", "7:30 PM", "0700", full ISO.
    If the parsed time is in the past, push to tomorrow.
    """
    s = time_str.strip()

    # Try full ISO first
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        pass

    # Try HH:MM
    m = re.match(r'^(\d{1,2}):(\d{2})$', s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        return _time_to_datetime(h, mi)

    # Try 12-hour: "7am", "7:30 PM"
    m = re.match(r'^(\d{1,2})(?::(\d{2}))?\s*(am|pm|AM|PM)$', s)
    if m:
        h = int(m.group(1))
        mi = int(m.group(2)) if m.group(2) else 0
        is_pm = m.group(3).upper() == "PM"
        if h == 12:
            h = 0 if not is_pm else 12
        elif is_pm:
            h += 12
        return _time_to_datetime(h, mi)

    # Try HHMM compact
    m = re.match(r'^(\d{4})$', s)
    if m:
        h, mi = int(s[:2]), int(s[2:])
        return _time_to_datetime(h, mi)

    logger.warning("Could not parse wake time: '%s'", s)
    return None


def _time_to_datetime(h: int, m: int) -> datetime:
    """Convert hour+minute to a datetime. If in the past, use tomorrow."""
    now = datetime.now()
    dt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if dt <= now:
        dt += timedelta(days=1)
    return dt


# ── Daily Plan ──

def create_daily_plan(
    sheet_id: str,
    target_date: date = None,
    availability_text: str = None,
) -> dict:
    """Create a daily plan for the given date.

    If availability_text is provided, uses the time_planner LLM to assign
    specific time slots. Otherwise, creates an unscheduled plan (just a list
    of notes due — times will be assigned when user provides availability).

    Returns the plan dict and saves it to state.
    """
    if target_date is None:
        target_date = date.today()

    settings = load_env_settings()
    due = get_due_notes(sheet_id, target_date)
    overdue = get_overdue_notes(sheet_id, target_date)

    # Combine and deduplicate
    seen = set()
    all_notes = []
    for r in overdue + due:
        if r.note_name not in seen:
            seen.add(r.note_name)
            all_notes.append({
                "name": r.note_name,
                "confidence": r.confidence_level,
                "weak_areas": r.weak_areas,
                "status": r.status,
                "is_overdue": r.next_revision_date is not None and r.next_revision_date < target_date,
            })

    slots = []
    if availability_text and all_notes:
        # Use LLM to assign times
        try:
            from checkin.time_planner import plan_daily_schedule
            due_for_planner = [
                {"name": n["name"], "confidence": n["confidence"], "weak_areas": n["weak_areas"]}
                for n in all_notes
            ]
            plan = plan_daily_schedule(due_for_planner, availability_text)
            slots = [
                {"note_name": s.note_name, "time": s.reminder_time, "status": "pending"}
                for s in plan.slots
            ]
        except Exception as e:
            logger.error("LLM time planning failed: %s — using unscheduled plan", e)
            slots = [
                {"note_name": n["name"], "time": "", "status": "pending"}
                for n in all_notes
            ]
    else:
        # No availability — unscheduled (times empty)
        slots = [
            {"note_name": n["name"], "time": "", "status": "pending"}
            for n in all_notes
        ]

    plan = {
        "date": target_date.isoformat(),
        "acknowledged": False,
        "last_nag_at": None,
        "slots": slots,
    }

    state = load_scheduler_state()
    state["daily_plan"] = plan
    save_scheduler_state(state)

    logger.info(
        "Daily plan created for %s: %d notes, %s",
        target_date, len(slots),
        "with times" if availability_text else "unscheduled",
    )
    return plan


def rebuild_plan_with_availability(sheet_id: str, availability_text: str) -> dict:
    """Rebuild today's plan with new availability info.

    Preserves completed slots. Resets acknowledged=False.
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")

    # Remember completed notes so we don't re-schedule them
    completed = set()
    if plan and plan.get("date") == date.today().isoformat():
        for slot in plan.get("slots", []):
            if slot.get("status") == "completed":
                completed.add(slot["note_name"])

    # Create fresh plan
    new_plan = create_daily_plan(sheet_id, availability_text=availability_text)

    # Restore completed status
    for slot in new_plan["slots"]:
        if slot["note_name"] in completed:
            slot["status"] = "completed"

    new_plan["acknowledged"] = False
    new_plan["last_nag_at"] = None

    state = load_scheduler_state()
    state["daily_plan"] = new_plan
    save_scheduler_state(state)

    return new_plan


def acknowledge_plan():
    """Mark the current daily plan as acknowledged (stops nagging)."""
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if plan:
        plan["acknowledged"] = True
        save_scheduler_state(state)
        logger.info("Daily plan acknowledged.")


def complete_slot(note_name: str):
    """Mark a slot as completed when user finishes a revision."""
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan or plan.get("date") != date.today().isoformat():
        return

    # Bug #10 fix: mark ALL matching pending slots (not just the first)
    found = False
    for slot in plan.get("slots", []):
        if slot["note_name"].lower() == note_name.lower() and slot["status"] == "pending":
            slot["status"] = "completed"
            found = True

    if found:
        save_scheduler_state(state)
        logger.info("Slot completed: %s", note_name)
    else:
        logger.debug("No pending slot found for '%s' to complete.", note_name)


def mark_slot_missed(note_name: str):
    """Mark a slot as missed."""
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan:
        return

    for slot in plan.get("slots", []):
        if slot["note_name"].lower() == note_name.lower() and slot["status"] == "pending":
            slot["status"] = "missed"
            save_scheduler_state(state)
            logger.info("Slot marked missed: %s", note_name)
            return


def update_slot_time(note_name: str, new_time: str) -> bool:
    """Update the time for a specific note's slot in today's daily plan.

    Finds the first pending slot matching note_name (case-insensitive)
    and changes its time to new_time.

    Returns True if a slot was found and updated, False otherwise.
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan or plan.get("date") != date.today().isoformat():
        return False

    for slot in plan.get("slots", []):
        if slot["note_name"].lower() == note_name.lower() and slot["status"] == "pending":
            old_time = slot.get("time", "")
            slot["time"] = new_time
            save_scheduler_state(state)
            logger.info("Slot time updated: %s — %s → %s", note_name, old_time, new_time)
            return True

    return False


def sync_plan_from_schedule(new_slots: list[dict]):
    """Replace today's daily plan slots with new ones from a full LLM replan.

    Preserves completed/missed/moved slot statuses so they aren't lost.
    new_slots: [{"note_name": "...", "time": "...", "status": "pending"}, ...]
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan or plan.get("date") != date.today().isoformat():
        return

    # Build map of existing non-pending statuses
    kept_status = {}  # note_name_lower → {"note_name", "time", "status"}
    for slot in plan.get("slots", []):
        if slot["status"] in ("completed", "missed", "moved"):
            kept_status[slot["note_name"].lower()] = slot

    # Merge: use new slots for pending notes, keep completed/missed as-is
    merged = []
    seen_lower = set()

    # First, carry forward completed/missed/moved
    for name_lower, slot in kept_status.items():
        merged.append(slot)
        seen_lower.add(name_lower)

    # Then add new scheduled slots (skip if already in kept set)
    for s in new_slots:
        if s["note_name"].lower() not in seen_lower:
            merged.append(s)
            seen_lower.add(s["note_name"].lower())

    plan["slots"] = merged
    save_scheduler_state(state)
    logger.info("Daily plan synced with new schedule: %d slots", len(merged))


def get_daily_plan() -> Optional[dict]:
    """Get the current daily plan (may be None or stale)."""
    state = load_scheduler_state()
    return state.get("daily_plan")


def get_plan_summary() -> dict:
    """Get a summary of today's plan for sleep/status reports.

    Returns {"total": int, "completed": int, "pending": int, "missed": int,
             "completed_names": [...], "missed_names": [...]}
    """
    plan = get_daily_plan()
    if not plan or plan.get("date") != date.today().isoformat():
        return {"total": 0, "completed": 0, "pending": 0, "missed": 0,
                "completed_names": [], "missed_names": []}

    slots = plan.get("slots", [])
    completed = [s for s in slots if s["status"] == "completed"]
    missed = [s for s in slots if s["status"] == "missed"]
    pending = [s for s in slots if s["status"] == "pending"]

    return {
        "total": len(slots),
        "completed": len(completed),
        "pending": len(pending),
        "missed": len(missed),
        "completed_names": [s["note_name"] for s in completed],
        "missed_names": [s["note_name"] for s in missed],
        "pending_names": [s["note_name"] for s in pending],
    }


# ── Missed note detection and auto-reschedule ──

def check_and_mark_missed_slots(include_unscheduled: bool = False) -> list[str]:
    """Check for slots whose time + grace period has passed.

    Args:
        include_unscheduled: If True, also mark pending slots without a time
            as missed (used during go_to_sleep to catch all remaining slots).

    Returns list of note names that were just marked as missed.
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan or plan.get("date") != date.today().isoformat():
        return []

    now = datetime.now()
    missed_names = []

    for slot in plan.get("slots", []):
        if slot["status"] != "pending":
            continue
        # Bug #19 fix: handle unscheduled slots
        if not slot.get("time"):
            if include_unscheduled:
                slot["status"] = "missed"
                missed_names.append(slot["note_name"])
                logger.info("Unscheduled slot marked missed at sleep: %s", slot["note_name"])
            continue

        try:
            slot_time = datetime.strptime(
                f"{date.today().isoformat()} {slot['time']}", "%Y-%m-%d %H:%M"
            )
        except ValueError:
            continue

        elapsed = (now - slot_time).total_seconds() / 60
        if elapsed >= _MISSED_GRACE_MINUTES:
            slot["status"] = "missed"
            missed_names.append(slot["note_name"])
            logger.info(
                "Slot auto-missed: %s (was at %s, %d min ago)",
                slot["note_name"], slot["time"], int(elapsed),
            )

    if missed_names:
        save_scheduler_state(state)

    return missed_names


def auto_reschedule_missed(sheet_id: str, note_name: str) -> str:
    """Reschedule a missed note to the next available slot today, or tomorrow.

    Returns a description of what was done.
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    now = datetime.now()

    # Guard: if there's already a pending slot for this note, skip
    if plan:
        has_pending = any(
            s["note_name"].lower() == note_name.lower() and s["status"] == "pending"
            for s in plan.get("slots", [])
        )
        if has_pending:
            logger.info("Skipping auto-reschedule for %s — pending slot already exists.", note_name)
            return "already pending (duplicate skipped)"

    # Try to find a later time slot today (round up to next hour)
    next_hour = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

    scheduled_today = False
    if next_hour.hour < 23:
        # Reschedule to next hour today — add a new slot
        new_time = next_hour.strftime("%H:%M")
        if plan:
            # Check no conflict at that time
            existing_times = {s["time"] for s in plan.get("slots", []) if s["status"] == "pending"}
            while new_time in existing_times and next_hour.hour < 22:
                next_hour += timedelta(hours=1)
                new_time = next_hour.strftime("%H:%M")

            if next_hour.hour < 23:
                plan["slots"].append({
                    "note_name": note_name,
                    "time": new_time,
                    "status": "pending",
                })
                save_scheduler_state(state)
                scheduled_today = True

        if scheduled_today:
            return f"{new_time} today"

    if not scheduled_today:
        # Push to tomorrow — update sheet
        tomorrow = date.today() + timedelta(days=1)
        try:
            from sheets.writer import update_revision_date
            ok = update_revision_date(sheet_id, note_name, tomorrow)
            if not ok:
                # Bug #2 fix: don't lie when the sheet write fails
                logger.error("Sheet update failed for rescheduling %s to tomorrow", note_name)
                return f"failed to reschedule (sheet update error)"
        except Exception as e:
            logger.error("Failed to reschedule %s to tomorrow: %s", note_name, e)
            return f"failed to reschedule ({e})"
        return f"tomorrow ({tomorrow.isoformat()})"


# ── Smart note recommendation ──

def recommend_note(sheet_id: str) -> Optional[dict]:
    """Pick the best note to revise right now based on urgency.

    Ranking criteria (in priority order):
    1. Overdue days (more overdue = higher priority)
    2. Intensive exam proximity (closer exam = higher priority)
    3. Lower retention % (more at risk of forgetting)
    4. Lower confidence

    Returns {"note_name": str, "reasoning": str} or None if nothing due.
    """
    settings = load_env_settings()
    today = date.today()

    due = get_due_notes(sheet_id, today)
    overdue = get_overdue_notes(sheet_id, today)
    candidates = overdue + due

    if not candidates:
        return None

    # Deduplicate
    seen = set()
    unique = []
    for r in candidates:
        if r.note_name not in seen:
            seen.add(r.note_name)
            unique.append(r)

    # Skip notes already completed today
    plan = get_daily_plan()
    completed_today = set()
    if plan and plan.get("date") == today.isoformat():
        for slot in plan.get("slots", []):
            if slot.get("status") == "completed":
                completed_today.add(slot["note_name"].lower())

    unique = [r for r in unique if r.note_name.lower() not in completed_today]
    if not unique:
        return None

    # Load intensive folders for exam proximity
    intensive_folders = load_intensive_folders()
    exam_map = {}
    for f in intensive_folders:
        try:
            exam_date = date.fromisoformat(f["exam_date"])
            for note in f.get("notes", []):
                exam_map[note] = exam_date
        except (ValueError, TypeError):
            pass

    # Score each candidate
    scored = []
    for r in unique:
        overdue_days = 0
        if r.next_revision_date and r.next_revision_date < today:
            overdue_days = (today - r.next_revision_date).days

        exam_urgency = 999
        if r.note_name in exam_map:
            exam_urgency = max(0, (exam_map[r.note_name] - today).days)

        try:
            history = get_note_history(sheet_id, r.note_name)
            retention_info = estimate_retention(history)
            retention_pct = retention_info["retention_pct"]
        except Exception:
            retention_pct = 50.0  # default

        conf_score = {"Low": 0, "Moderate": 1, "Good": 2, "High": 3, "—": 0}
        confidence_rank = conf_score.get(r.confidence_level, 1)

        # Higher priority = lower sort key
        # Negate overdue_days so more overdue sorts first
        sort_key = (
            -overdue_days,      # more overdue = higher priority
            exam_urgency,       # closer exam = higher priority
            retention_pct,      # lower retention = higher priority
            confidence_rank,    # lower confidence = higher priority
        )

        scored.append((sort_key, r, overdue_days, retention_pct, exam_urgency))

    scored.sort(key=lambda x: x[0])
    best = scored[0]
    _, record, overdue_days, retention_pct, exam_urgency = best

    # Build reasoning
    reasons = []
    if overdue_days > 0:
        reasons.append(f"overdue by {overdue_days} day{'s' if overdue_days != 1 else ''}")
    if exam_urgency < 14:
        reasons.append(f"exam in {exam_urgency} day{'s' if exam_urgency != 1 else ''}")
    if retention_pct < 60:
        reasons.append(f"retention dropped to ~{retention_pct:.0f}%")
    elif retention_pct < 80:
        reasons.append(f"retention at ~{retention_pct:.0f}%")
    if record.confidence_level in ("Low", "—"):
        reasons.append(f"confidence is {record.confidence_level}")

    if not reasons:
        reasons.append("it's due today")

    reasoning = ", ".join(reasons)

    return {
        "note_name": record.note_name,
        "reasoning": reasoning,
        "retention_pct": retention_pct,
        "overdue_days": overdue_days,
    }


# ── Weekly schedule ──

def get_weekly_schedule(sheet_id: str) -> list[dict]:
    """Get the schedule for the next 7 days.

    Returns a list of dicts:
    [{"date": "2026-03-05", "day": "Wednesday", "notes": ["Ch1", "Ch2"]}, ...]
    Includes days with no notes (empty list).
    Also includes overdue notes grouped under today.
    """
    today = date.today()
    settings = load_env_settings()

    # Get overdue notes (group under today)
    overdue = get_overdue_notes(sheet_id, today)
    overdue_names = [r.note_name for r in overdue]

    # Build week
    from sheets.reader import get_week_due_notes
    week_data = get_week_due_notes(sheet_id, today)

    result = []
    for i in range(7):
        d = today + timedelta(days=i)
        day_name = d.strftime("%A")
        notes = [r.note_name for r in week_data.get(d, [])]

        # Add overdue notes to today
        if i == 0 and overdue_names:
            existing = set(n.lower() for n in notes)
            for name in overdue_names:
                if name.lower() not in existing:
                    notes.insert(0, name)

        result.append({
            "date": d.isoformat(),
            "day": day_name,
            "notes": notes,
        })

    return result


# ── Cross-day bulk rescheduling ──

def bulk_reschedule_to_day(
    sheet_id: str,
    note_names: list[str],
    target_day_str: str,
) -> dict:
    """Move multiple notes to a different day by updating their
    next_revision_date in the Google Sheet.

    target_day_str can be: "Tuesday", "next Monday", "2026-03-10", "tomorrow"

    Returns {"success": [...], "failed": [...], "target_date": str}
    """
    target_date = _parse_target_day(target_day_str)
    if not target_date:
        return {"success": [], "failed": note_names, "target_date": "",
                "error": f"Could not parse '{target_day_str}' as a date."}

    from sheets.writer import update_revision_date
    from core.note_parser import search_vault

    settings = load_env_settings()
    success = []
    failed = []

    for name in note_names:
        # Fuzzy match to actual note name
        matches = search_vault(settings.obsidian_vault_path, name, settings.fuzzy_match_threshold)
        if matches:
            actual_name = matches[0]["name"]
        else:
            actual_name = name  # Try raw name

        try:
            ok = update_revision_date(sheet_id, actual_name, target_date)
            if ok:
                success.append(actual_name)
            else:
                failed.append(f"{actual_name} (update failed)")
        except Exception as e:
            failed.append(f"{actual_name} ({e})")

    # Also update daily plan if notes were moved away from today
    if success:
        state = load_scheduler_state()
        plan = state.get("daily_plan")
        if plan and plan.get("date") == date.today().isoformat():
            for slot in plan.get("slots", []):
                if slot["note_name"] in success and slot["status"] == "pending":
                    slot["status"] = "moved"
            save_scheduler_state(state)

    return {
        "success": success,
        "failed": failed,
        "target_date": target_date.isoformat(),
    }


def _parse_target_day(day_str: str) -> Optional[date]:
    """Parse a target day string into a date.

    Handles: "Tuesday", "next Monday", "tomorrow", "2026-03-10", "March 10"
    """
    s = day_str.strip().lower()
    today = date.today()

    # ISO date
    try:
        return date.fromisoformat(day_str.strip())
    except ValueError:
        pass

    # "tomorrow"
    if s == "tomorrow":
        return today + timedelta(days=1)

    # "today"
    if s == "today":
        return today

    # Day of week: "monday", "tuesday", "next tuesday"
    s_clean = s.replace("next ", "")
    day_names = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
    }
    if s_clean in day_names:
        target_weekday = day_names[s_clean]
        current_weekday = today.weekday()
        days_ahead = (target_weekday - current_weekday) % 7
        if "next" in s:
            # Bug #18 fix: "next tuesday" means the occurrence in the NEXT week
            # If today IS tuesday, days_ahead=0, we want 7 (not 0+7=7 then min(14)=14)
            if days_ahead == 0:
                days_ahead = 7  # Same day next week
            else:
                days_ahead += 7  # Different day next week
        elif days_ahead == 0:
            days_ahead = 7  # Bare "tuesday" on tuesday → next week
        return today + timedelta(days=days_ahead)

    # "March 10", "Mar 15"
    month_pattern = re.match(
        r'(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+(\d{1,2})',
        s, re.IGNORECASE,
    )
    if month_pattern:
        month_names = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
            "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        month_key = month_pattern.group(1).lower()[:3]
        month = month_names.get(month_key)
        day = int(month_pattern.group(2))
        if month:
            try:
                target = date(today.year, month, day)
                if target < today:
                    target = date(today.year + 1, month, day)
                return target
            except ValueError:
                pass

    return None


# ── Nag tracking ──

def should_nag() -> bool:
    """Check if we should nag the user about their daily plan.

    Returns True if:
    - There is a plan for today
    - It has pending slots
    - It's not acknowledged
    - It's been at least 3 hours since the last nag (or no nag yet)
    - Max 3 nags per day
    """
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if not plan or plan.get("date") != date.today().isoformat():
        return False

    if plan.get("acknowledged"):
        return False

    # Check if there are pending slots
    pending = [s for s in plan.get("slots", []) if s["status"] == "pending"]
    if not pending:
        return False

    # Cap at 3 nags per day
    nag_count = plan.get("nag_count", 0)
    if nag_count >= 3:
        return False

    last_nag = plan.get("last_nag_at")
    if not last_nag:
        return True

    try:
        last_nag_dt = datetime.fromisoformat(last_nag)
        elapsed = (datetime.now() - last_nag_dt).total_seconds()
        return elapsed >= 10800  # 3 hours
    except (ValueError, TypeError):
        return True


def record_nag():
    """Record that we just nagged the user."""
    state = load_scheduler_state()
    plan = state.get("daily_plan")
    if plan:
        plan["last_nag_at"] = datetime.now().isoformat()
        plan["nag_count"] = plan.get("nag_count", 0) + 1
        save_scheduler_state(state)


def get_next_pending_slot() -> Optional[dict]:
    """Get the next pending slot that hasn't passed yet."""
    plan = get_daily_plan()
    if not plan or plan.get("date") != date.today().isoformat():
        return None

    now = datetime.now()

    # Bug #11 fix: use proper time comparison (not string comparison which
    # breaks with non-padded hours like "9:00" vs "10:00")
    for slot in plan.get("slots", []):
        if slot["status"] != "pending" or not slot.get("time"):
            continue
        try:
            slot_dt = datetime.strptime(
                f"{date.today().isoformat()} {slot['time']}", "%Y-%m-%d %H:%M"
            )
            if slot_dt >= now:
                return slot
        except ValueError:
            continue

    return None
