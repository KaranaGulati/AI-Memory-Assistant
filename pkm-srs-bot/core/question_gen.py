"""
LLM call: generates theoretical + MCQ questions from note content.
Question count scales dynamically based on note size (word count + section count).
"""

import json
import logging

from config import load_persona, load_prompt, load_runtime_config
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt

logger = logging.getLogger(__name__)


def _calculate_question_count(
    note_text: str, parsed_note: dict | None = None,
) -> tuple[int, int]:
    """
    Return (theoretical_count, mcq_count) based on note size.

    Combines two signals:
      - Word count  → base question count (2–5)
      - Section count → bonus for notes covering many distinct topics (0–2)

    Result is clamped to [2, 7].
    """
    word_count = len(note_text.split())

    # Word-based tier
    if word_count < 500:
        base = 2
    elif word_count < 1500:
        base = 3
    elif word_count < 3000:
        base = 4
    else:
        base = 5

    # Section bonus (from parsed note structure)
    section_count = 0
    if parsed_note:
        section_count = len(parsed_note.get("sections", []))

    if section_count >= 6:
        bonus = 2
    elif section_count >= 3:
        bonus = 1
    else:
        bonus = 0

    count = max(2, min(7, base + bonus))

    logger.info(
        "Note sizing: %d words, %d sections -> %d questions each",
        word_count, section_count, count,
    )
    return (count, count)


# Mode-specific instructions — injected into the SYSTEM prompt for stronger effect
_CONCEPT_MODE_SYSTEM = """

QUIZ MODE: CONCEPT (Core Understanding)

THEORETICAL QUESTIONS must test DEEP UNDERSTANDING, not recall:
- Ask WHY things work the way they do
- Ask what would happen if a variable or condition changed
- Ask how concepts relate to and affect each other
- Ask the student to explain mechanisms or reasoning
- Ask about implications, trade-offs, and edge cases
- NEVER ask for definitions, specific values, or exact sentences from the notes
- NEVER test memorization of terminology
- Good example: "Why does increasing X lead to Y? What would change if Z were removed?"
- Bad example: "What is the definition of X?" or "List the three types of Y."

MCQ QUESTIONS must test conceptual understanding:
- Distractors should represent common MISCONCEPTIONS, not factual mix-ups
- The correct answer should require REASONING, not recall
- Avoid "which of the following is true" questions that test memorization
"""

_WTW_MODE_SYSTEM = """

QUIZ MODE: WTW — Word-to-Word (Recall & Precision)

THEORETICAL QUESTIONS must test RECALL and PRECISION:
- Ask for definitions and specific details from the notes
- Test knowledge of key terms, formulas, and relationships
- Ask factual questions that would appear in an exam
- It's okay to ask "What is X?" or "Explain the difference between A and B"

MCQ QUESTIONS must test precise knowledge:
- Distractors should be factually plausible alternatives
- Test whether the student remembers specific details correctly
"""

_APPLICATION_MODE_SYSTEM = """

QUIZ MODE: APPLICATION (Apply Concepts to New Scenarios)

You are generating questions that test whether the student can APPLY the
concepts, strategies, and rules from their notes to NEW situations they
have not seen before.

THEORETICAL QUESTIONS must present a NOVEL SCENARIO:
- Create a realistic scenario or example that the student has NOT seen in their notes
- The scenario should require the student to USE a strategy, rule, or concept from the notes
- Do NOT ask them to recite the strategy — ask them to EXECUTE it on the scenario
- Good: "Here is a sentence: '[new example]'. Using the strategies from your notes, determine the best word to fill the blank and explain your reasoning."
- Bad: "What is Strategy 1?" or "List the steps for determining word meaning."
- The question should be solvable ONLY if the student understands the underlying concept well enough to apply it

MCQ QUESTIONS must test application:
- Present a new scenario in the question stem
- The correct answer requires applying a concept from the notes
- Distractors should represent common MISAPPLICATION errors
- The student should need to reason through the problem, not just recall a fact
"""

# ── Adaptive Difficulty Tiers ──

_DIFFICULTY_EASY = """

DIFFICULTY LEVEL: EASY
Target foundational understanding. The student is still building baseline knowledge.
- Ask about core concepts and their basic definitions
- Test fundamental relationships between ideas
- Use straightforward question phrasing
- Avoid edge cases, synthesis, or nuanced distinctions
- For MCQs, make distractors clearly distinguishable from the correct answer
- Goal: build confidence and reinforce the basics
"""

_DIFFICULTY_MODERATE = """

DIFFICULTY LEVEL: MODERATE
Target solid comprehension. The student has a baseline but needs to deepen understanding.
- Mix foundational and application-level questions
- Test cause-and-effect reasoning
- Include some "what would happen if..." scenarios
- For MCQs, distractors should require careful thought but not be tricky
- Goal: bridge from recall to understanding
"""

_DIFFICULTY_HARD = """

DIFFICULTY LEVEL: HARD
Target mastery and edge cases. The student demonstrates strong baseline knowledge.
- Ask about edge cases, exceptions, and boundary conditions
- Require synthesis across multiple concepts within the note
- Test nuanced distinctions and common misconceptions
- Ask "why NOT" questions — why alternative approaches fail
- For MCQs, distractors should represent plausible expert-level misconceptions
- Include at least one question that connects two separate ideas from the note
- Goal: stress-test understanding and expose blind spots
"""


def _compute_difficulty_tier(
    session_history: list | None,
) -> tuple[str, str]:
    """
    Compute difficulty tier from recent session performance.

    Returns:
        (tier, instruction) where tier is "easy"/"moderate"/"hard"
        and instruction is the text to inject into the system prompt.
    """
    if not session_history:
        return ("moderate", _DIFFICULTY_MODERATE)

    # Filter to actual study sessions (not "Registered")
    sessions = [
        r for r in session_history
        if r.session_type in ("Study", "Revision", "Intensive")
    ]

    if not sessions:
        return ("moderate", _DIFFICULTY_MODERATE)

    # Use last 3 sessions for recent performance trend
    recent = sessions[-3:]

    # H3 fix: include zero scores — a 0% score is real performance data.
    # Only skip None (question type wasn't present at all).
    scores = []
    for rec in recent:
        parts = []
        if rec.theoretical_score is not None:
            parts.append(rec.theoretical_score)
        if rec.mcq_score is not None:
            parts.append(rec.mcq_score)
        if parts:
            scores.append(sum(parts) / len(parts))
        else:
            scores.append(0.0)

    avg_score = sum(scores) / len(scores) if scores else 0.0
    total_sessions = len(sessions)

    if avg_score < 0.50 or total_sessions <= 1:
        return ("easy", _DIFFICULTY_EASY)
    elif avg_score >= 0.80 and total_sessions >= 3:
        return ("hard", _DIFFICULTY_HARD)
    else:
        return ("moderate", _DIFFICULTY_MODERATE)


def generate_questions(
    note_content_text: str,
    note_title: str,
    parsed_note: dict | None = None,
    session_history: list | None = None,
    quiz_mode: str = "wtw",
) -> dict:
    """
    Call the LLM to generate theoretical and MCQ questions.
    Question count is determined dynamically from the note's word and section count.
    If session_history is provided, past performance is injected so the LLM
    can adapt difficulty and target weak areas.

    quiz_mode: "concept" for deep understanding, "wtw" for word-to-word recall,
               "application" for applying concepts to new scenarios.
    Returns: {"theoretical": [...], "mcq": [...]}
    """
    persona = load_persona()
    base_prompt = load_prompt("question_gen.txt")
    config = load_runtime_config()

    theo_count, mcq_count = _calculate_question_count(note_content_text, parsed_note)

    # Compute difficulty tier from performance history
    difficulty_tier, difficulty_instruction = _compute_difficulty_tier(session_history)
    logger.info("Difficulty tier for '%s': %s", note_title, difficulty_tier)

    # Hard mode gets 1-2 extra questions for broader coverage (M12 fix: cap each independently)
    if difficulty_tier == "hard":
        theo_bonus = min(2, 7 - theo_count)
        mcq_bonus = min(2, 7 - mcq_count)
        theo_count += theo_bonus
        mcq_count += mcq_bonus
        logger.info("Hard mode bonus: +%d theo, +%d mcq (now %d/%d)", theo_bonus, mcq_bonus, theo_count, mcq_count)

    # Fix C: Mode + difficulty instructions go into SYSTEM prompt (higher authority)
    if quiz_mode == "concept":
        system_prompt = persona + "\n\n" + base_prompt + _CONCEPT_MODE_SYSTEM + difficulty_instruction
    elif quiz_mode == "application":
        system_prompt = persona + "\n\n" + base_prompt + _APPLICATION_MODE_SYSTEM + difficulty_instruction
    else:
        system_prompt = persona + "\n\n" + base_prompt + _WTW_MODE_SYSTEM + difficulty_instruction

    # Build adaptive history context from past sessions
    history_context = ""
    if session_history:
        recent = session_history[-3:]  # Last 3 sessions
        for rec in recent:
            history_context += (
                f"  - {rec.date_studied}: confidence={rec.confidence_level}, "
                f"theo_score={(rec.theoretical_score or 0.0):.0%}, mcq_score={(rec.mcq_score or 0.0):.0%}, "
                f"weak_areas={rec.weak_areas or 'none'}\n"
            )

    client = get_llm_client()

    user_prompt = (
        f"Generate questions for the following note:\n\n"
        f"Note Title: {note_title}\n"
        f"Difficulty: {difficulty_tier.upper()}\n"
        f"Generate exactly {theo_count} theoretical and {mcq_count} MCQ questions.\n"
    )
    if history_context:
        user_prompt += (
            f"\nMASTER'S PAST PERFORMANCE (last {len(session_history[-3:])} sessions):\n"
            f"{history_context}\n"
        )
    user_prompt += f"\n{note_content_text}"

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
            raise ValueError("LLM returned empty content for question generation")
        questions = parse_llm_json(raw, "QuestionGen")
        logger.info(
            "Generated %d theoretical + %d MCQ questions for '%s'",
            len(questions.get("theoretical", [])),
            len(questions.get("mcq", [])),
            note_title,
        )
        return questions

    except json.JSONDecodeError as e:
        logger.error("Failed to parse question JSON: %s\nRaw: %s", e, raw[:500])
        raise
    except Exception as e:
        logger.error("Question generation failed for '%s': %s", note_title, e)
        raise
