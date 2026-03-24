"""
LLM call: reasons about the optimal next revision date.
"""

import json
import logging
from datetime import date, timedelta

from config import load_persona, load_prompt, load_runtime_config, load_constraints, load_intensive_folders
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt
from models.note_record import NoteRecord

logger = logging.getLogger(__name__)


def determine_next_revision_date(
    note_name: str,
    session_history: list[NoteRecord],
    current_confidence: str,
    weak_areas: str,
    theoretical_score: float,
    mcq_score: float,
    sheet_id: str,
) -> dict:
    """
    Ask the LLM to determine the next revision date.
    Returns: {"next_revision_date": "YYYY-MM-DD", "reasoning": "..."}
    """
    from sheets.reader import get_daily_load

    persona = load_persona()
    system_prompt = load_prompt("scheduler.txt")
    config = load_runtime_config()
    constraints = load_constraints()

    # M5 fix: filter to actual study sessions — "Registered" rows have no scores
    study_sessions = [
        rec for rec in session_history
        if rec.session_type in ("Study", "Revision", "Intensive")
    ]
    history_text = "No previous sessions." if not study_sessions else ""
    for i, rec in enumerate(study_sessions, 1):
        history_text += (
            f"Session {i}: Date={rec.date_studied}, Type={rec.session_type}, "
            f"Confidence={rec.confidence_level}, Theoretical={rec.theoretical_score}, "
            f"MCQ={rec.mcq_score}, WeakAreas={rec.weak_areas}\n"
        )

    # Check daily load for upcoming days
    today = date.today()
    load_info = ""
    for offset in range(1, 15):
        d = date.fromordinal(today.toordinal() + offset)
        load = get_daily_load(sheet_id, d)
        if load > 0:
            load_info += f"  {d.isoformat()}: {load} note(s) scheduled\n"

    if not load_info:
        load_info = "  No notes scheduled in the next 14 days.\n"

    constraint_text = "None" if not constraints else json.dumps(constraints, indent=2)

    # Check if this note is in an intensive study folder
    intensive_context = ""
    intensive_folders = load_intensive_folders()
    for f in intensive_folders:
        if note_name in f.get("notes", []):
            try:
                exam = date.fromisoformat(f["exam_date"])
                days_left = (exam - today).days
                intensive_context = (
                    f"\n\nINTENSIVE STUDY: This note is part of the '{f['folder_name']}' "
                    f"intensive folder. Exam date: {f['exam_date']} ({days_left} days remaining). "
                    f"USE AGGRESSIVE INTERVALS — do NOT use standard spaced repetition. "
                    f"NEVER schedule past the exam date."
                )
            except (ValueError, TypeError):
                pass
            break

    user_prompt = (
        f"Note: {note_name}\n"
        f"Today's date: {today.isoformat()}\n"
        f"Daily topic limit: {config.max_topics_per_day}\n\n"
        f"Session History:\n{history_text}\n\n"
        f"Current Session:\n"
        f"  Confidence: {current_confidence}\n"
        f"  Theoretical Score: {theoretical_score}\n"
        f"  MCQ Score: {mcq_score}\n"
        f"  Weak Areas: {weak_areas or 'None'}\n\n"
        f"Upcoming Load:\n{load_info}\n"
        f"Active Constraints:\n{constraint_text}"
        f"{intensive_context}\n\n"
        f"Determine the next revision date."
    )

    client = get_llm_client()

    raw = ""
    try:
        response = client.chat.completions.create(
            model=config.fast_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(persona + "\n\n" + system_prompt)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
        )
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ValueError("LLM returned empty content for scheduling")
        result = parse_llm_json(raw, "Scheduler")

        # L8 fix: validate that next_revision_date is present and parseable
        nrd = result.get("next_revision_date", "")
        if nrd:
            try:
                date.fromisoformat(nrd)
            except (ValueError, TypeError):
                logger.warning("LLM returned invalid date '%s' — using 7-day fallback", nrd)
                result["next_revision_date"] = (date.today() + timedelta(days=7)).isoformat()
        else:
            logger.warning("LLM omitted next_revision_date — using 7-day fallback")
            result["next_revision_date"] = (date.today() + timedelta(days=7)).isoformat()

        logger.info(
            "Scheduled next revision for '%s': %s — %s",
            note_name, result.get("next_revision_date"), result.get("reasoning"),
        )
        return result

    except json.JSONDecodeError as e:
        logger.error("Failed to parse scheduler JSON: %s\nRaw: %s", e, raw[:500])
        raise
    except Exception as e:
        logger.error("Scheduling failed for '%s': %s", note_name, e)
        raise
