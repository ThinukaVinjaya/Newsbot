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

    def cleanup(received_settings):
        cleanup_calls.append(received_settings)
        return {
            "success": True,
            "deleted_documents": 3,
            "expired_articles": 2,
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
    assert cleanup_calls == [settings]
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
        lambda _settings: {
            "success": False,
            "deleted_documents": 0,
            "expired_articles": 0,
            "execution_seconds": 0,
        },
    )

    with pytest.raises(SystemExit) as exc_info:
        main.main()

    assert exc_info.value.code == 1
