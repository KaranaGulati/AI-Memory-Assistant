"""
Configuration module.
Loads secrets from .env, runtime settings from config.json,
and validates everything with pydantic.
"""

import json
import logging
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
CONFIG_JSON_PATH = BASE_DIR / "config.json"
CONSTRAINTS_JSON_PATH = BASE_DIR / "constraints.json"
INTENSIVE_JSON_PATH = BASE_DIR / "data" / "intensive_folders.json"
PROMPTS_DIR = BASE_DIR / "prompts"
LOGS_DIR = BASE_DIR / "logs"
SCHEDULER_DB_PATH = BASE_DIR / "scheduler_jobs.sqlite"
SCHEDULER_STATE_PATH = BASE_DIR / "data" / "scheduler_state.json"

logger = logging.getLogger(__name__)


# ── Environment-based settings (secrets + paths) ──

class EnvSettings(BaseModel):
    telegram_bot_token: str
    openrouter_api_key: str = ""
    llm_base_url: str = "https://openrouter.ai/api/v1"
    llm_api_key: str = ""
    google_sheet_id: str = ""  # No longer required — data stored in local SQLite
    obsidian_vault_path: str
    max_topics_per_day: int = 3
    your_telegram_chat_id: int
    checkin_time: str = "22:00"
    fuzzy_match_threshold: int = 70

    @field_validator("telegram_bot_token")
    @classmethod
    def token_must_not_be_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is missing or empty. "
                "Set it in your .env file."
            )
        return v

    @field_validator("your_telegram_chat_id")
    @classmethod
    def chat_id_must_be_valid(cls, v: int) -> int:
        if v == 0:
            raise ValueError(
                "YOUR_TELEGRAM_CHAT_ID is missing or zero. "
                "Set it in your .env file. "
                "You can get it by messaging @userinfobot on Telegram."
            )
        return v

    @field_validator("obsidian_vault_path")
    @classmethod
    def vault_must_exist(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError(
                "OBSIDIAN_VAULT_PATH is missing or empty. "
                "Set it in your .env file."
            )
        p = Path(v)
        if not p.exists():
            raise ValueError(f"Obsidian vault path does not exist: {v}")
        return v

    @field_validator("checkin_time")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        parts = v.split(":")
        if len(parts) != 2:
            raise ValueError("CHECKIN_TIME must be HH:MM format")
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            raise ValueError("CHECKIN_TIME must be HH:MM format with numeric values")  # L4 fix
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("CHECKIN_TIME out of range")
        return v


# Bug #28 fix: cache settings so they're not re-parsed on every command
_cached_env_settings: Optional[EnvSettings] = None


def load_env_settings() -> EnvSettings:
    global _cached_env_settings
    if _cached_env_settings is not None:
        return _cached_env_settings

    # L3 fix: safe int conversion with descriptive errors
    def _safe_env_int(key: str, default: str) -> int:
        val = os.getenv(key, default)
        try:
            return int(val)
        except (ValueError, TypeError):
            raise ValueError(f"Environment variable {key}='{val}' is not a valid integer")

    _cached_env_settings = EnvSettings(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
        llm_base_url=os.getenv("LLM_BASE_URL", "http://localhost:11434/v1"),
        llm_api_key=os.getenv("LLM_API_KEY", "ollama"),
        google_sheet_id=os.getenv("GOOGLE_SHEET_ID", ""),
        obsidian_vault_path=os.getenv("OBSIDIAN_VAULT_PATH", ""),
        max_topics_per_day=_safe_env_int("MAX_TOPICS_PER_DAY", "3"),
        your_telegram_chat_id=_safe_env_int("YOUR_TELEGRAM_CHAT_ID", "0"),
        checkin_time=os.getenv("CHECKIN_TIME", "22:00"),
        fuzzy_match_threshold=_safe_env_int("FUZZY_MATCH_THRESHOLD", "70"),
    )
    return _cached_env_settings


# ── Atomic JSON helper (Fix #5) ──

def _atomic_json_write(path: Path, data) -> None:
    """Write JSON data atomically: write to temp file, then os.replace().
    Prevents corruption if the bot is killed mid-write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            # Clean up temp file on failure
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.error("Atomic write to %s failed: %s", path, e)
        raise


# ── Runtime config (config.json, mutable) ──

class RuntimeConfig(BaseModel):
    active_model: str = "google/gemini-2.5-flash"
    fast_model: str = "google/gemini-2.5-flash"
    max_topics_per_day: int = 3


def load_runtime_config() -> RuntimeConfig:
    if CONFIG_JSON_PATH.exists():
        with open(CONFIG_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return RuntimeConfig(**data)
    return RuntimeConfig()


def save_runtime_config(config: RuntimeConfig) -> None:
    # Fix #5: atomic write — write to temp file then rename
    _atomic_json_write(CONFIG_JSON_PATH, config.model_dump())


# ── Prompt loader ──

def load_prompt(filename: str) -> str:
    path = PROMPTS_DIR / filename
    if not path.exists():
        raise FileNotFoundError(f"Prompt file not found: {path}")
    return path.read_text(encoding="utf-8").strip()


def load_persona() -> str:
    return load_prompt("persona.txt")


# ── Constraint store ──

def load_constraints() -> list[dict]:
    if CONSTRAINTS_JSON_PATH.exists():
        with open(CONSTRAINTS_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):  # M3 fix: validate JSON is a list
            logger.warning("constraints.json is not a list — returning empty")
            return []
        return data
    return []


def save_constraints(constraints: list[dict]) -> None:
    # Fix #5: atomic write
    _atomic_json_write(CONSTRAINTS_JSON_PATH, constraints)


# ── Intensive folder store ──

def load_intensive_folders() -> list[dict]:
    if INTENSIVE_JSON_PATH.exists():
        with open(INTENSIVE_JSON_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):  # M3 fix: validate JSON is a list
            logger.warning("intensive_folders.json is not a list — returning empty")
            return []
        return data
    return []


def save_intensive_folders(folders: list[dict]) -> None:
    INTENSIVE_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Fix #5: atomic write
    _atomic_json_write(INTENSIVE_JSON_PATH, folders)


# ── Logging setup ──

def setup_logging() -> None:
    LOGS_DIR.mkdir(exist_ok=True)
    from logging.handlers import RotatingFileHandler

    handler = RotatingFileHandler(
        LOGS_DIR / "bot.log",
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=3,
        encoding="utf-8",
    )
    formatter = logging.Formatter(
        "%(asctime)s | %(name)s | %(levelname)s | %(message)s"
    )
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    # Also log to console during development
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)


# ── Expiry date parser for constraints ──

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2,
    "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def _parse_expiry_to_date(expiry_hint: str, added_date: date) -> str:
    """
    Best-effort parse of free-text expiry into ISO date string.
    Returns empty string if unparsable.
    """
    if not expiry_hint:
        return ""

    hint = expiry_hint.strip().lower()

    # ISO format: "2026-03-15"
    if re.match(r'^\d{4}-\d{2}-\d{2}$', hint):
        return hint

    # "March 15" / "Mar 15"
    m = re.match(r'^(\w+)\s+(\d{1,2})$', hint)
    if m and m.group(1) in _MONTHS:
        month = _MONTHS[m.group(1)]
        day = int(m.group(2))
        year = added_date.year
        try:
            d = date(year, month, day)
            if d < added_date:
                d = date(year + 1, month, day)
            return d.isoformat()
        except ValueError:
            pass

    # "15 March" / "15 Mar"
    m = re.match(r'^(\d{1,2})\s+(\w+)$', hint)
    if m and m.group(2) in _MONTHS:
        day = int(m.group(1))
        month = _MONTHS[m.group(2)]
        year = added_date.year
        try:
            d = date(year, month, day)
            if d < added_date:
                d = date(year + 1, month, day)
            return d.isoformat()
        except ValueError:
            pass

    # Relative: "X days", "X weeks"
    m = re.match(r'^(\d+)\s*(day|days|week|weeks)$', hint)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        if "week" in unit:
            n *= 7
        return (added_date + timedelta(days=n)).isoformat()

    # "end of week" / "end of this week" → next Sunday
    if "end of" in hint and "week" in hint:
        days_until_sunday = (6 - added_date.weekday()) % 7
        if days_until_sunday == 0:
            days_until_sunday = 7
        return (added_date + timedelta(days=days_until_sunday)).isoformat()

    # "end of month" — returns last day of the current month
    if "end of" in hint and "month" in hint:
        if added_date.month == 12:
            return date(added_date.year, 12, 31).isoformat()
        else:
            return (date(added_date.year, added_date.month + 1, 1) - timedelta(days=1)).isoformat()

    # "tomorrow"
    if hint == "tomorrow":
        return (added_date + timedelta(days=1)).isoformat()

    # "today" / "tonight"
    if hint in ("today", "tonight"):
        return added_date.isoformat()

    return ""  # Could not parse
