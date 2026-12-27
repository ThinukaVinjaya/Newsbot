# NEXORA AI

**See Beyond. Know More. Stay Ahead.**

NEXORA AI is a personal bilingual intelligence assistant for tracking
developments in AI, technology, automation and robotics, astronomy and space,
science and research, and cybersecurity. It collects from configured public sources, evaluates news
quality, stores articles and delivery state in MongoDB Atlas, creates English
and Sinhala summaries with Gemini, and sends selected alerts and digests through
Telegram.

Developed by Thinuka Vinjaya Wickramanayaka, Sri Lanka.

## Architecture

- Python 3.12 application and bounded worker pools.
- GitHub Actions for scheduled monitoring, digests, tests, and retention
  cleanup.
- MongoDB Atlas for article queues, source health, analysis, notification
  history, incident records, digests, and execution state.
- Google Gemini API for structured analysis and bilingual summaries.
- Telegram Bot API for outbound notifications.

The general-news and cybersecurity pipelines are independent. This repository
does not include a dashboard, web server, Vercel deployment, or n8n workflow.

## Monitoring and delivery

The five general-news categories are **AI**, **Technology**,
**Automation & Robotics**, **Astronomy & Space**, and **Science & Research**.
Cybersecurity has its own independent severity- and evidence-based pipeline covering both
vulnerabilities and real-world cyberattack incidents.

General news is relevance-first:

- **IMMEDIATE** — important, evidence-backed and time-sensitive developments.
- **DIGEST** — relevant routine developments with a trustworthy source and
  usable evidence.
- **SKIP** — stale, undated, irrelevant, promotional, duplicate, or unsupported
  content.

Priority labels are not a general-news delivery gate. Category inference uses
article subject matter rather than publisher names alone. Articles without a
trustworthy publication or source-update date are not treated as fresh.

Cybersecurity alert severity is evaluated independently. A CVE mention or CVSS
score alone does not establish active exploitation. Alerts include English and
Sinhala explanations and defensive guidance when supported by the source
evidence.

Daily and weekly digests preserve article links and bilingual summaries.
Telegram delivery records message IDs and uses recoverable delivery states.
Telegram does not provide a general idempotency key for `sendMessage`; if
Telegram accepts a message but the response or subsequent database update is
lost, a retry can produce a duplicate.

Execution metrics use different units intentionally:

- General article notification counts represent article notifications; security
  incident counts represent incidents. `telegram_notifications_sent` is their
  combined compatibility total, while the component metrics remain separate.
- `telegram_messages_sent` counts confirmed Telegram messages, independent of
  whether MongoDB later persisted the notification state.
  `telegram_message_parts_sent` counts delivered content chunks; each chunk is
  currently one Telegram message.
- Digest `eligible_article_count` is the bilingual, source-linked DIGEST set;
  `selected_article_count` is what the formatter chose; and
  `included_article_count` is nonzero only after successful delivery and
  persistence. Failed sends remain recoverable and do not mark articles sent.
- Digest history also records `digest_articles_eligible`, the applicable
  `daily_digest_articles_*` or `weekly_digest_articles_*` selected/sent/included
  counts, and `digest_articles_excluded_by_reason`. Digest article counts are
  not Telegram message or message-part counts. Exclusions cover in-period,
  not-yet-included records; previously included articles are not counted as
  excluded. A confirmed sent digest whose article inclusion update was
  incomplete is reconciled on a rerun without resending the digest.
- Digest history records `daily_digest_delivery_attempted` or
  `weekly_digest_delivery_attempted` as cumulative Telegram delivery attempts,
  and the corresponding `*_delivery_succeeded` value only after Telegram
  accepts the digest. Digest articles are revalidated for category and routine
  or promotional content before selection.
- New digest eligibility uses `digest_eligible_at`, distinct from article
  freshness. Legacy records fall back to their persisted freshness reference
  (publication date first, then source-update date), legacy date fields, and
  finally their persistence date. The persistence-date fallback only assigns
  legacy DIGEST records to a digest period; it never makes an article fresh.
  Both daily and weekly eligibility are persisted on article records, and
  digest generation reads those records, not immediate-notification documents.
- `security_alerts_exhausted_pending`, `security_alerts_retry_eligible`, and
  `security_expired_processing_leases` describe queue state, not delivered
  alerts. Gemini request metrics distinguish operations, actual attempts,
  retries, successes, permanent failures, retry exhaustion, and circuit state.
  Security source request counts are logical requests; attempt metrics are
  separately exposed by source. Sanitized failure reasons include exception
  types and numeric error codes only, not raw exception messages.

## Sources

General sources are configured in [`config/sources.yaml`](./config/sources.yaml)
and collected through RSS/Atom, Google News, arXiv, and selected GitHub
releases. The independent security collector includes CISA KEV, NVD, CERT/CC,
Sri Lanka CERT, and GitHub Security Advisories. Source timeouts and failures are
handled independently so one source failure does not stop the other sources or
pipeline.

## GitHub Actions schedules

Schedules are best-effort; GitHub Actions does not provide a real-time delivery
SLA.

- Monitor: every 15 minutes (`:07`, `:22`, `:37`, and `:52` UTC).
- Daily digest: 21:00 Asia/Colombo.
- Weekly digest: Sunday 22:00 Asia/Colombo.
- Retention cleanup: daily at 08:30 Asia/Colombo, and manually dispatchable.
- Integration checks: manual dispatch only.

## Configuration

### Local Windows setup

Use Python 3.12:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Set local values in `.env`; do not commit it. The example file contains blank
secret values and safe defaults. `MAX_ARTICLE_AGE_HOURS` defaults to 48.

### GitHub Actions secrets and variables

Required secrets:

- `MONGODB_URI`
- `GEMINI_API_KEY`
- `TELEGRAM_BOT_TOKEN`

Required repository variables (or the documented secret fallback):

- `GEMINI_MODEL`
- `TELEGRAM_CHAT_ID` (can instead be a secret)
- `TELEGRAM_ALLOWED_USER_ID` (can instead be a secret)
- `MONGODB_DATABASE`

Optional variables include Gemini retry/concurrency settings,
`MAX_ARTICLE_AGE_HOURS`, `MAX_ARTICLES_PER_RUN`, queue limits,
`RSS_SOURCE_MAX_ENTRIES`, `ARXIV_MAX_RESULTS_PER_CATEGORY`, and retention
periods. RSS and arXiv limits prevent large archives from consuming collection
and processing capacity. See [`.env.example`](./.env.example) for names and defaults.

For manual integration checks, configure a **separate** `TELEGRAM_TEST_CHAT_ID`
secret. Message delivery defaults to skipped and requires selecting `send` on
the manual workflow dispatch. The integration workflow always targets the
`newsbot_integration_tests` database, not the configured production database.

### Retention defaults

- Articles: 14 days, allowing the full weekly digest window to be assembled.
- Deduplication fingerprints: 90 days.
- Sent Telegram history, digest history, and security incident history: retained
  by default (`*_RETENTION_DAYS=0` means no age-based deletion).
- Source health records: 30 days.

Positive notification, digest, or security-history retention values explicitly
opt into deletion. Cleanup supports `--dry-run`; it is separate from ordinary
monitor execution. Do not run a database reset against production.

## CLI

```powershell
python main.py monitor
python main.py daily
python main.py weekly
python main.py queue-audit
python main.py cleanup --dry-run
```

`queue-audit` reports queue counts without initializing indexes or mutating
records. The `database-reset` command is disabled by default and is not part of
normal operations.

### Telegram commands

Inbound Telegram commands (`/latest`, `/daily`, `/weekly`, `/sources`, and
`/status`) are **not active** in this GitHub Actions-only deployment. The
repository has a webhook handler but no webhook receiver or polling workflow.
They are not advertised as available bot commands. Outbound notifications and
scheduled digests do not depend on inbound commands.

## Privacy and security

- Keep `.env`, MongoDB credentials, bot tokens, and API keys out of Git and logs.
- Use a dedicated test database and dedicated test Telegram chat for live
  integration checks.
- Article extraction allows public HTTP(S) destinations only, validates
  redirects, and does not disable TLS verification.
- Unit tests mock external services and must not send Telegram messages or
  mutate production MongoDB data.
- Database reset is disabled by default. No destructive migration is run
  automatically.
- No license file is present. The project owner must choose a license before
  describing the repository as open source.

## Testing

```powershell
python -m compileall -q .
python -m pytest -q
git diff --check
```

Tests use mocks for external services. They do not prove live MongoDB, Gemini,
or Telegram behavior.

## Troubleshooting

- **Missing configuration:** check required secrets and variables above; never
  paste secret values into logs or issue reports.
- **No eligible articles:** review the read-only queue audit and source health;
  undated, stale, and irrelevant content is intentionally excluded.
- **Gemini transient errors:** inspect retry and concurrency settings; do not
  raise retry counts without evidence.
- **Telegram delivery failures:** check bot permissions and the configured chat;
  distinguish article/incident counts from Telegram messages and message parts.
- **Digest already processed:** each daily/weekly period is reserved to prevent
  duplicate scheduled delivery.

## Production release checklist

1. Review the diff and run the test suite with Python 3.12.
2. Confirm repository secrets and variables without printing their values.
3. Give the integration identity access only to `newsbot_integration_tests`.
4. Keep integration Telegram delivery skipped unless a dedicated test chat is
   configured and explicitly selected for a manual run.
5. Review the read-only queue audit and cleanup dry run before rollout.
6. Confirm monitor, daily, weekly, and cleanup workflows are enabled and inspect
   their first controlled executions.
7. Verify live MongoDB/Gemini/Telegram behavior separately; unit tests do not
   establish production readiness.

## Known limitations

- Scheduled GitHub Actions jobs may be delayed or skipped by GitHub.
- Gemini concurrency limiting is shared within a process, not across multiple
  independent Actions runners.
- Inbound Telegram commands are not implemented for the current deployment.
- Telegram sends cannot guarantee exactly-once delivery.
