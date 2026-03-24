"""
Inline keyboards for Telegram — MCQ buttons, confirmations, and selections.
"""

import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def confirm_keyboard() -> InlineKeyboardMarkup:
    """Yes / No confirmation."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Yes", callback_data="confirm_yes"),
            InlineKeyboardButton("No", callback_data="confirm_no"),
        ]
    ])


def confidence_keyboard() -> InlineKeyboardMarkup:
    """Low / Moderate / Good / High confidence selection."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Low", callback_data="confidence_Low"),
            InlineKeyboardButton("Moderate", callback_data="confidence_Moderate"),
        ],
        [
            InlineKeyboardButton("Good", callback_data="confidence_Good"),
            InlineKeyboardButton("High", callback_data="confidence_High"),
        ],
    ])


def mcq_keyboard(session_ts: str = "") -> InlineKeyboardMarkup:
    """A / B / C / D answer buttons.
    Fix #9: embeds session timestamp so stale buttons from old quizzes are rejected."""
    prefix = f"mcq_{session_ts}_" if session_ts else "mcq_"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("A", callback_data=f"{prefix}A"),
            InlineKeyboardButton("B", callback_data=f"{prefix}B"),
            InlineKeyboardButton("C", callback_data=f"{prefix}C"),
            InlineKeyboardButton("D", callback_data=f"{prefix}D"),
        ]
    ])


def quiz_mode_keyboard() -> InlineKeyboardMarkup:
    """Concept / WTW / Application quiz mode selection."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🎯 Concept",
                callback_data="quiz_mode_concept",
            ),
            InlineKeyboardButton(
                "📝 WTW",
                callback_data="quiz_mode_wtw",
            ),
        ],
        [
            InlineKeyboardButton(
                "🔧 Application",
                callback_data="quiz_mode_application",
            ),
        ],
    ])


def quiz_ready_keyboard() -> InlineKeyboardMarkup:
    """Start Quiz / Not Yet buttons."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Start Quiz", callback_data="quiz_ready_yes"),
            InlineKeyboardButton("Not yet", callback_data="quiz_ready_later"),
        ]
    ])


def note_selection_keyboard(matches: list[dict]) -> InlineKeyboardMarkup:
    """Numbered buttons for selecting from multiple note matches."""
    buttons = []
    for i, m in enumerate(matches, 1):
        buttons.append([
            InlineKeyboardButton(
                f"{i}. {m['name']}",
                callback_data=f"select_note_{i}",
            )
        ])
    return InlineKeyboardMarkup(buttons)
