"""
One-time migration: Google Sheets → SQLite.
Reads all rows from the Google Sheet and inserts them into the local SQLite database.

Usage:
    python migrate_sheets_to_sqlite.py

Requires:
    - secrets/*.json (Google service account key)
    - GOOGLE_SHEET_ID in .env
    - gspread + google-auth installed
"""

import os
import sys
import sqlite3
from pathlib import Path
from datetime import date

from dotenv import load_dotenv

load_dotenv()

# Paths
BASE_DIR = Path(__file__).resolve().parent
SECRETS_DIR = BASE_DIR / "secrets"
DB_PATH = BASE_DIR / "data" / "pkm_srs.db"

SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "")
if not SHEET_ID:
    print("ERROR: GOOGLE_SHEET_ID not set in .env")
    sys.exit(1)


def get_sheet_rows():
    """Fetch all rows from Google Sheets using gspread."""
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]

    # Find service account key
    json_files = list(SECRETS_DIR.glob("*.json"))
    if not json_files:
        print(f"ERROR: No JSON key file found in {SECRETS_DIR}")
        sys.exit(1)

    key_path = json_files[0]
    print(f"Using service account key: {key_path.name}")

    creds = Credentials.from_service_account_file(str(key_path), scopes=scopes)
    client = gspread.authorize(creds)

    spreadsheet = client.open_by_key(SHEET_ID)
    ws = spreadsheet.sheet1
    rows = ws.get_all_values()

    print(f"Fetched {len(rows)} rows (including header)")
    return rows


def migrate():
    """Read from Sheets, write to SQLite."""
    rows = get_sheet_rows()

    if len(rows) <= 1:
        print("No data rows found (only header). Nothing to migrate.")
        return

    # Ensure data dir exists
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Initialize SQLite
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            note_name       TEXT    NOT NULL,
            date_studied    TEXT    NOT NULL,
            session_type    TEXT    NOT NULL DEFAULT 'Study',
            confidence_level TEXT   DEFAULT '',
            weak_areas      TEXT    DEFAULT '',
            theoretical_score REAL  DEFAULT 0.0,
            mcq_score       REAL    DEFAULT 0.0,
            next_revision_date TEXT,
            revision_count  INTEGER DEFAULT 0,
            status          TEXT    DEFAULT 'Active',
            model_used      TEXT    DEFAULT '',
            notes_field     TEXT    DEFAULT '',
            created_at      TEXT    DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_note_name
            ON sessions (note_name COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_sessions_next_revision_date
            ON sessions (next_revision_date);
        CREATE INDEX IF NOT EXISTS idx_sessions_status
            ON sessions (status);
    """)

    # Check if there's already data
    existing = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    if existing > 0:
        print(f"WARNING: Database already has {existing} rows.")
        answer = input("Continue and add more? (y/n): ").strip().lower()
        if answer != "y":
            print("Aborted.")
            conn.close()
            return

    # Parse and insert rows (skip header)
    inserted = 0
    skipped = 0
    for i, row in enumerate(rows[1:], start=2):
        # Pad to 12 columns
        while len(row) < 12:
            row.append("")

        note_name = row[0].strip()
        if not note_name:
            skipped += 1
            continue

        # Parse fields
        date_studied = row[1].strip() or date.today().isoformat()
        session_type = row[2].strip() or "Study"
        confidence_level = row[3].strip() or ""
        weak_areas = row[4].strip()
        try:
            theoretical_score = float(row[5]) if row[5].strip() else 0.0
        except ValueError:
            theoretical_score = 0.0
        try:
            mcq_score = float(row[6]) if row[6].strip() else 0.0
        except ValueError:
            mcq_score = 0.0
        next_revision_date = row[7].strip() or None
        try:
            revision_count = int(row[8]) if row[8].strip() else 0
        except ValueError:
            revision_count = 0
        status = row[9].strip() or "Active"
        model_used = row[10].strip()
        notes_field = row[11].strip()

        # Strip the formula-injection prefix that was added for Google Sheets
        if weak_areas.startswith("'"):
            weak_areas = weak_areas[1:]
        if notes_field.startswith("'"):
            notes_field = notes_field[1:]
        if note_name.startswith("'"):
            note_name = note_name[1:]

        conn.execute(
            """INSERT INTO sessions
               (note_name, date_studied, session_type, confidence_level,
                weak_areas, theoretical_score, mcq_score, next_revision_date,
                revision_count, status, model_used, notes_field)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                note_name, date_studied, session_type, confidence_level,
                weak_areas, theoretical_score, mcq_score, next_revision_date,
                revision_count, status, model_used, notes_field,
            ),
        )
        inserted += 1

    conn.commit()
    conn.close()

    print(f"\nMigration complete!")
    print(f"  Inserted: {inserted} rows")
    print(f"  Skipped:  {skipped} empty rows")
    print(f"  Database: {DB_PATH}")


if __name__ == "__main__":
    migrate()
