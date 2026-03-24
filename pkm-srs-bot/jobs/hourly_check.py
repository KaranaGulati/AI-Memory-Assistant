"""
Hourly proactive scheduler check.
Runs every hour to:
  1. Auto-wake if scheduled wake time has arrived
  2. Create daily plan if none exists for today
  3. Detect missed slots and auto-reschedule them
  4. Nag the user if the plan is not acknowledged
  5. Send gentle nudges for upcoming slots
"""

import logging
from datetime import date, datetime, timedelta

from telegram.ext import ContextTypes

from bot import messages
from bot.messages import _safe_msg
from config import load_env_settings
from core.proactive_scheduler import (
    load_scheduler_state,
    mark_awake,
    is_user_awake,
    create_daily_plan,
    get_daily_plan,
    check_and_mark_missed_slots,
    auto_reschedule_missed,
    should_nag,
    record_nag,
    get_next_pending_slot,
)
from core.nl_router import add_to_history

logger = logging.getLogger(__name__)


QUIET_START = 0   # midnight
QUIET_END = 6     # 6 AM


async def hourly_scheduler_check(context: ContextTypes.DEFAULT_TYPE):
    """Main hourly job — proactively manages the user's study schedule."""
    settings = load_env_settings()
    chat_id = settings.your_telegram_chat_id
    sheet_id = settings.google_sheet_id

    # ── Hard quiet hours: never send messages between midnight and 6 AM ──
    current_hour = datetime.now().hour
    if QUIET_START <= current_hour < QUIET_END:
        logger.info("Hourly check: quiet hours (%d:00), skipping.", current_hour)
        return

    state = load_scheduler_state()

    # ── 1. If asleep: check for scheduled auto-wake ──
    if not state.get("is_awake", True):
        scheduled_wake = state.get("scheduled_wake")
        if scheduled_wake:
            try:
                wake_time = datetime.fromisoformat(scheduled_wake)
                if datetime.now() >= wake_time:
                    logger.info("Scheduled wake time reached. Waking up.")
                    mark_awake()
                    # Create today's plan
                    plan = create_daily_plan(sheet_id)
                    slots = plan.get("slots", [])
                    note_names = [s["note_name"] for s in slots]

                    # Bug #27 fix: only send wake message (always send on auto-wake
                    # since user specifically requested to be woken)
                    msg = messages.wake_plan_message(len(slots), note_names)
                    await _safe_send(context, chat_id, msg)
                    add_to_history("assistant", msg)
            except (ValueError, TypeError) as e:
                logger.warning("Invalid scheduled_wake: %s", e)
        return  # Still asleep, nothing more to do

    # ── 2. Ensure daily plan exists for today ──
    plan = get_daily_plan()
    today_str = date.today().isoformat()

    if plan is None or plan.get("date") != today_str:
        # Create fresh plan for today
        plan = create_daily_plan(sheet_id)
        slots = plan.get("slots", [])

        # Bug #27 fix: only send wake message if there are actually notes
        if slots:
            note_names = [s["note_name"] for s in slots]
            msg = messages.wake_plan_message(len(slots), note_names)
            await _safe_send(context, chat_id, msg)
            add_to_history("assistant", msg)
            logger.info("Hourly check: created new daily plan with %d notes.", len(slots))
        return  # Plan just created, don't nag yet

    # ── 3. Check for missed slots ──
    missed = check_and_mark_missed_slots()
    # Bug #7 fix: reload plan after missed-slot detection since it was modified
    if missed:
        plan = get_daily_plan()
    for note_name in missed:
        rescheduled_to = auto_reschedule_missed(sheet_id, note_name)
        msg = messages.missed_note_message(note_name, rescheduled_to)
        await _safe_send(context, chat_id, msg)
        add_to_history("assistant", msg)
        logger.info("Hourly check: %s missed, rescheduled to %s", note_name, rescheduled_to)

    # ── 4. Nag if plan not acknowledged ──
    if should_nag():
        pending = [s for s in plan.get("slots", []) if s["status"] == "pending"]
        if pending:
            msg = messages.nag_plan_message(len(pending))
            await _safe_send(context, chat_id, msg)
            add_to_history("assistant", msg)
            record_nag()
            logger.info("Hourly check: nagged about %d pending notes.", len(pending))

    # ── 5. Gentle nudge for upcoming slot (only if acknowledged) ──
    elif plan.get("acknowledged"):
        next_slot = get_next_pending_slot()
        if next_slot and next_slot.get("time"):
            try:
                now = datetime.now()
                slot_dt = datetime.strptime(
                    f"{date.today().isoformat()} {next_slot['time']}",
                    "%Y-%m-%d %H:%M",
                )
                minutes_until = (slot_dt - now).total_seconds() / 60

                # Only nudge if within 60 minutes and at least 10 min away
                if 10 <= minutes_until <= 60:
                    msg = messages.upcoming_nudge_message(
                        next_slot["note_name"], next_slot["time"],
                    )
                    await _safe_send(context, chat_id, msg)
                    add_to_history("assistant", msg)
                    logger.info(
                        "Hourly check: nudged about %s at %s (in %d min).",
                        next_slot["note_name"], next_slot["time"], int(minutes_until),
                    )
            except (ValueError, TypeError):
                pass


async def _safe_send(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str,
):
    """Send message with Markdown, falling back to plain on parse errors.
    Automatically splits long messages to stay within Telegram's 4096-char limit."""
    for chunk in _safe_msg(text):
        try:
            await context.bot.send_message(
                chat_id=chat_id, text=chunk, parse_mode="Markdown",
            )
        except Exception as e:
            if "parse" in str(e).lower() or "can't" in str(e).lower():
                logger.warning("Hourly check Markdown failed: %s", e)
                plain = chunk.replace("\\*", "").replace("*", "").replace("\\_", "").replace("_", "")
                await context.bot.send_message(chat_id=chat_id, text=plain)
            else:
                raise
