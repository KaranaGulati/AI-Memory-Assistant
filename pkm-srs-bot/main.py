"""
Entry point. Starts the Telegram bot + scheduled jobs.
"""

import asyncio
import logging
import json
import re
import sys
import traceback
from datetime import date, time, datetime, timedelta

from telegram import Update
from telegram.error import TimedOut, NetworkError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    load_env_settings,
    load_runtime_config,
    save_runtime_config,
    load_constraints,
    save_constraints,
    setup_logging,
    _parse_expiry_to_date,
)
from bot.conversation import build_study_conversation, _load_recovery_state
from bot.handlers import (
    start_command,
    help_command,
    model_command,
    setmax_command,
    notes_command,
    status_command,
    add_command,
    pause_command,
    resume_command,
    mastered_command,
    folder_command,
    delete_command,
    drill_command,
    chart_command,
    sleep_command,
    wakeup_command,
)
from bot import messages
from bot.messages import _safe_msg
from checkin.evening_checkin import (
    evening_checkin_job,
    evening_followup_job,
    evening_default_job,
    handle_checkin_response,
    get_checkin_state,
    _looks_like_availability,
)
from core.nl_router import detect_intent, generate_conversational_response, generate_conversational_response_streaming, resolve_confirmation, add_to_history, clear_history, MAX_HISTORY
from core.note_parser import search_vault
from sheets.reader import (
    get_due_notes,
    get_overdue_notes,
    get_active_notes,
    get_note_history,
)
from sheets.writer import update_note_status
from checkin.time_planner import plan_daily_schedule
from jobs.reminder_dispatcher import schedule_reminders, send_reminder, parse_time
from jobs.constraint_cleanup import constraint_cleanup_job
from core.retention import estimate_retention, _compute_stability
from jobs.intensive_check import intensive_expiry_check_job
from jobs.reminder_store import persist_reminder, remove_reminder, get_pending_reminders, clear_all_reminders
from jobs.hourly_check import hourly_scheduler_check

logger = logging.getLogger(__name__)


async def _safe_reply(message, text: str, **kwargs):
    """Send a message with Markdown, falling back to plain text on parse errors.
    Automatically splits long messages to stay within Telegram's 4096-char limit."""
    for chunk in _safe_msg(text):
        try:
            await message.reply_text(chunk, parse_mode="Markdown", **kwargs)
        except Exception as e:
            if "parse" in str(e).lower() or "can't" in str(e).lower():
                logger.warning("Markdown parse failed in safe_reply, retrying plain: %s", e)
                await message.reply_text(chunk, **kwargs)
            else:
                raise


async def _safe_edit_placeholder(placeholder, text: str | None):
    """Edit or delete the '...' placeholder message.
    If text is None, deletes the placeholder silently."""
    try:
        if text is None:
            await placeholder.delete()
        else:
            try:
                await placeholder.edit_text(text, parse_mode="Markdown")
            except Exception as e:
                if "parse" in str(e).lower() or "can't" in str(e).lower():
                    await placeholder.edit_text(text)
                elif "message is not modified" not in str(e).lower():
                    raise
    except Exception as e:
        logger.warning("Placeholder edit/delete failed: %s", e)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler — catches unhandled exceptions so the bot doesn't go silent."""
    err = context.error

    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning("Network error (handled gracefully): %s", err)
        # Try to notify the user
        if isinstance(update, Update) and update.effective_chat:
            try:
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text="Master, I hit a network hiccup but I'm still here. "
                         "Please try your last action again.",
                )
            except Exception:
                pass  # Can't even send the recovery message — just log it
        return

    # For all other errors, log the full traceback
    logger.error("Unhandled exception: %s", err, exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Master, something unexpected went wrong. I've logged the error. "
                     "You can continue — try your last action again.",
            )
        except Exception:
            pass


async def newchat_command(update, context):
    """Clear conversation history and start a fresh chat session."""
    settings = load_env_settings()
    if update.effective_chat.id != settings.your_telegram_chat_id:
        return

    clear_history()
    await update.message.reply_text(
        "Master, I have cleared our conversation history. "
        "We are starting fresh — a new chapter, if you will. "
        "How may I serve you?",
        parse_mode="Markdown",
    )


def _register_conv_state(update, context, state: int):
    """Manually register a ConversationHandler state after calling an
    entry-point handler directly (outside the normal dispatch flow).

    Without this, callbacks like 'Yes/No' buttons will be ignored because
    the ConversationHandler doesn't know a conversation is active.
    """
    conv = context.bot_data.get("study_conv")
    if conv is None or not hasattr(conv, "_conversations"):
        logger.warning("Cannot register conv state — study_conv not found in bot_data")
        return
    key = (update.effective_chat.id, update.effective_user.id)
    conv._conversations[key] = state
    logger.info("Manually set ConversationHandler state to %d for %s", state, key)


async def _dispatch_action(action: dict, user_text: str, update, context, settings) -> str | None:
    """
    Execute a detected action and return the action_result string.
    Returns None if the handler already sent a response and we should stop.
    """
    intent = action.get("action", "unclear")
    action_result = ""

    if intent == "log_study":
        skip_quiz = action.get("skip_quiz", False)

        # Support both single note_query and multi-note note_queries
        note_queries = action.get("note_queries", [])
        single_query = action.get("note_query", "")
        if not note_queries and single_query:
            note_queries = [single_query]

        if not note_queries:
            action_result = "Could not extract note name."
        elif skip_quiz:
            # Log study for one or more notes — no quiz
            from sheets.writer import write_session_row
            from models.note_record import NoteRecord

            results_ok = []
            results_fail = []
            for q in note_queries:
                matches = search_vault(settings.obsidian_vault_path, q, settings.fuzzy_match_threshold)
                if not matches:
                    results_fail.append(f"'{q}' (not found)")
                    continue
                best = matches[0]

                history = get_note_history(settings.google_sheet_id, best["name"])
                stability = _compute_stability(history)
                optimal_interval = max(1, round(stability * 0.357))
                next_rev = date.today() + timedelta(days=optimal_interval)
                revision_count = len([
                    r for r in history
                    if r.session_type in ("Study", "Revision", "Intensive")
                ])

                latest_status = "Active"
                if history:
                    last_st = history[-1].status
                    if last_st in ("Active", "Intensive"):
                        latest_status = last_st
                    elif last_st in ("Paused", "Mastered"):
                        latest_status = "Active"

                record = NoteRecord(
                    note_name=best["name"],
                    date_studied=date.today(),
                    session_type="Study",
                    confidence_level=action.get("confidence", "Moderate"),
                    status=latest_status,
                    next_revision_date=next_rev,
                    revision_count=revision_count + 1,
                )
                success = write_session_row(settings.google_sheet_id, record)
                if success:
                    results_ok.append(f"{best['name']} (next: {next_rev.isoformat()})")
                    # Mark slot as completed in daily plan
                    try:
                        from core.proactive_scheduler import complete_slot
                        complete_slot(best["name"])
                    except Exception:
                        pass  # Non-critical; don't block study logging
                else:
                    results_fail.append(f"{best['name']} (write failed)")

            parts_msg = []
            if results_ok:
                parts_msg.append("Logged: " + ", ".join(results_ok))
            if results_fail:
                parts_msg.append("Failed: " + ", ".join(results_fail))
            action_result = ". ".join(parts_msg) if parts_msg else "No notes processed."
        else:
            # Start quiz session — only for the first note
            first_query = note_queries[0]
            matches = search_vault(settings.obsidian_vault_path, first_query, settings.fuzzy_match_threshold)
            if matches:
                best = matches[0]
                context.args = [best["name"]]
                from bot.conversation import studied_entry
                result = await studied_entry(update, context)
                if result is not None and result != -1:
                    _register_conv_state(update, context, result)
                    add_to_history("assistant", f"[Started study session for {best['name']}]")
                return None
            else:
                action_result = f"Could not find a note matching '{first_query}'."

    elif intent == "start_revision":
        note_query = action.get("note_query", "")
        if not note_query:
            today = date.today()
            overdue = get_overdue_notes(settings.google_sheet_id, today)
            due = get_due_notes(settings.google_sheet_id, today)
            candidates = overdue + due
            if candidates:
                best = candidates[0]
                response = (
                    f"Master, you have *{best.note_name}* pending "
                    f"(it was due {best.next_revision_date}). "
                    f"Shall I start the revision?"
                )
                await _safe_reply(update.message, response)
                add_to_history("assistant", response)
            else:
                response = (
                    "Master, you have no pending revisions right now. "
                    "Enjoy the free time — you've earned it."
                )
                await _safe_reply(update.message, response)
                add_to_history("assistant", response)
            return None
        else:
            # Directly start the revision session
            matches = search_vault(settings.obsidian_vault_path, note_query, settings.fuzzy_match_threshold)
            if matches:
                best = matches[0]
                context.args = [best["name"]]
                from bot.conversation import revise_entry
                result = await revise_entry(update, context)
                if result is not None and result != -1:
                    # Register state so ConversationHandler tracks this session
                    _register_conv_state(update, context, result)
                    add_to_history("assistant", f"[Started revision session for {best['name']}]")
                return None
            else:
                response = f"Master, I could not find a note matching '{note_query}'. Could you check the name?"
                await _safe_reply(update.message, response)
                add_to_history("assistant", response)
                return None

    elif intent == "reschedule":
        description = action.get("description", user_text)
        new_time = action.get("new_time", "")
        which = action.get("which_notes", "all")
        target_day = action.get("target_day", "")

        # ── Cross-day rescheduling: move notes to a different day ──
        if target_day:
            from core.proactive_scheduler import bulk_reschedule_to_day, get_daily_plan

            # which_notes can be a list, "all", "all missed", or a comma-separated string
            note_names = []
            if isinstance(which, list):
                note_names = which
            elif isinstance(which, str) and which.lower() not in ("all", "all missed", "everything", ""):
                note_names = [n.strip() for n in re.split(r'\s*,\s*|\s+and\s+', which) if n.strip()]

            # Resolve "all" / "all missed" from the daily plan
            if not note_names:
                plan = get_daily_plan()
                if plan and plan.get("date") == date.today().isoformat():
                    which_lower = which.lower() if isinstance(which, str) else "all"
                    if "missed" in which_lower:
                        # Only missed slots
                        note_names = list(dict.fromkeys(
                            s["note_name"] for s in plan.get("slots", [])
                            if s["status"] == "missed"
                        ))
                    else:
                        # All non-completed slots (missed + pending)
                        note_names = list(dict.fromkeys(
                            s["note_name"] for s in plan.get("slots", [])
                            if s["status"] in ("missed", "pending")
                        ))

            if note_names:
                result = bulk_reschedule_to_day(
                    settings.google_sheet_id, note_names, target_day,
                )
                if result.get("error"):
                    action_result = result["error"]
                else:
                    parts = []
                    if result["success"]:
                        parts.append(f"Moved to {result['target_date']}: {', '.join(result['success'])}")
                    if result["failed"]:
                        parts.append(f"Failed: {', '.join(result['failed'])}")
                    action_result = ". ".join(parts) if parts else "No notes moved."
            else:
                action_result = "No pending or missed notes found to move."
        else:
            # ── Same-day rescheduling ──
            from core.proactive_scheduler import update_slot_time, sync_plan_from_schedule

            _REMINDER_PREFIXES = ("reminder_", "revision_reminder_", "custom_reminder_")

            # Parse which specific notes to move
            specific_notes = []
            if isinstance(which, list):
                specific_notes = which
            elif isinstance(which, str) and which.lower() not in ("all", ""):
                specific_notes = [n.strip() for n in re.split(r'\s*,\s*|\s+and\s+', which) if n.strip()]

            if specific_notes and new_time:
                # ── Path A: Targeted move — specific note(s) to a specific time ──
                # No LLM call needed. Directly update the slot and reschedule the reminder.
                parsed_new = parse_time(new_time)
                if not parsed_new:
                    action_result = f"Could not parse time '{new_time}'. Use HH:MM format (e.g. 14:30, 7 PM)."
                else:
                    h, m = parsed_new
                    canonical_time = f"{h:02d}:{m:02d}"
                    results = []

                    for note_query in specific_notes:
                        # Fuzzy-match to actual note name
                        matches = search_vault(settings.obsidian_vault_path, note_query, settings.fuzzy_match_threshold)
                        actual_name = matches[0]["name"] if matches else note_query

                        # 1. Update daily plan state in scheduler_state.json
                        update_slot_time(actual_name, canonical_time)

                        # 2. Remove old APScheduler reminder for this note
                        for j in context.job_queue.jobs():
                            if any(j.name.startswith(p) for p in _REMINDER_PREFIXES):
                                if actual_name.lower() in j.name.lower():
                                    j.schedule_removal()

                        # 3. Schedule new APScheduler reminder at the requested time
                        today = date.today()
                        run_at = datetime(today.year, today.month, today.day, h, m)
                        delay = run_at - datetime.now()
                        if delay.total_seconds() > 0:
                            context.job_queue.run_once(
                                send_reminder,
                                when=delay,
                                data={"note_name": actual_name},
                                name=f"reminder_{actual_name}_{canonical_time}",
                            )

                        results.append(f"{actual_name} → {canonical_time}")

                    action_result = f"Rescheduled: {', '.join(results)}"

            else:
                # ── Path B: Full replan (all notes, or no specific time) ──
                current_jobs = context.job_queue.jobs()
                reminder_jobs = [
                    j for j in current_jobs
                    if any(j.name.startswith(p) for p in _REMINDER_PREFIXES)
                ]

                if reminder_jobs:
                    if new_time:
                        today = date.today()
                        due = get_due_notes(settings.google_sheet_id, today)
                        overdue = get_overdue_notes(settings.google_sheet_id, today)
                        all_due = overdue + due

                        if all_due:
                            due_notes_for_planner = [
                                {"name": r.note_name, "confidence": r.confidence_level, "weak_areas": r.weak_areas}
                                for r in all_due
                            ]
                            plan = plan_daily_schedule(due_notes_for_planner, user_text)
                            for j in reminder_jobs:
                                j.schedule_removal()
                            schedule_reminders(plan, context, target_date=date.today())

                            # Sync daily plan state so "Today's schedule?" shows updated times
                            new_slots = [
                                {"note_name": s.note_name, "time": s.reminder_time, "status": "pending"}
                                for s in plan.slots
                            ]
                            sync_plan_from_schedule(new_slots)

                            slot_info = ", ".join(f"{s.note_name} at {s.reminder_time}" for s in plan.slots)
                            action_result = f"Rescheduled: {slot_info}"
                        else:
                            for j in reminder_jobs:
                                j.schedule_removal()
                            action_result = f"Removed {len(reminder_jobs)} scheduled reminders. No notes to reschedule."
                    else:
                        for j in reminder_jobs:
                            j.schedule_removal()
                        action_result = f"Removed {len(reminder_jobs)} scheduled reminders. Will ask about new times during check-in."
                else:
                    action_result = "No active reminders to reschedule."

    elif intent == "update_availability":
        availability = action.get("availability_text", user_text)

        # Rebuild the daily plan with new availability
        from core.proactive_scheduler import rebuild_plan_with_availability, acknowledge_plan

        new_plan = rebuild_plan_with_availability(settings.google_sheet_id, availability)
        slots = new_plan.get("slots", [])

        if slots:
            # Also schedule APScheduler reminders for slots with times
            _AVAIL_PREFIXES = ("reminder_", "revision_reminder_")
            for j in context.job_queue.jobs():
                if any(j.name.startswith(p) for p in _AVAIL_PREFIXES):
                    j.schedule_removal()

            from models.schedule_plan import DailySchedulePlan, ScheduledSlot
            sched_slots = [
                ScheduledSlot(note_name=s["note_name"], reminder_time=s["time"])
                for s in slots if s.get("time")
            ]
            if sched_slots:
                schedule_reminders(
                    DailySchedulePlan(slots=sched_slots),
                    context, target_date=date.today(),
                )

            # Acknowledge the plan — user provided their availability,
            # so reminders are set. This stops hourly nagging.
            acknowledge_plan()

            date_label = date.today().strftime("%A, %b %d")
            response = messages.daily_plan_message(slots, date_label)
            await _safe_reply(update.message, response)
            add_to_history("assistant", response)
            return None
        else:
            action_result = "Noted your availability. No revisions pending at the moment."

    elif intent == "add_constraint":
        constraint_text = action.get("constraint_text", user_text)
        expiry = action.get("expiry_hint", "")

        constraints = load_constraints()

        # Duplicate detection: skip if an identical constraint already exists
        is_duplicate = any(
            c.get("text", "").lower().strip() == constraint_text.lower().strip()
            for c in constraints
        )
        if is_duplicate:
            action_result = f"Constraint already exists: {constraint_text}"
        else:
            new_constraint = {
                "text": constraint_text,
                "added": date.today().isoformat(),
                "expiry": expiry,
                "expiry_date": _parse_expiry_to_date(expiry, date.today()),
            }
            constraints.append(new_constraint)
            save_constraints(constraints)
            action_result = f"Constraint saved: {constraint_text}"

    elif intent == "check_status":
        note_query = action.get("note_query", "")
        query_text = action.get("query", "")
        today = date.today()

        combined_lower = (query_text + " " + user_text).lower()

        # Weekly schedule view
        if any(kw in combined_lower for kw in ("week", "weekly", "this week", "week's")):
            from core.proactive_scheduler import get_weekly_schedule
            week_data = get_weekly_schedule(settings.google_sheet_id)
            response = messages.weekly_schedule_message(week_data)
            await _safe_reply(update.message, response)
            add_to_history("assistant", response)
            return None

        # Bug #6 fix: tighter keyword matching for daily plan view
        # Only trigger for explicit today/schedule queries, not general "plan" mentions
        elif (
            not note_query  # Don't hijack specific note queries
            and any(kw in combined_lower for kw in ("today", "today's", "timetable", "my schedule", "my plan", "daily plan", "today schedule", "today's plan"))
        ):
            from core.proactive_scheduler import get_daily_plan
            plan = get_daily_plan()
            if plan and plan.get("date") == today.isoformat() and plan.get("slots"):
                date_label = today.strftime("%A, %b %d")
                response = messages.daily_plan_message(plan["slots"], date_label)
            else:
                due = get_due_notes(settings.google_sheet_id, today)
                if due:
                    names = ", ".join(r.note_name for r in due)
                    response = (
                        f"You have {len(due)} note(s) due today: {names}.\n\n"
                        f"No timed schedule set yet. Tell me your availability and I will plan them."
                    )
                else:
                    response = "You have no revisions due today. Enjoy your free time, Master."
            await _safe_reply(update.message, response)
            add_to_history("assistant", response)
            return None

        elif note_query:
            matches = search_vault(settings.obsidian_vault_path, note_query, settings.fuzzy_match_threshold)
            if matches:
                history = get_note_history(settings.google_sheet_id, matches[0]["name"])
                if history:
                    latest = history[-1]
                    retention = estimate_retention(history)
                    ret_str = ""
                    if retention["last_reviewed"]:
                        ret_str = f", estimated retention: ~{retention['retention_pct']:.0f}%"
                    action_result = (
                        f"{matches[0]['name']}: {len(history)} sessions, "
                        f"last: {latest.date_studied}, confidence: {latest.confidence_level}, "
                        f"next revision: {latest.next_revision_date}, status: {latest.status}"
                        f"{ret_str}"
                    )
                else:
                    action_result = f"{matches[0]['name']}: not yet studied."
            else:
                action_result = f"No note found matching '{note_query}'."
        else:
            due = get_due_notes(settings.google_sheet_id, today)
            overdue = get_overdue_notes(settings.google_sheet_id, today)
            active = get_active_notes(settings.google_sheet_id)
            action_result = (
                f"Today: {len(due)} due, {len(overdue)} overdue, "
                f"{len(active)} total active notes."
            )
            if overdue:
                action_result += " Overdue: " + ", ".join(r.note_name for r in overdue) + "."
            if due:
                action_result += " Due today: " + ", ".join(r.note_name for r in due) + "."

    elif intent == "manage_note":
        operation = action.get("operation", "")
        # Support both single note_query and multi-note note_queries list
        note_queries = action.get("note_queries", [])
        single_query = action.get("note_query", "")

        if not note_queries and single_query:
            # Fallback: split comma/"and"-separated queries from a single string
            # e.g. "English Syllabus SAT, Erica English Index and SAT English Claude Prompt"
            parts = re.split(r'\s*,\s*|\s+and\s+', single_query)
            note_queries = [p.strip() for p in parts if p.strip()]

        if not note_queries:
            action_result = "Master, please specify which note to manage."
        elif operation == "reset":
            # Reset = delete all session rows from the sheet
            from sheets.writer import reset_note_sessions
            results_ok = []
            results_fail = []
            for q in note_queries:
                matches = search_vault(settings.obsidian_vault_path, q, settings.fuzzy_match_threshold)
                if matches:
                    note_name = matches[0]["name"]
                    deleted = reset_note_sessions(settings.google_sheet_id, note_name)
                    if deleted >= 0:
                        results_ok.append(f"{note_name} ({deleted} session(s) cleared)")
                    else:
                        results_fail.append(f"{note_name} (reset failed)")
                else:
                    results_fail.append(f"'{q}' (not found)")

            parts = []
            if results_ok:
                parts.append("Reset: " + ", ".join(results_ok))
            if results_fail:
                parts.append(f"Failed: {', '.join(results_fail)}")
            action_result = ". ".join(parts) if parts else "No notes processed."
        else:
            status_map = {"pause": "Paused", "resume": "Active", "master": "Mastered"}
            new_status = status_map.get(operation)
            if new_status is None:
                action_result = f"Unrecognized operation '{operation}'. Use pause, resume, master, or reset."
            else:
                results_ok = []
                results_fail = []
                for q in note_queries:
                    matches = search_vault(settings.obsidian_vault_path, q, settings.fuzzy_match_threshold)
                    if matches:
                        note_name = matches[0]["name"]
                        success = update_note_status(settings.google_sheet_id, note_name, new_status)
                        if success:
                            results_ok.append(note_name)
                        else:
                            results_fail.append(f"{note_name} (write failed)")
                    else:
                        results_fail.append(f"'{q}' (not found)")

                parts = []
                if results_ok:
                    parts.append(f"{', '.join(results_ok)} → {new_status}")
                if results_fail:
                    parts.append(f"Failed: {', '.join(results_fail)}")
                action_result = ". ".join(parts) if parts else "No notes processed."

    elif intent == "add_note":
        # Register new notes that aren't tracked yet
        from sheets.writer import write_session_row
        from models.note_record import NoteRecord
        from core.intensive import is_note_in_intensive_folder, add_note_to_folder, get_intensive_interval

        note_queries = action.get("note_queries", [])
        single_query = action.get("note_query", "")
        if not note_queries and single_query:
            parts = re.split(r'\s*,\s*|\s+and\s+', single_query)
            note_queries = [p.strip() for p in parts if p.strip()]

        if not note_queries:
            action_result = "Master, please specify which note(s) to add."
        else:
            results_ok = []
            results_fail = []
            for q in note_queries:
                matches = search_vault(settings.obsidian_vault_path, q, settings.fuzzy_match_threshold)
                if not matches:
                    results_fail.append(f"'{q}' (not found in vault)")
                    continue

                note_name = matches[0]["name"]

                # Check if already tracked
                history = get_note_history(settings.google_sheet_id, note_name)
                if history:
                    results_fail.append(f"{note_name} (already tracked)")
                    continue

                # Check for intensive folder membership
                intensive_info = is_note_in_intensive_folder(settings.obsidian_vault_path, note_name)
                if intensive_info and intensive_info["is_intensive"]:
                    try:
                        exam_date = date.fromisoformat(intensive_info["exam_date"])
                        days_left = (exam_date - date.today()).days
                    except (ValueError, TypeError):
                        days_left = 14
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
                else:
                    next_rev = date.today() + timedelta(days=1)
                    record = NoteRecord(
                        note_name=note_name,
                        date_studied=date.today(),
                        session_type="Registered",
                        confidence_level="—",
                        status="Active",
                        next_revision_date=next_rev,
                    )

                success = write_session_row(settings.google_sheet_id, record)
                if success:
                    if intensive_info and intensive_info["is_intensive"]:
                        add_note_to_folder(intensive_info["folder_name"], note_name)
                    results_ok.append(f"{note_name} (first revision: {next_rev.isoformat()})")
                else:
                    results_fail.append(f"{note_name} (write failed)")

            parts_msg = []
            if results_ok:
                parts_msg.append("Added: " + ", ".join(results_ok))
            if results_fail:
                parts_msg.append("Failed: " + ", ".join(results_fail))
            action_result = ". ".join(parts_msg) if parts_msg else "No notes processed."

    elif intent == "switch_model":
        model_name = action.get("model_name", "")
        if model_name and "/" in model_name:
            config = load_runtime_config()
            # Check if user wants to switch the fast model
            desc_lower = action.get("description", "").lower()
            if "fast" in desc_lower or "routing" in desc_lower or "classification" in desc_lower:
                config.fast_model = model_name
                save_runtime_config(config)
                action_result = f"Switched fast model to {model_name}."
            else:
                config.active_model = model_name
                save_runtime_config(config)
                action_result = f"Switched to {model_name}."
        else:
            action_result = "Invalid model name."

    elif intent == "self_info":
        topic = action.get("topic", "capabilities")
        config = load_runtime_config()
        active = get_active_notes(settings.google_sheet_id)
        today = date.today()
        due = get_due_notes(settings.google_sheet_id, today)
        overdue = get_overdue_notes(settings.google_sheet_id, today)

        action_result = (
            f"SELF-INFO REQUEST about: {topic}. "
            f"Current facts: I am a Telegram bot (PKM-SRS Bot). "
            f"I run on Master's computer 24/7. "
            f"I can read Master's Obsidian vault at '{settings.obsidian_vault_path}'. "
            f"I track study sessions in Google Sheets. "
            f"I generate quiz questions from note content and evaluate answers. "
            f"I calculate optimal revision dates using spaced repetition. "
            f"I schedule reminders and do evening check-ins at {settings.checkin_time}. "
            f"I understand natural language — no commands needed. "
            f"I have persistent conversation memory (last {MAX_HISTORY} exchanges, saved to disk). "
            f"Current model: {config.active_model}. "
            f"Active notes: {len(active)}. Due today: {len(due)}. Overdue: {len(overdue)}. "
            f"I CANNOT browse the internet, send emails, or edit vault notes."
        )

    elif intent == "custom_reminder":
        reminder_msg = action.get("message", "Master, this is your reminder.")
        delay_minutes = action.get("delay_minutes", 0)
        time_spec = action.get("time_spec", "")
        note_query = action.get("note_query", "")

        # User responded with a time plan — acknowledge the daily plan to stop nagging
        from core.proactive_scheduler import acknowledge_plan
        acknowledge_plan()

        try:
            delay_minutes = int(delay_minutes)
        except (ValueError, TypeError):
            delay_minutes = 1

        if delay_minutes < 1:
            delay_minutes = 1

        delay_seconds = delay_minutes * 60

        # Fallback: detect revision intent from user text even if LLM
        # didn't populate note_query. Look for study/revise/quiz keywords.
        if not note_query:
            combined = f"{user_text} {reminder_msg}".lower()
            _REVISION_KEYWORDS = ("revise", "revision", "study", "quiz", "review")
            if any(kw in combined for kw in _REVISION_KEYWORDS):
                # Try to find a matching note in the vault
                # Strip time/keyword fragments to isolate the note name
                candidate = user_text
                # Remove common time phrases
                candidate = re.sub(
                    r'\b(at|by|around|before|after)\s+\d{1,2}(:\d{2})?\s*(am|pm|AM|PM)?\b',
                    '', candidate,
                )
                candidate = re.sub(
                    r'\b(today|tomorrow|tonight|this\s+(morning|afternoon|evening))\b',
                    '', candidate, flags=re.IGNORECASE,
                )
                # Remove action verbs
                candidate = re.sub(
                    r'\b(i\s+want\s+to|i\'?d?\s+like\s+to|let\'?s?|remind\s+me\s+to|'
                    r'revise|study|quiz\s+me\s+on|review|start)\b',
                    '', candidate, flags=re.IGNORECASE,
                )
                candidate = candidate.strip(" .,!?")
                if candidate:
                    matches = search_vault(
                        settings.obsidian_vault_path, candidate,
                        settings.fuzzy_match_threshold,
                    )
                    if matches:
                        note_query = matches[0]["name"]
                        logger.info(
                            "Fallback note detection: '%s' → '%s'",
                            candidate, note_query,
                        )

        fire_dt = datetime.now() + timedelta(minutes=delay_minutes)
        fire_time = fire_dt.strftime("%H:%M")

        # ── Quiet hours enforcement: 00:00–06:00 ──
        fire_hour = fire_dt.hour
        fire_minute_orig = fire_dt.minute
        if 0 <= fire_hour < 6:
            # Push to 06:00
            fire_dt = fire_dt.replace(hour=6, minute=0, second=0)
            delay_seconds = max(60, int((fire_dt - datetime.now()).total_seconds()))
            delay_minutes = max(1, delay_seconds // 60)  # H5 fix: update display minutes
            fire_time = "06:00"
            logger.info("Quiet hours: pushed reminder from %02d:%02d to 06:00", fire_hour, fire_minute_orig)

        # ── Duplicate detection: skip if identical reminder already queued ──
        for existing_job in context.job_queue.jobs():
            if existing_job.name.startswith("revision_reminder_") and note_query:
                if existing_job.data and existing_job.data.get("note_name", "").lower() == note_query.lower():
                    response = (
                        f"Master, you already have a reminder for *{note_query}* pending. "
                        f"Would you like me to reschedule it instead?"
                    )
                    await _safe_reply(update.message, response)
                    add_to_history("assistant", response)
                    return None
            elif existing_job.name.startswith("custom_reminder_") and not note_query:
                if existing_job.data and existing_job.data.get("message", "") == reminder_msg:
                    response = (
                        "Master, you already have an identical reminder pending. "
                        "I shall not create a duplicate."
                    )
                    await _safe_reply(update.message, response)
                    add_to_history("assistant", response)
                    return None

        if note_query:
            # ── Smart revision reminder ──
            async def _send_revision_reminder(ctx):
                note_name = ctx.job.data["note_name"]
                safe_name = messages.escape_md(note_name)
                s = load_env_settings()
                today = date.today()

                # Remove from persistent store after firing
                remove_reminder(note_name=note_name)

                # Check for other pending revisions
                due = get_due_notes(s.google_sheet_id, today)
                overdue = get_overdue_notes(s.google_sheet_id, today)
                other_pending = [
                    n.note_name for n in (overdue + due)
                    if n.note_name.lower() != note_name.lower()
                ]

                msg = (
                    f"Master, you had set a reminder to revise "
                    f"*{safe_name}* at this time.\n\n"
                    f"Would you like to start now? "
                    f"Just say yes or use /revise {note_name}"
                )

                if other_pending:
                    if len(other_pending) == 1:
                        safe_other = messages.escape_md(other_pending[0])
                        msg += (
                            f"\n\nI also notice *{safe_other}* is "
                            f"pending for today. Shall I line it up "
                            f"right after this one as a batch?"
                        )
                    else:
                        names = ", ".join(f"*{messages.escape_md(n)}*" for n in other_pending[:3])
                        msg += (
                            f"\n\n{len(other_pending)} other revision(s) "
                            f"are also pending: {names}. "
                            f"Shall I line them up as a batch?"
                        )

                msg += (
                    "\n\nOr tell me to reschedule if now is not a good time."
                )

                try:
                    await ctx.bot.send_message(
                        chat_id=s.your_telegram_chat_id,
                        text=msg,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    if "parse" in str(e).lower() or "can't" in str(e).lower():
                        logger.warning("Revision reminder Markdown failed: %s", e)
                        await ctx.bot.send_message(
                            chat_id=s.your_telegram_chat_id,
                            text=msg.replace("*", ""),
                        )
                    else:
                        raise
                add_to_history("assistant", msg)
                logger.info("Revision reminder sent for: %s", note_name)

            job_name = f"revision_reminder_{datetime.now().timestamp()}"
            context.job_queue.run_once(
                _send_revision_reminder,
                when=delay_seconds,
                data={"note_name": note_query},
                name=job_name,
            )
            persist_reminder(fire_dt.isoformat(), note_name=note_query, job_name=job_name)

            response = (
                f"Master, I have scheduled your revision of "
                f"*{messages.escape_md(note_query)}* for {fire_time} "
                f"(in {delay_minutes} minute{'s' if delay_minutes != 1 else ''}). "
                f"I shall check in with you then."
            )
            await _safe_reply(update.message, response)
            add_to_history("assistant", response)
            return None

        else:
            # ── Regular (non-revision) reminder ──
            async def _send_custom_reminder(ctx):
                msg_text = ctx.job.data["message"]
                s = load_env_settings()  # Fresh settings, not stale closure
                # Remove from persistent store after firing
                remove_reminder(job_name=ctx.job.name)
                try:
                    await ctx.bot.send_message(
                        chat_id=s.your_telegram_chat_id,
                        text=msg_text,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    if "parse" in str(e).lower() or "can't" in str(e).lower():
                        logger.warning("Custom reminder Markdown failed: %s", e)
                        await ctx.bot.send_message(
                            chat_id=s.your_telegram_chat_id,
                            text=msg_text,
                        )
                    else:
                        raise
                add_to_history("assistant", f"[Reminder] {msg_text}")
                logger.info("Custom reminder sent: %s", msg_text[:50])

            job_name = f"custom_reminder_{datetime.now().timestamp()}"
            context.job_queue.run_once(
                _send_custom_reminder,
                when=delay_seconds,
                data={"message": reminder_msg},
                name=job_name,
            )
            persist_reminder(fire_dt.isoformat(), message=reminder_msg, job_name=job_name)

            response = (
                f"Master, I will remind you at {fire_time} "
                f"(in {delay_minutes} minute{'s' if delay_minutes != 1 else ''})."
            )
            await _safe_reply(update.message, response)
            add_to_history("assistant", response)
            return None

    elif intent == "list_reminders":
        _REMINDER_PREFIXES = ("reminder_", "revision_reminder_", "custom_reminder_")
        current_jobs = context.job_queue.jobs()
        pending = [
            j for j in current_jobs
            if any(j.name.startswith(p) for p in _REMINDER_PREFIXES)
        ]
        if pending:
            lines = []
            for j in pending:
                if j.data and j.data.get("note_name"):
                    label = f"Revise: {j.data['note_name']}"
                elif j.data and j.data.get("message"):
                    label = j.data["message"][:60]
                else:
                    label = j.name
                fire = ""
                if hasattr(j, "next_run_time") and j.next_run_time:
                    fire = j.next_run_time.strftime("%H:%M")
                lines.append(f"  • {fire} — {label}")
            action_result = f"Pending reminders ({len(pending)}):\n" + "\n".join(lines)
        else:
            action_result = "No pending reminders."

    elif intent == "cancel_reminder":
        cancel_query = action.get("note_query", "") or action.get("which", "")
        _REMINDER_PREFIXES = ("reminder_", "revision_reminder_", "custom_reminder_")
        current_jobs = context.job_queue.jobs()
        cancelled = 0

        if cancel_query.lower() in ("all", "everything", "all of them"):
            for j in current_jobs:
                if any(j.name.startswith(p) for p in _REMINDER_PREFIXES):
                    j.schedule_removal()
                    cancelled += 1
            if cancelled:
                clear_all_reminders()
        elif cancel_query:  # Guard: empty string matches everything, so require non-empty
            for j in current_jobs:
                if not any(j.name.startswith(p) for p in _REMINDER_PREFIXES):
                    continue
                note_name = j.data.get("note_name", "") if j.data else ""
                msg = j.data.get("message", "") if j.data else ""
                if cancel_query.lower() in note_name.lower() or cancel_query.lower() in msg.lower():
                    j.schedule_removal()
                    cancelled += 1
                    # M6 fix: clean persistent store for both note-based and custom reminders
                    if note_name:
                        remove_reminder(note_name=note_name)
                    else:
                        remove_reminder(job_name=j.name)
        else:
            action_result = "Master, please specify which reminder to cancel, or say 'cancel all reminders'."

        # Only update action_result if we actually attempted cancellation
        if cancel_query:
            if cancelled:
                action_result = f"Cancelled {cancelled} reminder(s)."
            elif cancel_query.lower() not in ("all", "everything", "all of them"):
                action_result = f"No matching reminders found for '{cancel_query}'."
            else:
                action_result = "No reminders to cancel."

    elif intent == "go_to_sleep":
        # Master is going to sleep
        from core.proactive_scheduler import (
            mark_asleep, get_plan_summary, check_and_mark_missed_slots,
            auto_reschedule_missed,
        )
        from checkin.evening_checkin import reset_checkin_state
        scheduled_wake = action.get("scheduled_wake", "")

        # Bug #19 fix: include unscheduled slots when going to sleep
        missed = check_and_mark_missed_slots(include_unscheduled=True)
        for n in missed:
            auto_reschedule_missed(settings.google_sheet_id, n)

        summary = get_plan_summary()

        # Bug #3 fix: cancel all pending APScheduler reminder jobs
        _SLEEP_CANCEL_PREFIXES = ("reminder_", "revision_reminder_")
        cancelled_jobs = 0
        for j in context.job_queue.jobs():
            if any(j.name.startswith(p) for p in _SLEEP_CANCEL_PREFIXES):
                j.schedule_removal()
                cancelled_jobs += 1
        if cancelled_jobs:
            logger.info("Sleep: cancelled %d pending reminder job(s).", cancelled_jobs)

        # Bug #20 fix: reset check-in state so stale evening check-in doesn't persist
        reset_checkin_state()

        state = mark_asleep(scheduled_wake_iso=scheduled_wake)

        # Build response
        parts = []
        parts.append(messages.sleep_summary_message(
            summary["completed"], summary["missed"], summary["total"],
        ))
        wake_display = ""
        if state.get("scheduled_wake"):
            try:
                dt = datetime.fromisoformat(state["scheduled_wake"])
                wake_display = dt.strftime("%H:%M")
            except Exception:
                wake_display = scheduled_wake
        parts.append(messages.sleep_confirmed_message(wake_display))

        response = "\n\n".join(parts)
        await _safe_reply(update.message, response)
        add_to_history("assistant", response)
        return None

    elif intent == "wake_up":
        # Master just woke up — mark awake + create daily plan
        from core.proactive_scheduler import mark_awake, create_daily_plan, acknowledge_plan

        mark_awake()

        today = date.today()
        availability = action.get("availability_text", "")

        # Create daily plan (with or without availability)
        plan = create_daily_plan(
            settings.google_sheet_id,
            availability_text=availability if availability else None,
        )
        slots = plan.get("slots", [])

        # Clear stale REVISION reminders from yesterday (keep custom reminders)
        _WAKE_PREFIXES = ("reminder_", "revision_reminder_")
        for j in context.job_queue.jobs():
            if any(j.name.startswith(p) for p in _WAKE_PREFIXES):
                j.schedule_removal()

        # If availability was given, also schedule APScheduler reminders
        if availability and slots:
            from models.schedule_plan import DailySchedulePlan, ScheduledSlot
            sched_slots = [
                ScheduledSlot(note_name=s["note_name"], reminder_time=s["time"])
                for s in slots if s.get("time")
            ]
            if sched_slots:
                schedule_reminders(
                    DailySchedulePlan(slots=sched_slots),
                    context, target_date=today,
                )
                # Bug #5 fix: auto-acknowledge plan when availability was provided
                acknowledge_plan()

        note_names = [s["note_name"] for s in slots]
        if slots:
            from datetime import date as _d
            date_label = _d.today().strftime("%A, %b %d")
            response = messages.daily_plan_message(slots, date_label)
        else:
            response = messages.wake_plan_message(0, [])

        await _safe_reply(update.message, response)
        add_to_history("assistant", response)
        return None

    elif intent == "start_intensive":
        folder_query = action.get("folder_query", "")
        exam_date_iso = action.get("exam_date_iso", "")
        confirmed = action.get("confirmed", False)

        if not folder_query:
            action_result = "Could not determine which folder to register."
        elif not exam_date_iso:
            action_result = "Could not determine the exam date."
        elif confirmed:
            # User already confirmed — proceed with registration
            from core.intensive import register_intensive_folder
            result = register_intensive_folder(
                settings.obsidian_vault_path, folder_query, exam_date_iso, settings.google_sheet_id
            )
            if result.get("error"):
                action_result = result["error"]
            else:
                updated = " (exam date updated)" if result.get("updated") else ""
                action_result = (
                    f"Registered intensive folder: {result['folder_name']}{updated} "
                    f"({result['notes_registered']} notes, exam: {result['exam_date']})"
                )
        else:
            # First time — preview and ask for confirmation
            from core.intensive import preview_intensive_folder
            preview = preview_intensive_folder(
                settings.obsidian_vault_path, folder_query, exam_date_iso
            )
            if preview.get("error"):
                action_result = preview["error"]
            else:
                folder_name = preview["folder_name"]
                note_count = preview["note_count"]
                days_left = preview["days_remaining"]
                already = preview["already_registered"]

                if already:
                    response = (
                        f"Master, the *{folder_name}* folder is already registered "
                        f"for intensive study. Would you like me to update its "
                        f"exam date to *{exam_date_iso}* ({days_left} days from now)?"
                    )
                else:
                    response = (
                        f"Master, I found the *{folder_name}* folder with "
                        f"*{note_count}* note(s) inside. "
                        f"Shall I register it for intensive study with exam date "
                        f"*{exam_date_iso}* ({days_left} days from now)?\n\n"
                        f"All {note_count} notes will be tracked with an aggressive "
                        f"revision schedule to maximise retention before your exam."
                    )
                await _safe_reply(update.message, response)
                add_to_history("assistant", response)
                return None

    elif intent == "shift_exam_date":
        from core.intensive import shift_exam_date as _shift_exam
        folder_query = action.get("folder_query", "")
        new_date = action.get("new_date_iso", "")
        if not folder_query or not new_date:
            action_result = "Could not determine the folder or new date."
        else:
            result = _shift_exam(folder_query, new_date, settings.google_sheet_id)
            if result.get("error"):
                action_result = result["error"]
            else:
                action_result = result["message"]

    elif intent == "list_intensive_folders":
        from core.intensive import list_intensive_folders as _list_folders
        folders = _list_folders()
        if not folders:
            action_result = "No intensive study folders registered."
        else:
            lines = []
            for f in folders:
                days = f["days_remaining"]
                day_text = f"({days}d left)" if days >= 0 else "(exam passed)"
                lines.append(
                    f"  • {f['folder_name']} — exam: {f['exam_date']} {day_text}, "
                    f"{f['note_count']} notes"
                )
            action_result = "Intensive folders:\n" + "\n".join(lines)

    elif intent == "remove_intensive":
        from core.intensive import cleanup_intensive_folder as _cleanup
        folder_query = action.get("folder_query", "")
        if not folder_query:
            action_result = "Could not determine which folder to remove."
        else:
            result = _cleanup(folder_query, settings.google_sheet_id)
            if result.get("error"):
                action_result = result["error"]
            else:
                action_result = result["message"]

    elif intent == "rescan_intensive":
        from core.intensive import rescan_intensive_folder as _rescan
        folder_query = action.get("folder_query", "")
        if not folder_query:
            action_result = "Could not determine which folder to rescan."
        else:
            result = _rescan(folder_query, settings.google_sheet_id)
            if result.get("error"):
                action_result = result["error"]
            else:
                new_count = result["new_count"]
                total = result["total_notes"]
                if new_count > 0:
                    new_names = ", ".join(result["new_notes"])
                    action_result = (
                        f"Rescanned '{result['folder_name']}': found and registered "
                        f"{new_count} new note(s): {new_names}. "
                        f"Total: {total} notes tracked (exam: {result['exam_date']})."
                    )
                else:
                    action_result = (
                        f"Rescanned '{result['folder_name']}': no new files found. "
                        f"All {total} notes are already tracked."
                    )

    elif intent == "recommend_note":
        # Smart note recommendation — "I'm free, what should I revise?"
        from core.proactive_scheduler import recommend_note as _recommend
        rec = _recommend(settings.google_sheet_id)
        if rec:
            response = messages.recommend_note_message(
                rec["note_name"], rec["reasoning"],
            )
        else:
            response = (
                "Master, you have no pending revisions right now. "
                "Enjoy the free time — you've earned it."
            )
        await _safe_reply(update.message, response)
        add_to_history("assistant", response)
        return None

    elif intent == "cannot_do":
        reason = action.get("reason", "That is beyond my current capabilities.")
        action_result = f"CANNOT_DO: {reason}"

    elif intent == "casual_chat":
        action_result = action.get("response_hint", "greeting")

    elif intent == "unclear":
        clarification = action.get("clarification_question", "Could you rephrase that, Master?")
        await _safe_reply(update.message, clarification)
        add_to_history("assistant", clarification)
        return None

    else:
        # Unrecognized intent — treat as unclear
        logger.warning("Unhandled intent '%s', treating as unclear", intent)
        clarification = action.get("clarification_question", "Could you rephrase that, Master?")
        await _safe_reply(update.message, clarification)
        add_to_history("assistant", clarification)
        return None

    return action_result


async def fallback_message_handler(update, context):
    """
    THE BRAIN — every non-command message goes through the LLM router.
    Detects intent from natural language and dispatches the right action.
    """
    settings = load_env_settings()
    if update.effective_chat.id != settings.your_telegram_chat_id:
        return

    if not update.message or not update.message.text:
        return

    user_text = update.message.text.strip()
    add_to_history("user", user_text)

    # Send "..." placeholder IMMEDIATELY so user sees instant feedback
    placeholder = await update.message.reply_text("...", disable_notification=True)

    # Detect intent via LLM FIRST, so confirmations aren't stolen by check-in.
    # Run in a thread so we don't block the event loop.
    try:
        action = await asyncio.get_running_loop().run_in_executor(
            None, detect_intent, user_text
        )
    except Exception as e:
        logger.error("Intent detection failed: %s", e)
        state = get_checkin_state()
        if state["awaiting_response"] and _looks_like_availability(user_text):
            await _safe_edit_placeholder(placeholder, None)
            await handle_checkin_response(update, context, user_text)
            return
        await _safe_edit_placeholder(
            placeholder,
            "Master, I apologise — I had trouble understanding that. Could you try again?",
        )
        return

    intent = action.get("action", "unclear")

    # C5 fix: Check-in interceptor runs AFTER intent detection.
    state = get_checkin_state()
    if (
        state["awaiting_response"]
        and _looks_like_availability(user_text)
        and intent in ("unclear", "casual_chat", "update_availability")
    ):
        await _safe_edit_placeholder(placeholder, None)
        await handle_checkin_response(update, context, user_text)
        return

    try:
        # ── Handle confirm_action by resolving and re-dispatching ──
        if intent == "confirm_action":
            what_confirmed = action.get("what_they_confirmed", "")
            logger.info("Confirm action detected: '%s'", what_confirmed)

            resolved_action = await asyncio.get_running_loop().run_in_executor(
                None, resolve_confirmation, what_confirmed
            )
            resolved_intent = resolved_action.get("action", "unclear")
            logger.info("Confirmation resolved to: %s", resolved_intent)

            if resolved_intent in ("casual_chat", "unclear"):
                from core.proactive_scheduler import get_daily_plan, acknowledge_plan
                current_plan = get_daily_plan()
                if (
                    current_plan
                    and current_plan.get("date") == date.today().isoformat()
                    and not current_plan.get("acknowledged")
                    and any(s["status"] == "pending" for s in current_plan.get("slots", []))
                ):
                    acknowledge_plan()
                    logger.info("Daily plan acknowledged via confirmation.")
                    response = "Understood, Master. Your schedule is confirmed — I will remind you at the scheduled times."
                    await _safe_edit_placeholder(placeholder, response)
                    add_to_history("assistant", response)
                    return

            # Dispatch the resolved action
            action_result = await _dispatch_action(resolved_action, user_text, update, context, settings)
            if action_result is None:
                await _safe_edit_placeholder(placeholder, None)
                return

            # Generate response for the resolved action (streaming)
            from core.nl_router import _get_quick_response
            quick = _get_quick_response(resolved_action, action_result)
            if quick is not None:
                await _safe_edit_placeholder(placeholder, quick)
                add_to_history("assistant", quick)
                return
            response = await generate_conversational_response_streaming(
                user_text, resolved_action, action_result, update.message,
                placeholder=placeholder,
            )
            add_to_history("assistant", response)
            return

        # ── Standard dispatch for all other intents ──
        action_result = await _dispatch_action(action, user_text, update, context, settings)
        if action_result is None:
            await _safe_edit_placeholder(placeholder, None)
            return

        # Generate natural conversational response (streaming)
        from core.nl_router import _get_quick_response
        quick = _get_quick_response(action, action_result)
        if quick is not None:
            await _safe_edit_placeholder(placeholder, quick)
            add_to_history("assistant", quick)
            return
        response = await generate_conversational_response_streaming(
            user_text, action, action_result, update.message,
            placeholder=placeholder,
        )
        add_to_history("assistant", response)

    except Exception as e:
        logger.error("Action dispatch failed for intent '%s': %s", intent, e)
        await _safe_edit_placeholder(placeholder, messages.generic_error(str(e)))


def main():
    setup_logging()
    logger.info("Starting PKM-SRS Bot...")

    try:
        settings = load_env_settings()
    except Exception as e:
        logger.critical("Failed to load settings: %s", e)
        print(f"ERROR: Failed to load settings — {e}")
        print("Please check your .env file. See .env.example for required variables.")
        sys.exit(1)

    # Parse check-in time (with fallback to 22:00)
    try:
        checkin_parts = settings.checkin_time.split(":")
        checkin_hour = int(checkin_parts[0])
        checkin_minute = int(checkin_parts[1])
        if not (0 <= checkin_hour <= 23 and 0 <= checkin_minute <= 59):
            raise ValueError("Out of range")
    except (ValueError, IndexError) as e:
        logger.warning("Invalid CHECKIN_TIME '%s': %s — defaulting to 22:00",
                        settings.checkin_time, e)
        checkin_hour, checkin_minute = 22, 0

    # Build application
    app = ApplicationBuilder().token(settings.telegram_bot_token).build()

    # Check for interrupted session on startup
    recovery = _load_recovery_state()
    if recovery:
        note_name = recovery.get("session_data", {}).get("note_name", "unknown")
        logger.info(
            "Found interrupted session for '%s'. User can /resumequiz to continue.",
            note_name,
        )

    # Register conversation handler (study/revise flow)
    study_conv = build_study_conversation()
    app.add_handler(study_conv)

    # Store reference so the NL router can manually set conversation state
    # when it calls entry-point handlers directly (bypassing normal dispatch)
    app.bot_data["study_conv"] = study_conv

    # Register standalone command handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("model", model_command))
    app.add_handler(CommandHandler("setmax", setmax_command))
    app.add_handler(CommandHandler("notes", notes_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("add", add_command))
    app.add_handler(CommandHandler("pause", pause_command))
    app.add_handler(CommandHandler("resume", resume_command))
    app.add_handler(CommandHandler("mastered", mastered_command))
    app.add_handler(CommandHandler("folder", folder_command))
    app.add_handler(CommandHandler("delete", delete_command))
    app.add_handler(CommandHandler("drill", drill_command))
    app.add_handler(CommandHandler("chart", chart_command))
    app.add_handler(CommandHandler("sleep", sleep_command))
    app.add_handler(CommandHandler("wakeup", wakeup_command))
    app.add_handler(CommandHandler("newchat", newchat_command))

    # Fallback message handler (check-in responses + unknown messages)
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, fallback_message_handler)
    )

    # Global error handler — catches timeouts, network errors, etc.
    app.add_error_handler(error_handler)

    # ── Schedule evening check-in jobs ──
    job_queue = app.job_queue

    # Daily check-in at CHECKIN_TIME
    job_queue.run_daily(
        evening_checkin_job,
        time=time(hour=checkin_hour, minute=checkin_minute),
        name="evening_checkin",
    )

    # Follow-up 1 hour after check-in
    followup_hour = (checkin_hour + 1) % 24
    job_queue.run_daily(
        evening_followup_job,
        time=time(hour=followup_hour, minute=checkin_minute),
        name="evening_followup",
    )

    # Default scheduling 2 hours after check-in
    default_hour = (checkin_hour + 2) % 24
    job_queue.run_daily(
        evening_default_job,
        time=time(hour=default_hour, minute=checkin_minute),
        name="evening_default",
    )

    # Daily constraint cleanup at 6 AM
    job_queue.run_daily(
        constraint_cleanup_job,
        time=time(hour=6, minute=0),
        name="constraint_cleanup",
    )

    # Daily intensive study expiry check at 7 AM
    job_queue.run_daily(
        intensive_expiry_check_job,
        time=time(hour=7, minute=0),
        name="intensive_expiry_check",
    )

    # Hourly proactive scheduler check
    job_queue.run_repeating(
        hourly_scheduler_check,
        interval=3600,   # every hour
        first=60,        # first check 1 min after startup
        name="hourly_scheduler",
    )

    # ── Restore persisted reminders from previous session ──
    restored = 0
    for r in get_pending_reminders():
        try:
            fire_at = datetime.fromisoformat(r["fire_at"])
            delay = (fire_at - datetime.now()).total_seconds()
            if delay <= 0:
                continue

            note_name = r.get("note_name", "")
            msg = r.get("message", "")

            if note_name:
                # Revision reminder
                _r_job_name = r.get("job_name", f"restored_revision_{datetime.now().timestamp()}")
                async def _restored_revision(ctx, _name=note_name, _jname=_r_job_name):
                    s = load_env_settings()
                    safe = messages.escape_md(_name)
                    text = (
                        f"Master, you had set a reminder to revise "
                        f"*{safe}*.\n\n"
                        f"Would you like to start now? "
                        f"Just say yes or use /revise {_name}"
                    )
                    try:
                        await ctx.bot.send_message(
                            chat_id=s.your_telegram_chat_id,
                            text=text, parse_mode="Markdown",
                        )
                    except Exception as e:
                        if "parse" in str(e).lower() or "can't" in str(e).lower():
                            await ctx.bot.send_message(
                                chat_id=s.your_telegram_chat_id,
                                text=text.replace("*", ""),
                            )
                        else:
                            raise
                    add_to_history("assistant", text)
                    # Bug #21 fix: clean fired reminder from persistent store
                    remove_reminder(note_name=_name)

                job_queue.run_once(
                    _restored_revision,
                    when=delay,
                    data={"note_name": note_name},
                    name=_r_job_name,
                )
                restored += 1  # Bug #22 fix: increment inside if/elif
            elif msg:
                # Custom reminder
                _c_job_name = r.get("job_name", f"restored_custom_{datetime.now().timestamp()}")
                async def _restored_custom(ctx, _msg=msg, _jname=_c_job_name):
                    s = load_env_settings()
                    try:
                        await ctx.bot.send_message(
                            chat_id=s.your_telegram_chat_id,
                            text=_msg, parse_mode="Markdown",
                        )
                    except Exception as e:
                        if "parse" in str(e).lower() or "can't" in str(e).lower():
                            await ctx.bot.send_message(
                                chat_id=s.your_telegram_chat_id,
                                text=_msg,
                            )
                        else:
                            raise
                    add_to_history("assistant", f"[Reminder] {_msg}")
                    # Bug #21 fix: clean fired reminder from persistent store
                    remove_reminder(job_name=_jname)

                job_queue.run_once(
                    _restored_custom,
                    when=delay,
                    data={"message": msg},
                    name=_c_job_name,
                )
                restored += 1  # Bug #22 fix: increment inside if/elif
        except Exception as e:
            logger.warning("Failed to restore reminder: %s", e)

    if restored:
        logger.info("Restored %d reminder(s) from previous session.", restored)

    # ── Restore daily plan reminders from scheduler state ──
    try:
        from core.proactive_scheduler import get_daily_plan
        from jobs.reminder_dispatcher import parse_time as _pt, _enforce_quiet_hours, send_reminder as _sr
        saved_plan = get_daily_plan()
        plan_restored = 0
        if saved_plan and saved_plan.get("date") == date.today().isoformat():
            pending_slots = [
                s for s in saved_plan.get("slots", [])
                if s["status"] == "pending" and s.get("time")
            ]
            for s in pending_slots:
                parsed = _pt(s["time"])
                if parsed is None:
                    continue
                h, m = _enforce_quiet_hours(*parsed)
                run_at = datetime(
                    date.today().year, date.today().month, date.today().day, h, m
                )
                delay = (run_at - datetime.now()).total_seconds()
                if delay <= 0:
                    continue
                job_queue.run_once(
                    _sr,
                    when=delay,
                    data={"note_name": s["note_name"]},
                    name=f"reminder_{s['note_name']}_{s['time']}",
                )
                plan_restored += 1
            if plan_restored:
                logger.info(
                    "Restored %d daily plan reminder(s) from saved state.",
                    plan_restored,
                )
    except Exception as e:
        logger.warning("Failed to restore daily plan reminders: %s", e)

    logger.info(
        "Bot configured. Check-in at %02d:%02d, follow-up at %02d:%02d, "
        "default at %02d:%02d. Cleanup at 06:00. Intensive check at 07:00. "
        "Hourly scheduler active.",
        checkin_hour, checkin_minute,
        followup_hour, checkin_minute,
        default_hour, checkin_minute,
    )
    logger.info("Starting polling...")

    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
