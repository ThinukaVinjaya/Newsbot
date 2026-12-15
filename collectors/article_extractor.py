from __future__ import annotations

import ipaddress
import socket
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import urllib3
from bs4 import BeautifulSoup

from utils.date_utils import parse_date
from utils.text_utils import clean_text

MAX_BYTES = 2_000_000
USER_AGENT = "PersonalAINewsAssistant/1.0 (polite article reader)"
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}


def _resolve_public_ip(url: str) -> tuple[str, str, int, str]:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise ValueError("URL must be a public HTTP(S) URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError("Could not resolve article host") from exc
    public_addresses = []
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0].split("%", 1)[0])
        if not ip.is_global:
            raise ValueError("Private and non-public destinations are not allowed")
        if str(ip) not in public_addresses:
            public_addresses.append(str(ip))
    if not public_addresses:
        raise ValueError("Article host has no public IP addresses")
    return parts.scheme, parts.hostname, port, public_addresses[0]


def validate_public_http_url(url: str) -> None:
    _resolve_public_ip(url)


@contextmanager
def _open_pinned_url(url: str, headers: dict, timeout: tuple[int, int]):
    scheme, hostname, port, address = _resolve_public_ip(url)
    parts = urlsplit(url)
    request_path = parts.path or "/"
    if parts.query:
        request_path += f"?{parts.query}"
    request_headers = {**headers, "Host": parts.netloc}
    if scheme == "https":
        pool = urllib3.HTTPSConnectionPool(
            host=address,
            port=port,
            assert_hostname=hostname,
            server_hostname=hostname,
            cert_reqs="CERT_REQUIRED",
        )
    else:
        pool = urllib3.HTTPConnectionPool(host=address, port=port)
    try:
        response = pool.urlopen(
            "GET",
            request_path,
            headers=request_headers,
            timeout=urllib3.Timeout(connect=timeout[0], read=timeout[1]),
            retries=False,
            redirect=False,
            preload_content=False,
        )
        try:
            yield response
        finally:
            response.close()
    finally:
        pool.close()


def extract_article(
    url: str,
    etag: str | None = None,
    last_modified: str | None = None,
    max_redirects: int = 5,
) -> dict:
    headers = {"User-Agent": USER_AGENT}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    current_url = url
    for _ in range(max_redirects + 1):
        with _open_pinned_url(current_url, headers, timeout=(4, 10)) as response:
            status_code = response.status
            if status_code == 304:
                return {
                    "content": "",
                    "status": "metadata_only",
                    "etag": etag,
                    "final_url": current_url,
                }
            if status_code in REDIRECT_STATUS_CODES:
                location = response.headers.get("Location")
                if not location:
                    raise ValueError("Redirect response did not include a destination")
                current_url = urljoin(current_url, location)
                continue
            if status_code >= 400:
                raise urllib3.exceptions.HTTPError(f"Article server returned HTTP {status_code}")
            content_type = response.headers.get("Content-Type", "").lower()
            if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                return {
                    "content": "",
                    "status": "metadata_only",
                    "etag": response.headers.get("ETag"),
                    "final_url": current_url,
                }
            chunks = []
            size = 0
            for chunk in response.stream(16384, decode_content=True):
                size += len(chunk)
                if size > MAX_BYTES:
                    break
                chunks.append(chunk)
            response_headers = response.headers
        break
    else:
        raise ValueError("Article redirected too many times")
    soup = BeautifulSoup(b"".join(chunks), "html.parser")
    for node in soup(["script", "style", "noscript", "nav", "footer", "header", "form"]):
        node.decompose()
    article = soup.find("article") or soup.find("main") or soup.body or soup
    text = clean_text(article.get_text(" ", strip=True))
    status = "full" if len(text) >= 1200 else ("partial" if text else "metadata_only")
    author_node = soup.find("meta", attrs={"name": "author"}) or soup.find("meta", attrs={"property": "article:author"})
    date_node = (
        soup.find("meta", attrs={"property": "article:published_time"})
        or soup.find("meta", attrs={"property": "og:article:published_time"})
        or soup.find("meta", attrs={"itemprop": "datePublished"})
    )
    date_value = date_node.get("content") if date_node else None
    if not date_value:
        time_node = soup.find("time", attrs={"datetime": True})
        date_value = time_node.get("datetime") if time_node else None
    canonical_node = soup.find("link", rel="canonical")
    canonical_url = urljoin(current_url, canonical_node.get("href")) if canonical_node and canonical_node.get("href") else None
    return {
        "content": text[:30000],
        "status": status,
        "author": author_node.get("content") if author_node else None,
        "published_at": parse_date(date_value),
        "etag": response_headers.get("ETag"),
        "last_modified": response_headers.get("Last-Modified"),
        "final_url": current_url,
        "canonical_url": canonical_url,
    }

