from types import SimpleNamespace

from services.database_reset_service import DatabaseResetService


class Collection:
    def __init__(self, documents=None):
        self.documents = list(documents or [])

    def find(self, _query=None):
        return list(self.documents)

    def count_documents(self, query=None):
        if not query:
            return len(self.documents)
        if "$or" in query:
            return sum(
                any(
                    document.get(key) in values
                    if isinstance(values, list)
                    else document.get(key) == values
                    for key, values in condition.items()
                )
                for document in self.documents
                for condition in query["$or"]
            )
        for key, condition in query.items():
            if isinstance(condition, dict) and "$in" in condition:
                return sum(
                    document.get(key) in condition["$in"]
                    for document in self.documents
                )
            if isinstance(condition, dict) and "$nin" in condition:
                return sum(
                    document.get(key) not in condition["$nin"]
                    for document in self.documents
                )
            return sum(
                document.get(key) == condition
                for document in self.documents
            )
        return len(self.documents)

    def delete_many(self, _query=None):
        if _query == {} or _query is None:
            count = len(self.documents)
            self.documents = []
        else:
            count = 0
        return SimpleNamespace(deleted_count=count)


class Database:
    def __init__(self):
        self.collections = {
            "articles": Collection([{"article_id": "old"}]),
            "article_queue": Collection([{"article_id": "queued"}]),
            "dedup_fingerprints": Collection([{"url_hash": "old"}]),
            "notifications": Collection([
                {"article_id": "sent", "delivery_status": "sent"},
                {"article_id": "failed", "delivery_status": "failed"},
            ]),
            "security_alerts": Collection([{"alert_id": "incident"}]),
            "digests": Collection([
                {"digest_type": "daily", "text": "daily"},
                {"digest_type": "weekly", "text": "weekly"},
            ]),
            "sources": Collection([
                {"record_kind": "news_source", "source_id": "news"},
                {"record_kind": "integration", "source_id": "health"},
            ]),
            "bot_state": Collection([{"key": "cursor"}]),
            "telegram_updates": Collection([{"update_id": 1}]),
        }

    def __getitem__(self, name):
        return self.collections[name]

    def list_collection_names(self):
        return list(self.collections)


class DatabaseService:
    def __init__(self):
        self.db = Database()


class Settings:
    mongodb_database = "newsbot_test"


def test_reset_dry_run_performs_no_writes():
    service = DatabaseResetService(DatabaseService(), Settings())
    before = {
        name: len(collection.documents)
        for name, collection in service.db.collections.items()
    }

    report = service.dry_run()

    after = {
        name: len(collection.documents)
        for name, collection in service.db.collections.items()
    }
    assert after == before
    assert report["status"] == "success"
    assert report["protected"]["sent_telegram_history"] == 1
    assert report["protected"]["daily_summaries"] == 1
    assert report["protected"]["weekly_summaries"] == 1
