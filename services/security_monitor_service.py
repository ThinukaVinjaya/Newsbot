from __future__ import annotations

import hashlib
import logging
import random
import re
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import certifi
import feedparser
import requests
import urllib3
from bs4 import BeautifulSoup
from requests.structures import CaseInsensitiveDict

from collectors.article_extractor import _resolve_public_ip
from services.telegram_formatters import (
    format_security_alert,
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
    "cisa_advisories": ("cisa.gov",),
    "nvd_cve": ("nist.gov",),
    "cert_cc": ("cert.org",),
    "slcert": ("slcert.gov.lk",),
    "github_advisories": ("github.com",),
    "bleepingcomputer": ("bleepingcomputer.com",),
    "the_record": ("therecord.media",),
    "securityweek": ("securityweek.com",),
    "the_hacker_news": ("thehackernews.com", "feeds.feedburner.com"),
    "microsoft_security": ("microsoft.com",),
    "google_security": ("security.googleblog.com", "blog.google"),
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
SECURITY_RETRY_MAX_DELAY_SECONDS = 4
SECURITY_REQUEST_MAX_DURATION_SECONDS = 40
SECURITY_RESPONSE_MAX_BYTES = 20 * 1024 * 1024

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


class SecurityPipelineCancelled(RuntimeError):
    pass


class SecurityCancellation:
    def __init__(
        self,
        deadline_seconds: int,
        event: threading.Event | None = None,
    ) -> None:
        self.event = event or threading.Event()
        self.deadline_monotonic = time.monotonic() + deadline_seconds
        self.requested_at: datetime | None = None
        self.reason: str | None = None

    def request(self, reason: str = "monitor_timeout") -> None:
        if not self.event.is_set():
            self.requested_at = utc_now()
            self.reason = reason
            self.event.set()

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline_monotonic - time.monotonic())

    def check(self) -> None:
        if self.event.is_set():
            raise SecurityPipelineCancelled(self.reason or "cancelled")
        if self.remaining_seconds() <= 0:
            self.request("deadline_exceeded")
            raise SecurityPipelineCancelled("deadline_exceeded")

    def wait(self, seconds: float) -> None:
        self.check()
        self.event.wait(min(max(0.0, seconds), self.remaining_seconds()))
        self.check()


SEVERITY_LABEL_MAP = {
    "RED": "CRITICAL",
    "ORANGE": "HIGH",
    "BLUE": "MEDIUM",
    "GREEN": "LOW",
}


def severity_label_for(severity: object) -> str:
    return SEVERITY_LABEL_MAP.get(str(severity or "").upper(), "MEDIUM")


SECURITY_NEWS_SOURCES = (
    {
        "source_id": "cisa_advisories",
        "name": "CISA Cybersecurity Advisories",
        "feed_url": "https://www.cisa.gov/cybersecurity-advisories/all.xml",
        "source_type": "rss",
    },
    {
        "source_id": "bleepingcomputer",
        "name": "BleepingComputer",
        "feed_url": "https://www.bleepingcomputer.com/feed/",
        "source_type": "rss",
    },
    {
        "source_id": "the_record",
        "name": "The Record",
        "feed_url": "https://therecord.media/feed",
        "source_type": "rss",
    },
    {
        "source_id": "securityweek",
        "name": "SecurityWeek",
        "feed_url": "https://feeds.feedburner.com/securityweek",
        "source_type": "rss",
    },
    {
        "source_id": "the_hacker_news",
        "name": "The Hacker News",
        "feed_url": "https://feeds.feedburner.com/TheHackersNews",
        "source_type": "rss",
    },
    {
        "source_id": "microsoft_security",
        "name": "Microsoft Security Blog",
        "feed_url": "https://www.microsoft.com/en-us/security/blog/feed/",
        "source_type": "rss",
    },
    {
        "source_id": "google_security",
        "name": "Google Security Blog",
        "feed_url": "https://security.googleblog.com/feeds/posts/default",
        "source_type": "rss",
    },
)

CYBERATTACK_TYPE_LABELS = {
    "ransomware": "Ransomware Attack",
    "data_breach": "Data Breach",
    "government_cyberattack": "Government Cyberattack / Espionage",
    "critical_infrastructure": "Critical Infrastructure Attack",
    "malware_campaign": "Malware & Cybercrime",
    "supply_chain": "Supply Chain Attack",
    "zero_day": "Zero-Day Exploit",
    "global_cyber_incident": "Major Cyber Incident",
    "security_incident": "Security Incident",
}


def _cyberattack_identifier(title: str, link: str) -> str:
    match = CVE_PATTERN.search(title)
    if match:
        return match.group(0).upper()
    digest = hashlib.sha256(f"{title.lower()}|{link}".encode("utf-8")).hexdigest()[:12].upper()
    return f"CYBER-{digest}"


def collect_cyberattack_news_feeds(
    session=None,
    *,
    max_age_hours: int = 48,
    gemini_service=None,
) -> list[dict]:
    """Discover real-world cyberattack news (ransomware, breaches, APT, supply-chain) without requiring a CVE."""
    client = session or requests.Session()
    cutoff = utc_now() - timedelta(hours=max_age_hours)
    discovered: list[dict] = []
    for source in SECURITY_NEWS_SOURCES:
        try:
            response = client.get(source["feed_url"], timeout=(4, 12))
            response.raise_for_status()
            parsed = feedparser.parse(response.content)
        except Exception as exc:
            LOG.warning(
                "Cyberattack news feed failed source=%s error=%s",
                source["source_id"],
                type(exc).__name__,
            )
            continue
        for entry in parsed.entries[:30]:
            title = str(entry.get("title") or "").strip()
            link = str(entry.get("link") or "").strip()
            summary = BeautifulSoup(str(entry.get("summary") or ""), "html.parser").get_text(" ", strip=True)
            published = parse_date(entry.get("published") or entry.get("updated"))
            if not title or not link:
                continue
            if published is not None and published < cutoff:
                continue
            classification = classify_cyberattack_incident(
                {"threat": title, "what_happened": summary, "sources": [{"url": link}]}
            )
            if classification["attack_type"] == "security_incident":
                continue
            attack_type = classification["attack_type"]
            attack_label = CYBERATTACK_TYPE_LABELS.get(attack_type, "Major Cyber Incident")
            identifier = _cyberattack_identifier(title, link)
            what_happened = summary or title
            why_it_matters = (
                f"Reported {attack_label.lower()} from {source['name']}. "
                "Review confirmed impact and apply recommended defensive measures."
            )
            sinhala_explanation = (
                f"{source['name']} වාර්තාවට අනුව {attack_label} සිදුවීමක් ({title}) වාර්තා වී ඇත. "
                "බලපෑමට ලක්වූ පද්ධති සහ නිල තහවුරු කිරීම් මුල් මූලාශ්‍රයෙන් පරීක්ෂා කරන්න."
            )
            sinhala_why_it_matters = (
                "මෙම සයිබර් ප්‍රහාරය හෝ තර්ජනය ඔබගේ පද්ධතිවලට අදාළදැයි පරීක්ෂා කර ආරක්ෂක පියවර යොදන්න."
            )
            affected_systems: list[str] = []
            protective_actions = [DEFENSIVE_ACTION_EN]
            if gemini_service is not None and callable(getattr(gemini_service, "analyze_security_incident", None)):
                try:
                    enriched = gemini_service.analyze_security_incident(
                        title=title,
                        summary=what_happened,
                        source_name=source["name"],
                        url=link,
                    )
                    if isinstance(enriched, dict):
                        what_happened = str(enriched.get("what_happened") or what_happened).strip()
                        why_it_matters = str(enriched.get("why_it_matters") or why_it_matters).strip()
                        sinhala_explanation = str(enriched.get("sinhala_explanation") or sinhala_explanation).strip()
                        if isinstance(enriched.get("affected_systems"), list):
                            affected_systems = [str(x).strip() for x in enriched["affected_systems"] if str(x).strip()]
                        if isinstance(enriched.get("protective_actions"), list) and enriched["protective_actions"]:
                            protective_actions = [str(x).strip() for x in enriched["protective_actions"] if str(x).strip()]
                except Exception as exc:
                    LOG.warning("Gemini cyberattack enrichment failed source=%s error=%s", source["source_id"], type(exc).__name__)
            discovered.append({
                "source_id": source["source_id"],
                "source_name": source["name"],
                "identifier": identifier,
                "threat": title,
                "what_happened": what_happened,
                "why_it_matters": why_it_matters,
                "affected_systems": affected_systems,
                "protective_actions": protective_actions,
                "english_explanation": what_happened,
                "sinhala_explanation": sinhala_explanation,
                "sinhala_why_it_matters": sinhala_why_it_matters,
                "english_actions": protective_actions[0],
                "sinhala_actions": DEFENSIVE_ACTION_SI,
                "recommended_actions_users_si": DEFENSIVE_ACTION_SI,
                "attack_type": attack_type,
                "attack_type_label": attack_label,
                "incident_status": classification["incident_status"],
                "confidence": f"{source['name'].upper()} REPORT",
                "requires_cve": False,
                "published_at": published,
                "sources": [{"source_id": source["source_id"], "name": source["name"], "url": link}],
            })
    return discovered


def score_security_alert(alert: dict) -> dict:
    """Deterministic S0-S3 qualification; CVSS is only one impact hint."""
    text = " ".join(
        str(alert.get(field) or "")
        for field in ("threat", "title", "what_happened", "summary", "description")
    ).lower()

    active = (
        alert.get("active_exploitation_verified") is True
        or (
            bool(ACTIVE_EXPLOITATION_PATTERN.search(text))
            and not bool(NEGATED_EXPLOITATION_PATTERN.search(text))
        )
    )
    zero_day = "zero-day" in text or "zero day" in text
    affected = alert.get("affected_systems") or alert.get("affected_products") or []
    widely_used = any(
        term in text
        for term in (
            "windows", "android", "chrome", "apple", "ios", "macos",
            "linux kernel", "openssh", "openssl", "apache", "nginx",
            "exchange", "sharepoint", "kubernetes", "docker",
            "github", "npm", "python", "google", "cloud",
        )
    )
    reach = 3 if len(affected) >= 2 or widely_used else 2 if affected else 1
    cvss_score = None
    if alert.get("cvss_score") is not None:
        try:
            cvss_score = float(alert["cvss_score"])
        except (TypeError, ValueError):
            cvss_score = None
    has_high_impact_signal = (
        active
        or zero_day
        or "ransomware" in text
        or "data breach" in text
        or "supply-chain" in text
        or "supply chain" in text
        or "critical infrastructure" in text
        or "government cyberattack" in text
        or "state-sponsored" in text
        or "remote code execution" in text
        or "authentication bypass" in text
    )
    impact = (
        3
        if has_high_impact_signal
        else 2
        if (cvss_score is not None and cvss_score >= 7.0)
        or alert.get("cisa_known_exploited") is True
        else 1
    )
    relevance = 3 if reach >= 2 else 1
    actions = alert.get("protective_actions") or alert.get("english_actions") or []
    actionability = 3 if actions else 1
    sources = alert.get("sources") or []
    evidence = 3 if len(sources) >= 2 else 2 if sources else 0
    novel = 1 if alert.get("what_changed") or alert.get("detection_time") else 0
    urgency = 3 if active or zero_day else 2 if (actions and impact >= 2) else 1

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


def assess_cybersecurity_risk(event: dict) -> dict:
    """Compute an evidence-weighted cybersecurity risk assessment separate from CVSS alone."""
    qualification = score_security_alert(event)
    dims = qualification["dimensions"]
    active = event.get("active_exploitation_verified") is True
    kev = event.get("cisa_known_exploited") is True
    weights = {
        "technical_severity": 0.20,
        "exploitation_evidence": 0.30,
        "attack_activity": 0.15,
        "affected_population": 0.15,
        "mitigation_availability": 0.10,
        "source_reliability": 0.10,
    }
    tech_norm = dims["impact"] / 3.0
    exploit_norm = 1.0 if active else (0.75 if kev else 0.0)
    attack_norm = 1.0 if active else (0.5 if dims["urgency"] >= 3 else 0.2)
    pop_norm = dims["reach"] / 3.0
    mitigation_norm = 1.0 if dims["actionability"] >= 2 else 0.3
    source_norm = dims["evidence"] / 3.0

    risk_score = round(
        100.0
        * (
            weights["technical_severity"] * tech_norm
            + weights["exploitation_evidence"] * exploit_norm
            + weights["attack_activity"] * attack_norm
            + weights["affected_population"] * pop_norm
            + weights["mitigation_availability"] * mitigation_norm
            + weights["source_reliability"] * source_norm
        ),
        1,
    )
    if active and risk_score >= 70.0:
        operational_urgency = "CRITICAL"
    elif (active or kev or dims["impact"] >= 3) and risk_score >= 50.0:
        operational_urgency = "HIGH"
    elif risk_score >= 30.0:
        operational_urgency = "MEDIUM"
    else:
        operational_urgency = "LOW"
    return {
        "risk_score": risk_score,
        "operational_urgency": operational_urgency,
        "weights": weights,
        "security_level": qualification["level"],
    }


def classify_cyberattack_incident(event: dict) -> dict:
    """Classify real-world cyberattack news (ransomware, breach, APT, supply-chain) without requiring a CVE."""
    text = " ".join(
        str(event.get(field) or "")
        for field in ("threat", "title", "what_happened", "summary", "description")
    ).lower()
    attack_type = "security_incident"
    for label, keywords in (
        ("ransomware", ("ransomware", "extortion", "encrypted systems")),
        ("critical_infrastructure", ("critical infrastructure", "power grid", "electricity", "hospital", "healthcare", "telecom", "banking", "water utility")),
        ("data_breach", ("data breach", "customer data", "records exposed", "leaked", "personal information")),
        ("supply_chain", ("supply-chain", "supply chain", "compromised package", "third-party service")),
        ("government_cyberattack", ("government", "ministry", "federal agency", "apt", "nation-state", "cyber espionage", "state-sponsored")),
        ("zero_day", ("zero-day", "zero day", "actively exploited")),
        ("malware_campaign", ("malware", "botnet", "trojan", "infostealer", "spyware", "phishing", "ddos")),
        ("global_cyber_incident", ("cyberattack", "cyber attack", "cyber incident")),
    ):
        if any(kw in text for kw in keywords):
            attack_type = label
            break

    confirmed = bool(
        event.get("incident_confirmed") is True
        or event.get("active_exploitation_verified") is True
        or str(event.get("confidence_status") or "").upper() in {"VERIFIED", "CORROBORATED"}
    )
    disputed = str(event.get("confidence_status") or "").upper() == "DISPUTED"
    if disputed:
        incident_status = "DISPUTED"
    elif confirmed:
        incident_status = "CONFIRMED_INCIDENT"
    elif event.get("sources"):
        incident_status = "CREDIBLE_REPORTED"
    else:
        incident_status = "UNVERIFIED"
    return {
        "attack_type": attack_type,
        "incident_status": incident_status,
        "requires_cve": False,
    }


def qualify_security_alert(alert: dict) -> dict:
    qualification = score_security_alert(alert)
    alert = dict(alert)
    alert["security_level"] = qualification["level"]
    alert["security_qualification_score"] = qualification["score"]
    alert["security_score_dimensions"] = qualification["dimensions"]
    alert["severity_label"] = severity_label_for(alert.get("severity"))
    return alert


def filter_security_alerts(alerts: list[dict]) -> dict:
    """Separate immediate alerts (S0/S1) from digest items (S2) and low/ignored (S3/IGNORE)."""
    qualified = []
    digest_items = []
    counts = {"S0": 0, "S1": 0, "S2": 0, "S3": 0, "IGNORE": 0}
    for raw_alert in alerts:
        alert = qualify_security_alert(raw_alert)
        level = alert["security_level"]
        counts[level] = counts.get(level, 0) + 1
        if level in {"S0", "S1"}:
            alert["delivery_route"] = "IMMEDIATE"
            qualified.append(alert)
        elif level == "S2":
            alert["delivery_route"] = "DIGEST"
            digest_items.append(alert)
        elif alert.get("severity") == "GREEN" and alert.get("resolved_verified") is True:
            alert["delivery_route"] = "IMMEDIATE"
            qualified.append(alert)
    return {"alerts": qualified, "digest_items": digest_items, "counts": counts}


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
    if (
        event.get("requires_cve") is False
        and event.get("attack_type") in {
            "ransomware",
            "data_breach",
            "critical_infrastructure",
            "government_cyberattack",
            "supply_chain",
            "zero_day",
        }
        and event.get("incident_status") in {"CONFIRMED_INCIDENT", "CREDIBLE_REPORTED"}
        and any(
            has_verified_source(source.get("source_id", ""))
            for source in sources
            if isinstance(source, dict)
        )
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
    def __init__(
        self,
        database,
        telegram,
        session=None,
        github_token="",
        cancellation: SecurityCancellation | None = None,
        gemini_service=None,
    ):
        self.database = database
        self.telegram = telegram
        self.github_token = str(github_token or "").strip()
        self.cancellation = cancellation or SecurityCancellation(600)
        self.gemini_service = gemini_service
        self._uses_default_session = session is None
        self.session = session or requests.Session()
        self.progress_metrics: dict[str, object] = {}
        self.request_metrics = {
            "source_request_count": 0,
            "source_request_attempt_count": 0,
            "source_request_attempts_by_source": {},
            "source_timeout_count": 0,
            "source_error_count": 0,
            "source_request_duration_seconds": {},
            "source_request_counts_by_source": {},
            "source_timeout_counts_by_source": {},
            "source_errors_by_source": {},
            "source_failure_reasons_by_source": {},
        }
        self.source_metrics: dict[str, dict] = {}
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
    def _sanitized_failure_reason(exc: Exception) -> str:
        exception_types = []
        current: BaseException | None = exc
        errno = None
        while current is not None and len(exception_types) < 4:
            name = type(current).__name__
            if name not in exception_types:
                exception_types.append(name)
            current_errno = getattr(current, "errno", None)
            if isinstance(current_errno, int):
                errno = current_errno
            current = current.__cause__ or current.__context__
        reason = " caused_by ".join(exception_types)
        if errno is not None:
            reason += f" errno={errno}"
        return reason

    @staticmethod
    def _retry_delay(attempt: int, response=None) -> float:
        delay = min(
            SECURITY_RETRY_MAX_DELAY_SECONDS,
            0.5 * (2 ** (attempt - 1))
            * random.uniform(0.8, 1.2),
        )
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
        source_id = self._source_id_for_url(url)
        connect_timeout, read_timeout = SECURITY_SOURCE_TIMEOUTS.get(
            source_id,
            (5, 15),
        )
        request_started = time.monotonic()
        request_deadline = min(
            request_started + SECURITY_REQUEST_MAX_DURATION_SECONDS,
            self.cancellation.deadline_monotonic,
        )
        request_headers = None
        if (urlsplit(url).hostname or "").lower() == "api.github.com":
            request_headers = {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            if self.github_token:
                request_headers["Authorization"] = f"Bearer {self.github_token}"
        self.request_metrics["source_request_count"] += 1
        self.request_metrics["source_request_counts_by_source"][source_id] = (
            self.request_metrics["source_request_counts_by_source"].get(
                source_id,
                0,
            )
            + 1
        )
        try:
            self.cancellation.check()
            for attempt in range(1, SECURITY_REQUEST_MAX_ATTEMPTS + 1):
                self.cancellation.check()
                remaining = request_deadline - time.monotonic()
                if remaining <= 0:
                    raise requests.Timeout(
                        f"Security source {source_id} request deadline exceeded"
                    )
                connect_budget = min(connect_timeout, remaining / 2)
                read_budget = min(
                    read_timeout,
                    max(0.0, remaining - connect_budget),
                )
                request_kwargs = {
                    "params": params,
                    "timeout": (connect_budget, read_budget),
                    "stream": True,
                }
                if request_headers:
                    request_kwargs["headers"] = request_headers
                self.request_metrics["source_request_attempt_count"] += 1
                attempts_by_source = self.request_metrics[
                    "source_request_attempts_by_source"
                ]
                attempts_by_source[source_id] = (
                    attempts_by_source.get(source_id, 0) + 1
                )
                try:
                    if self._uses_default_session:
                        headers = dict(self.session.headers)
                        headers.update(request_headers or {})
                        response = self._get_pinned_response(
                            url,
                            headers,
                            request_kwargs["timeout"],
                            request_deadline,
                            params=params,
                        )
                    else:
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
                        delay = min(
                            self._retry_delay(attempt, response),
                            max(0.0, request_deadline - time.monotonic()),
                        )
                        LOG.warning(
                            "Security source %s returned HTTP %d; retrying "
                            "attempt %d/%d after %.1f seconds",
                            source_id,
                            status_code,
                            attempt + 1,
                            SECURITY_REQUEST_MAX_ATTEMPTS,
                            delay,
                        )
                        close = getattr(response, "close", None)
                        if close:
                            close()
                        self.cancellation.wait(delay)
                        continue
                    response.raise_for_status()
                    self._read_bounded_response(
                        response,
                        source_id,
                        request_deadline,
                    )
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
                            )
                        ) == "0"
                    )
                    if not retryable or attempt == SECURITY_REQUEST_MAX_ATTEMPTS:
                        raise
                    delay = min(
                        self._retry_delay(attempt, response),
                        max(0.0, request_deadline - time.monotonic()),
                    )
                    self.cancellation.wait(delay)
                except (
                    requests.Timeout,
                    requests.ConnectionError,
                    TimeoutError,
                ) as exc:
                    if attempt == SECURITY_REQUEST_MAX_ATTEMPTS:
                        raise
                    delay = min(
                        self._retry_delay(attempt),
                        max(0.0, request_deadline - time.monotonic()),
                    )
                    LOG.warning(
                        "Security source %s request failed (%s); retrying "
                        "attempt %d/%d after %.1f seconds",
                        source_id,
                        type(exc).__name__,
                        attempt + 1,
                        SECURITY_REQUEST_MAX_ATTEMPTS,
                        delay,
                    )
                    self.cancellation.wait(delay)
            raise requests.Timeout(
                f"Security source {source_id} request deadline exceeded"
            )
        except SecurityPipelineCancelled:
            raise
        except (requests.Timeout, TimeoutError) as exc:
            self.request_metrics["source_timeout_count"] += 1
            timeouts = self.request_metrics["source_timeout_counts_by_source"]
            timeouts[source_id] = timeouts.get(source_id, 0) + 1
            self.request_metrics["source_failure_reasons_by_source"][
                source_id
            ] = self._sanitized_failure_reason(exc)
            raise
        except Exception as exc:
            self.request_metrics["source_error_count"] += 1
            errors = self.request_metrics["source_errors_by_source"]
            errors[source_id] = errors.get(source_id, 0) + 1
            reasons = self.request_metrics[
                "source_failure_reasons_by_source"
            ]
            reasons[source_id] = self._sanitized_failure_reason(exc)
            raise
        finally:
            elapsed = time.monotonic() - request_started
            durations = self.request_metrics["source_request_duration_seconds"]
            durations[source_id] = round(
                durations.get(source_id, 0.0) + elapsed,
                3,
            )

    def _get_pinned_response(
        self,
        url: str,
        headers: dict,
        timeout: tuple[float, float],
        request_deadline: float,
        *,
        params: dict | None = None,
    ) -> requests.Response:
        prepared_url = requests.Request("GET", url, params=params).prepare().url
        current_url = str(prepared_url)
        initial_host = (urlsplit(url).hostname or "").lower()
        for redirect_count in range(6):
            self.cancellation.check()
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                raise requests.Timeout("Security request deadline exceeded")
            scheme, hostname, port, address = _resolve_public_ip(
                current_url,
                deadline_monotonic=request_deadline,
                cancellation_check=self.cancellation.check,
            )
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
                raise requests.Timeout("Security request deadline exceeded")
            connect_budget = min(timeout[0], remaining / 2)
            read_budget = min(
                timeout[1],
                max(0.0, remaining - connect_budget),
            )
            parts = urlsplit(current_url)
            path = parts.path or "/"
            if parts.query:
                path += f"?{parts.query}"
            request_headers = {**headers, "Host": parts.netloc}
            if (parts.hostname or "").lower() != initial_host:
                request_headers.pop("Authorization", None)
            if scheme == "https":
                ssl_context = ssl.create_default_context()
                ssl_context.load_verify_locations(certifi.where())
                pool = urllib3.HTTPSConnectionPool(
                    host=address,
                    port=port,
                    assert_hostname=hostname,
                    server_hostname=hostname,
                    cert_reqs="CERT_REQUIRED",
                    ssl_context=ssl_context,
                )
            else:
                pool = urllib3.HTTPConnectionPool(host=address, port=port)
            raw_response = None
            try:
                raw_response = pool.urlopen(
                    "GET",
                    path,
                    headers=request_headers,
                    timeout=urllib3.Timeout(
                        connect=connect_budget,
                        read=read_budget,
                    ),
                    retries=False,
                    redirect=False,
                    preload_content=False,
                )
                if raw_response.status in {301, 302, 303, 307, 308}:
                    location = raw_response.headers.get("Location")
                    raw_response.close()
                    if not location or redirect_count == 5:
                        raise ValueError("Security source redirected too many times")
                    current_url = urljoin(current_url, location)
                    continue
                chunks = []
                body_size = 0
                for chunk in raw_response.stream(
                    64 * 1024,
                    decode_content=True,
                ):
                    self.cancellation.check()
                    if time.monotonic() >= request_deadline:
                        raise requests.Timeout(
                            "Security response deadline exceeded"
                        )
                    if not chunk:
                        continue
                    body_size += len(chunk)
                    if body_size > SECURITY_RESPONSE_MAX_BYTES:
                        raise ValueError(
                            "Security source response exceeded size limit"
                        )
                    chunks.append(chunk)
                response = requests.Response()
                response.status_code = raw_response.status
                response.headers = CaseInsensitiveDict(raw_response.headers)
                response.url = current_url
                response.reason = raw_response.reason
                response._content = b"".join(chunks)
                response._content_consumed = True
                return response
            except urllib3.exceptions.TimeoutError as exc:
                raise requests.Timeout(
                    f"Security source {self._source_id_for_url(url)} timed out"
                ) from exc
            except urllib3.exceptions.HTTPError as exc:
                raise requests.ConnectionError(
                    f"Security source {self._source_id_for_url(url)} connection failed"
                ) from exc
            finally:
                if raw_response is not None:
                    raw_response.close()
                pool.close()
        raise ValueError("Security source redirected too many times")

    def _read_bounded_response(
        self,
        response,
        source_id: str,
        request_deadline: float,
    ) -> None:
        iterator = getattr(response, "iter_content", None)
        if not callable(iterator):
            return
        chunks = []
        size = 0
        for chunk in iterator(chunk_size=64 * 1024):
            self.cancellation.check()
            if time.monotonic() >= request_deadline:
                raise requests.Timeout(
                    f"Security source {source_id} response deadline exceeded"
                )
            if not chunk:
                continue
            size += len(chunk)
            if size > SECURITY_RESPONSE_MAX_BYTES:
                raise ValueError(
                    f"Security source {source_id} response exceeded size limit"
                )
            chunks.append(chunk)
        if hasattr(response, "_content"):
            response._content = b"".join(chunks)
            response._content_consumed = True

    def _get_json(self, url: str, params: dict | None = None):
        self.cancellation.check()
        response = self._get_response(url, params=params)
        self.cancellation.check()
        return response.json()

    def _get_text(self, url: str):
        self.cancellation.check()
        response = self._get_response(url)
        self.cancellation.check()
        return response.text

    def _collect_cisa_kev(self, cursor: datetime) -> list[dict]:
        data = self._get_json(CISA_KEV_URL)
        vulnerabilities = data.get("vulnerabilities")
        if not isinstance(vulnerabilities, list):
            raise ValueError("CISA KEV response has no vulnerabilities list")
        cursor_date = cursor.date()
        alerts = []
        for item in vulnerabilities:
            self.cancellation.check()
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
        page_count = 0
        max_pages = 3
        while (total_results is None or start_index < total_results) and page_count < max_pages:
            self.cancellation.check()
            page_count += 1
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
                self.cancellation.wait(6)
        alerts = []
        for item in vulnerabilities:
            self.cancellation.check()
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
            description_text = " ".join(str(description or "").split()).strip()
            if len(description_text) < 20:
                continue
            score = None
            cvss_severity = ""
            for metric_key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30"):
                metrics = cve.get("metrics", {}).get(metric_key, [])
                if metrics:
                    cvss_data = metrics[0].get("cvssData", {})
                    score = cvss_data.get("baseScore")
                    cvss_severity = str(cvss_data.get("baseSeverity") or "").upper()
                    break
            if score is None:
                continue
            try:
                score = float(score)
            except (TypeError, ValueError):
                continue
            if score < 7:
                continue

            affected_systems: list[str] = []
            seen_affected: set[str] = set()
            for config in cve.get("configurations") or []:
                for node in config.get("nodes") or []:
                    for match in node.get("cpeMatch") or []:
                        criteria = str(match.get("criteria") or "")
                        parts = criteria.split(":")
                        if len(parts) >= 6:
                            vendor = parts[3].replace("_", " ").strip()
                            product = parts[4].replace("_", " ").strip()
                            version = parts[5].strip()
                            if vendor == "*" and product == "*":
                                continue
                            label = " ".join(p for p in (vendor, product) if p and p != "*")
                            if version and version not in {"*", "-"}:
                                label = f"{label} {version}".strip()
                            if label and label.casefold() not in seen_affected:
                                seen_affected.add(label.casefold())
                                affected_systems.append(label)
                        if len(affected_systems) >= 6:
                            break
                    if len(affected_systems) >= 6:
                        break
                if len(affected_systems) >= 6:
                    break

            first_sentence = re.split(r"(?<=[.!?])\s+", description_text)[0].strip()
            if len(first_sentence) > 130:
                first_sentence = first_sentence[:127].rsplit(" ", 1)[0].strip() + "…"
            threat_title = f"{cve_id}: {first_sentence}" if first_sentence else cve_id

            lower_desc = description_text.lower()
            vuln_type_si = "තාක්ෂණික ආරක්ෂක දුර්වලතාවයක් (Vulnerability)"
            action_si = ""
            if "remote code execution" in lower_desc or "execute arbitrary code" in lower_desc:
                vuln_type_si = "Remote Code Execution (දුරස්ථව අනවසර කේත ක්‍රියාත්මක කළ හැකි) අවදානමක්"
                action_si = "මෙමඟින් ප්‍රහාරකයෙකුට පද්ධතිය තුළ අනවසර විධාන ක්‍රියාත්මක කිරීමට ඉඩ සැලසිය හැකිය."
            elif "privilege escalation" in lower_desc or "gain privileges" in lower_desc:
                vuln_type_si = "Privilege Escalation (අනවසර උසස් පරිශීලක අවසර ලබාගැනීමේ) අවදානමක්"
                action_si = "සාමාන්‍ය ප්‍රවේශයක් ඇති පරිශීලකයෙකුට ඉහළ පාලන අවසර ලබාගත හැකිය."
            elif "authentication bypass" in lower_desc or "bypass authentication" in lower_desc:
                vuln_type_si = "Authentication Bypass (සත්‍යාපන ආරක්ෂාව මඟහැරීමේ) අවදානමක්"
                action_si = "නිසි අවසරයකින් තොරව පද්ධතියට ප්‍රවේශ වීමේ අවදානමක් පවතී."
            elif "spoofing" in lower_desc:
                vuln_type_si = "Spoofing (ව්‍යාජ තොරතුරු හෝ අනන්‍යතා අනුකරණය කිරීමේ) අවදානමක්"
                action_si = "බලයලත් ප්‍රහාරකයෙකුට ජාලය හරහා ව්‍යාජ ප්‍රතිචාර හෝ දත්ත යැවීමට ඉඩ සැලසිය හැකිය."
            elif "improper access control" in lower_desc or "access control" in lower_desc:
                vuln_type_si = "Improper Access Control (ප්‍රවේශ පාලන දුර්වලතාවයක්)"
                action_si = "ප්‍රවේශ සීමා නිසි ලෙස ක්‍රියාත්මක නොවීම නිසා අනවසර ක්‍රියාකාරකම් සිදුවිය හැකිය."
            elif "information disclosure" in lower_desc or "sensitive information" in lower_desc:
                vuln_type_si = "Information Disclosure (සංවේදී දත්ත නිරාවරණය වීමේ) අවදානමක්"
                action_si = "අනවසර පාර්ශවයන්ට පද්ධති දත්ත කියවීමට ඉඩ සැලසිය හැකිය."
            elif "sql injection" in lower_desc:
                vuln_type_si = "SQL Injection (දත්ත සමුදාය ඉලක්ක කරගත්) අවදානමක්"
                action_si = "දත්ත සමුදායේ තොරතුරු වෙනස් කිරීමට හෝ ලබාගැනීමට ඉඩ සැලසිය හැකිය."
            elif "denial of service" in lower_desc:
                vuln_type_si = "Denial of Service (සේවා අඩපණ වීමේ) අවදානමක්"
                action_si = "පද්ධතිය හෝ සේවාව බිඳවැටීමට හෝ මන්දගාමී වීමට ඉඩ ඇත."

            affected_scope_en = (
                ", ".join(affected_systems[:3])
                if affected_systems
                else "specific affected products are not yet structured in NVD"
            )
            affected_scope_si = (
                ", ".join(affected_systems[:3])
                if affected_systems
                else "නිල උපදේශනයේ දැක්වෙන අදාළ නිෂ්පාදන (විශේෂිත අනුවාද NVD වාර්තාවේ දක්වා නැත)"
            )

            alerts.append(
                {
                    "source_id": "nvd_cve",
                    "identifier": cve_id,
                    "threat": threat_title,
                    "what_happened": description_text,
                    "why_it_matters": (
                        f"Impacts {affected_scope_en} (CVSS {score:.1f}"
                        + (f" {cvss_severity}" if cvss_severity else "")
                        + ")."
                    ),
                    "affected_systems": affected_systems,
                    "protective_actions": [DEFENSIVE_ACTION_EN],
                    "english_explanation": description_text,
                    "sinhala_explanation": (
                        f"{cve_id} හි {vuln_type_si} හඳුනාගෙන ඇත. "
                        + (f"{action_si} " if action_si else "")
                        + f"බලපෑමට ලක්විය හැක්කේ {affected_scope_si} ය. "
                        "සක්‍රීය ප්‍රහාරයක් මෙතෙක් තහවුරු කර නැත."
                    ),
                    "sinhala_why_it_matters": (
                        f"{affected_scope_si} භාවිත කරන පද්ධති සඳහා අවදානමක් ඇති බැවින් "
                        "නිෂ්පාදකයාගේ නිල Patch හෝ Mitigation පරීක්ෂා කර යොදන්න."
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
                    "cvss_severity": cvss_severity or None,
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
            self.cancellation.check()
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
        max_pages = 5
        while page <= max_pages:
            self.cancellation.check()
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
            if isinstance(results, dict):
                message = str(results.get("message") or "unexpected dict response").strip()
                raise ValueError(f"GitHub Advisory API error: {message}")
            if not isinstance(results, list):
                raise ValueError("GitHub Advisory API response is not a list")
            data.extend(results)
            if len(results) < 100:
                break
            page_dates = [
                published
                for item in results
                if isinstance(item, dict)
                and (published := _to_utc(item.get("published_at")))
            ]
            if page_dates and min(page_dates) < cursor:
                break
            page += 1
        alerts = []
        for item in data:
            self.cancellation.check()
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
            self.cancellation.check()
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
            url = urljoin(SRI_LANKA_CERT_URL, anchor["href"])
            parsed_url = urlsplit(url)
            hostname = (parsed_url.hostname or "").lower()
            if (
                parsed_url.scheme != "https"
                or not hostname
                or not (
                    hostname == "slcert.gov.lk"
                    or hostname.endswith(".slcert.gov.lk")
                )
                or parsed_url.username
                or parsed_url.password
            ):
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
        self.cancellation.check()
        alert["severity"] = classify_security_event(alert)
        alert["severity_label"] = severity_label_for(alert["severity"])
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
        started = time.monotonic()
        source_id = source["source_id"]
        try:
            self.cancellation.check()
            alerts = collector(cursor, now) if source["source_id"] == "nvd_cve" else collector(cursor)
            records = []
            for alert in alerts:
                self.cancellation.check()
                records.append(self._persist(alert))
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
            self.source_metrics[source_id] = {
                "duration_seconds": round(time.monotonic() - started, 3),
                "error": None,
                "ok": True,
            }
            return records, True
        except SecurityPipelineCancelled:
            raise
        except Exception as exc:
            self.cancellation.check()
            failure_reason = self._sanitized_failure_reason(exc)
            self.request_metrics["source_failure_reasons_by_source"][
                source_id
            ] = failure_reason
            self.source_metrics[source_id] = {
                "duration_seconds": round(time.monotonic() - started, 3),
                "error": type(exc).__name__,
                "failure_reason": failure_reason,
                "http_status": getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                ),
                "ok": False,
            }
            LOG.warning(
                "Security source %s failed after %.2fs (%s; %s, HTTP %s)",
                source_id,
                time.monotonic() - started,
                type(exc).__name__,
                failure_reason,
                self.source_metrics[source_id]["http_status"] or "n/a",
            )
            self.database.record_source_health(
                _source_record(
                    source,
                    ok=False,
                    error=failure_reason,
                )
            )
            return [], False

    def run(self) -> dict[str, int | str]:
        pipeline_started = utc_now()
        started = time.monotonic()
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
        severity_counts = {"S0": 0, "S1": 0, "S2": 0, "S3": 0, "IGNORE": 0}
        evidence_counts = {"VERIFIED": 0, "CORROBORATED": 0, "UNCONFIRMED": 0, "DISPUTED": 0}
        digest_retained = 0
        detection_outcomes: list[dict[str, str]] = []
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _fetch_one(source_item: dict) -> tuple[dict, list[dict], bool]:
            self.cancellation.check()
            cursor = _to_utc(
                self.database.get_state(
                    f"security_source_cursor:{source_item['source_id']}"
                )
            ) or (now - timedelta(hours=24))
            alerts, ok = self._collect_source(
                source_item,
                source_collectors[source_item["source_id"]],
                cursor,
                now,
            )
            return source_item, alerts, ok

        collection_budget = min(
            90.0,
            max(15.0, self.cancellation.remaining_seconds() - 45.0),
        )
        fetched_results: list[tuple[dict, list[dict], bool]] = []
        pool = ThreadPoolExecutor(max_workers=len(SECURITY_SOURCES))
        future_to_source = {
            pool.submit(_fetch_one, source_item): source_item
            for source_item in SECURITY_SOURCES
        }
        try:
            for future in as_completed(future_to_source, timeout=collection_budget):
                source_item = future_to_source[future]
                try:
                    fetched_results.append(future.result())
                except SecurityPipelineCancelled:
                    raise
                except Exception as exc:
                    sid = source_item["source_id"]
                    self.request_metrics["source_failure_reasons_by_source"][sid] = (
                        self._sanitized_failure_reason(exc)
                    )
                    fetched_results.append((source_item, [], False))
        except TimeoutError:
            completed_sources = {item[0]["source_id"] for item in fetched_results}
            for future, source_item in future_to_source.items():
                sid = source_item["source_id"]
                if sid in completed_sources:
                    continue
                future.cancel()
                self.request_metrics["source_timeout_count"] += 1
                self.request_metrics["source_failure_reasons_by_source"][sid] = (
                    "CollectionDeadlineExceeded"
                )
                self.source_metrics[sid] = {
                    "source_id": sid,
                    "source_name": source_item.get("name", sid),
                    "ok": False,
                    "health_state": "FAILED",
                    "count": 0,
                    "error": "CollectionDeadlineExceeded",
                }
                fetched_results.append((source_item, [], False))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        for source, alerts, ok in fetched_results:
            self.cancellation.check()
            attempted += 1
            failed_sources += int(not ok)
            self.progress_metrics.update({
                "security_sources_attempted": attempted,
                "security_sources_failed": failed_sources,
            })
            if alerts:
                self.cancellation.check()
                filtered = filter_security_alerts(alerts)
                for level, count in filtered.get("counts", {}).items():
                    severity_counts[level] = severity_counts.get(level, 0) + count
                for alert in alerts:
                    label = str(alert.get("confidence_status") or "UNCONFIRMED").upper()
                    evidence_counts[label] = evidence_counts.get(label, 0) + 1
                qualified_alerts = filtered["alerts"]
                digest_items = filtered.get("digest_items", [])
                self.cancellation.check()
                persisted = self.database.enqueue_security_alerts(qualified_alerts)
                for item in getattr(
                    self.database,
                    "_last_security_enqueue_outcomes",
                    persisted.get("outcomes", []),
                ):
                    detection_outcomes.append(item)
                for item in digest_items:
                    detection_outcomes.append({
                        "alert_id": str(item.get("alert_id") or ""),
                        "identifier": str(item.get("identifier") or ""),
                        "severity": str(item.get("severity") or ""),
                        "outcome": "digest_only",
                    })
                qualified_ids = {
                    item.get("alert_id") for item in (*qualified_alerts, *digest_items)
                }
                for item in alerts:
                    if item.get("alert_id") not in qualified_ids:
                        detection_outcomes.append({
                            "alert_id": str(item.get("alert_id") or ""),
                            "identifier": str(item.get("identifier") or ""),
                            "severity": str(item.get("severity") or ""),
                            "outcome": "below_threshold_skipped",
                        })
                if digest_items:
                    digest_writer = getattr(
                        self.database,
                        "enqueue_security_digest_items",
                        None,
                    )
                    if callable(digest_writer):
                        digest_result = digest_writer(digest_items)
                        digest_retained += int(digest_result.get("enqueued", 0))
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
                self.progress_metrics.update({
                    "security_alerts_detected": detected,
                    "security_events_collected": detected,
                    "security_alerts_queued": alerts_queued,
                    "security_alert_updates_queued": updates_queued,
                    "security_severity_escalations": severity_escalations,
                    "red_alerts_detected": red_detected,
                    "orange_alerts_detected": orange_detected,
                    "blue_alerts_detected": blue_detected,
                    "green_alerts_detected": green_detected,
                })
            if ok:
                self.cancellation.check()
                self.database.set_state(
                    f"security_source_cursor:{source['source_id']}",
                    now,
                )
        cyberattack_detected = 0
        cyberattack_queued = 0
        if self.cancellation.remaining_seconds() > 35.0:
            try:
                news_cursor = _to_utc(
                    self.database.get_state("security_source_cursor:cyberattack_news")
                ) or (now - timedelta(hours=24))
                news_hours = max(1, min(48, int((now - news_cursor).total_seconds() // 3600) + 1))
                raw_cyber_news = collect_cyberattack_news_feeds(
                    session=self.session,
                    max_age_hours=news_hours,
                    gemini_service=self.gemini_service,
                )
                persisted_news = [self._persist(item) for item in raw_cyber_news]
                cyberattack_detected = len(persisted_news)
                if persisted_news:
                    filtered_news = filter_security_alerts(persisted_news)
                    for level, count in filtered_news.get("counts", {}).items():
                        severity_counts[level] = severity_counts.get(level, 0) + count
                    news_qualified = filtered_news["alerts"]
                    news_digest = filtered_news.get("digest_items", [])
                    news_persisted = self.database.enqueue_security_alerts(news_qualified)
                    cyberattack_queued = int(news_persisted.get("enqueued", 0))
                    alerts_queued += cyberattack_queued
                    updates_queued += int(news_persisted.get("updated", 0))
                    detected += cyberattack_detected
                    unique_incident_ids.update(
                        item["alert_id"] for item in persisted_news if item.get("alert_id")
                    )
                    if news_digest:
                        digest_writer = getattr(self.database, "enqueue_security_digest_items", None)
                        if callable(digest_writer):
                            digest_result = digest_writer(news_digest)
                            digest_retained += int(digest_result.get("enqueued", 0))
                self.database.set_state("security_source_cursor:cyberattack_news", now)
            except SecurityPipelineCancelled:
                raise
            except Exception as exc:
                LOG.warning("Cyberattack news stage failed error=%s", type(exc).__name__)

        self.cancellation.check()
        delivery = self._deliver_pending()
        self.progress_metrics.update({
            "security_alerts_delivered": delivery["incidents_sent"],
            "security_incidents_delivered": delivery["incidents_sent"],
            "security_incidents_failed": delivery["incidents_failed"],
            "security_notification_batches_sent": delivery["sent"],
            "security_alert_delivery_failures": delivery["failed"],
            "security_telegram_message_parts_sent": delivery["parts_sent"],
            "security_events_selected": delivery["selected"],
            "security_events_retained": delivery["retained"],
            "red_alerts_delivered": delivery["red"],
            "orange_alerts_delivered": delivery["orange"],
            "blue_alerts_delivered": delivery["blue"],
            "green_alerts_delivered": delivery["green"],
        })
        if failed_sources == 0:
            self.database.set_state("last_security_monitor_success", now)
        metrics = {
            "pipeline_started_at": pipeline_started.isoformat(),
            "pipeline_ended_at": utc_now().isoformat(),
            "pipeline_duration_seconds": round(time.monotonic() - started, 3),
            "pipeline_terminal_state": "SUCCEEDED" if failed_sources == 0 else "PARTIAL_FAILURE",
            "cancellation_requested_at": (
                self.cancellation.requested_at.isoformat()
                if self.cancellation.requested_at
                else None
            ),
            **self.request_metrics,
            "source_metrics": dict(self.source_metrics),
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
            "security_raw_records_fetched": detected,
            "security_alerts_detected": detected,
            "security_events_collected": detected,
            "security_unique_normalized_events": len(unique_incident_ids),
            "security_newly_discovered_incidents": max(0, alerts_queued - updates_queued),
            "security_material_updates_queued": updates_queued,
            "security_alerts_eligible_pending": delivery.get("retry_eligible", 0),
            "security_alerts_delivered": delivery["incidents_sent"],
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
            "security_alerts_exhausted_pending": delivery.get(
                "exhausted_pending",
                0,
            ),
            "security_alerts_retry_eligible": delivery.get(
                "retry_eligible",
                0,
            ),
            "security_expired_processing_leases": delivery.get(
                "expired_processing_leases",
                0,
            ),
            "red_alerts_delivered": delivery["red"],
            "orange_alerts_delivered": delivery["orange"],
            "blue_alerts_delivered": delivery["blue"],
            "green_alerts_delivered": delivery["green"],
            "security_events_selected": delivery["selected"],
            "security_events_retained": delivery["retained"],
            "security_digest_items_retained": digest_retained,
            "security_cyberattack_incidents_detected": cyberattack_detected,
            "security_cyberattack_incidents_queued": cyberattack_queued,
            "security_severity_distribution": severity_counts,
            "security_evidence_distribution": evidence_counts,
            "security_detection_outcomes": detection_outcomes,
        }
        self.database.set_state("last_security_run_metrics", metrics)
        return metrics

    def _deliver_pending(self) -> dict[str, int]:
        self.cancellation.check()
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
                "exhausted_pending": status_metrics.get(
                    "exhausted_pending",
                    0,
                ),
                "retry_eligible": status_metrics.get("retry_eligible", 0),
                "expired_processing_leases": status_metrics.get(
                    "expired_processing_leases",
                    0,
                ),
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

        all_message_ids = []
        delivered_alerts: list[dict] = []
        failed_alerts: list[dict] = []
        sinhala_validation_failures = 0

        for alert in selected:
            self.cancellation.check()
            alert_id = alert["alert_id"]
            alert_message_ids: list[int] = []
            try:
                messages = format_security_alert(alert)
                if any(
                    telegram_text_length(message) > SAFE_MESSAGE_LIMIT
                    for message in messages
                ):
                    raise ValueError("Security alert exceeds Telegram message limit")
                batch_id = hashlib.sha256(
                    "\n".join(messages).encode("utf-8")
                ).hexdigest()
                stored_ids = alert.get("delivery_message_ids") or []
                resume_index = int(alert.get("delivery_part_index") or 0)
                can_resume = (
                    alert.get("delivery_batch_id") == batch_id
                    and len(stored_ids) == resume_index
                    and 0 <= resume_index <= len(messages)
                )
                if can_resume:
                    alert_message_ids = list(stored_ids)
                else:
                    resume_index = 0
                    progress = self.database.record_security_alert_progress(
                        [alert_id],
                        batch_id=batch_id,
                        next_part_index=0,
                        total_parts=len(messages),
                        message_ids=[],
                    )
                    if progress < 1:
                        raise RuntimeError("Unable to initialize security delivery progress")
                for index in range(resume_index, len(messages)):
                    self.cancellation.check()
                    part_ids = self.telegram.send_html_messages(
                        [messages[index]],
                        max_attempts=1,
                        cancellation_check=self.cancellation.check,
                    )
                    if len(part_ids) != 1:
                        raise RuntimeError(
                            "Telegram did not return exactly one message ID for a part"
                        )
                    alert_message_ids.extend(part_ids)
                    progress = self.database.record_security_alert_progress(
                        [alert_id],
                        batch_id=batch_id,
                        next_part_index=index + 1,
                        total_parts=len(messages),
                        message_ids=alert_message_ids,
                    )
                    if progress < 1:
                        raise RuntimeError("Unable to persist security delivery progress")
                self.database.finish_security_alert(
                    alert_id,
                    succeeded=True,
                    attempts=alert.get("delivery_attempts", 1),
                    message_ids=alert_message_ids,
                    parts_sent=len(messages),
                    parts_total=len(messages),
                )
                delivered_alerts.append(alert)
                all_message_ids.extend(alert_message_ids)
                self.progress_metrics.update({
                    "security_alerts_delivered": len(delivered_alerts),
                    "security_incidents_delivered": len(delivered_alerts),
                    "security_telegram_message_parts_sent": len(all_message_ids),
                    "red_alerts_delivered": sum(
                        1 for item in delivered_alerts if str(item.get("severity") or "").upper() == "RED"
                    ),
                    "orange_alerts_delivered": sum(
                        1 for item in delivered_alerts if str(item.get("severity") or "").upper() == "ORANGE"
                    ),
                    "blue_alerts_delivered": sum(
                        1 for item in delivered_alerts if str(item.get("severity") or "").upper() == "BLUE"
                    ),
                    "green_alerts_delivered": sum(
                        1 for item in delivered_alerts if str(item.get("severity") or "").upper() == "GREEN"
                    ),
                })
            except SecurityPipelineCancelled:
                raise
            except (BilingualAlertValidationError, ValueError) as exc:
                sinhala_validation_failures += int(
                    isinstance(exc, BilingualAlertValidationError)
                )
                self.database.finish_security_alert(
                    alert_id,
                    succeeded=False,
                    attempts=999,
                    max_attempts=5,
                    error=type(exc).__name__,
                )
                failed_alerts.append(alert)
            except Exception as exc:
                all_message_ids.extend(alert_message_ids)
                self.database.finish_security_alert(
                    alert_id,
                    succeeded=False,
                    attempts=alert.get("delivery_attempts", 1),
                    error=type(exc).__name__,
                )
                LOG.error(
                    "Security alert delivery failed alert_id=%s (error_type=%s)",
                    alert_id,
                    type(exc).__name__,
                )
                failed_alerts.append(alert)

        message_ids = all_message_ids
        delivered = 1 if delivered_alerts else 0
        failed = 1 if failed_alerts and not delivered_alerts else (1 if failed_alerts else 0)
        status_metrics = self.database.get_security_alert_metrics()
        incidents_sent = len(delivered_alerts)
        incidents_failed = len(failed_alerts)
        updates_sent = sum(
            bool(alert.get("delivery_update_kind")) for alert in delivered_alerts
        )
        if delivered_alerts:
            LOG.info(
                "Security alert delivery completed incidents=%d parts=%d retried=%d",
                incidents_sent,
                len(message_ids),
                sum(
                    int(alert.get("delivery_attempts") or 0) > 1
                    for alert in delivered_alerts
                ),
            )
        return {
            "sent": delivered,
            "failed": failed,
            "red": sum(
                1
                for alert in delivered_alerts
                if str(alert.get("severity") or "").upper() == "RED"
            ),
            "orange": sum(
                1
                for alert in delivered_alerts
                if str(alert.get("severity") or "").upper() == "ORANGE"
            ),
            "blue": sum(
                1
                for alert in delivered_alerts
                if str(alert.get("severity") or "").upper() == "BLUE"
            ),
            "green": sum(
                1
                for alert in delivered_alerts
                if str(alert.get("severity") or "").upper() == "GREEN"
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
            "exhausted_pending": status_metrics.get("exhausted_pending", 0),
            "retry_eligible": status_metrics.get("retry_eligible", 0),
            "expired_processing_leases": status_metrics.get(
                "expired_processing_leases",
                0,
            ),
            "sinhala_validation_failures": sinhala_validation_failures,
            "incomplete_bilingual_alerts": sinhala_validation_failures,
        }
