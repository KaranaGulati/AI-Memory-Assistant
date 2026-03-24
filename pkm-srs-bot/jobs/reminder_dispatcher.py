"""
Creates and manages APScheduler jobs for daily revision reminders.
"""

import logging
import re
from datetime import datetime, timedelta, date

from telegram.ext import ContextTypes

from bot import messages
from config import load_env_settings
from sheets.reader import get_due_notes, get_overdue_notes
from core.nl_router import add_to_history
from models.schedule_plan import DailySchedulePlan, ScheduledSlot

logger = logging.getLogger(__name__)

# Default reminder times when Master doesn't respond
DEFAULT_TIMES = ["09:00", "12:00", "15:00", "18:00", "20:00"]

# Quiet hours: reminders between 00:00 and 06:00 are pushed to 06:00
QUIET_START = 0   # midnight
QUIET_END = 6     # 6 AM


def parse_time(time_str: str) -> tuple[int, int] | None:
    """
    Parse a time string into (hour, minute). Handles:
      - "09:00", "9:00"        (HH:MM)
      - "09:00:00"             (HH:MM:SS)
      - "9 AM", "3:30 PM"     (12-hour)
      - "0900"                 (HHMM compact)
    Returns None if unparsable.
    """
    s = time_str.strip()

    # HH:MM or HH:MM:SS
    m = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?$', s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return (h, mi)

    # 12-hour: "9 AM", "3:30 PM", "12:00PM"
    m = re.match(r'^(\d{1,2})(?::(\d{2}))?\s*(AM|PM|am|pm)$', s)
    if m:
        h = int(m.group(1))
        mi = int(m.group(2)) if m.group(2) else 0
        is_pm = m.group(3).upper() == "PM"
        if h == 12:
            h = 0 if not is_pm else 12
        elif is_pm:
            h += 12
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return (h, mi)

    # HHMM compact: "0900", "1430"
    m = re.match(r'^(\d{4})$', s)
    if m:
        h, mi = int(s[:2]), int(s[2:])
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return (h, mi)

    return None


# Bug #13 fix: track staggered quiet-hours offsets so multiple reminders
# pushed to 06:00 don't all fire at the exact same time
_quiet_hour_offset = 0


def _enforce_quiet_hours(h: int, m: int) -> tuple[int, int]:
    """Push times in quiet hours (00:00-06:00) to 06:00+, staggering by 10 min."""
    global _quiet_hour_offset
    if QUIET_START <= h < QUIET_END:
        new_h = 6
        new_m = _quiet_hour_offset * 10  # Stagger by 10-min increments
        if new_m >= 60:
            new_h += new_m // 60
            new_m = new_m % 60
        _quiet_hour_offset += 1
        logger.info("Quiet hours: pushed %02d:%02d → %02d:%02d", h, m, new_h, new_m)
        return (new_h, new_m)
    return (h, m)


def reset_quiet_hour_offset():
    """Reset the quiet-hours stagger counter (call at start of new scheduling batch)."""
    global _quiet_hour_offset
    _quiet_hour_offset = 0


def schedule_reminders(
    plan: DailySchedulePlan,
    context: ContextTypes.DEFAULT_TYPE,
    target_date: date | None = None,
):
    """
    Create APScheduler jobs for each reminder slot in the plan.

    Args:
        plan: The schedule plan with time slots.
        context: Telegram bot context with job queue.
        target_date: Which day to schedule for. Defaults to tomorrow.
                     Pass date.today() for same-day scheduling (e.g. wake_up).
    """
    if target_date is None:
        target_date = date.today() + timedelta(days=1)

    reset_quiet_hour_offset()  # Bug #13: reset stagger for new batch
    for slot in plan.slots:
        parsed = parse_time(slot.reminder_time)
        if parsed is None:
            logger.error(
                "Invalid reminder time '%s' for '%s' — skipping",
                slot.reminder_time, slot.note_name,
            )
            continue

        h, m = parsed
        h, m = _enforce_quiet_hours(h, m)

        run_at = datetime(target_date.year, target_date.month, target_date.day, h, m)
        delay = run_at - datetime.now()

        # Only schedule future reminders (guard against negative timedelta)
        if delay.total_seconds() <= 0:
            logger.warning(
                "Skipping past reminder time %s for '%s'",
                slot.reminder_time, slot.note_name,
            )
            continue

        context.job_queue.run_once(
            send_reminder,
            when=delay,
            data={"note_name": slot.note_name},
            name=f"reminder_{slot.note_name}_{slot.reminder_time}",
        )

        logger.info(
            "Reminder scheduled: %s at %s (on %s)",
            slot.note_name, f"{h:02d}:{m:02d}", target_date,
        )


def schedule_default_reminders(
    due_notes: list[dict],
    context: ContextTypes.DEFAULT_TYPE,
    target_date: date | None = None,
) -> list[ScheduledSlot]:
    """
    Schedule reminders at default times when Master hasn't responded.
    Returns the list of scheduled slots.
    """
    if target_date is None:
        target_date = date.today() + timedelta(days=1)
    slots = []

    reset_quiet_hour_offset()  # Bug #13: reset stagger for new batch
    for i, note in enumerate(due_notes):
        time_str = DEFAULT_TIMES[i % len(DEFAULT_TIMES)]
        h, m = map(int, time_str.split(":"))
        h, m = _enforce_quiet_hours(h, m)
        run_at = datetime(target_date.year, target_date.month, target_date.day, h, m)

        slot = ScheduledSlot(note_name=note["name"], reminder_time=f"{h:02d}:{m:02d}")
        slots.append(slot)

        delay = run_at - datetime.now()
        if delay.total_seconds() > 0:
            context.job_queue.run_once(
                send_reminder,
                when=delay,
                data={"note_name": note["name"]},
                name=f"reminder_{note['name']}_{h:02d}:{m:02d}",
            )

    logger.info("Default reminders scheduled for %d notes.", len(slots))
    return slots


async def send_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Send a smart revision reminder to Master with context about other pending notes."""
    settings = load_env_settings()
    note_name = context.job.data["note_name"]
    today = date.today()

    # Check for other pending revisions
    try:
        due = get_due_notes(settings.google_sheet_id, today)
        overdue = get_overdue_notes(settings.google_sheet_id, today)
        other_pending = [
            n.note_name for n in (overdue + due)
            if n.note_name.lower() != note_name.lower()
        ]
    except Exception:
        other_pending = []

    from bot.messages import escape_md
    safe_note = escape_md(note_name)
    msg = (
        f"Master, it is time for your revision of *{safe_note}*.\n\n"
        f"Would you like to start now? Just say yes or use `/revise {safe_note}`"  # M13 fix: escape + backticks
    )

    if other_pending:
        if len(other_pending) == 1:
            safe_other = escape_md(other_pending[0])
            msg += (
                f"\n\nI also notice *{safe_other}* is "
                f"pending for today. Shall I line it up after?"
            )
        else:
            names = ", ".join(f"*{escape_md(n)}*" for n in other_pending[:3])
            msg += (
                f"\n\n{len(other_pending)} other revision(s) also pending: "
                f"{names}."
            )

    msg += "\n\nOr tell me to reschedule if now is not a good time."

    try:
        await context.bot.send_message(
            chat_id=settings.your_telegram_chat_id,
            text=msg,
            parse_mode="Markdown",
        )
    except Exception as e:
        if "parse" in str(e).lower() or "can't" in str(e).lower():
            logger.warning("Reminder Markdown failed: %s", e)
            # L3 fix: also remove escaped markers (\*) to avoid stray backslashes
            plain_msg = msg.replace("\\*", "").replace("*", "").replace("\\_", "").replace("_", "")
            await context.bot.send_message(
                chat_id=settings.your_telegram_chat_id,
                text=plain_msg,
            )
        else:
            raise

    add_to_history("assistant", msg)
    logger.info("Smart reminder sent for '%s'.", note_name)
