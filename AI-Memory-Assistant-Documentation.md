# AI Memory Assistant - Complete System Documentation

> A personal, AI-powered spaced repetition system that lives inside Telegram. It reads your Obsidian vault, generates quizzes from your notes, tracks everything in Google Sheets, and schedules revision reminders using the Ebbinghaus forgetting curve.

---

## Table of Contents

1. [What This System Is](#1-what-this-system-is)
2. [How It All Fits Together](#2-how-it-all-fits-together)
3. [Directory Structure](#3-directory-structure)
4. [Configuration & Secrets](#4-configuration--secrets)
5. [The Message Flow - From Telegram to Action](#5-the-message-flow---from-telegram-to-action)
6. [Natural Language Router](#6-natural-language-router)
7. [The Conversation State Machine (Quiz Flow)](#7-the-conversation-state-machine-quiz-flow)
8. [Quiz System - Question Generation & Evaluation](#8-quiz-system---question-generation--evaluation)
9. [Spaced Repetition Engine (Forgetting Curve)](#9-spaced-repetition-engine-forgetting-curve)
10. [Scheduling System](#10-scheduling-system)
11. [Intensive Study Mode (Exam Prep)](#11-intensive-study-mode-exam-prep)
12. [Google Sheets Integration](#12-google-sheets-integration)
13. [Reminder System](#13-reminder-system)
14. [Evening Check-in](#14-evening-check-in)
15. [Command Reference](#15-command-reference)
16. [Data Storage & Persistence](#16-data-storage--persistence)
17. [Safety & Resilience](#17-safety--resilience)
18. [Key Formulas & Algorithms](#18-key-formulas--algorithms)
19. [LLM Prompts](#19-llm-prompts)
20. [Dependencies & Tech Stack](#20-dependencies--tech-stack)

---

## 1. What This System Is

The AI Memory Assistant is a **Telegram bot** that acts as a personal study companion. It combines three powerful ideas:

- **Obsidian vault integration** - It reads your markdown notes directly from your Obsidian vault (synced via Google Drive), so it always knows what you're studying.
- **AI-powered quizzing** - It generates theoretical and multiple-choice questions from your notes using an LLM, then evaluates your answers and identifies weak areas.
- **Spaced repetition scheduling** - It uses the Ebbinghaus forgetting curve to calculate when you'll start forgetting something, and sends you Telegram reminders at the optimal moment to review.

The bot addresses you as "Master" and runs 24/7 on your local machine. It understands natural language - you don't need to memorize commands. You can say things like "quiz me on cognitive load" or "I'm free after 5" and it understands.

### What It Can Do

- Read and search your Obsidian vault (markdown notes on Google Drive)
- Track every study session in Google Sheets (date, confidence, scores, weak areas)
- Generate quiz questions (theoretical + MCQ) from note content
- Evaluate your answers and score them
- Calculate optimal next revision dates using spaced repetition math
- Send autonomous reminders at scheduled times
- Run evening check-ins to plan tomorrow's study schedule
- Understand natural language (22 different intents)
- Remember recent conversation context (persists across restarts)
- Manage intensive study folders for exam preparation

### What It Cannot Do

- Browse the internet or access websites
- Edit your Obsidian notes (read-only access)
- Send emails or interact with apps outside Telegram
- Access your calendar directly (but you can tell it your schedule)
- Modify the Google Sheet structure (fixed columns)

---

## 2. How It All Fits Together

Here's the high-level architecture:

```
                        +--------------+
                        |   Telegram   |
                        |   (User)     |
                        +------+-------+
                               |
                     Natural Language Message
                               |
                        +------v-------+
                        |   main.py    |  <-- Entry point
                        | (on_message) |
                        +------+-------+
                               |
                 +-------------v--------------+
                 |     NL Router (LLM)        |
                 |  Detects 1 of 22 intents   |
                 +-------------+--------------+
                               |
                    +----------v-----------+
                    |   _dispatch_action()  |  <-- Routes to handler
                    +----------+-----------+
                               |
          +--------------------+--------------------+
          |                    |                    |
    +-----v-----+      +------v------+      +------v------+
    | Quiz Flow |      | Sheet Ops   |      | Reminders   |
    | (convo.py)|      | (reader.py  |      | (dispatcher |
    | 12 states |      |  writer.py) |      |  store.py)  |
    +-----+-----+      +------+------+      +------+------+
          |                    |                    |
    +-----v-----+      +------v------+      +------v------+
    | LLM Calls |      | Google      |      | APScheduler |
    | question  |      | Sheets API  |      | Job Queue   |
    | evaluator |      | (gspread)   |      |             |
    | scheduler |      +-------------+      +-------------+
    +-----------+
          |
    +-----v-----------+
    | Obsidian Vault   |
    | (Google Drive)   |
    | .md file parsing |
    +------------------+
```

### Data flows through these layers:

1. **User sends a Telegram message** (natural language or /command)
2. **NL Router** classifies the intent using an LLM call
3. **Dispatch handler** routes to the right action (quiz, schedule, status check, etc.)
4. **Core modules** do the work (generate questions, evaluate answers, compute retention)
5. **Google Sheets** stores all session data permanently
6. **APScheduler** manages timed reminders
7. **Response** is sent back to Telegram

---

## 3. Directory Structure

```
pkm-srs-bot/
|
|-- main.py                  # Bot entry point - registers all handlers, starts jobs
|-- config.py                # Configuration loading (.env, config.json, constraints)
|-- launcher.py              # Simple launcher script
|
|-- bot/                     # Telegram conversation & command handlers
|   |-- conversation.py      # 12-state ConversationHandler (quiz flow)
|   |-- handlers.py          # All /command handlers (/notes, /add, /pause, etc.)
|   |-- keyboards.py         # Inline keyboard button definitions
|   |-- messages.py          # All user-facing text strings
|
|-- core/                    # Core learning algorithms
|   |-- nl_router.py         # LLM-powered intent detection + conversation memory
|   |-- note_parser.py       # Obsidian vault search (fuzzy match) + markdown parsing
|   |-- question_gen.py      # LLM: generates quiz questions (theoretical + MCQ)
|   |-- evaluator.py         # LLM: evaluates answers, scores, identifies weak areas
|   |-- scheduler.py         # LLM: calculates optimal next revision date
|   |-- retention.py         # Pure math: Ebbinghaus forgetting curve (no LLM)
|   |-- intensive.py         # Intensive study mode for exams/deadlines
|   |-- llm_utils.py         # Shared LLM utilities (JSON parsing, code fence stripping)
|
|-- models/                  # Pydantic data models
|   |-- session.py           # SessionData, QuestionResult (in-memory quiz state)
|   |-- note_record.py       # NoteRecord (maps to one Google Sheets row)
|   |-- schedule_plan.py     # DailySchedulePlan, ScheduledSlot
|
|-- sheets/                  # Google Sheets integration
|   |-- client.py            # Singleton gspread client + service account auth
|   |-- reader.py            # Read notes, history, due/overdue (with 30s cache)
|   |-- writer.py            # Write session rows with retry + duplicate detection + reset sessions
|
|-- jobs/                    # Background scheduled jobs
|   |-- reminder_dispatcher.py   # APScheduler: sends revision reminders at set times
|   |-- reminder_store.py        # Persistent JSON store for reminders (survives restarts)
|   |-- constraint_cleanup.py    # Daily cleanup of expired scheduling constraints
|   |-- intensive_check.py       # Daily validation of intensive study folders
|
|-- checkin/                 # Evening check-in system
|   |-- evening_checkin.py   # 10 PM check-in job (what's due, availability question)
|   |-- time_planner.py      # LLM: plans daily revision schedule from availability
|
|-- prompts/                 # LLM system prompts (text files)
|   |-- persona.txt          # Bot character definition ("Master", tone, capabilities)
|   |-- nl_router.txt        # Intent detection rules (22 intents with examples)
|   |-- question_gen.txt     # Question generation rules and format
|   |-- evaluator.txt        # Answer evaluation for WTW mode
|   |-- evaluator_concept.txt # Answer evaluation for Concept mode
|   |-- evaluator_application.txt # Answer evaluation for Application mode
|   |-- key_points.txt       # Extract key facts from notes (evaluation pass 1 — WTW)
|   |-- key_concepts.txt     # Extract key concepts for Concept mode (eval pass 1)
|   |-- key_applications.txt # Extract application skills for Application mode (eval pass 1)
|   |-- judge.txt            # Score discussion/argument answers
|   |-- scheduler.txt        # Next revision date reasoning
|   |-- time_planner.txt     # Daily schedule planning from availability
|
|-- data/                    # Runtime JSON data (created automatically)
|   |-- conversation_history.json    # Last 10 conversation exchanges
|   |-- intensive_folders.json       # Registered intensive study folders
|   |-- session_recovery.json        # Crash recovery state for active quiz
|   |-- pending_reminders.json       # Scheduled reminders (persistent)
|
|-- secrets/                 # Google service account key (not in version control)
|   |-- <service-account>.json
|
|-- logs/                    # Log files
|   |-- bot.log
|
|-- .env                     # Environment secrets (not in version control)
|-- .env.example             # Template showing required variables
|-- config.json              # Runtime config (active LLM model, max topics)
|-- constraints.json         # Active scheduling constraints
|-- requirements.txt         # Python dependencies
|-- dashboard.html           # Optional web dashboard
|-- dashboard_server.py      # Dashboard server
```

---

## 4. Configuration & Secrets

### `.env` - Environment Variables

```env
TELEGRAM_BOT_TOKEN=8211xxxxx:AAExxxxx     # Telegram Bot API token
OPENROUTER_API_KEY=sk-or-v1-xxxxx         # OpenRouter API key for LLM calls
GOOGLE_SHEET_ID=1ABCxxxxx                  # Google Sheets document ID
OBSIDIAN_VAULT_PATH=G:\My Drive\Obsidian Vault   # Local path to your vault
MAX_TOPICS_PER_DAY=3                       # Max revision sessions per day
YOUR_TELEGRAM_CHAT_ID=123456789            # Your Telegram user ID (bot only responds to this)
CHECKIN_TIME=22:00                         # Evening check-in time (24h format)
FUZZY_MATCH_THRESHOLD=70                   # Note search fuzzy match threshold (0-100)
```

These are loaded by `config.py` into a validated Pydantic model (`EnvSettings`).

### `config.json` - Runtime Config

```json
{
  "active_model": "openai/gpt-4o",
  "max_topics_per_day": 3
}
```

This is mutable at runtime - you can change the model with `/model` or via natural language.

### `constraints.json` - Scheduling Constraints

```json
[
  {
    "text": "SAT exam on March 12",
    "added": "2026-03-01",
    "expiry": "March 12",
    "expiry_date": "2026-03-12"
  }
]
```

Constraints are rules the scheduler respects (exam dates, busy periods, limits). They expire automatically via daily cleanup.

### `secrets/` - Google Service Account

Contains the Google Cloud service account JSON key file. The bot uses `gspread` with service account credentials to read/write the tracking spreadsheet. The sheet must be shared with the service account email.

---

## 5. The Message Flow - From Telegram to Action

Every message you send follows this path:

### Step 1: Message arrives at `on_message()` in `main.py`

```
You: "Check my SAT folder, I added new notes"
        |
        v
    on_message() handler
```

The bot first checks if you're the authorized user (chat ID must match `.env`). If you're in an active conversation flow (quiz, check-in), those handlers take priority.

### Step 2: Intent Detection via NL Router

```python
# In main.py on_message():
action = detect_intent(user_text)
# Returns: {"action": "rescan_intensive", "folder_query": "SAT"}
```

The NL Router (`core/nl_router.py`) sends your message to the LLM along with:
- Current date and time
- Notes due today
- Overdue notes
- Active constraints
- Intensive folder info
- Recent conversation history (for context)

The LLM returns a structured JSON with the detected intent.

### Step 3: Dispatch to Handler

```python
# In _dispatch_action():
if intent == "rescan_intensive":
    result = rescan_intensive_folder(folder_query, sheet_id)
    # ...format response...
```

The `_dispatch_action()` function (the heart of `main.py`) routes to one of 22 intent handlers.

### Step 4: Generate Natural Response

The raw action result is passed to `generate_conversational_response()` which uses the LLM + persona prompt to produce a natural, in-character response.

### Step 5: Send Reply & Save History

```python
await _safe_reply(update.message, response)
add_to_history("assistant", response)
```

The response is sent to Telegram with Markdown formatting (falls back to plain text if Markdown parsing fails). Both user message and bot response are saved to conversation history.

---

## 6. Natural Language Router

**File**: `core/nl_router.py` | **Prompt**: `prompts/nl_router.txt`

The NL Router is the brain that understands what you mean. It's an LLM call that classifies your message into one of 22 intents:

| # | Intent | What It Means | Example |
|---|--------|--------------|---------|
| 1 | `log_study` | You studied something | "I just finished reading dual coding" |
| 2 | `start_revision` | Start a quiz right now | "Quiz me on cognitive load" |
| 3 | `reschedule` | Move/delay reminders | "Push the 3pm one to after 5" |
| 4 | `update_availability` | Tell the bot your schedule | "I'm busy from 1 to 3" |
| 5 | `add_constraint` | Add a scheduling rule | "I have an exam on March 15" |
| 6 | `check_status` | Ask what's due | "What do I have today?" |
| 7 | `manage_note` | Pause/resume/master/reset notes | "Pause cognitive load for now", "Reset Chapter 1 sessions to zero" |
| 8 | `add_note` | Add/register new notes to tracking | "Add Chapter 1, Chapter 2 and Introduction to my notes list" |
| 9 | `switch_model` | Change the LLM model | "Switch to GPT-4" |
| 10 | `self_info` | Ask about bot capabilities | "What can you do?" |
| 11 | `custom_reminder` | Schedule a one-off reminder | "Remind me at 3pm to drink water" |
| 12 | `confirm_action` | Say yes to something | "Yes, do it" |
| 13 | `list_reminders` | Show pending reminders | "What reminders do I have?" |
| 14 | `cancel_reminder` | Cancel reminders | "Cancel the cognitive load reminder" |
| 15 | `wake_up` | Plan today's schedule | "I just woke up" |
| 16 | `start_intensive` | Register exam prep folder | "My SAT is in 2 weeks" |
| 17 | `shift_exam_date` | Update an exam date | "SAT moved to March 25" |
| 18 | `list_intensive_folders` | Show active exam preps | "What exams am I prepping for?" |
| 19 | `remove_intensive` | Stop tracking a folder | "Remove SAT from intensive" |
| 20 | `rescan_intensive` | Check for new files in folder | "I added new notes to the SAT folder" |
| 21 | `casual_chat` | Just chatting | "Thanks", "Good morning" |
| 22 | `unclear` | Can't understand | (asks for clarification) |

### Conversation Memory

The router maintains a persistent conversation history (last 10 exchanges) stored in `data/conversation_history.json`. This allows context-aware understanding:

- **Staleness filter**: Messages older than 2 hours are excluded from context
- **Selective inclusion**: History is only sent to the LLM when the message likely needs context (short affirmative messages like "yes" always get context)
- **Persists across restarts**: History is loaded from disk on bot startup

---

## 7. The Conversation State Machine (Quiz Flow)

**File**: `bot/conversation.py` (~1660 lines)

When you start a study or revision session, the bot enters a multi-turn conversation with 12 states:

```
                    /studied [note]  or  /revise [note]
                              |
                    +---------v---------+
                    |   CONFIRM_NOTE    |  "Is this the right note?"
                    |   (Yes / No)      |
                    +---------+---------+
                              |
                   +----------v----------+
                   |    SELECT_NOTE      |  (only if multiple matches)
                   |    Pick from list   |
                   +----------+----------+
                              |
                   +----------v----------+
                   |    INTAKE_WHEN      |  "When did you study this?"
                   +----------+----------+
                              |
                   +----------v----------+
                   |  INTAKE_CONFIDENCE  |  [Low] [Moderate] [Good] [High]
                   +----------+----------+
                              |
                   +----------v----------+
                   |  INTAKE_WEAK_AREAS  |  "Any weak areas?"
                   +----------+----------+
                              |
                   +----------v----------+
                   |  INTAKE_SIDE_NOTES  |  "Any side notes?"
                   +----------+----------+
                              |
                   +----------v----------+
                   |     QUIZ_MODE       |  [🎯 Concept] [📝 WTW] [🔧 Application]
                   +----------+----------+
                              |
                   +----------v----------+
                   |     QUIZ_READY      |  "Ready to start?"
                   +----------+----------+
                              |
              +--- LLM generates questions ---+
              |                               |
    +---------v---------+          +----------v----------+
    |  QUIZ_THEORETICAL |          |      QUIZ_MCQ       |
    |  Answer in text   |          |  Tap A / B / C / D  |
    |  (loops for each) |          |  (loops for each)   |
    +---------+---------+          +----------+----------+
              |                               |
              +---------- merge -------------+
                              |
                   +----------v----------+
                   |    QUIZ_DISCUSS     |  (optional: argue your answer)
                   +----------+----------+
                              |
                   +----------v----------+
                   |   SESSION COMPLETE   |
                   | Write to sheet       |
                   | Schedule next review |
                   | Show summary         |
                   +---------------------+
```

### Three Quiz Modes

- **🎯 Concept Mode**: Tests deep understanding. Questions like "Why does X lead to Y?" Never asks for definitions.
- **📝 WTW (Word-to-Word) Mode**: Tests recall and precision. Questions like "What is X?" and "Explain the difference between A and B." (Formerly called "Study Mode")
- **🔧 Application Mode**: Reads concepts/strategies from your notes, then generates novel scenarios where you must *apply* those concepts. For example, if your notes teach SAT vocabulary strategies, Application mode gives you a new passage excerpt and asks you to use the strategy to solve it.

> **Backward compatibility**: The old "Study" mode name is still accepted via natural language (typing "study" maps to WTW). Session recovery files with `"study"` mode are automatically loaded as `"wtw"`.

### Session Recovery

After each step, the quiz state is saved to `data/session_recovery.json`. If the bot crashes mid-quiz, it can resume from the last step. Recovery state expires after 24 hours.

### Safety Guards (Chaos Monkey Fixes)

The conversation handler includes several guards against user-induced chaos:

- **Double-tap guard**: Tracks `_theo_last_processed` and `_mcq_last_processed` to prevent processing the same answer twice
- **Processing flag**: `_processing` flag prevents new input while an LLM call is in progress
- **Session-bound MCQ buttons**: Each quiz session gets a timestamp (`_session_ts`). MCQ callback data includes this timestamp (`mcq_1709492400_A`), so old buttons from previous quizzes are ignored
- **Natural language cancel**: Phrases like "never mind", "stop", "quit", "cancel" during a quiz exit the session instead of being graded as answers

---

## 8. Quiz System - Question Generation & Evaluation

### Question Generation

**File**: `core/question_gen.py` | **Prompt**: `prompts/question_gen.txt`

The LLM generates two types of questions from your note content:

1. **Theoretical questions** - Open-ended, answered in text
2. **MCQ questions** - Multiple choice (A/B/C/D), with one correct answer

**Dynamic question count** scales with note size:

| Note Size | Word Count | Base Questions | Section Bonus | Total (each type) |
|-----------|-----------|---------------|--------------|-------------------|
| Small | < 500 words | 2 | +0-2 based on sections | 2-4 |
| Medium | 500-1500 | 3 | +0-2 | 3-5 |
| Large | 1500-3000 | 4 | +0-2 | 4-6 |
| Very Large | 3000+ | 5 | +0-2 | 5-7 |

Section bonus: +1 for 3-5 sections, +2 for 6+ sections. Total capped at 7.

### Adaptive Difficulty

Difficulty is computed from your recent performance on each note:

```
                    Last 3 sessions average score
                              |
              +---------------+---------------+
              |               |               |
         avg < 0.50      0.50 - 0.79      avg >= 0.80
         or 1st session                   and 3+ sessions
              |               |               |
           EASY           MODERATE           HARD
```

- **EASY**: Foundational concepts, simple phrasing, clearly distinguishable MCQ distractors
- **MODERATE**: Mix of foundations and application, cause-and-effect reasoning
- **HARD**: Edge cases, synthesis, misconceptions, nuanced distinctions, +1-2 bonus questions

### Answer Evaluation

**File**: `core/evaluator.py` | **Prompts**: `evaluator.txt`, `evaluator_concept.txt`, `evaluator_application.txt`, `key_points.txt`, `key_concepts.txt`, `key_applications.txt`

Evaluation is a **two-pass process**, with mode-specific prompts:

**Pass 1 - Key Point/Concept/Skill Extraction**: The LLM reads your note content and extracts what's relevant to the question:
- **WTW mode** → `key_points.txt` — extracts key facts for word-to-word recall
- **Concept mode** → `key_concepts.txt` — extracts key concepts for deep understanding
- **Application mode** → `key_applications.txt` — extracts strategies/rules the student must *apply* to the scenario

**Pass 2 - Answer Judging**: The LLM compares your answer against the extracted checklist and assigns:
- A **score** (0.0 to 1.0)
- **Weak areas** identified from gaps in your answer
- **Feedback** explaining what you got right/wrong

Each mode uses its own evaluator prompt:
- **WTW** → `evaluator.txt` — scores word-to-word recall and precision
- **Concept** → `evaluator_concept.txt` — scores understanding of why/how
- **Application** → `evaluator_application.txt` — scores whether you identified the right approach AND applied it correctly. Distinguishes: right approach + right execution = full, right approach + wrong execution = partial, right answer + wrong reasoning = partial, wrong approach = wrong

The evaluator is calibrated against your history:
- It knows your average scores (improving, declining, or stable)
- It knows your previously identified weak areas
- This prevents score inflation or deflation over time

### Discussion Phase

After answering, you can optionally discuss/argue your answer. The `judge_discussion()` function uses the LLM to evaluate your argument and may adjust your score if you make a valid point.

---

## 9. Spaced Repetition Engine (Forgetting Curve)

**File**: `core/retention.py` (pure math, no LLM calls)

This is the mathematical heart of the system. It implements the **Ebbinghaus exponential decay model**:

### The Core Formula

```
R(t) = e^(-t/S)
```

Where:
- **R** = retention (0 to 1) - probability you still remember the material
- **t** = days since your last review
- **S** = memory stability (in days) - how strong the memory trace is

### How Stability Grows

Stability starts at **1.5 days** after your first study session. Each time you review, stability grows based on three factors:

```
S_new = S_old * (1 + score_factor * interval_factor * confidence_factor)
```

| Factor | What It Measures | Range |
|--------|-----------------|-------|
| `score_factor` | Average of your theoretical + MCQ scores | 0.0 - 1.0 |
| `interval_factor` | How long you waited before reviewing (rewards spacing) | 0.0 - 2.0 |
| `confidence_factor` | Your self-reported confidence | 0.6 - 1.2 |

**Interval factor** is the key insight: `min(actual_interval / S_old, 2.0)`. Successfully retrieving a memory after a longer gap makes it more durable - this is the "desirable difficulty" principle.

**Confidence multipliers**:
| Confidence | Factor |
|-----------|--------|
| Low | 0.6 |
| Moderate | 0.8 |
| Good | 1.0 |
| High | 1.2 |

Stability is clamped between **0.5 days** (floor) and **365 days** (ceiling).

### Urgency Labels

Based on current retention percentage:

| Retention | Label | Meaning |
|-----------|-------|---------|
| >= 80% | (none) | Memory is strong |
| 60-79% | `fading` | Starting to fade |
| 40-59% | `FADING` | Needs attention |
| < 40% | `URGENT` | Critical - review soon |

These labels appear in the evening check-in messages.

---

## 10. Scheduling System

**File**: `core/scheduler.py` | **Prompt**: `prompts/scheduler.txt`

The scheduler is an **LLM-powered** decision maker that determines when you should review a note next. It considers:

1. **Your session history** - All past performances on this note
2. **Current session results** - Today's quiz scores and confidence
3. **Daily topic limit** - `max_topics_per_day` from config (default: 3)
4. **Daily load** - How many notes are already scheduled for each of the next 14 days
5. **Active constraints** - Exams, busy periods, limits
6. **Intensive folder deadlines** - Never schedules past an exam date

The scheduler receives all this context and returns a `next_revision_date` with reasoning.

### How `log_study` with `skip_quiz=true` Schedules

When you log studying without a quiz (e.g., "I just finished reading X, log it"), the system uses pure math instead of the LLM:

```python
stability = _compute_stability(history)
# Schedule at ~70% retention: solve e^(-t/S) = 0.7
optimal_interval = max(1, round(stability * 0.357))
next_revision = today + optimal_interval
```

This targets 70% retention - the sweet spot where the material is starting to fade but hasn't been forgotten.

---

## 11. Intensive Study Mode (Exam Prep)

**File**: `core/intensive.py`

Intensive mode overrides normal spaced repetition with **aggressive, deadline-driven scheduling** for exam preparation.

### How It Works

1. **Register a folder**: Tell the bot "My SAT exam is in 2 weeks" - it scans the matching vault folder and registers all `.md` files with "Intensive" status.

2. **Aggressive intervals**: Instead of spaced repetition math, intervals are based on urgency:

| Days Until Exam | Interval Pattern |
|----------------|-----------------|
| < 3 days | Every day |
| 3-7 days | Every 1-3 days |
| 7-14 days | Every 2-7 days |
| > 14 days | Standard 1-14 day intervals |

3. **Rescan**: If you add new notes to the folder, tell the bot "Check the SAT folder for new files" - it rescans and registers any new `.md` files.

4. **Auto-cleanup**: When the exam date passes, the folder is flagged. Notes can be set to "Mastered" or reverted to normal spaced repetition.

### Data Storage

Intensive folders are stored in `data/intensive_folders.json`:

```json
[
  {
    "folder_name": "SAT",
    "folder_path": "G:\\My Drive\\Obsidian Vault\\Study Material\\SAT",
    "exam_date": "2026-03-12",
    "registered_on": "2026-03-02",
    "notes": ["Desmos Guide", "Vertex Form of Parabola", "Chapter 1", ...]
  }
]
```

---

## 12. Google Sheets Integration

### Sheet Structure

**Files**: `sheets/client.py`, `sheets/reader.py`, `sheets/writer.py`

Every study session creates a new row in your Google Sheet with these fixed columns:

| Column | Description | Example |
|--------|------------|---------|
| Note Name | The note you studied | "Cognitive Load Theory" |
| Date Studied | When you studied it | "2026-03-03" |
| Session Type | What kind of session | "Study", "Revision", "Intensive", "Registered" |
| Confidence Level | Your self-reported confidence | "Low", "Moderate", "Good", "High" |
| Weak Areas | Topics you struggled with | "transfer effects, working memory limits" |
| Theoretical Score | Score on theoretical questions | "0.75" |
| MCQ Score | Score on MCQ questions | "0.80" |
| Next Revision Date | When to review next | "2026-03-07" |
| Revision Count | How many times you've reviewed | "3" |
| Status | Current note status | "Active", "Paused", "Mastered", "Intensive" |
| Model Used | Which LLM was used | "openai/gpt-4o" |
| Notes | Free-text notes | "Good understanding of core concepts" |

### Client (`sheets/client.py`)

- Uses `gspread` with Google service account authentication
- Singleton pattern - one client instance for the bot's lifetime
- Auto-creates headers if the sheet is empty
- Service account JSON key is auto-discovered from `secrets/` directory

### Reader (`sheets/reader.py`)

Key functions:

| Function | Purpose |
|----------|---------|
| `get_all_records(sheet_id)` | Read all rows as NoteRecord objects |
| `get_note_history(sheet_id, note_name)` | All sessions for a specific note |
| `get_latest_record(sheet_id, note_name)` | Most recent session for a note |
| `get_due_notes(sheet_id, date)` | Notes with revision due on a date |
| `get_overdue_notes(sheet_id)` | Notes past their revision date |
| `get_active_notes(sheet_id)` | All active + intensive notes |
| `get_daily_load(sheet_id, date)` | Count of notes scheduled for a date |

**Caching**: All reads go through `get_all_records()` which has a **30-second cache** to avoid hammering the Google Sheets API. A single user message might trigger 3-5 reads (due notes, overdue, history, etc.) - the cache ensures only one API call.

**Case-insensitive matching**: Note lookups use `.lower()` to prevent phantom duplicates from case mismatches.

### Writer (`sheets/writer.py`)

| Function | Purpose |
|----------|---------|
| `write_session_row(sheet_id, record)` | Append a new session row |
| `update_note_status(sheet_id, note_name, new_status)` | Update Status column of latest row |
| `reset_note_sessions(sheet_id, note_name)` | Delete ALL session rows for a note, resetting it to 0 sessions. Returns count of deleted rows or -1 on failure |

**Retry logic**: Writes retry up to 3 times with linear backoff (2s, 4s, 6s delay).

**Duplicate detection**: Before retrying, the writer scans the last 10 rows to check if the previous attempt actually succeeded (covers timeout scenarios where the write went through but the response didn't).

**Thread pool execution**: Sheet writes run in `asyncio.to_thread()` to avoid blocking the Telegram event loop.

**Formula injection prevention**: Note names and text fields are sanitized - any value starting with `=`, `+`, `-`, or `@` is prefixed with a single quote to prevent Google Sheets from interpreting it as a formula.

---

## 13. Reminder System

**File**: `jobs/reminder_dispatcher.py`, `jobs/reminder_store.py`

### How Reminders Work

The bot uses **APScheduler** to schedule one-shot jobs that fire at specific times and send you a Telegram message.

```
Evening Check-in (10 PM)
    |
    v
"What's due tomorrow? When are you free?"
    |
    v
You: "I'm free after 5pm"
    |
    v
Time Planner (LLM) creates schedule:
    - Option Volatility at 17:00
    - Cognitive Load at 18:30
    - Dual Coding at 20:00
    |
    v
APScheduler creates jobs for each time slot
    |
    v
At 17:00: "Master, it's time to revise Option Volatility!"
```

### Reminder Features

- **Time parsing**: Understands "09:00", "3:30 PM", "0900", "9 AM"
- **Quiet hours**: Reminders between midnight and 6 AM are pushed to 6:00 AM
- **Past-time guard**: If a scheduled time has already passed today, it's skipped
- **Default times**: If you don't respond to the check-in, reminders fire at `["09:00", "12:00", "15:00", "18:00", "20:00"]`

### Persistent Storage

Reminders are saved to `data/pending_reminders.json` so they survive bot restarts. On startup, any reminders that haven't fired yet are rescheduled.

```json
[
  {
    "fire_at": "2026-03-04T17:00:00",
    "note_name": "Option Volatility",
    "message": "Master, it's time to revise Option Volatility!",
    "job_name": "revision_reminder_option_volatility"
  }
]
```

---

## 14. Evening Check-in

**File**: `checkin/evening_checkin.py`, `checkin/time_planner.py`

### The Check-in Flow

Every day at `CHECKIN_TIME` (default 10 PM):

```
1. Bot fetches notes due tomorrow + overdue notes
        |
        v
2. Bot sends message with urgency markers:
   "Master, you have 3 notes due tomorrow:
    - Cognitive Load [URGENT ~35%]
    - Dual Coding [fading ~62%]
    - Option Volatility (Intensive, exam in 9 days)
    When are you free to study?"
        |
        v
3. You respond: "I'm free after 5"
        |
        v
4. Time Planner (LLM) creates an optimized schedule
        |
        v
5. APScheduler creates reminder jobs
        |
        v
6. Bot confirms: "I've scheduled:
    Cognitive Load at 17:00
    Dual Coding at 18:30
    Option Volatility at 20:00"
```

### Urgency Markers

- **Intensive notes**: Show `(Intensive, exam in X days)` with days until exam
- **Regular notes**: Show retention-based urgency from the forgetting curve:
  - `[URGENT ~35%]` - retention below 40%
  - `[FADING ~55%]` - retention 40-59%
  - `[fading ~72%]` - retention 60-79%
  - No marker if retention >= 80%

### Availability Detection

The `_looks_like_availability()` heuristic determines if your response is a scheduling response or an unrelated message:

- **Matches**: "I'm free after 5", "busy from 1 to 3", "3pm", "default times", "ok"
- **Doesn't match**: "quiz me", "what's due?", "hey" - these pass through to the NL router

### Time Planner

**File**: `checkin/time_planner.py` | **Prompt**: `prompts/time_planner.txt`

The Time Planner is an LLM call that takes your availability statement and the list of due notes, then creates an optimal study schedule. It considers:

- Your stated free time
- Note confidence levels (weaker notes get more spacing)
- Active constraints
- Daily topic limit

Output: A `DailySchedulePlan` with `ScheduledSlot` entries (note name + reminder time).

---

## 15. Command Reference

| Command | Description |
|---------|------------|
| `/start` | Welcome message and introduction |
| `/help` | Show all available commands |
| `/studied [note]` | Start a study session (intake + quiz) |
| `/revise [note]` | Start a revision session (quiz only) |
| `/notes` | List all tracked notes with status |
| `/notes due` | Notes due today |
| `/notes overdue` | Overdue notes |
| `/status [note]` | Detailed status for a note (retention %, stability, history) |
| `/add [note]` | Register a new note (auto-schedules first revision for tomorrow) |
| `/pause [note]` | Pause a note (no more reminders) |
| `/resume [note]` | Resume a paused note |
| `/mastered [note]` | Mark a note as mastered |
| `/delete [note]` | Remove a note from tracking |
| `/model [name]` | Show or change the active LLM model |
| `/setmax N` | Set max topics per day |
| `/folder intensive [name] [date]` | Register intensive study folder |
| `/folder list` | List intensive folders |
| `/folder remove [name]` | Remove intensive folder |
| `/newchat` | Clear conversation history, start fresh |

**Remember**: You don't need to use commands. The bot understands natural language for all of these actions.

---

## 16. Data Storage & Persistence

All runtime data is stored as JSON files in the `data/` directory:

### `conversation_history.json`
- Last 10 conversation exchanges (user + assistant messages)
- Each entry has a timestamp for staleness filtering
- Loaded on bot startup, saved after each exchange

### `intensive_folders.json`
- Registry of intensive study folders
- Contains folder path, exam date, list of registered note names
- Updated when folders are registered, rescanned, or removed

### `session_recovery.json`
- Current quiz session state (if a session is active)
- Contains: note name, session data, current question index, accumulated answers
- Used to resume after bot crashes
- Auto-expires after 24 hours

### `pending_reminders.json`
- All scheduled reminders that haven't fired yet
- Contains: fire time, note name, message text, job name
- Used to reconstruct APScheduler jobs after bot restart

### Atomic JSON Writes

All JSON files are written using **atomic writes** to prevent corruption if the bot is killed mid-write:

```python
def _atomic_json_write(path, data):
    fd, tmp_path = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)  # Atomic on all platforms
```

This writes to a temporary file first, then does an atomic `os.replace()`. If the bot is killed during the write, the original file remains intact.

---

## 17. Safety & Resilience

### Authorization

Every handler checks `update.effective_chat.id == settings.your_telegram_chat_id`. The bot only responds to the configured user - messages from anyone else are silently ignored.

### NaN/Infinity Protection

Sheet scores are validated with `math.isfinite()`. If a corrupted value like `NaN` or `Infinity` is found in the sheet, it falls back to a safe default (0.0) with a warning log.

### Formula Injection Prevention

Any value written to the sheet that starts with `=`, `+`, `-`, or `@` is prefixed with a single quote (`'`) to prevent Google Sheets from interpreting it as a formula.

### Case-Insensitive Note Matching

All note lookups use `.lower()` for comparison. This prevents phantom duplicate notes when "Cognitive Load" and "cognitive load" appear as different entries.

### Duplicate Write Detection

Before retrying a failed sheet write, the writer scans the last 10 rows to check if the data was actually written (covers network timeout scenarios).

### Same-Day Duplicate Prevention

The writer checks for existing rows with the same note name + date + session type before writing, preventing duplicate entries from rapid re-submissions.

### Session-Bound MCQ Callbacks

Each quiz session generates a unique timestamp. MCQ button callback data includes this timestamp (e.g., `mcq_1709492400_A`). When you tap a button from an old quiz session, the timestamp doesn't match and the tap is ignored.

### Idempotent Answer Processing

Answer handlers track which question index was last processed. If the same question is submitted twice (double-tap), the second submission is silently ignored.

### Processing Flag

A `_processing` flag prevents new input while an LLM call is in progress. If you type during an LLM wait, the input is rejected with a polite message instead of becoming the next answer.

### Global Error Handler

Unhandled exceptions are caught by `error_handler()` in `main.py`. Network errors get a gentle recovery message. Other errors are logged with full tracebacks. The bot never goes silent.

---

## 18. Key Formulas & Algorithms

### Ebbinghaus Retention

```
R(t) = e^(-t/S)

Where:
  R = retention (0 to 1)
  t = days since last review
  S = memory stability (days)
```

### Stability Growth

```
S_new = S_old * (1 + score_factor * interval_factor * confidence_factor)

Where:
  score_factor    = (theoretical_score + mcq_score) / 2       [0 to 1]
  interval_factor = min(actual_interval / S_old, 2.0)         [0 to 2]
  confidence_factor = {Low: 0.6, Moderate: 0.8, Good: 1.0, High: 1.2}

Initial S = 1.5 days
Clamped to [0.5, 365] days
```

### Optimal Review Interval (for skip-quiz logging)

```
Target retention = 70%
Solve: 0.7 = e^(-t/S)
  =>  t = -S * ln(0.7)
  =>  t = S * 0.357

interval = max(1, round(S * 0.357))
```

### Dynamic Question Count

```
word_count < 500   => base = 2
word_count < 1500  => base = 3
word_count < 3000  => base = 4
word_count >= 3000 => base = 5

sections >= 6  => bonus = 2
sections >= 3  => bonus = 1
sections < 3   => bonus = 0

total = clamp(base + bonus, min=2, max=7)
```

### Difficulty Tier

```
avg_score = mean(last 3 sessions' avg(theo, mcq))

avg < 0.50 OR first session  =>  EASY
avg >= 0.80 AND 3+ sessions  =>  HARD
otherwise                     =>  MODERATE
```

### Intensive Intervals

```
days_until_exam < 3   =>  1 day (daily)
days_until_exam 3-7   =>  1-3 days
days_until_exam 7-14  =>  2-7 days
days_until_exam > 14  =>  1-14 days (standard SRS range)
```

### Fuzzy Note Matching

```
score = rapidfuzz.fuzz.token_sort_ratio(query.lower(), filename.lower())
match if score >= threshold (default: 70)
```

Token sort ratio normalizes word order: "Cognitive Load Theory" matches "theory cognitive load".

---

## 19. LLM Prompts

All LLM interactions are powered by system prompts stored in `prompts/`:

| Prompt File | Used By | Purpose |
|------------|---------|---------|
| `persona.txt` | All LLM calls | Defines the bot's character, capabilities, tone |
| `nl_router.txt` | `nl_router.py` | Intent detection rules (22 intents with examples) |
| `question_gen.txt` | `question_gen.py` | How to generate theoretical + MCQ questions |
| `evaluator.txt` | `evaluator.py` | How to evaluate answers in WTW mode (word-to-word recall) |
| `evaluator_concept.txt` | `evaluator.py` | How to evaluate answers in Concept mode |
| `evaluator_application.txt` | `evaluator.py` | How to evaluate answers in Application mode (approach + execution) |
| `key_points.txt` | `evaluator.py` | Extract key facts for WTW mode (evaluation pass 1) |
| `key_concepts.txt` | `evaluator.py` | Extract key concepts for Concept mode (pass 1) |
| `key_applications.txt` | `evaluator.py` | Extract application skills/strategies for Application mode (pass 1) |
| `judge.txt` | `evaluator.py` | Score discussion/argument answers |
| `scheduler.txt` | `scheduler.py` | Reason about optimal next revision date |
| `time_planner.txt` | `time_planner.py` | Plan daily study schedule from availability |

### Persona

The bot has a distinct personality defined in `persona.txt`:
- Addresses you as "Master"
- Deferential, warm, attentive, and precise
- Uses light formality: "I shall", "If it pleases you", "Sleep well, Master"
- Honest about limitations - never promises what it can't deliver
- Concise: 2-4 sentences for simple interactions

### LLM Response Parsing

All LLM responses go through `core/llm_utils.py` which:
1. Strips markdown code fences (` ```json ... ``` `)
2. Parses JSON with multiple fallback strategies
3. Handles bracket-counting extraction for malformed responses
4. Logs errors with raw response snippets for debugging

---

## 20. Dependencies & Tech Stack

### Core Technologies

| Technology | Purpose |
|-----------|---------|
| **Python 3.11+** | Runtime language |
| **python-telegram-bot** | Telegram Bot API library |
| **OpenRouter API** | LLM access (GPT-4o, Claude, etc.) via unified API |
| **gspread** | Google Sheets API client |
| **APScheduler** | Background job scheduling |
| **Pydantic** | Data model validation |
| **rapidfuzz** | Fuzzy string matching for note search |

### Key Libraries

| Library | Version | Use |
|---------|---------|-----|
| `python-telegram-bot` | 20.x | Bot framework with ConversationHandler |
| `openai` | 1.x | OpenRouter-compatible client for LLM calls |
| `gspread` | 6.x | Google Sheets read/write |
| `google-auth` | 2.x | Service account authentication |
| `APScheduler` | 3.x | Cron-like job scheduling |
| `pydantic` | 2.x | Settings and model validation |
| `rapidfuzz` | 3.x | Fast fuzzy string matching |

### External Services

| Service | Purpose | Auth Method |
|---------|---------|------------|
| **Telegram Bot API** | User interface | Bot token |
| **OpenRouter** | LLM inference | API key |
| **Google Sheets API** | Data persistence | Service account |
| **Google Drive** | Obsidian vault sync | Local mount |

---

*This documentation reflects the system as of March 2026. The bot runs 24/7 on the local machine, serving as a tireless study companion that never forgets when you should review.*
