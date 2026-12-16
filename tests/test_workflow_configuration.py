from pathlib import Path


WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def test_scheduled_workflows_have_expected_crons_and_independent_concurrency():
    expected = {
        "news-monitor.yml": 'cron: "*/15 * * * *"',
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
    assert "run: python -m scripts.integration_checks" in workflow
    assert "MONGODB_TEST_URI: ${{ secrets.MONGODB_URI }}" in workflow
    assert "MONGODB_TEST_DATABASE: newsbot_integration_tests" in workflow
    assert "GEMINI_MODEL: ${{ vars.GEMINI_MODEL }}" in workflow
    assert 'GEMINI_MAX_ATTEMPTS: "3"' in workflow
    assert 'GEMINI_RETRY_BASE_DELAY_SECONDS: "1"' in workflow
    assert 'GEMINI_RETRY_MAX_DELAY_SECONDS: "8"' in workflow
    assert "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}" in workflow
    assert "TELEGRAM_TEST_CHAT_ID: ${{ secrets.TELEGRAM_CHAT_ID }}" in workflow
    assert "TELEGRAM_TEST_DELIVERY: send" in workflow
    assert "cancel-in-progress: false" in workflow


def test_news_monitor_limits_gemini_work_per_scheduled_run():
    workflow = (WORKFLOWS / "news-monitor.yml").read_text(encoding="utf-8")
    assert 'MAX_ARTICLES_PER_RUN: "8"' in workflow
    assert 'cron: "*/15 * * * *"' in workflow
    assert "timeout-minutes: 12" in workflow


def test_news_monitor_dispatch_input_and_completion_reporting():
    workflow = (WORKFLOWS / "news-monitor.yml").read_text(encoding="utf-8")
    assert "request_source:" in workflow
    assert "- telegram_latest" in workflow
    assert "request_id:" in workflow
    assert "inputs.request_source == 'telegram_latest'" in workflow
    assert "python -m scripts.notify_latest_result" in workflow
    assert "GITHUB_TOKEN: ${{ github.token }}" in workflow
    assert "getUpdates" not in workflow
