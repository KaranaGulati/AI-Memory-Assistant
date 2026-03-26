"""Daily job: removes expired constraints and notifies Master."""

import logging
from datetime import date

from config import load_constraints, save_constraints, load_env_settings
from core.messenger import send_proactive_message

logger = logging.getLogger(__name__)

FALLBACK_MAX_AGE_DAYS = 30  # Auto-expire constraints older than 30 days with no expiry_date


async def constraint_cleanup_job(context):
    """Run daily — remove constraints whose expiry_date has passed."""
    settings = load_env_settings()
    constraints = load_constraints()

    if not constraints:
        return

    today = date.today()
    kept = []
    removed = []

    for c in constraints:
        expiry_date_str = c.get("expiry_date", "")
        added_str = c.get("added", "")

        # Check parsed expiry_date
        if expiry_date_str:
            try:
                if date.fromisoformat(expiry_date_str) < today:
                    removed.append(c)
                    continue
            except ValueError:
                pass  # Bad date, keep it

        # Fallback: if no expiry_date and constraint is older than 30 days, remove
        if not expiry_date_str and added_str:
            try:
                added = date.fromisoformat(added_str)
                if (today - added).days > FALLBACK_MAX_AGE_DAYS:
                    removed.append(c)
                    continue
            except ValueError:
                pass

        kept.append(c)

    if removed:
        save_constraints(kept)
        removed_names = ", ".join(c.get("text", "?")[:50] for c in removed)
        logger.info("Cleaned up %d expired constraint(s): %s", len(removed), removed_names)

        # Notify Master
        try:
            if len(removed) == 1:
                msg = (
                    f"Master, I have removed an expired constraint: "
                    f"\"{removed[0].get('text', '')}\".\n"
                    f"Your schedule is now more flexible."
                )
            else:
                items = "\n".join(f"  - {c.get('text', '')}" for c in removed)
                msg = (
                    f"Master, I have cleaned up {len(removed)} expired constraints:\n"
                    f"{items}\n\n"
                    f"Your schedule is now more flexible."
                )
            await send_proactive_message(
                context.bot, settings.your_telegram_chat_id, msg,
                parse_mode=None,
            )
        except Exception as e:
            logger.warning("Could not notify about constraint cleanup: %s", e)
