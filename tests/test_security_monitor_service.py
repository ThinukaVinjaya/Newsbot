from datetime import datetime, timezone

import requests
import pytest

from services.security_monitor_service import (
    CISA_KEV_URL,
    SRI_LANKA_CERT_URL,
    SECURITY_SOURCES,
    SecurityCancellation,
    SecurityPipelineCancelled,
    SecurityMonitorService,
    classify_security_event,
)


NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)


def test_security_http_retries_transient_status_with_source_timeout(monkeypatch):
    class Response:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.headers = {"Retry-After": "1"}
            self.payload = payload or {"vulnerabilities": []}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(
                    f"HTTP {self.status_code}",
                    response=self,
                )

        def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.responses = [Response(503), Response(200)]
            self.calls = []
            self.headers = {}

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return self.responses.pop(0)

    database = FakeDatabase()
    session = Session()
    service = SecurityMonitorService(database, object(), session=session)
    monkeypatch.setattr("services.security_monitor_service.time.sleep", lambda _delay: None)

    assert service._get_json(CISA_KEV_URL) == {"vulnerabilities": []}
    assert len(session.calls) == 2
    assert all(call[1]["timeout"] == (5, 20) for call in session.calls)


def test_security_http_does_not_retry_or_bypass_tls_validation(monkeypatch):
    class Session:
        def __init__(self):
            self.calls = 0
            self.headers = {}

        def get(self, *_args, **_kwargs):
            self.calls += 1
            raise requests.exceptions.SSLError("certificate validation failed")

    session = Session()
    service = SecurityMonitorService(FakeDatabase(), object(), session=session)
    monkeypatch.setattr("services.security_monitor_service.time.sleep", lambda _delay: None)

    with pytest.raises(requests.exceptions.SSLError):
        service._get_json(CISA_KEV_URL)
    assert session.calls == 1


@pytest.mark.parametrize(
    "exception",
    [requests.ConnectTimeout("connect timed out"), requests.ReadTimeout("read timed out")],
)
def test_security_http_connection_and_read_timeouts_are_explicit(
    monkeypatch,
    exception,
):
    class Session:
        headers = {}

        def __init__(self):
            self.kwargs = None

        def get(self, _url, **kwargs):
            self.kwargs = kwargs
            raise exception

    monkeypatch.setattr(
        "services.security_monitor_service.SECURITY_REQUEST_MAX_ATTEMPTS",
        1,
    )
    session = Session()
    service = SecurityMonitorService(FakeDatabase(), object(), session=session)

    with pytest.raises(type(exception)):
        service._get_json(CISA_KEV_URL)

    assert session.kwargs["timeout"] == (5, 20)
    assert session.kwargs["stream"] is True
    assert service.request_metrics["source_timeout_count"] == 1
    assert service.request_metrics["source_request_attempt_count"] == 1


def test_slcert_connection_failure_records_timeout_and_sanitized_attempt_metrics(
    monkeypatch,
):
    class Session:
        headers = {}

        def __init__(self):
            self.kwargs = []

        def get(self, _url, **kwargs):
            self.kwargs.append(kwargs)
            raise requests.ConnectionError("do not persist raw exception text")

    monkeypatch.setattr(
        "services.security_monitor_service.SECURITY_REQUEST_MAX_ATTEMPTS",
        2,
    )
    session = Session()
    service = SecurityMonitorService(FakeDatabase(), object(), session=session)
    service.cancellation.wait = lambda _delay: None

    with pytest.raises(requests.ConnectionError):
        service._get_text(SRI_LANKA_CERT_URL)

    assert len(session.kwargs) == 2
    assert all(call["timeout"] == (4, 12) for call in session.kwargs)
    assert service.request_metrics["source_request_attempts_by_source"][
        "slcert"
    ] == 2
    reason = service.request_metrics["source_failure_reasons_by_source"]["slcert"]
    assert "ConnectionError" in reason
    assert "do not persist raw exception text" not in reason


def test_slcert_dns_timeout_is_retried_without_disabling_tls(monkeypatch):
    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            return None

        def json(self):
            return {"alerts": []}

    service = SecurityMonitorService(FakeDatabase(), object())
    calls = []

    def pinned_response(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise TimeoutError("DNS resolution timed out")
        return Response()

    monkeypatch.setattr(service, "_get_pinned_response", pinned_response)
    service.cancellation.wait = lambda _delay: None

    assert service._get_json(SRI_LANKA_CERT_URL) == {"alerts": []}
    assert len(calls) == 2
    assert service.request_metrics["source_request_attempts_by_source"][
        "slcert"
    ] == 2
    assert service.request_metrics["source_timeout_count"] == 0


def test_security_retry_budget_ends_before_attempt_limit(monkeypatch):
    class Session:
        headers = {}

        def __init__(self):
            self.calls = 0

        def get(self, *_args, **_kwargs):
            self.calls += 1
            raise requests.ConnectionError("network unavailable")

    monkeypatch.setattr(
        "services.security_monitor_service.SECURITY_REQUEST_MAX_DURATION_SECONDS",
        0.02,
    )
    session = Session()
    service = SecurityMonitorService(FakeDatabase(), object(), session=session)

    with pytest.raises(requests.Timeout, match="deadline exceeded"):
        service._get_json(CISA_KEV_URL)

    assert session.calls == 1
    assert service.request_metrics["source_timeout_count"] == 1


def test_security_pinned_http_uses_bounded_tls_verified_connect_and_read_timeouts(
    monkeypatch,
):
    class RawResponse:
        status = 200
        headers = {"Content-Type": "application/json"}
        reason = "OK"

        def stream(self, _chunk_size, decode_content=True):
            assert decode_content is True
            yield b'{"vulnerabilities": []}'

        def close(self):
            pass

    calls = {}

    class Pool:
        def __init__(self, **kwargs):
            calls["pool"] = kwargs

        def urlopen(self, _method, _path, **kwargs):
            calls["request"] = kwargs
            return RawResponse()

        def close(self):
            pass

    monkeypatch.setattr(
        "services.security_monitor_service._resolve_public_ip",
        lambda _url, **_kwargs: (
            "https",
            "www.cisa.gov",
            443,
            "93.184.216.34",
        ),
    )
    monkeypatch.setattr(
        "services.security_monitor_service.urllib3.HTTPSConnectionPool",
        Pool,
    )
    service = SecurityMonitorService(FakeDatabase(), object())

    response = service._get_pinned_response(
        CISA_KEV_URL,
        {"User-Agent": "NewsbotSecurityMonitor/1.0"},
        (5, 20),
        service.cancellation.deadline_monotonic,
    )

    assert response.status_code == 200
    assert response.json() == {"vulnerabilities": []}
    assert calls["pool"]["host"] == "93.184.216.34"
    assert calls["pool"]["assert_hostname"] == "www.cisa.gov"
    assert calls["pool"]["cert_reqs"] == "CERT_REQUIRED"
    assert calls["request"]["timeout"].connect_timeout == 5
    assert calls["request"]["timeout"].read_timeout == 20
    assert calls["request"]["retries"] is False


def test_slcert_links_are_checked_without_repeated_dns_lookups(monkeypatch):
    service = SecurityMonitorService(FakeDatabase(), object())
    monkeypatch.setattr(
        service,
        "_get_text",
        lambda _url: """<html><article><time datetime="2026-12-18T12:00:00Z"></time>
        <a href="/alerts/CVE-2026-12345">CVE-2026-12345 official alert</a>
        <a href="https://attacker.example/CVE-2026-67890">CVE-2026-67890</a>
        </article></html>""",
    )
    monkeypatch.setattr(
        "services.security_monitor_service._resolve_public_ip",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Article links must not trigger DNS lookups")
        ),
    )

    alerts = service._collect_slcert(
        datetime(2026, 12, 17, tzinfo=timezone.utc)
    )

    assert len(alerts) == 1
    assert alerts[0]["sources"][0]["url"] == (
        "https://www.slcert.gov.lk/alerts/CVE-2026-12345"
    )


def test_cancelled_security_pipeline_stops_before_source_or_state_mutation():
    database = FakeDatabase()
    cancellation = SecurityCancellation(60)
    cancellation.request("test")
    service = SecurityMonitorService(
        database,
        object(),
        cancellation=cancellation,
    )

    with pytest.raises(SecurityPipelineCancelled, match="test"):
        service.run()

    assert database.health == []
    assert database.state == {}


def test_github_token_and_api_headers_are_scoped_to_github_host():
    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

    class Session:
        headers = {}

        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    session = Session()
    service = SecurityMonitorService(
        FakeDatabase(),
        object(),
        session=session,
        github_token="test-token",
    )

    service._get_response("https://api.github.com/advisories")
    service._get_response(CISA_KEV_URL)

    github_headers = session.calls[0][1]["headers"]
    assert github_headers == {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": "Bearer test-token",
    }
    assert "headers" not in session.calls[1][1]
    assert "Authorization" not in session.headers


def test_github_rate_limit_reset_is_capped_by_retry_budget(monkeypatch):
    class Response:
        headers = {"X-RateLimit-Reset": "120"}

    monkeypatch.setattr("services.security_monitor_service.time.time", lambda: 100)
    monkeypatch.setattr(
        "services.security_monitor_service.random.uniform",
        lambda _minimum, _maximum: 1.0,
    )

    assert SecurityMonitorService._retry_delay(1, Response()) == 4


def test_security_retry_uses_bounded_exponential_jitter(monkeypatch):
    observed = []
    monkeypatch.setattr(
        "services.security_monitor_service.random.uniform",
        lambda low, high: observed.append((low, high)) or 1.1,
    )

    delay = SecurityMonitorService._retry_delay(3)

    assert delay == 2.2
    assert observed == [(0.8, 1.2)]


class FakeDatabase:
    def __init__(self):
        self.state = {}
        self.health = []
        self.alerts = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value

    def record_source_health(self, record):
        self.health.append(record)

    def enqueue_security_alerts(self, alerts):
        enqueued = duplicates = red = orange = 0
        for alert in alerts:
            if alert["alert_id"] in self.alerts:
                duplicates += 1
                continue
            self.alerts[alert["alert_id"]] = alert
            enqueued += 1
            red += alert["severity"] == "RED"
            orange += alert["severity"] == "ORANGE"
        return {
            "enqueued": enqueued,
            "duplicates": duplicates,
            "red": red,
            "orange": orange,
        }

    def claim_pending_security_alerts(self, limit):
        assert limit > 0
        return []

    def get_security_alert_metrics(self):
        return {"pending": 0, "sending": 0, "retry": 0, "failed": 0}

    def record_security_alert_progress(self, alert_ids, **kwargs):
        assert alert_ids
        return len(alert_ids)


def test_cvss_alone_never_produces_red_and_cisa_kev_is_orange():
    assert classify_security_event(
        {
            "cvss_score": 10.0,
            "sources": [
                {"source_id": "nvd_cve", "url": "https://nvd.nist.gov/record"}
            ],
        }
    ) == "ORANGE"
    assert classify_security_event(
        {
            "cisa_known_exploited": True,
            "sources": [
                {
                    "source_id": "cisa_kev",
                    "url": "https://www.cisa.gov/kev",
                }
            ],
        }
    ) == "ORANGE"
    assert classify_security_event(
        {
            "cvss_score": 10.0,
            "active_exploitation_verified": True,
            "active_exploitation_source_id": "nvd_cve",
            "sources": [
                {"source_id": "nvd_cve", "url": "https://nvd.nist.gov/record"}
            ],
        }
    ) == "ORANGE"


def test_red_requires_verified_active_exploitation_and_official_evidence():
    assert classify_security_event(
        {
            "active_exploitation_verified": True,
            "active_exploitation_source_id": "cisa",
            "sources": [{
                "source_id": "cisa",
                "url": "https://www.cisa.gov/advisory",
            }],
        }
    ) == "RED"
    assert classify_security_event(
        {
            "active_exploitation_verified": True,
            "active_exploitation_source_id": "cisa",
            "sources": [{"source_id": "nvd_cve", "url": "https://nvd.nist.gov"}],
        }
    ) == "BLUE"


def test_certcc_active_exploitation_wording_can_raise_red_but_negation_cannot():
    from services.security_monitor_service import _explicit_active_exploitation

    assert _explicit_active_exploitation(
        "The vulnerability is actively exploited in the wild."
    )
    assert not _explicit_active_exploitation(
        "The vulnerability is not known to be actively exploited."
    )
    assert not _explicit_active_exploitation(
        "There are no reports of it being actively exploited."
    )


def test_verified_certcc_active_exploitation_generates_red_alert(monkeypatch):
    database = FakeDatabase()
    service = SecurityMonitorService(database, object())
    feed = """<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>CVE-2026-12345 advisory</title>
        <link href="https://www.kb.cert.org/vuls/id/12345"/>
        <updated>2026-12-18T13:00:00Z</updated>
        <summary>The vulnerability is actively exploited in the wild.</summary>
      </entry>
    </feed>"""

    def get_feed(url):
        assert url.endswith("/atomfeed/")
        return feed

    monkeypatch.setattr(
        service,
        "_get_text",
        get_feed,
    )

    alert = service._persist(service._collect_cert_cc(NOW)[0])

    assert alert["severity"] == "RED"
    assert alert["active_exploitation_source_id"] == "cert_cc"
    assert alert["detection_time"] == "2026-12-18 13:00 UTC"


def test_green_requires_verified_resolution_evidence():
    assert classify_security_event(
        {
            "resolved_verified": True,
            "what_changed": "The vendor confirms the fix is deployed.",
            "sources": [
                {
                    "source_id": "cisa_kev",
                    "url": "https://www.cisa.gov/advisories/example",
                }
            ],
        }
    ) == "GREEN"


def test_cisa_kev_event_contains_verified_scope_and_bilingual_guidance(monkeypatch):
    database = FakeDatabase()
    service = SecurityMonitorService(database, object())

    def get_cisa_kev(url):
        assert url.endswith("known_exploited_vulnerabilities.json")
        return {
            "vulnerabilities": [
                {
                    "cveID": "CVE-2026-12345",
                    "dateAdded": "2026-12-18",
                    "vendorProject": "Vendor",
                    "product": "Product",
                    "requiredAction": "Apply the vendor patch.",
                    "dueDate": "2026-12-25",
                }
            ]
        }

    monkeypatch.setattr(
        service,
        "_get_json",
        get_cisa_kev,
    )

    alerts = service._collect_cisa_kev(NOW)

    assert len(alerts) == 1
    alert = service._persist(alerts[0])
    assert alert["severity"] == "ORANGE"
    assert "ongoing" in alert["what_happened"]
    assert alert["affected_systems"] == ["Vendor Product"]
    assert alert["protective_actions"] == ["Apply the vendor patch."]
    assert any(ord(character) > 127 for character in alert["sinhala_explanation"])
    assert any(ord(character) > 127 for character in alert["sinhala_actions"])
    assert alert["confidence_status"] == "CORROBORATED"
    assert "NIST" in alert["confidence_basis"]
    assert alert["published_at"].tzinfo == timezone.utc
    assert alert["sources"][0]["url"].startswith("https://")


def test_persist_keeps_source_dates_utc_aware():
    service = SecurityMonitorService(FakeDatabase(), object())
    published = datetime(2026, 12, 18, 8, tzinfo=timezone.utc)
    updated = datetime(2026, 12, 18, 11, tzinfo=timezone.utc)

    alert = service._persist({
        "source_id": "nvd_cve",
        "identifier": "CVE-2026-12345",
        "threat": "CVE-2026-12345",
        "sources": [{
            "source_id": "nvd_cve",
            "name": "NIST NVD",
            "url": "https://nvd.nist.gov/vuln/detail/CVE-2026-12345",
        }],
        "published_at": published,
        "source_updated_at": updated,
    })

    assert alert["published_at"] == published
    assert alert["source_updated_at"] == updated
    assert alert["confidence_status"] == "VERIFIED"
    assert alert["resolution_status"] == "NOT_CONFIRMED_RESOLVED"


def test_security_sources_record_outage_and_recover_on_next_run(monkeypatch):
    database = FakeDatabase()
    service = SecurityMonitorService(database, object())
    original = service._collect_cisa_kev
    calls = 0

    def recover(cursor):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise requests.Timeout("source timeout")
        return original(cursor)

    monkeypatch.setattr(service, "_collect_cisa_kev", recover)
    def no_alerts(*args):
        assert args
        return []

    def empty_response(url, params=None):
        if url.endswith("/cves/2.0"):
            assert params["startIndex"] == 0
            return {"vulnerabilities": []}
        if url.endswith("known_exploited_vulnerabilities.json"):
            return {"vulnerabilities": []}
        return []

    monkeypatch.setattr(service, "_collect_nvd", no_alerts)
    monkeypatch.setattr(service, "_collect_cert_cc", no_alerts)
    monkeypatch.setattr(service, "_collect_slcert", no_alerts)
    monkeypatch.setattr(service, "_collect_github_advisories", no_alerts)
    monkeypatch.setattr(service, "_get_json", empty_response)
    monkeypatch.setattr(
        service,
        "_get_text",
        lambda url: f"<html><body>{url}</body></html>",
    )

    first = service.run()
    assert database.get_state("security_source_cursor:cisa_kev") is None
    second = service.run()

    cisa_health = [
        item for item in database.health if item["source_id"] == "cisa_kev"
    ]
    assert first["security_sources_failed"] == 1
    assert second["security_sources_failed"] == 0
    assert [item["ok"] for item in cisa_health] == [False, True]
    assert isinstance(database.get_state("security_source_cursor:cisa_kev"), datetime)
    assert len(SECURITY_SOURCES) == 5


def test_one_run_sends_one_consolidated_message_with_two_maximum_events():
    class Database(FakeDatabase):
        def claim_pending_security_alerts(self, limit):
            assert limit == 40
            alerts = []
            for index in range(40):
                alerts.append({
                    "alert_id": f"alert-{index}",
                    "severity": "RED" if index == 0 else "BLUE",
                    "threat": f"Threat {index}",
                    "what_happened": "Verified security development.",
                    "why_it_matters": "Systems may require defensive review.",
                    "confidence": "OFFICIAL",
                    "active_exploitation_verified": index == 0,
                    "active_exploitation_source_id": "cisa" if index == 0 else None,
                    "detection_time": "2026-12-18 12:00 UTC",
                    "sinhala_explanation": "නිල මූලාශ්‍රයේ ආරක්ෂක තොරතුරු.",
                    "sinhala_actions": "නිල උපදෙස් අනුගමනය කරන්න.",
                    "sources": [{
                        "name": "CISA",
                        "source_id": "cisa",
                        "url": "https://www.cisa.gov/advisories/example",
                    }],
                    "affected_systems": ["Example product"],
                    "protective_actions": ["Review the official advisory."],
                    "delivery_attempts": 1,
                })
            return alerts

        def release_pending_security_alerts(self, alert_ids):
            assert len(alert_ids) == 38

        def finish_security_alert(self, alert_id, **kwargs):
            assert kwargs["succeeded"] is True

    sent = []

    class Telegram:
        def send_html_messages(self, messages, **_kwargs):
            sent.extend(messages)
            return [100 + len(sent)]

    result = SecurityMonitorService(Database(), Telegram())._deliver_pending()

    assert len(sent) >= 1
    assert result["sent"] == 1
    assert result["selected"] == 2
    assert result["retained"] == 38


def test_security_alert_delivery_is_independent_of_gemini_and_retries_telegram():
    class Database(FakeDatabase):
        def __init__(self):
            super().__init__()
            self.finished = []

        def claim_pending_security_alerts(self, limit):
            assert limit == 40
            return [{
                "alert_id": "alert-1",
                "severity": "RED",
                "threat": "Verified incident",
                "what_happened": "Official source confirms active exploitation.",
                "why_it_matters": "Affected services need mitigation.",
                "confidence": "OFFICIAL",
                "active_exploitation_verified": True,
                "active_exploitation_source_id": "cisa",
                "detection_time": "2026-12-18 12:00 UTC",
                "protective_actions": ["Apply the official mitigation."],
                "english_actions": "Apply the official mitigation.",
                "sinhala_actions": "නිල ආරක්ෂක උපදෙස් අනුගමනය කරන්න.",
                "sinhala_explanation": "නිල මූලාශ්‍රය සක්‍රීය ප්‍රහාරයක් තහවුරු කරයි.",
                "sources": [{
                    "name": "CISA",
                    "source_id": "cisa",
                    "url": "https://www.cisa.gov/advisories/example",
                }],
                "delivery_attempts": 2,
            }]

        def finish_security_alert(self, alert_id, **kwargs):
            self.finished.append((alert_id, kwargs))

    class Telegram:
        def send_html_messages(self, messages, **_kwargs):
            assert messages
            raise RuntimeError("Telegram unavailable")

    database = Database()
    service = SecurityMonitorService(database, Telegram())

    result = service._deliver_pending()

    assert result["sent"] == 0
    assert result["failed"] == 1
    assert result["incidents_failed"] == 1
    assert result["parts_sent"] == 0
    assert result["selected"] == 1
    assert result["retained"] == 0
    assert database.finished == [
        (
            "alert-1",
            {
                "succeeded": False,
                "attempts": 2,
                "error": "RuntimeError",
            },
        )
    ]


def test_partial_multipart_delivery_resumes_without_resending_sent_parts(monkeypatch):
    monkeypatch.setattr(
        "services.security_monitor_service.format_security_alert",
        lambda _alert: ["Part 1 advisory", "Part 2 advisory"],
    )
    alert = {
        "alert_id": "alert-long",
        "incident_fingerprint": "incident-long-12345678",
        "identifier": "CVE-2026-12345",
        "severity": "BLUE",
        "threat": "Long advisory",
        "what_happened": "Verified source details. " * 1200,
        "why_it_matters": "Review affected systems.",
        "confidence_status": "VERIFIED",
        "confidence_basis": "Official advisory.",
        "sinhala_explanation": "නිල උපදේශනයේ තොරතුරු පරීක්ෂා කරන්න.",
        "sinhala_actions": "නිල උපදෙස් අනුගමනය කරන්න.",
        "sources": [{
            "name": "Official source",
            "source_id": "cisa",
            "url": "https://www.cisa.gov/advisories/example",
        }],
        "delivery_attempts": 0,
        "delivery_status": "PENDING",
    }

    class Database(FakeDatabase):
        def __init__(self):
            super().__init__()
            self.alert = dict(alert)

        def claim_pending_security_alerts(self, limit):
            assert limit == 40
            self.alert["delivery_status"] = "SENDING"
            self.alert["delivery_attempts"] += 1
            return [dict(self.alert)]

        def record_security_alert_progress(
            self,
            alert_ids,
            *,
            batch_id,
            next_part_index,
            total_parts,
            message_ids,
        ):
            assert alert_ids == [self.alert["alert_id"]]
            self.alert.update({
                "delivery_batch_id": batch_id,
                "delivery_part_index": next_part_index,
                "delivery_parts_total": total_parts,
                "delivery_message_ids": list(message_ids),
            })
            return 1

        def finish_security_alert(self, alert_id, **kwargs):
            assert alert_id == self.alert["alert_id"]
            self.alert["delivery_status"] = (
                "SENT" if kwargs["succeeded"] else "RETRY"
            )

        def get_security_alert_metrics(self):
            status = self.alert["delivery_status"].lower()
            return {status: 1}

    class Telegram:
        def __init__(self):
            self.calls = 0
            self.sent = []

        def send_html_messages(self, messages, **_kwargs):
            assert len(messages) == 1
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("temporary Telegram error")
            self.sent.append(messages[0])
            return [700 + len(self.sent)]

    database = Database()
    telegram = Telegram()
    service = SecurityMonitorService(database, telegram)

    first = service._deliver_pending()
    first_part = telegram.sent[0]
    assert first["failed"] == 1
    assert first["parts_sent"] == 1
    assert database.alert["delivery_part_index"] == 1
    assert database.alert["delivery_message_ids"] == [701]

    second = service._deliver_pending()

    assert second["sent"] == 1
    assert second["incidents_sent"] == 1
    assert second["parts_sent"] > 0
    assert telegram.sent[1] != first_part
    assert database.alert["delivery_status"] == "SENT"


def test_incomplete_sinhala_alert_is_recorded_and_not_sent():
    class Database(FakeDatabase):
        def claim_pending_security_alerts(self, limit):
            return [{
                "alert_id": "alert-no-sinhala",
                "severity": "BLUE",
                "threat": "Incomplete alert",
                "what_happened": "The official source published an advisory.",
                "sources": [{
                    "source_id": "cisa",
                    "name": "CISA",
                    "url": "https://www.cisa.gov/advisories/example",
                }],
                "delivery_attempts": 1,
            }]

        def finish_security_alert(self, alert_id, **kwargs):
            self.finished = (alert_id, kwargs)

    class Telegram:
        def send_html_messages(self, _messages, **_kwargs):
            raise AssertionError("Invalid bilingual alert must not be sent")

    database = Database()
    result = SecurityMonitorService(database, Telegram())._deliver_pending()

    assert result["failed"] == 1
    assert result["sinhala_validation_failures"] == 1
    assert result["incomplete_bilingual_alerts"] == 1
    assert database.finished[0] == "alert-no-sinhala"
    assert database.finished[1]["error"] == "BilingualAlertValidationError"
