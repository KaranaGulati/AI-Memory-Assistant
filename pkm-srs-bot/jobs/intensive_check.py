"""
Daily job: checks for intensive study folders whose exam date has passed.
Proactively asks Master whether to clean up, and auto-cleans after 3 days.
"""

import logging
from datetime import date

from config import load_env_settings, load_intensive_folders, save_intensive_folders
from core.intensive import cleanup_intensive_folder
from bot import messages

logger = logging.getLogger(__name__)


async def intensive_expiry_check_job(context):
    """
    Run daily at 7 AM. For each intensive folder whose exam date has passed:
    - If first time noticing: send a message asking Master if we should clean up.
      Set 'expiry_notified' flag on the folder.
    - If already notified 3+ days ago: auto-clean up silently and confirm.
    """
    settings = load_env_settings()
    folders = load_intensive_folders()

    if not folders:
        return

    today = date.today()
    changed = False

    for folder in folders:
        try:
            exam = date.fromisoformat(folder["exam_date"])
        except (ValueError, TypeError):
            continue

        if exam >= today:
            continue  # Not expired yet

        # This folder's exam has passed
        notified_date = folder.get("expiry_notified")

        if not notified_date:
            # First time — notify Master
            folder["expiry_notified"] = today.isoformat()
            changed = True

            try:
                await context.bot.send_message(
                    chat_id=settings.your_telegram_chat_id,
                    text=messages.intensive_exam_expired(folder["folder_name"]),
                    parse_mode="Markdown",
                )
                logger.info(
                    "Sent intensive expiry notification for '%s'.",
                    folder["folder_name"],
                )
            except Exception as e:
                logger.warning(
                    "Could not send intensive expiry notification for '%s': %s",
                    folder["folder_name"], e,
                )

        else:
            # Already notified — check if 3 days have passed
            try:
                notified = date.fromisoformat(notified_date)
                days_since = (today - notified).days

                if days_since >= 3:
                    # Save any pending notification flags BEFORE cleanup
                    # (cleanup does its own load/save which would lose our changes)
                    if changed:
                        save_intensive_folders(folders)
                        changed = False

                    # Auto-cleanup
                    result = cleanup_intensive_folder(
                        folder["folder_name"], settings.google_sheet_id
                    )
                    logger.info(
                        "Auto-cleaned intensive folder '%s' after 3 days: %s",
                        folder["folder_name"], result.get("message", "done"),
                    )

                    try:
                        await context.bot.send_message(
                            chat_id=settings.your_telegram_chat_id,
                            text=(
                                f"Master, since I did not hear back, I have automatically "
                                f"cleaned up the *{folder['folder_name']}* intensive folder. "
                                f"All notes have been marked as mastered.\n\n"
                                f"If this was premature, let me know and I can re-register it."
                            ),
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logger.warning("Could not send auto-cleanup notification: %s", e)

                    # The cleanup_intensive_folder already removed it from JSON,
                    # so we need to reload and break out to avoid modifying
                    # the list while iterating.
                    return  # Cleanest approach — re-check remaining folders tomorrow

            except (ValueError, TypeError):
                pass

    if changed:
        save_intensive_folders(folders)
