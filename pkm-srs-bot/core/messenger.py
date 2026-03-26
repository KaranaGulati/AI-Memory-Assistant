"""
Centralized gateway for ALL proactive (bot-initiated) Telegram messages.

Every scheduled job, reminder, nudge, and check-in MUST send messages through
`send_proactive_message()` instead of calling `bot.send_message()` directly.
This guarantees quiet-hours enforcement in ONE place, so new features or
refactors can never accidentally bypass it.

Why this exists (Bug history):
    The quiet-hours check was previously copy-pasted across hourly_check.py,
    reminder_dispatcher.py, and evening_checkin.py — each with a slightly
    different implementation.  Every time a new feature was added or code was
    refactored, the check was forgotten in at least one code path, causing
    midnight messages to resurface.  This module is the single source of truth.
"""

import logging
from datetime import datetime

from bot.messages import _safe_msg

logger = logging.getLogger(__name__)

# ── Single source of truth for quiet hours ──
QUIET_START = 0   # midnight
QUIET_END = 6     # 6 AM


def is_quiet_hours() -> bool:
    """Return True if the current time falls within the quiet window."""
    return QUIET_START <= datetime.now().hour < QUIET_END


async def send_proactive_message(
    bot,
    chat_id: int,
    text: str,
    parse_mode: str = "Markdown",
) -> bool:
    """
    Send a proactive message to the user, enforcing quiet hours and Markdown
    fallback automatically.

    Args:
        bot:        A ``telegram.Bot`` instance (usually ``context.bot``).
        chat_id:    The Telegram chat ID to send to.
        text:       The message text (may contain Markdown).
        parse_mode: Telegram parse mode. Pass ``None`` to send plain text.

    Returns:
        ``True`` if the message was actually sent, ``False`` if it was
        suppressed due to quiet hours.

    Usage in any scheduled job::

        from core.messenger import send_proactive_message

        sent = await send_proactive_message(context.bot, chat_id, msg)
    """
    if is_quiet_hours():
        logger.info(
            "Quiet hours (%02d:00): suppressed proactive message [%.60s...]",
            datetime.now().hour,
            text.replace("\n", " "),
        )
        return False

    for chunk in _safe_msg(text):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=chunk,
                parse_mode=parse_mode,
            )
        except Exception as e:
            if parse_mode and (
                "parse" in str(e).lower() or "can't" in str(e).lower()
            ):
                logger.warning("Markdown parse failed, falling back to plain: %s", e)
                plain = (
                    chunk
                    .replace("\\*", "")
                    .replace("*", "")
                    .replace("\\_", "")
                    .replace("_", "")
                )
                await bot.send_message(chat_id=chat_id, text=plain)
            else:
                raise

    return True
