"""Pydantic model for a study/revision session."""

from datetime import date
from typing import Optional
from pydantic import BaseModel, Field


class QuestionResult(BaseModel):
    question_type: str  # "theoretical" or "mcq"
    question_text: str
    user_answer: str
    correct_answer: Optional[str] = None  # for MCQ
    score: float = 0.0  # 0-1 for theoretical, 0 or 1 for MCQ
    feedback: str = ""
    weak_areas: list[str] = Field(default_factory=list)  # per-question weak areas from evaluator


class SessionData(BaseModel):
    note_name: str
    note_file_path: str = ""
    date_studied: date = Field(default_factory=date.today)
    session_type: str = "Study"  # Study / Revision / Intensive
    quiz_mode: str = "wtw"  # "concept", "wtw", or "application"
    confidence_level: str = ""  # Low / Moderate / Good / High
    weak_areas: str = ""
    when_studied: str = ""  # "just now", "X minutes ago", etc.
    side_notes: str = ""

    # Filled after quiz
    theoretical_questions: list[dict] = Field(default_factory=list)
    mcq_questions: list[dict] = Field(default_factory=list)
    question_results: list[QuestionResult] = Field(default_factory=list)
    theoretical_score: float = 0.0
    mcq_score: float = 0.0
    session_summary: str = ""

    # Filled after scheduling
    next_revision_date: Optional[date] = None
    revision_count: int = 0
    status: str = "Active"  # Active / Paused / Mastered / Intensive
    model_used: str = ""
    notes_field: str = ""  # free-text notes column in Sheet

    # Structured note content for LLM
    note_content: dict = Field(default_factory=dict)
