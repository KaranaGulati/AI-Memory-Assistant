"""
Weak area analysis and targeted drill question generation.
Finds recurring weak areas across sessions and generates focused mini-quizzes.
"""

import json
import logging
from collections import Counter

from config import load_persona, load_prompt, load_runtime_config
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt
from sheets.reader import get_all_records

logger = logging.getLogger(__name__)


def get_weak_areas_summary(sheet_id: str) -> list[dict]:
    """
    Analyze all sessions and find recurring weak areas.
    Returns a list of dicts sorted by frequency:
    [{"area": "...", "count": N, "notes": ["note1", "note2"]}, ...]
    """
    records = get_all_records(sheet_id)

    # Collect all weak areas with their source notes
    area_notes: dict[str, set] = {}
    area_count: Counter = Counter()

    for r in records:
        if not r.weak_areas or r.weak_areas.strip() in ("", "None", "none", "N/A"):
            continue
        # Weak areas are typically comma-separated or semicolon-separated
        parts = r.weak_areas.replace(";", ",").split(",")
        for part in parts:
            area = part.strip().lower()
            if not area or area in ("none", "n/a"):
                continue
            area_count[area] += 1
            if area not in area_notes:
                area_notes[area] = set()
            area_notes[area].add(r.note_name)

    # Sort by frequency (most recurring first)
    result = []
    for area, count in area_count.most_common():
        result.append({
            "area": area,
            "count": count,
            "notes": sorted(area_notes[area]),
        })

    return result


def generate_drill_questions(
    weak_area: str,
    note_content_text: str,
    note_title: str,
    num_questions: int = 3,
) -> dict:
    """
    Generate targeted drill questions focusing on a specific weak area.
    Returns: {"theoretical": [...], "mcq": [...]}
    """
    persona = load_persona()
    config = load_runtime_config()
    client = get_llm_client()

    system_prompt = (
        persona + "\n\n"
        "You are generating TARGETED DRILL QUESTIONS to address a specific weak area.\n"
        "These questions should ONLY test the weak area — do not ask about other topics.\n"
        "Make the questions progressively harder:\n"
        "  1. First question: test basic understanding of the weak area\n"
        "  2. Second question: test application or deeper reasoning\n"
        "  3. Third question: test edge cases or connections to other concepts\n\n"
        "Return JSON with this exact format:\n"
        '{"theoretical": [{"question": "..."}], '
        '"mcq": [{"question": "...", "options": {"A": "...", "B": "...", "C": "...", "D": "..."}, '
        '"correct_answer": "A"}]}\n'
        f"Generate {num_questions} theoretical and 1 MCQ question."
    )

    user_prompt = (
        f"Note Title: {note_title}\n"
        f"WEAK AREA TO DRILL: {weak_area}\n\n"
        f"Generate questions that specifically target this weak area.\n\n"
        f"Source material:\n{note_content_text}"
    )

    raw = ""
    try:
        response = client.chat.completions.create(
            model=config.active_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(system_prompt)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.7,
        )
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ValueError("LLM returned empty content")
        questions = parse_llm_json(raw, "DrillGen")
        logger.info(
            "Generated drill questions for weak area '%s' in '%s'",
            weak_area, note_title,
        )
        return questions

    except Exception as e:
        logger.error("Drill question generation failed: %s", e)
        raise
