# News monitor performance improvements

This update keeps the existing Telegram + MongoDB + Gemini architecture and the 15-minute GitHub Actions schedule. It does not require new credentials or a database migration.

## Changes made

- Reduced the default and GitHub Actions `MAX_ARTICLES_PER_RUN` from 40/60 to 8. This bounds the number of sequential Gemini summarization calls in one scheduled run.
- Increased RSS source collection concurrency from 5 to 10 workers for the configured 19 feeds.
- Fetches the four Google News category feeds concurrently instead of one after another.
- Increased concurrent article extraction workers from 5 to at most 8.
- Reduced request read timeouts for RSS, Google News, article extraction, arXiv, and Telegram so one slow remote server has less opportunity to stall a run.
- Removed the Gemini model metadata lookup from every monitor execution. The dedicated Integration Tests workflow continues to validate the configured model; actual generation still checks model usability.
- Added timing logs for individual RSS sources, Gemini article summaries, and each major monitoring stage.

## Existing schedules preserved

- News monitor: every 15 minutes.
- Daily digest: 21:00 Asia/Colombo.
- Weekly digest: Sunday 22:00 Asia/Colombo.

## Deploy the update

1. Replace the files in your repository with this project version (or copy the changed files listed below).
2. Commit and push to the `main` branch.
3. Run **Python tests**.
4. Run **Newsbot Integration Tests**.
5. Run **News monitor** manually once and inspect the `[TIMING]` and `[SOURCE]` log lines.

No API keys, bot tokens, MongoDB URI, or chat IDs are included in this archive. Keep those values in GitHub Actions Secrets / Variables.

## Validation status for this prepared archive

- Python syntax compilation: passed.
- Git diff whitespace validation: passed.
- Full pytest suite: not executed in this environment because project dependencies are not installed and package installation could not reach PyPI. Run the existing GitHub Actions Python tests workflow after pushing.
