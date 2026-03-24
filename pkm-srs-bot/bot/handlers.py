"""
All Telegram command and message handlers (outside the conversation flow).
"""

import logging

from telegram import Update
from telegram.ext import ContextTypes

from bot import messages
from bot.messages import _safe_msg, _build_table_messages
from config import (
    load_env_settings,
    load_runtime_config,
    save_runtime_config,
)
from core.note_parser import search_vault
from sheets.reader import (
    get_active_notes,
    get_due_notes,
    get_overdue_notes,
    get_note_history,
)
from sheets.writer import update_note_status, write_session_row
from models.note_record import NoteRecord
from datetime import date, timedelta
from core.retention import estimate_retention

logger = logging.getLogger(__name__)


def _authorized(update: Update) -> bool:
    settings = load_env_settings()
    return update.effective_chat.id == settings.your_telegram_chat_id


# ── /start ──

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(messages.WELCOME, parse_mode="Markdown")


# ── /help ──

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(messages.HELP_TEXT, parse_mode="Markdown")


# ── /model ──

async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args
    config = load_runtime_config()

    if not args:
        await update.message.reply_text(
            messages.model_current(config.active_model, config.fast_model),
            parse_mode="Markdown",
        )
        return

    # /model fast <name> — switch the fast (routing) model
    if args[0].strip().lower() == "fast" and len(args) >= 2:
        new_model = args[1].strip()
        if "/" not in new_model:
            await update.message.reply_text(
                "Master, that does not appear to be a valid model name. "
                "Format: `provider/model-name`.",
                parse_mode="Markdown",
            )
            return
        config.fast_model = new_model
        save_runtime_config(config)
        await update.message.reply_text(
            messages.model_switched(new_model, tier="fast"), parse_mode="Markdown",
        )
        return

    new_model = args[0].strip()

    # Basic validation: must contain a /
    if "/" not in new_model:
        await update.message.reply_text(
            "Master, I owe you my apologies — that does not appear to be a valid "
            "model name. It should be in the format `provider/model-name`.\n\n"
            "The current model remains: `" + config.active_model + "`",
            parse_mode="Markdown",
        )
        return

    config.active_model = new_model
    save_runtime_config(config)
    await update.message.reply_text(
        messages.model_switched(new_model), parse_mode="Markdown",
    )


# ── /setmax ──

async def setmax_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a number. Example: `/setmax 5`",
            parse_mode="Markdown",
        )
        return

    try:
        n = int(args[0])
        if n < 1:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "Master, that does not appear to be a valid number.",
            parse_mode="Markdown",
        )
        return

    config = load_runtime_config()
    config.max_topics_per_day = n
    save_runtime_config(config)
    await update.message.reply_text(
        messages.max_topics_set(n), parse_mode="Markdown",
    )


# ── /notes ──

async def notes_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    settings = load_env_settings()
    args = context.args
    subcommand = args[0].lower() if args else ""

    try:
        if subcommand == "due":
            today = date.today()
            due = get_due_notes(settings.google_sheet_id, today)
            if not due:
                await update.message.reply_text(
                    "Master, no notes are due today.", parse_mode="Markdown",
                )
                return

            name_width = max(len(r.note_name) for r in due)
            name_width = max(name_width, 4)
            name_width = min(name_width, 22)

            header = f"{'Note':<{name_width}} {'Conf':>8}"
            sep = "─" * len(header)
            rows = []
            for r in due:
                name = r.note_name
                if len(name) > name_width:
                    name = name[:name_width - 1] + "…"
                conf = (r.confidence_level or "—")[:8]
                rows.append(f"{name:<{name_width}} {conf:>8}")

            title = f"Master, {len(due)} note(s) due today:"
            for chunk in _build_table_messages(title, header, sep, rows):
                await update.message.reply_text(chunk, parse_mode="Markdown")

        elif subcommand == "overdue":
            overdue = get_overdue_notes(settings.google_sheet_id)
            if not overdue:
                await update.message.reply_text(
                    "Master, no notes are overdue. Well done.", parse_mode="Markdown",
                )
                return

            name_width = max(len(r.note_name) for r in overdue)
            name_width = max(name_width, 4)
            name_width = min(name_width, 22)

            header = f"{'Note':<{name_width}} {'Due':>10}"
            sep = "─" * len(header)
            rows = []
            for r in overdue:
                name = r.note_name
                if len(name) > name_width:
                    name = name[:name_width - 1] + "…"
                due_date = r.next_revision_date.strftime("%b %d") if r.next_revision_date else "—"
                rows.append(f"{name:<{name_width}} {due_date:>10}")

            title = f"Master, {len(overdue)} overdue note(s):"
            for chunk in _build_table_messages(title, header, sep, rows):
                await update.message.reply_text(chunk, parse_mode="Markdown")

        else:
            active = get_active_notes(settings.google_sheet_id)
            if not active:
                await update.message.reply_text(
                    "Master, no notes are currently being tracked. "
                    "Use `/add [Note Name]` to register one.",
                    parse_mode="Markdown",
                )
                return

            # Build table-style output using monospace code block
            # Column widths: Note (dynamic), Next, Conf, #
            name_width = max(len(r.note_name) for r in active)
            name_width = max(name_width, 4)  # minimum "Note" header
            name_width = min(name_width, 22)  # cap to avoid overflow

            header = f"{'Note':<{name_width}} {'Next':>10} {'Conf':>6} {'#':>2}"
            sep = "─" * len(header)
            rows = []
            for r in active:
                name = r.note_name
                if len(name) > name_width:
                    name = name[:name_width - 1] + "…"
                next_rev = r.next_revision_date.strftime("%b %d") if r.next_revision_date else "—"
                conf = (r.confidence_level or "—")[:6]
                sess = str(r.revision_count) if r.revision_count else "0"
                rows.append(f"{name:<{name_width}} {next_rev:>10} {conf:>6} {sess:>2}")

            title = f"Master, your tracked notes ({len(active)}):"
            for chunk in _build_table_messages(title, header, sep, rows):
                await update.message.reply_text(chunk, parse_mode="Markdown")

    except Exception as e:
        logger.error("Notes command failed: %s", e)
        await update.message.reply_text(
            messages.generic_error("Could not load your notes right now. Please try again."), parse_mode="Markdown",
        )


# ── /status ──

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a note name. Example: `/status cognitive load`",
            parse_mode="Markdown",
        )
        return

    query = " ".join(args)
    settings = load_env_settings()
    matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)

    if not matches:
        await update.message.reply_text(messages.note_no_match(query), parse_mode="Markdown")
        return

    note_name = matches[0]["name"]
    safe_name = messages.escape_md(note_name)
    history = get_note_history(settings.google_sheet_id, note_name)

    if not history:
        await update.message.reply_text(
            f"Master, I have no session records for *{safe_name}*.",
            parse_mode="Markdown",
        )
        return

    lines = [f"*{safe_name}* — Session History:\n"]
    for i, r in enumerate(history, 1):
        lines.append(
            f"  {i}. {r.date_studied} | {r.session_type} | "
            f"Conf: {r.confidence_level} | "
            f"Theo: {r.theoretical_score:.0%} | MCQ: {r.mcq_score:.0%}"
        )
    latest = history[-1]
    lines.append(f"\nStatus: *{latest.status}*")
    if latest.next_revision_date:
        lines.append(f"Next revision: *{latest.next_revision_date}*")
    if latest.weak_areas:
        safe_weak = messages.escape_md(latest.weak_areas)
        lines.append(f"Last weak areas: _{safe_weak}_")

    # Retention estimate
    retention = estimate_retention(history)
    if retention["last_reviewed"]:
        ret_pct = retention["retention_pct"]
        stab = retention["stability_days"]
        days_ago = retention["days_since_review"]

        if ret_pct >= 80:
            ret_label = "Strong"
        elif ret_pct >= 60:
            ret_label = "Fading"
        elif ret_pct >= 40:
            ret_label = "Weak"
        else:
            ret_label = "Critical"

        lines.append(f"\nEstimated retention: *{ret_pct:.0f}%* ({ret_label})")
        lines.append(f"Memory stability: *{stab:.1f} days*")
        if days_ago > 0:
            lines.append(f"Last reviewed: {days_ago} day(s) ago")
    else:
        lines.append("\nEstimated retention: *Not yet studied*")

    for chunk in _safe_msg("\n".join(lines)):
        await update.message.reply_text(chunk, parse_mode="Markdown")


# ── /add ──

async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a note name. Example: `/add cognitive load`",
            parse_mode="Markdown",
        )
        return

    query = " ".join(args)
    settings = load_env_settings()
    matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)

    if not matches:
        await update.message.reply_text(messages.note_no_match(query), parse_mode="Markdown")
        return

    note_name = matches[0]["name"]
    safe_name = messages.escape_md(note_name)

    # Check if already tracked
    history = get_note_history(settings.google_sheet_id, note_name)
    if history:
        await update.message.reply_text(
            f"Master, *{safe_name}* is already being tracked. "
            f"Use `/studied {safe_name}` to log a session.",
            parse_mode="Markdown",
        )
        return

    # Check if the note belongs to an intensive study folder
    from core.intensive import is_note_in_intensive_folder, add_note_to_folder, get_intensive_interval
    from datetime import timedelta
    intensive_info = is_note_in_intensive_folder(settings.obsidian_vault_path, note_name)

    if intensive_info and intensive_info["is_intensive"]:
        # Register as Intensive with aggressive first revision
        try:
            exam_date = date.fromisoformat(intensive_info["exam_date"])
            days_left = (exam_date - date.today()).days
        except (ValueError, TypeError):
            days_left = 14  # Fallback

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
        success = write_session_row(settings.google_sheet_id, record)

        if success:
            add_note_to_folder(intensive_info["folder_name"], note_name)
            safe_folder = messages.escape_md(intensive_info['folder_name'])
            await update.message.reply_text(
                f"Master, *{safe_name}* has been added. I see it belongs to the "
                f"*{safe_folder}* intensive study folder "
                f"(exam in {days_left} days).\n\n"
                f"I have scheduled the first revision for *{next_rev.isoformat()}*. "
                f"The aggressive schedule will ensure sufficient retention before your exam.",
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text(messages.SHEET_WRITE_FAILED)
        return

    # Write a normal initial record — auto-schedule first revision for tomorrow
    first_revision = date.today() + timedelta(days=1)
    record = NoteRecord(
        note_name=note_name,
        date_studied=date.today(),
        session_type="Registered",
        confidence_level="—",
        status="Active",
        next_revision_date=first_revision,
    )
    success = write_session_row(settings.google_sheet_id, record)

    if success:
        await update.message.reply_text(
            f"Master, *{safe_name}* has been registered. "
            f"I have scheduled your first revision for *{first_revision.isoformat()}*.\n\n"
            f"Use `/studied {safe_name}` to begin your first session, "
            f"or I shall remind you tomorrow.",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(messages.SHEET_WRITE_FAILED)


# ── /pause, /resume, /mastered ──

async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await _change_status(update, context, "Paused", messages.note_paused)


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    # M4 fix: resume to original status (Intensive notes should stay Intensive)
    args = context.args
    if args:
        query = " ".join(args)
        settings = load_env_settings()
        matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)
        if matches:
            history = get_note_history(settings.google_sheet_id, matches[0]["name"])
            # Find the status before "Paused" in the history
            resume_to = "Active"
            for r in reversed(history):
                if r.status != "Paused":
                    if r.status == "Intensive":
                        resume_to = "Intensive"
                    break
            await _change_status(update, context, resume_to, messages.note_resumed)
            return
    await _change_status(update, context, "Active", messages.note_resumed)


async def mastered_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await _change_status(update, context, "Mastered", messages.note_mastered)


_VALID_TRANSITIONS = {
    "Paused":    ("Active", "Intensive"),    # Can only pause active/intensive notes
    "Active":    ("Paused",),                # Resume only works on paused notes
    "Intensive": ("Paused",),                # M4 fix: Intensive resume from Paused
    "Mastered":  ("Active", "Paused", "Intensive"),  # Can master from any non-mastered state
}


async def _change_status(update, context, new_status, msg_func):
    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please provide a note name.", parse_mode="Markdown",
        )
        return

    query = " ".join(args)
    settings = load_env_settings()
    matches = search_vault(settings.obsidian_vault_path, query, settings.fuzzy_match_threshold)

    if not matches:
        await update.message.reply_text(messages.note_no_match(query), parse_mode="Markdown")
        return

    note_name = matches[0]["name"]

    # Validate state transition (M8 fix)
    from sheets.reader import get_latest_record
    latest = get_latest_record(settings.google_sheet_id, note_name)
    if not latest:  # M7 fix: note exists in vault but isn't tracked in sheet
        await update.message.reply_text(
            f"Master, *{messages.escape_md(note_name)}* is not being tracked yet. "
            f"Use `/add {messages.escape_md(note_name)}` to register it first.",
            parse_mode="Markdown",
        )
        return
    if latest:
        allowed_from = _VALID_TRANSITIONS.get(new_status, ())
        if latest.status not in allowed_from:
            await update.message.reply_text(
                f"Master, *{messages.escape_md(note_name)}* is currently "
                f"*{latest.status}* — it cannot be changed to *{new_status}* "
                f"from this state.",
                parse_mode="Markdown",
            )
            return

    success = update_note_status(settings.google_sheet_id, note_name, new_status)

    if success:
        await update.message.reply_text(msg_func(note_name), parse_mode="Markdown")
    else:
        await update.message.reply_text(
            messages.generic_error("Could not update the note status."),
            parse_mode="Markdown",
        )


# ── /folder ──

async def folder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    from core.intensive import list_intensive_folders
    folders = list_intensive_folders()

    if not folders:
        await update.message.reply_text(
            "Master, you have no intensive study folders registered.\n"
            "Tell me about an upcoming exam and I will set one up for you.",
            parse_mode="Markdown",
        )
        return

    lines = ["Master, your intensive study folders:\n"]
    for f in folders:
        safe_folder = messages.escape_md(f['folder_name'])
        days = f["days_remaining"]
        if days >= 0:
            day_text = f"({days} days left)"
        else:
            day_text = "(exam passed)"
        lines.append(
            f"  • *{safe_folder}* — exam: {f['exam_date']} {day_text}, "
            f"{f['note_count']} notes"
        )
    lines.append("\nUse `/delete [folder name]` to remove one.")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ── /delete ──

async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "Master, please specify a folder name. Example: `/delete SAT`",
            parse_mode="Markdown",
        )
        return

    folder_query = " ".join(args)
    settings = load_env_settings()

    from core.intensive import cleanup_intensive_folder
    result = cleanup_intensive_folder(folder_query, settings.google_sheet_id)

    if result.get("error"):
        await update.message.reply_text(
            f"Master, {messages.escape_md(result['error'])}",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            f"Master, {messages.escape_md(result['message'])}",
            parse_mode="Markdown",
        )


async def sleep_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /sleep — mark user as sleeping, summarize day, stop nagging."""
    if not _authorized(update):
        return

    from core.proactive_scheduler import (
        mark_asleep, get_plan_summary, auto_reschedule_missed,
        check_and_mark_missed_slots, _parse_wake_time,
    )
    from checkin.evening_checkin import reset_checkin_state

    settings = load_env_settings()

    # Bug #23 fix: parse + validate wake time before using it
    wake_time = ""
    if context.args:
        raw_wake = " ".join(context.args)
        parsed = _parse_wake_time(raw_wake)
        if parsed:
            wake_time = raw_wake
        else:
            await update.message.reply_text(
                f"Master, I could not parse '{raw_wake}' as a wake time. "
                f"Try formats like `7am`, `07:00`, or `7:30 PM`.\n"
                f"Going to sleep without a scheduled wake.",
                parse_mode="Markdown",
            )

    # Bug #19 fix: include unscheduled slots when going to sleep
    missed = check_and_mark_missed_slots(include_unscheduled=True)
    for note_name in missed:
        auto_reschedule_missed(settings.google_sheet_id, note_name)

    # Bug #3 fix: cancel all pending APScheduler reminder jobs
    _SLEEP_CANCEL_PREFIXES = ("reminder_", "revision_reminder_")
    for j in context.job_queue.jobs():
        if any(j.name.startswith(p) for p in _SLEEP_CANCEL_PREFIXES):
            j.schedule_removal()

    # Bug #20 fix: reset check-in state
    reset_checkin_state()

    # Get today's summary
    summary = get_plan_summary()

    # Mark asleep
    state = mark_asleep(scheduled_wake_iso=wake_time)
    scheduled = state.get("scheduled_wake", "")

    # Send messages
    await update.message.reply_text(
        messages.sleep_summary_message(
            summary["completed"], summary["missed"], summary["total"],
        ),
        parse_mode="Markdown",
    )
    # Send sleep confirmed
    wake_display = ""
    if scheduled:
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(scheduled)
            wake_display = dt.strftime("%H:%M")
        except Exception:
            wake_display = wake_time

    await update.message.reply_text(
        messages.sleep_confirmed_message(wake_display),
        parse_mode="Markdown",
    )


async def drill_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /drill — show weak areas or start a targeted drill session."""
    if not _authorized(update):
        return

    from core.weak_areas import get_weak_areas_summary

    settings = load_env_settings()
    weak_areas = get_weak_areas_summary(settings.google_sheet_id)

    if not weak_areas:
        await update.message.reply_text(
            "Master, I have not identified any weak areas yet. "
            "Complete a few quiz sessions first, and I shall track your struggles.",
            parse_mode="Markdown",
        )
        return

    # Show top 10 weak areas
    lines = ["Master, here are your recurring weak areas:\n"]
    for i, wa in enumerate(weak_areas[:10], 1):
        notes_str = ", ".join(wa["notes"][:3])
        if len(wa["notes"]) > 3:
            notes_str += f" +{len(wa['notes']) - 3} more"
        lines.append(
            f"  {i}. *{messages.escape_md(wa['area'])}* "
            f"({wa['count']}x) — {notes_str}"
        )

    lines.append(
        "\nTell me which area to drill, e.g. _\"drill me on [area]\"_"
    )

    for chunk in _safe_msg("\n".join(lines)):
        await update.message.reply_text(chunk, parse_mode="Markdown")


async def chart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /chart — send spaced repetition visualization graphs."""
    if not _authorized(update):
        return

    from core.visualize import generate_schedule_chart, generate_score_history_chart

    settings = load_env_settings()
    args = context.args
    subcommand = args[0].lower() if args else "schedule"

    try:
        if subcommand in ("scores", "score", "history"):
            chart = generate_score_history_chart(settings.google_sheet_id)
            if chart is None:
                await update.message.reply_text(
                    "Master, not enough study data yet to generate a score chart. "
                    "Complete a few quiz sessions first.",
                    parse_mode="Markdown",
                )
                return
            await update.message.reply_photo(
                photo=chart,
                caption="Your score trends over time, Master.",
            )
        else:
            chart = generate_schedule_chart(settings.google_sheet_id)
            if chart is None:
                await update.message.reply_text(
                    "Master, no notes are scheduled. "
                    "Use `/add [note]` to start tracking.",
                    parse_mode="Markdown",
                )
                return
            await update.message.reply_photo(
                photo=chart,
                caption="Your upcoming review schedule, Master.",
            )

    except Exception as e:
        logger.error("Chart generation failed: %s", e)
        await update.message.reply_text(
            messages.generic_error("Could not generate the chart right now. Please try again."), parse_mode="Markdown",
        )


async def wakeup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /wakeup — mark user as awake, create daily plan."""
    if not _authorized(update):
        return

    from core.proactive_scheduler import mark_awake, create_daily_plan

    settings = load_env_settings()

    # Mark awake
    mark_awake()

    # Create today's plan
    plan = create_daily_plan(settings.google_sheet_id)
    slots = plan.get("slots", [])

    # Get note names for display
    note_names = [s["note_name"] for s in slots]

    await update.message.reply_text(
        messages.wake_plan_message(len(slots), note_names),
        parse_mode="Markdown",
    )
