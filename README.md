# AI Memory Assistant

A Telegram bot that acts as a personal study companion using spaced repetition (Ebbinghaus forgetting curve). It reads your Obsidian notes, generates AI-powered quiz questions, tracks your learning progress, and sends proactive study reminders.

## Features

- **Spaced repetition scheduling** — automatically schedules reviews based on the forgetting curve
- **AI-generated questions** — creates conceptual, application, and key-point questions from your notes
- **Obsidian integration** — reads markdown notes from your Obsidian vault (via Google Drive)
- **Google Sheets tracking** — logs study sessions and progress in a spreadsheet
- **Proactive reminders** — sends Telegram messages when it's time to review
- **Evening check-ins** — helps you plan the next day's study sessions
- **Natural language commands** — chat naturally to start sessions, check progress, or manage your schedule
- **Streaming responses** — real-time AI response streaming in Telegram

## Setup

### Prerequisites

- Python 3.10+
- A Telegram bot token (from [@BotFather](https://t.me/BotFather))
- An [OpenRouter](https://openrouter.ai/) API key
- A Google Cloud service account with Sheets API access
- An Obsidian vault synced to Google Drive

### Installation

1. Clone the repo:
   ```bash
   git clone https://github.com/KaranaGulati/AI-Memory-Assistant.git
   cd AI-Memory-Assistant/pkm-srs-bot
   ```

2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

3. Set up credentials:
   ```bash
   cp .env.example .env
   # Fill in your API keys and paths in .env
   ```

4. Add your Google Cloud service account JSON key:
   ```bash
   mkdir secrets
   # Place your service account JSON file in secrets/
   ```

5. Run the bot:
   ```bash
   python main.py
   ```

## Project Structure

```
pkm-srs-bot/
├── bot/          # Telegram bot handlers and message processing
├── core/         # Spaced repetition algorithms, LLM utilities, question generation
├── models/       # Data models (notes, sessions, schedule plans)
├── prompts/      # LLM system prompts for different tasks
├── sheets/       # Google Sheets integration (read/write)
├── jobs/         # Scheduled jobs (reminders, hourly checks)
├── checkin/      # Evening check-in and time planning
├── config.py     # Configuration loader
├── main.py       # Entry point
└── .env.example  # Environment variable template
```

## Documentation

- [Product Documentation](AI-Memory-Assistant-Documentation.md)
- [Product Roadmap](PKM_SRS_Product_Roadmap.md)
