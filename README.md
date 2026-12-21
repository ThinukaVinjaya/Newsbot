# Newsbot

Newsbot is a Python application that discovers technology, AI, robotics, space,
and cybersecurity news, stores it in MongoDB Atlas, summarizes relevant stories
with Gemini, and sends English and Sinhala updates through Telegram.

## Architecture

- Python application and workers
- GitHub Actions for scheduled monitoring and digest jobs
- MongoDB Atlas for queue, deduplication, state, and delivery records
- Gemini for analysis
- Telegram Bot API for notifications

There are no external web-server or serverless deployment dependencies.

## Scheduled jobs

The repository workflows run:

- News monitoring every 15 minutes
- Daily digest at 21:00 Asia/Colombo
- Weekly digest at Sunday 22:00 Asia/Colombo

## Configuration

Copy `.env.example` to `.env` for local use and configure the repository secrets
and variables for GitHub Actions. Required services are MongoDB Atlas, Gemini,
and Telegram. Source configuration is in `config/sources.yaml`.

## Testing

```powershell
python -m compileall -q .
python -m pytest -q
git diff --check
```

Tests mock external services and must not send live Telegram messages or modify
production MongoDB data.
