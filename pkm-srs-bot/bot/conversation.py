"""
Multi-turn conversation state machine.
Manages the flow: note confirmation → intake → quiz → evaluation → scheduling.
Uses python-telegram-bot's ConversationHandler.
"""

import asyncio
import json as _json
import logging
import time as _time
from datetime import date, datetime
from pathlib import Path

from telegram import Update, InlineKeyboardMarkup
from telegram.error import TimedOut, NetworkError
from telegram.ext import (
    ContextTypes,
    ConversationHandler,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

from bot import messages, keyboards
from core.note_parser import search_vault, parse_note, note_content_for_llm
from core.question_gen import generate_questions
from core.evaluator import evaluate_answer, evaluate_mcq, judge_discussion
from core.scheduler import determine_next_revision_date
from sheets.reader import get_note_history
from sheets.writer import write_session_row, write_session_row_async
from models.session import SessionData, QuestionResult
from models.note_record import NoteRecord
from config import load_env_settings, load_runtime_config
from core.nl_router import add_to_history

logger = logging.getLogger(__name__)

# Conversation states
(
    CONFIRM_NOTE,
    SELECT_NOTE,
    INTAKE_WHEN,
    INTAKE_CONFIDENCE,
    INTAKE_WEAK_AREAS,
    INTAKE_SIDE_NOTES,
    QUIZ_THEORETICAL,
    QUIZ_MCQ,
    CHECKIN_AVAILABILITY,
    QUIZ_READY,
    QUIZ_MODE,
    QUIZ_DISCUSS,
) = range(12)


def _authorized(update: Update) -> bool:
    """Check if the user is the authorized Master."""
    settings = load_env_settings()
    chat_id = update.effective_chat.id
    return chat_id == settings.your_telegram_chat_id


async def _send(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None):
    """Send message, supporting both message and callback_query contexts.
    Falls back to plain text if Markdown parsing fails."""
    target = update.callback_query.message if update.callback_query else update.message
    if update.callback_query:
        try:
            await update.callback_query.answer()  # M1 fix: may already be answered
        except Exception:
            pass
    try:
        await target.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    except Exception as e:
        if "parse" in str(e).lower() or "can't" in str(e).lower():
            logger.warning("Markdown send failed, retrying as plain text: %s", e)
            await target.reply_text(text, reply_markup=reply_markup)
        else:
            raise


async def _retry_send(message, text: str, retries: int = 3, **kwargs):
    """Send a message with automatic retry on timeout/network errors.
    Falls back to plain text if Markdown parsing fails."""
    for attempt in range(retries):
        try:
            return await message.reply_text(text, **kwargs)
        except (TimedOut, NetworkError) as e:
            if attempt < retries - 1:
                wait = 2 ** attempt  # 1s, 2s, 4s
                logger.warning("Send failed (attempt %d/%d): %s — retrying in %ds",
                               attempt + 1, retries, e, wait)
                await asyncio.sleep(wait)
            else:
                logger.error("Send failed after %d attempts: %s", retries, e)
                raise
        except Exception as e:
            # Markdown parse errors — retry without parse_mode
            if "parse" in str(e).lower() or "can't" in str(e).lower():
                logger.warning("Markdown parse failed, retrying as plain text: %s", e)
                clean_kwargs = {k: v for k, v in kwargs.items() if k != "parse_mode"}
                return await message.reply_text(text, **clean_kwargs)
            raise


# ── Session Recovery (crash-safe persistence) ──

_RECOVERY_FILE = Path(__file__).resolve().parent.parent / "data" / "session_recovery.json"


def _save_recovery_state(context, current_state: int):
    """Persist session + quiz indices to disk for crash recovery."""
    try:
        session: SessionData = context.user_data.get("session")
        if session is None:
            return
        state = {
            "session_data": session.model_dump(mode="json"),
            "current_state": current_state,
            "theo_idx": context.user_data.get("theo_idx", 0),
            "mcq_idx": context.user_data.get("mcq_idx", 0),
            "note_text": context.user_data.get("note_text", ""),
            "saved_at": datetime.now().isoformat(),
        }
        # Persist discussion context so QUIZ_DISCUSS state can be restored
        if current_state == QUIZ_DISCUSS or context.user_data.get("discuss_phase"):
            state["discuss_phase"] = context.user_data.get("discuss_phase", "")
            state["discuss_question"] = context.user_data.get("discuss_question", {})
            state["discuss_user_answer"] = context.user_data.get("discuss_user_answer", "")
            state["discuss_score"] = context.user_data.get("discuss_score", 0.0)
            state["discuss_feedback"] = context.user_data.get("discuss_feedback", "")
        _RECOVERY_FILE.parent.mkdir(parents=True, exist_ok=True)
        _RECOVERY_FILE.write_text(
            _json.dumps(state, indent=2, default=str), encoding="utf-8",
        )
    except Exception as e:
        logger.warning("Recovery state save failed: %s", e)


def _load_recovery_state() -> dict | None:
    """Load recovery state from disk. Returns None if not found or expired (>24h)."""
    try:
        if not _RECOVERY_FILE.exists():
            return None
        data = _json.loads(_RECOVERY_FILE.read_text(encoding="utf-8"))
        saved = datetime.fromisoformat(data.get("saved_at", ""))
        if (datetime.now() - saved).total_seconds() > 86400:
            _clear_recovery_state()
            return None
        return data
    except Exception as e:
        logger.warning("Recovery state load failed: %s", e)
        return None


def _clear_recovery_state():
    """Delete recovery file after session completes or is cancelled."""
    try:
        if _RECOVERY_FILE.exists():
            _RECOVERY_FILE.unlink()
    except Exception:
        pass


def _cancel_note_reminders(context, note_name: str):
    """Cancel pending revision/custom reminders for a note — only if firing soon.

    Only cancels reminders scheduled within the next 2 hours. Future reminders
    (e.g. set for tomorrow) are left intact since the user may still want them.
    """
    CANCEL_WINDOW_SECS = 2 * 3600  # 2 hours
    now = datetime.now()
    cancelled = 0
    kept_future = 0

    for job in context.job_queue.jobs():
        is_match = False
        # H2 fix: also check "reminder_" prefix (used by schedule_reminders)
        if job.name.startswith("revision_reminder_") or job.name.startswith("reminder_"):
            if job.data and job.data.get("note_name", "").lower() == note_name.lower():
                is_match = True
            # Bug #8 fix: exact matching for reminder_ jobs (not substring)
            # Parse note name from "reminder_{note_name}_{HH:MM}" format
            elif job.name.startswith("reminder_"):
                import re as _re_cancel
                job_suffix = job.name[len("reminder_"):]
                # Remove trailing _HH:MM time portion
                job_note = _re_cancel.sub(r'_\d{1,2}:\d{2}$', '', job_suffix)
                if job_note.lower() == note_name.lower():
                    is_match = True

        if not is_match:
            continue

        # Check how far away the reminder is
        if hasattr(job, "next_run_time") and job.next_run_time is not None:
            try:
                run_time = job.next_run_time
                # Handle tz-aware vs naive comparison
                if run_time.tzinfo is not None:
                    now_tz = now.astimezone(run_time.tzinfo)
                    delta = (run_time - now_tz).total_seconds()
                else:
                    delta = (run_time - now).total_seconds()
                if delta > CANCEL_WINDOW_SECS:
                    kept_future += 1
                    continue  # Too far in the future — leave it
            except Exception:
                pass  # Can't determine — cancel it to be safe

        job.schedule_removal()
        cancelled += 1

    if cancelled:
        logger.info("Cancelled %d imminent reminder(s) for '%s'", cancelled, note_name)
    if kept_future:
        logger.info("Kept %d future reminder(s) for '%s' (>2h away)", kept_future, note_name)


# ── Entry Point: /studied ──

async def _warn_if_session_active(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Check if a session is already active. If so, warn and save recovery.
    Returns True if there IS an active session (caller should abort)."""
    session = context.user_data.get("session")
    if session and session.question_results:
        # There's an active quiz with answered questions — save it first
        _save_recovery_state(context, QUIZ_THEORETICAL)
        await update.message.reply_text(
            f"Master, you have an ongoing quiz for *{session.note_name}* "
            f"({len(session.question_results)} answer(s) recorded). "
            f"I have saved your progress — you can /resumequiz later.\n\n"
            f"Starting the new session now.",
            parse_mode="Markdown",
        )
    # Bug #25 fix: return True when there IS an active session
    return bool(session and session.question_results)


async def studied_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle /studied [note name]."""
    if not _authorized(update):
        return ConversationHandler.END

    await _warn_if_session_active(update, context)

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a note name. Example: `/studied cognitive load`",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    query = " ".join(args)
    settings = load_env_settings()
    matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)

    if not matches:
        await update.message.reply_text(messages.note_no_match(query), parse_mode="Markdown")
        return ConversationHandler.END

    context.user_data["session_type"] = "Study"
    context.user_data["matches"] = matches

    if len(matches) == 1 or matches[0]["score"] >= 90:
        # Single strong match — ask for confirmation
        best = matches[0]
        context.user_data["pending_note"] = best
        await update.message.reply_text(
            messages.note_confirm(best["name"], best["score"]),
            parse_mode="Markdown",
            reply_markup=keyboards.confirm_keyboard(),
        )
        return CONFIRM_NOTE
    else:
        # Multiple matches — show selection
        top = matches[:5]
        context.user_data["top_matches"] = top
        await update.message.reply_text(
            messages.note_multiple_matches(top),
            reply_markup=keyboards.note_selection_keyboard(top),
        )
        return SELECT_NOTE


# ── Entry Point: /revise ──

async def revise_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle /revise [note name]."""
    if not _authorized(update):
        return ConversationHandler.END

    await _warn_if_session_active(update, context)

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a note name. Example: `/revise cognitive load`",
            parse_mode="Markdown",
        )
        return ConversationHandler.END

    query = " ".join(args)
    settings = load_env_settings()
    matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)

    if not matches:
        await update.message.reply_text(messages.note_no_match(query), parse_mode="Markdown")
        return ConversationHandler.END

    context.user_data["session_type"] = "Revision"
    context.user_data["matches"] = matches

    if len(matches) == 1 or matches[0]["score"] >= 90:
        best = matches[0]
        context.user_data["pending_note"] = best
        await update.message.reply_text(
            messages.note_confirm(best["name"], best["score"]),
            parse_mode="Markdown",
            reply_markup=keyboards.confirm_keyboard(),
        )
        return CONFIRM_NOTE
    else:
        top = matches[:5]
        context.user_data["top_matches"] = top
        await update.message.reply_text(
            messages.note_multiple_matches(top),
            reply_markup=keyboards.note_selection_keyboard(top),
        )
        return SELECT_NOTE


# ── Note Confirmation ──

async def confirm_note_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "confirm_yes":
        note = context.user_data.get("pending_note")
        if note is None:
            try:
                await query.message.edit_text(
                    "Master, this button has expired. Please start again with /studied or /revise."
                )
            except Exception:
                pass
            return ConversationHandler.END
        return await _start_intake(update, context, note)
    else:
        try:
            await query.message.edit_text(
                "Master, shall I search again? Please send the correct name."
            )
        except Exception:
            pass
        return ConversationHandler.END


async def select_note_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data.startswith("select_note_"):
        # H3 fix: guard against non-numeric callback data
        try:
            idx = int(query.data.replace("select_note_", "")) - 1
        except (ValueError, TypeError):
            try:
                await query.message.edit_text(messages.generic_error("Invalid selection."))
            except Exception:
                pass
            return ConversationHandler.END
        top = context.user_data.get("top_matches", [])
        if 0 <= idx < len(top):
            note = top[idx]
            context.user_data["pending_note"] = note
            return await _start_intake(update, context, note)

    try:
        await query.message.edit_text(messages.generic_error("Invalid selection."))
    except Exception:
        pass
    return ConversationHandler.END


# ── Text Fallbacks for Button-only States (M12 fix) ──

async def _confirm_note_text_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input in CONFIRM_NOTE state (when user types instead of pressing buttons)."""
    text = update.message.text.strip().lower()
    if text in ("yes", "y", "yeah", "yep", "correct", "that's it", "thats it"):
        note = context.user_data.get("pending_note")
        if note is None:
            await update.message.reply_text(
                "Master, this session has expired. Please start again with /studied or /revise."
            )
            return ConversationHandler.END
        return await _start_intake(update, context, note)
    elif text in ("no", "n", "nope", "wrong", "not that"):
        await update.message.reply_text(
            "Master, shall I search again? Please send the correct name."
        )
        return ConversationHandler.END
    else:
        await update.message.reply_text(
            "Master, please reply *yes* or *no* (or use the buttons above).",
            parse_mode="Markdown",
            reply_markup=keyboards.confirm_keyboard(),
        )
        return CONFIRM_NOTE


async def _select_note_text_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input in SELECT_NOTE state (when user types a number)."""
    text = update.message.text.strip()
    top = context.user_data.get("top_matches", [])
    try:
        idx = int(text) - 1
        if 0 <= idx < len(top):
            note = top[idx]
            context.user_data["pending_note"] = note
            return await _start_intake(update, context, note)
    except ValueError:
        pass
    await update.message.reply_text(
        f"Master, please reply with a number from 1 to {len(top)} "
        f"(or use the buttons above).",
        reply_markup=keyboards.note_selection_keyboard(top),
    )
    return SELECT_NOTE


async def _intake_confidence_text_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input in INTAKE_CONFIDENCE state."""
    text = update.message.text.strip().lower()
    session: SessionData = context.user_data.get("session")
    if session is None:
        await update.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    confidence_map = {
        "low": "Low", "1": "Low",
        "moderate": "Moderate", "medium": "Moderate", "2": "Moderate",
        "good": "Good", "3": "Good",
        "high": "High", "4": "High",
    }
    level = confidence_map.get(text)
    if level:
        session.confidence_level = level
        await update.message.reply_text(messages.INTAKE_WEAK_AREAS, parse_mode="Markdown")
        return INTAKE_WEAK_AREAS
    else:
        await update.message.reply_text(
            "Master, please select *Low*, *Moderate*, *Good*, or *High* "
            "(or use the buttons above).",
            parse_mode="Markdown",
            reply_markup=keyboards.confidence_keyboard(),
        )
        return INTAKE_CONFIDENCE


# ── Intake Flow ──

async def _start_intake(update: Update, context: ContextTypes.DEFAULT_TYPE, note: dict) -> int:
    """Initialize session and start intake questions."""
    # Cancel any pending reminders for this note
    _cancel_note_reminders(context, note["name"])

    parsed = parse_note(note["path"])

    # H1 fix: inherit the note's current status so Intensive notes stay Intensive
    settings = load_env_settings()
    note_history = get_note_history(settings.google_sheet_id, note["name"])
    inherited_status = "Active"
    if note_history:
        last_status = note_history[-1].status
        if last_status in ("Active", "Intensive"):
            inherited_status = last_status

    session = SessionData(
        note_name=note["name"],
        note_file_path=note["path"],
        session_type=context.user_data.get("session_type", "Study"),
        status=inherited_status,  # H1 fix: preserve Intensive status
        note_content=parsed,
    )
    context.user_data["session"] = session
    context.user_data["note_text"] = note_content_for_llm(parsed)

    add_to_history("assistant", f"[Started {session.session_type.lower()} session for {note['name']}]")
    await _send(update, context, messages.INTAKE_WHEN)
    return INTAKE_WHEN


async def intake_when(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        await update.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    session.when_studied = update.message.text.strip()

    await update.message.reply_text(
        messages.INTAKE_CONFIDENCE,
        parse_mode="Markdown",
        reply_markup=keyboards.confidence_keyboard(),
    )
    return INTAKE_CONFIDENCE


async def intake_confidence_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    level = query.data.replace("confidence_", "")
    # M5 fix: validate against allowed values
    if level not in ("Low", "Moderate", "Good", "High"):
        level = "Moderate"
    session: SessionData = context.user_data.get("session")
    if session is None:
        await query.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    session.confidence_level = level

    await query.message.reply_text(messages.INTAKE_WEAK_AREAS, parse_mode="Markdown")
    return INTAKE_WEAK_AREAS


async def intake_weak_areas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        await update.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    text = update.message.text.strip()
    session.weak_areas = "" if text.lower() == "none" else text

    await update.message.reply_text(messages.INTAKE_SIDE_NOTES, parse_mode="Markdown")
    return INTAKE_SIDE_NOTES


async def intake_side_notes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        await update.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    text = update.message.text.strip()
    session.side_notes = "" if text.lower() == "none" else text

    # Ask which quiz mode Master wants
    await update.message.reply_text(
        messages.QUIZ_MODE_SELECT,
        parse_mode="Markdown",
        reply_markup=keyboards.quiz_mode_keyboard(),
    )
    return QUIZ_MODE


# ── Quiz Mode Selection ──

async def quiz_mode_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle Concept / WTW / Application button press."""
    query = update.callback_query
    await query.answer()

    mode = query.data.replace("quiz_mode_", "")  # "concept", "wtw", or "application"
    # M5 fix: validate against allowed values
    if mode not in ("concept", "wtw", "application"):
        mode = "wtw"
    session: SessionData = context.user_data.get("session")
    if session is None:
        await query.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    session.quiz_mode = mode

    mode_labels = {"concept": "🎯 Concept", "wtw": "📝 WTW", "application": "🔧 Application"}
    mode_label = mode_labels.get(mode, "📝 WTW")
    await _retry_send(
        query.message,
        f"*{mode_label}* mode selected.\n\n{messages.INTAKE_COMPLETE}",
        parse_mode="Markdown",
        reply_markup=keyboards.quiz_ready_keyboard(),
    )
    return QUIZ_READY


async def quiz_mode_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text-based quiz mode selection."""
    text = update.message.text.strip().lower()
    session: SessionData = context.user_data.get("session")
    if session is None:
        await update.message.reply_text(
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    if any(w in text for w in ("concept", "understanding", "deep", "why")):
        session.quiz_mode = "concept"
        mode_label = "🎯 Concept"
    elif any(w in text for w in ("application", "apply", "scenario", "practice", "use")):
        session.quiz_mode = "application"
        mode_label = "🔧 Application"
    elif any(w in text for w in ("wtw", "word", "study", "exam", "recall", "fact", "definition")):
        # "study" keyword maps to WTW for backward compat
        session.quiz_mode = "wtw"
        mode_label = "📝 WTW"
    else:
        await _retry_send(
            update.message,
            "Master, please choose *Concept*, *WTW*, or *Application* mode "
            "(or use the buttons above).",
            parse_mode="Markdown",
            reply_markup=keyboards.quiz_mode_keyboard(),
        )
        return QUIZ_MODE

    await _retry_send(
        update.message,
        f"*{mode_label}* mode selected.\n\n{messages.INTAKE_COMPLETE}",
        parse_mode="Markdown",
        reply_markup=keyboards.quiz_ready_keyboard(),
    )
    return QUIZ_READY


# ── Quiz Readiness Gate ──

async def _generate_and_start_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Generate questions and launch the quiz. Shared by quiz-ready handlers."""
    session: SessionData = context.user_data.get("session")
    target = update.callback_query.message if update.callback_query else update.message
    if session is None:
        await _retry_send(target,
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    await _retry_send(target, messages.QUIZ_GENERATING, parse_mode="Markdown")

    # Fix #2: set processing flag during LLM call
    context.user_data["_processing"] = True
    try:
        note_text = context.user_data.get("note_text", "")
        settings = load_env_settings()
        history = get_note_history(settings.google_sheet_id, session.note_name)
        questions = generate_questions(
            note_text, session.note_name,
            parsed_note=session.note_content,
            session_history=history,
            quiz_mode=session.quiz_mode,
        )
        session.theoretical_questions = questions.get("theoretical", [])
        session.mcq_questions = questions.get("mcq", [])

        config = load_runtime_config()
        session.model_used = config.active_model

        context.user_data["theo_idx"] = 0
        context.user_data["mcq_idx"] = 0
        # Fix #1: reset last-processed trackers
        context.user_data["_theo_last_processed"] = -1
        context.user_data["_mcq_last_processed"] = -1
        # Fix #9: create session timestamp for callback validation
        context.user_data["_session_ts"] = str(int(_time.time()))

        # Save initial recovery state after questions are ready
        _save_recovery_state(context, QUIZ_THEORETICAL)

        if session.theoretical_questions:
            total = len(session.theoretical_questions)
            await _retry_send(
                target,
                messages.quiz_theoretical_intro(total), parse_mode="Markdown",
            )
            q = session.theoretical_questions[0]
            q_text = messages.escape_md(q.get('question', ''))
            await _retry_send(target, f"*Q1:* {q_text}", parse_mode="Markdown")
            return QUIZ_THEORETICAL
        elif session.mcq_questions:
            return await _start_mcq(update, context)
        else:
            await _retry_send(
                target,
                "Master, I was unable to generate questions. Let me still log your session.",
            )
            return await _finish_session(update, context)

    except Exception as e:
        logger.error("Question generation failed: %s", e)
        # Bug #1 fix: Save recovery state so intake data isn't lost
        _save_recovery_state(context, QUIZ_READY)
        await _retry_send(
            target,
            "Master, question generation failed. Your session data has been saved.\n"
            "You can retry with /resumequiz or start fresh with /studied.",
        )
        # Bug #26 fix: don't clear session — it's saved in recovery state
        return ConversationHandler.END
    finally:
        context.user_data["_processing"] = False  # Fix #2: always clear


async def quiz_ready_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle Start Quiz / Not Yet button press."""
    query = update.callback_query
    await query.answer()

    choice = query.data.replace("quiz_ready_", "")

    if choice == "yes":
        return await _generate_and_start_quiz(update, context)
    else:
        # "Not yet" — edit existing message instead of sending new one
        try:
            await query.message.edit_text(
                messages.QUIZ_READY_LATER,
                parse_mode="Markdown",
                reply_markup=keyboards.quiz_ready_keyboard(),
            )
        except Exception:
            pass  # message not modified is fine
        return QUIZ_READY


async def quiz_ready_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text message in QUIZ_READY state.
    Detects refusal/delay signals; otherwise treats as 'start now'."""
    text = update.message.text.strip().lower()

    _DELAY_SIGNALS = (
        "wait", "not now", "not yet", "hold on", "later", "no",
        "nope", "give me a moment", "in a bit", "hold", "busy",
        "don't start", "not ready", "one moment", "sec", "minute",
    )
    if any(signal in text for signal in _DELAY_SIGNALS):
        await _retry_send(
            update.message, messages.QUIZ_READY_LATER, parse_mode="Markdown",
            reply_markup=keyboards.quiz_ready_keyboard(),
        )
        return QUIZ_READY

    return await _generate_and_start_quiz(update, context)


# ── Quiz Advancement Helper ──

async def _advance_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE, phase: str) -> int:
    """Advance to the next question after the current one is fully resolved (including discussion)."""
    session: SessionData = context.user_data.get("session")
    if session is None:
        target = update.callback_query.message if update.callback_query else update.message
        await _retry_send(target,
            "Master, it seems the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    target = update.callback_query.message if update.callback_query else update.message

    try:
        if phase == "theoretical":
            idx = context.user_data["theo_idx"] + 1
            context.user_data["theo_idx"] = idx
            _save_recovery_state(context, QUIZ_THEORETICAL)

            if idx < len(session.theoretical_questions):
                q = session.theoretical_questions[idx]
                await _retry_send(target, messages.QUIZ_NEXT, parse_mode="Markdown")
                q_text = messages.escape_md(q.get('question', ''))
                await _retry_send(target,
                    f"*Q{idx + 1}:* {q_text}", parse_mode="Markdown")
                return QUIZ_THEORETICAL
            elif session.mcq_questions:
                return await _start_mcq(update, context)
            else:
                return await _finish_session(update, context)

        elif phase == "mcq":
            idx = context.user_data["mcq_idx"] + 1
            context.user_data["mcq_idx"] = idx
            _save_recovery_state(context, QUIZ_MCQ)

            if idx < len(session.mcq_questions):
                q = session.mcq_questions[idx]
                text = _format_mcq_question(q, idx + 1)
                session_ts = context.user_data.get("_session_ts", "")  # Fix #9
                await _retry_send(target, messages.QUIZ_NEXT, parse_mode="Markdown")
                await _retry_send(target,
                    text, parse_mode="Markdown", reply_markup=keyboards.mcq_keyboard(session_ts))
                return QUIZ_MCQ
            else:
                return await _finish_session(update, context)

    except (TimedOut, NetworkError) as e:
        logger.error("Network error advancing quiz: %s", e)
        await asyncio.sleep(3)
        try:
            await _retry_send(target,
                "Master, there was a network hiccup. Continuing your quiz...", retries=2)
            # Return current state — do NOT recurse (avoids infinite recursion)
            return QUIZ_THEORETICAL if phase == "theoretical" else QUIZ_MCQ
        except Exception:
            logger.error("Recovery also failed — keeping conversation alive")
            return QUIZ_THEORETICAL if phase == "theoretical" else QUIZ_MCQ

    return await _finish_session(update, context)


def _enter_discussion(context, phase: str, question: dict, user_answer: str,
                      score: float, feedback: str):
    """Save discussion context into user_data and persist to recovery file."""
    context.user_data["discuss_phase"] = phase
    context.user_data["discuss_question"] = question
    context.user_data["discuss_user_answer"] = user_answer
    context.user_data["discuss_score"] = score
    context.user_data["discuss_feedback"] = feedback
    _save_recovery_state(context, QUIZ_DISCUSS)


# ── Quiz: Discussion ──

_CONTINUE_SIGNALS = {"continue", "okay continue", "ok continue", "next",
                     "move on", "skip", "next question", "go on", "proceed"}


async def quiz_discuss_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle discussion after a non-perfect answer. Master can argue, ask, or continue."""
    text = update.message.text.strip()
    session: SessionData = context.user_data.get("session")
    if session is None:
        await _retry_send(update.message,
            "Master, it seems the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    # Fix #10: check for NL cancel phrases
    cancel_result = await _nl_cancel_fallback(update, context)
    if cancel_result is not None:
        return cancel_result

    phase = context.user_data.get("discuss_phase", "theoretical")

    # Check for continue signal
    if text.lower() in _CONTINUE_SIGNALS:
        return await _advance_quiz(update, context, phase)

    # Master wants to discuss — send to judge (H2 fix: .get() with defaults)
    note_text = context.user_data.get("note_text", "")
    question = context.user_data.get("discuss_question", {})
    user_answer = context.user_data.get("discuss_user_answer", "")
    original_score = context.user_data.get("discuss_score", 0.0)
    original_feedback = context.user_data.get("discuss_feedback", "")

    try:
        result = judge_discussion(
            question=question["question"],
            user_answer=user_answer,
            note_content_text=note_text,
            note_title=session.note_name,
            original_score=original_score,
            original_feedback=original_feedback,
            user_argument=text,
            quiz_mode=session.quiz_mode,
            question_type="theoretical" if phase == "theoretical" else "mcq",
        )

        response_text = result.get("response", "")
        new_score = result.get("new_score", original_score)

        # Scores can only go up
        if new_score < original_score:
            new_score = original_score

        # Update the QuestionResult score if it changed
        if new_score > original_score:
            # Find the last question result for this phase and update it
            for qr in reversed(session.question_results):
                if qr.question_type == ("theoretical" if phase == "theoretical" else "mcq"):
                    qr.score = new_score
                    break
            context.user_data["discuss_score"] = new_score

            # Send score update + response
            score_msg = messages.quiz_discuss_score_updated(original_score, new_score)
            await _retry_send(update.message, score_msg, parse_mode="Markdown")

        # Send judge response (escape LLM-generated text, chunked for length)
        if response_text:
            escaped = messages.escape_md(response_text)
            for chunk in messages._safe_msg(escaped):
                await _retry_send(update.message, chunk, parse_mode="Markdown")

        # Remind they can continue
        await _retry_send(update.message,
            "Say *Continue* when you're ready for the next question.",
            parse_mode="Markdown")

        return QUIZ_DISCUSS

    except Exception as e:
        logger.error("Discussion judge failed: %s", e)
        await _retry_send(update.message,
            "Master, I apologise — I could not process that. "
            "Say *Continue* to move on, or try rephrasing.",
            parse_mode="Markdown")
        return QUIZ_DISCUSS


# ── Quiz: Theoretical ──

async def quiz_theoretical_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        await _retry_send(update.message,
            "Master, it seems the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    # Fix #2: reject input while processing
    if context.user_data.get("_processing"):
        return QUIZ_THEORETICAL

    # Fix #10: check for NL cancel phrases
    cancel_result = await _nl_cancel_fallback(update, context)
    if cancel_result is not None:
        return cancel_result

    idx = context.user_data.get("theo_idx", 0)
    note_text = context.user_data.get("note_text", "")

    # Fix #1: double-tap idempotency guard for theoretical questions
    if idx == context.user_data.get("_theo_last_processed", -1):
        logger.warning("Double-tap theoretical detected for idx=%d — ignoring", idx)
        return QUIZ_THEORETICAL
    context.user_data["_theo_last_processed"] = idx

    # H1 fix: bounds check before indexing
    if idx >= len(session.theoretical_questions):
        return await _advance_quiz(update, context, "theoretical")
    q = session.theoretical_questions[idx]
    user_answer = update.message.text.strip()

    score = 0.0
    feedback = ""

    # Fix #2: set processing flag during LLM eval
    context.user_data["_processing"] = True
    try:
        # Get session history for relative scoring
        settings = load_env_settings()
        history = get_note_history(settings.google_sheet_id, session.note_name)

        result = evaluate_answer(
            q["question"], user_answer, note_text, session.note_name,
            quiz_mode=session.quiz_mode,
            session_history=history,
        )

        score = max(0.0, min(1.0, result.get("score", 0.0)))  # Bug #9 fix: clamp to [0, 1]
        feedback = result.get("feedback", "")

        qr = QuestionResult(
            question_type="theoretical",
            question_text=q["question"],
            user_answer=user_answer,
            score=score,
            feedback=feedback,
            weak_areas=result.get("weak_areas", []),
        )
        session.question_results.append(qr)

        # Send feedback with checklist if available
        feedback_text = f"*Score: {score:.0%}*\n\n"

        checklist = result.get("checklist", [])
        if checklist:
            for item in checklist:
                verdict = item.get("verdict", "missing").lower()
                icon = {"full": "✅", "partial": "⚠️", "missing": "❌", "wrong": "❌"}.get(verdict, "❓")
                point_key = messages.escape_md(item.get("point") or item.get("concept", ""))
                feedback_text += f"{icon} {point_key}\n"
            feedback_text += f"\n{messages.escape_md(feedback)}"
        else:
            feedback_text += messages.escape_md(feedback)

        await _retry_send(update.message, feedback_text, parse_mode="Markdown")

    except Exception as e:
        logger.error("Evaluation failed: %s", e)
        qr = QuestionResult(
            question_type="theoretical",
            question_text=q["question"],
            user_answer=user_answer,
            score=0.0,
            feedback="Evaluation failed — scored as 0.",
            weak_areas=[],
        )
        session.question_results.append(qr)
        try:
            await _retry_send(update.message,
                "Master, I apologise — I could not evaluate that answer. "
                "I have recorded it as unanswered. Let us move on.")
        except Exception:
            pass
    finally:
        context.user_data["_processing"] = False  # Fix #2: always clear

    _save_recovery_state(context, QUIZ_THEORETICAL)

    # If score < 100%, enter discussion mode
    if score < 1.0:
        _enter_discussion(context, "theoretical", q, user_answer, score, feedback)
        await _retry_send(update.message,
            messages.QUIZ_DISCUSS_PROMPT, parse_mode="Markdown")
        return QUIZ_DISCUSS

    # Perfect score — advance immediately
    await _retry_send(update.message, messages.QUIZ_DISCUSS_PERFECT, parse_mode="Markdown")
    return await _advance_quiz(update, context, "theoretical")


# ── Quiz: MCQ ──

async def _start_mcq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        target = update.callback_query.message if update.callback_query else update.message
        await _retry_send(target,
            "Master, the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END
    total = len(session.mcq_questions)
    session_ts = context.user_data.get("_session_ts", "")  # Fix #9

    await _send(update, context, messages.quiz_mcq_intro(total))

    q = session.mcq_questions[0]
    text = _format_mcq_question(q, 1)
    await _send(update, context, text, reply_markup=keyboards.mcq_keyboard(session_ts))
    return QUIZ_MCQ


def _format_mcq_question(q: dict, num: int) -> str:
    options = q.get("options", {})
    q_text = messages.escape_md(q.get('question', ''))
    lines = [f"*Q{num}:* {q_text}\n"]
    for letter in ["A", "B", "C", "D"]:
        if letter in options:
            opt_text = messages.escape_md(options[letter])
            lines.append(f"  *{letter}.* {opt_text}")
    return "\n".join(lines)


async def quiz_mcq_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    session: SessionData = context.user_data.get("session")
    if session is None:
        await _retry_send(query.message,
            "Master, it seems the session was lost. Please start again with /studied or /revise.")
        return ConversationHandler.END

    # Fix #2: reject input while processing
    if context.user_data.get("_processing"):
        return QUIZ_MCQ

    idx = context.user_data.get("mcq_idx", 0)
    note_text = context.user_data.get("note_text", "")

    # Fix #9: validate session timestamp in callback data
    session_ts = context.user_data.get("_session_ts", "")
    raw_data = query.data  # e.g. "mcq_1741234567_A" or legacy "mcq_A"
    if session_ts and not raw_data.startswith(f"mcq_{session_ts}_"):
        logger.warning("Stale MCQ button pressed (expected ts=%s, got data=%s) — ignoring",
                        session_ts, raw_data)
        await _retry_send(query.message,
            "Master, that button belongs to a previous quiz. Please use the current buttons.")
        return QUIZ_MCQ

    # Extract user choice from callback data
    if session_ts:
        user_choice = raw_data.replace(f"mcq_{session_ts}_", "")
    else:
        user_choice = raw_data.replace("mcq_", "")

    # Fix #1: double-tap idempotency guard
    if idx == context.user_data.get("_mcq_last_processed", -1):
        logger.warning("Double-tap MCQ detected for idx=%d — ignoring", idx)
        return QUIZ_MCQ
    context.user_data["_mcq_last_processed"] = idx

    # H1 fix: bounds check before indexing
    if idx >= len(session.mcq_questions):
        return await _advance_quiz(update, context, "mcq")
    q = session.mcq_questions[idx]
    is_correct = False

    # Fix #2: set processing flag during LLM eval
    context.user_data["_processing"] = True
    try:
        result = evaluate_mcq(
            question=q["question"],
            user_choice=user_choice,
            correct_answer=q["correct"],
            options=q.get("options", {}),
            note_content_text=note_text,
            note_title=session.note_name,
        )

        is_correct = result["is_correct"]
        qr = QuestionResult(
            question_type="mcq",
            question_text=q["question"],
            user_answer=user_choice,
            correct_answer=q["correct"],
            score=result["score"],
            feedback=result.get("explanation", ""),
        )
        session.question_results.append(qr)

        icon = "✅" if is_correct else "❌"
        explanation = messages.escape_md(result.get('explanation', ''))
        feedback = (
            f"{icon} {'Correct!' if is_correct else 'Incorrect.'} "
            f"The answer is *{q['correct']}*.\n\n"
            f"{explanation}"
        )
        await _retry_send(query.message, feedback, parse_mode="Markdown")

    except Exception as e:
        logger.error("MCQ evaluation failed: %s", e)
        # Record a zero-score result so the question isn't silently skipped (M10 fix)
        qr = QuestionResult(
            question_type="mcq",
            question_text=q["question"],
            user_answer=user_choice,
            correct_answer=q.get("correct", ""),
            score=0.0,
            feedback="Evaluation failed — scored as 0.",
        )
        session.question_results.append(qr)
        is_correct = False
        try:
            await _retry_send(query.message,
                "Master, I apologise — I could not evaluate that. Let us continue.")
        except Exception:
            pass  # Even retry failed, but keep quiz going
    finally:
        context.user_data["_processing"] = False  # Fix #2: always clear

    _save_recovery_state(context, QUIZ_MCQ)

    # If incorrect, enter discussion mode so Master can argue or ask questions
    if not is_correct:
        _enter_discussion(context, "mcq", q, user_choice, qr.score,
                          qr.feedback)
        await _retry_send(query.message,
            messages.QUIZ_DISCUSS_PROMPT, parse_mode="Markdown")
        return QUIZ_DISCUSS

    # Correct — advance immediately
    return await _advance_quiz(update, context, "mcq")


async def quiz_mcq_text_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text-based MCQ answers (A/B/C/D) instead of buttons."""
    # Fix #2: reject input while processing
    if context.user_data.get("_processing"):
        return QUIZ_MCQ

    # Fix #10: check for NL cancel phrases before treating as MCQ answer
    cancel_result = await _nl_cancel_fallback(update, context)
    if cancel_result is not None:
        return cancel_result

    text = update.message.text.strip().upper()

    # Accept single letter or letter with period/parenthesis: "A", "a", "A.", "A)"
    import re as _re
    m = _re.match(r'^([A-D])[.):\s]?$', text)
    if m:
        choice = m.group(1)
        # Simulate the callback by processing the answer directly
        session: SessionData = context.user_data.get("session")
        if session is None:
            await _retry_send(update.message,
                "Master, it seems the session was lost. Please start again with /studied or /revise.")
            return ConversationHandler.END
        idx = context.user_data.get("mcq_idx", 0)
        note_text = context.user_data.get("note_text", "")

        # Fix #1: double-tap idempotency guard
        if idx == context.user_data.get("_mcq_last_processed", -1):
            logger.warning("Double-tap MCQ text detected for idx=%d — ignoring", idx)
            return QUIZ_MCQ
        context.user_data["_mcq_last_processed"] = idx

        # H1 fix: bounds check before indexing
        if idx >= len(session.mcq_questions):
            return await _advance_quiz(update, context, "mcq")
        q = session.mcq_questions[idx]
        is_correct = False

        # Fix #2: set processing flag during LLM eval
        context.user_data["_processing"] = True
        try:
            result = evaluate_mcq(
                question=q["question"],
                user_choice=choice,
                correct_answer=q["correct"],
                options=q.get("options", {}),
                note_content_text=note_text,
                note_title=session.note_name,
            )

            is_correct = result["is_correct"]
            qr = QuestionResult(
                question_type="mcq",
                question_text=q["question"],
                user_answer=choice,
                correct_answer=q["correct"],
                score=result["score"],
                feedback=result.get("explanation", ""),
            )
            session.question_results.append(qr)

            icon = "✅" if is_correct else "❌"
            explanation = messages.escape_md(result.get('explanation', ''))
            feedback = (
                f"{icon} {'Correct!' if is_correct else 'Incorrect.'} "
                f"The answer is *{q['correct']}*.\n\n"
                f"{explanation}"
            )
            await _retry_send(update.message, feedback, parse_mode="Markdown")

        except Exception as e:
            logger.error("MCQ text evaluation failed: %s", e)
            # Record a zero-score result so the question isn't silently skipped (M10 fix)
            qr = QuestionResult(
                question_type="mcq",
                question_text=q["question"],
                user_answer=choice,
                correct_answer=q.get("correct", ""),
                score=0.0,
                feedback="Evaluation failed — scored as 0.",
            )
            session.question_results.append(qr)
            await _retry_send(update.message,
                "Master, I apologise — I could not evaluate that. Let us continue.")
        finally:
            context.user_data["_processing"] = False  # Fix #2: always clear

        _save_recovery_state(context, QUIZ_MCQ)

        # If incorrect, enter discussion mode
        if not is_correct:
            _enter_discussion(context, "mcq", q, choice, qr.score, qr.feedback)
            await _retry_send(update.message,
                messages.QUIZ_DISCUSS_PROMPT, parse_mode="Markdown")
            return QUIZ_DISCUSS

        # Correct — advance immediately
        return await _advance_quiz(update, context, "mcq")
    else:
        # Not a valid MCQ answer
        await _retry_send(
            update.message,
            "Master, please answer with *A*, *B*, *C*, or *D* "
            "(or use the buttons above).",
            parse_mode="Markdown",
        )
        return QUIZ_MCQ


# ── Session Fallback ──

def _save_session_fallback(session: SessionData):
    """Save session data to local JSON when Google Sheets write fails."""
    try:
        fallback_file = Path(__file__).resolve().parent.parent / "logs" / "failed_sessions.json"
        fallback_file.parent.mkdir(parents=True, exist_ok=True)

        existing = []
        if fallback_file.exists():
            try:
                existing = _json.loads(fallback_file.read_text(encoding="utf-8"))
            except Exception:
                existing = []

        entry = {
            "note_name": session.note_name,
            "date_studied": str(session.date_studied),
            "session_type": session.session_type,
            "confidence_level": session.confidence_level,
            "weak_areas": session.weak_areas,
            "theoretical_score": round(session.theoretical_score, 2),
            "mcq_score": round(session.mcq_score, 2),
            "next_revision_date": str(session.next_revision_date) if session.next_revision_date else "",
            "revision_count": session.revision_count,
            "model_used": session.model_used,
            "side_notes": session.side_notes,
            "saved_at": date.today().isoformat(),
        }
        existing.append(entry)
        # L2 fix: cap fallback file at 100 entries to prevent unbounded growth
        if len(existing) > 100:
            existing = existing[-100:]
        fallback_file.write_text(_json.dumps(existing, indent=2), encoding="utf-8")
        logger.warning("Session saved to local fallback: %s", fallback_file)
    except Exception as e:
        logger.error("Failed to save session fallback: %s", e)


# ── Session Finish ──

async def _finish_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    session: SessionData = context.user_data.get("session")
    if session is None:
        logger.error("_finish_session called but no session in user_data")
        context.user_data.clear()
        return ConversationHandler.END
    settings = load_env_settings()

    # Calculate scores
    theo_results = [r for r in session.question_results if r.question_type == "theoretical"]
    mcq_results = [r for r in session.question_results if r.question_type == "mcq"]

    if theo_results:
        session.theoretical_score = sum(r.score for r in theo_results) / len(theo_results)
    if mcq_results:
        session.mcq_score = sum(r.score for r in mcq_results) / len(mcq_results)

    # Send quiz results (M3 fix: pass question counts so absent types show N/A)
    await _send(
        update, context,
        messages.quiz_complete(
            session.theoretical_score, session.mcq_score,
            theo_count=len(theo_results), mcq_count=len(mcq_results),
        ),
    )

    # Determine next revision date
    try:
        history = get_note_history(settings.google_sheet_id, session.note_name)
        # H5 fix: only count actual study/revision sessions, not Registered/Reschedule
        revision_count = len([
            r for r in history
            if r.session_type in ("Study", "Revision", "Intensive")
        ])

        # L1 fix: if a question type had zero questions, pass the OTHER type's
        # score so the scheduler doesn't see a misleading 0%.
        # If both are empty, scores stay at 0.0 (truly no data).
        sched_theo = session.theoretical_score
        sched_mcq = session.mcq_score
        if not theo_results and mcq_results:
            sched_theo = session.mcq_score  # mirror the MCQ score
        elif not mcq_results and theo_results:
            sched_mcq = session.theoretical_score  # mirror the theo score

        sched_result = determine_next_revision_date(
            note_name=session.note_name,
            session_history=history,
            current_confidence=session.confidence_level,
            weak_areas=session.weak_areas,
            theoretical_score=sched_theo,
            mcq_score=sched_mcq,
            sheet_id=settings.google_sheet_id,
        )

        next_date_str = sched_result.get("next_revision_date", "")
        reasoning = sched_result.get("reasoning", "")
        try:
            session.next_revision_date = date.fromisoformat(next_date_str) if next_date_str else None
        except (ValueError, TypeError):
            logger.warning("Invalid date from scheduler: '%s' — using 7-day fallback", next_date_str)
            from datetime import timedelta
            session.next_revision_date = date.today() + timedelta(days=7)
            next_date_str = session.next_revision_date.isoformat()
        session.revision_count = revision_count + 1

        # Write to Sheet
        record = NoteRecord(
            note_name=session.note_name,
            date_studied=session.date_studied,
            session_type=session.session_type,
            confidence_level=session.confidence_level,
            weak_areas=session.weak_areas,
            theoretical_score=round(session.theoretical_score, 2),
            mcq_score=round(session.mcq_score, 2),
            next_revision_date=session.next_revision_date,
            revision_count=session.revision_count,
            status=session.status,
            model_used=session.model_used,
            notes_field=session.side_notes,
        )

        # Bug #14 fix: use async version to avoid blocking the event loop
        success = await write_session_row_async(settings.google_sheet_id, record)

        if success:
            # Mark slot as completed in the proactive daily plan
            try:
                from core.proactive_scheduler import complete_slot
                complete_slot(session.note_name)
            except Exception:
                pass  # Non-critical; don't block session finishing

            await _send(
                update, context,
                messages.scheduling_result(session.note_name, next_date_str, reasoning),
            )
        else:
            _save_session_fallback(session)
            await _send(update, context, messages.SHEET_WRITE_FAILED)
            await _send(
                update, context,
                messages.scheduling_result(session.note_name, next_date_str, reasoning),
            )

    except Exception as e:
        logger.error("Session finish failed: %s", e)
        _save_session_fallback(session)
        await _send(update, context,
            "Master, there was an error saving your session. "
            "Don't worry — I've saved it locally as a backup.")

    # Add summary to conversation history
    add_to_history(
        "assistant",
        f"[Quiz complete for {session.note_name}: "
        f"theo={session.theoretical_score:.0%}, mcq={session.mcq_score:.0%}, "
        f"next revision: {session.next_revision_date}]",
    )

    # Clean up
    _clear_recovery_state()
    context.user_data.clear()
    return ConversationHandler.END


# ── Cancel ──

# Fix #10: natural language cancel phrases (detected in quiz fallbacks)
_CANCEL_PHRASES = {
    "cancel", "stop", "quit", "exit", "never mind", "nevermind",
    "forget it", "forget about it", "i give up", "end session",
    "stop quiz", "cancel quiz", "i'm done", "im done", "enough",
    "abort", "end", "no more", "stop it",
}


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _clear_recovery_state()
    context.user_data.clear()
    await update.message.reply_text(messages.CANCEL, parse_mode="Markdown")
    return ConversationHandler.END


async def _nl_cancel_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int | None:
    """Fix #10: Check if user typed a natural language cancel phrase.
    Returns ConversationHandler.END if cancelled, None if not a cancel phrase."""
    text = update.message.text.strip().lower()
    if text in _CANCEL_PHRASES:
        _clear_recovery_state()
        context.user_data.clear()
        await update.message.reply_text(
            "Master, I have ended the session. Use /studied or /revise to start again.",
        )
        return ConversationHandler.END
    return None


# ── Conversation Timeout ──

async def _timeout_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Notify user when conversation times out due to inactivity."""
    # Save quiz progress before clearing (M20 fix) — user can /resumequiz later
    session = context.user_data.get("session")
    if session and session.question_results:
        # Detect correct phase: if all theoretical are done, we're in MCQ
        theo_count = len(session.theoretical_questions) if session.theoretical_questions else 0
        theo_idx = context.user_data.get("theo_idx", 0)
        current_state = QUIZ_MCQ if theo_idx >= theo_count else QUIZ_THEORETICAL
        _save_recovery_state(context, current_state)
        logger.info("Saved recovery state before timeout for '%s' (%d answers, state=%d)",
                     session.note_name, len(session.question_results), current_state)
    else:
        _clear_recovery_state()
    context.user_data.clear()
    has_progress = session and session.question_results
    if update and update.effective_chat:
        try:
            if has_progress:
                msg = ("Master, our session has timed out due to inactivity. "
                       "Your quiz progress has been saved — use /resumequiz to continue.")
            else:
                msg = ("Master, our session has timed out due to inactivity. "
                       "Please start again with /studied or /revise when you are ready.")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=msg,
            )
        except Exception:
            pass
    return ConversationHandler.END


# ── Entry Point: /resumequiz (crash recovery) ──

async def resumequiz_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Resume an interrupted quiz from saved recovery state."""
    if not _authorized(update):
        return ConversationHandler.END

    recovery = _load_recovery_state()
    if not recovery:
        await update.message.reply_text(
            "Master, I have no interrupted session on record. "
            "You can start fresh with /studied or /revise.",
        )
        return ConversationHandler.END

    try:
        session = SessionData.model_validate(recovery["session_data"])
        # Backward compat: old recovery files may have "study" — map to "wtw"
        if session.quiz_mode == "study":
            session.quiz_mode = "wtw"
        context.user_data["session"] = session
        context.user_data["theo_idx"] = recovery.get("theo_idx", 0)
        context.user_data["mcq_idx"] = recovery.get("mcq_idx", 0)
        context.user_data["note_text"] = recovery.get("note_text", "")
        # Fix #9 + #1: set fresh session_ts and reset idempotency trackers on resume
        context.user_data["_session_ts"] = str(int(_time.time()))
        context.user_data["_theo_last_processed"] = -1
        context.user_data["_mcq_last_processed"] = -1
        context.user_data["_processing"] = False

        # Restore discussion context if it was saved
        if recovery.get("discuss_phase"):
            context.user_data["discuss_phase"] = recovery["discuss_phase"]
            context.user_data["discuss_question"] = recovery.get("discuss_question", {})
            context.user_data["discuss_user_answer"] = recovery.get("discuss_user_answer", "")
            context.user_data["discuss_score"] = recovery.get("discuss_score", 0.0)
            context.user_data["discuss_feedback"] = recovery.get("discuss_feedback", "")

        current_state = recovery.get("current_state", QUIZ_THEORETICAL)
        answered = len(session.question_results)

        safe_name = messages.escape_md(session.note_name)
        await update.message.reply_text(
            f"Master, I found your interrupted session for *{safe_name}*. "
            f"You had answered {answered} question(s). Resuming now.",
            parse_mode="Markdown",
        )

        # Resume at correct question
        if current_state == QUIZ_THEORETICAL:
            idx = context.user_data["theo_idx"]
            if idx < len(session.theoretical_questions):
                q = session.theoretical_questions[idx]
                q_text = messages.escape_md(q.get('question', ''))
                await _retry_send(
                    update.message,
                    f"*Q{idx + 1}:* {q_text}", parse_mode="Markdown",
                )
                return QUIZ_THEORETICAL
            elif session.mcq_questions:
                return await _start_mcq(update, context)
            else:
                return await _finish_session(update, context)

        elif current_state == QUIZ_MCQ:
            idx = context.user_data["mcq_idx"]
            if idx < len(session.mcq_questions):
                q = session.mcq_questions[idx]
                text = _format_mcq_question(q, idx + 1)
                session_ts = context.user_data.get("_session_ts", "")  # Fix #9
                await _retry_send(
                    update.message,
                    text, parse_mode="Markdown",
                    reply_markup=keyboards.mcq_keyboard(session_ts),
                )
                return QUIZ_MCQ
            else:
                return await _finish_session(update, context)

        elif current_state == QUIZ_DISCUSS:
            # Resume discussion — remind user they can continue or argue
            if context.user_data.get("discuss_phase"):
                await _retry_send(
                    update.message,
                    "You were in a discussion about the last answer.\n"
                    "Say *Continue* to move on, or keep discussing.",
                    parse_mode="Markdown",
                )
                return QUIZ_DISCUSS
            else:
                # Discussion context wasn't saved — fall back to the underlying phase
                theo_count = len(session.theoretical_questions) if session.theoretical_questions else 0
                theo_idx = context.user_data.get("theo_idx", 0)
                if theo_idx < theo_count:
                    q = session.theoretical_questions[theo_idx]
                    q_text = messages.escape_md(q.get('question', ''))
                    await _retry_send(
                        update.message,
                        f"Resuming. *Q{theo_idx + 1}:* {q_text}", parse_mode="Markdown",
                    )
                    return QUIZ_THEORETICAL
                else:
                    mcq_idx = context.user_data.get("mcq_idx", 0)
                    if mcq_idx < len(session.mcq_questions):
                        q = session.mcq_questions[mcq_idx]
                        text = _format_mcq_question(q, mcq_idx + 1)
                        session_ts = context.user_data.get("_session_ts", "")  # Fix #9
                        await _retry_send(
                            update.message, text, parse_mode="Markdown",
                            reply_markup=keyboards.mcq_keyboard(session_ts),
                        )
                        return QUIZ_MCQ
                    else:
                        return await _finish_session(update, context)

        else:
            # Intake or early state — too complex to resume, restart
            _clear_recovery_state()
            await update.message.reply_text(
                "Master, the saved session was in an early stage. "
                "Please start again with /studied or /revise.",
            )
            return ConversationHandler.END

    except Exception as e:
        logger.error("Session recovery failed: %s", e)
        _clear_recovery_state()
        await update.message.reply_text(
            "Master, I could not restore the session. "
            "Please start fresh with /studied or /revise.",
        )
        return ConversationHandler.END


# ── Build ConversationHandler ──

def build_study_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[
            CommandHandler("studied", studied_entry),
            CommandHandler("revise", revise_entry),
            CommandHandler("resumequiz", resumequiz_entry),
        ],
        states={
            CONFIRM_NOTE: [
                CallbackQueryHandler(confirm_note_callback, pattern="^confirm_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, _confirm_note_text_fallback),
            ],
            SELECT_NOTE: [
                CallbackQueryHandler(select_note_callback, pattern="^select_note_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, _select_note_text_fallback),
            ],
            INTAKE_WHEN: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, intake_when),
            ],
            INTAKE_CONFIDENCE: [
                CallbackQueryHandler(intake_confidence_callback, pattern="^confidence_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, _intake_confidence_text_fallback),
            ],
            INTAKE_WEAK_AREAS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, intake_weak_areas),
            ],
            INTAKE_SIDE_NOTES: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, intake_side_notes),
            ],
            QUIZ_MODE: [
                CallbackQueryHandler(quiz_mode_callback, pattern="^quiz_mode_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, quiz_mode_text),
            ],
            QUIZ_READY: [
                CallbackQueryHandler(quiz_ready_callback, pattern="^quiz_ready_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, quiz_ready_text),
            ],
            QUIZ_THEORETICAL: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, quiz_theoretical_answer),
            ],
            QUIZ_MCQ: [
                CallbackQueryHandler(quiz_mcq_callback, pattern="^mcq_"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, quiz_mcq_text_answer),
            ],
            QUIZ_DISCUSS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, quiz_discuss_handler),
            ],
            ConversationHandler.TIMEOUT: [
                MessageHandler(filters.ALL, _timeout_handler),
                CallbackQueryHandler(_timeout_handler),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
        ],
        allow_reentry=True,
        conversation_timeout=1800,  # 30 minutes — auto-expire inactive sessions
    )
