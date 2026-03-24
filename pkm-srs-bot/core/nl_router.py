"""
Natural language router — LLM-powered intent detection from any message.
Also handles generating natural conversational responses.
Includes persistent conversation memory that survives restarts.
"""

import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from config import (
    load_persona,
    load_prompt,
    load_runtime_config,
    load_constraints,
    load_env_settings,
    load_intensive_folders,
)
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt
from sheets.reader import get_due_notes, get_overdue_notes, get_active_notes

logger = logging.getLogger(__name__)

# ── Persistent conversation memory ──
_conversation_history: list[dict] = []
MAX_HISTORY = 10
_HISTORY_FILE = Path(__file__).resolve().parent.parent / "data" / "conversation_history.json"


def _ensure_data_dir():
    """Create data directory if it doesn't exist."""
    _HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)


def _load_history_from_disk():
    """Load conversation history from file on startup."""
    global _conversation_history
    try:
        if _HISTORY_FILE.exists():
            with open(_HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            # L7 fix: validate loaded data is a list
            if not isinstance(data, list):
                logger.warning("Conversation history file has unexpected format, resetting.")
                _conversation_history = []
            else:
                _conversation_history = data
            # Trim if too large
            if len(_conversation_history) > MAX_HISTORY * 2:
                _conversation_history = _conversation_history[-MAX_HISTORY * 2:]
            logger.info("Loaded %d messages from conversation history.", len(_conversation_history))
        else:
            _conversation_history = []
    except Exception as e:
        logger.warning("Could not load conversation history: %s", e)
        _conversation_history = []


def _save_history_to_disk():
    """Persist conversation history to file (Bug #15 fix: atomic write)."""
    try:
        _ensure_data_dir()
        import tempfile
        fd, tmp_path = tempfile.mkstemp(dir=_HISTORY_FILE.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(_conversation_history, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, _HISTORY_FILE)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.warning("Could not save conversation history: %s", e)


# Load history on module import (bot startup)
_ensure_data_dir()
_load_history_from_disk()


def add_to_history(role: str, content: str):
    """Track conversation context and persist to disk."""
    _conversation_history.append({
        "role": role,
        "content": content,
        "timestamp": datetime.now().isoformat(),
    })
    if len(_conversation_history) > MAX_HISTORY * 2:
        _conversation_history[:] = _conversation_history[-MAX_HISTORY * 2:]
    _save_history_to_disk()


def get_history() -> list[dict]:
    return list(_conversation_history)


def clear_history():
    """Clear all conversation history (like starting a new chat)."""
    global _conversation_history
    _conversation_history = []
    _save_history_to_disk()
    logger.info("Conversation history cleared.")


def _needs_conversation_context(message: str) -> bool:
    """
    Check if a message likely references prior conversation context.
    If not, we can skip sending history — saving tokens.
    Uses word-boundary matching to avoid false positives from substrings
    (e.g. "it" inside "cognitive", "ok" inside "book").
    """
    lower = message.lower().strip()

    # Short messages almost always need context
    if len(lower.split()) <= 5:
        return True

    # Affirmative/confirmation words always need context
    affirmatives = [
        "yes", "yeah", "yep", "sure", "ok", "okay", "do it", "go ahead",
        "proceed", "confirmed", "do so", "please do", "alright",
    ]
    for aff in affirmatives:
        if re.search(r'\b' + re.escape(aff) + r'\b', lower):
            return True

    # Pronouns/references that imply context from previous messages
    context_markers = [
        "it", "that", "this", "those", "them", "the one", "first one",
        "second one", "same", "again", "also", "too", "previous",
        "before", "earlier", "last", "what you said", "you mentioned",
        "what about", "and the", "the other", "instead", "rather",
    ]
    for marker in context_markers:
        if re.search(r'\b' + re.escape(marker) + r'\b', lower):
            return True

    return False


def detect_intent(user_message: str) -> dict:
    """
    Send the user's message to the LLM with full context.
    Returns a structured action dict.
    Only includes conversation history when the message seems context-dependent.
    """
    system_prompt = load_prompt("nl_router.txt")
    config = load_runtime_config()
    settings = load_env_settings()
    constraints = load_constraints()

    now = datetime.now()
    today = date.today()
    tomorrow = today + timedelta(days=1)

    # Get current state
    try:
        due_today = get_due_notes(settings.google_sheet_id, today)
        due_tomorrow = get_due_notes(settings.google_sheet_id, tomorrow)
        overdue = get_overdue_notes(settings.google_sheet_id, today)
    except Exception as e:
        logger.warning("Could not fetch notes for NL router: %s", e)
        due_today = []
        due_tomorrow = []
        overdue = []

    # Build context
    due_today_text = ", ".join(r.note_name for r in due_today) if due_today else "None"
    due_tomorrow_text = ", ".join(r.note_name for r in due_tomorrow) if due_tomorrow else "None"
    overdue_text = ", ".join(f"{r.note_name} (due {r.next_revision_date})" for r in overdue) if overdue else "None"
    constraint_text = json.dumps(constraints, indent=2) if constraints else "None"

    # Intensive study folder context
    intensive_folders = load_intensive_folders()
    if intensive_folders:
        intensive_text = ", ".join(
            f"{f['folder_name']} (exam: {f['exam_date']}, {len(f.get('notes', []))} notes)"
            for f in intensive_folders
        )
    else:
        intensive_text = "None"

    # Only include conversation history if the message likely needs context
    # Also filter out stale history entries (>2 hours old)
    history_text = ""
    if _needs_conversation_context(user_message):
        staleness_cutoff = now - timedelta(hours=2)
        # M9 fix: guard against malformed timestamps
        recent = []
        for h in _conversation_history[-6:]:
            try:
                ts = datetime.fromisoformat(h.get("timestamp", now.isoformat()))
            except (ValueError, TypeError):
                ts = now  # treat as fresh if timestamp is malformed
            if ts > staleness_cutoff:
                recent.append(h)
        for h in recent[-4:]:  # Only last 4 that are still fresh
            prefix = "Master" if h["role"] == "user" else "Assistant"
            history_text += f"{prefix}: {h['content']}\n"

    context_prompt = (
        f"Current time: {now.strftime('%Y-%m-%d %H:%M')}\n"
        f"Notes due today: {due_today_text}\n"
        f"Notes due tomorrow: {due_tomorrow_text}\n"
        f"Overdue notes: {overdue_text}\n"
        f"Active constraints: {constraint_text}\n"
        f"Intensive study folders: {intensive_text}\n"
        f"Active model: {config.active_model}\n"
    )

    if history_text:
        context_prompt += f"\nRecent conversation:\n{history_text}\n"

    context_prompt += (
        f"\nMaster's message: {user_message}\n\n"
        f"Detect the intent and return JSON."
    )

    client = get_llm_client()

    raw = ""
    try:
        response = client.chat.completions.create(
            model=config.fast_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(system_prompt)},
                {"role": "user", "content": context_prompt},
            ],
            temperature=0.3,
        )
        raw = (response.choices[0].message.content or "").strip()
        result = parse_llm_json(raw, "NL Router")
        logger.info("NL Router: '%s' → %s", user_message[:50], result.get("action"))
        return result

    except json.JSONDecodeError as e:
        logger.error("NL Router JSON parse failed: %s\nRaw: %s", e, raw[:500])
        return {"action": "unclear", "clarification_question": "I couldn't understand that. Could you rephrase?"}
    except Exception as e:
        logger.error("NL Router failed: %s", e)
        return {"action": "unclear", "clarification_question": "Something went wrong on my end. Could you try again?"}


def resolve_confirmation(what_they_confirmed: str) -> dict:
    """
    When Master confirms something ("yes", "do it", "go ahead"), figure out
    what concrete action to execute based on conversation history.
    Returns a structured action dict (same format as detect_intent).
    """
    config = load_runtime_config()
    settings = load_env_settings()

    # Build conversation context — we ALWAYS need history for confirmations
    # Filter out stale entries (>2 hours old) to avoid acting on old proposals
    now = datetime.now()
    staleness_cutoff = now - timedelta(hours=2)
    history_text = ""
    for h in _conversation_history[-6:]:  # More history for confirmations
        try:
            ts = datetime.fromisoformat(h.get("timestamp", now.isoformat()))
            if ts < staleness_cutoff:
                continue
        except (ValueError, TypeError):
            pass
        prefix = "Master" if h["role"] == "user" else "Assistant"
        history_text += f"{prefix}: {h['content']}\n"

    if not history_text:
        return {
            "action": "unclear",
            "clarification_question": "Master, I'm not sure what you're confirming — could you clarify?",
        }

    system_prompt = (
        "You are the brain of a personal spaced repetition assistant. "
        "Master just confirmed/agreed to something from the previous conversation. "
        "Your job is to figure out EXACTLY what action to execute now.\n\n"
        "Based on the conversation history, determine what Master is saying YES to "
        "and return the appropriate action as JSON.\n\n"
        "POSSIBLE ACTIONS:\n"
        "- {\"action\": \"log_study\", \"note_query\": \"...\"}\n"
        "- {\"action\": \"start_revision\", \"note_query\": \"...\"}\n"
        "- {\"action\": \"manage_note\", \"note_query\": \"...\", \"operation\": \"pause/resume/master\"}\n"
        "- {\"action\": \"switch_model\", \"model_name\": \"...\"}\n"
        "- {\"action\": \"add_constraint\", \"constraint_text\": \"...\", \"expiry_hint\": \"...\"}\n"
        "- {\"action\": \"reschedule\", \"description\": \"...\", \"new_time\": \"...\", \"which_notes\": \"...\"}\n"
        "- {\"action\": \"check_status\", \"query\": \"...\", \"note_query\": \"...\"}\n"
        "- {\"action\": \"custom_reminder\", \"message\": \"...\", \"time_spec\": \"...\", \"delay_minutes\": N}\n"
        "- {\"action\": \"start_intensive\", \"folder_query\": \"...\", \"exam_date_iso\": \"YYYY-MM-DD\", \"confirmed\": true} — if Master confirmed registering an intensive study folder\n"
        "- {\"action\": \"remove_intensive\", \"folder_query\": \"...\"} — if Master confirmed removing an intensive study folder\n"
        "- {\"action\": \"cannot_do\", \"reason\": \"...\"} — if the confirmed action is something the bot cannot actually do\n"
        "- {\"action\": \"casual_chat\", \"response_hint\": \"acknowledgment\"} — if Master is simply acknowledging something already done\n"
        "- {\"action\": \"unclear\", \"clarification_question\": \"...\"} — only if you truly cannot determine what was confirmed\n\n"
        "CRITICAL RULES:\n"
        "1. If the assistant already COMPLETED an action (e.g. 'I have set a reminder', "
        "'I have saved the constraint', 'I have switched to...'), and Master says 'okay', 'yes', "
        "'thanks', 'got it', 'sure', 'alright', etc. — that is just an ACKNOWLEDGMENT, not a "
        "request to repeat the action. Return {\"action\": \"casual_chat\", \"response_hint\": \"acknowledgment\"}.\n"
        "2. Only return an executable action if the assistant OFFERED or PROPOSED something that "
        "has NOT been executed yet (e.g. 'Shall I start the revision?' or 'Would you like me to...').\n"
        "3. If the assistant said it CANNOT do something and Master is insisting, "
        "return {\"action\": \"cannot_do\", \"reason\": \"...\"}.\n"
        "4. If the assistant proposed registering an intensive study folder (e.g. 'Shall I register "
        "the SAT folder for intensive study with exam date 2026-03-15?') and Master confirms, "
        "return start_intensive with the EXACT folder name and exam date from the conversation, "
        "plus \"confirmed\": true. Extract the folder_query and exam_date_iso from the assistant's message.\n\n"
        "Return valid JSON only. No markdown, no explanation."
    )

    context_prompt = (
        f"Recent conversation:\n{history_text}\n"
        f"Master's confirmation context: {what_they_confirmed}\n\n"
        f"What concrete action should be executed? Return JSON."
    )

    client = get_llm_client()

    raw = ""
    try:
        response = client.chat.completions.create(
            model=config.fast_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(system_prompt)},
                {"role": "user", "content": context_prompt},
            ],
            temperature=0.2,
        )
        raw = (response.choices[0].message.content or "").strip()
        result = parse_llm_json(raw, "ConfirmResolve")
        logger.info("Confirmation resolved: '%s' → %s", what_they_confirmed[:50], result.get("action"))
        return result

    except json.JSONDecodeError as e:
        logger.error("Confirmation resolve JSON parse failed: %s\nRaw: %s", e, raw[:500])
        return {"action": "unclear", "clarification_question": "Master, I couldn't quite figure out what to do. Could you tell me again?"}
    except Exception as e:
        logger.error("Confirmation resolve failed: %s", e)
        return {"action": "unclear", "clarification_question": "Something went wrong. Could you rephrase what you'd like me to do?"}


def _get_quick_response(action: dict, action_result: str) -> str | None:
    """Check if the intent can be answered without an LLM call.
    Returns the response string, or None if LLM is needed."""
    intent = action.get("action", "")

    if intent == "add_constraint" and action_result:
        return f"Master, I have noted that down. {action_result}. I shall take this into account for scheduling."

    if intent == "manage_note" and action_result:
        return f"Master, done. {action_result}"

    if intent == "switch_model" and action_result:
        return f"Master, {action_result.lower()} All future queries shall use this model."

    if intent == "cannot_do":
        reason = action.get("reason", "")
        if reason:
            return f"Master, I owe you my sincerest apologies, but {reason.lower()} I hope you understand. Is there anything else I can help with?"
        return "Master, I'm afraid that is beyond my current capabilities. I apologise. Is there something else I can do for you?"

    if intent == "casual_chat":
        mood = action.get("mood", "neutral")
        if mood == "positive":
            return "Thank you, Master. It is always a pleasure to serve you."
        elif mood == "negative":
            return "I am sorry to hear that, Master. Is there anything I can help with?"
        else:
            return "I am here for you, Master. What would you like to do?"

    return None  # Needs LLM


def _build_response_prompt(user_message: str, action: dict, action_result: str) -> tuple:
    """Build the LLM prompt for conversational response generation.
    Returns (llm_messages, config)."""
    intent = action.get("action", "")
    persona = load_persona()
    config = load_runtime_config()

    history_text = ""
    if _needs_conversation_context(user_message):
        for h in _conversation_history[-4:]:
            prefix = "Master" if h["role"] == "user" else "You"
            history_text += f"{prefix}: {h['content']}\n"

    prompt = ""
    if history_text:
        prompt += f"Recent conversation:\n{history_text}\n"

    prompt += (
        f"Master just said: \"{user_message}\"\n\n"
        f"You detected intent: {intent}\n\n"
        f"Action result: {action_result}\n\n"
        f"Now write a natural, conversational response to Master. "
        f"IMPORTANT RULES:\n"
        f"- Be warm, helpful, and concise. Keep it to 2-4 sentences max.\n"
        f"- Don't repeat back their exact words.\n"
        f"- If you took an action, confirm what you did.\n"
        f"- NEVER make up capabilities. Only describe what is listed in your persona.\n"
        f"- You ARE a Telegram bot running on Master's computer.\n"
        f"- If Master asks what you can do, answer based ONLY on the capabilities in your persona."
    )

    llm_messages = [
        {"role": "system", "content": prepare_system_prompt(persona)},
        {"role": "user", "content": prompt},
    ]
    return llm_messages, config


def generate_conversational_response(
    user_message: str,
    action: dict,
    action_result: str = "",
) -> str:
    """
    Generate a natural, conversational response based on the action taken.
    Non-streaming fallback version.
    """
    quick = _get_quick_response(action, action_result)
    if quick is not None:
        return quick

    llm_messages, config = _build_response_prompt(user_message, action, action_result)
    client = get_llm_client()

    try:
        response = client.chat.completions.create(
            model=config.active_model,
            messages=llm_messages,
            temperature=0.7,
        )
        return (response.choices[0].message.content or "").strip()

    except Exception as e:
        logger.error("Response generation failed: %s", e)
        return "Master, I understood your request but had trouble forming a response. I apologise."


async def generate_conversational_response_streaming(
    user_message: str,
    action: dict,
    action_result: str,
    telegram_message,
    placeholder=None,
) -> str:
    """
    Streaming version — sends progressive edits to a Telegram message.
    Falls back to quick response for simple intents (no streaming needed).
    Returns the full response text.
    """
    quick = _get_quick_response(action, action_result)
    if quick is not None:
        return quick

    from bot.streaming import stream_response

    llm_messages, config = _build_response_prompt(user_message, action, action_result)
    client = get_llm_client()

    try:
        return await stream_response(
            telegram_message, client, config.active_model,
            llm_messages, temperature=0.7, placeholder=placeholder,
        )
    except Exception as e:
        logger.error("Streaming response failed: %s", e)
        return "Master, I understood your request but had trouble forming a response. I apologise."
