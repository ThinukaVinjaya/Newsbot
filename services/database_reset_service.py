from __future__ import annotations

import gzip
import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from bson import json_util


class DatabaseResetService:
    KNOWN_COLLECTIONS = {
        "articles",
        "article_queue",
        "dedup_fingerprints",
        "notifications",
        "security_alerts",
        "digests",
        "sources",
        "bot_state",
        "telegram_updates",
    }

    def __init__(self, database_service, settings):
        self.database_service = database_service
        self.settings = settings
        self.db = database_service.db

    def _collections(self) -> list[str]:
        names = getattr(self.db, "list_collection_names", None)
        if names:
            return sorted(str(name) for name in names())
        return sorted(
            name
            for name in (
                "articles",
                "article_queue",
                "dedup_fingerprints",
                "notifications",
                "security_alerts",
                "digests",
                "sources",
                "bot_state",
                "telegram_updates",
            )
            if name in getattr(self.db, "_collections", {})
        )

    def _count(self, name: str, query: dict | None = None) -> int:
        collection = self.db[name]
        count_documents = getattr(collection, "count_documents", None)
        if count_documents:
            return int(count_documents(query or {}))
        documents = getattr(collection, "documents", None)
        if isinstance(documents, (dict, list)):
            if isinstance(documents, dict):
                return len(documents)
            return len(documents)
        return 0

    def dry_run(self) -> dict:
        collections = self._collections()
        unknown = sorted(set(collections) - self.KNOWN_COLLECTIONS)

        sent_query = {
            "$or": [
                {"delivery_status": "sent"},
                {"delivery_status": "SENT"},
            ]
        }
        sent_count = self._count("notifications", sent_query)
        daily_count = self._count("digests", {"digest_type": "daily"})
        weekly_count = self._count("digests", {"digest_type": "weekly"})

        deletion_counts = {
            "articles": self._count("articles"),
            "article_queue": self._count("article_queue"),
            "dedup_fingerprints": self._count("dedup_fingerprints"),
            "security_alerts": self._count("security_alerts"),
            "pending_failed_notifications": (
                self._count("notifications")
                - sent_count
            ),
            "bot_state": self._count("bot_state"),
            "telegram_webhook_updates": self._count("telegram_updates"),
        }
        source_health_count = self._count(
            "sources",
            {"record_kind": {"$in": ["integration", "health", "source_health"]}},
        )
        source_old_fields_count = self._count(
            "sources",
            {
                "$and": [
                    {"record_kind": {"$nin": ["news_source", "security_source"]}},
                    {"record_kind": {"$exists": True}},
                ]
            },
        )
        deletion_counts["source_operational_records"] = max(
            source_health_count,
            source_old_fields_count,
        )

        return {
            "status": "ambiguous" if unknown else "success",
            "database_name": self.settings.mongodb_database,
            "collections": collections,
            "unknown_collections": unknown,
            "protected": {
                "sent_telegram_history": sent_count,
                "daily_summaries": daily_count,
                "weekly_summaries": weekly_count,
            },
            "deletion_candidates": deletion_counts,
            "mixed_collections": (
                ["notifications", "sources"]
                if "notifications" in collections and "sources" in collections
                else []
            ),
            "ambiguous_records": unknown,
            "required_indexes": {
                "notifications": ["article_id_1_notification_type_1"],
                "digests": ["digest_type_1_period_key_1"],
                "article_queue": ["normalized_url_1"],
            },
            "post_reset_expected": {
                "sent_telegram_history": sent_count,
                "daily_summaries": daily_count,
                "weekly_summaries": weekly_count,
                "operational_records": 0,
            },
        }

    def create_backup(self) -> dict:
        backup_root = Path(
            os.getenv(
                "NEWSBOT_BACKUP_DIRECTORY",
                str(Path.home() / "Newsbot-backups"),
            )
        )
        backup_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_id = f"{timestamp}-{uuid4().hex}"
        backup_dir = backup_root / backup_id
        backup_dir.mkdir()

        manifest = {
            "database_name": self.settings.mongodb_database,
            "backup_timestamp": timestamp,
            "backup_id": backup_id,
            "collections": {},
        }
        archive_path = backup_dir / "database-backup.json.gz"

        try:
            with gzip.open(archive_path, "wt", encoding="utf-8") as archive:
                for name in self._collections():
                    collection = self.db[name]
                    documents = list(collection.find({}))
                    archive.write(json_util.dumps({
                        "collection": name,
                        "documents": documents,
                    }, separators=(",", ":")))
                    archive.write("\n")
                    manifest["collections"][name] = len(documents)
        except Exception as exc:
            raise RuntimeError(
                f"Backup creation failed ({type(exc).__name__})"
            ) from exc

        sha256 = hashlib.sha256()
        with archive_path.open("rb") as archive:
            for chunk in iter(lambda: archive.read(1024 * 1024), b""):
                sha256.update(chunk)
        manifest["archive_sha256"] = sha256.hexdigest()
        manifest["archive_bytes"] = archive_path.stat().st_size

        try:
            verified_counts: dict[str, int] = {}
            with gzip.open(archive_path, "rt", encoding="utf-8") as archive:
                for line in archive:
                    if not line.strip():
                        continue
                    record = json_util.loads(line)
                    verified_counts[record["collection"]] = len(record["documents"])
            if verified_counts != manifest["collections"]:
                raise RuntimeError("Backup document counts do not match manifest")
        except Exception as exc:
            raise RuntimeError(
                f"Backup verification failed ({type(exc).__name__})"
            ) from exc

        manifest_path = backup_dir / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2),
            encoding="utf-8",
        )
        return {
            "status": "verified",
            "backup_directory": str(backup_dir),
            "manifest": str(manifest_path),
            "archive": str(archive_path),
            "manifest_sha256": hashlib.sha256(
                manifest_path.read_bytes()
            ).hexdigest(),
            "collection_counts": manifest["collections"],
        }

    def execute(self) -> dict:
        sent_before = self._count(
            "notifications",
            {"delivery_status": {"$in": ["sent", "SENT"]}},
        )
        daily_before = self._count("digests", {"digest_type": "daily"})
        weekly_before = self._count("digests", {"digest_type": "weekly"})

        sent_notifications = list(
            self.db["notifications"].find(
                {"delivery_status": {"$in": ["sent", "SENT"]}}
            )
        )
        self.db["notifications"].delete_many(
            {
                "$or": [
                    {"delivery_status": {"$nin": ["sent", "SENT"]}},
                    {"delivery_status": {"$exists": False}},
                ]
            }
        )
        for collection_name in (
            "articles",
            "article_queue",
            "dedup_fingerprints",
            "security_alerts",
            "bot_state",
            "telegram_updates",
        ):
            self.db[collection_name].delete_many({})

        operational_source_query = {
            "$or": [
                {"record_kind": {"$in": ["integration", "health", "source_health"]}},
                {"record_kind": {"$nin": ["news_source", "security_source"]}},
            ]
        }
        self.db["sources"].delete_many(operational_source_query)

        sent_after = self._count(
            "notifications",
            {"delivery_status": {"$in": ["sent", "SENT"]}},
        )
        daily_after = self._count("digests", {"digest_type": "daily"})
        weekly_after = self._count("digests", {"digest_type": "weekly"})

        verification = {
            "sent_telegram_history_unchanged": sent_after == sent_before,
            "daily_summaries_unchanged": daily_after == daily_before,
            "weekly_summaries_unchanged": weekly_after == weekly_before,
            "articles_deleted": self._count("articles") == 0,
            "article_queue_deleted": self._count("article_queue") == 0,
            "fingerprints_deleted": self._count("dedup_fingerprints") == 0,
            "security_alerts_deleted": self._count("security_alerts") == 0,
            "pending_failed_notifications_deleted": (
                self._count(
                    "notifications",
                    {
                        "$or": [
                            {"delivery_status": {"$nin": ["sent", "SENT"]}},
                            {"delivery_status": {"$exists": False}},
                        ]
                    },
                ) == 0
            ),
            "bot_state_deleted": self._count("bot_state") == 0,
            "telegram_updates_deleted": self._count("telegram_updates") == 0,
        }
        verification["success"] = all(verification.values())
        verification["protected_document_snapshot_counts"] = {
            "sent_telegram_history": sent_after,
            "daily_summaries": daily_after,
            "weekly_summaries": weekly_after,
        }
        verification["sent_notification_ids_preserved"] = [
            document.get("article_id")
            for document in sent_notifications
            if document.get("article_id")
        ]
        return verification
