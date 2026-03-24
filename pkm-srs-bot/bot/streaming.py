"""
Streaming response utility — edits a Telegram message progressively
as LLM tokens arrive, creating a typing animation effect.
"""

import asyncio
import logging
import queue
import time

from telegram import Message
from telegram.constants import ParseMode
from telegram.error import BadRequest, TimedOut

logger = logging.getLogger(__name__)

# Minimum interval between Telegram message edits (seconds).
# Too fast = rate limited. Too slow = choppy animation.
EDIT_INTERVAL = 0.6

# Cursor shown at the end of partial messages
CURSOR = " ..."

# Sentinel to signal end of stream
_DONE = object()


async def stream_response(
    message: Message,
    client,
    model: str,
    messages: list[dict],
    temperature: float = 0.7,
    placeholder: Message | None = None,
) -> str:
    """
    Stream an LLM response with progressive Telegram message edits.

    1. Uses an existing placeholder or sends a new one ("...")
    2. Streams tokens from the LLM
    3. Edits the message every EDIT_INTERVAL seconds (plain text for speed)
    4. Final edit with Markdown formatting

    Returns the full response text.
    """
    if placeholder is None:
        placeholder = await message.reply_text("...", disable_notification=True)

    full_text = ""
    last_edit_time = 0.0
    last_edited_text = ""

    # Thread-safe queue for passing chunks from collector thread to async loop
    chunk_queue: queue.SimpleQueue = queue.SimpleQueue()

    try:
        stream = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            stream=True,
        )

        def _collect_chunks():
            try:
                for chunk in stream:
                    delta = chunk.choices[0].delta if chunk.choices else None
                    if delta and delta.content:
                        chunk_queue.put(delta.content)
            finally:
                chunk_queue.put(_DONE)

        # Run the sync streaming in a thread
        loop = asyncio.get_running_loop()
        collect_task = loop.run_in_executor(None, _collect_chunks)

        # Progressively edit the message as chunks arrive (plain text — no Markdown)
        done = False
        while not done:
            # Drain all available chunks
            got_new = False
            while True:
                try:
                    item = chunk_queue.get_nowait()
                    if item is _DONE:
                        done = True
                        break
                    full_text += item
                    got_new = True
                except queue.Empty:
                    break

            if got_new:
                now = time.time()
                if now - last_edit_time >= EDIT_INTERVAL and full_text != last_edited_text:
                    display_text = full_text + CURSOR
                    await _safe_edit(placeholder, display_text, use_markdown=False)
                    last_edit_time = now
                    last_edited_text = full_text

            if not done:
                await asyncio.sleep(0.1)

        # Wait for collector thread to finish
        await collect_task

    except Exception as e:
        logger.error("Streaming failed: %s", e)
        if not full_text:
            full_text = "Master, I understood your request but had trouble forming a response. I apologise."

    # Final edit — complete text WITH Markdown formatting, no cursor
    full_text = full_text.strip()
    if full_text:
        await _safe_edit(placeholder, full_text, use_markdown=True)

    return full_text


async def _safe_edit(message: Message, text: str, use_markdown: bool = True):
    """Edit a message, handling Markdown parse errors and rate limits."""
    if not text or not text.strip():
        return
    try:
        if use_markdown:
            await message.edit_text(text, parse_mode=ParseMode.MARKDOWN)
        else:
            await message.edit_text(text)
    except BadRequest as e:
        if "parse" in str(e).lower() or "can't" in str(e).lower():
            try:
                await message.edit_text(text)
            except Exception:
                pass
        elif "message is not modified" in str(e).lower():
            pass  # Same text, nothing to do
        else:
            logger.warning("Edit failed: %s", e)
    except TimedOut:
        pass  # Skip this edit, next one will catch up
    except Exception as e:
        logger.warning("Edit failed: %s", e)
