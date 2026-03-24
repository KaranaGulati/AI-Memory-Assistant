"""
LLM call: evaluates answers, scores, and flags weak areas.
Supports:
- Mode-specific evaluation (concept vs wtw vs application)
- Relative scoring against history
- Inverse evaluation for concept mode
- Post-evaluation discussion/argument judging
"""

import json
import logging

from config import load_persona, load_prompt, load_runtime_config
from core.llm_utils import parse_llm_json, get_llm_client, prepare_system_prompt

logger = logging.getLogger(__name__)


def _build_history_context(session_history: list | None) -> str:
    """Build a relative scoring context string from session history."""
    if not session_history or len(session_history) == 0:
        return ""

    # L1 fix: filter to actual study sessions — "Registered" rows have no scores
    study_sessions = [
        r for r in session_history
        if r.session_type in ("Study", "Revision", "Intensive")
    ]
    if not study_sessions:
        return ""

    theo_scores = [
        r.theoretical_score for r in study_sessions
        if r.theoretical_score is not None
    ]
    mcq_scores = [
        r.mcq_score for r in study_sessions
        if r.mcq_score is not None
    ]

    if not theo_scores and not mcq_scores:
        return ""

    parts = ["\nSTUDENT HISTORY ON THIS TOPIC:"]
    parts.append(f"- Sessions completed: {len(study_sessions)}")  # L1 fix: count study sessions only

    if theo_scores:
        avg_theo = sum(theo_scores) / len(theo_scores)
        parts.append(f"- Average theoretical score: {avg_theo:.0%}")
    if mcq_scores:
        avg_mcq = sum(mcq_scores) / len(mcq_scores)
        parts.append(f"- Average MCQ score: {avg_mcq:.0%}")

    # Trend: improving or declining?
    if len(theo_scores) >= 2:
        recent = theo_scores[-1]
        previous = theo_scores[-2]
        if recent > previous:
            parts.append("- Trend: IMPROVING")
        elif recent < previous:
            parts.append("- Trend: DECLINING")
        else:
            parts.append("- Trend: STABLE")

    # Weak areas from recent sessions
    if study_sessions:
        last = study_sessions[-1]  # L1 fix: use study sessions
        if last.weak_areas:
            parts.append(f"- Known weak areas: {last.weak_areas}")

    parts.append(
        "Use this context to calibrate — a strong student making a minor "
        "wording difference is not the same as a weak student missing a concept.\n"
    )
    return "\n".join(parts)


def _extract_key_points(
    question: str,
    note_content_text: str,
    note_title: str,
    quiz_mode: str,
    config,
    client,
) -> list[dict]:
    """Pass 1: Extract key points/concepts from the notes for this question."""
    if quiz_mode == "concept":
        extraction_prompt = load_prompt("key_concepts.txt")
    elif quiz_mode == "application":
        extraction_prompt = load_prompt("key_applications.txt")
    else:
        extraction_prompt = load_prompt("key_points.txt")

    label_map = {"concept": "concepts", "application": "application skills", "wtw": "points"}
    point_label = label_map.get(quiz_mode, "points")
    user_prompt = (
        f"Note Title: {note_title}\n\n"
        f"Question: {question}\n\n"
        f"Source Material:\n{note_content_text}\n\n"
        f"Extract the key {point_label} for this question."
    )

    response = client.chat.completions.create(
        model=config.active_model,
        messages=[
            {"role": "system", "content": prepare_system_prompt(extraction_prompt)},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=800,
    )
    raw = (response.choices[0].message.content or "").strip()
    if not raw:
        raise ValueError("LLM returned empty key points")
    result = parse_llm_json(raw, "KeyPointExtractor")
    points = result.get("key_points", [])
    if not points:
        raise ValueError("No key points extracted")

    # Validate structure: each point must have 'id' and 'point' (or 'concept')
    validated = []
    for i, p in enumerate(points):
        if not isinstance(p, dict):
            continue
        point_text = p.get("point") or p.get("concept", "")
        point_id = p.get("id", i + 1)
        if point_text:
            validated.append({"id": point_id, "point": point_text})
    if not validated:
        raise ValueError("Key points had invalid structure — no usable points")
    points = validated

    logger.info("Extracted %d key points for '%s' Q: %s",
                len(points), note_title, question[:60])
    return points


def evaluate_answer(
    question: str,
    user_answer: str,
    note_content_text: str,
    note_title: str,
    quiz_mode: str = "wtw",
    session_history: list | None = None,
) -> dict:
    """
    Two-pass evaluation:
      Pass 1 — Extract key points/concepts/skills from the question + notes.
      Pass 2 — Evaluate the answer against the checklist. Score = arithmetic.

    Falls back to single-pass if key point extraction fails.
    """
    persona = load_persona()
    config = load_runtime_config()

    client = get_llm_client()

    # Pass 1: Extract key points
    key_points = None
    try:
        key_points = _extract_key_points(
            question, note_content_text, note_title, quiz_mode, config, client,
        )
    except Exception as e:
        logger.warning("Key point extraction failed, using single-pass fallback: %s", e)

    # Load mode-specific evaluator prompt
    if quiz_mode == "concept":
        system_prompt = load_prompt("evaluator_concept.txt")
    elif quiz_mode == "application":
        system_prompt = load_prompt("evaluator_application.txt")
    else:
        system_prompt = load_prompt("evaluator.txt")

    # Build relative scoring context from history
    history_context = _build_history_context(session_history)

    # Pass 2: Evaluate against checklist (or single-pass fallback)
    if key_points:
        checklist_text = "\n".join(
            f"  {p['id']}. {p['point']}" for p in key_points
        )
        if quiz_mode == "concept":
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Question: {question}\n\n"
                f"KEY CONCEPTS CHECKLIST (evaluate each one):\n{checklist_text}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"REFERENCE MATERIAL (use ONLY to check for factual errors, "
                f"NOT to judge completeness):\n{note_content_text}\n\n"
                f"Evaluate this answer against the checklist above. "
                f"Score = points earned / {len(key_points)} key concepts."
            )
        elif quiz_mode == "application":
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Question: {question}\n\n"
                f"KEY SKILLS CHECKLIST (evaluate each one):\n{checklist_text}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"Reference Material (the original notes with rules/strategies):\n"
                f"{note_content_text}\n\n"
                f"Evaluate this answer against the checklist above. "
                f"Score = points earned / {len(key_points)} skill steps."
            )
        else:
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Question: {question}\n\n"
                f"KEY POINTS CHECKLIST (evaluate each one):\n{checklist_text}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"Note Content:\n{note_content_text}\n\n"
                f"Evaluate this answer against the checklist above. "
                f"Score = points earned / {len(key_points)} key points."
            )
    else:
        # Fallback: no checklist, single-pass evaluation
        if quiz_mode == "concept":
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Question: {question}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"REFERENCE MATERIAL (use ONLY to check for factual errors, "
                f"NOT to judge completeness):\n{note_content_text}\n\n"
                f"Evaluate this answer."
            )
        elif quiz_mode == "application":
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Question: {question}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"Reference Material (the original notes with rules/strategies):\n"
                f"{note_content_text}\n\n"
                f"Evaluate this answer."
            )
        else:
            user_prompt = (
                f"Note Title: {note_title}\n\n"
                f"Note Content:\n{note_content_text}\n\n"
                f"Question: {question}\n\n"
                f"User's Answer: {user_answer}\n\n"
                f"{history_context}"
                f"Evaluate this answer."
            )

    raw = ""
    try:
        response = client.chat.completions.create(
            model=config.active_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(persona + "\n\n" + system_prompt)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
        )
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ValueError("LLM returned empty content for evaluation")
        result = parse_llm_json(raw, "Evaluator")

        # Verify arithmetic if checklist was used
        if key_points and "checklist" in result:
            result = _verify_arithmetic_score(result, len(key_points))

        logger.info(
            "Evaluated answer for '%s' — score: %s", note_title, result.get("score")
        )
        return result

    except json.JSONDecodeError as e:
        logger.error("Failed to parse evaluator JSON: %s\nRaw: %s", e, raw[:500])
        raise
    except Exception as e:
        logger.error("Answer evaluation failed: %s", e)
        raise


def _verify_arithmetic_score(result: dict, total_points: int) -> dict:
    """Enforce that the score matches the checklist arithmetic.
    Overrides the LLM's score if it doesn't match.
    Forces 1.0 when all verdicts are 'full' — no exceptions."""
    checklist = result.get("checklist", [])
    if not checklist:
        return result

    earned = 0.0
    all_full = True
    for item in checklist:
        verdict = item.get("verdict", "missing").lower().strip()
        # Normalize common LLM verdict synonyms
        if verdict in ("full", "correct", "complete", "yes", "covered"):
            earned += 1.0
        elif verdict in ("partial", "half", "incomplete", "partially"):
            earned += 0.5
            all_full = False
        else:
            # missing, wrong, incorrect, no, etc. = 0
            all_full = False

    # H7 fix: use actual checklist length as denominator (LLM may return
    # different count than key_points)
    denominator = len(checklist) if checklist else total_points

    # Hard rule: if every single verdict is "full", score is 1.0 — period
    if all_full and len(checklist) > 0:
        arithmetic_score = 1.0
    else:
        arithmetic_score = round(earned / denominator, 2) if denominator > 0 else 0.0

    # Clamp to valid range [0.0, 1.0]
    arithmetic_score = max(0.0, min(1.0, arithmetic_score))

    llm_score = result.get("score", 0.0)

    if abs(arithmetic_score - llm_score) > 0.01:
        logger.info(
            "Score override: LLM said %.2f, arithmetic says %.2f (checklist: %s)",
            llm_score, arithmetic_score,
            [f"{i.get('verdict', '?')}" for i in checklist],
        )
        result["score"] = arithmetic_score

    return result


def evaluate_mcq(
    question: str,
    user_choice: str,
    correct_answer: str,
    options: dict,
    note_content_text: str,
    note_title: str,
) -> dict:
    """
    Evaluate an MCQ answer.
    CORRECT answers get a brief 1-sentence confirmation.
    INCORRECT answers get a detailed explanation.
    """
    is_correct = user_choice.upper() == correct_answer.upper()
    score = 1.0 if is_correct else 0.0

    persona = load_persona()
    config = load_runtime_config()

    client = get_llm_client()

    if is_correct:
        user_prompt = (
            f"The user correctly answered '{user_choice}' for this MCQ.\n\n"
            f"Question: {question}\n"
            f"Correct Answer: {correct_answer} — {options.get(correct_answer, '')}\n\n"
            f"Give a BRIEF 1-sentence confirmation of why this is correct. "
            f"Do NOT write a long explanation — the user already knows this. "
            f"Maximum 2 sentences."
        )
        max_tokens = 100
    else:
        user_prompt = (
            f"The user incorrectly chose '{user_choice}' ({options.get(user_choice.upper(), '')}) "
            f"instead of '{correct_answer}' ({options.get(correct_answer.upper(), '')}).\n\n"
            f"Question: {question}\n"
            f"Options: {json.dumps(options)}\n\n"
            f"Explain in 2-3 sentences why the correct answer is {correct_answer} "
            f"and why the user's choice was wrong. Reference the note content below "
            f"to clarify the misconception.\n\n"
            f"Note Title: {note_title}\n"
            f"{note_content_text}"
        )
        max_tokens = 250

    try:
        response = client.chat.completions.create(
            model=config.fast_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(persona)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            max_tokens=max_tokens,
        )
        explanation = (response.choices[0].message.content or "").strip()

        return {
            "is_correct": is_correct,
            "score": score,
            "correct_answer": correct_answer,
            "explanation": explanation,
        }

    except Exception as e:
        logger.error("MCQ evaluation failed: %s", e)
        return {
            "is_correct": is_correct,
            "score": score,
            "correct_answer": correct_answer,
            "explanation": f"The correct answer is {correct_answer}: {options.get(correct_answer, '')}",
        }


def judge_discussion(
    question: str,
    user_answer: str,
    note_content_text: str,
    note_title: str,
    original_score: float,
    original_feedback: str,
    user_argument: str,
    quiz_mode: str = "wtw",
    question_type: str = "theoretical",
) -> dict:
    """
    Judge a student's argument or question during post-evaluation discussion.
    Can adjust the score upward if the argument is valid.
    Returns: {"response": "...", "new_score": float}
    """
    persona = load_persona()
    judge_prompt = load_prompt("judge.txt")
    config = load_runtime_config()

    client = get_llm_client()

    if question_type == "mcq":
        context_note = (
            f"This was an MCQ question. Original score: {original_score:.0%} "
            f"(0% = wrong, 100% = correct).\n"
            f"Only increase to 100% if the student proves the question was "
            f"genuinely ambiguous or their reasoning was valid.\n"
        )
    else:
        context_note = (
            f"Quiz mode: {quiz_mode}.\n"
            f"Original score: {original_score:.0%}.\n"
        )

    user_prompt = (
        f"QUESTION: {question}\n\n"
        f"STUDENT'S ORIGINAL ANSWER: {user_answer}\n\n"
        f"ORIGINAL SCORE: {original_score:.0%}\n"
        f"ORIGINAL FEEDBACK: {original_feedback}\n\n"
        f"{context_note}\n"
        f"STUDENT'S RESPONSE NOW: {user_argument}\n\n"
        f"REFERENCE MATERIAL:\n{note_content_text}\n\n"
        f"Judge this response and return JSON."
    )

    try:
        response = client.chat.completions.create(
            model=config.active_model,
            messages=[
                {"role": "system", "content": prepare_system_prompt(persona + "\n\n" + judge_prompt)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            max_tokens=300,
        )
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            return {"response": "I could not process that, Master.", "new_score": original_score}

        result = parse_llm_json(raw, "Judge")

        new_score = result.get("new_score", original_score)
        # Clamp to valid range and ensure scores can only go UP during discussion
        try:
            new_score = max(0.0, min(1.0, float(new_score)))
        except (ValueError, TypeError):
            new_score = original_score
        if new_score < original_score:
            new_score = original_score

        return {
            "response": result.get("response", ""),
            "new_score": new_score,
        }

    except Exception as e:
        logger.error("Discussion judge failed: %s", e)
        return {
            "response": "Master, I apologise — I had trouble processing that. Could you rephrase?",
            "new_score": original_score,
        }
