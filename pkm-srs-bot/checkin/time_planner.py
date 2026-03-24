"""
LLM call: reasons about which note at what time.
"""

import json
import logging
from datetime import datetime

from config import load_persona, load_prompt, load_runtime_config, load_constraints
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt
from models.schedule_plan import DailySchedulePlan, ScheduledSlot

logger = logging.getLogger(__name__)


def plan_daily_schedule(
    due_notes: list[dict],
    availability_text: str,
) -> DailySchedulePlan:
    """
    Ask the LLM to assign reminder times for revisions.
    due_notes: [{"name": "...", "confidence": "...", "weak_areas": "..."}]
    Returns a DailySchedulePlan.
    """
    persona = load_persona()
    system_prompt = load_prompt("time_planner.txt")
    config = load_runtime_config()
    constraints = load_constraints()

    notes_text = "\n".join(
        f"  - {n['name']} (confidence: {n.get('confidence', 'N/A')}, "
        f"weak areas: {n.get('weak_areas', 'none')})"
        for n in due_notes
    )

    constraint_text = "None" if not constraints else json.dumps(constraints, indent=2)

    now = datetime.now()
    current_time_info = f"Current time: {now.strftime('%H:%M')} ({now.strftime('%A, %B %d')})"

    user_prompt = (
        f"{current_time_info}\n\n"
        f"Notes due (each ~20 min session):\n{notes_text}\n\n"
        f"Master's availability: {availability_text}\n\n"
        f"Active constraints: {constraint_text}\n\n"
        f"Create the schedule. Only schedule at times AFTER the current time."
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
        # H4 fix: handle None content and empty choices
        if not response.choices:
            raise ValueError("LLM returned no choices")
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ValueError("LLM returned empty content for time planning")
        result = parse_llm_json(raw, "TimePlanner")

        slots = [
            ScheduledSlot(note_name=s["note_name"], reminder_time=s["reminder_time"])
            for s in result.get("schedule", [])
        ]

        plan = DailySchedulePlan(
            slots=slots,
            reasoning=result.get("reasoning", ""),
        )

        logger.info("Daily schedule planned: %d slots", len(slots))
        return plan

    except json.JSONDecodeError as e:
        logger.error("Failed to parse time planner JSON: %s\nRaw: %s", e, raw[:500])
        raise
    except Exception as e:
        logger.error("Time planning failed: %s", e)
        raise
