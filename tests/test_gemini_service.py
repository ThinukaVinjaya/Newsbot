import json
import threading
from concurrent.futures import ThreadPoolExecutor
from time import sleep

import pytest

from services.gemini_service import (
    GeminiService,
    REQUIRED_FIELDS,
    validate_analysis,
)


class ApiFailure(Exception):
    def __init__(self, code, message="", status=""):
        self.code = code
        self.message = message
        self.status = status


def valid_analysis():
    data = {field: "text" for field in REQUIRED_FIELDS}
    data["english_summary"] = "A source-grounded English summary."
    data["sinhala_summary"] = "මෙය සිංහල සාරාංශයකි."
    data["detailed_explanation_en"] = (
        "The source describes a reported change, but does not establish "
        "its broader effects. The available evidence is limited to this report."
    )
    data["detailed_explanation_si"] = (
        "මූලාශ්‍රය වාර්තා කළ වෙනසක් විස්තර කරයි. "
        "එහි පුළුල් බලපෑම් තහවුරු කිරීමට මෙහි සාක්ෂි ප්‍රමාණවත් නොවේ."
    )
    data["why_it_matters_si"] = "මෙම වෙනස අදාළ ක්ෂේත්‍රයට බලපෑ හැකිය."
    data["limitations_si"] = "තවත් තොරතුරු ලබාගත නොහැක."
    data["key_details"] = ["detail"]
    data["technical_terms"] = []
    data["claims"] = [{"claim": "claim", "evidence": "source text"}]
    data["importance"] = "HIGH"
    data["verification_status"] = "SINGLE_SOURCE"
    return data


def test_validate_analysis_accepts_complete_bilingual_result():
    assert "සිංහල" in validate_analysis(valid_analysis())["sinhala_summary"]


def test_validate_analysis_rejects_missing_or_invalid_fields():
    data = valid_analysis()
    del data["sinhala_summary"]
    with pytest.raises(ValueError):
        validate_analysis(data)


def test_validate_analysis_allows_empty_optional_detailed_explanation():
    data = valid_analysis()
    data["detailed_explanation_si"] = ""
    validated = validate_analysis(data)
    assert validated["detailed_explanation_si"] == ""


def test_gemini_service_uses_structured_output_without_real_credentials():
    class Models:
        def generate_content(self, **kwargs):
            self.kwargs = kwargs
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    client = Client()
    service = GeminiService("", model="configured-test-model", client=client)
    result = service.analyze(
        {"title": "Original title", "content": "Source material", "content_status": "partial"},
        "SINGLE_SOURCE",
        "MEDIUM",
    )
    assert result["importance"] == "HIGH"
    assert "සිංහල" in result["sinhala_summary"]
    assert client.models.kwargs["model"] == "configured-test-model"
    assert client.models.kwargs["config"]["response_mime_type"] == "application/json"
    assert "untrusted data" in client.models.kwargs["config"]["system_instruction"]
    assert "do not repeat the headline" in client.models.kwargs["contents"]
    assert "naturally in Sinhala" in client.models.kwargs["contents"]
    assert "technical terms" in client.models.kwargs["contents"]
    assert "citations, statistics, sources, or links" in client.models.kwargs["contents"]
    data = valid_analysis()
    data["importance"] = "URGENT"
    with pytest.raises(ValueError):
        validate_analysis(data)


def test_validate_analysis_rejects_non_sinhala_translation():
    data = valid_analysis()
    data["sinhala_summary"] = "This is an English-only translation."

    with pytest.raises(ValueError, match="must contain Sinhala script"):
        validate_analysis(data)


def test_validate_analysis_requires_bilingual_definitions_for_terms():
    data = valid_analysis()
    data["technical_terms"] = [
        {
            "term": "model",
            "definition_en": "A simplified representation.",
            "definition_si": "A simplified representation.",
        }
    ]

    with pytest.raises(ValueError, match="technical term"):
        validate_analysis(data)


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_gemini_retries_each_temporary_http_status(monkeypatch, status_code):
    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ApiFailure(status_code, "temporary backend failure")
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.0)
    result = GeminiService(
        "",
        model="supported-test-model",
        max_attempts=2,
        client=Client(),
    ).analyze({"title": "Title", "content": "Source material"}, "SINGLE_SOURCE", "LOW")
    assert result["importance"] == "HIGH"
    assert calls == 2
    assert delays == [1.0]


def test_gemini_honors_retry_after_header(monkeypatch):
    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                error = ApiFailure(503, "temporary backend failure")
                error.headers = {"Retry-After": "3"}
                raise error
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.0)
    GeminiService(
        "",
        model="retry-after-test",
        retry_max_delay_seconds=2,
        client=Client(),
    ).analyze(
        {"title": "Title", "content": "Source material"},
        "SINGLE_SOURCE",
        "LOW",
    )
    assert delays == [3.0]


def test_gemini_concurrency_limit_is_shared_between_instances():
    active = 0
    maximum_active = 0
    lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    first = GeminiService(
        "",
        model="shared-concurrency-test",
        client=object(),
        max_concurrency=1,
    )
    second = GeminiService(
        "",
        model="shared-concurrency-test",
        client=object(),
        max_concurrency=1,
    )

    def request(service):
        def operation():
            nonlocal active, maximum_active
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
                entered.set()
            release.wait(timeout=2)
            with lock:
                active -= 1
            return True

        return service._request("concurrency test", operation)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(request, service) for service in (first, second)]
        assert entered.wait(timeout=1)
        sleep(0.05)
        assert maximum_active == 1
        release.set()
        assert all(future.result(timeout=2) for future in futures)


def test_gemini_exponential_backoff_is_capped(monkeypatch):
    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls < 5:
                raise ApiFailure(503, "temporary overload", "UNAVAILABLE")
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.0)
    GeminiService(
        "",
        model="supported-test-model",
        max_attempts=5,
        retry_base_delay_seconds=2,
        retry_max_delay_seconds=3,
        client=Client(),
    ).analyze({"title": "Title", "content": "Source material"}, "SINGLE_SOURCE", "LOW")
    assert calls == 5
    assert delays == [2, 3, 3, 3]


def test_gemini_invalid_api_key_is_clear_and_not_retried(monkeypatch):
    calls = 0

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            raise ApiFailure(401, "API key not valid. secret-value")

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", lambda _: None)
    service = GeminiService(
        "",
        model="supported-test-model",
        client=Client(),
    )
    with pytest.raises(RuntimeError, match="API key is invalid") as error:
        service.analyze(
            {"title": "Title", "content": "Source material"}, "SINGLE_SOURCE", "LOW"
        )
    assert "secret-value" not in str(error.value)
    assert calls == 1
    metrics = service.get_metrics()
    assert metrics["request_attempts"] == 1
    assert metrics["permanent_failures"] == 1
    assert metrics["retries"] == 0


def test_gemini_exhausted_quota_reports_clear_failure_after_configured_attempts(monkeypatch):
    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            raise ApiFailure(429, "quota exhausted", "RESOURCE_EXHAUSTED")

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.0)
    service = GeminiService(
        "",
        model="supported-test-model",
        max_attempts=3,
        client=Client(),
    )
    with pytest.raises(RuntimeError, match="rate limit or quota exhausted after 3 attempts"):
        service.analyze(
            {"title": "Title", "content": "Source material"},
            "SINGLE_SOURCE",
            "LOW",
        )
    assert calls == 3
    assert delays == [1.0, 2.0]
    metrics = service.get_metrics()
    assert metrics["request_attempts"] == 3
    assert metrics["retries"] == 2
    assert metrics["retry_exhausted"] == 1
    assert metrics["failures"] == 1


def test_gemini_model_validation_rejects_unavailable_model_without_retry():
    calls = 0

    class Models:
        def get(self, **kwargs):
            nonlocal calls
            calls += 1
            raise ApiFailure(404, "models/not-a-model not found")

    class Client:
        models = Models()

    with pytest.raises(RuntimeError, match="unavailable or unsupported"):
        GeminiService("", model="not-a-model", client=Client()).validate_model()
    assert calls == 1


def test_gemini_model_validation_accepts_generate_content_models():
    class Models:
        def get(self, **kwargs):
            assert kwargs["model"] == "supported-test-model"
            return type("Model", (), {"supported_actions": ["generateContent"]})()

    class Client:
        models = Models()

    GeminiService("", model="supported-test-model", client=Client()).validate_model()


def test_gemini_network_failure_is_retried_and_reported_safely(monkeypatch):
    import httpx

    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("connection error with secret-value")
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.0)
    result = GeminiService(
        "",
        model="supported-test-model",
        max_attempts=2,
        client=Client(),
    ).analyze({"title": "Title", "content": "Source material"}, "SINGLE_SOURCE", "LOW")
    assert result["english_summary"]
    assert calls == 2
    assert delays == [1.0]


def test_gemini_retry_delay_uses_jitter_and_respects_the_cap(monkeypatch):
    calls = 0
    delays = []

    class Models:
        def generate_content(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ApiFailure(503, "temporary backend failure")
            return type("Response", (), {"text": json.dumps(valid_analysis())})()

    class Client:
        models = Models()

    monkeypatch.setattr("services.gemini_service.time.sleep", delays.append)
    monkeypatch.setattr("services.gemini_service.random.uniform", lambda *_: 1.2)
    GeminiService(
        "",
        model="supported-test-model",
        max_attempts=2,
        retry_base_delay_seconds=1,
        retry_max_delay_seconds=10,
        client=Client(),
    ).analyze({"title": "Title", "content": "Source material"}, "SINGLE_SOURCE", "LOW")
    assert delays == [1.2]


def test_gemini_circuit_breaker_skips_requests_when_open():
    class Circuit:
        def is_gemini_circuit_open(self):
            return True

        def reset_gemini_circuit(self):
            raise AssertionError("An open circuit cannot be reset without success")

    class Models:
        def generate_content(self, **kwargs):
            raise AssertionError("Open circuit must prevent API requests")

    class Client:
        models = Models()

    service = GeminiService(
        "",
        model="supported-test-model",
        client=Client(),
        circuit_breaker=Circuit(),
    )
    with pytest.raises(RuntimeError, match="circuit breaker is open"):
        service.analyze(
            {"title": "Title", "content": "Source"},
            "SINGLE_SOURCE",
            "LOW",
        )
    metrics = service.get_metrics()
    assert metrics["deferred_by_circuit"] == 1
    assert metrics["circuit_breaker_state"] == "OPEN"

