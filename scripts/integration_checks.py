from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from pymongo import MongoClient

from services.gemini_service import GeminiService
from services.telegram_service import TelegramService


class IntegrationCheckError(RuntimeError):
    pass


class CheckSkipped(RuntimeError):
    pass


@dataclass(frozen=True)
class IntegrationCheck:
    name: str
    run: Callable[[], None]
    required: bool = True


@dataclass(frozen=True)
class IntegrationResult:
    name: str
    status: str
    required: bool
    detail: str = ""


def _required_value(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise IntegrationCheckError(f"Missing required configuration: {name}")
    return value


def check_mongodb(
    environment: Mapping[str, str],
    client_factory: Callable | None = None,
) -> None:
    uri = _required_value(environment, "MONGODB_TEST_URI")
    database_name = environment.get("MONGODB_TEST_DATABASE", "newsbot_integration_tests").strip()
    if not database_name:
        raise IntegrationCheckError("MONGODB_TEST_DATABASE must not be empty")

    client = None
    collection = None
    record_id = f"integration-{uuid.uuid4()}"
    failure = None
    try:
        factory = client_factory or MongoClient
        client = factory(uri, serverSelectionTimeoutMS=10000, connectTimeoutMS=10000)
        client.admin.command("ping")
        collection = client[database_name]["integration_checks"]
        collection.insert_one({"_id": record_id, "purpose": "temporary integration check"})
        record = collection.find_one({"_id": record_id})
        if not record or record.get("purpose") != "temporary integration check":
            raise IntegrationCheckError("MongoDB temporary record could not be read")
        deleted = collection.delete_one({"_id": record_id})
        if deleted.deleted_count != 1:
            raise IntegrationCheckError("MongoDB temporary record could not be deleted")
    except Exception as exc:
        failure = (
            exc
            if isinstance(exc, IntegrationCheckError)
            else IntegrationCheckError(f"MongoDB check failed ({type(exc).__name__})")
        )
    finally:
        if collection is not None:
            try:
                collection.delete_one({"_id": record_id})
            except Exception as exc:
                if failure is None:
                    failure = IntegrationCheckError(
                        f"MongoDB temporary record cleanup failed ({type(exc).__name__})"
                    )
        if client is not None:
            try:
                client.close()
            except Exception as exc:
                if failure is None:
                    failure = IntegrationCheckError(
                        f"MongoDB client cleanup failed ({type(exc).__name__})"
                    )
    if failure is not None:
        raise failure


def _gemini_service(environment: Mapping[str, str]) -> GeminiService:
    api_key = _required_value(environment, "GEMINI_API_KEY")
    model = _required_value(environment, "GEMINI_MODEL")
    try:
        max_attempts = int(environment.get("GEMINI_MAX_ATTEMPTS", "3"))
        base_delay = float(environment.get("GEMINI_RETRY_BASE_DELAY_SECONDS", "1"))
        max_delay = float(environment.get("GEMINI_RETRY_MAX_DELAY_SECONDS", "8"))
    except ValueError:
        raise IntegrationCheckError("Gemini retry configuration must contain valid numbers") from None
    try:
        return GeminiService(
            api_key,
            model,
            max_attempts,
            base_delay,
            max_delay,
        )
    except ValueError as exc:
        raise IntegrationCheckError(str(exc)) from None


def check_gemini_model(environment: Mapping[str, str]) -> None:
    try:
        _gemini_service(environment).validate_model()
    except RuntimeError as exc:
        raise IntegrationCheckError(str(exc)) from None


def check_gemini_generation(environment: Mapping[str, str], language: str) -> None:
    if language not in {"English", "Sinhala"}:
        raise ValueError("language must be English or Sinhala")
    source_text = (
        "A community library introduced a digital lending service this week. "
        "Members can borrow books online and collect them at the library."
        if language == "English"
        else "ප්‍රජා පුස්තකාලයක් මෙම සතියේ ඩිජිටල් පොත් ණය සේවාවක් හඳුන්වා දුන්නේය. "
        "සාමාජිකයන්ට අන්තර්ජාලයෙන් පොත් ලබාගෙන පුස්තකාලයෙන් ඒවා ලබාගත හැකිය."
    )
    try:
        result = _gemini_service(environment).analyze(
            {
                "title": "Digital lending service",
                "category": "Technology",
                "content": source_text,
                "content_status": "full",
            },
            "SINGLE_SOURCE",
            "LOW",
        )
    except RuntimeError as exc:
        raise IntegrationCheckError(str(exc)) from None

    summary = result["english_summary" if language == "English" else "sinhala_summary"]
    if not summary.strip():
        raise IntegrationCheckError(f"Gemini returned an empty {language} summary")
    if language == "Sinhala" and not any("\u0d80" <= char <= "\u0dff" for char in summary):
        raise IntegrationCheckError("Gemini Sinhala summary contains no Sinhala Unicode characters")


def check_telegram_authentication(environment: Mapping[str, str]) -> None:
    token = _required_value(environment, "TELEGRAM_BOT_TOKEN")
    try:
        bot = TelegramService(token, "unused-integration-chat").get_me()
    except RuntimeError as exc:
        raise IntegrationCheckError(str(exc)) from None
    if not bot.get("id") or not bot.get("is_bot"):
        raise IntegrationCheckError("Telegram getMe did not return a bot identity")


def check_telegram_delivery(environment: Mapping[str, str]) -> None:
    mode = environment.get("TELEGRAM_TEST_DELIVERY", "skip").strip().lower()
    if mode == "skip":
        raise CheckSkipped("disabled; choose 'send' to deliver one test message")
    if mode != "send":
        raise IntegrationCheckError("TELEGRAM_TEST_DELIVERY must be 'skip' or 'send'")

    token = _required_value(environment, "TELEGRAM_BOT_TOKEN")
    chat_id = _required_value(environment, "TELEGRAM_TEST_CHAT_ID")
    try:
        TelegramService(token, chat_id).send_text(
            "Newsbot integration test: Telegram message delivery is working.",
            max_attempts=1,
        )
    except RuntimeError as exc:
        raise IntegrationCheckError(str(exc)) from None


def build_checks(environment: Mapping[str, str]) -> list[IntegrationCheck]:
    delivery_mode = environment.get("TELEGRAM_TEST_DELIVERY", "skip").strip().lower()
    return [
        IntegrationCheck("MongoDB", lambda: check_mongodb(environment)),
        IntegrationCheck("Gemini Model Validation", lambda: check_gemini_model(environment)),
        IntegrationCheck("Gemini English", lambda: check_gemini_generation(environment, "English")),
        IntegrationCheck("Gemini Sinhala", lambda: check_gemini_generation(environment, "Sinhala")),
        IntegrationCheck(
            "Telegram Authentication",
            lambda: check_telegram_authentication(environment),
        ),
        IntegrationCheck(
            "Telegram Delivery",
            lambda: check_telegram_delivery(environment),
            required=delivery_mode != "skip",
        ),
    ]


def run_checks(
    checks: list[IntegrationCheck],
    output: Callable[[str], None] = print,
    summary_path: str | None = None,
) -> bool:
    results = []
    for check in checks:
        try:
            check.run()
        except CheckSkipped as exc:
            results.append(IntegrationResult(check.name, "SKIPPED", check.required, str(exc)))
        except IntegrationCheckError as exc:
            results.append(IntegrationResult(check.name, "FAIL", check.required, str(exc)))
        except Exception as exc:
            results.append(
                IntegrationResult(check.name, "FAIL", check.required, type(exc).__name__)
            )
        else:
            results.append(IntegrationResult(check.name, "PASS", check.required))

    failures = [result for result in results if result.required and result.status == "FAIL"]
    optional_skips = [
        result for result in results if not result.required and result.status == "SKIPPED"
    ]
    lines = ["INTEGRATION TEST SUMMARY"]
    for result in results:
        line = f"{result.name}: {result.status}"
        if result.detail:
            line += f" ({result.detail})"
        lines.append(line)
    if failures:
        lines.append("FINAL RESULT: INTEGRATION TESTS FAILED")
    elif optional_skips:
        lines.append("FINAL RESULT: REQUIRED INTEGRATION TESTS PASSED (OPTIONAL TESTS SKIPPED)")
    else:
        lines.append("FINAL RESULT: ALL INTEGRATION TESTS PASSED")

    for line in lines:
        output(line)
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write("\n".join(f"- {line}" for line in lines) + "\n")
    return not failures


def main() -> int:
    return 0 if run_checks(
        build_checks(os.environ),
        summary_path=os.environ.get("GITHUB_STEP_SUMMARY"),
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
