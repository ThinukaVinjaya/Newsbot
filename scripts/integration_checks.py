
from __future__ import annotations

import os
import time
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


def log(message: str) -> None:
    print(message, flush=True)


def _required_value(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise IntegrationCheckError(
            f"Missing required configuration: {name}"
        )
    return value


def check_mongodb(
    environment: Mapping[str, str],
    client_factory: Callable | None = None,
) -> None:
    uri = _required_value(environment, "MONGODB_TEST_URI")
    database_name = environment.get(
        "MONGODB_TEST_DATABASE",
        "newsbot_integration_tests",
    ).strip()

    if not database_name:
        raise IntegrationCheckError(
            "MONGODB_TEST_DATABASE must not be empty"
        )

    client = None
    collection = None
    record_id = f"integration-{uuid.uuid4()}"
    failure = None

    try:
        log("[MongoDB] Connecting...")

        factory = client_factory or MongoClient

        client = factory(
            uri,
            serverSelectionTimeoutMS=10000,
            connectTimeoutMS=10000,
            socketTimeoutMS=10000,
            timeoutMS=15000,
        )

        client.admin.command("ping")
        log("[MongoDB] Ping successful.")

        collection = client[database_name]["integration_checks"]

        collection.insert_one({
            "_id": record_id,
            "purpose": "temporary integration check",
        })
        log("[MongoDB] Temporary record inserted.")
