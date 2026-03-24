"""
Recursive vault search, fuzzy match, and .md → structured dict parser.
"""

import logging
import re
from pathlib import Path
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)


def search_vault(vault_path: str, query: str, threshold: int = 70) -> list[dict]:
    """
    Recursively search the Obsidian vault for .md files matching the query.
    Returns a list of matches sorted by score descending.
    Each match: {"name": "Note Name", "path": "/full/path.md", "score": 94}
    """
    vault = Path(vault_path)
    matches = []

    for md_file in vault.rglob("*.md"):
        name = md_file.stem  # filename without .md
        score = fuzz.token_sort_ratio(query.lower(), name.lower())
        if score >= threshold:
            matches.append({
                "name": name,
                "path": str(md_file),
                "score": score,
            })

    matches.sort(key=lambda x: x["score"], reverse=True)
    logger.info(
        "Vault search for '%s': %d matches above threshold %d",
        query, len(matches), threshold,
    )
    return matches


def search_vault_folders(vault_path: str, query: str, threshold: int = 60) -> list[dict]:
    """
    Recursively search the Obsidian vault for folders matching the query.
    Returns a list of matches sorted by score descending.
    Each match: {"name": "SAT", "path": "/full/path/SAT", "score": 92}
    """
    vault = Path(vault_path)
    matches = []

    for item in vault.rglob("*"):
        if not item.is_dir():
            continue
        # Skip hidden folders and common non-content dirs
        # M11 fix: guard against ValueError if item is a symlink outside vault
        try:
            rel_parts = item.relative_to(vault).parts
        except ValueError:
            continue
        if any(part.startswith(".") for part in rel_parts):
            continue
        name = item.name
        score = fuzz.token_sort_ratio(query.lower(), name.lower())
        if score >= threshold:
            matches.append({
                "name": name,
                "path": str(item),
                "score": score,
            })

    matches.sort(key=lambda x: x["score"], reverse=True)
    logger.info(
        "Vault folder search for '%s': %d matches above threshold %d",
        query, len(matches), threshold,
    )
    return matches


def parse_note(file_path: str) -> dict:
    """
    Parse a .md file into a structured dict.
    Structure: { "title": "...", "sections": [ { "heading": "...", "level": N, "content": "..." }, ... ] }
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Note file not found: {file_path}")

    text = path.read_text(encoding="utf-8", errors="replace")  # M10 fix: handle non-UTF-8 files
    lines = text.split("\n")

    title = path.stem
    sections = []
    current_section = None

    for line in lines:
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading_match:
            # Save previous section
            if current_section:
                current_section["content"] = current_section["content"].strip()
                sections.append(current_section)
            level = len(heading_match.group(1))
            heading_text = heading_match.group(2).strip()
            current_section = {
                "heading": heading_text,
                "level": level,
                "content": "",
            }
        else:
            if current_section is None:
                # Content before first heading
                current_section = {
                    "heading": title,
                    "level": 0,
                    "content": "",
                }
            current_section["content"] += line + "\n"

    # Don't forget the last section
    if current_section:
        current_section["content"] = current_section["content"].strip()
        sections.append(current_section)

    return {
        "title": title,
        "file_path": file_path,
        "sections": sections,
        "full_text": text,
    }


def note_content_for_llm(parsed_note: dict) -> str:
    """
    Convert a parsed note dict into a clean text string for LLM consumption.
    """
    parts = [f"# {parsed_note['title']}\n"]
    for section in parsed_note["sections"]:
        if section["level"] > 0:
            prefix = "#" * section["level"]
            parts.append(f"{prefix} {section['heading']}")
        if section["content"]:
            parts.append(section["content"])
        parts.append("")  # blank line
    return "\n".join(parts)
