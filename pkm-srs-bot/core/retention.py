"""
Forgetting curve retention estimator.
Pure math — no LLM calls. Based on Ebbinghaus exponential decay: R = e^(-t/S).

S = memory stability (how many days until retention drops to ~37%)
R = retention at time t since last review

Stability grows with each successful review based on:
  - Quiz scores (stronger encoding = more stability)
  - Retrieval interval (longer gap before successful retrieval = more durable)
  - Self-reported confidence
"""

import math
import logging
from datetime import date
from models.note_record import NoteRecord

logger = logging.getLogger(__name__)

# ── Stability calibration constants ──
_INITIAL_STABILITY = 1.5          # days — after first study, ~51% after 1 day
_MIN_STABILITY = 0.5              # days — floor to prevent extreme decay
_MAX_STABILITY = 365.0            # days — ceiling for well-mastered notes

# Confidence multipliers for stability growth
_CONFIDENCE_FACTOR = {
    "Low": 0.6,
    "Moderate": 0.8,
    "Good": 1.0,
    "High": 1.2,
    "—": 0.7,  # Registered but never quizzed
}


def _compute_stability(history: list[NoteRecord]) -> float:
    """
    Compute memory stability (S) from a note's session history.

    S starts at _INITIAL_STABILITY after first study.
    Each subsequent review grows S based on:
      S_new = S_old * (1 + score_factor * interval_factor * confidence_factor)

    Where:
      score_factor = avg(theoretical_score, mcq_score)  [0..1]
      interval_factor = min(actual_interval / S_old, 2.0)  [rewards desirable difficulty]
      confidence_factor = lookup from _CONFIDENCE_FACTOR

    Only counts actual Study/Revision/Intensive sessions (skips "Registered" rows).
    Clamped to [_MIN_STABILITY, _MAX_STABILITY].
    """
    if not history:
        return _INITIAL_STABILITY

    # Filter to actual study/revision sessions
    sessions = [
        r for r in history
        if r.session_type in ("Study", "Revision", "Intensive")
    ]

    if not sessions:
        return _INITIAL_STABILITY

    stability = _INITIAL_STABILITY

    for i in range(1, len(sessions)):
        prev = sessions[i - 1]
        curr = sessions[i]

        # Interval since last review
        interval_days = (curr.date_studied - prev.date_studied).days
        if interval_days < 1:
            interval_days = 1

        # Score factor: average of theoretical and MCQ scores
        score_factor = (curr.theoretical_score + curr.mcq_score) / 2.0

        # Interval factor: retrieving after a longer gap is more valuable
        # Capped at 2.0 to prevent runaway growth
        interval_factor = min(interval_days / max(stability, 0.1), 2.0)

        # Confidence factor
        conf_factor = _CONFIDENCE_FACTOR.get(curr.confidence_level, 0.8)

        # Growth
        growth = 1.0 + score_factor * interval_factor * conf_factor
        stability = stability * growth

    return max(_MIN_STABILITY, min(_MAX_STABILITY, stability))


def estimate_retention(history: list[NoteRecord]) -> dict:
    """
    Estimate current memory retention for a note.

    Returns:
        {
            "retention_pct": float,       # 0-100, estimated retention right now
            "stability_days": float,      # memory strength in days
            "days_since_review": int,     # days since last study/revision
            "last_reviewed": str | None,  # ISO date of last review, None if never studied
        }

    If no sessions exist, returns retention=0 with a flag.
    """
    # Filter to actual study sessions
    sessions = [
        r for r in history
        if r.session_type in ("Study", "Revision", "Intensive")
    ]

    if not sessions:
        # Note was registered but never actually studied
        registered = [r for r in history if r.session_type == "Registered"]
        if registered:
            days_since = (date.today() - registered[-1].date_studied).days
            return {
                "retention_pct": 0.0,
                "stability_days": 0.0,
                "days_since_review": days_since,
                "last_reviewed": None,
            }
        return {
            "retention_pct": 0.0,
            "stability_days": 0.0,
            "days_since_review": 0,
            "last_reviewed": None,
        }

    stability = _compute_stability(history)
    last_session = sessions[-1]
    days_since = (date.today() - last_session.date_studied).days

    # Ebbinghaus: R = e^(-t/S)
    if days_since <= 0:
        retention = 1.0
    else:
        retention = math.exp(-days_since / stability)

    retention_pct = round(retention * 100, 1)

    return {
        "retention_pct": retention_pct,
        "stability_days": round(stability, 1),
        "days_since_review": days_since,
        "last_reviewed": last_session.date_studied.isoformat(),
    }


def retention_urgency_label(retention_pct: float) -> str:
    """Return a human-readable urgency label for evening check-in display."""
    if retention_pct >= 80:
        return ""  # No urgency marker needed
    elif retention_pct >= 60:
        return "fading"
    elif retention_pct >= 40:
        return "FADING"
    else:
        return "URGENT"
