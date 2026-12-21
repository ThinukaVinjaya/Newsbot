from types import SimpleNamespace

import pytest

import main


def test_cleanup_cli_needs_no_telegram_or_gemini_credentials(
    monkeypatch,
    tmp_path,
):
    settings = SimpleNamespace()
    settings_calls = []
    cleanup_calls = []
    summary = tmp_path / "github-summary.md"

    def load_settings(**kwargs):
        settings_calls.append(kwargs)
        return settings

    def cleanup(received_settings, *, dry_run=False):
        cleanup_calls.append((received_settings, dry_run))
        return {
            "success": True,
            "dry_run": dry_run,
            "deleted_documents": 3,
            "would_delete_documents": 0,
            "expired_articles": 2,
            "would_scrub_digests": 0,
            "execution_seconds": 0.25,
        }

    monkeypatch.setattr("sys.argv", ["main.py", "cleanup"])
    monkeypatch.setattr(main.Settings, "from_env", load_settings)
    monkeypatch.setattr(main, "run_cleanup", cleanup)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    main.main()

    assert settings_calls == [
        {"require_gemini": False, "require_telegram": False}
    ]
    assert cleanup_calls == [(settings, False)]
    assert "Deleted documents: 3" in summary.read_text(encoding="utf-8")


def test_cleanup_cli_returns_failure_status_when_cleanup_is_incomplete(
    monkeypatch,
):
    monkeypatch.setattr("sys.argv", ["main.py", "cleanup"])
    monkeypatch.setattr(
        main.Settings,
        "from_env",
        lambda **_kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(
        main,
        "run_cleanup",
        lambda _settings, *, dry_run=False: {
            "success": False,
            "dry_run": dry_run,
            "deleted_documents": 0,
            "would_delete_documents": 0,
            "expired_articles": 0,
            "would_scrub_digests": 0,
            "execution_seconds": 0,
        },
    )

    with pytest.raises(SystemExit) as exc_info:
        main.main()

    assert exc_info.value.code == 1


def test_cleanup_cli_passes_dry_run_and_reports_candidates(monkeypatch, tmp_path):
    settings = SimpleNamespace()
    received = []
    summary = tmp_path / "github-summary.md"

    monkeypatch.setattr(
        "sys.argv",
        ["main.py", "cleanup", "--dry-run"],
    )
    monkeypatch.setattr(
        main.Settings,
        "from_env",
        lambda **_kwargs: settings,
    )

    def cleanup(_settings, *, dry_run=False):
        received.append(dry_run)
        return {
            "success": True,
            "dry_run": dry_run,
            "deleted_documents": 0,
            "would_delete_documents": 4,
            "expired_articles": 1,
            "would_delete_digests": 0,
            "execution_seconds": 0,
        }

    monkeypatch.setattr(main, "run_cleanup", cleanup)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    main.main()

    assert received == [True]
    report = summary.read_text(encoding="utf-8")
    assert "- Mode: dry run" in report
    assert "- Documents that would be deleted: 4" in report
    assert "- Digest records that would be deleted: 0" in report


def test_cleanup_dry_run_skips_database_index_initialization(monkeypatch):
    lifecycle = []
    settings = SimpleNamespace(
        mongodb_uri="mongodb://test",
        mongodb_database="test",
        article_retention_days=7,
        dedup_retention_days=90,
    )

    class Database:
        def initialize(self):
            lifecycle.append("initialize")

        def close(self):
            lifecycle.append("close")

    class Cleaner:
        def __init__(self, _database, _settings):
            pass

        def run(self, *, dry_run=False):
            lifecycle.append(("run", dry_run))
            return {"success": True, "dry_run": dry_run}

    monkeypatch.setattr(
        main,
        "MongoDBService",
        lambda *_args, **_kwargs: Database(),
    )
    monkeypatch.setattr(main, "MongoDBCleanupService", Cleaner)

    result = main.run_cleanup(settings, dry_run=True)

    assert result == {"success": True, "dry_run": True}
    assert lifecycle == [("run", True), "close"]
