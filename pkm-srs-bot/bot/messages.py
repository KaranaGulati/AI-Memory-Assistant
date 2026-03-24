"""
Hardcoded message templates for the bot.
These don't require LLM calls — consistent tone and instant delivery.
"""

import re as _re


def escape_md(text: str) -> str:
    """Escape Telegram MarkdownV1 special characters in user-controlled strings.
    Handles: * _ ` [ ]
    """
    # Bug #17 fix: also escape ] to prevent broken markdown links
    return _re.sub(r'([*_`\[\]])', r'\\\1', text)


def _safe_msg(text: str, max_len: int = 4000) -> list[str]:
    """Split a message into chunks that fit within Telegram's 4096-char limit.
    Code-block-aware: properly closes/reopens ``` blocks across chunks.
    Markdown-aware: ensures *bold* and _italic_ markers are balanced."""
    if len(text) <= max_len:
        return [text]
    chunks = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        # Find a newline to split at
        split_at = text.rfind('\n', 0, max_len)
        if split_at == -1:
            split_at = max_len
        chunk = text[:split_at]
        rest = text[split_at:].lstrip('\n')

        # Check if we're inside a code block (triple backtick).
        # Odd count of ``` means the block is unclosed.
        code_block_count = chunk.count('```')
        if code_block_count % 2 == 1:
            # Close code block in this chunk, reopen in next
            chunk += '\n```'
            rest = '```\n' + rest
        else:
            # Not in code block — handle inline Markdown markers
            for marker in ('*', '_', '`'):
                count = 0
                for i, c in enumerate(chunk):
                    if c == marker and (i == 0 or chunk[i - 1] != '\\'):
                        count += 1
                if count % 2 == 1:
                    chunk += marker
                    rest = marker + rest

        if chunk.strip():  # L6 fix: skip empty chunks
            chunks.append(chunk)
        text = rest
    return chunks if chunks else [text]  # safety: never return empty list


def _build_table_messages(
    title: str, header: str, sep: str, rows: list[str], max_len: int = 4000,
) -> list[str]:
    """Build paginated table messages that fit within Telegram's limit.

    Each page gets its own code block with the header repeated so every
    chunk is a self-contained, readable table.
    Returns a list of messages ready to send.
    """
    block_overhead = len("```\n") + len(header) + 1 + len(sep) + 1 + len("\n```")
    first_overhead = len(title) + 2 + block_overhead   # +2 for \n\n
    cont_overhead = len("_(continued)_\n\n") + block_overhead

    messages = []
    current_rows: list[str] = []
    current_len = first_overhead
    is_first = True

    for row in rows:
        row_len = len(row) + 1  # +1 for newline
        if current_len + row_len > max_len and current_rows:
            # Flush current page
            table = f"```\n{header}\n{sep}\n" + "\n".join(current_rows) + "\n```"
            if is_first:
                messages.append(f"{title}\n\n{table}")
                is_first = False
            else:
                messages.append(f"_(continued)_\n\n{table}")
            current_rows = []
            current_len = cont_overhead

        current_rows.append(row)
        current_len += row_len

    # Flush remaining rows
    if current_rows:
        table = f"```\n{header}\n{sep}\n" + "\n".join(current_rows) + "\n```"
        if is_first:
            messages.append(f"{title}\n\n{table}")
        else:
            messages.append(f"_(continued)_\n\n{table}")

    return messages if messages else [title]


# ── Greetings & General ──

WELCOME = (
    "Good day, Master. I am your personal knowledge assistant, "
    "ready to serve you. Use /help to see what I can do for you."
)

HELP_TEXT = (
    "Master, here are the commands at your disposal:\n\n"
    "/studied [Note Name] — Log a study session\n"
    "/revise [Note Name] — Start a revision session\n"
    "/notes — View all tracked notes\n"
    "/notes due — Notes due today\n"
    "/notes overdue — Overdue notes\n"
    "/status [Note Name] — Full history for a note\n"
    "/add [Note Name] — Register a new note\n"
    "/pause [Note Name] — Pause a note\n"
    "/resume [Note Name] — Resume a paused note\n"
    "/mastered [Note Name] — Mark a note as mastered\n"
    "/folder — List intensive study folders\n"
    "/delete [Folder Name] — Remove an intensive study folder\n"
    "/model — View or switch the active LLM model\n"
    "/setmax [N] — Set daily topic limit\n"
    "/newchat — Start a fresh conversation (clears memory)\n"
    "/drill — View weak areas and generate targeted drill questions\n"
    "/chart — View upcoming review schedule chart\n"
    "/chart scores — View score trends over time\n"
    "/resumequiz — Resume an interrupted quiz session\n"
    "/cancel — Cancel current flow\n"
    "/help — Show this message\n\n"
    "Or simply talk to me naturally — no commands needed!\n\n"
    "I am here to serve, Master."
)


# ── Note Matching ──

def note_confirm(note_name: str, score: int) -> str:
    safe_name = escape_md(note_name)
    return (
        f"Master, I believe you are referring to *{safe_name}*. "
        f"Is that correct?"
    )


def note_multiple_matches(matches: list[dict]) -> str:
    lines = ["Master, I found a few possibilities. Which did you mean?\n"]
    for i, m in enumerate(matches, 1):
        safe_name = escape_md(m['name'])
        lines.append(f"  {i}. {safe_name} (match: {m['score']}%)")
    lines.append("\nPlease select using the buttons or reply with the number.")
    return "\n".join(lines)


def note_no_match(query: str) -> str:
    safe_query = escape_md(query)
    return (
        f"Master, I owe you my sincerest apologies. "
        f"I could not find any note matching \"{safe_query}\" in your vault. "
        f"Could you perhaps try a different name, or check if the file exists?"
    )


# ── Study Intake ──

INTAKE_WHEN = (
    "Master, when did you study this note?\n"
    "For example: \"just now\", \"30 minutes ago\", \"earlier today\"."
)

INTAKE_CONFIDENCE = (
    "Master, how confident do you feel about this material?\n\n"
    "• *Low* — Struggled significantly\n"
    "• *Moderate* — Understood the basics but gaps remain\n"
    "• *Good* — Solid understanding with minor uncertainties\n"
    "• *High* — Very confident, could explain it to someone else"
)

INTAKE_WEAK_AREAS = (
    "Master, were there any specific concepts or sections "
    "that felt unclear or difficult? Please describe them freely, "
    "or reply \"none\" if everything felt clear."
)

INTAKE_SIDE_NOTES = (
    "Master, is there anything else you would like me to note? "
    "For example, plans to review specific sections separately, "
    "or any context I should be aware of.\n\n"
    "Reply \"none\" to skip."
)

QUIZ_MODE_SELECT = (
    "Thank you, Master. I have recorded your session details.\n\n"
    "Which quiz mode would you like?\n\n"
    "🎯 *Concept* — Tests deep understanding. Why things work, "
    "how concepts connect, what would happen if things changed. "
    "Won't test definitions or recall.\n\n"
    "📝 *WTW (Word-to-Word)* — Tests recall and precision. Covers "
    "definitions, specific facts, and exact details from your notes.\n\n"
    "🔧 *Application* — Gives you new scenarios you haven't seen "
    "and asks you to apply the concepts, strategies, and rules from "
    "your notes to solve them."
)

INTAKE_COMPLETE = (
    "Shall I start the quiz now, or would you prefer to take it later?"
)

QUIZ_GENERATING = (
    "Very well, Master. Allow me to prepare your quiz questions "
    "— this may take a moment."
)

QUIZ_READY_LATER = (
    "Understood, Master. Whenever you are ready, just press "
    "*Start Quiz* or send me a message."
)


# ── Quiz ──

def quiz_theoretical_intro(total: int) -> str:
    return (
        f"Master, I have prepared {total} theoretical questions for you. "
        f"Please answer each in your own words. Here is the first one."
    )


def quiz_mcq_intro(total: int) -> str:
    return (
        f"Now for the multiple-choice section — {total} questions. "
        f"Please select the best answer using the buttons below."
    )


QUIZ_NEXT = "Very well, Master. Here is the next question."

def quiz_complete(
    theoretical_score: float, mcq_score: float,
    theo_count: int = 0, mcq_count: int = 0,
) -> str:
    # M3 fix: only show scores for question types that were actually asked
    lines = ["Master, your quiz is complete.\n\n📊 *Results:*"]
    if theo_count > 0:
        lines.append(f"  Theoretical: {theoretical_score * 100:.0f}%")
    if mcq_count > 0:
        lines.append(f"  MCQ: {mcq_score * 100:.0f}%")
    if theo_count == 0 and mcq_count == 0:
        lines.append(f"  Theoretical: {theoretical_score * 100:.0f}%")
        lines.append(f"  MCQ: {mcq_score * 100:.0f}%")
    lines.append("\nI shall now determine your next revision date.")
    return "\n".join(lines)


# ── Scheduling ──

def scheduling_result(note_name: str, next_date: str, reasoning: str) -> str:
    safe_name = escape_md(note_name)
    safe_reasoning = escape_md(reasoning)
    return (
        f"Master, I have scheduled your next revision of *{safe_name}* "
        f"for *{next_date}*.\n\n"
        f"_{safe_reasoning}_\n\n"
        f"I shall remind you when the time comes. "
        f"Your session has been saved."
    )


# ── Evening Check-in ──

def evening_checkin(notes_due: list[str]) -> str:
    if not notes_due:
        return (
            "Good evening, Master. You have a clear day tomorrow — "
            "no revisions are due. Rest well, Master."
        )
    note_list = "\n".join(f"  • {n}" for n in notes_due)
    return (
        f"Good evening, Master. I hope your day was productive. "
        f"Tomorrow I have {len(notes_due)} revision(s) lined up for you:\n\n"
        f"{note_list}\n\n"
        f"At what time(s) would you like me to remind you? "
        f"And please do let me know if there are any hours I should avoid."
    )


def evening_followup() -> str:
    return (
        "Master, I hope I'm not disturbing you. I still need your availability "
        "for tomorrow's revisions. If you'd prefer, I can schedule them at "
        "sensible default times and inform you in the morning."
    )


def evening_schedule_confirmed(slots: list[dict]) -> str:
    lines = ["Understood, Master. I have set reminders for:\n"]
    for slot in slots:
        safe_name = escape_md(slot['note_name'])  # M1 fix
        lines.append(f"  {slot['reminder_time']} — {safe_name}")
    lines.append("\nSleep well, Master.")
    return "\n".join(lines)


def evening_default_scheduled(slots: list[dict]) -> str:
    lines = [
        "Good morning, Master. As I did not hear back last night, "
        "I have scheduled your revisions at default times:\n"
    ]
    for slot in slots:
        safe_name = escape_md(slot['note_name'])  # M1 fix
        lines.append(f"  {slot['reminder_time']} — {safe_name}")
    lines.append("\nPlease let me know if you would like me to adjust anything.")
    return "\n".join(lines)


# ── Reminders ──

def revision_reminder(note_name: str) -> str:
    safe = escape_md(note_name)
    return (
        f"Master, it is time for your revision: *{safe}*.\n"
        f"Reply /revise {safe} when you are ready."
    )


# ── Errors & Apologies ──

API_ERROR = (
    "Master, I am deeply sorry for the interruption. "
    "The API returned an error just now. I will retry shortly. "
    "Please don't worry — your session data has been saved."
)

SHEET_WRITE_FAILED = (
    "Master, I owe you my sincerest apologies. "
    "I was unable to save your session to the tracking sheet "
    "despite multiple attempts. I have logged the error and "
    "will try again. Your quiz results are safe in memory."
)

def generic_error(detail: str = "") -> str:
    msg = (
        "Master, I am terribly sorry — something went wrong on my end. "
        "I have logged the issue and will do my best to resolve it."
    )
    if detail:
        safe_detail = escape_md(detail)
        msg += f"\n\nDetail: {safe_detail}"
    return msg


# ── Status & Notes ──

def model_current(model_name: str, fast_model: str = "") -> str:
    msg = f"Master, you are currently using:\n"
    msg += f"  Quality model: `{model_name}`\n"
    if fast_model:
        msg += f"  Fast model: `{fast_model}`\n"
    msg += (
        "\nRecommended OpenRouter models:\n"
        "  • `google/gemini-2.5-flash` — Best value (fast + cheap + smart)\n"
        "  • `openai/gpt-4o` — Premium quality\n"
        "  • `anthropic/claude-sonnet-4` — Alternative top-tier\n\n"
        "To switch quality model: /model [name]\n"
        "To switch fast model: /model fast [name]"
    )
    return msg


def model_switched(new_model: str, tier: str = "quality") -> str:
    if tier == "fast":
        return (
            f"Master, I have switched the fast model to `{new_model}`. "
            f"Routing and classification tasks will use this model."
        )
    return (
        f"Master, I have switched to `{new_model}`. "
        f"All future quiz and evaluation sessions will use this model."
    )


def note_paused(note_name: str) -> str:
    safe = escape_md(note_name)
    return f"Master, I have paused *{safe}*. No reminders will be sent until you resume it."


def note_resumed(note_name: str) -> str:
    safe = escape_md(note_name)
    return f"Master, *{safe}* has been resumed. I shall include it in scheduling."


def note_mastered(note_name: str) -> str:
    safe = escape_md(note_name)
    return (
        f"Master, congratulations. I have marked *{safe}* as mastered. "
        f"It has been removed from active scheduling."
    )


def max_topics_set(n: int) -> str:
    return f"Master, I have set the daily topic limit to *{n}*."


CANCEL = "Understood, Master. The current operation has been cancelled."

UNAUTHORIZED = ""  # Silently ignore unauthorized users


# ── Intensive Study ──

# ── Quiz Discussion ──

QUIZ_DISCUSS_PROMPT = (
    "You may discuss this answer, ask questions about the concept, "
    "or argue for a higher score.\n"
    "Say *Continue* when you're ready for the next question."
)

QUIZ_DISCUSS_PERFECT = (
    "Well done, Master."
)


def quiz_discuss_score_updated(old_score: float, new_score: float) -> str:
    return f"*Score adjusted: {old_score:.0%} → {new_score:.0%}*"


# ── Intensive Study ──

def intensive_exam_expired(folder_name: str) -> str:
    safe = escape_md(folder_name)
    return (
        f"Master, your *{safe}* exam date has passed. "
        f"Should I remove the intensive study flag from this folder? "
        f"I will also mark all notes in it as mastered.\n\n"
        f"Reply 'yes' to confirm, or tell me if the exam was postponed."
    )


# ── Proactive Scheduling Messages ──

def daily_plan_message(slots: list[dict], date_str: str) -> str:
    """Format the daily plan for display."""
    if not slots:
        return "You have no revisions scheduled for today. Enjoy your free time, Master."

    lines = []
    for s in slots:
        name = escape_md(s["note_name"])
        time_str = s.get("time", "")
        status = s.get("status", "pending")
        marker = ""
        if status == "completed":
            marker = " \u2705"
        elif status == "missed":
            marker = " \u274c"
        elif status == "moved":
            marker = " \u27a1\ufe0f"

        if time_str:
            lines.append(f"  {time_str} \u2014 *{name}*{marker}")
        else:
            lines.append(f"  \u2022 *{name}*{marker}")

    has_times = any(s.get("time") for s in slots)
    plan_text = "\n".join(lines)

    if has_times:
        return (
            f"Here is your plan for today ({date_str}):\n\n"
            f"{plan_text}\n\n"
            f"Does this work for you? Tell me your availability and I will adjust."
        )
    else:
        return (
            f"You have {len(slots)} revision(s) for today ({date_str}):\n\n"
            f"{plan_text}\n\n"
            f"When are you available? Tell me your schedule and I will plan them."
        )


def nag_plan_message(due_count: int) -> str:
    """Hourly nag when plan not acknowledged."""
    return (
        f"Master, you have *{due_count}* note(s) pending today. "
        f"I still need to know when you are available so I can plan your sessions.\n\n"
        f"Just tell me your schedule and I will handle the rest."
    )


def weekly_schedule_message(week_data: list[dict]) -> str:
    """Format weekly schedule as a monospace table."""
    from datetime import date as _d

    if not week_data:
        return "\U0001f4c5 *Your week ahead:*\n\nNo notes scheduled this week. Enjoy the break, Master."

    # Build day labels and note lists
    rows = []
    for day_info in week_data:
        date_str = day_info["date"]
        notes = day_info.get("notes", [])

        try:
            d = _d.fromisoformat(date_str)
            label = d.strftime("%a %b %d")
        except Exception:
            label = day_info.get("day", "???")[:10]

        note_str = ", ".join(notes) if notes else "\u2014 (clear)"
        rows.append((label, note_str))

    # Determine column widths
    day_w = max(len(r[0]) for r in rows)
    day_w = max(day_w, 3)  # min "Day" header
    note_w = max(len(r[1]) for r in rows)
    note_w = max(note_w, 5)  # min "Notes" header
    note_w = min(note_w, 30)  # cap to avoid overflow

    header = f"{'Day':<{day_w}}  {'Notes':<{note_w}}"
    sep = "\u2500" * len(header)

    table_rows = []
    for label, note_str in rows:
        if len(note_str) > note_w:
            note_str = note_str[:note_w - 1] + "\u2026"
        table_rows.append(f"{label:<{day_w}}  {note_str}")

    table = f"```\n{header}\n{sep}\n" + "\n".join(table_rows) + "\n```"
    return f"\U0001f4c5 *Your week ahead:*\n\n{table}"


def recommend_note_message(note_name: str, reasoning: str) -> str:
    """Smart note recommendation."""
    safe = escape_md(note_name)
    return (
        f"I would recommend *{safe}* \u2014 {reasoning}.\n\n"
        f"Shall I start the revision?"
    )


def sleep_summary_message(completed: int, missed: int, total: int) -> str:
    """End-of-day summary when user goes to sleep."""
    if total == 0:
        return (
            "Goodnight, Master. You had no revisions today. "
            "Rest well \u2014 I will be here when you wake up."
        )

    msg = f"Goodnight, Master. Today you completed *{completed}/{total}* revision(s)."
    if missed > 0:
        msg += f"\nI have auto-rescheduled the {missed} missed one(s) for tomorrow."
    msg += "\nRest well \u2014 I will be here when you wake up."
    return msg


def wake_plan_message(due_count: int, note_names: list[str]) -> str:
    """Morning plan when user wakes up."""
    if due_count == 0:
        return (
            "Good morning, Master! You have a clear day \u2014 "
            "no revisions are due. Enjoy your free time!"
        )

    safe_names = ", ".join(f"*{escape_md(n)}*" for n in note_names[:10])
    return (
        f"Good morning, Master! You have *{due_count}* revision(s) for today:\n\n"
        f"  {safe_names}\n\n"
        f"When are you available? Tell me your schedule and I will plan them."
    )


def missed_note_message(note_name: str, rescheduled_to: str) -> str:
    """Notification when a note is auto-rescheduled."""
    safe = escape_md(note_name)
    return (
        f"*{safe}* was not completed in time. "
        f"I have moved it to {rescheduled_to}."
    )


def upcoming_nudge_message(note_name: str, time_str: str) -> str:
    """Gentle nudge for upcoming slot."""
    safe = escape_md(note_name)
    return f"Heads up \u2014 *{safe}* is coming up at {time_str}."


def sleep_confirmed_message(scheduled_wake: str = "") -> str:
    """Confirmation when user goes to sleep."""
    if scheduled_wake:
        return (
            f"Understood, Master. I will stop all reminders now. "
            f"I will wake you at *{scheduled_wake}* with your daily plan. "
            f"Goodnight!"
        )
    return (
        "Understood, Master. I will stop all reminders now. "
        "Just use /wakeup or tell me when you are up. Goodnight!"
    )
