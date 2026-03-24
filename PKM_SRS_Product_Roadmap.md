# PKM Spaced Repetition System — Product Roadmap
### Technical Design & Build Plan | v1.1 | February 2026

---

## Vision

A fully autonomous, AI-driven spaced repetition engine that reads your Obsidian digested notes, quizzes you on demand, tracks your performance in Google Sheets, and proactively messages you on Telegram when a revision is due — running 24/7 as a background service. The assistant operates as a personal servant: deferential, precise, and adaptive to your lifestyle. It never imposes a rigid schedule. It asks, reasons, and serves.

---

## Tech Stack

### Core Language
- **Python 3.11+** — the entire system is Python. Well-supported libraries for every component needed here.

### AI / LLM
- **OpenRouter API** — the LLM gateway. OpenRouter provides access to any model (Claude, GPT-4o, Gemini, Mistral, etc.) through a single unified API endpoint, so the model can be swapped at any time without touching the underlying code. The API is OpenAI-compatible, meaning the `openai` Python SDK is used with a custom `base_url` pointing to OpenRouter. Used for:
  - Generating theoretical and MCQ questions from note content
  - Evaluating answers and giving feedback
  - Reasoning about next revision date given constraints, history, and daily availability
  - Evening check-in conversation and reminder time reasoning

### Telegram Integration
- **python-telegram-bot (v20+, async)** — handles:
  - Receiving commands and messages
  - Sending proactive messages (evening check-in, revision reminders) via the bot's `sendMessage` API
  - Conversation state management (multi-turn flows)

### Scheduling (Proactive Messages)
- **APScheduler (Advanced Python Scheduler)** — runs inside the Python process and:
  - Fires the evening check-in at 10:00 PM every night
  - Schedules each day's reminders dynamically based on your availability response
  - Persists jobs to a local SQLite store so they survive restarts

### Google Sheets (Persistent Database)
- **gspread + Google Sheets API v4** — the source of truth:
  - Reads and writes the tracking sheet after every session
  - Authenticated via a Google Service Account (JSON key file)
  - No SQL database needed for the prototype; Sheets is the database

### Note Parsing & Fuzzy Search
- **Python `pathlib` + `rapidfuzz`** — reads `.md` files from your Obsidian vault:
  - Searches **recursively** across both the flat root folder and all subfolders
  - `rapidfuzz` token sort ratio provides fuzzy matching — "cognitive load" finds `Cognitive Load Theory.md`
  - If multiple strong matches exist above the threshold, a numbered selection list is presented
  - Configurable match threshold (default: 70%)

### Environment & Config
- **`python-dotenv`** — manages secrets (API keys, bot token, Sheet ID) in a `.env` file
- **`pydantic`** — for config validation and data models (note records, session records)
- **`config.json`** — runtime config (active model, max topics/day) that persists across restarts and is updated by bot commands

### Persistence for Scheduler
- **SQLite (via APScheduler's SQLAlchemyJobStore)** — stores scheduled jobs locally so a restart doesn't wipe pending reminders

### Process Management (Local 24/7)
- **`pm2` (Node.js process manager)** or **`systemd` service** — keeps the Python bot alive, restarts it on crash, and provides basic logging
  - `pm2` is easier for a prototype on Windows/Mac; `systemd` is the right move on the eventual Linux VPS

---

## System Architecture

```
┌──────────────────────────────────────────────────────────────┐
│                      Your Computer (24/7)                    │
│                                                              │
│  ┌──────────────┐       ┌────────────────────────────────┐  │
│  │  Obsidian    │       │      Python Bot Process         │  │
│  │  Vault (.md) │◄─────►│                                │  │
│  └──────────────┘       │  ┌──────────────────────────┐  │  │
│                          │  │   Telegram Handler        │  │  │
│  ┌──────────────┐       │  │   (python-telegram-bot)   │  │  │
│  │ Google Sheet │◄─────►│  └────────────┬─────────────┘  │  │
│  │  (Database)  │       │               │                 │  │
│  └──────────────┘       │  ┌────────────▼─────────────┐  │  │
│                          │  │   APScheduler             │  │  │
│  ┌──────────────┐       │  │   10 PM check-in job      │  │  │
│  │  OpenRouter  │◄─────►│  │   Dynamic reminder jobs   │  │  │
│  │  API (LLM)   │       │  └──────────────────────────┘  │  │
│  └──────────────┘       │                                │  │
│                          └────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────┘
              │                            ▲
              ▼                            │
        ┌───────────┐             ┌────────────────┐
        │  Telegram │             │     Master      │
        │  Servers  │◄───────────►│   (via phone)  │
        └───────────┘             └────────────────┘
```

---

## The Personal Assistant Design Philosophy

The bot is not a tool. It is a servant with a name, a tone, and a consistent personality. Every message it sends addresses you as **"Master"**. Its language is deferential and attentive. When it makes a mistake — a wrong file match, a failed API call, a scheduling conflict — it does not respond with a dry error message. It responds with sincere apology, explains what went wrong, and immediately offers to fix it.

**Example bot tone:**

> *"Good evening, Master. I hope your day was productive. I have three revisions scheduled for you tomorrow. At what time would you like me to remind you? I shall plan the sessions around your availability."*

> *"Master, I owe you my sincerest apologies. I matched the wrong note — I had found 'Cognitive Biases Overview' when you asked for 'Cognitive Load Theory'. I have corrected it immediately. Shall we proceed with the right one?"*

> *"Master, I'm afraid the OpenRouter API returned an error just now. I am deeply sorry for the interruption. I will retry in 30 seconds. Please don't worry — your session data has been saved."*

This tone is enforced through a **shared persona block** (`prompts/persona.txt`) that is prepended to every LLM system prompt that generates user-facing text. Operational messages (errors, confirmations, reminders) use **hardcoded templates** in `bot/messages.py` so they don't require an LLM call and are never accidentally terse or robotic.

---

## Feature List

### Phase 1 — Core Loop (MVP)

#### F1: Study Session Intake
- You send: `/studied [Note Name]` (fuzzy — "cognitive load" works fine)
- Bot fuzzy-searches the vault, confirms match: *"Master, I believe you're referring to 'Cognitive Load Theory.md'. Is that correct?"*
- On confirmation, bot enters multi-turn intake conversation:
  - When you studied it (just now / X minutes ago / earlier today)
  - Confidence level: **Low / Moderate / Good / High** (descriptive labels, not numbers)
  - Weak areas — specific concepts or sections that felt unclear (free text)
  - Anything you're planning to review separately
- All responses stored as a session object before any scheduling happens

#### F2: Note Parser
- Searches recursively across the vault (root folder + all subfolders)
- Uses `rapidfuzz` token sort ratio to find the best match above a configurable threshold (default: 70%)
- If multiple strong matches exist, presents a numbered list: *"Master, I found a few possibilities. Which did you mean?"*
- Parses the confirmed `.md` file into structured sections: headings → subheadings → bullet groups
- Returns a clean structured dict to pass to the LLM

#### F3: Question Generator (LLM-powered)
- LLM receives the structured note content + system prompt instructing it to generate:
  - 3–5 **theoretical questions** targeting mechanisms, causation, and relationships (encoding depth, not surface recall)
  - 3–5 **MCQ questions** with 4 options each, distractors targeting common misconceptions
- Questions returned as strict JSON, stored in session state
- Delivered one at a time via Telegram — MCQ uses inline keyboard buttons (A / B / C / D)

#### F4: Answer Evaluator (LLM-powered)
- Theoretical: you type your answer, LLM evaluates against the note content, gives score + specific feedback on what was right, what was missing, what was wrong
- MCQ: tap inline button, bot confirms and explains the correct answer regardless of whether you got it right
- After all questions, LLM generates a session summary: strengths, weak areas confirmed, recommended focus for next revision

#### F5: Scheduling Engine (LLM-powered)
- LLM receives: full note history from Sheet, today's revision load, daily note limit, any active constraints
- Reasons step by step and returns a specific next revision **date** (time is handled separately by the evening check-in)
- Date written to Google Sheet immediately after session ends

#### F6: Google Sheets Writer
- After every session, a new row is written with all session data
- Before every scheduling decision, full note history is read from the Sheet
- Write failures trigger retry logic (exponential backoff, 3 attempts), then an apology message to Master if all retries fail

#### F7: Evening Check-In & Dynamic Reminder Scheduling
This is the core differentiator — the system never imposes a rigid timetable. Instead, it asks every night and reasons around your actual life.

- **Every night at 10:00 PM**, APScheduler fires a proactive Telegram message:
  > *"Good evening, Master. Tomorrow I have 3 revisions lined up for you: Cognitive Load Theory, Dual Coding, and Working Memory Model. At what time(s) would you like me to remind you? And please do let me know if there are any hours I should avoid."*

- You respond in natural language — any phrasing works:
  > *"Remind me at 9 AM and 4 PM. I'll be in meetings from 1 to 3."*
  > *"I'll be free after 7. Going to bed at 11."*
  > *"Only have time in the evening, maybe around 8."*

- The LLM receives: your availability text + list of due notes + estimated session lengths + any stored constraints → reasons about which note at which time → returns a time-slotted plan

- APScheduler dynamically creates individual reminder jobs for the next day

- Bot confirms with a clean summary:
  > *"Understood, Master. I've set reminders for: 9:00 AM — Cognitive Load Theory, 4:00 PM — Dual Coding, 8:00 PM — Working Memory Model. Sleep well, Master."*

- If you say nothing by 11:00 PM, one gentle follow-up is sent. If still no response, reminders are scheduled at sensible default times and Master is informed the next morning.

**The reasoning logic:** The LLM is given the full context — notes due, estimated session lengths, stated availability windows, and inferred or stated bedtime. It is instructed to: never schedule a session that would end after likely sleep time, space sessions with at least 30-minute gaps, front-load harder or lower-confidence notes earlier in the day when focus is higher. It returns a JSON schedule which APScheduler executes.

**Worked example:**
- You tell the bot at 10 PM: *"Free after 7. Going to sleep around 11."*
- Two revisions due, each ~20 minutes.
- LLM reasons: 7:00 PM → session 1. 30-min buffer. 7:50 PM → session 2. Done by 8:10 PM. Bedtime at 11 respected.
- Bot confirms and schedules accordingly.

---

### Phase 2 — Schedule Intelligence

#### F8: Natural Language Constraint Handling
- You can tell the bot constraints at any time in plain conversation:
  - *"I have an exam on March 15, front-load everything before then."*
  - *"I can only do 2 topics this week, I'm overwhelmed."*
  - *"Skip everything this weekend."*
- Constraints are parsed by the LLM, stored in `constraints.json` with an expiry date, and passed to the scheduling LLM call for every affected day
- Master is always shown what constraints are active via `/constraints`

#### F9: Daily Load Limiting
- `MAX_TOPICS_PER_DAY` configured in `.env` (can also be updated via `/setmax [N]`)
- During the evening check-in, if more notes are due than the limit, LLM prioritises: most overdue → lowest confidence → most weak areas flagged
- Excess notes rescheduled to the next available slot without breaking interval logic
- Master is always informed of what was deferred and why

#### F10: Intensive Revision Mode
- `/intensive [Note Name or Topic] by [Date]`
- LLM reverse-engineers a compressed revision schedule from today to the target date
- Writes multiple future revision dates to the Sheet, flagged as `Intensive`
- Intensive notes treated as higher priority during evening check-in scheduling
- Normal scheduling resumes automatically after the target date passes

#### F11: Revision Session (Targeted, Not Just First Study)
- `/revise [Note Name]` triggers a revision session
- Bot reads weak areas from the last session in the Sheet
- Questions biased toward those weak areas first, then the rest of the note
- After the session, performance delta vs last time is noted in the summary and logged

---

### Phase 3 — Model Management & Polish

#### F12: Model Selection Command
- `/model` — shows currently active OpenRouter model and a curated list of recommended models
- `/model [model-name]` — switches immediately, saved to `config.json`, persists across restarts
  > *"Master, I have switched to `anthropic/claude-sonnet-4-5`. All future sessions will use this model."*

**Example interaction:**
```
/model
→ Master, you are currently using: openai/gpt-4o

Recommended models:
  1. anthropic/claude-sonnet-4-5   — Claude, strong reasoning
  2. openai/gpt-4o                 — GPT-4o, fast and capable
  3. google/gemini-2.0-flash       — Gemini Flash, very fast
  4. mistralai/mistral-large       — Mistral Large, efficient

To switch: /model anthropic/claude-sonnet-4-5
```

#### F13: Note Discovery & Listing
- `/notes` — all tracked notes (Active status in Sheet)
- `/notes due` — everything due today
- `/notes overdue` — anything past its revision date
- `/status [Note Name]` — full session-by-session history with confidence trend for a specific note

#### F14: Status Management
- `/pause [Note Name]` — Paused, no reminders
- `/resume [Note Name]` — reactivates
- `/mastered [Note Name]` — marks Mastered, removed from active scheduling
- `/add [Note Name]` — registers a new note and triggers first study intake

#### F15: Logging & Error Handling
- All bot actions logged to rotating file (`logs/bot.log`)
- API errors surfaced to Master via Telegram with a sincere apology message and retry status
- Sheets failures caught with retry + apology
- APScheduler recovers all jobs from SQLite on restart — no reminders are lost

#### F16: Graceful Conversation Recovery
- If a multi-turn flow is abandoned mid-way, bot waits 30 minutes then:
  > *"Master, I beg your pardon for the interruption. We were in the middle of logging 'Cognitive Load Theory'. Would you like to continue, or shall I save what we have and resume later?"*
- If no response after 2 hours, partial session is discarded with a log entry
- `/cancel` cleanly exits any flow at any time

---

## Code Structure

```
pkm-srs-bot/
│
├── main.py                    # Entry point. Starts bot + APScheduler
│
├── config.py                  # Loads .env + config.json, validates with pydantic
│
├── config.json                # Runtime config: active model, max topics/day
│
├── .env                       # Secrets (never committed)
│   # TELEGRAM_BOT_TOKEN=
│   # OPENROUTER_API_KEY=
│   # GOOGLE_SHEET_ID=
│   # OBSIDIAN_VAULT_PATH=
│   # MAX_TOPICS_PER_DAY=3
│   # YOUR_TELEGRAM_CHAT_ID=
│   # CHECKIN_TIME=22:00
│   # FUZZY_MATCH_THRESHOLD=70
│
├── bot/
│   ├── handlers.py            # All Telegram command and message handlers
│   ├── conversation.py        # Multi-turn conversation state machine
│   ├── keyboards.py           # Inline keyboards for MCQ (A/B/C/D) and confirmations
│   └── messages.py            # Hardcoded message templates (errors, apologies, reminders)
│
├── core/
│   ├── note_parser.py         # Recursive vault search, fuzzy match, .md → structured dict
│   ├── question_gen.py        # LLM call: generates theoretical + MCQ questions as JSON
│   ├── evaluator.py           # LLM call: evaluates answers, scores, flags weak areas
│   └── scheduler.py           # LLM call: reasons about next revision date
│
├── checkin/
│   ├── evening_checkin.py     # 10 PM job: fetches due notes, sends availability question
│   └── time_planner.py        # LLM call: reasons about which note at what time tomorrow
│
├── sheets/
│   ├── client.py              # gspread auth + singleton client
│   ├── reader.py              # Read note history, due notes, overdue notes
│   └── writer.py              # Write/update session rows with retry logic
│
├── jobs/
│   └── reminder_dispatcher.py # Creates and manages APScheduler jobs for daily reminders
│
├── models/
│   ├── session.py             # Pydantic model for a study/revision session
│   ├── note_record.py         # Pydantic model for a Sheet row
│   └── schedule_plan.py       # Pydantic model for the evening time-slot plan
│
├── prompts/
│   ├── persona.txt             # Shared persona block: Master tone, apology style
│   │                           # — prepended to every user-facing LLM system prompt
│   ├── question_gen.txt        # System prompt: question generation
│   ├── evaluator.txt           # System prompt: answer evaluation
│   ├── scheduler.txt           # System prompt: revision date reasoning
│   └── time_planner.txt        # System prompt: daily time-slot reasoning
│
├── constraints.json           # Active scheduling constraints with expiry dates
│
├── logs/
│   └── bot.log                # Rotating log file
│
├── scheduler_jobs.sqlite      # APScheduler job persistence (survives restarts)
│
└── requirements.txt
```

---

## Key Technical Flows

### Flow 1: Study Session (End-to-End)

```
/studied cognitive load
        │
        ▼
note_parser.py: recursive vault search → fuzzy match
→ Best match: "Cognitive Load Theory.md" (score: 94)
→ Bot: "Master, I believe you mean 'Cognitive Load Theory'. Correct?"
        │
        ▼ [confirmed]
conversation.py: INTAKE state
  Collects: when studied, confidence (Low/Moderate/Good/High),
            weak areas, side notes
        │
        ▼
session object created (models/session.py)
        │
        ▼
question_gen.py → OpenRouter (active model)
Returns JSON: { theoretical: [...], mcq: [...] }
        │
        ▼
Questions delivered one at a time
MCQ → inline keyboard (A / B / C / D)
Theoretical → free text reply
        │
        ▼
evaluator.py → OpenRouter for each answer
Score + specific feedback sent after each
        │
        ▼
Session summary sent to Master
        │
        ▼
scheduler.py → OpenRouter
Input: note history + session data + constraints + load
Output: { next_revision_date: "YYYY-MM-DD", reasoning: "..." }
        │
        ▼
sheets/writer.py: full session row written to Sheet
Done. Note appears in tonight's (or future night's) check-in.
```

### Flow 2: Evening Check-In & Dynamic Scheduling

```
APScheduler fires at 22:00
        │
        ▼
evening_checkin.py: reads Sheet
→ All notes where Next Revision Date = tomorrow, Status = Active
        │
        ▼
Bot sends to Master:
"Good evening, Master. Tomorrow I have 3 revisions lined up:
  • Cognitive Load Theory
  • Dual Coding
  • Working Memory Model
At what time(s) shall I remind you? And are there hours to avoid?"
        │
        ▼ [Master replies in natural language]
time_planner.py → OpenRouter
Input: due notes + estimated session lengths
       + Master's availability text
       + constraints.json
Reasons: which note at what time, gaps, bedtime, focus curve
Output JSON: [
  { note: "Cognitive Load Theory", reminder_time: "09:00" },
  { note: "Dual Coding",           reminder_time: "16:00" },
  { note: "Working Memory Model",  reminder_time: "19:00" }
]
        │
        ▼
reminder_dispatcher.py: APScheduler jobs created for each slot
        │
        ▼
Bot confirms:
"Understood, Master. Reminders set for:
  9:00 AM — Cognitive Load Theory
  4:00 PM — Dual Coding
  7:00 PM — Working Memory Model
Sleep well, Master."
        │
        ▼
[Next day, at each scheduled time]
"Master, it's time for your revision: Cognitive Load Theory.
Reply /revise Cognitive Load Theory when you're ready."
```

### Flow 3: Model Switch

```
/model anthropic/claude-sonnet-4-5
        │
        ▼
config.py: validates model string format
        │
        ▼
config.json updated: active_model → "anthropic/claude-sonnet-4-5"
        │
        ▼
"Master, I have switched to anthropic/claude-sonnet-4-5.
All future sessions will use this model."
```

---

## Google Sheet Schema

| Column | Type | Description |
|--------|------|-------------|
| Note Name | String | Matched filename without .md |
| Date Studied | Date | YYYY-MM-DD |
| Session Type | String | Study / Revision / Intensive |
| Confidence Level | String | Low / Moderate / Good / High |
| Weak Areas | String | Comma-separated concepts flagged |
| Theoretical Score | Float | LLM-evaluated (0–1) |
| MCQ Score | Float | Fraction of MCQs answered correctly |
| Next Revision Date | Date | YYYY-MM-DD, set by LLM |
| Revision Count | Integer | Increments each session |
| Status | String | Active / Paused / Mastered / Intensive |
| Model Used | String | OpenRouter model string for this session |
| Notes | String | Free text — exam flags, special notes |

---

## LLM Call Strategy

Four distinct LLM calls, each with its own system prompt. All share a **persona block** (`prompts/persona.txt`) prepended to every system prompt, establishing the servant tone, the "Master" address, and the apology behaviour on errors.

**Call 1 — Question Generator** (`question_gen.txt`)
Act as a rigorous examiner. Generate at encoding depth, not surface recall. Return strict JSON. Never hint at the answer in the question stem.

**Call 2 — Answer Evaluator** (`evaluator.txt`)
Evaluate against the note content provided. Be specific: what was correct, what was missing, what was wrong. Return a score and flag weak areas if applicable.

**Call 3 — Revision Date Reasoner** (`scheduler.txt`)
Treat this as a scheduling optimisation problem. Reason step by step. Respect load limit. Avoid clustering. Return an ISO date and a one-sentence justification.

**Call 4 — Daily Time Planner** (`time_planner.txt`)
Given Master's stated availability and the due notes, assign each note a reminder time. Respect the inferred bedtime. Space sessions. Front-load harder notes. Return a JSON array of note + time pairs.

---

## OpenRouter API Integration

OpenRouter is OpenAI API-compatible. Integration requires only a custom `base_url`:

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=os.getenv("OPENROUTER_API_KEY"),
)

response = client.chat.completions.create(
    model=config.active_model,   # loaded from config.json, switchable at runtime via /model
    messages=[
        {"role": "system", "content": persona_block + system_prompt},
        {"role": "user",   "content": user_prompt}
    ]
)
```

`config.active_model` is updated by the `/model` command. No other code changes are needed to switch between any model available on OpenRouter.

---

## Deployment (Local Prototype)

### Setup Steps
1. Clone repo, create `.env` with all secrets
2. Set `OBSIDIAN_VAULT_PATH` to your vault directory
3. Create Google Service Account, share the Sheet with it, place JSON key in `/secrets/`
4. Create Telegram bot via BotFather, copy token to `.env`
5. Get OpenRouter API key from openrouter.ai, copy to `.env`
6. `pip install -r requirements.txt`
7. `python main.py` — bot is live, check-in fires at 10:00 PM

### Keeping it Running 24/7
```bash
# Option A: pm2 (recommended for prototype — Windows, Mac, Linux)
npm install -g pm2
pm2 start main.py --interpreter python3 --name pkm-srs
pm2 save
pm2 startup   # registers auto-start on system boot

# Option B: systemd (Linux only)
# Create /etc/systemd/system/pkm-srs.service
# ExecStart=/usr/bin/python3 /path/to/main.py
systemctl enable pkm-srs
systemctl start pkm-srs
```

---

## Deployment Roadmap

| Stage | Description | Status |
|-------|-------------|--------|
| **Local Prototype** | Core loop, evening check-in, dynamic scheduling, model switching. pm2 for 24/7. | Phase 1 |
| **Local + Intelligence** | Constraint handling, load limiting, intensive mode, targeted revision. | Phase 2 |
| **Local Polish** | Full error/apology flows, note management commands, graceful abandonment, logging. | Phase 3 |
| **VPS Migration** | Cloud Linux server (e.g. Hetzner CX11 ~€4/mo). systemd. UptimeRobot monitoring. | Future |
| **Multi-user / Commercial** | Per-user config, auth, onboarding, billing. Distributable package. | Future |

---

## System Invariants (Enforced in Code)

1. **Only notes registered via `/add` can be studied** — prevents garbage data in the Sheet
2. **LLM is never called without note content** — parser must succeed before any LLM call
3. **Sheet is written before the session flow ends** — scheduling result is persisted immediately
4. **APScheduler reads Sheet at runtime** — never trusts in-memory state for what's due tomorrow
5. **`YOUR_TELEGRAM_CHAT_ID` is hardcoded in config** — bot silently ignores all other chat IDs
6. **Daily load limit is a hard cap** — LLM prioritises within it but cannot exceed it
7. **Evening check-in always fires** — even on days with no notes due, bot confirms: *"Master, you have a clear day tomorrow."*
8. **Model string is validated before saving** — malformed model names are rejected with an apology and the previous model is kept

---

## Dependencies (requirements.txt)

```
openai>=1.0.0
python-telegram-bot>=20.0
apscheduler>=3.10.0
gspread>=6.0.0
google-auth>=2.0.0
rapidfuzz>=3.0.0
mistune>=3.0.0
pydantic>=2.0.0
python-dotenv>=1.0.0
sqlalchemy>=2.0.0
```

---

*Roadmap version: 1.1 | Last updated: February 2026 | All open questions from v1.0 resolved*
