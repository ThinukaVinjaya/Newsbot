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

        query = {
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

        articles = list(
            self.articles.find(query)
            .sort("created_at", ASCENDING)
            .limit(limit)
        )

        return articles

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

        update = {
            "$set": {
                "last_check": utc_now(),
                "last_error": record["error"],
                "article_count": record["count"],
                "source_name": record.get("source_name"),
                "category": record.get("category"),
                "source_url": record.get("source_url"),
                "source_type": record.get("source_type"),
                "source_tier": record.get("source_tier"),
                "enabled": record.get("enabled", True),
                "etag": record.get("etag"),
                "last_modified": record.get("last_modified"),
                "http_status": record.get("status_code"),
            },
            "$setOnInsert": {
                "created_at": utc_now(),
            },
        }

        if record["ok"]:
            update["$set"]["consecutive_failures"] = 0
            update["$set"]["last_successful_fetch"] = utc_now()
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
            },
        ) or {}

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
                    "last_check": 1,
                    "last_successful_fetch": 1,
                    "last_successful_processing": 1,
                    "last_error": 1,
                    "http_status": 1,
                    "article_count": 1,
                    "consecutive_failures": 1,
                    "enabled": 1,
                },
            ).sort("source_name", ASCENDING)
        )

    # --------------------------------------------------
    # CONNECTION
    # --------------------------------------------------

    def close(self) -> None:
        self.client.close()