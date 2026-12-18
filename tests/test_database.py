from datetime import datetime, timedelta, timezone

from pymongo.errors import DuplicateKeyError

from services.mongodb_service import MongoDBService


class Collection:
    def __init__(self):
        self.indexes = []
        self.existing = {}

    def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))

    def index_information(self):
        return self.existing

    def drop_index(self, name):
        del self.existing[name]


class Database:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        self.collections.setdefault(name, Collection())
        return self.collections[name]


class Client:
    def __init__(self):
        self.database = Database()

    def __getitem__(self, name):
        return self.database


def test_initialize_installs_ttl_indexes_for_ephemeral_records():
    client = Client()
    service = MongoDBService("", "test", client=client)
    service.initialize()
    article_indexes = client.database.collections["articles"].indexes
    notification_indexes = client.database.collections["notifications"].indexes
    digest_indexes = client.database.collections["digests"].indexes
    assert any(index[1].get("expireAfterSeconds") == 30 * 86400 for index in article_indexes)
    assert any(index[1].get("expireAfterSeconds") == 30 * 86400 for index in notification_indexes)
    weekly_ttl = next(index for index in digest_indexes if index[1].get("expireAfterSeconds") == 90 * 86400)
    daily_ttl = next(index for index in digest_indexes if index[1].get("expireAfterSeconds") == 30 * 86400)
    assert weekly_ttl[1]["partialFilterExpression"] == {"digest_type": "weekly"}
    assert daily_ttl[1]["partialFilterExpression"] == {"digest_type": "daily"}
    assert any(index[1].get("unique") and index[0][0] == [("normalized_url", 1)] for index in article_indexes)
    assert any(index[1].get("unique") and index[0][0] == [("discovery_url", 1)] for index in article_indexes)
    assert any(
        index[1].get("unique")
        and index[0][0] == [("article_id", 1), ("notification_type", 1)]
        for index in notification_indexes
    )
    assert any(
        index[1].get("unique")
        and index[0][0] == [("digest_type", 1), ("period_key", 1)]
        for index in digest_indexes
    )
    assert any(index[0][0] == [("content_hash", 1)] and not index[1].get("unique") for index in article_indexes)


def test_known_url_lookup_includes_publisher_and_discovery_urls():
    class Articles:
        def find(self, query, projection):
            return [{
                "normalized_url": "https://publisher.example/story",
                "discovery_url": "https://news.google.com/rss/articles/id",
            }]

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    known = service.known_article_urls(["https://news.google.com/rss/articles/id"])
    assert known == {
        "https://publisher.example/story",
        "https://news.google.com/rss/articles/id",
    }


def test_initialize_migrates_unique_content_hash_index_without_deleting_articles():
    client = Client()
    articles = client.database.collections.setdefault("articles", Collection())
    articles.existing["content_hash_1"] = {
        "key": [("content_hash", 1)],
        "unique": True,
    }
    service = MongoDBService("", "test", client=client)
    service.initialize()
    assert "content_hash_1" not in articles.existing
    assert any(
        index[0][0] == [("content_hash", 1)] and not index[1].get("unique")
        for index in articles.indexes
    )


def test_digest_article_query_uses_inclusive_start_and_exclusive_end():
    class Cursor:
        def sort(self, *args):
            return self

        def limit(self, *args):
            return self

        def __iter__(self):
            return iter([])

    class Articles:
        query = None

        def find(self, query):
            self.query = query
            return Cursor()

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    start = datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
    service.get_articles_for_period(start, end)
    assert service.articles.query == {"published_at": {"$gte": start, "$lt": end}}


def test_digest_update_persists_formatted_message_chunks():
    class Digests:
        update = None

        def update_one(self, query, update):
            self.update = (query, update)

    service = MongoDBService("", "test", client=Client())
    service.digests = Digests()
    start = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    messages = ["<b>Daily briefing</b>", "<i>Continued</i>"]

    service.update_digest(
        "daily",
        end,
        start,
        end,
        ["article-1"],
        "sent",
        text="Readable copy",
        messages=messages,
    )

    assert service.digests.update[1]["$set"]["messages"] == messages


def test_pending_notification_count_uses_same_eligibility_filter():
    class Articles:
        query = None

        def count_documents(self, query):
            self.query = query
            return 7

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()

    assert service.get_pending_notification_count() == 7
    assert service.articles.query["notification_status"] == {
        "$in": ["pending", "failed"]
    }


def test_source_registration_upserts_metadata_without_touching_health_fields():
    class Sources:
        update = None

        def update_one(self, query, update, upsert):
            self.update = (query, update, upsert)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    source = {
        "source_id": "nasa",
        "name": "NASA",
        "organization_name": "NASA",
        "official_domain": "nasa.gov",
        "source_url": "https://www.nasa.gov/news/feed/",
        "source_type": "rss",
        "supported_categories": ["Astronomy and Space"],
        "category": "Astronomy and Space",
        "country": "United States",
        "region": "North America",
        "language": "en",
        "feed_type": "rss",
        "feed_url": "https://www.nasa.gov/news/feed/",
        "authentication_required": False,
        "source_tier": 1,
        "verification_status": "VERIFIED",
        "verification_method": "operator_config",
        "enabled": True,
    }

    service.register_source(source)

    query, update, upsert = service.sources.update
    assert query == {"source_id": "nasa"}
    assert upsert is True
    assert update["$set"]["record_kind"] == "news_source"
    assert update["$set"]["verification_method"] == "operator_config"
    assert update["$setOnInsert"]["created_at"]
    assert "last_successful_fetch" not in update["$set"]


def test_source_registry_sync_retires_entries_removed_from_configuration():
    class Sources:
        def __init__(self):
            self.updates = []
            self.retirement = None

        def update_one(self, query, update, upsert):
            self.updates.append((query, update, upsert))

        def update_many(self, query, update):
            self.retirement = (query, update)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    service.sync_source_registry([
        {
            "source_id": "nasa",
            "name": "NASA",
            "organization_name": "NASA",
        }
    ])

    assert service.sources.updates[0][0] == {"source_id": "nasa"}
    query, update = service.sources.retirement
    assert query == {
        "record_kind": "news_source",
        "source_id": {"$nin": ["nasa"]},
    }
    assert update["$set"]["enabled"] is False
    assert update["$set"]["registry_status"] == "retired"


def test_source_health_updates_track_fetch_timestamps_and_keep_last_article_date():
    class Sources:
        update = None

        def update_one(self, query, update, upsert):
            self.update = (query, update, upsert)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    article_date = datetime(2026, 12, 17, tzinfo=timezone.utc)
    service.record_source_health({
        "source_id": "nasa",
        "source_name": "NASA",
        "record_kind": "news_source",
        "ok": True,
        "count": 2,
        "error": None,
        "last_published_article_at": article_date,
    })

    query, update, upsert = service.sources.update
    fields = update["$set"]
    assert query == {"source_id": "nasa"}
    assert upsert is True
    assert fields["last_checked_at"] == fields["last_check"]
    assert fields["last_successful_fetch_at"] == fields["last_successful_fetch"]
    assert fields["last_published_article_at"] == article_date
    assert fields["consecutive_failures"] == 0


def test_notification_reservation_is_an_atomic_lease_claim():
    class Notifications:
        query = None
        update = None

        def update_one(self, query, update, upsert):
            self.update = update

        def find_one_and_update(self, query, update, return_document):
            self.query = query
            self.claim_update = update
            return {"delivery_status": "sending"}

    service = MongoDBService("", "test", client=Client())
    service.notifications = Notifications()
    assert service.reserve_notification("article-1")
    filters = service.notifications.query["$or"]
    assert filters[0] == {"delivery_status": {"$in": ["pending", "failed"]}}
    lease_until = service.notifications.claim_update["$set"]["lease_until"]
    assert filters[1]["delivery_status"] == "sending"
    assert filters[1]["lease_until"]["$lt"] + timedelta(minutes=10) == lease_until


def test_execution_lock_is_atomic_and_released_only_by_its_owner():
    class Locks:
        query = None
        update = None
        deleted = None

        def find_one_and_update(
            self,
            query,
            update,
            upsert,
            return_document,
        ):
            self.query = query
            self.update = update
            assert upsert is True
            return {"lease_token": update["$set"]["lease_token"]}

        def delete_one(self, query):
            self.deleted = query

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()

    token = service.acquire_execution_lock("monitor")

    assert token
    assert service.bot_state.query["_id"] == "execution_lock:monitor"
    assert service.bot_state.query["$or"] == [
        {"lease_until": {"$lte": service.bot_state.update["$set"]["updated_at"]}},
        {"lease_until": {"$exists": False}},
    ]
    assert service.bot_state.update["$set"]["lease_until"] > datetime.now(timezone.utc)

    service.release_execution_lock("monitor", token)
    assert service.bot_state.deleted == {
        "_id": "execution_lock:monitor",
        "lease_token": token,
    }


def test_execution_lock_reports_an_existing_active_lock():
    class Locks:
        def find_one_and_update(self, *args, **kwargs):
            raise DuplicateKeyError("an unexpired lock already exists")

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()

    assert service.acquire_execution_lock("monitor") is None

