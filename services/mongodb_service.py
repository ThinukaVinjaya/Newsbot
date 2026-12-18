from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError

from services.deduplication_service import content_hash
from utils.date_utils import utc_now
from utils.url_utils import article_id, normalize_url


class MongoDBService:

    def __init__(self, uri: str, database: str, client=None):
        if not uri and client is None:
            raise ValueError("MongoDB URI is required")

        self.client = client or MongoClient(
            uri,
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=8000,
            tz_aware=True,
        )

        self.db = self.client[database]

        self.articles = self.db["articles"]
        self.notifications = self.db["notifications"]
        self.digests = self.db["digests"]
        self.sources = self.db["sources"]
        self.bot_state = self.db["bot_state"]
        self.telegram_updates = self.db["telegram_webhook_updates"]

    def initialize(self) -> None:

        index_information = getattr(
            self.articles,
            "index_information",
            None,
        )

        if index_information:
            for name, details in list(index_information().items()):
                keys = details.get("key", [])

                if (
                    details.get("unique")
                    and keys == [("content_hash", ASCENDING)]
                ):
                    self.articles.drop_index(name)

        self.articles.create_index(
            [("normalized_url", ASCENDING)],
            unique=True,
        )

        self.articles.create_index(
            [("discovery_url", ASCENDING)],
            unique=True,
            sparse=True,
        )

        self.articles.create_index(
            [("content_hash", ASCENDING)]
        )

        self.articles.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=30 * 86400,
        )

        self.articles.create_index(
            [("published_at", DESCENDING)]
        )

        self.notifications.create_index(
            [
                ("article_id", ASCENDING),
                ("notification_type", ASCENDING),
            ],
            unique=True,
        )

        self.notifications.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=30 * 86400,
        )

        self.digests.create_index(
            [
                ("digest_type", ASCENDING),
                ("period_key", ASCENDING),
            ],
            unique=True,
        )

        self.digests.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=90 * 86400,
            partialFilterExpression={
                "digest_type": "weekly",
            },
            name="weekly_digest_ttl",
        )

        self.digests.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=30 * 86400,
            partialFilterExpression={
                "digest_type": "daily",
            },
            name="daily_digest_ttl",
        )

        self.sources.create_index(
            [("source_id", ASCENDING)],
            unique=True,
        )
        self.sources.create_index(
            [("verification_status", ASCENDING), ("enabled", ASCENDING)]
        )
        self.sources.create_index(
            [("record_kind", ASCENDING), ("source_name", ASCENDING)]
        )
        self.sources.create_index([("supported_categories", ASCENDING)])
        self.sources.create_index([("country", ASCENDING), ("region", ASCENDING)])
        self.sources.create_index([("language", ASCENDING)])

        self.telegram_updates.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=7 * 86400,
        )

    # --------------------------------------------------
    # ARTICLE STORAGE
    # --------------------------------------------------

    def save_article(self, article: dict) -> tuple[dict, bool]:

        normalized = normalize_url(article["url"])
        article_id_value = article_id(normalized)

        document = {
            **article,
            "article_id": article_id_value,
            "normalized_url": normalized,
            "discovery_url": normalize_url(
                article.get("discovery_url", article["url"])
            ),
            "original_url": article["url"],
            "content_hash": content_hash(article),
            "discovered_at": article.get(
                "discovered_at",
                utc_now(),
            ),
            "created_at": utc_now(),
        }

        document.setdefault(
            "notification_status",
            (
                "pending"
                if article.get("importance") in {"HIGH", "CRITICAL"}
                else "digest_eligible"
            ),
        )

        try:
            self.articles.insert_one(document)
            return document, True

        except DuplicateKeyError:

            existing = self.articles.find_one(
                {
                    "$or": [
                        {"normalized_url": normalized},
                        {
                            "discovery_url":
                                document["discovery_url"]
                        },
                    ]
                }
            )

            return existing or document, False

    def get_recent_articles(
        self,
        limit: int = 10,
        since: datetime | None = None,
    ) -> list[dict]:

        query = (
            {"created_at": {"$gte": since}}
            if since
            else {}
        )

        return list(
            self.articles.find(query)
            .sort("created_at", DESCENDING)
            .limit(limit)
        )

    def get_articles_for_period(
        self,
        period_start: datetime,
        period_end: datetime,
        limit: int = 100,
    ) -> list[dict]:

        if period_start >= period_end:
            raise ValueError(
                "period_start must be earlier than period_end"
            )

        query = {
            "published_at": {
                "$gte": period_start,
                "$lt": period_end,
            }
        }

        return list(
            self.articles.find(query)
            .sort("published_at", DESCENDING)
            .limit(limit)
        )

    # --------------------------------------------------
    # IMMEDIATE NOTIFICATIONS
    # --------------------------------------------------

    def get_pending_notifications(
        self,
        limit: int = 40,
    ) -> list[dict]:

        query = self._pending_notification_query()

        articles = list(
            self.articles.find(query)
            .sort("created_at", ASCENDING)
            .limit(limit)
        )

        return articles

    @staticmethod
    def _pending_notification_query() -> dict:
        return {
            "notification_status": {
                "$in": ["pending", "failed"],
            },
            "$or": [
                {
                    "importance": {
                        "$in": ["HIGH", "CRITICAL"],
                    }
                },
                {
                    "importance": "MEDIUM",
                    "importance_score": {
                        "$gte": 5,
                    },
                },
            ],
        }

    def get_pending_notification_count(self) -> int:
        return self.articles.count_documents(
            self._pending_notification_query()
        )


    def find_similar_articles(
        self,
        article: dict,
        limit: int = 100,
    ) -> list[dict]:

        query = {
            "category": article.get("category"),
        }

        return list(
            self.articles.find(
                query,
                {
                    "title": 1,
                    "category": 1,
                    "normalized_url": 1,
                    "content_hash": 1,
                },
            )
            .sort("created_at", DESCENDING)
            .limit(limit)
        )

    def known_article_urls(
        self,
        normalized_urls: list[str],
    ) -> set[str]:

        if not normalized_urls:
            return set()

        return {
            url
            for document in self.articles.find(
                {
                    "$or": [
                        {
                            "normalized_url": {
                                "$in": normalized_urls,
                            }
                        },
                        {
                            "discovery_url": {
                                "$in": normalized_urls,
                            }
                        },
                    ]
                },
                {
                    "normalized_url": 1,
                    "discovery_url": 1,
                },
            )
            for url in (
                document.get("normalized_url"),
                document.get("discovery_url"),
            )
            if url
        }

    def reserve_notification(
        self,
        article_id_value: str,
        notification_type: str = "immediate",
    ) -> bool:

        now = utc_now()

        try:
            self.notifications.update_one(
                {
                    "article_id": article_id_value,
                    "notification_type": notification_type,
                },
                {
                    "$setOnInsert": {
                        "article_id": article_id_value,
                        "notification_type": notification_type,
                        "delivery_status": "pending",
                        "created_at": now,
                    }
                },
                upsert=True,
            )

        except DuplicateKeyError:
            pass

        claimed = self.notifications.find_one_and_update(
            {
                "article_id": article_id_value,
                "notification_type": notification_type,
                "$or": [
                    {
                        "delivery_status": {
                            "$in": ["pending", "failed"],
                        }
                    },
                    {
                        "delivery_status": "sending",
                        "lease_until": {
                            "$lt": now,
                        },
                    },
                ],
            },
            {
                "$set": {
                    "delivery_status": "sending",
                    "lease_until": now + timedelta(minutes=10),
                }
            },
            return_document=ReturnDocument.AFTER,
        )

        return claimed is not None

    def update_notification(
        self,
        article_id_value: str,
        notification_type: str,
        status: str,
        message_ids=None,
    ) -> None:

        update = {
            "$set": {
                "delivery_status": status,
                "sent_at": (
                    utc_now()
                    if status == "sent"
                    else None
                ),
                "telegram_message_ids": message_ids or [],
                "telegram_message_id": (
                    message_ids[0]
                    if message_ids
                    else None
                ),
                "updated_at": utc_now(),
            },
            "$unset": {
                "lease_until": "",
            },
        }

        self.notifications.update_one(
            {
                "article_id": article_id_value,
                "notification_type": notification_type,
            },
            update,
        )

        self.articles.update_one(
            {
                "article_id": article_id_value,
            },
            {
                "$set": {
                    "notification_status": status,
                }
            },
        )

    # --------------------------------------------------
    # BOT STATE
    # --------------------------------------------------

    def set_state(self, key: str, value) -> None:

        self.bot_state.update_one(
            {"_id": key},
            {
                "$set": {
                    "value": value,
                    "updated_at": utc_now(),
                }
            },
            upsert=True,
        )

    def get_state(self, key: str, default=None):

        doc = self.bot_state.find_one(
            {"_id": key}
        )

        return (
            doc.get("value", default)
            if doc
            else default
        )

    def reserve_telegram_update(self, update_id: int) -> bool:
        try:
            self.telegram_updates.insert_one(
                {
                    "_id": str(update_id),
                    "created_at": utc_now(),
                }
            )
        except DuplicateKeyError:
            return False
        return True

    def remove_telegram_update(self, update_id: int) -> None:
        self.telegram_updates.delete_one({"_id": str(update_id)})

    def acquire_execution_lock(
        self,
        key: str,
        lease_seconds: int = 1200,
    ) -> str | None:
        if not key:
            raise ValueError("Execution lock key is required")
        if lease_seconds < 1:
            raise ValueError("Execution lock lease must be positive")

        now = utc_now()
        token = uuid4().hex

        try:
            lock = self.bot_state.find_one_and_update(
                {
                    "_id": f"execution_lock:{key}",
                    "$or": [
                        {"lease_until": {"$lte": now}},
                        {"lease_until": {"$exists": False}},
                    ],
                },
                {
                    "$set": {
                        "lease_token": token,
                        "lease_until": now + timedelta(seconds=lease_seconds),
                        "updated_at": now,
                    }
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            return None

        return (
            token
            if lock and lock.get("lease_token") == token
            else None
        )

    def release_execution_lock(self, key: str, token: str) -> None:
        if not key or not token:
            raise ValueError("Execution lock key and token are required")

        self.bot_state.delete_one(
            {
                "_id": f"execution_lock:{key}",
                "lease_token": token,
            }
        )

    # --------------------------------------------------
    # DIGESTS
    # --------------------------------------------------

    def reserve_digest(
        self,
        digest_type: str,
        period_key: datetime,
    ) -> bool:

        now = utc_now()

        try:
            self.digests.update_one(
                {
                    "digest_type": digest_type,
                    "period_key": period_key,
                },
                {
                    "$setOnInsert": {
                        "digest_type": digest_type,
                        "period_key": period_key,
                        "delivery_status": "pending",
                        "created_at": now,
                    }
                },
                upsert=True,
            )

        except DuplicateKeyError:
            pass

        claimed = self.digests.find_one_and_update(
            {
                "digest_type": digest_type,
                "period_key": period_key,
                "$or": [
                    {
                        "delivery_status": {
                            "$in": ["pending", "failed"],
                        }
                    },
                    {
                        "delivery_status": "sending",
                        "lease_until": {
                            "$lt": now,
                        },
                    },
                ],
            },
            {
                "$set": {
                    "delivery_status": "sending",
                    "lease_until": now + timedelta(minutes=10),
                }
            },
            return_document=ReturnDocument.AFTER,
        )

        return claimed is not None

    def update_digest(
        self,
        digest_type: str,
        period_key: datetime,
        period_start: datetime,
        period_end: datetime,
        article_ids: list[str],
        status: str,
        text: str = "",
        messages: list[str] | None = None,
    ) -> None:

        digest_update = {
            "period_start": period_start,
            "period_end": period_end,
            "article_ids": article_ids,
            "delivery_status": status,
            "text": text,
            "generated_at": utc_now(),
        }
        if messages is not None:
            digest_update["messages"] = messages

        self.digests.update_one(
            {
                "digest_type": digest_type,
                "period_key": period_key,
            },
            {
                "$set": digest_update,
                "$unset": {
                    "lease_until": "",
                },
            },
        )

    def latest_digest(
        self,
        digest_type: str,
    ) -> dict | None:

        return self.digests.find_one(
            {"digest_type": digest_type},
            sort=[("period_end", DESCENDING)],
        )

    def latest_successful_digest(
        self,
        digest_type: str,
    ) -> dict | None:
        return self.digests.find_one(
            {
                "digest_type": digest_type,
                "delivery_status": "sent",
            },
            sort=[("period_end", DESCENDING)],
        )

    def mark_digest_articles(
        self,
        article_ids: list[str],
    ) -> None:

        if article_ids:
            self.articles.update_many(
                {
                    "article_id": {
                        "$in": article_ids,
                    },
                    "notification_status": "digest_eligible",
                },
                {
                    "$set": {
                        "notification_status": "digest_sent",
                    }
                },
            )

    # --------------------------------------------------
    # SOURCE HEALTH
    # --------------------------------------------------

    def record_source_health(
        self,
        record: dict,
    ) -> None:

        source_id = record["source_id"]

        checked_at = utc_now()
        source_fields = {
            "last_check": checked_at,
            "last_checked_at": checked_at,
            "last_error": record["error"],
            "article_count": record["count"],
            "record_kind": record.get("record_kind", "integration"),
            "source_name": record.get("source_name"),
            "description": record.get("description"),
            "organization_name": record.get(
                "organization_name",
                record.get("source_name"),
            ),
            "official_domain": record.get("official_domain"),
            "category": record.get("category"),
            "supported_categories": record.get(
                "supported_categories",
                [record.get("category")] if record.get("category") else [],
            ),
            "country": record.get("country", "Unknown"),
            "region": record.get("region", "Unknown"),
            "language": record.get("language", "Unknown"),
            "feed_type": record.get("feed_type"),
            "feed_url": record.get("feed_url"),
            "api_endpoint": record.get("api_endpoint"),
            "authentication_required": record.get(
                "authentication_required",
                False,
            ),
            "verification_status": record.get(
                "verification_status",
                "PENDING_VERIFICATION",
            ),
            "verification_method": record.get("verification_method"),
            "source_url": record.get("source_url"),
            "source_type": record.get("source_type"),
            "source_tier": record.get("source_tier"),
            "enabled": record.get("enabled", True),
            "expected_interval_hours": record.get(
                "expected_interval_hours",
                24,
            ),
            "etag": record.get("etag"),
            "last_modified": record.get("last_modified"),
            "http_status": record.get("status_code"),
            "updated_at": checked_at,
        }
        if record.get("last_published_article_at") is not None:
            source_fields["last_published_article_at"] = record[
                "last_published_article_at"
            ]

        update = {
            "$set": {
                **source_fields,
            },
            "$setOnInsert": {
                "created_at": utc_now(),
            },
        }

        if record["ok"]:
            update["$set"]["consecutive_failures"] = 0
            update["$set"]["last_successful_fetch"] = checked_at
            update["$set"]["last_successful_fetch_at"] = checked_at
            update["$set"]["last_successful_processing"] = utc_now()
        else:
            update["$inc"] = {
                "consecutive_failures": 1,
            }

        self.sources.update_one(
            {"source_id": source_id},
            update,
            upsert=True,
        )

    def get_source_cache(
        self,
        source_id: str,
    ) -> dict:

        return self.sources.find_one(
            {"source_id": source_id},
            {
                "etag": 1,
                "last_modified": 1,
                "last_checked_at": 1,
                "last_successful_fetch_at": 1,
                "last_check": 1,
                "last_successful_fetch": 1,
                "consecutive_failures": 1,
                "next_retry_at": 1,
            },
        ) or {}

    def register_source(self, source: dict) -> None:
        source_id = source["source_id"]
        now = utc_now()
        fields = {
            key: source.get(key)
            for key in (
                "organization_name",
                "description",
                "official_domain",
                "source_url",
                "source_type",
                "supported_categories",
                "category",
                "country",
                "region",
                "language",
                "feed_type",
                "feed_url",
                "api_endpoint",
                "authentication_required",
                "source_tier",
                "verification_status",
                "verification_method",
                "enabled",
                "expected_interval_hours",
            )
        }
        fields.update(
            {
                "source_id": source_id,
                "record_kind": "news_source",
                "registry_status": "configured",
                "source_name": source.get("name") or source["organization_name"],
                "updated_at": now,
            }
        )
        self.sources.update_one(
            {"source_id": source_id},
            {
                "$set": fields,
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    def sync_source_registry(self, sources: list[dict]) -> None:
        for source in sources:
            self.register_source(source)
        source_ids = [source["source_id"] for source in sources]
        self.sources.update_many(
            {
                "record_kind": "news_source",
                "source_id": {"$nin": source_ids},
            },
            {
                "$set": {
                    "enabled": False,
                    "registry_status": "retired",
                    "updated_at": utc_now(),
                }
            },
        )

    def set_source_enabled(
        self,
        source_id: str,
        source_name: str,
        enabled: bool,
    ) -> None:

        self.sources.update_one(
            {"source_id": source_id},
            {
                "$set": {
                    "source_name": source_name,
                    "enabled": enabled,
                    "configuration_updated_at": utc_now(),
                },
                "$setOnInsert": {
                    "created_at": utc_now(),
                },
            },
            upsert=True,
        )

    def get_source_health(self) -> list[dict]:

        return list(
            self.sources.find(
                {},
                {
                    "source_id": 1,
                    "source_name": 1,
                    "organization_name": 1,
                    "description": 1,
                    "official_domain": 1,
                    "source_url": 1,
                    "source_type": 1,
                    "supported_categories": 1,
                    "category": 1,
                    "country": 1,
                    "region": 1,
                    "language": 1,
                    "feed_type": 1,
                    "feed_url": 1,
                    "api_endpoint": 1,
                    "authentication_required": 1,
                    "source_tier": 1,
                    "verification_status": 1,
                    "verification_method": 1,
                    "registry_status": 1,
                    "last_check": 1,
                    "last_checked_at": 1,
                    "last_successful_fetch": 1,
                    "last_successful_fetch_at": 1,
                    "last_published_article_at": 1,
                    "last_successful_processing": 1,
                    "last_error": 1,
                    "http_status": 1,
                    "article_count": 1,
                    "consecutive_failures": 1,
                    "expected_interval_hours": 1,
                    "updated_at": 1,
                    "enabled": 1,
                },
            ).sort("source_name", ASCENDING).limit(1000)
        )

    def get_registered_sources(self) -> list[dict]:
        cursor = self.sources.find(
            {"record_kind": "news_source"},
            {
                "source_id": 1,
                "source_name": 1,
                "organization_name": 1,
                "description": 1,
                "official_domain": 1,
                "source_url": 1,
                "source_type": 1,
                "supported_categories": 1,
                "category": 1,
                "country": 1,
                "region": 1,
                "language": 1,
                "feed_type": 1,
                "feed_url": 1,
                "api_endpoint": 1,
                "authentication_required": 1,
                "source_tier": 1,
                "verification_status": 1,
                "verification_method": 1,
                "registry_status": 1,
                "last_check": 1,
                "last_checked_at": 1,
                "last_successful_fetch": 1,
                "last_successful_fetch_at": 1,
                "last_published_article_at": 1,
                "last_error": 1,
                "http_status": 1,
                "article_count": 1,
                "consecutive_failures": 1,
                "expected_interval_hours": 1,
                "enabled": 1,
            },
        )
        cursor = cursor.sort("source_name", ASCENDING)
        if hasattr(cursor, "batch_size"):
            cursor = cursor.batch_size(250)
        return list(cursor)

    # --------------------------------------------------
    # CONNECTION
    # --------------------------------------------------

    def close(self) -> None:
        self.client.close()