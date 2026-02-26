# 🎙 Voice Task Bot

Telegram bot that turns voice messages into structured tasks.

Send a voice note → get tasks sorted by priority with deadlines, reminders, and calendar export.

## Stack

- **Groq Whisper** — voice transcription
- **Llama 3.3 70B** — task extraction and categorization
- **python-telegram-bot** — Telegram integration
- **aiohttp** — webcal server for Apple Calendar sync

## Setup

```bash
pip install -r requirements.txt
```

```
TELEGRAM_BOT_TOKEN=...
GROQ_API_KEY=...
```

```bash
python bot.py
```
