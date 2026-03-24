"""
Shared utilities for LLM response parsing and client management.
Centralises code-fence stripping, JSON extraction, and LLM client
creation so every caller behaves consistently.
"""

import json
import re
import logging

from openai import OpenAI

logger = logging.getLogger(__name__)


# ── Centralised LLM client & prompt helpers ──

def get_llm_client() -> OpenAI:
    """Return an OpenAI-compatible client configured for the active LLM backend.
    Reads base_url and api_key from environment settings (defaults to OpenRouter)."""
    from config import load_env_settings
    settings = load_env_settings()
    return OpenAI(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
    )


def prepare_system_prompt(prompt: str) -> str:
    """Wrapper for system prompts — allows future provider-specific tweaks."""
    return prompt


def strip_code_fences(text: str) -> str:
    """
    Remove markdown code fences from LLM responses.
    Handles:
      - ```json ... ```
      - ``` ... ```
      - Extra whitespace/newlines before/after fences
      - Fences with language tags (```json, ```python, etc.)
    """
    text = text.strip()

    # Pattern: ```<optional lang>\n...\n```
    # Use DOTALL so . matches newlines
    m = re.match(r'^```\w*\s*\n?(.*?)\n?\s*```\s*$', text, re.DOTALL)
    if m:
        return m.group(1).strip()

    # Fallback: starts with ``` but regex didn't match perfectly
    if text.startswith("```"):
        # Remove first line (```json or ```)
        lines = text.split("\n", 1)
        if len(lines) > 1:
            inner = lines[1]
        else:
            inner = text[3:]  # just strip the ```
        # Remove trailing ```
        inner = inner.rstrip()
        if inner.endswith("```"):
            inner = inner[:-3]
        return inner.strip()

    return text


def _fix_trailing_commas(text: str) -> str:
    """Remove trailing commas before } or ] that LLMs sometimes produce.
    Handles: ,} ,] , } , ] and variants with whitespace/newlines."""
    return re.sub(r',\s*([}\]])', r'\1', text)


def parse_llm_json(raw: str, context_label: str = "LLM") -> dict:
    """
    Strip code fences and parse JSON from an LLM response.
    Raises json.JSONDecodeError if parsing fails.
    """
    cleaned = strip_code_fences(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        # Try fixing trailing commas (very common LLM JSON issue)
        fixed = _fix_trailing_commas(cleaned)
        if fixed != cleaned:
            try:
                return json.loads(fixed)
            except json.JSONDecodeError:
                pass

        # Try to find the outermost balanced { ... } using bracket counting
        # This avoids the old regex fallback that could return inner fragments
        best = _find_outermost_json(cleaned)
        if best:
            try:
                return json.loads(best)
            except json.JSONDecodeError:
                # Also try fixing trailing commas on the extracted block
                fixed_best = _fix_trailing_commas(best)
                try:
                    return json.loads(fixed_best)
                except json.JSONDecodeError:
                    pass

        # Final fallback: try rfind-based extraction (last { to last })
        start = cleaned.rfind('{')
        end = cleaned.rfind('}')
        if start != -1 and end > start:
            snippet = cleaned[start:end + 1]
            try:
                return json.loads(snippet)
            except json.JSONDecodeError:
                fixed_snippet = _fix_trailing_commas(snippet)
                try:
                    return json.loads(fixed_snippet)
                except json.JSONDecodeError:
                    pass

        logger.error("%s: Could not parse JSON after cleanup.\nRaw: %s", context_label, raw[:500])
        raise


def _find_outermost_json(text: str) -> str | None:
    """Find the outermost balanced { ... } in text using bracket counting.
    Returns the substring or None if not found."""
    start = text.find('{')
    if start == -1:
        return None

    depth = 0
    in_string = False
    escape_next = False

    for i in range(start, len(text)):
        c = text[i]
        if escape_next:
            escape_next = False
            continue
        if c == '\\' and in_string:
            escape_next = True
            continue
        if c == '"' and not escape_next:
            in_string = not in_string
            continue
        if in_string:
            continue
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return text[start:i + 1]

    return None
