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
    format_security_alert,
    format_security_alerts,
)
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


def classify_security_event(event: dict) -> str:
    sources = event.get("sources") or []
    def has_verified_source(source_id: str) -> bool:
        domains = {
            "cisa": ("cisa.gov",),
            "cisa_kev": ("cisa.gov",),
            "nvd_cve": ("nist.gov",),
            "cert_cc": ("cert.org",),
            "slcert": ("slcert.gov.lk",),
            "github_advisories": ("github.com",),
        }.get(source_id, ())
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


class SecurityMonitorService:
    def __init__(self, database, telegram, session=None):
        self.database = database
        self.telegram = telegram
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "NewsbotSecurityMonitor/1.0",
                "Accept": "application/json, application/atom+xml, "
                "application/xml, text/html",
            }
        )

    def _get_json(self, url: str, params: dict | None = None):
        validate_public_http_url(url)
        response = self.session.get(url, params=params, timeout=(5, 20))
        response.raise_for_status()
        return response.json()

    def _get_text(self, url: str):
        validate_public_http_url(url)
        response = self.session.get(url, timeout=(5, 20))
        response.raise_for_status()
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
                "english_explanation": (
                    "Known exploitation is documented by CISA; current exploitation "
                    "status is not established by this catalog entry."
                ),
                "sinhala_explanation": (
                    "CISA විසින් මෙම අවදානම භාවිත කර ඇති බවට වාර්තා කර ඇත. "
                    "දැනටත් ප්‍රහාර සිදුවන බව මෙම සටහනෙන් තහවුරු නොවේ."
                ),
                "english_actions": DEFENSIVE_ACTION_EN,
                "sinhala_actions": DEFENSIVE_ACTION_SI,
                "confidence": "OFFICIAL CISA CATALOG",
                "detection_time": item.get("dateAdded"),
                "published_at": added,
                "sources": [
                    {
                        "source_id": "cisa_kev",
                        "name": "CISA Known Exploited Vulnerabilities",
                        "url": CISA_KEV_URL,
                    },
                    {"name": "NIST NVD CVE record", "url": url},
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
                        "මෙම දැනුම්දීම NVD හි බරපතළතා ඇගයීම මත පදනම් වේ. "
                        "CVSS අගය පමණක් අවදානම භාවිත කරන බවට සාක්ෂියක් නොවේ."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "confidence": "OFFICIAL NVD RECORD",
                    "published_at": _to_utc(
                        cve.get("lastModified") or cve.get("published")
                    ),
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
                        "මෙය ආරක්ෂක උපදේශන දැනුම්දීමකි; සක්‍රීය ප්‍රහාරයක් සිදුවන "
                        "බවට සාක්ෂියක් නොවේ."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "confidence": "OFFICIAL CERT/CC NOTE",
                    "sources": [
                        {
                            "source_id": "cert_cc",
                            "name": "CERT/CC Vulnerability Notes",
                            "url": url,
                        }
                    ],
                    "published_at": published,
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
                        "සමාලෝචනය කළ උපදේශනයක් පමණක් සක්‍රීය ප්‍රහාරයක් පිළිබඳ "
                        "සාක්ෂියක් නොවේ."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
                    "confidence": "GITHUB REVIEWED ADVISORY",
                    "sources": [
                        {
                            "source_id": "github_advisories",
                            "name": "GitHub Security Advisory",
                            "url": url,
                        }
                    ],
                    "published_at": published,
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
                        "තහවුරු කළ තොරතුරු සඳහා ශ්‍රී ලංකා CERT හි මුල් උපදේශනය "
                        "පරීක්ෂා කරන්න."
                    ),
                    "english_actions": DEFENSIVE_ACTION_EN,
                    "sinhala_actions": DEFENSIVE_ACTION_SI,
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

    def run(self) -> dict[str, int]:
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
        unique_incidents = 0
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
                persisted = self.database.enqueue_security_alerts(alerts)
                detected += len(alerts)
                red_detected += persisted.get("red", 0)
                orange_detected += persisted.get("orange", 0)
                blue_detected += persisted.get("blue", 0)
                green_detected += persisted.get("green", 0)
                duplicates_removed += persisted.get("duplicates", 0)
                unique_incidents += (
                    persisted.get("enqueued", 0)
                    + persisted.get("duplicates", 0)
                )
            if ok:
                self.database.set_state(
                    f"security_source_cursor:{source['source_id']}",
                    now,
                )
        delivery = self._deliver_pending()
        if failed_sources == 0:
            self.database.set_state("last_security_monitor_success", now)
        metrics = {
            "security_sources_attempted": attempted,
            "security_sources_failed": failed_sources,
            "security_alerts_detected": detected,
            "security_events_collected": detected,
            "security_alerts_delivered": delivery["sent"],
            "security_alert_delivery_failures": delivery["failed"],
            "red_alerts_detected": red_detected,
            "orange_alerts_detected": orange_detected,
            "blue_alerts_detected": blue_detected,
            "green_alerts_detected": green_detected,
            "security_unique_incidents": unique_incidents,
            "security_duplicate_events_removed": duplicates_removed,
            "red_alerts_delivered": delivery["red"],
            "orange_alerts_delivered": delivery["orange"],
            "security_events_selected": delivery["selected"],
            "security_events_retained": delivery["retained"],
        }
        self.database.set_state("last_security_run_metrics", metrics)
        return metrics

    def _deliver_pending(self) -> dict[str, int]:
        pending = self.database.claim_pending_security_alerts(limit=40)
        if not pending:
            return {
                "sent": 0,
                "failed": 0,
                "red": 0,
                "orange": 0,
                "blue": 0,
                "green": 0,
                "selected": 0,
                "retained": 0,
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

        try:
            messages = format_security_alerts(selected)
            if any(
                telegram_text_length(message) > SAFE_MESSAGE_LIMIT
                for message in messages
            ):
                raise ValueError("Consolidated security alert exceeds Telegram message limit")
            self.telegram.send_html_messages(messages)
        except Exception as exc:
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
        }
