"""
Evening check-in job: fires at 10 PM, fetches due notes, sends availability question.
Also handles the follow-up and default scheduling logic.

Checkin awareness: the checkin only intercepts messages that look like
availability/scheduling responses. Other messages pass through to the NL router.
"""

import json
import logging
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path

from telegram import Bot
from telegram.ext import ContextTypes

from bot import messages
from bot.messages import escape_md
from core.messenger import send_proactive_message
from config import load_env_settings, load_intensive_folders
from sheets.reader import get_due_notes, get_overdue_notes, get_note_history
from core.retention import estimate_retention, retention_urgency_label
from checkin.time_planner import plan_daily_schedule
from jobs.reminder_dispatcher import schedule_reminders, schedule_default_reminders

logger = logging.getLogger(__name__)

# Bug #12 fix: persist check-in state to disk so it survives restarts
_CHECKIN_STATE_PATH = Path(__file__).resolve().parent.parent / "data" / "checkin_state.json"

# Module-level state for the check-in flow
_checkin_state = {
    "awaiting_response": False,
    "due_notes": [],
    "target_date": None,  # M4 fix: store the target date for scheduling
}


def _save_checkin_state():
    """Persist check-in state to disk."""
    try:
        _CHECKIN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=_CHECKIN_STATE_PATH.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                # Convert target_date to string for JSON serialization
                state_copy = dict(_checkin_state)
                if state_copy.get("target_date") and hasattr(state_copy["target_date"], "isoformat"):
                    state_copy["target_date"] = state_copy["target_date"].isoformat()
                json.dump(state_copy, f, indent=2)
            os.replace(tmp_path, _CHECKIN_STATE_PATH)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.warning("Failed to save checkin state: %s", e)


def _load_checkin_state():
    """Load check-in state from disk on startup."""
    global _checkin_state
    try:
        if _CHECKIN_STATE_PATH.exists():
            data = json.loads(_CHECKIN_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _checkin_state["awaiting_response"] = data.get("awaiting_response", False)
                _checkin_state["due_notes"] = data.get("due_notes", [])
                target = data.get("target_date")
                if target and isinstance(target, str):
                    try:
                        _checkin_state["target_date"] = date.fromisoformat(target)
                    except ValueError:
                        _checkin_state["target_date"] = None
                else:
                    _checkin_state["target_date"] = None
                logger.info("Loaded checkin state: awaiting=%s", _checkin_state["awaiting_response"])
    except Exception as e:
        logger.warning("Could not load checkin state: %s", e)


# Load on module import
_load_checkin_state()


def get_checkin_state() -> dict:
    return _checkin_state


def reset_checkin_state():
    """Force-reset the check-in state (safety valve)."""
    _checkin_state["awaiting_response"] = False
    _checkin_state["due_notes"] = []
    _checkin_state["target_date"] = None
    _save_checkin_state()


def _looks_like_availability(text: str) -> bool:
    """
    Heuristic: does this message look like an availability/scheduling response?
    Returns True for things like "I'm free after 5", "busy from 1 to 3",
    "schedule them at 9 and 12", "default times please", etc.
    Returns False for unrelated messages like "hey", "what's due?", "quiz me".
    """
    lower = text.lower().strip()

    # Short affirmatives in check-in context → likely confirming default schedule
    if lower in ("ok", "okay", "sure", "yes", "default", "defaults", "go ahead",
                 "default times", "use defaults", "default times please"):
        return True

    # Time-related patterns — require scheduling context to avoid false matches (M21 fix)
    time_patterns = [
        r'\b\d{1,2}(:\d{2})?\s*(am|pm)\b',       # "3pm", "9:30 am"
        r'\b(free|available|busy|occupied)\b',      # availability keywords
        r'\b(from|after|before|between|until)\b.*\d', # "after 5", "from 1 to 3"
        r'\b(schedule|slot)\s+(them|it|those|revisions?|notes?)\b',  # scheduling with object
        r'\b(skip|avoid|no reminders?)\b',          # avoidance
    ]
    for pattern in time_patterns:
        if re.search(pattern, lower):
            return True

    return False


_last_checkin_date = None  # Track last fire date to prevent re-fire on restart


async def evening_checkin_job(context: ContextTypes.DEFAULT_TYPE):
    """
    APScheduler job: runs at CHECKIN_TIME every day.
    Sends Master the list of notes due tomorrow and asks for availability.
    """
    global _last_checkin_date
    today = date.today().isoformat()
    if _last_checkin_date == today:
        logger.info("Evening check-in already fired today, skipping.")
        return
    _last_checkin_date = today

    # Don't disturb user while asleep
    from core.proactive_scheduler import is_user_awake
    if not is_user_awake():
        logger.info("Evening check-in skipped — user is asleep.")
        return

    settings = load_env_settings()
    chat_id = settings.your_telegram_chat_id
    bot: Bot = context.bot

    tomorrow = date.today() + timedelta(days=1)

    try:
        due = get_due_notes(settings.google_sheet_id, tomorrow)
        overdue = get_overdue_notes(settings.google_sheet_id)

        # Combine: overdue notes are also due
        all_due_names = []
        all_due_records = []
        seen = set()

        # Load intensive folders for urgency markers
        intensive_folders = load_intensive_folders()

        for r in overdue + due:
            if r.note_name not in seen:
                seen.add(r.note_name)

                # Add urgency marker for intensive notes
                safe_name = escape_md(r.note_name)
                label = safe_name
                if r.status == "Intensive":
                    for f in intensive_folders:
                        if r.note_name in f.get("notes", []):
                            try:
                                days = (date.fromisoformat(f["exam_date"]) - tomorrow).days
                                label = f"{safe_name} ⚡ (exam in {days}d)"
                            except (ValueError, TypeError):
                                label = f"{safe_name} ⚡"
                            break
                else:
                    # Add retention-based urgency for non-intensive notes
                    try:
                        note_history = get_note_history(settings.google_sheet_id, r.note_name)
                        ret = estimate_retention(note_history)
                        urgency = retention_urgency_label(ret["retention_pct"])
                        if urgency:
                            label = f"{safe_name} [{urgency} ~{ret['retention_pct']:.0f}%]"
                    except Exception as e:
                        logger.warning("Retention calc failed for '%s': %s", r.note_name, e)

                all_due_names.append(label)
                all_due_records.append(r)

        _checkin_state["due_notes"] = [
            {
                "name": r.note_name,
                "confidence": r.confidence_level,
                "weak_areas": r.weak_areas,
            }
            for r in all_due_records
        ]
        # Only await response if there are actually notes due
        _checkin_state["awaiting_response"] = len(all_due_records) > 0
        _checkin_state["target_date"] = tomorrow  # M4 fix: remember the target date
        _save_checkin_state()  # Bug #12: persist

        text = messages.evening_checkin(all_due_names)
        sent = await send_proactive_message(bot, chat_id, text)

        if not sent:
            logger.info("Evening check-in suppressed by quiet hours.")
            _checkin_state["awaiting_response"] = False
            _save_checkin_state()
            return

        # Create preliminary plan for tomorrow so it's ready when user wakes up
        try:
            from core.proactive_scheduler import create_daily_plan
            create_daily_plan(settings.google_sheet_id, target_date=tomorrow)
            logger.info("Preliminary plan for tomorrow created during evening check-in.")
        except Exception as e:
            logger.warning("Failed to create preliminary plan: %s", e)

        logger.info(
            "Evening check-in sent. %d notes due tomorrow.", len(all_due_names),
        )

    except Exception as e:
        logger.error("Evening check-in failed: %s", e)
        _checkin_state["awaiting_response"] = False  # Don't get stuck
        _save_checkin_state()  # Bug #12: persist
        await send_proactive_message(
            bot, chat_id,
            messages.generic_error(f"Evening check-in error: {e}"),
        )


async def evening_followup_job(context: ContextTypes.DEFAULT_TYPE):
    """
    Fires 1 hour after check-in if no response received.
    Sends a gentle follow-up.
    """
    if not _checkin_state["awaiting_response"]:
        return

    # Don't disturb user while asleep
    from core.proactive_scheduler import is_user_awake
    if not is_user_awake():
        logger.info("Evening follow-up skipped — user is asleep.")
        _checkin_state["awaiting_response"] = False
        _save_checkin_state()  # Bug #12: persist
        return

    settings = load_env_settings()
    chat_id = settings.your_telegram_chat_id

    sent = await send_proactive_message(
        context.bot, chat_id, messages.evening_followup(),
    )
    if sent:
        logger.info("Evening follow-up sent.")
    else:
        logger.info("Evening follow-up suppressed by quiet hours.")


async def evening_default_job(context: ContextTypes.DEFAULT_TYPE):
    """
    Fires 2 hours after check-in if still no response.
    Schedules reminders at default times and informs Master next morning.
    """
    if not _checkin_state["awaiting_response"]:
        return

    # Don't disturb user while asleep
    from core.proactive_scheduler import is_user_awake
    from core.messenger import is_quiet_hours as _is_quiet
    if not is_user_awake() or _is_quiet():
        logger.info("Evening default job skipped — user asleep or quiet hours.")
        _checkin_state["awaiting_response"] = False
        _save_checkin_state()  # Bug #12: persist
        return

    settings = load_env_settings()
    due_notes = _checkin_state["due_notes"]

    if not due_notes:
        _checkin_state["awaiting_response"] = False
        _save_checkin_state()  # Bug #12: persist
        return

    # H4 fix: pass stored target_date so reminders go to the correct day
    target_date = _checkin_state.get("target_date")
    slots = schedule_default_reminders(due_notes, context, target_date=target_date)

    _checkin_state["awaiting_response"] = False
    _save_checkin_state()  # Bug #12: persist

    # Send confirmation at 8 AM next morning
    from datetime import datetime
    now = datetime.now()
    tomorrow_8am = datetime(now.year, now.month, now.day, 8, 0) + timedelta(days=1)
    delay = tomorrow_8am - now
    if delay.total_seconds() <= 0:
        delay = timedelta(hours=1)  # safety fallback

    slot_dicts = [{"note_name": s.note_name, "reminder_time": s.reminder_time} for s in slots]
    context.job_queue.run_once(
        _send_default_confirmation,
        when=delay,
        data=slot_dicts,
        name="default_schedule_confirm",
    )

    logger.info("Default schedule applied for %d notes.", len(slots))


async def _send_default_confirmation(context: ContextTypes.DEFAULT_TYPE):
    """Send the default schedule confirmation message."""
    settings = load_env_settings()
    slots = context.job.data
    await send_proactive_message(
        context.bot,
        settings.your_telegram_chat_id,
        messages.evening_default_scheduled(slots),
    )


async def handle_checkin_response(
    update, context: ContextTypes.DEFAULT_TYPE, text: str,
):
    """
    Process Master's availability response during check-in flow.
    Called from the message handler when check-in is awaiting response.
    """
    settings = load_env_settings()
    due_notes = _checkin_state["due_notes"]

    if not due_notes:
        _checkin_state["awaiting_response"] = False
        _save_checkin_state()  # Bug #12: persist
        return

    try:
        plan = plan_daily_schedule(due_notes, text)
        # M4 fix: pass stored target_date so reminders go to the correct day
        target_date = _checkin_state.get("target_date")
        schedule_reminders(plan, context, target_date=target_date)

        slot_dicts = [
            {"note_name": s.note_name, "reminder_time": s.reminder_time}
            for s in plan.slots
        ]

        await update.message.reply_text(
            messages.evening_schedule_confirmed(slot_dicts),
            parse_mode="Markdown",
        )

        _checkin_state["awaiting_response"] = False
        _checkin_state["due_notes"] = []  # M14 fix: clear stale data
        _save_checkin_state()  # Bug #12: persist
        logger.info("Check-in response processed. %d reminders scheduled.", len(plan.slots))

    except Exception as e:
        logger.error("Failed to process check-in response: %s", e)
        _checkin_state["awaiting_response"] = False  # ALWAYS reset on error
        _checkin_state["due_notes"] = []  # M14 fix: clear stale data
        _save_checkin_state()  # Bug #12: persist
        await update.message.reply_text(
            messages.generic_error(f"Schedule planning error: {e}"),
            parse_mode="Markdown",
        )
