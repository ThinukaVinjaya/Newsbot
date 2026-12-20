from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import feedparser
import requests
from bs4 import BeautifulSoup

from collectors.article_extractor import validate_public_http_url
from services.telegram_formatters import (
    format_security_alerts,
)
from services.security_alert_renderer import BilingualAlertValidationError
from utils.date_utils import parse_date, utc_now
from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length

LOG = logging.getLogger(__name__)

CISA_KEV_URL = (
    "https://www.cisa.gov/sites/default/files/feeds/"
    "known_exploited_vulnerabilities.json"
)
NVD_CVE_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
CERT_CC_URL = "https://www.kb.cert.org/vuls/atomfeed/"
SRI_LANKA_CERT_URL = "https://www.slcert.gov.lk/alert/"
GITHUB_ADVISORIES_URL = "https://api.github.com/advisories"
CVE_PATTERN = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
ACTIVE_EXPLOITATION_PATTERN = re.compile(
    r"\b(?:actively exploited|exploited in the wild|"
    r"(?:is|are|being) exploited)\b",
    re.IGNORECASE,
)
NEGATED_EXPLOITATION_PATTERN = re.compile(
    r"\b(?:not|no|never|unconfirmed|without evidence of)\b"
    r"[^.!?\n]{0,80}\b(?:actively exploited|exploited in the wild|"
    r"being exploited)\b",
    re.IGNORECASE,
)
TRUSTED_SECURITY_DOMAINS = {
    "cisa": ("cisa.gov",),
    "cisa_kev": ("cisa.gov",),
    "nvd_cve": ("nist.gov",),
    "cert_cc": ("cert.org",),
    "slcert": ("slcert.gov.lk",),
    "github_advisories": ("github.com",),
}

SECURITY_SOURCES = (
    {
        "source_id": "cisa_kev",
        "source_name": "CISA Known Exploited Vulnerabilities",
        "source_url": CISA_KEV_URL,
        "source_type": "api",
        "country": "United States",
        "region": "North America",
        "language": "en",
    },
    {
        "source_id": "nvd_cve",
        "source_name": "NIST National Vulnerability Database",
        "source_url": NVD_CVE_URL,
        "source_type": "api",
        "country": "United States",
        "region": "North America",
        "language": "en",
    },
    {
        "source_id": "cert_cc",
        "source_name": "CERT/CC Vulnerability Notes",
        "source_url": CERT_CC_URL,
        "source_type": "atom",
        "country": "United States",
        "region": "North America",
        "language": "en",
    },
    {
        "source_id": "slcert",
        "source_name": "Sri Lanka CERT",
        "source_url": SRI_LANKA_CERT_URL,
        "source_type": "html",
        "country": "Sri Lanka",
        "region": "South Asia",
        "language": "en",
    },
    {
        "source_id": "github_advisories",
        "source_name": "GitHub Security Advisories",
        "source_url": GITHUB_ADVISORIES_URL,
        "source_type": "api",
        "country": "United States",
        "region": "North America",
        "language": "en",
    },
)
SECURITY_SOURCE_TIMEOUTS = {
    "cisa_kev": (5, 20),
    "nvd_cve": (5, 30),
    "cert_cc": (5, 15),
    "slcert": (4, 12),
    "github_advisories": (5, 15),
}
SECURITY_REQUEST_MAX_ATTEMPTS = 3
SECURITY_RETRY_MAX_DELAY_SECONDS = 30

DEFENSIVE_ACTION_EN = (
    "Check the linked official advisory, confirm whether your deployed product "
    "and version are affected, and apply the vendor's current patch or mitigation. "
    "Use the official advisory for product-specific instructions."
)
DEFENSIVE_ACTION_SI = (
    "සබැඳි නිල ආරක්ෂක උපදේශනය පරීක්ෂා කර, ඔබ භාවිත කරන නිෂ්පාදනය සහ අනුවාදය "
    "බලපෑමට ලක්වී තිබේදැයි තහවුරු කරන්න. නිල patch හෝ mitigation උපදෙස් "
    "අනුගමනය කරන්න."
)


def score_security_alert(alert: dict) -> dict:
    """Deterministic S0-S3 qualification; CVSS is only one impact hint."""
    text = " ".join(
        str(alert.get(field) or "")
        for field in ("threat", "title", "what_happened", "summary", "description")
    ).lower()

    active = (
        alert.get("active_exploitation_verified") is True
        or bool(ACTIVE_EXPLOITATION_PATTERN.search(text))
        and not bool(NEGATED_EXPLOITATION_PATTERN.search(text))
    )
    zero_day = "zero-day" in text or "zero day" in text
    affected = alert.get("affected_systems") or alert.get("affected_products") or []
    reach = 3 if len(affected) >= 2 or any(
        term in text for term in (
            "windows", "android", "chrome", "apple", "ios", "macos",
            "github", "npm", "python", "google", "cloud",
        )
    ) else 2 if affected else 1
    impact = 3 if (
        active or zero_day or "ransomware" in text
        or "data breach" in text or "supply-chain" in text
    ) else 2 if alert.get("cvss_score") is not None else 1
    relevance = 3 if reach >= 2 else 1
    actions = alert.get("protective_actions") or alert.get("english_actions") or []
    actionability = 3 if actions else 1
    sources = alert.get("sources") or []
    evidence = 3 if len(sources) >= 2 else 2 if sources else 0
    novel = 1 if alert.get("what_changed") or alert.get("detection_time") else 0
    urgency = 3 if active or zero_day else 2 if actions else 1

    exploitation_score = 3 if active else 0
    weighted = (
        impact * 3
        + exploitation_score * 4
        + reach * 2
        + relevance * 2
        + actionability * 2
        + evidence * 2
        + novel
        + urgency * 2
    ) / 20

    if active and evidence >= 2 and impact >= 3 and reach >= 2:
        level = "S0"
    elif (
        evidence >= 2
        and impact >= 2
        and reach >= 2
        and relevance >= 2
        and actionability >= 2
    ):
        level = "S1"
    elif evidence >= 1 and (
        active or impact >= 2 or reach >= 2
    ):
        level = "S2"
    elif evidence >= 1:
        level = "S3"
    else:
        level = "IGNORE"

    return {
        "level": level,
        "score": round(weighted, 2),
        "dimensions": {
            "impact": impact,
            "exploitation": 3 if active else 0,
            "reach": reach,
            "relevance": relevance,
            "actionability": actionability,
            "evidence": evidence,
            "novelty": novel,
            "urgency": urgency,
        },
    }


def qualify_security_alert(alert: dict) -> dict:
    qualification = score_security_alert(alert)
    alert = dict(alert)
    alert["security_level"] = qualification["level"]
    alert["security_qualification_score"] = qualification["score"]
    alert["security_score_dimensions"] = qualification["dimensions"]
    return alert


def filter_security_alerts(alerts: list[dict]) -> dict:
    qualified = []
    counts = {"S0": 0, "S1": 0, "S2": 0, "S3": 0, "IGNORE": 0}
    for raw_alert in alerts:
        alert = qualify_security_alert(raw_alert)
        level = alert["security_level"]
        counts[level] = counts.get(level, 0) + 1
        if level in {"S0", "S1"}:
            qualified.append(alert)
    return {"alerts": qualified, "counts": counts}


def classify_security_event(event: dict) -> str:
    sources = event.get("sources") or []

    def has_verified_source(source_id: str) -> bool:
        domains = TRUSTED_SECURITY_DOMAINS.get(source_id, ())
        for source in sources:
            if not isinstance(source, dict) or source.get("source_id") != source_id:
                continue
            parsed = urlsplit(str(source.get("url") or ""))
            hostname = (parsed.hostname or "").lower()
            if (
                parsed.scheme == "https"
                and any(
                    hostname == domain or hostname.endswith("." + domain)
                    for domain in domains
                )
            ):
                return True
        return False

    trusted_active_exploitation = (
        event.get("active_exploitation_verified") is True
        and event.get("active_exploitation_source_id")
        in {"cisa", "cisa_kev", "cert_cc"}
        and has_verified_source(event["active_exploitation_source_id"])
    )
    if trusted_active_exploitation:
        return "RED"
    if (
        event.get("cisa_known_exploited") is True
        and has_verified_source("cisa_kev")
    ):
        return "ORANGE"
    if event.get("cvss_score") is not None:
        try:
            if (
                float(event["cvss_score"]) >= 9.0
                and has_verified_source("nvd_cve")
            ):
                return "ORANGE"
        except (TypeError, ValueError):
            pass
    if (
        event.get("resolved_verified") is True
        and bool(event.get("what_changed"))
        and any(
            has_verified_source(source.get("source_id", ""))
            for source in sources
            if isinstance(source, dict)
        )
    ):
        return "GREEN"
    return "BLUE"


def _event_id(source_id: str, identifier: str) -> str:
    value = f"{source_id}:{identifier}".encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def security_priority_rank(alert: dict) -> tuple:
    severity_rank = {"GREEN": 1, "BLUE": 2, "ORANGE": 3, "RED": 4}
    severity = str(alert.get("severity") or "BLUE").upper()
    active = int(
        alert.get("active_exploitation_verified") is True
        or alert.get("cisa_known_exploited") is True
    )
    affected = len(alert.get("affected_systems") or [])
    sources = alert.get("sources")
    official = int(
        isinstance(sources, list)
        and any(
            isinstance(source, dict)
            and str(source.get("url") or "").startswith("https://")
            for source in sources
        )
    )
    mitigation = int(bool(alert.get("protective_actions")))
    detected = _to_utc(alert.get("detection_time"))
    freshness = detected.timestamp() if detected else 0
    return (
        severity_rank.get(severity, 0),
        active,
        min(affected, 10),
        official,
        mitigation,
        freshness,
    )


def _to_utc(value) -> datetime | None:
    parsed = value if isinstance(value, datetime) else parse_date(value)
    if not isinstance(parsed, datetime):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _explicit_active_exploitation(text: str) -> bool:
    return bool(
        ACTIVE_EXPLOITATION_PATTERN.search(text)
        and not NEGATED_EXPLOITATION_PATTERN.search(text)
    )


def _source_record(
    source: dict,
    *,
    ok: bool,
    count: int = 0,
    error=None,
    last_published_article_at: datetime | None = None,
) -> dict:
    return {
        "source_id": source["source_id"],
        "source_name": source["source_name"],
        "organization_name": source["source_name"],
        "description": "Official cybersecurity vulnerability and advisory source.",
        "official_domain": source["source_url"].split("/")[2],
        "source_url": source["source_url"],
        "source_type": source["source_type"],
        "category": "Cybersecurity",
        "supported_categories": ["Cybersecurity"],
        "source_tier": 1,
        "verification_status": "VERIFIED",
        "verification_method": "official_source_endpoint",
        "country": source["country"],
        "region": source["region"],
        "language": source["language"],
        "enabled": True,
        "expected_interval_hours": 24,
        "last_published_article_at": last_published_article_at,
        "record_kind": "security_source",
        "ok": ok,
        "count": count,
        "error": error,
    }


def _confidence_assessment(alert: dict) -> tuple[str, str]:
    verified = []
    for source in alert.get("sources") or []:
        if not isinstance(source, dict):
            continue
        source_id = str(source.get("source_id") or "")
        parsed = urlsplit(str(source.get("url") or ""))
        hostname = (parsed.hostname or "").lower()
        domains = TRUSTED_SECURITY_DOMAINS.get(source_id, ())
        if parsed.scheme == "https" and any(
            hostname == domain or hostname.endswith("." + domain)
            for domain in domains
        ):
            verified.append(
                str(source.get("name") or source_id).strip()
            )
    verified = list(dict.fromkeys(name for name in verified if name))
    if len(verified) > 1:
        label = "CORROBORATED"
        basis = (
            "The underlying advisory/CVE is present in multiple official records: "
            + ", ".join(verified)
            + ". Exploitation status is assessed separately."
        )
    elif verified:
        label = "VERIFIED"
        basis = (
            f"The linked record is published by {verified[0]}; this verifies the "
            "advisory record, not unreported claims about ongoing attacks."
        )
    else:
        label = "UNCONFIRMED"
        basis = "No source URL in this record matched the configured official domains."
    return label, basis


class SecurityMonitorService:
    def __init__(self, database, telegram, session=None, github_token=""):
        self.database = database
        self.telegram = telegram
        self.github_token = str(github_token or "").strip()
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "NewsbotSecurityMonitor/1.0",
                "Accept": "application/json, application/atom+xml, "
                "application/xml, text/html",
            }
        )

    @staticmethod
    def _source_id_for_url(url: str) -> str:
        for source in SECURITY_SOURCES:
            if url.startswith(source["source_url"]):
                return source["source_id"]
        return "unknown"

    @staticmethod
    def _retry_delay(attempt: int, response=None) -> float:
        delay = min(4.0, 0.5 * (2 ** (attempt - 1)))
        headers = getattr(response, "headers", {}) or {}
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except (TypeError, ValueError):
                pass
        rate_limit_reset = headers.get("X-RateLimit-Reset")
        if rate_limit_reset:
            try:
                delay = max(delay, float(rate_limit_reset) - time.time())
            except (TypeError, ValueError):
                pass
        return min(delay, SECURITY_RETRY_MAX_DELAY_SECONDS)

    def _get_response(self, url: str, params: dict | None = None):
        validate_public_http_url(url)
        source_id = self._source_id_for_url(url)
        timeout = SECURITY_SOURCE_TIMEOUTS.get(source_id, (5, 15))
        request_headers = None
        if (urlsplit(url).hostname or "").lower() == "api.github.com":
            request_headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if self.github_token:
                request_headers["Authorization"] = f"Bearer {self.github_token}"
        for attempt in range(1, SECURITY_REQUEST_MAX_ATTEMPTS + 1):
            try:
                request_kwargs = {"params": params, "timeout": timeout}
                if request_headers:
                    request_kwargs["headers"] = request_headers
                response = self.session.get(url, **request_kwargs)
                status_code = int(getattr(response, "status_code", 0) or 0)
                rate_limited = (
                    status_code == 429
                    or (
                        status_code == 403
                        and str(
                            getattr(response, "headers", {}).get(
                                "X-RateLimit-Remaining",
                                "",
                            )
                        ) == "0"
                    )
                )
                retryable_status = (
                    status_code in {408, 429}
                    or 500 <= status_code <= 599
                    or rate_limited
                )
                if retryable_status and attempt < SECURITY_REQUEST_MAX_ATTEMPTS:
                    delay = self._retry_delay(attempt, response)
                    LOG.warning(
                        "Security source %s returned HTTP %d; retrying "
                        "attempt %d/%d after %.1f seconds",
                        source_id,
                        status_code,
                        attempt + 1,
                        SECURITY_REQUEST_MAX_ATTEMPTS,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                return response
            except requests.exceptions.SSLError:
                raise
            except requests.exceptions.HTTPError as exc:
                response = getattr(exc, "response", None)
                status_code = int(
                    getattr(response, "status_code", 0) or 0
                )
                retryable = (
                    status_code in {408, 429}
                    or 500 <= status_code <= 599
                    or (
                        status_code == 403
                        and str(
                            getattr(response, "headers", {}).get(
                                "X-RateLimit-Remaining",
                                "",
                            )
                        ) == "0"
                    )
                )
                if not retryable or attempt == SECURITY_REQUEST_MAX_ATTEMPTS:
                    raise
                delay = self._retry_delay(attempt, response)
                LOG.warning(
                    "Security source %s HTTP request failed; retrying "
                    "attempt %d/%d after %.1f seconds",
                    source_id,
                    attempt + 1,
                    SECURITY_REQUEST_MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == SECURITY_REQUEST_MAX_ATTEMPTS:
                    raise
                delay = self._retry_delay(attempt)
                LOG.warning(
                    "Security source %s request failed (%s); retrying "
                    "attempt %d/%d after %.1f seconds",
                    source_id,
                    type(exc).__name__,
                    attempt + 1,
                    SECURITY_REQUEST_MAX_ATTEMPTS,
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError(f"Security source {source_id} request exhausted retries")

    def _get_json(self, url: str, params: dict | None = None):
        response = self._get_response(url, params=params)
        return response.json()

    def _get_text(self, url: str):
        response = self._get_response(url)
        return response.text

    def _collect_cisa_kev(self, cursor: datetime) -> list[dict]:
        data = self._get_json(CISA_KEV_URL)
        vulnerabilities = data.get("vulnerabilities")
        if not isinstance(vulnerabilities, list):
            raise ValueError("CISA KEV response has no vulnerabilities list")
        cursor_date = cursor.date()
        alerts = []
        for item in vulnerabilities:
            if not isinstance(item, dict):
                continue
            cve_id = str(item.get("cveID") or "").upper()
            added = _to_utc(item.get("dateAdded"))
            if not cve_id or not CVE_PATTERN.fullmatch(cve_id):
                continue
            if not added or added.date() < cursor_date:
                continue
            vendor = str(item.get("vendorProject") or "").strip()
            product = str(item.get("product") or "").strip()
            action = str(item.get("requiredAction") or "").strip()
            url = f"https://nvd.nist.gov/vuln/detail/{cve_id}"
            alert = {
                "source_id": "cisa_kev",
                "identifier": cve_id,
                "threat": cve_id,
                "what_happened": (
                    f"CISA added {cve_id} to its Known Exploited Vulnerabilities "
                    f"catalog on {item.get('dateAdded')}. This records known "
                    "exploitation; the catalog entry does not establish that "
                    "exploitation is ongoing."
                ),
                "why_it_matters": (
                    "The CISA catalog identifies vulnerabilities known to have "
                    "been exploited. Organizations should promptly check affected "
                    "products and follow the official remediation guidance."
                ),
                "affected_systems": [
                    " ".join(part for part in (vendor, product) if part)
                ] if vendor or product else [],
                "protective_actions": [action] if action else [DEFENSIVE_ACTION_EN],
                "required_action": action or None,
                "english_explanation": (
                    "Known exploitation is documented by CISA; current exploitation "
                    "status is not established by this catalog entry."
                ),
                "sinhala_explanation": (
                    f"CISA විසින් {cve_id} Known Exploited Vulnerabilities (KEV) "
                    f"නාමාවලියට {item.get('dateAdded')} දින එක් කර ඇත. එයින් මෙම "
                    "අවදානම භාවිත කළ බව සටහන් වුවද, මේ මොහොතේ ප්‍රහාර සිදුවන බව "
                    "මෙම සටහනෙන් තහවුරු නොවේ."
                ),
                "sinhala_why_it_matters": (
                    "මෙම අවදානම බලපෑමට ලක්විය හැකි පද්ධතිවල තිබේදැයි පරීක්ෂා කර, "
                    "CISA සහ නිෂ්පාදකයාගේ නිල remediation උපදෙස් අනුගමනය කරන්න."
                ),
                "english_actions": DEFENSIVE_ACTION_EN,
                "sinhala_actions": DEFENSIVE_ACTION_SI,
                "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                "confidence": "OFFICIAL CISA CATALOG",
                "detection_time": item.get("dateAdded"),
                "published_at": added,
                "sources": [
                    {
                        "source_id": "cisa_kev",
                        "name": "CISA Known Exploited Vulnerabilities",
                        "url": CISA_KEV_URL,
                    },
                    {
                        "source_id": "nvd_cve",
                        "name": "NIST NVD CVE record",
                        "url": url,
                    },
                ],
                "cisa_known_exploited": True,
            }
            if item.get("dueDate"):
                alert["why_it_matters"] += (
                    f" CISA's listed remediation due date is {item['dueDate']}."
                )
            alerts.append(alert)
        return alerts

    def _collect_nvd(self, cursor: datetime, now: datetime) -> list[dict]:
        base_params = {
            "lastModStartDate": cursor.isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"
            ),
            "lastModEndDate": now.isoformat(timespec="milliseconds").replace(
                "+00:00", "Z"
            ),
            "resultsPerPage": 2000,
        }
        vulnerabilities = []
        start_index = 0
        total_results = None
        while total_results is None or start_index < total_results:
            data = self._get_json(
                NVD_CVE_URL,
                {**base_params, "startIndex": start_index},
            )
            page = data.get("vulnerabilities")
            if not isinstance(page, list):
                raise ValueError("NVD response has no vulnerabilities list")
            if not page:
                break
            vulnerabilities.extend(page)
            total_results = int(data.get("totalResults", len(page)))
            start_index += len(page)
            if start_index < total_results:
                time.sleep(6)
        alerts = []
        for item in vulnerabilities:
            cve = item.get("cve", {}) if isinstance(item, dict) else {}
            cve_id = str(cve.get("id") or "").upper()
            if not CVE_PATTERN.fullmatch(cve_id):
                continue
            description = next(
                (
                    entry.get("value", "")
                    for entry in cve.get("descriptions", [])
                    if entry.get("lang") == "en"
                ),
                "",
            )
            score = None
            for metric_key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30"):
                metrics = cve.get("metrics", {}).get(metric_key, [])
                if metrics:
                    score = metrics[0].get("cvssData", {}).get("baseScore")
                    break
            if score is None:
                continue
            try:
                score = float(score)
            except (TypeError, ValueError):
                continue
            if score < 7:
                continue
            alerts.append(
                {
                    "source_id": "nvd_cve",
                    "identifier": cve_id,
                    "threat": cve_id,
                    "what_happened": str(description).strip()
                    or f"NVD published an update for {cve_id}.",
                    "why_it_matters": (
                        f"NVD lists a CVSS base score of {score:.1f}. A CVSS score "
                        "describes technical severity; it does not by itself prove "
                        "exploitation."
                    ),
                    "affected_systems": [],
                    "protective_actions": [DEFENSIVE_ACTION_EN],
                    "english_explanation": (
                        "This alert is based on NVD's severity assessment. The score "
                        "alone is not evidence that the vulnerability is being exploited."
                    ),
                    "sinhala_explanation": (
                        f"NVD හි {cve_id} වාර්තාව CVSS {score:.1f} බරපතළතා අගයක් "
                        "දක්වයි. මෙම අගය තාක්ෂණික බරපතළතාව පෙන්වන අතර, සක්‍රීය "
                        "ප්‍රහාරයක් සිදුවන බව තනිවම තහවුරු නොකරයි."
                    ),
                    "sinhala_why_it_matters": (
                        "බලපෑමට ලක්විය හැකි නිෂ්පාදනය සහ අනුවාදය නිෂ්පාදකයාගේ "
                        "නිල තොරතුරුවලින් තහවුරු කර, නිල උපදෙස් අනුව ක්‍රියා කරන්න."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                    "confidence": "OFFICIAL NVD RECORD",
                    "published_at": _to_utc(cve.get("published")),
                    "source_updated_at": _to_utc(cve.get("lastModified")),
                    "sources": [
                        {
                            "source_id": "nvd_cve",
                            "name": "NIST National Vulnerability Database",
                            "url": f"https://nvd.nist.gov/vuln/detail/{cve_id}",
                        }
                    ],
                    "cvss_score": score,
                }
            )
        return alerts

    def _collect_cert_cc(self, cursor: datetime) -> list[dict]:
        text = self._get_text(CERT_CC_URL)
        parsed = feedparser.parse(text)
        if parsed.bozo and not parsed.entries:
            raise ValueError("CERT/CC returned a malformed Atom feed")
        alerts = []
        for entry in parsed.entries:
            published = _to_utc(
                entry.get("published") or entry.get("updated")
            )
            url = str(entry.get("link") or "").strip()
            title = str(entry.get("title") or "").strip()
            if not published or published < cursor or not url or not title:
                continue
            identifier = (
                CVE_PATTERN.search(title).group(0).upper()
                if CVE_PATTERN.search(title)
                else url
            )
            summary = str(entry.get("summary") or title).strip()
            alerts.append(
                {
                    "source_id": "cert_cc",
                    "identifier": identifier,
                    "threat": title,
                    "what_happened": summary,
                    "why_it_matters": (
                        "CERT/CC published a vulnerability note. Review the linked "
                        "primary references to determine whether your systems are affected."
                    ),
                    "protective_actions": [DEFENSIVE_ACTION_EN],
                    "english_explanation": (
                        "This is an advisory notice, not evidence of active exploitation."
                    ),
                    "sinhala_explanation": (
                        f"CERT/CC විසින් “{title}” පිළිබඳ vulnerability note එකක් "
                        "ප්‍රකාශ කර ඇත. සබැඳි මූලාශ්‍රවලින් බලපෑමට ලක්වන පද්ධති "
                        "සහ නිර්දේශ තහවුරු කරන්න; මෙම සටහන පමණක් සක්‍රීය ප්‍රහාරයක් "
                        "තහවුරු නොකරයි."
                    ),
                    "sinhala_why_it_matters": (
                        "ඔබ භාවිත කරන නිෂ්පාදන බලපෑමට ලක්වන්නේද සහ නිවැරදි කිරීමක් "
                        "තිබේද යන්න CERT/CC සබැඳි මූලාශ්‍රවලින් තහවුරු කරන්න."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                    "confidence": "OFFICIAL CERT/CC NOTE",
                    "sources": [
                        {
                            "source_id": "cert_cc",
                            "name": "CERT/CC Vulnerability Notes",
                            "url": url,
                        }
                    ],
                    "published_at": published,
                    "source_updated_at": _to_utc(entry.get("updated")),
                    "active_exploitation_verified": (
                        _explicit_active_exploitation(summary)
                    ),
                    "active_exploitation_source_id": "cert_cc",
                }
            )
        return alerts

    def _collect_github_advisories(self, cursor: datetime) -> list[dict]:
        data = []
        page = 1
        while True:
            results = self._get_json(
                GITHUB_ADVISORIES_URL,
                {
                    "type": "reviewed",
                    "per_page": 100,
                    "page": page,
                    "sort": "published",
                    "direction": "desc",
                },
            )
            if not isinstance(results, list):
                raise ValueError("GitHub Advisory API response is not a list")
            data.extend(results)
            if len(results) < 100:
                break
            page += 1
        alerts = []
        for item in data:
            if not isinstance(item, dict):
                continue
            published = _to_utc(item.get("published_at"))
            identifier = str(item.get("cve_id") or item.get("ghsa_id") or "")
            url = str(item.get("html_url") or "").strip()
            summary = str(item.get("summary") or "").strip()
            if not identifier or not url or not summary:
                continue
            if not published or published < cursor:
                continue
            affected = []
            for vulnerability in item.get("vulnerabilities") or []:
                package = vulnerability.get("package") or {}
                name = package.get("name")
                ecosystem = package.get("ecosystem")
                if name:
                    affected.append(
                        f"{ecosystem}: {name}" if ecosystem else str(name)
                    )
            alerts.append(
                {
                    "source_id": "github_advisories",
                    "identifier": identifier,
                    "threat": identifier,
                    "what_happened": summary,
                    "why_it_matters": (
                        "GitHub reviewed this security advisory. Confirm whether "
                        "your dependency versions are affected before applying the "
                        "maintainer's remediation guidance."
                    ),
                    "affected_systems": affected,
                    "protective_actions": [DEFENSIVE_ACTION_EN],
                    "english_explanation": (
                        "A reviewed advisory is not by itself evidence of active exploitation."
                    ),
                    "sinhala_explanation": (
                        f"GitHub විසින් {identifier} සඳහා සමාලෝචිත ආරක්ෂක උපදේශනයක් "
                        "ප්‍රකාශ කර ඇත. බලපෑමට ලක්විය හැකි package නම් මූලාශ්‍රයේ "
                        f"දක්වා ඇත්නම්: {', '.join(affected) or 'මෙම වාර්තාවේ සඳහන් නොවේ'}. "
                        "බලපෑමට ලක්වන version පරාසය සහ නිවැරදි කිරීම මුල් උපදේශනයෙන් "
                        "තහවුරු කරන්න. මෙම සමාලෝචනය සක්‍රීය ප්‍රහාරයක් තහවුරු නොකරයි."
                    ),
                    "sinhala_why_it_matters": (
                        "අදාළ package සහ version ඔබගේ dependency ලැයිස්තුව සමඟ "
                        "සසඳා, maintainer ලබාදුන් නිල remediation උපදෙස් අනුගමනය කරන්න."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                    "confidence": "GITHUB REVIEWED ADVISORY",
                    "sources": [
                        {
                            "source_id": "github_advisories",
                            "name": "GitHub Security Advisory",
                            "url": url,
                        }
                    ],
                    "published_at": published,
                    "source_updated_at": _to_utc(item.get("updated_at")),
                }
            )
        return alerts

    def _collect_slcert(self, cursor: datetime) -> list[dict]:
        html = self._get_text(SRI_LANKA_CERT_URL)
        soup = BeautifulSoup(html, "html.parser")
        if not soup.get_text(" ", strip=True):
            raise ValueError("Sri Lanka CERT returned an empty alert page")
        alerts = []
        for anchor in soup.find_all("a", href=True):
            title = " ".join(anchor.get_text(" ", strip=True).split())
            match = CVE_PATTERN.search(title)
            container = anchor.find_parent(["article", "li"])
            time_node = container.find("time") if container else None
            published = _to_utc(
                (time_node.get("datetime") or time_node.get_text(" ", strip=True))
                if time_node
                else None
            )
            if not match or not published or published < cursor:
                continue
            url = requests.compat.urljoin(SRI_LANKA_CERT_URL, anchor["href"])
            try:
                validate_public_http_url(url)
            except ValueError:
                continue
            alerts.append(
                {
                    "source_id": "slcert",
                    "identifier": match.group(0).upper(),
                    "threat": match.group(0).upper(),
                    "what_happened": title,
                    "why_it_matters": (
                        "Sri Lanka CERT has listed this vulnerability. Follow the "
                        "linked advisory and check affected products."
                    ),
                    "protective_actions": [DEFENSIVE_ACTION_EN],
                    "english_explanation": (
                        "Review the original Sri Lanka CERT advisory for verified details."
                    ),
                    "sinhala_explanation": (
                        f"ශ්‍රී ලංකා CERT විසින් {match.group(0).upper()} සම්බන්ධ "
                        f"උපදේශනයක් {title} යන ශීර්ෂයෙන් පළ කර ඇත. බලපෑමට ලක්විය "
                        "හැකි නිෂ්පාදන සහ නිර්දේශ තහවුරු කිරීමට මුල් උපදේශනය කියවන්න."
                    ),
                    "sinhala_why_it_matters": (
                        "ඔබ භාවිත කරන පද්ධතිවලට මෙම උපදේශනය අදාළදැයි මුල් ශ්‍රී ලංකා "
                        "CERT නිවේදනයෙන් තහවුරු කර, එහි නිල උපදෙස් අනුගමනය කරන්න."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                    "confidence": "SRI LANKA CERT NOTICE",
                    "published_at": published,
                    "sources": [
                        {
                            "source_id": "slcert",
                            "name": "Sri Lanka CERT",
                            "url": url,
                        }
                    ],
                }
            )
        return alerts

    def _persist(self, alert: dict) -> dict:
        alert["severity"] = classify_security_event(alert)
        alert["confidence_status"], alert["confidence_basis"] = (
            _confidence_assessment(alert)
        )
        identifier = alert["identifier"].upper()
        alert["alert_id"] = _event_id(
            "cve" if CVE_PATTERN.fullmatch(identifier) else alert["source_id"],
            identifier,
        )
        fingerprint_value = (
            f"CVE:{identifier}"
            if CVE_PATTERN.fullmatch(identifier)
            else (
                f"{alert.get('source_id')}:"
                f"{str(alert.get('threat') or alert.get('identifier') or '').strip().lower()}"
            )
        )
        alert["incident_fingerprint"] = hashlib.sha256(
            fingerprint_value.encode("utf-8")
        ).hexdigest()
        detected_at = (
            _to_utc(alert.get("published_at"))
            or _to_utc(alert.get("detection_time"))
            or utc_now()
        )
        alert["detection_time"] = detected_at.strftime("%Y-%m-%d %H:%M UTC")
        alert.setdefault("what_happened", alert["threat"])
        if alert.get("active_exploitation_verified") is True:
            alert["exploitation_status"] = (
                "Verified active exploitation reported by "
                f"{alert.get('active_exploitation_source_id') or 'official source'}."
            )
        elif alert.get("cisa_known_exploited") is True:
            alert["exploitation_status"] = (
                "CISA KEV records known exploitation; ongoing activity is not "
                "established by that listing alone."
            )
        else:
            alert["exploitation_status"] = (
                "Active exploitation is not confirmed in the available source material."
            )
        alert["resolution_status"] = (
            "VERIFIED_RESOLVED"
            if alert.get("resolved_verified") is True
            else "NOT_CONFIRMED_RESOLVED"
        )
        if alert.get("source_updated_at"):
            alert["source_updated_at"] = _to_utc(alert["source_updated_at"])
        return alert

    def _collect_source(
        self,
        source: dict,
        collector,
        cursor: datetime,
        now: datetime,
    ) -> tuple[list[dict], bool]:
        try:
            alerts = collector(cursor, now) if source["source_id"] == "nvd_cve" else collector(cursor)
            records = [self._persist(alert) for alert in alerts]
            publication_dates = [
                published
                for alert in alerts
                if (published := _to_utc(alert.get("published_at")))
            ]
            self.database.record_source_health(
                _source_record(
                    source,
                    ok=True,
                    count=len(records),
                    last_published_article_at=(
                        max(publication_dates) if publication_dates else None
                    ),
                )
            )
            return records, True
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            LOG.warning(
                "Security source %s failed (%s)",
                source["source_id"],
                type(exc).__name__,
            )
            self.database.record_source_health(
                _source_record(
                    source,
                    ok=False,
                    error=type(exc).__name__,
                )
            )
            return [], False

    def run(self) -> dict[str, int | str]:
        now = utc_now()
        source_collectors = {
            "cisa_kev": self._collect_cisa_kev,
            "nvd_cve": self._collect_nvd,
            "cert_cc": self._collect_cert_cc,
            "slcert": self._collect_slcert,
            "github_advisories": self._collect_github_advisories,
        }
        detected = 0
        red_detected = 0
        orange_detected = 0
        blue_detected = 0
        green_detected = 0
        duplicates_removed = 0
        unique_incident_ids = set()
        updates_queued = 0
        severity_escalations = 0
        alerts_queued = 0
        attempted = 0
        failed_sources = 0
        for source in SECURITY_SOURCES:
            cursor = _to_utc(
                self.database.get_state(
                    f"security_source_cursor:{source['source_id']}"
                )
            ) or (now - timedelta(hours=24))
            alerts, ok = self._collect_source(
                source,
                source_collectors[source["source_id"]],
                cursor,
                now,
            )
            attempted += 1
            failed_sources += int(not ok)
            if alerts:
                filtered = filter_security_alerts(alerts)
                qualified_alerts = filtered["alerts"]
                persisted = self.database.enqueue_security_alerts(qualified_alerts)
                detected += len(alerts)
                unique_incident_ids.update(
                    alert["alert_id"] for alert in alerts if alert.get("alert_id")
                )
                red_detected += persisted.get("red", 0)
                orange_detected += persisted.get("orange", 0)
                blue_detected += persisted.get("blue", 0)
                green_detected += persisted.get("green", 0)
                duplicates_removed += persisted.get(
                    "suppressed", persisted.get("duplicates", 0)
                )
                updates_queued += persisted.get("updated", 0)
                severity_escalations += persisted.get("severity_escalated", 0)
                alerts_queued += persisted.get("enqueued", 0)
            if ok:
                self.database.set_state(
                    f"security_source_cursor:{source['source_id']}",
                    now,
                )
        delivery = self._deliver_pending()
        if failed_sources == 0:
            self.database.set_state("last_security_monitor_success", now)
        metrics = {
            "security_health_status": (
                "DEGRADED"
                if failed_sources
                else (
                    "NO_QUALIFYING_INCIDENTS"
                    if detected == 0
                    else "HEALTHY"
                )
            ),
            "security_sources_attempted": attempted,
            "security_sources_failed": failed_sources,
            "security_alerts_detected": detected,
            "security_events_collected": detected,
            "security_alerts_delivered": delivery["sent"],
            "security_notification_batches_sent": delivery["sent"],
            "security_alert_delivery_failures": delivery["failed"],
            "security_sinhala_validation_failures": delivery[
                "sinhala_validation_failures"
            ],
            "security_incomplete_bilingual_alerts": delivery[
                "incomplete_bilingual_alerts"
            ],
            "security_alerts_queued": alerts_queued,
            "security_alert_updates_queued": updates_queued,
            "security_severity_escalations": severity_escalations,
            "red_alerts_detected": red_detected,
            "orange_alerts_detected": orange_detected,
            "blue_alerts_detected": blue_detected,
            "green_alerts_detected": green_detected,
            "security_unique_incidents": len(unique_incident_ids),
            "security_duplicate_alerts_suppressed": duplicates_removed,
            "security_duplicate_events_removed": duplicates_removed,
            "security_incidents_delivered": delivery["incidents_sent"],
            "security_incidents_failed": delivery["incidents_failed"],
            "security_alert_updates_sent": delivery["updates_sent"],
            "security_telegram_message_parts_sent": delivery["parts_sent"],
            "security_alert_retries": delivery["retries"],
            "security_alerts_pending": delivery["pending"],
            "security_alerts_failed": delivery["failed_records"],
            "red_alerts_delivered": delivery["red"],
            "orange_alerts_delivered": delivery["orange"],
            "blue_alerts_delivered": delivery["blue"],
            "green_alerts_delivered": delivery["green"],
            "security_events_selected": delivery["selected"],
            "security_events_retained": delivery["retained"],
        }
        self.database.set_state("last_security_run_metrics", metrics)
        return metrics

    def _deliver_pending(self) -> dict[str, int]:
        pending = self.database.claim_pending_security_alerts(limit=40)
        if not pending:
            status_metrics = self.database.get_security_alert_metrics()
            return {
                "sent": 0,
                "failed": 0,
                "red": 0,
                "orange": 0,
                "blue": 0,
                "green": 0,
                "selected": 0,
                "retained": 0,
                "queued": 0,
                "incidents_sent": 0,
                "incidents_failed": 0,
                "updates_sent": 0,
                "parts_sent": 0,
                "retries": 0,
                "pending": (
                    status_metrics.get("pending", 0)
                    + status_metrics.get("retry", 0)
                    + status_metrics.get("sending", 0)
                ),
                "failed_records": status_metrics.get("failed", 0),
                "sinhala_validation_failures": 0,
                "incomplete_bilingual_alerts": 0,
            }

        ranked = sorted(
            pending,
            key=lambda alert: (
                security_priority_rank(alert),
                str(alert.get("alert_id") or ""),
            ),
            reverse=True,
        )
        selected = ranked[:2]
        unselected = ranked[2:]
        release = getattr(
            self.database,
            "release_pending_security_alerts",
            None,
        )
        if release:
            release([alert["alert_id"] for alert in unselected])

        message_ids = []
        batch_id = ""
        sinhala_validation_failures = 0
        try:
            messages = format_security_alerts(selected)
            if any(
                telegram_text_length(message) > SAFE_MESSAGE_LIMIT
                for message in messages
            ):
                raise ValueError("Consolidated security alert exceeds Telegram message limit")
            batch_id = hashlib.sha256(
                "\n".join(messages).encode("utf-8")
            ).hexdigest()
            alert_ids = [alert["alert_id"] for alert in selected]
            part_indexes = {
                int(alert.get("delivery_part_index") or 0)
                for alert in selected
            }
            stored_batch_ids = {
                alert.get("delivery_batch_id") for alert in selected
            }
            stored_ids = selected[0].get("delivery_message_ids") or []
            resume_index = next(iter(part_indexes)) if len(part_indexes) == 1 else 0
            can_resume = (
                len(stored_batch_ids) == 1
                and next(iter(stored_batch_ids)) == batch_id
                and len(part_indexes) == 1
                and len(stored_ids) == resume_index
                and 0 <= resume_index <= len(messages)
                and all(
                    alert.get("delivery_message_ids") == stored_ids
                    for alert in selected
                )
            )
            if can_resume:
                message_ids = list(stored_ids)
            else:
                resume_index = 0
                progress = self.database.record_security_alert_progress(
                    alert_ids,
                    batch_id=batch_id,
                    next_part_index=0,
                    total_parts=len(messages),
                    message_ids=[],
                )
                if progress != len(selected):
                    raise RuntimeError("Unable to initialize security delivery progress")
            for index in range(resume_index, len(messages)):
                part_ids = self.telegram.send_html_messages([messages[index]])
                if len(part_ids) != 1:
                    raise RuntimeError(
                        "Telegram did not return exactly one message ID for a part"
                    )
                message_ids.extend(part_ids)
                progress = self.database.record_security_alert_progress(
                    alert_ids,
                    batch_id=batch_id,
                    next_part_index=index + 1,
                    total_parts=len(messages),
                    message_ids=message_ids,
                )
                if progress != len(selected):
                    raise RuntimeError("Unable to persist security delivery progress")
        except Exception as exc:
            sinhala_validation_failures = int(
                isinstance(exc, BilingualAlertValidationError)
            )
            for alert in selected:
                self.database.finish_security_alert(
                    alert["alert_id"],
                    succeeded=False,
                    attempts=alert.get("delivery_attempts", 1),
                    error=type(exc).__name__,
                )
            LOG.error(
                "Consolidated security alert delivery failed (error_type=%s)",
                type(exc).__name__,
            )
            failed = 1
            delivered = 0
        else:
            delivered = 1
            failed = 0
            for alert in selected:
                self.database.finish_security_alert(
                    alert["alert_id"],
                    succeeded=True,
                    attempts=alert.get("delivery_attempts", 1),
                    message_ids=message_ids,
                    parts_sent=len(messages),
                    parts_total=len(messages),
                )

        status_metrics = self.database.get_security_alert_metrics()
        incidents_sent = len(selected) if delivered else 0
        incidents_failed = len(selected) if failed else 0
        updates_sent = (
            sum(bool(alert.get("delivery_update_kind")) for alert in selected)
            if delivered
            else 0
        )
        if delivered:
            LOG.info(
                "Security briefing delivered incidents=%d parts=%d retried=%d",
                incidents_sent,
                len(message_ids),
                sum(
                    int(alert.get("delivery_attempts") or 0) > 1
                    for alert in selected
                ),
            )
        return {
            "sent": delivered,
            "failed": failed,
            "red": sum(
                delivered
                if str(alert.get("severity") or "").upper() == "RED"
                else 0
                for alert in selected
            ),
            "orange": sum(
                delivered
                if str(alert.get("severity") or "").upper() == "ORANGE"
                else 0
                for alert in selected
            ),
            "blue": sum(
                delivered
                if str(alert.get("severity") or "").upper() == "BLUE"
                else 0
                for alert in selected
            ),
            "green": sum(
                delivered
                if str(alert.get("severity") or "").upper() == "GREEN"
                else 0
                for alert in selected
            ),
            "selected": len(selected),
            "retained": len(unselected),
            "queued": len(selected),
            "incidents_sent": incidents_sent,
            "incidents_failed": incidents_failed,
            "updates_sent": updates_sent,
            "parts_sent": len(message_ids),
            "retries": sum(
                int(alert.get("delivery_attempts") or 0) > 1
                for alert in selected
            ),
            "pending": (
                status_metrics.get("pending", 0)
                + status_metrics.get("retry", 0)
                + status_metrics.get("sending", 0)
            ),
            "failed_records": status_metrics.get("failed", 0),
            "sinhala_validation_failures": sinhala_validation_failures,
            "incomplete_bilingual_alerts": sinhala_validation_failures,
        }
