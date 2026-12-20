# Personal AI News Assistant

A serverless-style Python news monitor that runs through GitHub Actions or Vercel Functions, analyzes new stories with Gemini, and sends concise English/Sinhala updates to Telegram. MongoDB Atlas stores state between temporary runners.

The collector covers a configurable set of verified publisher feeds, regional Google News RSS searches, arXiv, and selected GitHub releases. This is a broad, configurable selection—not a claim to monitor the entire internet. Article access and feed availability depend on each publisher.

## Architecture

```text
GitHub Actions schedule/manual run, Telegram `/latest` webhook, or authenticated
Vercel API request
  -> RSS/Atom + regional Google News + arXiv + GitHub releases
  -> official cybersecurity advisories (CISA KEV, NVD, CERT/CC,
     Sri Lanka CERT, and GitHub Security Advisories)
  -> URL/content/headline duplicate checks
  -> bounded, public-HTTP article extraction
  -> deterministic importance and source verification
  -> Gemini structured English/Sinhala analysis
  -> MongoDB persistence + Telegram delivery
```

GitHub Actions remains the 15-minute monitoring scheduler; Vercel Cron can schedule daily and weekly digests, while higher-frequency monitoring needs GitHub Actions or an external scheduler. There is no web application, dashboard, or persistent host. Telegram commands arrive at the Vercel webhook; `/latest` dispatches the existing GitHub Actions monitor and receives a completion message.

## What is included

- Configurable RSS/Atom source registry in `config/sources.yaml`; new publisher feeds were checked for valid responses on 2026-12-10. The ESA feed that returned 404 is disabled, and The Verge feed timed out during validation, so feed availability is not guaranteed.
- Regional Google News searches (one region per run, rotated over time), arXiv categories `cs.AI`, `cs.LG`, `cs.RO`, and `astro-ph`, and periodically checked GitHub releases.
- Google News publisher destinations are extracted from supported wrapper URLs or resolved through redirects/canonical links. Telegram labels unresolved Google News links as discovery links rather than publisher articles.
- Bounded HTTP article extraction, timeouts, redirect validation, and source health records. Each destination is resolved and checked before connecting directly to a public IP; redirects are checked and pinned separately, with the original host retained for HTTP/TLS validation.
- Automation coverage includes Open Robotics Discourse and its robotics/ROS 2 topic feeds, The Robot Report, and Robohub. The Robot Report endpoint returned HTTP 403 during the reliability audit; it remains configured for scheduled recovery attempts, and no replacement endpoint was guessed.
- Duplicate checks by normalized URL, content hash, and conservative title similarity.
- Freshness prefers the source publication date, then a reliable `first_seen_at`/`collected_at` timestamp. Timestamps are normalized to aware UTC; collection timestamps never replace or fabricate `published_at`. An undated item with a recent first-seen timestamp can be processed. If no trustworthy timestamp exists, its date remains unknown and the conservative policy stores it as `SKIP` without Gemini analysis or Telegram delivery. The configured `MAX_ARTICLE_AGE_HOURS` limit (default: 48) still applies.
- Gemini bilingual analysis with detailed explanations, optional bilingual technical-term definitions, local schema validation, and explicit content/verification status. The validator verifies required Sinhala script but cannot prove translation equivalence or factual accuracy.
- Deterministic notification decisions separate IMMEDIATE, DIGEST, and SKIP. Category-specific major-release/discovery/deployment signals can qualify a substantive, fresh, tier-1/2 news article for immediate delivery; routine relevant stories remain in daily/weekly digests, and mismatched or unsupported content is skipped. Immediate articles remain eligible for digests as before.
- Immediate Telegram delivery uses the same durable article notification state and atomic delivery reservation as retries; successfully sent messages are not re-sent, and failed attempts remain retryable.
- A MongoDB-backed article queue persists discoveries before extraction or Gemini processing, retries temporary failures with capped backoff, and recovers expired processing leases.
- Gemini retries transient HTTP and timeout failures with exponential jitter. A MongoDB-persisted circuit breaker pauses article processing during sustained outages while leaving queued work available for later runs.
- Official-source cybersecurity alerts are fetched independently of Gemini, deduplicated and queued in MongoDB, and retried after Telegram delivery failures. Reusable severity templates include incident IDs, confidence basis, affected systems, exploitation status, verified sources, defensive actions, explicit unknowns, available dates, and English/Sinhala explanations. BLUE alerts use a concise English summary; higher-priority and resolved alerts include the detailed structured explanation. Telegram HTML is escaped, links are restricted to trusted source domains, and multipart delivery records per-part progress for retry.
- The Security pipeline has a configurable `SECURITY_PIPELINE_DEADLINE_SECONDS` (default 180; allowed 30–600). Every source request has explicit connect/read timeouts, at most three attempts, a 40-second request/retry budget, and a bounded response size. Cancellation is cooperative; a running Python thread is not forcibly killed, and the monitor retains its MongoDB execution lock until every submitted pipeline worker has actually stopped.
- The Security deadline is not a hard deadline for the entire monitor. General News has a 240-second result wait, but the monitor joins its worker before releasing the lock; a stuck General News operation can therefore extend total runtime. The GitHub Actions workflow's 12-minute job timeout is an external ceiling, not a graceful in-process cancellation guarantee.
- CISA KEV findings are ORANGE; CVSS alone never produces RED. RED requires explicit active-exploitation evidence from a verified CISA or CERT/CC source. Delivery metrics distinguish incidents, notification batches, message parts, retries, and pending or failed alerts.
- MongoDB indexes, notification and monitor reservations, duplicate Telegram webhook update protection, and TTL cleanup indexes.
- A daily MongoDB retention cleanup at 03:00 UTC, with a manual `workflow_dispatch` option and storage-usage reporting.
- `/start`, `/help`, `/latest`, `/daily`, `/weekly`, `/sources`, and `/status` commands, restricted to the configured Telegram user ID.
- Unit tests that mock external services; real API credentials are not required for tests.

Gemini output is model-generated and can still be wrong. The bot preserves source links, labels primary/preliminary/single-source items, avoids claiming corroboration it did not perform, and does not send articles with no usable source URL. A source's tier is a routing hint, not a guarantee of accuracy. Security alerts use fixed English and Sinhala defensive guidance and do not call Gemini.

Article alerts include the English headline, category, importance, publication date when known, English summary, source-grounded impact/practical-implications text, Sinhala summary and explanation, and the original source link. Security incidents continue through their independent severity-based alert pipeline.

## Requirements

- Python 3.12
- A GitHub repository with Actions enabled
- Gemini API access and a Gemini API key
- Telegram bot token, destination chat ID, and your numeric Telegram user ID
- MongoDB Atlas database and a MongoDB database user

Do not paste tokens, passwords, connection strings, or API keys into source files, commits, issues, or chat. Any credentials previously shared in chat should be revoked/rotated before deployment.

## Local setup

1. Install Python 3.12.
2. In the project folder, create and activate a virtual environment:

   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

3. Install application and test dependencies:

   ```powershell
   python -m pip install -r requirements-dev.txt
   ```

4. Copy `.env.example` to `.env` and fill it locally. Keep `.env` untracked.
5. Run a one-time monitor or digest:

   ```powershell
   python main.py monitor
   python main.py daily
   ```

The first monitor run creates MongoDB indexes and may process multiple unseen articles. Use a test Telegram bot and test database first if you want to inspect behavior without sending messages to your main chat.

Run the unit suite without live API credentials:

```powershell
python -m pytest -q
```

To run a monitor through GitHub Actions without changing its schedule:

```powershell
gh workflow run news-monitor.yml --ref <branch>
gh run list --workflow news-monitor.yml --limit 1
gh run watch <run-id>
```

The existing 15-minute workflow schedule, GitHub dispatch, Telegram webhook
authentication, and `/latest` behavior are unchanged. The monitor still needs
the current configured MongoDB, Gemini, and Telegram settings. The optional
`SECURITY_PIPELINE_DEADLINE_SECONDS` setting bounds the Security worker; lock
contention remains bounded by `MONITOR_LOCK_MAX_WAIT_SECONDS` (default 180).

## Create/configure the services

### Gemini

Create an API key in Google AI Studio and set `GEMINI_API_KEY`. Configure `GEMINI_MODEL` explicitly in GitHub Repository Variables (or `.env` locally); the application does not silently select a model. As checked against Google's model documentation on 2026-12-10, `gemini-4-hydrogen` is a stable text-generation model with structured-output support, but capacity can still cause temporary 503 responses. The monitor retries temporary network, rate-limit, and server errors with capped exponential jitter; after two failed request operations, a MongoDB circuit breaker defers queued work for 15 minutes. An unavailable or unsupported model and invalid credentials fail without unbounded retries.

### Telegram

1. Create a bot with Telegram's official `@BotFather` and keep its token private.
2. Add the bot to your own private chat and send `/start`.
3. Set `TELEGRAM_CHAT_ID` to the destination chat and `TELEGRAM_ALLOWED_USER_ID` to your numeric Telegram account ID. The chat ID and user ID are identifiers; the bot token is a credential.
4. After deploying the Vercel webhook and configuring `TELEGRAM_WEBHOOK_SECRET` as described below, register `https://<deployment>/api/telegram/webhook` with Telegram. All supported commands now use this webhook; do not run `getUpdates` polling for this bot.

### MongoDB Atlas

1. Create a MongoDB Atlas 7.0+ cluster and a dedicated database user with only the permissions needed for this database. MongoDB 7.0+ is needed for the partial TTL indexes that apply different retention periods to daily and weekly digests.
2. Copy the `mongodb+srv://...` connection string into `MONGODB_URI`; select a database using `MONGODB_DATABASE` or leave the default.
3. Keep TLS enabled (the SRV URI does this by default), use a strong unique database password, and restrict network access where feasible.
4. GitHub-hosted runner egress IPs can change and may require a maintained allowlist. If you choose Atlas's broad `0.0.0.0/0` network rule to make hosted runners connect, understand that it exposes the database endpoint to the internet; compensate with a dedicated least-privilege user, strong rotated credentials, and no public database permissions. Never commit the URI.

MongoDB retention is enforced by the `cleanup` command and a daily GitHub Actions workflow at 03:00 UTC. Articles, processed queue records (from `processed_at`), permanently failed queue records (from `failed_at`), extracted content, and copied digest text are retained for 7 days; the exact retention boundary is eligible for cleanup. PENDING, RETRY, and PROCESSING queue records are never deleted based only on age; expired processing leases remain eligible for normal queue recovery. The legacy unconditional queue TTL index is removed during initialization, and surviving queue records are fingerprinted before migration completes. The `dedup_fingerprints` collection stores only URL hashes, the existing content hash, a bounded title, category, and expiry timestamp—not article bodies—and retains fingerprints for 90 days. Notifications retain the existing 30-day policy, except pending, sending, or retrying deliveries are preserved; webhook update records retain 7 days. RED/ORANGE security alerts are retained until explicitly resolved, then for 90 days; BLUE/GREEN alert history uses the 90-day alert-retention policy, with pending deliveries preserved. The cleanup does not delete source-registry entries, bot state, or records with missing/invalid timestamps. Integration health records use the configured 30-day retention; there is no separate MongoDB system-error-log collection.

MongoDB TTL deletion is asynchronous. The cleanup command also deletes eligible records in small batches and reports actual deletion counts. Database statistics include logical data and allocated collection/index storage, plus per-collection document counts and largest collections. Usage warnings are emitted at 70%, 85%, and 95% of `MONGODB_STORAGE_LIMIT_MB` (default 500 MB). MongoDB providers may retain allocated storage after documents are deleted; deletion does not guarantee an immediate reduction in allocated storage or provider-reported usage.

Retention settings can be overridden with `ARTICLE_RETENTION_DAYS` (7), `DEDUP_RETENTION_DAYS` (90), `RESOLVED_INCIDENT_RETENTION_DAYS` (90), `SECURITY_ALERT_RETENTION_DAYS` (90), `SOURCE_HEALTH_RETENTION_DAYS` (30), `SYSTEM_LOG_RETENTION_DAYS` (30), and `MONGODB_STORAGE_LIMIT_MB` (500). Values must be positive integers. Cleanup requires only `MONGODB_URI` and optional `MONGODB_DATABASE`; it does not require Telegram or Gemini credentials.

Preview cleanup before applying it, and back up the database before any
production cleanup. Dry-run reports eligible deletions and digest redactions
without deleting/redacting documents or initializing indexes:

```powershell
python main.py cleanup --dry-run
```

Run cleanup locally against a test database first:

```powershell
$env:MONGODB_URI = "mongodb://<test-database-connection>"
$env:MONGODB_DATABASE = "newsbot_test"
python main.py cleanup
```

Run the scheduled workflow manually from GitHub Actions, or dispatch it from the CLI:

```powershell
gh workflow run mongodb-retention-cleanup.yml --ref <branch>
gh run list --workflow mongodb-retention-cleanup.yml --limit 1
gh run watch <run-id>
```

The workflow uses the existing `MONGODB_URI` secret and optional `MONGODB_DATABASE` repository variable. It does not need Telegram or Gemini secrets. It writes the deletion and storage summary to the GitHub Actions job summary and exits unsuccessfully if the MongoDB connection or any cleanup operation fails.

Daily digests select articles published in the completed 24-hour window ending at 21:00 Asia/Colombo. Weekly digests select the completed seven-day window ending Sunday at 22:00 Asia/Colombo. The start is included and the end is excluded; selection uses `published_at`, not when an article happened to be collected. A manual run before its scheduled boundary sends the most recently completed window.

The daily Telegram briefing includes the reporting period, counts for AI, Technology,
Automation, Astronomy, and cybersecurity developments, up to three top stories
ranked by the existing importance score, remaining relevant stories, bilingual
summaries, and evidence-based takeaways. It links to each included
article's original URL, escapes article-supplied text for Telegram HTML, and sends
long briefings as clearly labeled messages without splitting an article section.
Articles without usable source URLs are excluded. The `/daily` command continues to
replay the latest formatted messages; older digest records without stored HTML
messages fall back to their readable plain-text copy.

The `/sources` command reports news and built-in security source-registry counts by health state, category,
region, country, and language, along with the latest collection totals and current
coverage gaps. News-feed metadata is maintained in `config/sources.yaml`; the separate
cybersecurity adapters are defined in `services/security_monitor_service.py`. The registry
does not discover or verify every news organization on the internet. Entries
explicitly marked `verification_status: VERIFIED` and
`verification_method: operator_config` are treated as operator-approved, not as
proof of domain ownership. New entries default to pending and must remain disabled
with `verification_status: PENDING_VERIFICATION` until an operator reviews them;
enabling a pending entry is rejected.
For configured news feeds, only RSS and Atom types currently have active collectors;
other declared feed types cannot be enabled until their adapters are implemented. Removing a
source from the YAML registry marks its persisted record retired and disabled.
Unknown geographic or language metadata is reported as `Unknown` rather than
inferred. The cybersecurity monitor checks CISA KEV, NIST NVD, CERT/CC, Sri Lanka
CERT, and GitHub Security Advisories as separate official-source adapters. Their
health and last-success timestamps are reported independently; endpoint
availability is not guaranteed. Current endpoint checks received successful
responses from CISA, NVD, CERT/CC, and GitHub. Sri Lanka CERT's TLS certificate
could not be validated from this workstation; the monitor keeps normal
certificate verification enabled and retries on later runs.

The monitor persists newly discovered articles before extraction and Gemini
processing. Failed work is retried on later scheduled runs with a five-attempt
limit and capped exponential backoff; exhausted items remain visible as FAILED
for 7 days. The Gemini circuit opens after two failed request operations and
remains open for 15 minutes.

The parallel intelligence defaults can be tuned with
`SECURITY_ALERT_FILTER_ENABLED=true`,
`SECURITY_INCIDENT_DEDUP_ENABLED=true`,
`SECURITY_NOTIFICATION_COOLDOWN_HOURS=24`,
`GENERAL_NEWS_IMMEDIATE_ALERTS_ENABLED=true`, and
`GENERAL_NEWS_PARALLEL_ENABLED=true`. Security filtering and incident
deduplication remain enabled by default. `SECURITY_NOTIFICATION_COOLDOWN_HOURS`
controls routine duplicate notification cooldown; it cannot suppress severity
escalations or other critical evidence upgrades.

Priority-first persistence is enabled by default. New settings:
`GENERAL_NEWS_PRIORITY_ENGINE_ENABLED=true`,
`GENERAL_NEWS_RELEVANCE_FIRST_DELIVERY=true`,
GENERAL_NEWS_PRIORITY_REQUIRED=false`,
`NEWS_PERSISTENCE_PRIORITY_FIRST=true`,
`NEWS_DIGEST_CANDIDATE_MAX_COUNT=100`,
`NEWS_DIGEST_CANDIDATE_RETENTION_HOURS=168`,
`NEWS_QUEUE_MAX_SIZE=200`,
`NEWS_QUEUE_MAX_RETRIES=5`,
and `NEWS_QUEUE_LEASE_SECONDS=900`.

Database reset is opt-in and never runs automatically.
`DATABASE_RESET_ENABLED=true` permits the manual reset command; it does not
bypass confirmation. Preview it with:

```powershell
python main.py database-reset --dry-run
```

Execute only after an external database backup and with both interactive
confirmations:

```powershell
python main.py database-reset --execute
```

Cybersecurity alert policy is deliberately conservative: CISA KEV entries are
ORANGE because they document known exploitation, without claiming exploitation
is ongoing. NVD CVSS scores can make an alert ORANGE but cannot alone make it
RED. RED requires explicit active-exploitation wording in verified CISA or
CERT/CC evidence. GREEN requires explicit verified resolution evidence; the
current adapters do not infer resolution merely from an advisory becoming old.
Alerts retain official references, affected products when provided, and
incident-aware English/Sinhala defensive guidance. Multipart Telegram delivery
persists sent message IDs and resumes at the first unconfirmed part after a
retry. Telegram cannot guarantee exactly-once delivery if a message was
accepted but the connection failed before its message ID or progress was stored.

Weekly reports use the same safe, section-based Telegram delivery and ranking rules,
with top-story context, remaining category-grouped bilingual coverage, cybersecurity
developments, and key takeaways. Previously delivered security events are labeled in
the weekly recap; the recap does not enqueue or redeliver alerts. Immediate article alerts use a concise "what happened / why it matters"
layout. `/help`, `/status`, and `/latest` responses use escaped HTML templates; the
latest-news acknowledgement is sent only after the existing GitHub workflow dispatch
succeeds. These scheduled workflows do not provide continuous or real-time monitoring.

Example daily briefing layout:

```text
📰 NEWSBOT — DAILY NEWS BRIEFING

📅 Date: Friday, 18 December 2026
🕘 Reporting period: 17 Dec 2026, 21:00 – 18 Dec 2026, 21:00 (Asia/Colombo)

Your daily briefing on AI, Technology, Automation & Robotics, and Astronomy & Space.

📊 TODAY'S OVERVIEW
Total new articles: 4
Artificial Intelligence: 1
Technology: 1
Automation & Robotics: 1
Astronomy & Space: 1

🔥 TOP STORIES
1. [Collected article headline]
🏷 Category: Artificial Intelligence
📰 Source: [Collected source name]

📝 Summary:
[Short source-grounded explanation]

💡 Why it matters:
[Simple impact explanation]

🔗 Read original article: [Original article URL]

📌 MORE NEWS
• [Another collected headline]
Category: Technology
[One-sentence summary]
🔗 [Original article URL]

🇱🇰 සිංහල සාරාංශය
[Natural Sinhala summary of the key developments]

💡 KEY TAKEAWAYS
• [A takeaway supported by the collected articles]
```

Example weekly report:

```text
📰 NEWSBOT — WEEKLY INTELLIGENCE REPORT

Reporting period: [start date] – [end date]
Relevant articles: [actual selected count]

Overall highlights
1. [Top headline]
Category: [Category] · Source: [Publisher]
[Collected English summary]
Why it matters: [Supported impact]
සිංහල සාරාංශය: [Natural Sinhala summary]
Read original article: [Validated source URL]

[Non-empty category sections and additional selected stories]

KEY TAKEAWAYS
• [Evidence-supported insight]

Newsbot — Personal AI News & Cybersecurity Intelligence
```

## GitHub deployment

Push this project to a GitHub repository. Under **Settings → Secrets and variables → Actions**, add these repository secrets:

| Secret | Value |
|---|---|
| `GEMINI_API_KEY` | Gemini API key |
| `MONGODB_URI` | Atlas connection string |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `TELEGRAM_CHAT_ID` | Destination chat ID |
| `TELEGRAM_ALLOWED_USER_ID` | Authorized numeric Telegram user ID |

Set these GitHub Repository Variables:

| Variable | Default |
|---|---|
| `GEMINI_MODEL` | Required; `gemini-4-hydrogen` is currently documented as stable and supports structured output |
| `MONGODB_DATABASE` | `personal_ai_news` |
| `MAX_ARTICLE_AGE_HOURS` | `48` (maximum publication age for immediate alerts) |
| `TELEGRAM_CHAT_ID` | Destination chat identifier |
| `TELEGRAM_ALLOWED_USER_ID` | Authorized numeric Telegram user ID |
| `GEMINI_MAX_ATTEMPTS` | `3` total attempts, including the first request (maximum `10`) |
| `GEMINI_RETRY_BASE_DELAY_SECONDS` | `1` |
| `GEMINI_RETRY_MAX_DELAY_SECONDS` | `8` |
| `MONITOR_LOCK_MAX_WAIT_SECONDS` | `180` (maximum time to wait for another monitor run) |
| `MONITOR_LOCK_RETRY_INITIAL_DELAY_SECONDS` | `5` |
| `MONITOR_LOCK_RETRY_MAX_DELAY_SECONDS` | `20` |

The monitor, daily-digest, and weekly-digest workflows prefer Telegram identifiers from Repository Variables and accept the existing `TELEGRAM_CHAT_ID` / `TELEGRAM_ALLOWED_USER_ID` secrets as a migration fallback.
`NEWSBOT_GITHUB_TOKEN` is not needed as a GitHub Actions secret; configure it
only in Vercel for webhook workflow dispatch.

Monitor lock contention is retried with bounded exponential backoff and jitter.
If the lock remains held after `MONITOR_LOCK_MAX_WAIT_SECONDS`, that run is
reported as skipped rather than as a successful monitoring cycle or a software
failure. The owner-scoped MongoDB lease remains authoritative.

### Integration checks

The **Newsbot Integration Tests** workflow is manually triggered from **Actions → Newsbot Integration Tests → Run workflow**. It independently checks MongoDB, Gemini model validation, English generation, Sinhala generation, Telegram bot authentication, and Telegram delivery, then prints a summary even if one check fails. It reuses `MONGODB_URI` but directs all test data operations to the separate `newsbot_integration_tests` database, not the production database. The MongoDB user must have permission to write to that test database. Each temporary record is deleted in a `finally` cleanup path.

The workflow maps the existing `TELEGRAM_CHAT_ID` secret to the integration test chat setting and makes one non-retried `sendMessage` request per workflow execution to avoid duplicate deliveries after an ambiguous network error. Run it only when a message in that configured chat is acceptable. Live integration checks use real external services and may consume Gemini quota; the unit suite does not require credentials.

With all checks configured and delivery enabled, the final step summary is:

```text
MongoDB: PASS
Gemini Model Validation: PASS
Gemini English: PASS
Gemini Sinhala: PASS
Telegram Authentication: PASS
Telegram Delivery: PASS
FINAL RESULT: ALL INTEGRATION TESTS PASSED
```

Then open **Actions**, enable workflows if prompted, and manually run **News monitor**. Inspect the log for source health and API failures. Manually run **Daily digest** or **Weekly digest** to test those paths. GitHub scheduled workflows are defined in UTC; they can be delayed during high load and are not an exact-time or uptime guarantee. In a fork, scheduled workflows may be disabled until enabled by a maintainer.

The monitor schedule is every 15 minutes. Daily digest is scheduled for 21:00 Asia/Colombo (15:30 UTC); weekly digest is Sunday 22:00 Asia/Colombo (16:30 UTC). The monitor, daily digest, and weekly digest use separate concurrency groups, so a pending monitor run cannot replace a scheduled digest. Within the monitor group, GitHub keeps one run active and one pending; a newer pending monitor run can replace an older pending run instead of building a backlog. GitHub cron does not promise exact start times.

Actions usage is subject to GitHub's current plan, repository visibility, runner, storage, and concurrency limits. A 15-minute schedule can mean up to 96 monitor starts per day before digest runs, and public/private repository billing rules differ. Check the current GitHub Actions billing documentation; free execution is not unlimited or guaranteed.

## Vercel serverless API

Vercel uses the file-based Python Functions in `api/`; the root `main.py` remains
the existing command-line application. The endpoints reuse its monitor and
digest functions rather than maintaining a second implementation. The handlers
follow Vercel's [Python `/api` directory conventions](https://vercel.com/docs/functions/runtimes/python/api-directory);
`framework: null` selects Vercel's **Other** preset so each file under `api/`
is deployed as its own function. The function and cron settings use the documented
[`vercel.json` schema](https://vercel.com/docs/project-configuration/vercel-json).

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api` | Public liveness response (`{"status":"ok","service":"newsbot"}`) |
| `POST` | `/api/monitor` | Run the existing news monitor |
| `POST` | `/api/daily` | Generate and send the daily digest |
| `POST` | `/api/weekly` | Generate and send the weekly digest |
| `POST` | `/api/telegram/webhook` | Validate Telegram updates and dispatch authorized `/latest` requests |

The webhook validates `X-Telegram-Bot-Api-Secret-Token` and
`TELEGRAM_ALLOWED_USER_ID`, accepts the existing supported bot commands, and
uses a MongoDB-backed update-ID check. `/latest` dispatches only
`ThinukaVinjaya/Newsbot`'s `news-monitor.yml` workflow with the
`request_source=telegram_latest` input; news collection stays in the existing
GitHub Actions monitor. Repeated `/latest` requests are limited to one every 15
minutes. The webhook replies with “🔎 Newsbot is checking the latest news. I'll
send you an update shortly.” The workflow sends a completion message for
success, no new articles, or failure. `/start`, `/help`, `/daily`, `/weekly`,
and `/status` remain available through this webhook.

Daily and weekly endpoints also accept authenticated `GET` requests for Vercel
Cron Jobs, which invoke paths with `GET`. Monitor remains `POST`-only. Scheduled
task endpoints require `Authorization: Bearer <NEWSBOT_CRON_SECRET>`; missing or
incorrect credentials do not trigger work. A missing server-side secret returns
`503`, invalid credentials return `401`, overlapping monitor execution returns
`409`, and task failures return a generic `500` JSON response without exception
details. Successful responses include `status: "succeeded"` or
`status: "no_new_articles"` and task counts; a previously reserved digest
returns `status: "already_processed"`. Task failures return
`{"ok":false,"status":"failed","error":"task_failed"}`. The monitor lock and existing
digest-period reservation prevent overlapping execution and duplicate digest
delivery where practical. Unsupported methods return JSON `405` responses;
`GET /api/monitor` is rejected, while authenticated digest GETs are retained
for Vercel Cron.

### Deploy to Vercel

1. Import the GitHub repository into Vercel and set the project root to the
   repository root. Keep the **Other** framework preset from `vercel.json`;
   Vercel detects the Python functions and installs dependencies from
   `requirements.txt`.
2. Add the environment variables below in **Project Settings → Environment
   Variables** for Production (and Preview if you will test there). Mark all
   credentials as sensitive. Do not put secret values in source control.
3. Deploy. Verify `GET https://<deployment>/api` returns the JSON liveness
   response. Check that `POST /api/monitor` without authorization returns
   `401`; do not test an authenticated request against production unless you
   intend it to collect news and send Telegram messages.
4. Confirm the Daily and Weekly Cron Jobs in Vercel's **Schedules → Cron Jobs**
   dashboard after deploying to Production.

Required settings for scheduled task endpoints:

| Name | Use |
|---|---|
| `NEWSBOT_CRON_SECRET` | Bearer secret for all scheduled API calls; use a random value of at least 16 characters |
| `MONGODB_URI` | MongoDB Atlas connection string |
| `MONGODB_DATABASE` | Database name; defaults to `personal_ai_news` |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `TELEGRAM_CHAT_ID` | Destination chat |
| `TELEGRAM_ALLOWED_USER_ID` | Authorized Telegram command user ID |
| `GEMINI_API_KEY` | Required by monitoring, not by digest generation |
| `GEMINI_MODEL` | Required by monitoring, not by digest generation |

Additional settings for the Telegram webhook:

| Name | Use |
|---|---|
| `TELEGRAM_WEBHOOK_SECRET` | Secret Telegram sends in the webhook header; must match the value registered with `setWebhook` |
| `NEWSBOT_GITHUB_TOKEN` | Fine-grained PAT restricted to `ThinukaVinjaya/Newsbot` with **Actions: write** permission; used only by the Vercel webhook |

The monitor also accepts `GEMINI_MAX_ATTEMPTS`,
`GEMINI_RETRY_BASE_DELAY_SECONDS`, `GEMINI_RETRY_MAX_DELAY_SECONDS`, and
`GITHUB_TOKEN`. The Gemini retry settings default to `3`, `1`, and `8`
respectively; GitHub release collection works without a token at a lower API
rate limit. `CRON_SECRET` is an optional alias recognized by the API. Vercel's
native Cron feature automatically sends `CRON_SECRET` as a Bearer token, so set
it to the same value as `NEWSBOT_CRON_SECRET` if using Vercel Cron.

To configure the Telegram webhook:

1. In Vercel **Project Settings → Environment Variables**, set
   `TELEGRAM_WEBHOOK_SECRET` to a randomly generated value using only letters,
   digits, underscores, or hyphens. Add `NEWSBOT_GITHUB_TOKEN` as a fine-grained
   personal access token limited to this repository with **Actions: write**.
   Also configure the existing `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`,
   `TELEGRAM_ALLOWED_USER_ID`, `MONGODB_URI`, and `MONGODB_DATABASE` settings.
2. Deploy or redeploy so the Production function receives these values.
3. From a PowerShell session where `TELEGRAM_BOT_TOKEN` and
   `TELEGRAM_WEBHOOK_SECRET` are set, register the endpoint (replace the host
   with the deployed Production domain):

   ```powershell
   curl.exe --fail-with-body --silent --show-error -X POST `
     "https://api.telegram.org/bot$env:TELEGRAM_BOT_TOKEN/setWebhook" `
     --data-urlencode "url=https://<deployment>/api/telegram/webhook" `
     --data-urlencode "secret_token=$env:TELEGRAM_WEBHOOK_SECRET" `
     --data-urlencode 'allowed_updates=["message"]'
   ```

   Telegram must be able to reach the HTTPS deployment. Check the returned
   `ok` value and, if needed, inspect
   `https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/getWebhookInfo`.
4. Send `/latest` from the account whose numeric ID is configured in
   `TELEGRAM_ALLOWED_USER_ID`. The bot acknowledges the request, **News
   monitor** should appear under GitHub **Actions**, and the bot sends the
   completion result when the workflow finishes. A new request is throttled
   for 15 minutes.

The GitHub token is not included in dispatch responses or application logs. Do
not add it to the GitHub workflow secrets unless needed for another independent
purpose. Vercel's `TELEGRAM_WEBHOOK_SECRET` must exactly match the secret passed
to Telegram's `setWebhook`.

### Scheduling and execution limits

`vercel.json` configures only the daily digest (`30 15 * * *`, 21:00 Sri Lanka
time) and weekly digest (`30 16 * * 0`, Sunday 22:00 Sri Lanka time). Vercel Cron
uses UTC. On the Hobby plan, each Cron job can run at most once per day and its
invocation can be delayed by up to 59 minutes; a 15-minute monitor schedule is
not supported and would fail deployment ([plan limits](https://vercel.com/docs/cron-jobs/usage-and-pricing)).
The API functions are configured for the documented Hobby maximum duration of
300 seconds ([function limits](https://vercel.com/docs/functions/limitations#max-duration)).
A monitor run exceeding that duration can still time out; use the existing
GitHub Actions workflow for longer runs.

To keep 15-minute monitoring, use either the existing **News monitor** GitHub
Actions workflow (recommended fallback, runs `python main.py monitor`) or an
external scheduler such as cron-job.org. For an external scheduler, create a
job every 15 minutes with:

- Method: `POST`
- URL: `https://<production-deployment>/api/monitor`
- Header: `Authorization: Bearer <NEWSBOT_CRON_SECRET>`
- Body: empty

Store the secret in the scheduler's protected header/secret store, not in the
URL. Confirm the scheduler follows HTTPS certificate validation and inspect
its response status; `409` means another monitor run already holds the
MongoDB-backed lock. Do not schedule both GitHub Actions and an external
monitor unless duplicate invocation is intended.

MongoDB's existing TTL indexes asynchronously expire article and notification
records after 30 days, daily digests after 30 days, and weekly digests after 90
days. This automatic cleanup does not require an additional monthly Vercel
schedule.

## Source configuration and health

Edit `config/sources.yaml` to add or disable feed sources. Each enabled source needs a real feed URL, category, source type, tier, language, and description. Test new endpoints before enabling them. The European Space Agency feed is currently disabled because its configured URL returned HTTP 404; re-enable only after validating a replacement. Google News RSS is intended for personal, non-commercial feed-reader use under Google's feed terms; query categories/terms are in `collectors/google_news_collector.py`. arXiv categories are in the YAML configuration.

Failed feeds are logged individually and do not prevent other sources from running. Source status, last success, last error, consecutive failures, and article counts are recorded in MongoDB for RSS/Atom, Google News categories, arXiv, GitHub releases, article extraction, Gemini, Telegram, and MongoDB processing checks. Google News/arXiv availability and publisher access policies may change.

## Telegram and notification behavior

- New HIGH and CRITICAL stories are sent immediately after successful processing.
- MEDIUM and LOW stories are included in daily and weekly digests; HIGH and CRITICAL immediate alerts are not repeated in digests.
- A scheduled monitor run does not send a message if no new qualifying story is found.
- Duplicate detection uses URL/content/headline similarity. It can miss paraphrased event duplicates or occasionally group very similar headlines; it is deliberately conservative.
- Telegram calls are retried on failures and pending/failed HIGH or CRITICAL alerts are retried on later monitor runs. Delivery status is only set to `sent` after API confirmation. A crash after Telegram accepts a message but before MongoDB records success cannot be made exactly-once by Telegram's API; notification reservations reduce concurrent duplicates but cannot eliminate that distributed-systems edge case.
- `/latest`, `/daily`, `/weekly`, `/status`, `/start`, and `/help` are authorized using `TELEGRAM_ALLOWED_USER_ID`; webhook requests also require Telegram's configured secret header.
- `/latest` dispatches the existing monitor workflow. Completion messages distinguish successful monitoring, no new articles, and failure.
- The monitor workflow no longer calls `getUpdates` or removes the webhook. Do not run another polling client for this bot.

## Testing

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
python -m compileall -q .
python -m pytest -q
```

Tests mock Gemini, Telegram, feeds, and MongoDB. No live credentials are needed. Run these commands from the project root using Python 3.12. Do not run deployment workflows against production credentials until local tests pass.

The `Python tests` GitHub Actions workflow runs the test suite on pushes and pull requests using Python 3.12.

To run live integration checks locally, configure the GitHub workflow's environment values without putting credentials in source control, then run `python -m scripts.integration_checks`. Use the separate test database and leave `TELEGRAM_TEST_DELIVERY=skip` unless you explicitly want one message sent to the test chat.

## Troubleshooting

- **Missing environment variables:** Check spelling in `.env` or Actions secrets. Secrets are not available to workflows from some fork contexts.
- **MongoDB timeout:** Check URI encoding, Atlas database user, TLS, IP access list, and runner egress policy.
- **Telegram webhook errors:** Confirm the deployed URL, `TELEGRAM_WEBHOOK_SECRET`, registered `setWebhook` secret, bot token, and Vercel logs. Do not use `getUpdates` while the webhook is active.
- **Telegram unauthorized:** Verify both the destination chat ID and numeric allowed user ID.
- **Gemini quota/model error:** Check account quota and current model names; set `GEMINI_MODEL` to an available model.
- **No messages:** A source may have no new articles; an item must have content to summarize, a valid original URL, and HIGH/CRITICAL importance for an immediate alert.
- **Scheduled workflow missing:** Confirm Actions are enabled and inspect repository schedule restrictions and workflow file placement on the default branch.

## Limitations

This is a best-effort personal news collector, not a fact-checking newsroom or a full-text archive. Websites can block extraction, content may be partial, sources can change feed URLs, free quotas may change, and GitHub scheduled runs may be delayed or skipped. The implementation uses source tiers and available corroboration but currently does not perform cross-publisher claim-level corroboration automatically.
