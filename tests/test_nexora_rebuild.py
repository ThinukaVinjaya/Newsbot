from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

import main
from services.gemini_service import (
    GeminiService,
    validate_general_news_analysis,
)
from services.general_news_classifier import classify_general_news
from services.security_monitor_service import (
    SecurityMonitorService,
    classify_security_event,
    filter_security_alerts,
    severity_label_for,
)
from services.telegram_formatters import format_breaking_news
from utils.date_utils import evaluate_freshness, utc_now


def _valid_general_gemini_payload(**overrides):
    payload = {
        "title": "OpenAI unveils a new reasoning model",
        "category": "AI",
        "subject": "AI reasoning model release",
        "delivery_decision": "SEND_NOW",
        "relevance_reason": "Significant AI model release with documented capabilities.",
        "main_development": "A new reasoning model was released for developers and researchers.",
        "english_summary": "The organization released a reasoning model with improved benchmark performance.",
        "sinhala_summary": "ආයතනය විසින් වැඩිදියුණු කළ කාර්ය සාධනයක් සහිත නව reasoning model එකක් නිකුත් කරන ලදී.",
        "detailed_explanation_en": "The release documents architecture updates and evaluation details.",
        "detailed_explanation_si": "මෙම නිකුතුව මගින් තාක්ෂණික වෙනස්කම් සහ ඇගයීම් විස්තර දක්වා ඇත.",
        "why_it_matters_en": "It expands capabilities available to AI researchers and developers.",
        "why_it_matters_si": "එය AI පර්යේෂකයින්ට සහ සංවර්ධකයින්ට ඇති හැකියාවන් පුළුල් කරයි.",
        "key_details": ["New reasoning benchmarks published"],
        "entities": {
            "people": [],
            "organizations": ["OpenAI"],
            "technologies": ["LLM"],
            "products": [],
            "research": [],
        },
        "technical_terms": [],
        "limitations_en": "",
        "limitations_si": "",
        "credibility_status": "CREDIBLE",
        "verification_status": "PRIMARY_SOURCE",
        "claims": [{"claim": "Model released", "evidence": "Official announcement"}],
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    ("category", "title", "body", "extra"),
    [
        (
            "AI",
            "Research lab releases a new open-weight language model",
            "The AI model release includes technical benchmarks and model evaluation results for developers.",
            {},
        ),
        (
            "AI",
            "AI lab announces a major agentic reasoning model",
            "The large language model introduces improved reasoning and tool-use benchmarks for researchers.",
            {"priority": "P3", "importance": "LOW", "importance_score": 1},
        ),
        (
            "Technology",
            "Cloud platform launches a new semiconductor processor",
            "The new hardware processor improves compute efficiency for enterprise cloud infrastructure.",
            {},
        ),
        (
            "Automation & Robotics",
            "Robotics company deploys humanoid robots in factory automation",
            "The autonomous robotic systems perform warehouse manipulation and manufacturing tasks.",
            {"priority": "LOW", "importance": "LOW"},
        ),
        (
            "Astronomy & Space",
            "Space telescope confirms discovery of a new exoplanet",
            "Astronomers measured the exoplanet orbit and atmospheric signature with space telescope data.",
            {},
        ),
    ],
)
def test_general_news_all_four_categories_send_now_without_priority_gate(
    category,
    title,
    body,
    extra,
):
    article = {
        "title": title,
        "description": body,
        "content": body,
        "category": category,
        "freshness_status": "fresh",
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        **extra,
    }
    result = classify_general_news(article, gemini_decision="SEND_NOW")
    assert result["decision"] == "SEND_NOW"
    assert "priority" not in result
    assert "priority_rank" not in result
    assert "importance" not in result
    assert "importance_score" not in result


def test_general_news_routine_is_digest_and_ad_is_skip():
    routine = {
        "title": "Weekly progress update on AI research",
        "description": "A weekly progress update summarizing ongoing software experiments.",
        "category": "AI",
        "freshness_status": "fresh",
        "verification_status": "PRIMARY_SOURCE",
    }
    assert classify_general_news(routine, gemini_decision="DIGEST")["decision"] == "DIGEST"

    ad = {
        "title": "AI platform discount: buy now with promo code",
        "description": "Limited-time offer for our AI software. Request a demo today.",
        "category": "AI",
        "freshness_status": "fresh",
        "verification_status": "PRIMARY_SOURCE",
    }
    assert classify_general_news(ad, gemini_decision="SEND_NOW")["decision"] == "SKIP"


def test_general_news_telegram_message_has_no_priority_or_severity_badge():
    messages = format_breaking_news({
        "title": "New robotics manipulation breakthrough",
        "category": "Automation & Robotics",
        "publisher": "Robohub",
        "published_at": "2026-12-21T08:00:00Z",
        "english_summary": "Researchers demonstrated reliable robotic object manipulation.",
        "sinhala_summary": "පර්යේෂකයින් විශ්වාසදායක රොබෝ වස්තු හැසිරවීමක් පෙන්වා දී ඇත.",
        "why_it_matters_en": "It improves industrial automation reliability.",
        "why_it_matters_si": "එය කාර්මික ස්වයංක්‍රීයකරණයේ විශ්වාසනීයත්වය වැඩි දියුණු කරයි.",
        "priority": "P0",
        "importance": "CRITICAL",
        "severity": "RED",
        "url": "https://robohub.org/example-article",
    })
    rendered = "\n".join(messages)
    assert "NEXORA AI — GENERAL NEWS" in rendered
    assert "Automation &amp; Robotics" in rendered
    assert "English Summary" in rendered
    assert "සිංහල සාරාංශය" in rendered
    assert "Why It Matters" in rendered
    for forbidden in ("Priority:", "P0", "P1", "P2", "P3", "Importance:", "Severity:"):
        assert forbidden not in rendered


def test_gemini_general_news_analysis_strips_forbidden_priority_fields():
    raw = _valid_general_gemini_payload(
        importance="CRITICAL",
        importance_score=9,
        priority="P0",
        severity="RED",
    )
    validated = validate_general_news_analysis(raw)
    assert validated["delivery_decision"] == "SEND_NOW"
    for forbidden in ("importance", "importance_score", "priority", "priority_rank", "severity"):
        assert forbidden not in validated


def test_gemini_general_news_parses_markdown_fenced_json():
    class Models:
        def generate_content(self, **kwargs):
            text = "```json\n" + json.dumps(_valid_general_gemini_payload()) + "\n```"
            return type("Response", (), {"text": text})()

    class Client:
        models = Models()

    service = GeminiService("", model="gemini-3.5-flash-lite", client=Client())
    result = service.analyze_general_news(
        {
            "title": "OpenAI unveils a new reasoning model",
            "description": "Official release announcement.",
            "content": "Detailed announcement content.",
            "content_status": "metadata_only",
            "category": "AI",
        },
        "INSUFFICIENT_CONTENT",
    )
    assert result["delivery_decision"] == "SEND_NOW"
    assert result["category"] == "AI"


def test_gemini_distinguishes_hard_quota_exhaustion_from_transient_rate_limit(monkeypatch):
    class QuotaError(Exception):
        code = 429
        status = "RESOURCE_EXHAUSTED"
        message = "You exceeded your current quota, please check your plan and billing details."

    calls = 0
    circuit_calls = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            raise QuotaError()

    class Circuit:
        def is_gemini_circuit_open(self):
            return False

        def record_gemini_failure(self, threshold=4, cooldown_seconds=600):
            circuit_calls.append((threshold, cooldown_seconds))

        def reset_gemini_circuit(self):
            pass

    monkeypatch.setattr("services.gemini_service.time.sleep", lambda _s: None)
    service = GeminiService(
        "",
        model="gemini-3.5-flash-lite",
        max_attempts=4,
        client=type("Client", (), {"models": Models()})(),
        circuit_breaker=Circuit(),
    )
    with pytest.raises(RuntimeError, match="quota exhausted \\(non-retryable\\)"):
        service.analyze_general_news({"title": "Test", "content": "Details"}, "SINGLE_SOURCE")

    assert calls == 1
    assert circuit_calls == [(1, 1800)]
    metrics = service.get_metrics()
    assert metrics["quota_exhausted"] == 1
    assert metrics["permanent_failures"] == 1
    assert metrics["retries"] == 0


def test_gemini_caps_extreme_retry_after_header(monkeypatch):
    class OverloadError(Exception):
        code = 503
        status = "UNAVAILABLE"
        message = "temporarily unavailable"
        headers = {"Retry-After": "3600"}

    calls = 0
    sleeps = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OverloadError()
            return type("Response", (), {"text": json.dumps(_valid_general_gemini_payload())})()

    monkeypatch.setattr("services.gemini_service.time.sleep", sleeps.append)
    service = GeminiService(
        "",
        model="gemini-3.5-flash-lite",
        max_attempts=2,
        max_retry_after_seconds=30.0,
        client=type("Client", (), {"models": Models()})(),
    )
    service.analyze_general_news({"title": "Test", "content": "Details"}, "SINGLE_SOURCE")
    assert sleeps == [30.0]


def test_cybersecurity_cvss_alone_never_triggers_critical_or_active_exploitation():
    event = {
        "source_id": "nvd_cve",
        "identifier": "CVE-2026-99999",
        "cvss_score": 10.0,
        "what_happened": "A vulnerability was published in NVD without exploitation reports.",
        "sources": [
            {
                "source_id": "nvd_cve",
                "name": "NVD",
                "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-99999",
            }
        ],
    }
    severity = classify_security_event(event)
    assert severity == "ORANGE"
    assert severity_label_for(severity) == "HIGH"
    assert severity != "RED"
    assert severity_label_for(severity) != "CRITICAL"


def test_cybersecurity_medium_items_routed_to_digest_not_dropped():
    medium_alert = {
        "alert_id": "sec-medium-1",
        "severity": "BLUE",
        "threat": "Routine library advisory",
        "what_happened": "A moderate issue was disclosed in a specialized library.",
        "affected_systems": [],
        "protective_actions": [],
        "cvss_score": 7.2,
        "sources": [
            {
                "source_id": "github_advisories",
                "name": "GitHub",
                "url": "https://github.com/advisories/GHSA-1234",
            }
        ],
    }
    filtered = filter_security_alerts([medium_alert])
    assert filtered["alerts"] == []
    assert len(filtered["digest_items"]) == 1
    assert filtered["digest_items"][0]["delivery_route"] == "DIGEST"
    assert filtered["digest_items"][0]["severity_label"] == "MEDIUM"


def test_slcert_ssl_error_isolated_without_stopping_other_sources():
    class FakeDB:
        def __init__(self):
            self.state = {}
            self.health = []

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, record):
            self.health.append(record)

        def enqueue_security_alerts(self, _alerts):
            return {"enqueued": 0, "duplicates": 0, "updated": 0, "severity_escalated": 0}

        def claim_pending_security_alerts(self, limit=40):
            return []

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 0}

    class FakeSession:
        headers = {}

        def get(self, url, **_kwargs):
            if "slcert.gov.lk" in url:
                raise requests.exceptions.SSLError("certificate verify failed")
            response = requests.Response()
            response.status_code = 200
            response.encoding = "utf-8"
            response._content = b'{"vulnerabilities": []}' if "cisa" in url or "nvd" in url else b"<feed/>"
            if "github.com" in url:
                response._content = b"[]"
            response._content_consumed = True
            return response

    db = FakeDB()
    service = SecurityMonitorService(db, object(), session=FakeSession())
    metrics = service.run()
    assert metrics["security_sources_attempted"] == 5
    assert metrics["security_sources_failed"] == 1
    assert service.source_metrics["slcert"]["ok"] is False
    assert service.source_metrics["slcert"]["error"] == "SSLError"
    assert service.source_metrics["cisa_kev"]["ok"] is True
    assert service.source_metrics["github_advisories"]["ok"] is True


def test_shared_freshness_rule_rejects_collection_timestamps():
    now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    status, ref, ref_type = evaluate_freshness(
        {
            "collected_at": now,
            "first_seen_at": now,
            "discovered_at": now,
        },
        max_age_hours=48,
        now=now,
    )
    assert status == "undated"
    assert ref is None
    assert ref_type == "undated"


def test_parallel_monitor_executes_both_pipelines_concurrently_and_isolates_failures(monkeypatch):
    barrier = threading.Barrier(2, timeout=2.0)

    class FakeDB:
        def __init__(self, *_args, **_kwargs):
            self.state = {}

        def initialize(self):
            pass

        def close(self):
            pass

        def acquire_execution_lock(self, *_args, **_kwargs):
            return "token-1"

        def release_execution_lock(self, *_args, **_kwargs):
            pass

        def record_source_health(self, *_args, **_kwargs):
            pass

        def set_state(self, key, value):
            self.state[key] = value

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def get_article_queue_metrics(self):
            return {"pending": 0, "processing": 0, "retry": 0, "failed": 0}

        def get_pending_notification_count(self):
            return 0

    class FakeTelegram:
        def __init__(self, *_args, **_kwargs):
            pass

    def fake_general(*_args, **_kwargs):
        barrier.wait()
        return {
            "status": "success",
            "new_candidates": [],
            "health": [],
            "successful": 1,
            "collected": [],
            "stale_rejected": 0,
            "classification_counts": {"SEND_NOW": 1, "DIGEST": 0, "SKIP": 0},
            "classification_by_category": {},
            "delivered": 1,
            "gemini_metrics": {},
        }

    def fake_security(*_args, **_kwargs):
        barrier.wait()
        raise RuntimeError("security boom")

    monkeypatch.setattr(main, "MongoDBService", FakeDB)
    monkeypatch.setattr(main, "TelegramService", FakeTelegram)
    monkeypatch.setattr(main, "load_source_config", lambda: {"sources": []})
    monkeypatch.setattr(main, "run_general_news_pipeline", fake_general)
    monkeypatch.setattr(main, "run_cybersecurity_pipeline", fake_security)

    settings = SimpleNamespace(
        mongodb_uri="mongodb://unused",
        mongodb_database="newsbot_integration_tests",
        article_retention_days=14,
        dedup_retention_days=90,
        telegram_bot_token="unused",
        telegram_chat_id="unused",
        github_token="",
        max_articles_per_run=8,
        monitor_lock_max_wait_seconds=10,
        monitor_lock_retry_initial_delay_seconds=1,
        monitor_lock_retry_max_delay_seconds=2,
        security_pipeline_deadline_seconds=60,
        security_pipeline_enabled=True,
        general_news_parallel_enabled=True,
        general_news_pipeline_enabled=True,
    )

    result = main.run_monitor(settings)
    assert result["processed_count"] == 1
    assert result["alert_count"] == 1
    assert result["status"] == "failed"


def test_rss_collector_falls_back_to_published_parsed_and_handles_rfc822(monkeypatch):
    from collectors.rss_collector import collect_feed

    now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8" ?>
    <rss version="2.0">
      <channel>
        <title>AI Feed</title>
        <item>
          <title>New AI reasoning model</title>
          <link>https://example.com/ai-model</link>
          <pubDate>{now.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate>
          <description>Short summary.</description>
        </item>
      </channel>
    </rss>""".encode("utf-8")

    class FakeSession:
        def get(self, *_args, **_kwargs):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = rss_xml
            resp._content_consumed = True
            return resp

    monkeypatch.setattr("collectors.rss_collector.validate_public_http_url", lambda _u: None)
    articles = collect_feed(
        {
            "name": "Test AI Feed",
            "source_url": "https://example.com/feed.xml",
            "category": "AI",
            "source_tier": 1,
        },
        session=FakeSession(),
    )
    assert len(articles) == 1
    assert articles[0]["published_at"] == now
    status, _ref, _ref_type = evaluate_freshness(articles[0], max_age_hours=48, now=now)
    assert status == "fresh"


def test_short_rss_description_is_not_rejected_before_article_extraction():
    now = utc_now()
    article = {
        "title": "OpenAI releases new language model for robotics",
        "url": "https://example.com/short-desc-ai",
        "publisher": "Example",
        "category": "AI",
        "source_tier": 1,
        "published_at": now - timedelta(hours=1),
        "description": "Read more.",
        "content": "",
    }
    qualified, counts, _by_category = main._screen_general_candidates(
        [article],
        digest_max_count=10,
    )
    assert len(qualified) == 1
    assert counts["SKIP"] == 0


def test_gemini_disables_automatic_function_calling_when_no_tools_configured():
    captured = {}

    class Models:
        def generate_content(self, **kwargs):
            captured["config"] = kwargs["config"]
            return type("Response", (), {"text": json.dumps(_valid_general_gemini_payload())})()

    service = GeminiService(
        "",
        model="gemini-3.5-flash-lite",
        client=type("Client", (), {"models": Models()})(),
    )
    service.analyze_general_news({"title": "Test AI model", "content": "Details about LLM"}, "PRIMARY_SOURCE")
    assert captured["config"]["automatic_function_calling"] == {"disable": True}


def test_security_batch_validation_failure_isolates_bad_alert_and_delivers_valid_one():
    valid_alert = {
        "alert_id": "valid-1",
        "identifier": "CVE-2026-10001",
        "severity": "ORANGE",
        "threat": "CVE-2026-10001",
        "what_happened": "High risk issue.",
        "why_it_matters": "Affects production.",
        "confidence_status": "VERIFIED",
        "confidence_basis": "Official advisory.",
        "sinhala_explanation": "නිල ආරක්ෂක උපදේශනයකි.",
        "delivery_attempts": 1,
        "sources": [{"source_id": "cisa", "name": "CISA", "url": "https://www.cisa.gov/kev/1"}],
    }
    invalid_alert = {
        "alert_id": "invalid-1",
        "identifier": "CVE-2026-10002",
        "severity": "RED",
        "threat": "CVE-2026-10002",
        "what_happened": "Missing Sinhala.",
        "sinhala_explanation": "",
        "active_exploitation_verified": True,
        "active_exploitation_source_id": "cisa",
        "delivery_attempts": 1,
        "sources": [{"source_id": "cisa", "name": "CISA", "url": "https://www.cisa.gov/kev/2"}],
    }

    class FakeDB:
        def __init__(self):
            self.finished = []

        def claim_pending_security_alerts(self, limit=40):
            return [invalid_alert, valid_alert]

        def release_pending_security_alerts(self, _ids):
            return 0

        def record_security_alert_progress(self, *_args, **_kwargs):
            return 2

        def finish_security_alert(self, alert_id, **kwargs):
            self.finished.append((alert_id, kwargs))
            return "SENT" if kwargs.get("succeeded") else "FAILED"

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 1}

    class FakeTelegram:
        def __init__(self):
            self.sent = []

        def send_html_messages(self, messages, **_kwargs):
            self.sent.append(messages)
            return [501]

    db = FakeDB()
    tg = FakeTelegram()
    service = SecurityMonitorService(db, tg)
    delivery = service._deliver_pending()

    assert delivery["sent"] == 1
    assert delivery["incidents_sent"] == 1
    assert len(tg.sent) == 1
    assert ("valid-1", True) in [(aid, kw["succeeded"]) for aid, kw in db.finished]
    assert ("invalid-1", False) in [(aid, kw["succeeded"]) for aid, kw in db.finished]


def test_category_metrics_reconcile_when_gemini_reclassifies_article(monkeypatch):
    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def is_gemini_circuit_open(self):
            return False

        def claim_queued_articles(self, *_args, **_kwargs):
            return [
                {
                    "article_id": "reclass-1",
                    "url": "https://example.com/reclass-1",
                    "title": "New AI reasoning model",
                    "category": "Technology",
                    "processing_attempts": 1,
                    "normalized_url": "https://example.com/reclass-1",
                }
            ]

        def finish_queued_article(self, *_args, **_kwargs):
            return "PROCESSED"

        def get_pending_notification_count(self):
            return 0

    def fake_collect_news(*_args, **_kwargs):
        return [], []

    def fake_process_article(article, *_args, **_kwargs):
        article["category"] = "AI"
        article["notification_decision"] = "SEND_NOW"
        article["notification_persistence_attempted"] = True
        article["notification_persisted"] = True
        article["notification_created"] = True
        article["notification_id"] = "immediate:reclass-1"
        article["article_persisted"] = True
        article["freshness_status"] = "fresh"
        return True

    monkeypatch.setattr(main, "collect_news", fake_collect_news)
    monkeypatch.setattr(main, "process_article", fake_process_article)

    settings = SimpleNamespace(
        gemini_api_key="k",
        gemini_model="gemini-3.5-flash-lite",
        gemini_max_attempts=3,
        gemini_retry_base_delay_seconds=1.0,
        gemini_retry_max_delay_seconds=8.0,
        gemini_max_concurrency=2,
        gemini_request_timeout_ms=20000,
        max_articles_per_run=8,
        max_article_age_hours=48,
        news_queue_lease_seconds=900,
        news_queue_max_retries=5,
    )

    result = main.run_general_news_pipeline({}, settings, FakeDB(), None, "exec-1")
    assert result["notification_documents_created"] == 1
    assert result["notification_documents_persisted"] == 1
    ai_metrics = result["classification_by_category"]["AI"]
    assert ai_metrics["SEND_NOW"] == 1
    assert ai_metrics["notifications_created"] == 1
    assert ai_metrics["notifications_persisted"] == 1
    assert ai_metrics["notifications_persisted_unique"] == 1


def test_security_audit_and_bounded_recovery_only_recovers_valid_unsent_alerts():
    from services.mongodb_service import MongoDBService

    docs = {
        "valid-failed": {
            "alert_id": "valid-failed",
            "identifier": "CVE-2026-20001",
            "severity": "ORANGE",
            "confidence_status": "VERIFIED",
            "delivery_status": "FAILED",
            "delivery_attempts": 5,
            "last_delivery_error": "delivery retry limit exhausted",
            "what_happened": "High risk issue.",
            "why_it_matters": "Affects production.",
            "sinhala_explanation": "නිල ආරක්ෂක උපදේශනයකි.",
            "sources": [{"source_id": "cisa", "name": "CISA", "url": "https://www.cisa.gov/kev/1"}],
            "created_at": datetime(2026, 12, 20, tzinfo=timezone.utc),
            "sent_at": None,
        },
        "invalid-failed": {
            "alert_id": "invalid-failed",
            "identifier": "CVE-2026-20002",
            "severity": "RED",
            "confidence_status": "VERIFIED",
            "delivery_status": "FAILED",
            "delivery_attempts": 5,
            "last_delivery_error": "BilingualAlertValidationError",
            "what_happened": "Missing Sinhala.",
            "sinhala_explanation": "",
            "active_exploitation_verified": True,
            "active_exploitation_source_id": "cisa",
            "sources": [{"source_id": "cisa", "name": "CISA", "url": "https://www.cisa.gov/kev/2"}],
            "created_at": datetime(2026, 12, 20, tzinfo=timezone.utc),
            "sent_at": None,
        },
        "already-sent": {
            "alert_id": "already-sent",
            "identifier": "CVE-2026-20003",
            "severity": "ORANGE",
            "delivery_status": "FAILED",
            "delivery_attempts": 5,
            "sinhala_explanation": "නිල ආරක්ෂක උපදේශනයකි.",
            "sources": [{"source_id": "cisa", "name": "CISA", "url": "https://www.cisa.gov/kev/3"}],
            "created_at": datetime(2026, 12, 20, tzinfo=timezone.utc),
            "sent_at": datetime(2026, 12, 20, 1, tzinfo=timezone.utc),
        },
    }

    class FakeAlerts:
        def find(self, query):
            statuses = query["delivery_status"]["$in"]
            return [d for d in docs.values() if d.get("delivery_status") in statuses]

        def update_one(self, query, update):
            doc = docs.get(query["alert_id"])
            if doc and doc.get("delivery_status") == "FAILED":
                doc.update(update.get("$set", {}))
                for k in update.get("$unset", {}):
                    doc.pop(k, None)

    class FakeClient:
        def __getitem__(self, _name):
            return {
                "articles": object(),
                "article_queue": object(),
                "notifications": object(),
                "security_alerts": object(),
                "digests": object(),
                "sources": object(),
                "bot_state": object(),
                "telegram_webhook_updates": object(),
                "dedup_fingerprints": object(),
            }

    svc = MongoDBService("", "test", client=FakeClient())
    svc.security_alerts = FakeAlerts()

    dry = svc.recover_recoverable_failed_security_alerts(dry_run=True)
    assert dry["inspected"] == 3
    assert dry["recoverable"] == 1
    assert dry["recoverable_alert_ids"] == ["valid-failed"]
    assert dry["permanently_invalid"] == 1
    assert dry["skipped_already_sent_or_recovered"] == 1
    assert docs["valid-failed"]["delivery_status"] == "FAILED"

    applied = svc.recover_recoverable_failed_security_alerts(dry_run=False)
    assert applied["recoverable"] == 1
    assert docs["valid-failed"]["delivery_status"] == "PENDING"
    assert docs["valid-failed"]["delivery_attempts"] == 4
    assert docs["valid-failed"]["recovery_count"] == 1
    assert docs["invalid-failed"]["delivery_status"] == "FAILED"
    assert docs["invalid-failed"]["permanently_invalid"] is True
    assert docs["already-sent"]["delivery_status"] == "FAILED"


def test_gemini_semantic_classification_is_not_blocked_by_static_regex():
    article = {
        "title": "New breakthrough in photonic interconnects for compute clusters",
        "description": "Researchers demonstrated high-bandwidth optical links between compute nodes.",
        "content": "Detailed technical findings show significant energy savings in large clusters.",
        "category": "Technology",
        "freshness_status": "fresh",
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
    }
    decision = classify_general_news(article, gemini_decision="SEND_NOW")
    assert decision["decision"] == "SEND_NOW"
    assert decision["category"] == "Technology"


def test_cybersecurity_priority_one_critical_and_high_alerts_route_immediately():
    critical = {
        "alert_id": "sec-crit-1",
        "severity": "RED",
        "threat": "CVE-2026-30001",
        "what_happened": "Confirmed zero-day actively exploited against Windows servers.",
        "affected_systems": ["Microsoft Windows Server", "IIS"],
        "protective_actions": ["Apply the emergency Microsoft patch immediately."],
        "active_exploitation_verified": True,
        "active_exploitation_source_id": "cisa_kev",
        "sources": [
            {"source_id": "cisa_kev", "name": "CISA KEV", "url": "https://www.cisa.gov/kev"},
            {"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-30001"},
        ],
    }
    high = {
        "alert_id": "sec-high-1",
        "severity": "ORANGE",
        "threat": "CVE-2026-30002",
        "what_happened": "Remote code execution vulnerability in widely used OpenSSH and Linux packages.",
        "affected_systems": ["OpenSSH", "Linux"],
        "protective_actions": ["Upgrade OpenSSH to the patched release."],
        "cvss_score": 9.1,
        "sources": [
            {"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-30002"},
            {"source_id": "cert_cc", "name": "CERT/CC", "url": "https://www.kb.cert.org/vuls/id/1"},
        ],
    }
    filtered = filter_security_alerts([critical, high])
    assert [a["alert_id"] for a in filtered["alerts"]] == ["sec-crit-1", "sec-high-1"]
    assert filtered["alerts"][0]["security_level"] == "S0"
    assert filtered["alerts"][0]["severity_label"] == "CRITICAL"
    assert filtered["alerts"][1]["security_level"] == "S1"
    assert filtered["alerts"][1]["severity_label"] == "HIGH"


def test_failed_gemini_503_does_not_fabricate_send_now_classification(monkeypatch):
    finished = []

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def is_gemini_circuit_open(self):
            return False

        def claim_queued_articles(self, *_args, **_kwargs):
            return [
                {
                    "article_id": "gemini-503-article",
                    "url": "https://example.com/503-article",
                    "title": "AI model announcement",
                    "category": "AI",
                    "notification_decision": "SEND_NOW",
                    "processing_attempts": 1,
                    "normalized_url": "https://example.com/503-article",
                }
            ]

        def finish_queued_article(self, article_id_value, **kwargs):
            finished.append((article_id_value, kwargs))
            return "RETRY"

        def get_pending_notification_count(self):
            return 0

    def fake_process_article(*_args, **_kwargs):
        raise RuntimeError("Gemini general news analysis failed: temporary Gemini service failure (HTTP 503) after 3 attempts")

    monkeypatch.setattr(main, "collect_news", lambda *_a, **_kw: ([], []))
    monkeypatch.setattr(main, "process_article", fake_process_article)

    settings = SimpleNamespace(
        gemini_api_key="k",
        gemini_model="gemini-3.5-flash-lite",
        gemini_max_attempts=3,
        gemini_retry_base_delay_seconds=1.0,
        gemini_retry_max_delay_seconds=8.0,
        gemini_max_concurrency=2,
        gemini_request_timeout_ms=20000,
        max_articles_per_run=8,
        max_article_age_hours=48,
        news_queue_lease_seconds=900,
        news_queue_max_retries=5,
    )

    result = main.run_general_news_pipeline({}, settings, FakeDB(), None, "exec-503")
    assert result["status"] == "partial_failure"
    assert result["articles_processing_failed"] == 1
    assert result["classification_counts"] == {"SEND_NOW": 0, "DIGEST": 0, "SKIP": 0}
    assert result["notification_documents_created"] == 0
    assert result["notification_documents_persisted"] == 0
    assert finished[0][0] == "gemini-503-article"
    assert finished[0][1]["succeeded"] is False


def test_gemini_retry_budget_stops_retries_when_exhausted(monkeypatch):
    class OverloadError(Exception):
        code = 503
        status = "UNAVAILABLE"
        message = "temporarily unavailable"

    calls = 0

    class Models:
        def generate_content(self, **_kwargs):
            nonlocal calls
            calls += 1
            raise OverloadError()

    monkeypatch.setattr("services.gemini_service.time.sleep", lambda _s: None)
    clock = [0.0]

    def fake_monotonic():
        clock[0] += 3.0
        return clock[0]

    monkeypatch.setattr("services.gemini_service.time.monotonic", fake_monotonic)
    service = GeminiService(
        "",
        model="gemini-3.5-flash-lite",
        max_attempts=5,
        retry_base_delay_seconds=2.0,
        retry_max_delay_seconds=4.0,
        retry_budget_seconds=1.5,
        client=type("Client", (), {"models": Models()})(),
    )
    with pytest.raises(RuntimeError, match="retry budget exhausted"):
        service.analyze_general_news({"title": "Test", "content": "Details"}, "SINGLE_SOURCE")

    assert calls == 1
    metrics = service.get_metrics()
    assert metrics["retry_exhausted"] == 1
    assert metrics["failures"] == 1


def test_digest_rattle_article_persists_without_immediate_notification(monkeypatch):
    rattle_id = "4c2a298d05f39f3a603182088f0d5970f99cb3b3ad0330fdf6435518d5079199"
    rattle_title = (
        "Anthropic Releases Rattle, a Rust-Like Language That Proves Code Correct "
        "Down to the Machine"
    )
    saved_articles = {}
    persisted_notifications = []

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def find_existing_article(self, _article):
            return None

        def find_similar_articles(self, _article):
            return []

        def is_duplicate(self, _article):
            return False

        def save_article(self, article):
            inserted = article["article_id"] not in saved_articles
            doc = dict(article)
            saved_articles[article["article_id"]] = doc
            return doc, inserted

        def persist_immediate_notification(self, article):
            persisted_notifications.append(dict(article))
            return {"created": True, "persisted": True, "notification_id": f"immediate:{article['article_id']}"}

        def get_articles_for_period(self, window_start, window_end, limit=120, include_sent=False):
            results = []
            for item in saved_articles.values():
                if not include_sent and item.get("notification_status") == "sent":
                    continue
                if item.get("notification_decision") not in {"DIGEST", "SEND_NOW"}:
                    continue
                pub = item.get("published_at")
                if pub and window_start <= pub <= window_end:
                    results.append(dict(item))
            return results[:limit]

    class FakeGemini:
        def analyze_general_news(self, article, verification_status):
            payload = _valid_general_gemini_payload(
                title=rattle_title,
                category="AI",
                delivery_decision="DIGEST",
                subject="Formal verification programming language",
                relevance_reason="Useful engineering update for AI and systems developers.",
            )
            payload["verification_status"] = verification_status
            return payload

    monkeypatch.setattr(main, "extract_article", lambda url, **_kw: {"text": "Rattle formal verification language details."})
    monkeypatch.setattr(main, "verification_status", lambda _art: "SINGLE_SOURCE")

    now = utc_now()
    article = {
        "article_id": rattle_id,
        "title": rattle_title,
        "url": "https://example.com/anthropic-rattle",
        "normalized_url": "https://example.com/anthropic-rattle",
        "source": "Tech Feed",
        "category": "AI",
        "published_at": now - timedelta(hours=2),
        "description": "Anthropic introduces Rattle for machine-checked Rust-like code.",
    }
    db = FakeDB()
    ok = main.process_article(article, db, FakeGemini(), max_age_hours=48, execution_id="exec-rattle")
    assert ok is True
    assert rattle_id in saved_articles
    persisted = saved_articles[rattle_id]
    assert persisted["notification_decision"] == "DIGEST"
    assert persisted["category"] == "AI"
    assert persisted_notifications == []

    daily_hits = db.get_articles_for_period(now - timedelta(hours=24), now + timedelta(minutes=1))
    weekly_hits = db.get_articles_for_period(now - timedelta(days=7), now + timedelta(minutes=1))
    assert [a["article_id"] for a in daily_hits] == [rattle_id]
    assert [a["article_id"] for a in weekly_hits] == [rattle_id]


def test_send_now_end_to_end_persistence_claim_delivery_and_retry_idempotency(monkeypatch):
    saved_articles = {}
    notifications = {}

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def find_existing_article(self, _article):
            return None

        def find_similar_articles(self, _article):
            return []

        def is_duplicate(self, _article):
            return False

        def save_article(self, article):
            inserted = article["article_id"] not in saved_articles
            doc = dict(article)
            saved_articles[article["article_id"]] = doc
            return doc, inserted

        def persist_immediate_notification(self, article):
            aid = article["article_id"]
            nid = f"immediate:{aid}"
            created = nid not in notifications
            if created:
                notifications[nid] = {
                    "notification_id": nid,
                    "article_id": aid,
                    "category": article.get("category"),
                    "notification_type": "immediate",
                    "status": "PENDING",
                    "retry_count": 0,
                    "article": dict(article),
                    "telegram_message_id": None,
                }
            return dict(notifications[nid]), created

        def get_pending_notifications(self, limit=40):
            return [
                dict(doc["article"])
                for doc in notifications.values()
                if doc["status"] in {"PENDING", "RETRY"}
            ][:limit]

        def get_notification_attempt_count(self, article_id_value, notification_type):
            doc = notifications.get(f"{notification_type}:{article_id_value}")
            return doc["retry_count"] if doc else 0

        def reserve_notification(self, article_id_value, notification_type):
            doc = notifications.get(f"{notification_type}:{article_id_value}")
            if not doc or doc["status"] not in {"PENDING", "RETRY"}:
                return False
            doc["status"] = "SENDING"
            return True

        def update_notification(self, article_id_value, notification_type, status, message_ids=None, error=None):
            doc = notifications[f"{notification_type}:{article_id_value}"]
            if status == "failed":
                doc["retry_count"] += 1
                doc["status"] = "RETRY"
                doc["last_error"] = error
            elif status == "sent":
                doc["status"] = "SENT"
                doc["telegram_message_id"] = (message_ids or [None])[0]
            return True

    class FakeGemini:
        def analyze_general_news(self, _article, verification_status):
            payload = _valid_general_gemini_payload(delivery_decision="SEND_NOW", category="AI")
            payload["verification_status"] = verification_status
            return payload

    class FlakyTelegram:
        def __init__(self):
            self.calls = 0

        def send_article(self, _article):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary Telegram timeout")
            return [98765]

    monkeypatch.setattr(
        main,
        "extract_article",
        lambda url, **_kw: {
            "content": (
                "OpenAI released a new reasoning model with verified architecture updates, "
                "developer tooling, and reproducible benchmark evaluations."
            ),
            "content_status": "full_article",
        },
    )
    monkeypatch.setattr(main, "verification_status", lambda _art: "SINGLE_SOURCE")

    article = {
        "article_id": "send-now-e2e-1",
        "title": "OpenAI unveils a new reasoning model",
        "url": "https://example.com/send-now-e2e-1",
        "normalized_url": "https://example.com/send-now-e2e-1",
        "source": "AI Feed",
        "category": "AI",
        "published_at": utc_now() - timedelta(hours=1),
        "description": "OpenAI released a new reasoning model with verified benchmark evaluations.",
    }
    db = FakeDB()
    assert main.process_article(article, db, FakeGemini(), max_age_hours=48, execution_id="exec-send-1") is True
    assert "immediate:send-now-e2e-1" in notifications
    assert notifications["immediate:send-now-e2e-1"]["status"] == "PENDING"

    tg = FlakyTelegram()
    # First attempt fails -> remains retryable, not SENT
    assert main.deliver_pending_notifications(db, tg, limit=10, execution_id="exec-send-1") == 0
    assert notifications["immediate:send-now-e2e-1"]["status"] == "RETRY"
    assert notifications["immediate:send-now-e2e-1"]["retry_count"] == 1

    # Second attempt succeeds -> SENT with persisted Telegram message ID, still 1 unique notification
    assert main.deliver_pending_notifications(db, tg, limit=10, execution_id="exec-send-2") == 1
    assert len(notifications) == 1
    assert notifications["immediate:send-now-e2e-1"]["status"] == "SENT"
    assert notifications["immediate:send-now-e2e-1"]["telegram_message_id"] == 98765


def test_slcert_timeout_error_isolated_with_tls_enabled():
    class FakeDB:
        def __init__(self):
            self.state = {}
            self.health = []

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, record):
            self.health.append(record)

        def enqueue_security_alerts(self, _alerts):
            return {"enqueued": 0, "duplicates": 0, "updated": 0, "severity_escalated": 0}

        def claim_pending_security_alerts(self, limit=40):
            return []

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 0}

    verify_flags = []

    class FakeSession:
        headers = {}

        def get(self, url, **kwargs):
            verify_flags.append(kwargs.get("verify", True))
            if "slcert.gov.lk" in url:
                raise TimeoutError("LifetimeTimeout caused_by ValueError")
            response = requests.Response()
            response.status_code = 200
            response.encoding = "utf-8"
            response._content = b'{"vulnerabilities": []}' if "cisa" in url or "nvd" in url else b"<feed/>"
            if "github.com" in url:
                response._content = b"[]"
            response._content_consumed = True
            return response

    db = FakeDB()
    service = SecurityMonitorService(db, object(), session=FakeSession())
    metrics = service.run()
    assert metrics["security_sources_attempted"] == 5
    assert metrics["security_sources_failed"] == 1
    assert service.source_metrics["slcert"]["ok"] is False
    assert service.source_metrics["slcert"]["error"] == "TimeoutError"
    assert service.source_metrics["cisa_kev"]["ok"] is True
    assert service.source_metrics["nvd_cve"]["ok"] is True
    assert service.source_metrics["cert_cc"]["ok"] is True
    assert service.source_metrics["github_advisories"]["ok"] is True
    assert all(flag is not False for flag in verify_flags)


def test_collection_stages_known_fresh_reconciles_normalized_fresh_vs_fresh(monkeypatch):
    now = utc_now()
    fresh_known = {
        "article_id": "known-ai-1",
        "title": "Known AI Model Update",
        "url": "https://example.com/known-ai-1",
        "normalized_url": "https://example.com/known-ai-1",
        "source": "AI News",
        "category": "AI",
        "published_at": now - timedelta(hours=3),
        "description": "Previously seen fresh AI development.",
    }
    fresh_new = {
        "article_id": "new-ai-2",
        "title": "New AI Chip Architecture",
        "url": "https://example.com/new-ai-2",
        "normalized_url": "https://example.com/new-ai-2",
        "source": "AI News",
        "category": "AI",
        "published_at": now - timedelta(hours=2),
        "description": "Brand new fresh AI development with full details.",
    }

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def sync_source_registry(self, _sources):
            return None

        def known_article_urls(self, *_args, **_kwargs):
            return {"https://example.com/known-ai-1"}

        def get_recent_digest_articles(self, **_kwargs):
            return []

        def enqueue_articles(self, articles):
            return {"enqueued": len(articles), "duplicates": 0, "rejected": 0}

    monkeypatch.setattr(main, "collect_all", lambda *_a, **_kw: ([dict(fresh_known), dict(fresh_new)], []))
    monkeypatch.setattr(main, "collect_arxiv", lambda *_a, **_kw: [])
    monkeypatch.setattr(main, "collect_google_news", lambda *_a, **_kw: [])
    monkeypatch.setattr(main, "collect_releases", lambda *_a, **_kw: [])

    settings = SimpleNamespace(
        enable_arxiv_collection=False,
        enable_google_news_collection=False,
        github_token="",
        news_digest_candidate_max_count=10,
        max_article_age_hours=48,
        max_articles_per_run=8,
        news_queue_max_retries=5,
    )
    db = FakeDB()
    selected, _ = main.collect_news({}, settings, db)
    assert len(selected) == 1
    ai_stages = db.get_state("last_collection_candidate_stages_by_category", {})["AI"]
    assert ai_stages["normalized_fresh"] == 2
    assert ai_stages["known_fresh"] == 1
    assert ai_stages["fresh"] == 1
    assert ai_stages["normalized_fresh"] == ai_stages["known_fresh"] + ai_stages["fresh"]


def test_select_diverse_candidates_prevents_ai_monopolization():
    now = utc_now()
    candidates = [
        {
            "article_id": f"ai-{i}",
            "title": f"AI Model Release {i}",
            "url": f"https://example.com/ai-{i}",
            "category": "AI",
            "publisher": f"AI Pub {i}",
            "published_at": now - timedelta(minutes=i + 1),
        }
        for i in range(10)
    ]
    for category in ("Technology", "Automation & Robotics", "Astronomy & Space"):
        candidates.append({
            "article_id": f"{category}-1",
            "title": f"{category} Breakthrough",
            "url": f"https://example.com/{category.lower().replace(' ', '-')}-1",
            "category": category,
            "publisher": f"{category} Pub",
            "published_at": now - timedelta(minutes=20),
        })

    selected = main._select_diverse_candidates(candidates, limit=6)
    selected_categories = {item["category"] for item in selected}
    assert selected_categories == {
        "AI",
        "Technology",
        "Automation & Robotics",
        "Astronomy & Space",
    }
    assert sum(1 for item in selected if item["category"] == "AI") <= 3


def test_digest_human_stories_robotics_article_persists_without_immediate_send(monkeypatch):
    saved_articles = {}
    persisted_notifications = []

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def find_existing_article(self, _article):
            return None

        def find_similar_articles(self, _article):
            return []

        def is_duplicate(self, _article):
            return False

        def save_article(self, article):
            inserted = article["article_id"] not in saved_articles
            doc = dict(article)
            saved_articles[article["article_id"]] = doc
            return doc, inserted

        def persist_immediate_notification(self, article):
            persisted_notifications.append(dict(article))
            return {"notification_id": f"immediate:{article['article_id']}"}, True

        def get_articles_for_period(self, window_start, window_end, limit=120, include_sent=False):
            return [
                dict(item)
                for item in saved_articles.values()
                if item.get("daily_digest_status") == "eligible"
                and item.get("published_at")
                and window_start <= item["published_at"] <= window_end
            ][:limit]

    class FakeGemini:
        def analyze_general_news(self, _article, verification_status):
            payload = _valid_general_gemini_payload(
                title="Human Stories Behind the Robot: the human doubt behind intelligent robots",
                category="Automation & Robotics",
                delivery_decision="DIGEST",
                subject="Human perspectives on intelligent robotics",
                relevance_reason="Insightful commentary suited for daily/weekly robotics digest.",
            )
            payload["verification_status"] = verification_status
            return payload

    monkeypatch.setattr(
        main,
        "extract_article",
        lambda url, **_kw: {
            "content": "Engineers and ethicists reflect on human trust and doubt around intelligent robots.",
            "content_status": "full_article",
        },
    )
    monkeypatch.setattr(main, "verification_status", lambda _art: "SINGLE_SOURCE")

    now = utc_now()
    article = {
        "article_id": "robotics-digest-1",
        "title": "Human Stories Behind the Robot: the human doubt behind intelligent robots",
        "url": "https://example.com/human-stories-robot",
        "normalized_url": "https://example.com/human-stories-robot",
        "source": "Robotics Feed",
        "category": "Automation & Robotics",
        "published_at": now - timedelta(hours=3),
        "description": "Engineers reflect on human trust and doubt around intelligent robots.",
    }
    db = FakeDB()
    assert main.process_article(article, db, FakeGemini(), max_age_hours=48, execution_id="exec-rob") is True
    persisted = saved_articles["robotics-digest-1"]
    assert persisted["category"] == "Automation & Robotics"
    assert persisted["notification_decision"] == "DIGEST"
    assert persisted["daily_digest_status"] == "eligible"
    assert persisted["weekly_digest_status"] == "eligible"
    assert persisted_notifications == []
    assert len(db.get_articles_for_period(now - timedelta(hours=24), now + timedelta(minutes=1))) == 1
    assert len(db.get_articles_for_period(now - timedelta(days=7), now + timedelta(minutes=1))) == 1


def test_queue_retry_recovery_after_503_exhaustion_succeeds_without_duplicates(monkeypatch):
    queue = [
        {
            "article_id": "retry-ai-1",
            "url": "https://example.com/retry-ai-1",
            "normalized_url": "https://example.com/retry-ai-1",
            "title": "AI Infrastructure Update",
            "category": "AI",
            "status": "PENDING",
            "processing_attempts": 0,
            "published_at": utc_now() - timedelta(hours=2),
            "description": "Detailed AI infrastructure update for engineering teams.",
        }
    ]
    notifications = {}
    saved_articles = {}

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def is_gemini_circuit_open(self):
            return False

        def claim_queued_articles(self, *_args, **_kwargs):
            claimed = []
            for item in queue:
                if item["status"] in {"PENDING", "RETRY"}:
                    item["status"] = "PROCESSING"
                    item["processing_attempts"] += 1
                    claimed.append(dict(item))
            return claimed

        def finish_queued_article(self, article_id_value, *, succeeded, **_kwargs):
            for item in queue:
                if item["article_id"] == article_id_value:
                    item["status"] = "PROCESSED" if succeeded else "RETRY"
                    return item["status"]
            return "FAILED"

        def get_pending_notification_count(self):
            return sum(1 for n in notifications.values() if n["status"] in {"PENDING", "RETRY"})

        def get_article_queue_metrics(self):
            return {
                "pending": sum(1 for i in queue if i["status"] == "PENDING"),
                "processing": sum(1 for i in queue if i["status"] == "PROCESSING"),
                "retry": sum(1 for i in queue if i["status"] == "RETRY"),
                "failed": sum(1 for i in queue if i["status"] == "FAILED"),
                "processed": sum(1 for i in queue if i["status"] == "PROCESSED"),
            }

    calls = 0

    def flaky_process(article, *_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary Gemini service failure (HTTP 503)")
        aid = article["article_id"]
        saved_articles[aid] = dict(article)
        nid = f"immediate:{aid}"
        created = nid not in notifications
        if created:
            notifications[nid] = {"notification_id": nid, "status": "PENDING"}
        article["category"] = "AI"
        article["notification_decision"] = "SEND_NOW"
        article["notification_persistence_attempted"] = True
        article["notification_persisted"] = True
        article["notification_created"] = created
        article["notification_id"] = nid
        article["article_persisted"] = True
        article["freshness_status"] = "fresh"
        return True

    monkeypatch.setattr(main, "collect_news", lambda *_a, **_kw: ([], []))
    monkeypatch.setattr(main, "process_article", flaky_process)

    settings = SimpleNamespace(
        gemini_api_key="k",
        gemini_model="gemini-3.5-flash-lite",
        gemini_max_attempts=3,
        gemini_retry_base_delay_seconds=1.0,
        gemini_retry_max_delay_seconds=8.0,
        gemini_max_concurrency=2,
        gemini_request_timeout_ms=20000,
        max_articles_per_run=8,
        max_article_age_hours=48,
        news_queue_lease_seconds=900,
        news_queue_max_retries=5,
    )
    db = FakeDB()
    run1 = main.run_general_news_pipeline({}, settings, db, None, "exec-retry-1")
    assert run1["status"] == "partial_failure"
    assert run1["articles_processing_failed"] == 1
    assert queue[0]["status"] == "RETRY"
    assert notifications == {}

    run2 = main.run_general_news_pipeline({}, settings, db, None, "exec-retry-2")
    assert run2["status"] == "success"
    assert run2["articles_processing_succeeded"] == 1
    assert queue[0]["status"] == "PROCESSED"
    assert len(notifications) == 1


def test_security_detection_outcomes_traceable_when_two_detected_zero_selected():
    class FakeDB:
        def __init__(self):
            self.state = {}
            self.health = []

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, record):
            self.health.append(record)

        def enqueue_security_alerts(self, _alerts):
            return {
                "enqueued": 0,
                "duplicates": 1,
                "suppressed": 1,
                "updated": 0,
                "severity_escalated": 0,
                "outcomes": [
                    {
                        "alert_id": "dup-alert-1",
                        "identifier": "CVE-2026-0001",
                        "severity": "ORANGE",
                        "outcome": "suppressed_duplicate",
                    }
                ],
            }

        def enqueue_security_digest_items(self, items):
            return {"enqueued": len(items)}

        def claim_pending_security_alerts(self, limit=40):
            return []

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 20}

    now = utc_now()
    two_alerts = [
        {
            "alert_id": "dup-alert-1",
            "identifier": "CVE-2026-0001",
            "threat": "CVE-2026-0001",
            "severity": "ORANGE",
            "cisa_known_exploited": True,
            "affected_systems": ["VendorA Appliance", "VendorA Gateway"],
            "protective_actions": ["Apply vendor security update."],
            "sources": [{"source_id": "cisa_kev", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-0001"}],
            "confidence_status": "VERIFIED",
            "what_happened": "CISA added CVE-2026-0001 to KEV.",
            "why_it_matters": "Known exploited vulnerability.",
            "english_explanation": "Patch promptly.",
            "sinhala_explanation": "ඉක්මනින් යාවත්කාලීන කරන්න.",
            "detection_time": now,
        },
        {
            "alert_id": "low-alert-2",
            "identifier": "CVE-2026-0002",
            "threat": "CVE-2026-0002",
            "severity": "BLUE",
            "affected_systems": [],
            "protective_actions": [],
            "sources": [{"source_id": "nvd_cve", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-0002"}],
            "confidence_status": "VERIFIED",
            "what_happened": "Minor advisory.",
            "why_it_matters": "Limited impact.",
            "english_explanation": "Monitor release notes.",
            "sinhala_explanation": "නිකුතු සටහන් පරීක්ෂා කරන්න.",
            "detection_time": now,
        },
    ]

    class FakeSession:
        headers = {}

        def get(self, url, **_kwargs):
            response = requests.Response()
            response.status_code = 200
            response.encoding = "utf-8"
            response._content = b'{"vulnerabilities": []}' if "cisa" in url or "nvd" in url else b"<feed/>"
            if "github.com" in url:
                response._content = b"[]"
            response._content_consumed = True
            return response

    db = FakeDB()
    service = SecurityMonitorService(db, object(), session=FakeSession())
    service._collect_cisa_kev = lambda _cursor: two_alerts
    metrics = service.run()
    assert metrics["security_alerts_detected"] == 2
    assert metrics["security_events_selected"] == 0
    assert metrics["security_alerts_failed"] == 20
    outcomes = {item["identifier"]: item["outcome"] for item in metrics["security_detection_outcomes"]}
    assert outcomes["CVE-2026-0001"] == "suppressed_duplicate"
    assert outcomes["CVE-2026-0002"] == "below_threshold_skipped"


def test_nemotron_asr_and_category_tie_are_not_dropped_as_uncategorized():
    from services.category_service import infer_primary_category

    assert infer_primary_category(
        "Arabic ASR with NVIDIA Nemotron 3.5 Transcribe: Why the Prompt Language Matters",
        "Improving automatic speech recognition prompts and model accuracy.",
    ) == "AI"
    assert infer_primary_category(
        "AI model controls humanoid robot arm",
        "Researchers demonstrated the approach in laboratory tests.",
    ) == "AI"


def test_run_digest_preserves_gemini_reclassified_digest_articles(monkeypatch):
    now = datetime(2026, 12, 21, 15, 30, tzinfo=timezone.utc)
    reclassified_article = {
        "article_id": "digest-reclass-1",
        "title": "New open-source database and cloud software framework",
        "description": "Engineers adopt the new software platform across teams.",
        "content": "Detailed engineering benchmarks and developer tooling notes.",
        "url": "https://example.com/digest-reclass-1",
        "original_url": "https://example.com/digest-reclass-1",
        "source": "Tech Feed",
        "category": "AI",
        "analysis_status": "analyzed",
        "gemini_delivery_decision": "DIGEST",
        "notification_decision": "DIGEST",
        "english_summary": "A new AI-assisted software framework was released.",
        "sinhala_summary": "නව මෘදුකාංග රාමුවක් නිකුත් කරන ලදී.",
        "why_it_matters_en": "Improves developer workflows.",
        "why_it_matters_si": "සංවර්ධක කටයුතු පහසු කරයි.",
        "published_at": now - timedelta(hours=2),
    }

    digest_updates = []

    class FakeDB:
        def initialize(self):
            return None

        def close(self):
            return None

        def record_source_health(self, _record):
            return None

        def set_state(self, _key, _value):
            return None

        def get_digest(self, _digest_type, _period_key):
            return None

        def reserve_digest(self, _digest_type, _period_key):
            return True

        def get_articles_for_period(self, *_args, **_kwargs):
            return [dict(reclassified_article)]

        def get_digest_exclusion_counts_for_period(self, *_args, **_kwargs):
            return {}

        def get_security_alerts_for_period(self, *_args, **_kwargs):
            return []

        def record_digest_delivery_attempt(self, _digest_type, _period_key):
            return None

        def update_digest(self, *args, **kwargs):
            digest_updates.append((args, kwargs))
            return None

        def mark_digest_articles(self, article_ids, **_kwargs):
            return len(article_ids)

    sent_chunks = []

    class FakeTelegram:
        def __init__(self, *_args, **_kwargs):
            pass

        def send_html_messages(self, chunks, **_kwargs):
            sent_chunks.extend(chunks)
            return [101]

    monkeypatch.setattr(main, "utc_now", lambda: now)
    monkeypatch.setattr(main, "MongoDBService", lambda *_a, **_kw: FakeDB())
    monkeypatch.setattr(main, "TelegramService", FakeTelegram)

    settings = SimpleNamespace(
        mongodb_uri="mongodb://example",
        mongodb_database="test_db",
        article_retention_days=14,
        dedup_retention_days=90,
        telegram_bot_token="tok",
        telegram_chat_id="123",
        gemini_api_key="",
        gemini_model="",
        max_article_age_hours=48,
    )
    result = main.run_digest(settings, "daily")
    assert result["status"] == "succeeded"
    assert result["selected_article_count"] == 1
    assert result["included_article_count"] == 1
    assert len(sent_chunks) >= 1
    assert "category_subject_mismatch" not in result.get("digest_articles_excluded_by_reason", {})


def test_two_cybersecurity_incidents_deliver_one_message_each_without_splitting():
    alerts = [
        {
            "alert_id": "sec-one-1",
            "identifier": "CVE-2026-41001",
            "severity": "ORANGE",
            "threat": "Vendor X Gateway Authentication Bypass",
            "what_happened": "An authentication bypass flaw allows remote access.",
            "why_it_matters": "Exposed management interfaces can be compromised.",
            "affected_systems": ["Vendor X Gateway 2.x"],
            "protective_actions": ["Upgrade to Gateway 2.4.1 immediately."],
            "confidence_status": "VERIFIED",
            "sinhala_explanation": "Vendor X Gateway පද්ධතියේ ආරක්ෂක දෝෂයක් හඳුනාගෙන ඇත.",
            "sinhala_actions": "Gateway 2.4.1 වෙත වහාම යාවත්කාලීන කරන්න.",
            "sources": [{"source_id": "cisa_kev", "name": "CISA", "url": "https://www.cisa.gov/kev/1"}],
            "delivery_attempts": 1,
        },
        {
            "alert_id": "sec-two-2",
            "identifier": "CVE-2026-41002",
            "severity": "ORANGE",
            "threat": "Vendor Y Runtime Remote Code Execution",
            "what_happened": "Improper input handling enables arbitrary code execution.",
            "why_it_matters": "Production workloads may execute untrusted commands.",
            "affected_systems": ["Vendor Y Runtime 4.0"],
            "protective_actions": ["Apply patch 4.0.3."],
            "confidence_status": "CORROBORATED",
            "sinhala_explanation": "Vendor Y Runtime තුළ දුරස්ථ කේත ක්‍රියාත්මක වීමේ අවදානමක් ඇත.",
            "sinhala_actions": "4.0.3 යාවත්කාලීනය යොදන්න.",
            "sources": [{"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-41002"}],
            "delivery_attempts": 1,
        },
    ]

    class FakeDB:
        def __init__(self):
            self.finished = []

        def claim_pending_security_alerts(self, limit=40):
            return [dict(a) for a in alerts]

        def release_pending_security_alerts(self, _ids):
            return 0

        def record_security_alert_progress(self, *_args, **_kwargs):
            return 1

        def finish_security_alert(self, alert_id, **kwargs):
            self.finished.append((alert_id, kwargs))
            return "SENT"

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 0}

    class FakeTelegram:
        def __init__(self):
            self.calls = []

        def send_html_messages(self, messages, **_kwargs):
            self.calls.append(messages)
            return [800 + len(self.calls)]

    db = FakeDB()
    tg = FakeTelegram()
    delivery = SecurityMonitorService(db, tg)._deliver_pending()

    assert delivery["sent"] == 1
    assert delivery["incidents_sent"] == 2
    assert delivery["parts_sent"] == 2
    assert len(tg.calls) == 2
    assert all(len(call) == 1 for call in tg.calls)
    rendered = "\n".join(call[0] for call in tg.calls)
    assert "CVE-2026-41001" in rendered
    assert "CVE-2026-41002" in rendered


def test_security_cancellation_preserves_confirmed_delivery_and_source_metrics():
    from services.security_monitor_service import SecurityCancellation

    delivered_alerts = [
        {
            "alert_id": "cancel-sec-1",
            "identifier": "CVE-2026-51001",
            "severity": "ORANGE",
            "threat": "Vendor A Issue",
            "what_happened": "Confirmed security issue.",
            "why_it_matters": "Impacts production.",
            "affected_systems": ["Vendor A 1.0"],
            "protective_actions": ["Patch Vendor A."],
            "confidence_status": "VERIFIED",
            "sinhala_explanation": "Vendor A පද්ධතියේ ආරක්ෂක දෝෂයකි.",
            "sinhala_actions": "යාවත්කාලීන කරන්න.",
            "sources": [{"source_id": "cisa_kev", "name": "CISA", "url": "https://www.cisa.gov/kev/51001"}],
            "delivery_attempts": 1,
        },
        {
            "alert_id": "cancel-sec-2",
            "identifier": "CVE-2026-51002",
            "severity": "ORANGE",
            "threat": "Vendor B Issue",
            "what_happened": "Confirmed vulnerability.",
            "why_it_matters": "Impacts services.",
            "affected_systems": ["Vendor B 2.0"],
            "protective_actions": ["Patch Vendor B."],
            "confidence_status": "VERIFIED",
            "sinhala_explanation": "Vendor B පද්ධතියේ ආරක්ෂක දෝෂයකි.",
            "sinhala_actions": "යාවත්කාලීන කරන්න.",
            "sources": [{"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-51002"}],
            "delivery_attempts": 1,
        },
    ]

    cancellation = SecurityCancellation(180)

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def enqueue_security_alerts(self, _alerts):
            return {"enqueued": 0, "duplicates": 0, "updated": 0, "severity_escalated": 0}

        def claim_pending_security_alerts(self, limit=40):
            return [dict(a) for a in delivered_alerts]

        def release_pending_security_alerts(self, _ids):
            return 0

        def record_security_alert_progress(self, *_args, **_kwargs):
            return 1

        def finish_security_alert(self, _alert_id, **_kwargs):
            return "SENT"

        def get_security_alert_metrics(self):
            return {"pending": 0, "retry": 0, "sending": 0, "failed": 0}

    class FakeSession:
        headers = {}

        def get(self, url, **_kwargs):
            response = requests.Response()
            response.status_code = 200
            response.encoding = "utf-8"
            response._content = b'{"vulnerabilities": []}' if "cisa" in url or "nvd" in url else b"<feed/>"
            if "github.com" in url:
                response._content = b"[]"
            response._content_consumed = True
            return response

    class CancellingTelegram:
        def __init__(self):
            self.calls = 0

        def send_html_messages(self, _messages, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                cancellation.request("monitor_timeout")
            return [900 + self.calls]

    # Even if cancellation is requested after the first alert is sent,
    # run_cybersecurity_pipeline preserves source attempts and confirmed delivery.
    db = FakeDB()
    tg = CancellingTelegram()
    orig_init = main.SecurityMonitorService

    class TestService(orig_init):
        def __init__(self, database, telegram, **kwargs):
            super().__init__(database, telegram, session=FakeSession(), **kwargs)

    main_svc_backup = main.SecurityMonitorService
    main.SecurityMonitorService = TestService
    try:
        result = main.run_cybersecurity_pipeline(db, tg, cancellation=cancellation)
    finally:
        main.SecurityMonitorService = main_svc_backup

    metrics = result["metrics"]
    assert metrics["security_sources_attempted"] == 5
    assert metrics["security_alerts_delivered"] >= 1
    assert metrics["security_incidents_delivered"] >= 1
    assert metrics["security_telegram_message_parts_sent"] >= 1
    assert metrics["orange_alerts_delivered"] >= 1


def test_nvd_collector_extracts_affected_products_and_skips_bare_cve():
    class FakeDB:
        def get_state(self, _k, default=None):
            return default

    class FakeSession:
        headers = {}

        def get(self, _url, **_kwargs):
            response = requests.Response()
            response.status_code = 200
            response.encoding = "utf-8"
            response._content = json.dumps({
                "totalResults": 2,
                "vulnerabilities": [
                    {
                        "cve": {
                            "id": "CVE-2026-19180",
                            "descriptions": [{"lang": "en", "value": "Remote code execution in Acme Gateway 3.2 allows unauthenticated attackers to execute commands."}],
                            "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.4, "baseSeverity": "CRITICAL"}}]},
                            "configurations": [{"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:acme:gateway:3.2:*:*:*:*:*:*:*"}]}]}],
                            "published": "2026-12-24T01:00:00.000",
                            "lastModified": "2026-12-24T02:00:00.000",
                        }
                    },
                    {
                        "cve": {
                            "id": "CVE-2026-19181",
                            "descriptions": [{"lang": "en", "value": "TBD"}],
                            "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.8, "baseSeverity": "CRITICAL"}}]},
                        }
                    },
                ],
            }).encode("utf-8")
            response._content_consumed = True
            return response

    svc = SecurityMonitorService(FakeDB(), object(), session=FakeSession())
    now = utc_now()
    alerts = svc._collect_nvd(now - timedelta(hours=4), now)
    assert len(alerts) == 1
    assert alerts[0]["identifier"] == "CVE-2026-19180"
    assert "acme gateway 3.2" in alerts[0]["affected_systems"]
    assert "Remote code execution" in alerts[0]["threat"]
    assert "Remote Code Execution" in alerts[0]["sinhala_explanation"]


def test_sinhala_validation_rejects_false_active_exploitation_claim():
    from services.security_alert_renderer import BilingualAlertValidationError, format_security_alert

    alert = {
        "alert_id": "false-si-1",
        "identifier": "CVE-2026-77777",
        "severity": "ORANGE",
        "threat": "Sample Vulnerability",
        "what_happened": "Vulnerability details without confirmed exploitation.",
        "active_exploitation_verified": False,
        "cisa_known_exploited": False,
        "sinhala_explanation": "මෙම අවදානම දැනට සක්‍රීයව භාවිත කෙරේ.",
        "sources": [{"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-77777"}],
    }
    with pytest.raises(BilingualAlertValidationError, match="without evidence"):
        format_security_alert(alert)


def test_daily_digest_deduplicates_security_cves_and_states_no_confirmed_exploitation():
    from reports.daily_digest_formatter import format_daily_digest

    now = utc_now()
    article = {
        "article_id": "ai-1",
        "title": "AI Reasoning Update",
        "category": "AI",
        "notification_decision": "DIGEST",
        "english_summary": "A concise AI summary.",
        "sinhala_summary": "කෙටි සිංහල සාරාංශයකි.",
        "why_it_matters_en": "Useful AI development.",
        "why_it_matters_si": "ප්‍රයෝජනවත් AI වර්ධනයකි.",
        "url": "https://example.com/ai-1",
        "published_at": now - timedelta(hours=2),
    }
    events = [
        {
            "identifier": "CVE-2026-19180",
            "severity": "ORANGE",
            "threat": "CVE-2026-19180: Acme Gateway RCE",
            "what_happened": "Remote code execution flaw in Acme Gateway.",
            "affected_systems": ["acme gateway 3.2"],
            "sinhala_explanation": "Acme Gateway පද්ධතියේ RCE අවදානමකි.",
        },
        {
            "identifier": "CVE-2026-19180",
            "severity": "ORANGE",
            "threat": "CVE-2026-19180: Duplicate report",
            "what_happened": "Duplicate report.",
        },
    ]
    digest = format_daily_digest([article], now - timedelta(hours=24), now + timedelta(minutes=1), security_events=events)
    assert digest.text.count("CVE-2026-19180") == 1
    assert "No confirmed active exploitation was identified in the reviewed sources." in digest.text
    assert "Acme Gateway RCE" in digest.text
    assert "සිංහල:" in digest.text


def test_paginate_html_sections_splits_oversized_section_safely():
    from utils.telegram_utils import SAFE_MESSAGE_LIMIT, paginate_html_sections, telegram_text_length

    oversized_paragraphs = [
        f"<b>{i}. 🛡️ <a href=\"https://example.com/item-{i}\">Security Update {i}</a></b>\n"
        + ("සිංහල තොරතුරු සහ ආරක්ෂක පියවර විස්තරය. " * 12)
        for i in range(1, 22)
    ]
    oversized_section = "\n\n".join(oversized_paragraphs)
    assert telegram_text_length(oversized_section) > SAFE_MESSAGE_LIMIT

    messages = paginate_html_sections([oversized_section])
    assert len(messages) > 1
    assert all(telegram_text_length(msg) <= SAFE_MESSAGE_LIMIT for msg in messages)
    joined = "\n".join(messages)
    for i in range(1, 22):
        assert f"Security Update {i}" in joined
        assert f"https://example.com/item-{i}" in joined
    for msg in messages:
        assert msg.count("<b>") == msg.count("</b>")
        assert msg.count("<a ") == msg.count("</a>")


def test_security_alert_separates_verification_and_exploitation_status():
    from services.security_alert_renderer import format_security_alert

    alert = {
        "alert_id": "sep-status-1",
        "identifier": "CVE-2026-124095",
        "severity": "ORANGE",
        "threat": "CVE-2026-124095: Improper access control in Windows DNS",
        "what_happened": "Improper access control in Windows DNS allows an authorized attacker to perform spoofing over a network.",
        "affected_systems": ["Microsoft Windows DNS"],
        "cvss_score": 8.8,
        "cvss_severity": "HIGH",
        "confidence_status": "VERIFIED",
        "active_exploitation_verified": False,
        "cisa_known_exploited": False,
        "sinhala_explanation": "Windows DNS හි ප්‍රවේශ පාලන දුර්වලතාවයක් නිසා spoofing අවදානමක් ඇත.",
        "sources": [{"source_id": "nvd_cve", "name": "NVD", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-124095"}],
    }
    messages = format_security_alert(alert)
    assert len(messages) == 1
    rendered = messages[0]
    assert "VERIFICATION STATUS" in rendered
    assert "VERIFIED" in rendered
    assert "EXPLOITATION STATUS" in rendered
    assert "NO CONFIRMED EXPLOITATION IN REVIEWED SOURCES." in rendered
    assert "VERIFIED — Active exploitation" not in rendered


def test_asia_colombo_utc_conversion_and_recency_classification():
    from utils.date_utils import (
        classify_article_recency,
        colombo_date,
        compute_delay_metrics,
        freshness_tier,
        to_colombo,
    )

    # 2026-12-24T20:59:50+00:00 -> 2026-12-25 02:29:50+05:30 in Sri Lanka
    utc_ts = datetime(2026, 12, 24, 20, 59, 50, tzinfo=timezone.utc)
    local_ts = to_colombo(utc_ts)
    assert local_ts is not None
    assert local_ts.year == 2026 and local_ts.month == 12 and local_ts.day == 25
    assert local_ts.hour == 2 and local_ts.minute == 29 and local_ts.second == 50
    assert str(colombo_date(utc_ts)) == "2026-12-25"

    now_colombo_afternoon = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)  # 14:30 Asia/Colombo
    today_article = {"published_at": utc_ts}
    yesterday_article = {"published_at": datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)}
    updated_old_article = {
        "published_at": datetime(2026, 12, 23, 10, 0, 0, tzinfo=timezone.utc),
        "source_updated_at": datetime(2026, 12, 25, 4, 0, 0, tzinfo=timezone.utc),
    }
    undated_article = {"collected_at": now_colombo_afternoon}

    assert classify_article_recency(today_article, now=now_colombo_afternoon) == "NEWLY_PUBLISHED_TODAY"
    assert classify_article_recency(yesterday_article, now=now_colombo_afternoon) == "RECENT_24H"
    assert classify_article_recency(updated_old_article, now=now_colombo_afternoon) == "IMPORTANT_UPDATE"
    assert classify_article_recency(undated_article, now=now_colombo_afternoon) == "UNKNOWN"

    # Freshness tier ranks <1h before 12-24h before 24-48h
    assert freshness_tier({"published_at": now_colombo_afternoon - timedelta(minutes=20)}, now=now_colombo_afternoon) == 0
    assert freshness_tier({"published_at": now_colombo_afternoon - timedelta(hours=15)}, now=now_colombo_afternoon) == 4

    # Delay metrics compute exact minutes when timestamps exist and None when missing
    delays = compute_delay_metrics(
        {"published_at": datetime(2026, 12, 25, 3, 30, tzinfo=timezone.utc)},
        detected_at=datetime(2026, 12, 25, 3, 38, tzinfo=timezone.utc),
        delivered_at=datetime(2026, 12, 25, 3, 40, tzinfo=timezone.utc),
    )
    assert delays["publication_to_detection_minutes"] == 8.0
    assert delays["detection_to_delivery_minutes"] == 2.0
    assert delays["total_delay_minutes"] == 10.0
    missing_delays = compute_delay_metrics({}, delivered_at=now_colombo_afternoon)
    assert missing_delays["publication_to_detection_minutes"] is None
    assert missing_delays["total_delay_minutes"] is None


def test_candidate_order_prioritizes_todays_news_over_yesterday_news():
    # Today's article (published 2026-12-24T21:00Z = 2026-12-25 02:30 Asia/Colombo)
    # must rank ahead of yesterday's article even if both are within 48h.
    now = utc_now()
    today_art = {"published_at": now - timedelta(minutes=30), "source_tier": 2}
    yesterday_art = {"published_at": now - timedelta(hours=26), "source_tier": 1}
    assert main._candidate_order(today_art) < main._candidate_order(yesterday_art)


def test_source_health_persists_etag_and_last_modified_for_conditional_requests():
    from services.source_health_service import collect_all

    with pytest.MonkeyPatch.context() as mp:
        def fake_collect_feed(source, session=None):
            source["status_code"] = 200
            source["etag"] = '"etag-v2"'
            source["last_modified"] = "Sun, 27 Dec 2026 10:00:00 GMT"
            return []

        mp.setattr("services.source_health_service.collect_feed", fake_collect_feed)
        _articles, health = collect_all([
            {
                "source_id": "test_rss",
                "name": "Test RSS",
                "source_type": "rss",
                "source_url": "https://example.com/feed.xml",
            }
        ])
    assert len(health) == 1
    assert health[0]["etag"] == '"etag-v2"'
    assert health[0]["last_modified"] == "Sun, 27 Dec 2026 10:00:00 GMT"


def test_consecutive_zero_fresh_news_runs_and_source_diagnostics(monkeypatch):
    now = utc_now()
    stale_article = {
        "article_id": "stale-ai-1",
        "title": "Old AI Paper",
        "url": "https://example.com/old-ai",
        "normalized_url": "https://example.com/old-ai",
        "source_id": "ai_rss",
        "publisher": "AI RSS",
        "category": "AI",
        "published_at": now - timedelta(hours=120),
        "description": "Old archive item.",
    }

    class FakeDB:
        def __init__(self):
            self.state = {"consecutive_zero_fresh_news_runs": 2}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def record_source_health(self, _record):
            return None

        def sync_source_registry(self, _sources):
            return None

        def known_article_urls(self, *_args, **_kwargs):
            return set()

        def get_recent_digest_articles(self, **_kwargs):
            return []

        def enqueue_articles(self, articles):
            return {"enqueued": len(articles), "duplicates": 0, "rejected": 0}

    monkeypatch.setattr(
        main,
        "collect_all",
        lambda *_a, **_kw: ([dict(stale_article)], [{"source_id": "ai_rss", "ok": True, "count": 1}]),
    )
    monkeypatch.setattr(main, "collect_arxiv", lambda *_a, **_kw: [])
    monkeypatch.setattr(main, "collect_google_news", lambda *_a, **_kw: [])
    monkeypatch.setattr(main, "collect_releases", lambda *_a, **_kw: [])

    settings = SimpleNamespace(
        enable_arxiv_collection=False,
        enable_google_news_collection=False,
        github_token="",
        news_digest_candidate_max_count=10,
        max_article_age_hours=48,
        max_articles_per_run=8,
        news_queue_max_retries=5,
    )
    db = FakeDB()
    selected, _ = main.collect_news({}, settings, db)
    assert selected == []
    assert db.get_state("consecutive_zero_fresh_news_runs") == 3
    diag = db.get_state("last_collection_source_diagnostics")["ai_rss"]
    assert diag["total_fetched"] == 1
    assert diag["stale_entries"] == 1
    assert diag["fresh_entries"] == 0


def test_science_and_research_category_and_astronomy_precedence():
    from services.category_service import infer_primary_category, normalize_category

    assert normalize_category("science & research") == "Science & Research"
    assert infer_primary_category(
        "Peer-reviewed CRISPR genetics study reveals new DNA repair mechanism",
        "University researchers published the experimental findings in Nature.",
    ) == "Science & Research"
    assert infer_primary_category(
        "Space telescope discovers new exoplanet in nearby galaxy",
        "Astronomers published peer-reviewed astrophysics observations.",
    ) == "Astronomy & Space"

    msg = format_breaking_news({
        "title": "New Room-Temperature Superconductor Materials Study",
        "category": "Science & Research",
        "publisher": "Nature",
        "published_at": utc_now(),
        "original_url": "https://example.com/science-1",
        "english_summary": "A peer-reviewed materials science experiment reported new findings.",
        "sinhala_summary": "නව විද්‍යාත්මක පර්යේෂණ ප්‍රතිඵලයක් ප්‍රකාශයට පත් කර ඇත.",
        "why_it_matters_en": "Advances materials research.",
        "why_it_matters_si": "ද්‍රව්‍ය විද්‍යා පර්යේෂණ ඉදිරියට ගෙන යයි.",
    })
    assert "🔬 Science &amp; Research" in msg[0]


def test_cybersecurity_risk_assessment_and_non_cve_attack_classification():
    from services.security_monitor_service import (
        assess_cybersecurity_risk,
        classify_cyberattack_incident,
    )

    cvss_only = {
        "cvss_score": 9.8,
        "active_exploitation_verified": False,
        "cisa_known_exploited": False,
        "sources": [{"source_id": "nvd_cve", "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-99999"}],
    }
    risk = assess_cybersecurity_risk(cvss_only)
    assert risk["operational_urgency"] != "CRITICAL"

    ransomware_incident = {
        "threat": "Major Healthcare Ransomware Attack Disrupts Hospital Systems",
        "what_happened": "Confirmed ransomware attack encrypted hospital records.",
        "confidence_status": "VERIFIED",
        "incident_confirmed": True,
        "sources": [{"source_id": "cert_cc", "url": "https://www.kb.cert.org/vuls/id/123"}],
    }
    classified = classify_cyberattack_incident(ransomware_incident)
    assert classified["attack_type"] == "ransomware"
    assert classified["incident_status"] == "CONFIRMED_INCIDENT"
    assert classified["requires_cve"] is False

    unverified_claim = {
        "threat": "Unconfirmed breach claim on forum",
        "what_happened": "Anonymous post alleges data breach.",
        "confidence_status": "UNCONFIRMED",
        "sources": [],
    }
    assert classify_cyberattack_incident(unverified_claim)["incident_status"] == "UNVERIFIED"


def test_rss_collector_bounds_large_archive_feeds_newest_first(monkeypatch):
    from collectors.rss_collector import collect_feed

    monkeypatch.setattr("collectors.rss_collector.validate_public_http_url", lambda _url: None)

    entries_xml = "".join(
        f"""
        <item>
            <title>Article {i}</title>
            <link>https://example.com/post-{i}</link>
            <pubDate>Mon, {1 + (i % 27):02d} Dec 2026 10:00:00 GMT</pubDate>
            <description>Summary {i}</description>
        </item>
        """
        for i in range(150)
    )
    rss_xml = f"<rss version='2.0'><channel><title>Big Feed</title>{entries_xml}</channel></rss>".encode("utf-8")

    class FakeResp:
        status_code = 200
        headers = {}
        content = rss_xml

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, *_args, **_kwargs):
            return FakeResp()

    results = collect_feed(
        {
            "source_id": "big_feed",
            "name": "Big Feed",
            "source_url": "https://example.com/rss.xml",
            "max_entries": 20,
        },
        session=FakeSession(),
    )
    assert len(results) == 20
    dates = [item["published_at"] for item in results]
    assert dates == sorted(dates, reverse=True)


def test_arxiv_maps_science_categories_to_science_and_research():
    from collectors.arxiv_collector import parse_arxiv

    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>http://arxiv.org/abs/2612.00001</id>
        <published>2026-12-27T10:00:00Z</published>
        <updated>2026-12-27T10:00:00Z</updated>
        <title>Novel Protein Folding Mechanism</title>
        <summary>Experimental molecular biology study.</summary>
        <category term="q-bio.BM" />
        <link rel="alternate" href="https://arxiv.org/abs/2612.00001" />
      </entry>
    </feed>
    """
    papers = parse_arxiv(xml)
    assert len(papers) == 1
    assert papers[0]["category"] == "Science & Research"
    assert papers[0]["peer_reviewed"] is False


def test_space_com_and_the_register_fresh_articles_qualify_and_security_terminal_state():
    now = utc_now()
    candidates = [
        {
            "article_id": "space-1",
            "title": "NASA Artemis rocket launch preparations enter final stage",
            "description": "Astronauts and mission engineers complete spacecraft checks.",
            "url": "https://www.space.com/artemis-launch-prep",
            "original_url": "https://www.space.com/artemis-launch-prep",
            "publisher": "Space.com",
            "category": "Astronomy & Space",
            "published_at": now - timedelta(hours=3),
        },
        {
            "article_id": "reg-1",
            "title": "Cloudflare outage disrupts European server traffic",
            "description": "Engineers trace the network outage to a firmware update.",
            "url": "https://www.theregister.com/2026/12/27/cloudflare_outage/",
            "original_url": "https://www.theregister.com/2026/12/27/cloudflare_outage/",
            "publisher": "The Register",
            "category": "Technology",
            "published_at": now - timedelta(hours=2),
        },
    ]
    qualified, decision_counts, by_category = main._screen_general_candidates(
        candidates,
        digest_max_count=50,
        max_age_hours=48,
    )
    assert len(qualified) == 2
    assert by_category["Astronomy & Space"] == 1
    assert by_category["Technology"] == 1
    assert decision_counts["SKIP"] == 0

    # Historical security_alerts_failed=14 must NOT make current run DELIVERY_FAILURE
    # when security_alert_delivery_failures=0 and 2 alerts were delivered.
    status = main._security_pipeline_status(
        security_error=None,
        security_status="partial_failure",
        delivered=2,
        failed_alerts=0,
        source_failed=1,
    )
    assert status == "PARTIAL_SUCCESS"


def test_general_news_fallback_selects_bounded_recent_articles_and_enforces_cooldown():
    now = utc_now()
    fallback_ai = {
        "article_id": "fb-ai-1",
        "title": "Major AI Benchmark Release",
        "description": "Large language model evaluation published 72 hours ago.",
        "url": "https://example.com/fb-ai-1",
        "original_url": "https://example.com/fb-ai-1",
        "category": "AI",
        "source_tier": 1,
        "published_at": now - timedelta(hours=72),
        "english_summary": "A major AI benchmark was published.",
        "sinhala_summary": "වැදගත් AI ඇගයීමක් ප්‍රකාශයට පත් කර ඇත.",
        "why_it_matters_en": "Establishes new model baselines.",
        "why_it_matters_si": "නව මිනුම් දඬු ස්ථාපිත කරයි.",
    }
    fallback_tech = {
        "article_id": "fb-tech-1",
        "title": "Open Source Database Engine 4.0 Released",
        "description": "Software engineering release with distributed storage improvements.",
        "url": "https://example.com/fb-tech-1",
        "original_url": "https://example.com/fb-tech-1",
        "category": "Technology",
        "source_tier": 1,
        "published_at": now - timedelta(hours=96),
    }

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

    settings = SimpleNamespace(
        max_article_age_hours=48,
        general_news_fallback_enabled=True,
        general_news_fallback_max_age_hours=168,
        general_news_fallback_max_articles_per_run=2,
        general_news_fallback_max_articles_per_category=1,
        general_news_fallback_cooldown_hours=24,
    )
    db = FakeDB()
    chosen = main.select_general_news_fallback(
        [fallback_ai, fallback_tech],
        db=db,
        settings=settings,
        already_selected=[],
        now=now,
    )
    assert len(chosen) == 2
    assert all(item["news_type"] == "RECENT_IMPORTANT_FALLBACK" for item in chosen)

    # Cooldown prevents immediate repeat fallback in the same categories
    chosen_again = main.select_general_news_fallback(
        [fallback_ai, fallback_tech],
        db=db,
        settings=settings,
        already_selected=[],
        now=now + timedelta(minutes=15),
    )
    assert chosen_again == []

    # Telegram formatting clearly labels fallback news without breaking news wording
    rendered = format_breaking_news(chosen[0])[0]
    assert "IMPORTANT RECENT DEVELOPMENT" in rendered
    assert "RECENT IMPORTANT FALLBACK" in rendered
    assert "Originally Published:" in rendered


def test_collect_cyberattack_news_feeds_discovers_non_cve_ransomware_incident():
    from services.security_monitor_service import collect_cyberattack_news_feeds

    now_rfc = utc_now().strftime("%a, %d %b %Y %H:%M:%S GMT")
    rss_bytes = f"""<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Security Feed</title>
      <item>
        <title>Major Ransomware Attack Disrupts Regional Healthcare Network</title>
        <link>https://www.bleepingcomputer.com/news/security/healthcare-ransomware/</link>
        <pubDate>{now_rfc}</pubDate>
        <description>A confirmed ransomware attack encrypted hospital systems.</description>
      </item>
    </channel></rss>""".encode("utf-8")

    class FakeResponse:
        status_code = 200
        content = rss_bytes

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, *_args, **_kwargs):
            return FakeResponse()

    items = collect_cyberattack_news_feeds(session=FakeSession(), max_age_hours=48)
    assert len(items) >= 1
    assert items[0]["attack_type"] == "ransomware"
    assert items[0]["requires_cve"] is False


def test_claim_queued_articles_preserves_fallback_items_up_to_168_hours():
    from services.mongodb_service import MongoDBService

    class FakeCollection:
        def __init__(self):
            self.update_many_calls = []
            self.claim_queries = []

        def update_many(self, query, update):
            self.update_many_calls.append((query, update))

        def update_one(self, *_args, **_kwargs):
            return None

        def find_one_and_update(self, query, update, **_kwargs):
            self.claim_queries.append(query)
            return {
                "article_id": "fb-claim-1",
                "url": "https://example.com/fb-claim-1",
                "category": "AI",
                "news_type": "RECENT_IMPORTANT_FALLBACK",
            }

    class FakeDB:
        def __getitem__(self, _col):
            return FakeCollection()

    class FakeClient:
        def __init__(self):
            self.admin = SimpleNamespace(command=lambda _cmd: {"ok": 1})

        def __getitem__(self, _name):
            return FakeDB()

    svc = MongoDBService("", "test", client=FakeClient())
    svc.article_queue = FakeCollection()
    now = utc_now()
    claimed = svc.claim_queued_articles(
        1,
        now=now,
        max_article_age_hours=48,
        fallback_max_age_hours=168,
    )
    assert len(claimed) == 1
    assert claimed[0]["article_id"] == "fb-claim-1"
    stale_nor = svc.article_queue.update_many_calls[0][0]["$and"][1]["$nor"][0]
    assert "$or" in stale_nor
    assert stale_nor["$or"][1]["$and"][0] == {"news_type": "RECENT_IMPORTANT_FALLBACK"}


def test_run_general_news_pipeline_processes_fallback_article_without_marking_stale(monkeypatch):
    now = utc_now()
    fallback_article = {
        "article_id": "fb-proc-1",
        "title": "Major Robotics Breakthrough",
        "url": "https://example.com/fb-proc-1",
        "normalized_url": "https://example.com/fb-proc-1",
        "category": "Automation & Robotics",
        "news_type": "RECENT_IMPORTANT_FALLBACK",
        "published_at": now - timedelta(hours=72),
        "description": "Engineers demonstrated a new autonomous robotic assembly system in production.",
        "content": "Engineers demonstrated a new autonomous robotic assembly system in production with verified benchmarks.",
        "processing_attempts": 1,
    }
    saved = {}
    persisted_notifications = []

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def is_gemini_circuit_open(self):
            return False

        def claim_queued_articles(self, *_args, **_kwargs):
            return [dict(fallback_article)]

        def finish_queued_article(self, *_args, **_kwargs):
            return "PROCESSED"

        def find_existing_article(self, _art):
            return None

        def find_similar_articles(self, _art):
            return []

        def save_article(self, art):
            doc = dict(art)
            saved[art["article_id"]] = doc
            return doc, True

        def persist_immediate_notification(self, art):
            nid = f"immediate:{art['article_id']}"
            persisted_notifications.append(nid)
            return {"notification_id": nid, "category": art["category"]}, True

        def get_pending_notification_count(self):
            return len(persisted_notifications)

        def record_source_health(self, _rec):
            return None

    class FakeGemini:
        def get_metrics(self):
            return {"operations": 1, "successes": 1, "failures": 0}

        def analyze_general_news(self, _art, verification_status):
            payload = _valid_general_gemini_payload(
                title="Major Robotics Breakthrough",
                category="Automation & Robotics",
                delivery_decision="SEND_NOW",
            )
            payload["verification_status"] = verification_status
            return payload

    monkeypatch.setattr(main, "collect_news", lambda *_a, **_kw: ([], []))
    monkeypatch.setattr(main, "extract_article", lambda url, **_kw: {"content": fallback_article["content"], "content_status": "full"})
    monkeypatch.setattr(main, "verification_status", lambda _art: "SINGLE_SOURCE")
    monkeypatch.setattr(main, "GeminiService", lambda *_a, **_kw: FakeGemini())

    settings = SimpleNamespace(
        gemini_api_key="k",
        gemini_model="gemini-3.5-flash-lite",
        gemini_max_attempts=3,
        gemini_retry_base_delay_seconds=1.0,
        gemini_retry_max_delay_seconds=8.0,
        gemini_max_concurrency=2,
        gemini_request_timeout_ms=20000,
        max_articles_per_run=12,
        max_article_age_hours=48,
        general_news_fallback_max_age_hours=168,
        news_queue_lease_seconds=900,
        news_queue_max_retries=5,
    )
    res = main.run_general_news_pipeline({}, settings, FakeDB(), None, "exec-fb-proc")
    assert res["articles_processing_succeeded"] == 1
    assert res["classification_counts"]["SEND_NOW"] == 1
    assert persisted_notifications == ["immediate:fb-proc-1"]
    assert saved["fb-proc-1"]["news_type"] == "RECENT_IMPORTANT_FALLBACK"


def test_fallback_boundary_ages_60h_167h_accepted_169h_rejected():
    now = utc_now()
    candidates = [
        {
            "article_id": "fb-60h",
            "title": "New AI Model Architecture Study",
            "description": "AI researchers publish new transformer benchmark.",
            "url": "https://example.com/fb-60h",
            "category": "AI",
            "source_tier": 1,
            "published_at": now - timedelta(hours=60),
        },
        {
            "article_id": "fb-167h",
            "title": "Major Exoplanet Discovery by Space Telescope",
            "description": "Astronomers observe a temperate exoplanet.",
            "url": "https://example.com/fb-167h",
            "category": "Astronomy & Space",
            "source_tier": 1,
            "published_at": now - timedelta(hours=167),
        },
        {
            "article_id": "fb-169h",
            "title": "Expired Robotics Framework Release",
            "description": "Robotics engineers released a software package.",
            "url": "https://example.com/fb-169h",
            "category": "Automation & Robotics",
            "source_tier": 1,
            "published_at": now - timedelta(hours=169),
        },
    ]

    class FakeDB:
        def __init__(self):
            self.state = {}

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

    settings = SimpleNamespace(
        max_article_age_hours=48,
        general_news_fallback_enabled=True,
        general_news_fallback_max_age_hours=168,
        general_news_fallback_max_articles_per_run=2,
        general_news_fallback_max_articles_per_category=1,
        general_news_fallback_cooldown_hours=24,
    )
    db = FakeDB()
    selected = main.select_general_news_fallback(
        candidates,
        db=db,
        settings=settings,
        already_selected=[],
        now=now,
        execution_id="exec-fb-bounds",
    )
    assert [item["article_id"] for item in selected] == ["fb-60h", "fb-167h"]
    fb_metrics = db.get_state("last_collection_fallback_metrics")
    assert fb_metrics["fallback_candidates_examined"] == 3
    assert fb_metrics["fallback_candidates_eligible"] == 2
    assert fb_metrics["fallback_candidates_selected"] == 2
    assert fb_metrics["fallback_rejection_reasons"]["outside_fallback_window"] == 1


def test_freshness_first_bands_and_configurable_168h_defaults(monkeypatch):
    from config.settings import Settings
    from utils.date_utils import evaluate_freshness_band

    monkeypatch.setenv("MONGODB_URI", "mongodb://example")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "123")
    monkeypatch.delenv("MAX_ARTICLE_AGE_HOURS", raising=False)
    monkeypatch.delenv("FRESH_NEWS_PRIORITY_HOURS", raising=False)
    monkeypatch.delenv("NORMAL_NEWS_PRIORITY_HOURS", raising=False)
    monkeypatch.delenv("IMPORTANT_NEWS_MAX_AGE_HOURS", raising=False)
    settings = Settings.from_env()
    assert settings.max_article_age_hours == 168
    assert settings.fresh_news_priority_hours == 24
    assert settings.normal_news_priority_hours == 48
    assert settings.important_news_max_age_hours == 168
    assert settings.enable_freshness_priority is True
    assert settings.enable_important_news_fallback is True

    now = utc_now()
    expected = [
        (2, "0_24h_priority"),
        (12, "0_24h_priority"),
        (24, "0_24h_priority"),
        (36, "24_48h_normal"),
        (48, "24_48h_normal"),
        (60, "48_72h_extended"),
        (72, "48_72h_extended"),
        (120, "72_168h_high_value"),
        (167, "72_168h_high_value"),
        (169, "over_168h_stale"),
    ]
    for hours, expected_band in expected:
        band, _age = evaluate_freshness_band({"published_at": now - timedelta(hours=hours)}, now=now)
        assert band == expected_band

    # Freshness-first ranking orders 2h < 36h < 60h < 120h
    a2 = {"published_at": now - timedelta(hours=2), "source_tier": 2}
    a36 = {"published_at": now - timedelta(hours=36), "source_tier": 1}
    a60 = {"published_at": now - timedelta(hours=60), "source_tier": 1}
    a120 = {"published_at": now - timedelta(hours=120), "source_tier": 1}
    assert main._candidate_order(a2) < main._candidate_order(a36) < main._candidate_order(a60) < main._candidate_order(a120)

    # Science & Research preprint labeling
    preprint_msg = format_breaking_news({
        "title": "Experimental Quantum Biology Preprint",
        "category": "Science & Research",
        "publisher": "arXiv",
        "peer_reviewed": False,
        "published_at": now - timedelta(hours=4),
        "original_url": "https://arxiv.org/abs/2612.99999",
        "english_summary": "A preprint reports preliminary quantum biology measurements.",
        "sinhala_summary": "ප්‍රාථමික විද්‍යාත්මක පර්යේෂණ පෙර-ප්‍රකාශනයක් නිකුත් කර ඇත.",
        "why_it_matters_en": "Suggests new experimental directions.",
        "why_it_matters_si": "නව පර්යේෂණ මාර්ග පෙන්වා දෙයි.",
    })[0]
    assert "Preprint / preliminary report (not yet peer-reviewed)" in preprint_msg


def test_category_selection_is_round_robin_across_available_categories(monkeypatch):
    from main import _select_diverse_candidates

    articles = [
        {
            "title": f"AI model release {i}",
            "category": "AI",
            "publisher": "AI Publisher",
            "published_at": "2026-12-27T10:00:00Z",
        }
        for i in range(4)
    ] + [
        {
            "title": f"Scientific study {i}",
            "category": "Science & Research",
            "publisher": "Science Publisher",
            "published_at": "2026-12-27T10:00:00Z",
        }
        for i in range(4)
    ]

    selected = _select_diverse_candidates(articles, 4)
    selected_categories = [item["category"] for item in selected]

    assert selected_categories.count("AI") == 2
    assert selected_categories.count("Science & Research") == 2


def test_rss_source_limit_can_be_bounded_by_environment(monkeypatch):
    from collectors.rss_collector import collect_feed

    monkeypatch.setattr("collectors.rss_collector.validate_public_http_url", lambda _url: None)
    monkeypatch.setenv("RSS_SOURCE_MAX_ENTRIES", "2")
    rss_xml = """
    <rss version="2.0"><channel><title>Test</title>
      <item><title>Newest</title><link>https://example.com/newest</link><pubDate>Mon, 27 Dec 2026 11:00:00 GMT</pubDate></item>
      <item><title>Middle</title><link>https://example.com/middle</link><pubDate>Mon, 27 Dec 2026 10:00:00 GMT</pubDate></item>
      <item><title>Oldest</title><link>https://example.com/oldest</link><pubDate>Mon, 27 Dec 2026 09:00:00 GMT</pubDate></item>
    </channel></rss>
    """.encode("utf-8")

    class FakeResponse:
        status_code = 200
        headers = {}
        content = rss_xml

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, *_args, **_kwargs):
            return FakeResponse()

    results = collect_feed(
        {
            "source_id": "limited",
            "name": "Limited",
            "source_url": "https://example.com/rss.xml",
        },
        session=FakeSession(),
    )

    assert len(results) == 2
    assert [item["title"] for item in results] == ["Newest", "Middle"]


def test_source_category_recovers_generic_but_relevant_article():
    from services.category_service import infer_primary_category

    assert infer_primary_category(
        "New platform release",
        "The company published its latest platform update.",
        "",
        "Technology",
    ) == "Technology"


def test_source_category_does_not_override_conflicting_subject():
    from services.category_service import infer_primary_category

    assert infer_primary_category(
        "Astronomers detect a distant exoplanet",
        "A telescope observed an exoplanet in a nearby stellar system.",
        "",
        "Technology",
    ) == "Astronomy & Space"


def test_freshness_reference_prefers_meaningful_source_update():
    from utils.date_utils import freshness_reference

    published = datetime(2026, 12, 20, tzinfo=timezone.utc)
    updated = datetime(2026, 12, 27, tzinfo=timezone.utc)
    reference, reference_type = freshness_reference({
        "published_at": published,
        "source_updated_at": updated,
    })

    assert reference == updated
    assert reference_type == "source_update"


def test_general_pipeline_status_exposes_actionable_terminal_states():
    assert main._general_pipeline_status(
        general_error=None,
        general_status="success",
        delivered=0,
        processed=0,
        processing_failed=0,
        notification_failed=0,
        source_failed=0,
        candidates_claimed=0,
        newly_selected=0,
    ) == "NO_FRESH_ARTICLES"

    assert main._general_pipeline_status(
        general_error=None,
        general_status="partial_failure",
        delivered=0,
        processed=0,
        processing_failed=0,
        notification_failed=0,
        source_failed=1,
        candidates_claimed=0,
        newly_selected=0,
    ) == "COLLECTION_PARTIAL_FAILURE"

    assert main._general_pipeline_status(
        general_error=None,
        general_status="success",
        delivered=1,
        processed=1,
        processing_failed=0,
        notification_failed=0,
        source_failed=1,
        candidates_claimed=1,
        newly_selected=1,
    ) == "PARTIAL_SUCCESS"


def test_security_pipeline_status_preserves_delivered_success_with_failed_source():
    assert main._security_pipeline_status(
        security_error=None,
        security_status="partial_failure",
        delivered=2,
        failed_alerts=0,
        source_failed=1,
    ) == "PARTIAL_SUCCESS"

    assert main._security_pipeline_status(
        security_error=None,
        security_status="partial_failure",
        delivered=0,
        failed_alerts=0,
        source_failed=1,
    ) == "COLLECTION_PARTIAL_FAILURE"


def test_astronomy_sources_registered_and_verified():
    import yaml

    with open("config/sources.yaml", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)

    astro_sources = {
        s["name"]: s
        for s in data["sources"]
        if s.get("category") == "Astronomy & Space" and s.get("enabled")
    }
    expected = {
        "Space.com",
        "SpaceNews",
        "Universe Today",
        "NASA Breaking News",
        "NASA JPL News",
        "ESA Space Science",
        "Phys.org Space & Astronomy",
        "Sky & Telescope",
        "EarthSky",
    }
    assert expected.issubset(astro_sources.keys())
    for name in expected:
        assert astro_sources[name]["verification_status"] == "VERIFIED"
    assert "astro-ph" in data["arxiv"]["categories"]


def test_astronomy_subdomain_classification_and_boundaries():
    from services.category_service import infer_primary_category

    assert (
        infer_primary_category(
            title="James Webb Space Telescope detects water vapor on exoplanet",
            description="Astronomers report new spectroscopy from JWST.",
        )
        == "Astronomy & Space"
    )
    assert (
        infer_primary_category(
            title="Euclid observatory maps dark matter and dark energy across distant galaxies",
            description="ESA cosmology mission releases new deep-field survey.",
        )
        == "Astronomy & Space"
    )
    assert (
        infer_primary_category(
            title="Neutron star merger triggers gravitational waves and gamma-ray burst",
            description="Astrophysics observatories confirm kilonova signal.",
        )
        == "Astronomy & Space"
    )
    assert (
        infer_primary_category(
            title="JAXA and NASA lunar mission prepares Europa and Mars rover instruments",
            description="Planetary science teams test lander payload.",
        )
        == "Astronomy & Space"
    )
    assert (
        infer_primary_category(
            title="Starlink satellite terminal CVE-2026-12345 RCE vulnerability exploited",
            description="Attackers exploit zero-day firmware flaw in ground terminals.",
        )
        != "Astronomy & Space"
    )
    assert (
        infer_primary_category(
            title="NASA releases open-source cloud software tool for enterprise developers",
            description="New API framework and developer platform.",
        )
        == "Technology"
    )


def test_astronomy_telegram_formatter_banner_and_bilingual_fields():
    from services.telegram_formatters import format_breaking_news

    parts = format_breaking_news(
        {
            "title": "Webb Confirms Atmosphere Around Rocky Exoplanet",
            "category": "Astronomy & Space",
            "publisher": "NASA JPL News",
            "mission": "James Webb Space Telescope",
            "peer_reviewed": True,
            "published_at": "2026-12-20T10:00:00+00:00",
            "english_summary": "JWST detected atmospheric carbon gases on a rocky exoplanet.",
            "sinhala_summary": "ජේම්ස් වෙබ් දුරේක්ෂය පාෂාණමය බාහිර ග්‍රහලෝකයක වායුගෝලයක් හඳුනා ගත්තේය.",
            "url": "https://www.jpl.nasa.gov/news/webb-exoplanet-atmosphere",
        }
    )
    msg = "\n".join(parts)
    assert "🌌 <b>NEXORA AI | ASTRONOMY &amp; SPACE</b>" in msg
    assert "🔭 <b>Source / Mission:</b> James Webb Space Telescope" in msg
    assert "🔬 <b>Research Status:</b> Peer-reviewed research" in msg
    assert "JWST detected atmospheric carbon gases" in msg
    assert "ජේම්ස් වෙබ් දුරේක්ෂය" in msg


def test_astronomy_feed_304_and_failure_isolation(monkeypatch):
    from collectors import rss_collector

    class _Resp304:
        status_code = 304
        headers = {}
        text = ""

        def raise_for_status(self):
            return None

    class _FakeSession:
        def get(self, *args, **kwargs):
            return _Resp304()

    monkeypatch.setattr(rss_collector, "validate_public_http_url", lambda url, **kwargs: url)
    entries = rss_collector.collect_feed(
        {
            "name": "NASA News Releases",
            "category": "Astronomy & Space",
            "source_url": "https://www.nasa.gov/news-release/feed/",
            "source_tier": 1,
        },
        session=_FakeSession(),
    )
    assert entries == []

    def _mock_collect_feed(source, **kwargs):
        if source["name"] == "Broken Astro Feed":
            raise ValueError("timeout")
        return [
            {
                "title": "New Exoplanet Discovered by TESS",
                "url": "https://example.org/tess-exoplanet",
                "category": "Astronomy & Space",
                "source_name": source["name"],
            }
        ]

    monkeypatch.setattr(rss_collector, "collect_feed", _mock_collect_feed)
    broken_health = rss_collector.source_health(
        {"name": "Broken Astro Feed", "category": "Astronomy & Space", "source_url": "https://bad.example/rss"}
    )
    healthy_health = rss_collector.source_health(
        {"name": "EarthSky", "category": "Astronomy & Space", "source_url": "https://earthsky.org/feed/"}
    )
    assert broken_health["ok"] is False
    assert broken_health["count"] == 0
    assert "timeout" in str(broken_health["error"])
    assert healthy_health["ok"] is True
    assert healthy_health["count"] == 1


def test_quantum_research_and_satellite_software_category_boundaries():
    from services.category_service import infer_primary_category

    assert (
        infer_primary_category(
            title="Quantum computing research achieves fault-tolerant qubit entanglement",
            description="Peer-reviewed physics experiment reduces quantum error rates.",
        )
        == "Science & Research"
    )
    assert (
        infer_primary_category(
            title="Satellite imagery software announcement targets enterprise mapping",
            description="New commercial satellite data platform adds cloud API analytics.",
        )
        == "Technology"
    )


def test_source_health_no_new_articles_and_failed_states(monkeypatch):
    from services import source_health_service

    def _mock_collect_feed(source):
        if source["name"] == "Empty Feed":
            return []
        if source["name"] == "Broken Feed":
            raise ValueError("HTTP 503")
        return [{"title": "Fresh Story", "published_at": None}]

    monkeypatch.setattr(source_health_service, "collect_feed", _mock_collect_feed)
    articles, health = source_health_service.collect_all(
        [
            {"name": "Empty Feed", "category": "Astronomy & Space", "source_url": "https://a.example/rss", "source_type": "rss"},
            {"name": "Broken Feed", "category": "Technology", "source_url": "https://b.example/rss", "source_type": "rss"},
            {"name": "Good Feed", "category": "AI", "source_url": "https://c.example/rss", "source_type": "rss"},
        ]
    )
    assert len(articles) == 1
    by_name = {item["source_name"]: item for item in health}
    assert by_name["Empty Feed"]["ok"] is True
    assert by_name["Empty Feed"]["health_state"] == "NO_NEW_ARTICLES"
    assert by_name["Broken Feed"]["ok"] is False
    assert by_name["Broken Feed"]["health_state"] == "FAILED"
    assert by_name["Good Feed"]["ok"] is True
    assert by_name["Good Feed"]["health_state"] == "HEALTHY"


def test_gemini_transient_quota_metric_and_circuit_threshold_7bd2c66f(monkeypatch):
    from services.gemini_service import GeminiService

    monkeypatch.setattr("services.gemini_service.time.sleep", lambda *_args, **_kwargs: None)

    class _RateLimitError(Exception):
        def __init__(self, msg: str):
            super().__init__(msg)
            self.code = 429
            self.status = "RESOURCE_EXHAUSTED"
            self.message = msg

    class _Server503Error(Exception):
        def __init__(self):
            super().__init__("Service unavailable")
            self.code = 503
            self.status = "UNAVAILABLE"
            self.message = "Service unavailable"

    class _Breaker:
        def __init__(self):
            self.calls = []
            self.resets = 0

        def is_gemini_circuit_open(self):
            return False

        def record_gemini_failure(self, **kwargs):
            self.calls.append(kwargs)

        def reset_gemini_circuit(self):
            self.resets += 1

    breaker = _Breaker()
    svc = GeminiService(
        api_key="test-key",
        model="gemini-3.5-flash-lite",
        max_attempts=2,
        retry_base_delay_seconds=0.1,
        retry_max_delay_seconds=0.2,
        client=object(),
        circuit_breaker=breaker,
    )

    attempts = {"n": 0}

    def _transient_quota_then_ok():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _RateLimitError("Quota exceeded for quota metric 'GenerateRequestsPerMinute'")
        return "ok"

    assert svc._request("transient-quota", _transient_quota_then_ok) == "ok"
    assert breaker.resets == 1

    with pytest.raises(RuntimeError, match="quota exhausted"):
        svc._request(
            "hard-quota",
            lambda: (_ for _ in ()).throw(_RateLimitError("FreeTier requests per day exceeded")),
        )
    assert breaker.calls[-1] == {"threshold": 1, "cooldown_seconds": 1800}

    with pytest.raises(RuntimeError, match="temporary Gemini service failure"):
        svc._request(
            "server-503",
            lambda: (_ for _ in ()).throw(_Server503Error()),
        )
    assert breaker.calls[-1] == {"threshold": 6, "cooldown_seconds": 180}


def test_github_advisories_dict_error_raises_structured_value_error():
    from services.security_monitor_service import SecurityMonitorService

    svc = SecurityMonitorService.__new__(SecurityMonitorService)
    svc.cancellation = type("_Cancel", (), {"check": lambda self: None})()
    svc._get_json = lambda *_args, **_kwargs: {"message": "API rate limit exceeded"}

    with pytest.raises(ValueError, match="GitHub Advisory API error: API rate limit exceeded"):
        svc._collect_github_advisories(datetime(2026, 12, 29, tzinfo=timezone.utc))


def test_science_and_research_sources_and_arxiv_categories_expanded():
    import yaml

    with open("config/sources.yaml", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)

    science_sources = {
        s["name"]: s
        for s in data["sources"]
        if s.get("category") == "Science & Research" and s.get("enabled")
    }
    expected = {
        "Nature News",
        "ScienceDaily Top Science",
        "Phys.org Latest Science",
        "Science Magazine News",
        "MIT News Science",
    }
    assert expected.issubset(science_sources.keys())
    for name in expected:
        assert science_sources[name]["verification_status"] == "VERIFIED"
    assert "q-bio" in data["arxiv"]["categories"]
    assert "physics" in data["arxiv"]["categories"]


def test_fallback_rejection_populates_missing_article_id():
    from types import SimpleNamespace

    class _FakeDB:
        def get_state(self, _key, default=None):
            return default

        def set_state(self, _key, _value):
            return None

    settings = SimpleNamespace(
        general_news_fallback_enabled=True,
        max_article_age_hours=48,
        general_news_fallback_max_age_hours=168,
        general_news_fallback_max_articles_per_run=2,
        general_news_fallback_max_articles_per_category=1,
        general_news_fallback_cooldown_hours=24,
    )
    candidate = {
        "title": "New Semiconductor Node Architecture Announced",
        "description": "Chipmaker details 2nm hardware processor.",
        "url": "https://example.com/2nm-chip",
        "published_at": datetime(2026, 12, 20, tzinfo=timezone.utc),
    }
    main.select_general_news_fallback(
        [candidate],
        db=_FakeDB(),
        settings=settings,
        already_selected=[],
        now=datetime(2026, 12, 30, tzinfo=timezone.utc),
        execution_id="test-exec",
    )
    assert candidate.get("article_id")


def test_science_ecology_and_biodiversity_classification_92b9707d():
    from services.category_service import infer_primary_category

    assert (
        infer_primary_category(
            title="Beetles, spiders and flies, oh my. Scientists find 2,000 critter species sharing our homes",
            description="Biodiversity and entomology researchers catalog indoor insect ecosystems.",
        )
        == "Science & Research"
    )


def test_nvd_pagination_bounded_to_three_pages():
    from services.security_monitor_service import SecurityMonitorService

    svc = SecurityMonitorService.__new__(SecurityMonitorService)
    svc.cancellation = type("_Cancel", (), {"check": lambda self: None, "wait": lambda self, _s: None})()
    calls = {"n": 0}

    def _fake_get_json(_url, _params=None):
        calls["n"] += 1
        return {
            "totalResults": 20000,
            "vulnerabilities": [],
        }

    svc._get_json = _fake_get_json
    now = datetime(2026, 12, 30, tzinfo=timezone.utc)
    alerts = svc._collect_nvd(now - timedelta(hours=24), now)
    assert alerts == []
    assert calls["n"] == 1  # empty page stops immediately

    calls["n"] = 0

    def _fake_nonempty_pages(_url, _params=None):
        calls["n"] += 1
        return {
            "totalResults": 20000,
            "vulnerabilities": [{"cve": {"id": f"CVE-2026-{1000 + calls['n']}", "descriptions": [], "metrics": {}}}],
        }

    svc._get_json = _fake_nonempty_pages
    svc._collect_nvd(now - timedelta(hours=24), now)
    assert calls["n"] == 3


def test_science_conservation_and_soil_carbon_classification_2d711268():
    from services.category_service import infer_primary_category

    assert (
        infer_primary_category(
            title="Wildlife conservation study tracks genetic recovery in endangered mammals",
            description="Zoology researchers publish multi-year conservation biology findings.",
        )
        == "Science & Research"
    )
    assert (
        infer_primary_category(
            title="Soil organic carbon sequestration measured across temperate grasslands",
            description="Peer-reviewed environmental science and soil science experiment.",
        )
        == "Science & Research"
    )


def test_security_cancellation_reconciles_source_metrics(monkeypatch):
    from services.security_monitor_service import SecurityCancellation, SecurityPipelineCancelled

    class _CancelledService:
        def __init__(self, *_args, **_kwargs):
            self.request_metrics = {"source_request_count": 5}
            self.source_metrics = {
                "cisa_kev": {"ok": True},
                "nvd_cve": {"ok": True},
                "cert_cc": {"ok": True},
                "slcert": {"ok": False, "error": "SSLError"},
                "github_advisories": {"ok": True},
            }
            self.progress_metrics = {
                "security_sources_attempted": 3,
                "security_sources_failed": 0,
            }

        def run(self):
            raise SecurityPipelineCancelled("deadline_exceeded")

    monkeypatch.setattr(main, "SecurityMonitorService", _CancelledService)
    result = main.run_cybersecurity_pipeline(
        db=object(),
        telegram=object(),
        cancellation=SecurityCancellation(10),
    )
    assert result["status"] == "cancelled"
    assert result["metrics"]["security_sources_attempted"] == 5
    assert result["metrics"]["security_sources_failed"] == 1


def test_enqueue_security_alerts_batches_find_and_bulk_write():
    from services.mongodb_service import MongoDBService

    class _FakeBulkCollection:
        def __init__(self):
            self.find_calls = 0
            self.find_one_calls = 0
            self.bulk_write_calls = 0
            self.update_one_calls = 0
            self.docs = {
                "a1": {
                    "alert_id": "a1",
                    "severity": "ORANGE",
                    "delivery_status": "SENT",
                    "sent_at": datetime.now(timezone.utc),
                    "sources": [{"url": "https://example.com/1"}],
                }
            }

        def find(self, query):
            self.find_calls += 1
            ids = set(query["alert_id"]["$in"])
            return [doc for aid, doc in self.docs.items() if aid in ids]

        def find_one(self, query):
            self.find_one_calls += 1
            return self.docs.get(query.get("alert_id"))

        def bulk_write(self, ops, ordered=False):
            self.bulk_write_calls += 1
            assert len(ops) == 1
            assert ordered is False

        def update_one(self, _filter, update, upsert=False):
            self.update_one_calls += 1
            if upsert:
                return type("_Res", (), {"upserted_id": "new_id"})()
            return type("_Res", (), {"upserted_id": None})()

    db = MongoDBService.__new__(MongoDBService)
    db.security_alerts = _FakeBulkCollection()

    result = db.enqueue_security_alerts(
        [
            {
                "alert_id": "a1",
                "identifier": "CVE-2026-0001",
                "severity": "ORANGE",
                "sources": [{"url": "https://example.com/1"}],
            },
            {
                "alert_id": "a2",
                "identifier": "CVE-2026-0002",
                "severity": "RED",
                "sources": [{"url": "https://example.com/2"}],
            },
        ]
    )
    assert result["duplicates"] == 1
    assert result["enqueued"] == 1
    assert db.security_alerts.find_calls == 1
    assert db.security_alerts.find_one_calls == 0
    assert db.security_alerts.bulk_write_calls == 1
    assert db.security_alerts.update_one_calls == 1


def test_science_and_research_all_six_subfields():
    from services.category_service import infer_primary_category

    samples = [
        ("New microbiology and immunology study uncovers gut bacteria mechanism", "Cell biology experiment."),
        ("Marine ecosystems and forest biodiversity survey tracks endangered species", "Ecology research."),
        ("Experimental physics team advances fusion energy and materials science", "Superconductor research."),
        ("Biomedical research accelerates vaccine research and drug discovery", "Clinical trial findings."),
        ("Seismology and volcanology study maps deep oceanography fault", "Geology and paleontology evidence."),
        ("Archaeology and anthropology researchers date ancient settlement", "Peer-reviewed study."),
    ]
    for title, description in samples:
        assert infer_primary_category(title=title, description=description) == "Science & Research"


def test_claim_pending_security_alerts_expires_obsolete_non_red_backlog():
    from services.mongodb_service import MongoDBService

    now = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
    stale_time = now - timedelta(days=20)
    fresh_time = now - timedelta(days=1)

    class _FakeAlertCollection:
        def __init__(self):
            self.docs = [
                {
                    "alert_id": "old-orange",
                    "severity": "ORANGE",
                    "delivery_status": "PENDING",
                    "created_at": stale_time,
                    "delivery_attempts": 0,
                },
                {
                    "alert_id": "old-red",
                    "severity": "RED",
                    "delivery_status": "PENDING",
                    "created_at": stale_time,
                    "delivery_attempts": 0,
                },
                {
                    "alert_id": "fresh-orange",
                    "severity": "ORANGE",
                    "delivery_status": "PENDING",
                    "created_at": fresh_time,
                    "delivery_attempts": 0,
                },
            ]
            self.update_many_calls = []

        def update_many(self, filt, update):
            self.update_many_calls.append((filt, update))
            # Apply expiration simulation for the obsolete non-RED filter
            if "$set" in update and update["$set"].get("delivery_status") == "EXPIRED":
                for doc in self.docs:
                    if (
                        doc["delivery_status"] in {"PENDING", "RETRY"}
                        and doc["severity"] != "RED"
                        and doc["created_at"] < now - timedelta(days=14)
                    ):
                        doc["delivery_status"] = "EXPIRED"
                        doc["expired_reason"] = update["$set"]["expired_reason"]

        def find_one_and_update(self, *_args, **_kwargs):
            for doc in self.docs:
                if doc["delivery_status"] in {"PENDING", "RETRY"}:
                    doc["delivery_status"] = "SENDING"
                    return dict(doc)
            return None

        def count_documents(self, filt):
            status = filt.get("delivery_status")
            if isinstance(status, str):
                return sum(1 for d in self.docs if d["delivery_status"] == status)
            if isinstance(filt.get("$and"), list) and filt["$and"] == [{"delivery_status": "EXPIRED"}]:
                return sum(1 for d in self.docs if d["delivery_status"] == "EXPIRED")
            return 0

    db = MongoDBService.__new__(MongoDBService)
    db.security_alerts = _FakeAlertCollection()

    claimed = db.claim_pending_security_alerts(limit=10, now=now, max_pending_age_days=14)
    claimed_ids = {item["alert_id"] for item in claimed}
    assert claimed_ids == {"old-red", "fresh-orange"}
    old_orange = next(d for d in db.security_alerts.docs if d["alert_id"] == "old-orange")
    assert old_orange["delivery_status"] == "EXPIRED"
    assert "14d" in old_orange["expired_reason"]
    metrics = db.get_security_alert_metrics(now=now)
    assert metrics["expired"] == 1


def test_ceremonial_political_press_release_downgraded_from_send_now():
    from services.general_news_classifier import classify_general_news

    result = classify_general_news(
        {
            "title": "NASA Applauds President Trump Signing Bipartisan 2026 Authorization Act",
            "category": "Astronomy & Space",
            "description": "NASA leadership issued a statement following the signing of the bipartisan 2026 authorization act.",
            "freshness_status": "fresh",
        },
        gemini_decision="SEND_NOW",
    )
    assert result["decision"] == "DIGEST"
    assert result["reason"] == "ceremonial_political_announcement"


def test_cyberattack_news_all_categories_gemini_enrichment_and_telegram_rendering():
    from services.security_alert_renderer import format_security_alert
    from services.security_monitor_service import (
        SECURITY_NEWS_SOURCES,
        classify_cyberattack_incident,
        classify_security_event,
        collect_cyberattack_news_feeds,
    )

    source_ids = {s["source_id"] for s in SECURITY_NEWS_SOURCES}
    assert {
        "cisa_advisories",
        "bleepingcomputer",
        "the_record",
        "securityweek",
        "the_hacker_news",
        "microsoft_security",
        "google_security",
    }.issubset(source_ids)

    assert classify_cyberattack_incident(
        {
            "threat": "Hospital power grid hit by critical infrastructure cyberattack",
            "sources": [{"source_id": "the_record", "url": "https://therecord.media/hospital"}],
        }
    )["attack_type"] == "critical_infrastructure"
    assert classify_cyberattack_incident(
        {
            "threat": "State-sponsored APT espionage campaign targets government ministry",
            "sources": [{"source_id": "bleepingcomputer", "url": "https://www.bleepingcomputer.com/apt"}],
        }
    )["attack_type"] == "government_cyberattack"

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Security</title>
      <item>
        <title>LockBit Ransomware Disrupts Major Regional Hospital Network</title>
        <link>https://www.bleepingcomputer.com/news/security/lockbit-hospital/</link>
        <description>Ransomware encrypted hospital systems and delayed patient care.</description>
        <pubDate>Fri, 01 Jan 2027 10:00:00 +0000</pubDate>
      </item>
    </channel></rss>""".encode("utf-8")

    class _FakeResp:
        content = rss_xml

        def raise_for_status(self):
            return None

    class _FakeSession:
        def get(self, url, **_kwargs):
            if "bleepingcomputer.com" in url:
                return _FakeResp()
            raise RuntimeError("offline")

    class _FakeGemini:
        def analyze_security_incident(self, **_kwargs):
            return {
                "what_happened": "LockBit ransomware encrypted clinical systems at a regional hospital network.",
                "why_it_matters": "Healthcare operations and patient scheduling were disrupted.",
                "sinhala_explanation": "LockBit ransomware ප්‍රහාරයකින් රෝහල් ජාලයක පද්ධති අක්‍රිය වී ඇත.",
                "affected_systems": ["Regional Hospital Network"],
                "protective_actions": ["Isolate affected hosts and verify offline backups."],
            }

    items = collect_cyberattack_news_feeds(
        session=_FakeSession(),
        max_age_hours=48,
        gemini_service=_FakeGemini(),
    )
    assert len(items) == 1
    item = items[0]
    assert item["attack_type"] == "ransomware"
    assert item["attack_type_label"] == "Ransomware Attack"
    assert item["affected_systems"] == ["Regional Hospital Network"]
    assert classify_security_event(item) == "ORANGE"
    item["severity"] = "ORANGE"
    rendered = "\n".join(format_security_alert(item))
    assert "THREAT TYPE:" in rendered
    assert "Ransomware Attack" in rendered
    assert "Regional Hospital Network" in rendered
    assert "LockBit ransomware" in rendered
