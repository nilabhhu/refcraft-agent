"""Curated niche reference search with Tavily, Serper, and DDGS fallback."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import httpx
from ddgs import DDGS

from refcraft.config import Settings, settings
from refcraft.schemas import TargetFormat

logger = logging.getLogger(__name__)

_FORMAT_QUERY_HINTS: dict[TargetFormat, str] = {
    "web": "website landing page design showcase",
    "apk": "mobile app UI screen design",
    "ppt": "presentation pitch deck slides design",
    "pdf": "editorial publication layout design pdf",
}

_BLOCKED_HOST_EXACT = frozenset(
    {
        "youtube.com",
        "youtu.be",
        "m.youtube.com",
        "music.youtube.com",
        "accounts.google.com",
        "login.live.com",
        "login.microsoftonline.com",
        "appleid.apple.com",
    }
)

_BLOCKED_HOST_PREFIXES = ("login.", "signin.", "auth.", "accounts.", "sso.")
_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:login|signin|sign-in|signup|sign-up|auth|oauth2?|sso|register|session/new)(?:/|$)",
    re.IGNORECASE,
)
_BLOCKED_TITLE_RE = re.compile(
    r"^(?:log\s*in|sign\s*in|sign\s*up|login|access\s+denied|just\s+a\s+moment\.{0,3}|403\s+forbidden)$",
    re.IGNORECASE,
)
_LOCAL_REF_SUFFIXES = frozenset({".pdf", ".pptx"})
_BLOCKED_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def is_public_http_url(url: str) -> bool:
    """Return True when an HTTP(S) URL points to a public non-loopback/non-private host."""
    cleaned = _clean_http_url(url)
    if cleaned is None:
        return False

    host = (urlparse(cleaned).hostname or "").lower().strip(".")
    if not host or host == "localhost" or host.endswith(_BLOCKED_LOCAL_SUFFIXES):
        return False

    try:
        addr = ipaddress.ip_address(host)
        return addr.is_global
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return True
    except Exception:
        return False

    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(raw_ip)
            if not addr.is_global:
                return False
        except ValueError:
            return False
    return True


def _normalize_domain(url: str) -> str:
    """Extract lowercase domain without a leading ``www.`` prefix."""
    host = (urlparse(url).hostname or "").lower().strip(".")
    return host.removeprefix("www.")


def is_pinterest_url(url: str) -> bool:
    """Return True when the URL targets a Pinterest domain or ``pin.it`` short link."""
    host = _normalize_domain(url)
    if not host:
        return False
    return (
        host == "pin.it"
        or host == "pinterest.com"
        or host.startswith("pinterest.")
        or ".pinterest." in host
    )


def _clean_http_url(raw_url: str) -> str | None:
    """Validate and normalize an HTTP(S) URL, returning None if malformed."""
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return None

    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"}:
        return None

    hostname = (parsed.hostname or "").strip()
    if not hostname:
        return None
    if hostname != "localhost" and "." not in hostname:
        return None
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        return None

    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc,
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        )
    )


def _is_filtered_reference(url: str, title: str = "", *, include_pinterest: bool = True) -> bool:
    """Return True when a search result points to a login wall, internal IP, YouTube, or disallowed host."""
    parsed = urlparse(url)
    host = _normalize_domain(url)
    if not host or not is_public_http_url(url):
        return True

    if is_pinterest_url(url):
        if not include_pinterest:
            return True
        if not (parsed.path or "").strip("/"):
            return True

    if host in _BLOCKED_HOST_EXACT or host.endswith(".youtube.com"):
        return True
    if any(host.startswith(prefix) for prefix in _BLOCKED_HOST_PREFIXES):
        return True

    if _LOGIN_PATH_RE.search(parsed.path or ""):
        return True

    query_lower = (parsed.query or "").lower()
    if ("redirect_uri=" in query_lower or "return_to=" in query_lower) and "login" in query_lower:
        return True

    cleaned_title = title.strip()
    if cleaned_title and _BLOCKED_TITLE_RE.fullmatch(cleaned_title):
        return True

    return False


def _validate_custom_urls(custom_urls: list[str], count: int) -> list[dict[str, str]]:
    """Validate user-supplied reference URLs or local PDF/PPTX paths directly."""
    results: list[dict[str, str]] = []
    seen: set[str] = set()

    for raw_item in custom_urls:
        item = raw_item.strip()
        if not item:
            raise ValueError("Custom reference URL cannot be empty.")

        cleaned_url = _clean_http_url(item)
        if cleaned_url is not None:
            key = cleaned_url.lower()
            if key not in seen:
                seen.add(key)
                domain = _normalize_domain(cleaned_url) or cleaned_url
                results.append({"url": cleaned_url, "title": domain})
            continue

        local_path = Path(item)
        if local_path.suffix.lower() in _LOCAL_REF_SUFFIXES and local_path.is_file():
            key = str(local_path).lower()
            if key not in seen:
                seen.add(key)
                results.append({"url": item, "title": local_path.name})
            continue

        raise ValueError(f"Invalid custom reference URL or missing local PDF/PPTX: {raw_item!r}")

    return results[:count] if count > 0 else []


def _resolve_api_key(active_settings: Settings, attr_name: str) -> str:
    """Read an API key from active Settings first, falling back to current process env."""
    from_settings = getattr(active_settings, attr_name, "")
    if isinstance(from_settings, str) and from_settings.strip():
        return from_settings.strip()
    return os.environ.get(attr_name, "").strip()


def _search_tavily(
    query: str,
    api_key: str,
    max_results: int,
    include_domains: list[str] | None = None,
) -> list[dict[str, str]]:
    """Query the Tavily search API and normalize URL/title hits."""
    payload: dict[str, object] = {
        "api_key": api_key,
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
    }
    if include_domains:
        payload["include_domains"] = include_domains

    with httpx.Client(timeout=15.0) as client:
        response = client.post("https://api.tavily.com/search", json=payload)
        response.raise_for_status()
        data = response.json()

    hits: list[dict[str, str]] = []
    for row in data.get("results", []):
        if isinstance(row, dict) and row.get("url"):
            hits.append(
                {
                    "url": str(row["url"]),
                    "title": str(row.get("title") or "").strip(),
                }
            )
    return hits


def _search_serper(query: str, api_key: str, max_results: int) -> list[dict[str, str]]:
    """Query the Serper Google Search API and normalize URL/title hits."""
    headers = {"X-API-KEY": api_key, "Content-Type": "application/json"}
    payload = {"q": query, "num": max_results}

    with httpx.Client(timeout=15.0) as client:
        response = client.post("https://google.serper.dev/search", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()

    hits: list[dict[str, str]] = []
    for row in data.get("organic", []):
        if isinstance(row, dict) and row.get("link"):
            hits.append(
                {
                    "url": str(row["link"]),
                    "title": str(row.get("title") or "").strip(),
                }
            )
    return hits


def _search_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
    """Query DuckDuckGo / meta-search via ddgs as a zero-key fallback."""
    rows = DDGS().text(query, max_results=max_results, safesearch="moderate")
    hits: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_url = row.get("href") or row.get("url")
        if raw_url:
            hits.append(
                {
                    "url": str(raw_url),
                    "title": str(row.get("title") or "").strip(),
                }
            )
    return hits


def _collect_filtered_hits(
    raw_hits: list[dict[str, str]],
    collected: list[dict[str, str]],
    seen_domains: set[str],
    allowlist_set: set[str],
    count: int,
    *,
    include_pinterest: bool = True,
) -> None:
    """Filter, domain-deduplicate, and prefer deep links over bare gallery root pages."""
    ranked: list[tuple[int, str, str, str]] = []
    for hit in raw_hits:
        cleaned_url = _clean_http_url(hit.get("url", ""))
        if cleaned_url is None:
            continue
        title = hit.get("title", "").strip()
        if _is_filtered_reference(cleaned_url, title, include_pinterest=include_pinterest):
            continue

        domain = _normalize_domain(cleaned_url)
        if not domain or domain in seen_domains:
            continue

        parsed = urlparse(cleaned_url)
        is_deep = len(parsed.path.strip("/")) > 0
        in_allowlist = any(domain == d or domain.endswith(f".{d}") for d in allowlist_set)
        priority = (2 if in_allowlist else 0) + (1 if is_deep else 0)
        ranked.append((priority, domain, cleaned_url, title or domain))

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, domain, cleaned_url, title in ranked:
        if len(collected) >= count:
            break
        if domain in seen_domains:
            continue
        seen_domains.add(domain)
        collected.append({"url": cleaned_url, "title": title})


def find_niche_references(
    niche: str,
    target_format: TargetFormat,
    count: int = 3,
    custom_urls: list[str] | None = None,
    *,
    include_pinterest: bool = True,
    active_settings: Settings | None = None,
) -> list[dict[str, str]]:
    """Discover up to ``count`` curated niche reference URLs across Tavily, Serper, or DDGS."""
    if count <= 0:
        return []

    if custom_urls:
        return _validate_custom_urls(custom_urls, count)

    cleaned_niche = niche.strip()
    if not cleaned_niche:
        raise ValueError("niche must be a non-empty string.")

    cfg = active_settings or settings
    allowlist = cfg.get_allowlist(target_format)
    allowlist_set = {domain.lower().removeprefix("www.") for domain in allowlist}
    hint = _FORMAT_QUERY_HINTS[target_format]
    site_clause = " OR ".join(f"site:{domain}" for domain in allowlist)

    tavily_key = _resolve_api_key(cfg, "TAVILY_API_KEY")
    serper_key = _resolve_api_key(cfg, "SERPER_API_KEY")

    collected: list[dict[str, str]] = []
    seen_domains: set[str] = set()
    fetch_limit = max(count * 4, 10)

    def run_tavily_pass() -> None:
        if not tavily_key or len(collected) >= count:
            return
        try:
            hits = _search_tavily(
                f"{cleaned_niche} {hint}",
                tavily_key,
                fetch_limit,
                include_domains=allowlist,
            )
            _collect_filtered_hits(
                hits,
                collected,
                seen_domains,
                allowlist_set,
                count,
                include_pinterest=include_pinterest,
            )
            if len(collected) < count:
                broad_hits = _search_tavily(
                    f"{cleaned_niche} {hint}",
                    tavily_key,
                    fetch_limit,
                    include_domains=None,
                )
                _collect_filtered_hits(
                    broad_hits,
                    collected,
                    seen_domains,
                    allowlist_set,
                    count,
                    include_pinterest=include_pinterest,
                )
        except Exception as exc:
            logger.warning("Tavily search failed, falling back: %s", exc)

    def run_serper_pass() -> None:
        if not serper_key or len(collected) >= count:
            return
        try:
            hits = _search_serper(
                f"{cleaned_niche} {hint} ({site_clause})",
                serper_key,
                fetch_limit,
            )
            _collect_filtered_hits(
                hits,
                collected,
                seen_domains,
                allowlist_set,
                count,
                include_pinterest=include_pinterest,
            )
            if len(collected) < count:
                broad_hits = _search_serper(f"{cleaned_niche} {hint}", serper_key, fetch_limit)
                _collect_filtered_hits(
                    broad_hits,
                    collected,
                    seen_domains,
                    allowlist_set,
                    count,
                    include_pinterest=include_pinterest,
                )
        except Exception as exc:
            logger.warning("Serper search failed, falling back: %s", exc)

    def run_ddgs_pass() -> None:
        if len(collected) >= count:
            return
        queries = [
            f"{cleaned_niche} {hint} ({site_clause})",
            f"{cleaned_niche} {hint}",
        ]
        for domain in allowlist:
            if len(collected) >= count:
                break
            queries.append(f"{cleaned_niche} site:{domain}")

        for query in queries:
            if len(collected) >= count:
                break
            try:
                hits = _search_ddgs(query, fetch_limit)
                _collect_filtered_hits(
                    hits,
                    collected,
                    seen_domains,
                    allowlist_set,
                    count,
                    include_pinterest=include_pinterest,
                )
            except Exception as exc:
                logger.warning("DDGS query failed (%s): %s", query, exc)

    run_tavily_pass()
    run_serper_pass()
    run_ddgs_pass()

    return collected[:count]


__all__ = [
    "find_niche_references",
    "is_pinterest_url",
    "is_public_http_url",
]
