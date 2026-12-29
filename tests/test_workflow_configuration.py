from pathlib import Path

from services.mongodb_service import EXECUTION_LOCK_LEASE_SECONDS


WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def test_scheduled_workflows_have_expected_crons_and_independent_concurrency():
    expected = {
        "news-monitor.yml": 'cron: "7,22,37,52 * * * *"',
        "daily-digest.yml": 'cron: "30 15 * * *"',
        "weekly-digest.yml": 'cron: "30 16 * * 0"',
    }
    content = {
        name: (WORKFLOWS / name).read_text(encoding="utf-8")
        for name in expected
    }
    for name, cron in expected.items():
        assert cron in content[name]
    groups = []
    for workflow in content.values():
        line = next(line for line in workflow.splitlines() if "group:" in line)
        groups.append(line.strip())
    assert len(groups) == len(set(groups))


def test_integration_workflow_is_manual_and_maps_existing_secrets():
    workflow = (WORKFLOWS / "integration-tests.yml").read_text(encoding="utf-8")
    assert "workflow_dispatch:" in workflow
    assert "python-version: \"3.12\"" in workflow
    assert "run: python -u -m scripts.integration_checks" in workflow
    assert "MONGODB_TEST_URI: ${{ secrets.MONGODB_URI }}" in workflow
    assert "MONGODB_TEST_DATABASE: newsbot_integration_tests" in workflow
    assert "GEMINI_MODEL: ${{ vars.GEMINI_MODEL }}" in workflow
    assert 'GEMINI_MAX_ATTEMPTS: "2"' in workflow
    assert 'GEMINI_RETRY_BASE_DELAY_SECONDS: "1"' in workflow
    assert 'GEMINI_RETRY_MAX_DELAY_SECONDS: "3"' in workflow
    assert "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}" in workflow
    assert "TELEGRAM_TEST_CHAT_ID: ${{ secrets.TELEGRAM_TEST_CHAT_ID }}" in workflow
    assert "TELEGRAM_TEST_DELIVERY: ${{ inputs.telegram_test_delivery || 'skip' }}" in workflow
    assert "default: skip" in workflow
    assert "- send" in workflow
    assert "cancel-in-progress: false" in workflow


def test_news_monitor_limits_gemini_work_per_scheduled_run():
    workflow = (WORKFLOWS / "news-monitor.yml").read_text(encoding="utf-8")
    assert "MAX_ARTICLES_PER_RUN: ${{ vars.MAX_ARTICLES_PER_RUN || '12' }}" in workflow
    assert "GEMINI_MAX_CONCURRENCY:" in workflow
    assert "GEMINI_REQUEST_TIMEOUT_MS:" in workflow
    assert "NEWS_QUEUE_MAX_RETRIES:" in workflow
    assert "NEWS_QUEUE_LEASE_SECONDS:" in workflow
    assert "ARTICLE_RETENTION_DAYS:" in workflow
    assert "DEDUP_RETENTION_DAYS:" in workflow
    assert 'cron: "7,22,37,52 * * * *"' in workflow
    assert "timeout-minutes: 12" in workflow
    assert EXECUTION_LOCK_LEASE_SECONDS > 12 * 60
    assert "group: personal-news-assistant-news-monitor\n" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "MONITOR_LOCK_MAX_WAIT_SECONDS:" in workflow
    assert "MONITOR_LOCK_RETRY_INITIAL_DELAY_SECONDS:" in workflow
    assert "MONITOR_LOCK_RETRY_MAX_DELAY_SECONDS:" in workflow


def test_news_monitor_dispatch_input_and_completion_reporting():
    workflow = (WORKFLOWS / "news-monitor.yml").read_text(encoding="utf-8")
    assert "request_source:" in workflow
    assert "- telegram_latest" in workflow
    assert "request_id:" in workflow
    assert "inputs.request_source == 'telegram_latest'" in workflow
    assert "python -m scripts.notify_latest_result" in workflow
    assert "GITHUB_TOKEN: ${{ github.token }}" in workflow
    assert "getUpdates" not in workflow


def test_digest_workflows_keep_retention_indexes_consistent():
    for name in ("daily-digest.yml", "weekly-digest.yml"):
        workflow = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "ARTICLE_RETENTION_DAYS: ${{ vars.ARTICLE_RETENTION_DAYS || '14' }}" in workflow
        assert "DEDUP_RETENTION_DAYS: ${{ vars.DEDUP_RETENTION_DAYS || '90' }}" in workflow


def test_mongodb_cleanup_workflow_is_daily_and_manual():
    workflow = (
        WORKFLOWS / "mongodb-retention-cleanup.yml"
    ).read_text(encoding="utf-8")
    assert 'cron: "0 3 * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "MONGODB_URI: ${{ secrets.MONGODB_URI }}" in workflow
    assert "run: python -u main.py cleanup" in workflow
    assert "TELEGRAM_BOT_TOKEN" not in workflow
    assert "GEMINI_API_KEY" not in workflow
