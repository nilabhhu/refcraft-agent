"""Curated niche reference search with Tavily, Serper, and DDGS fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ipaddress
import logging
import os
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse, urlunparse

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

_PINTEREST_FORMAT_HINTS: dict[TargetFormat, str] = {
    "web": "ui website design",
    "apk": "mobile app ui design",
    "ppt": "presentation pitch deck slide design",
    "pdf": "editorial layout design",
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
        "bing.com",
    }
)

_BLOCKED_HOST_PREFIXES = ("login.", "signin.", "auth.", "accounts.", "sso.")
_LOGIN_PATH_RE = re.compile(
    r"(?:^|/)(?:login|signin|sign-in|signup|sign-up|auth|oauth2?|sso|register|session/new)(?:/|$)",
    re.IGNORECASE,
)
_BLOCKED_TITLE_RE = re.compile(
    r"(?:^(?:log\s*in|sign\s*in|sign\s*up|login|forbidden|403|404)$"
    r"|just\s+a\s+moment|attention\s+required|access\s+denied|403\s+forbidden|404\s+not\s+found"
    r"|page\s+not\s+found|verify\s+you\s+are\s+human|checking\s+your\s+browser"
    r"|enable\s+javascript\s+and\s+cookies)",
    re.IGNORECASE,
)
_NON_HTML_PATH_SUFFIXES = (".xml", ".json", ".txt", ".rss", ".atom", ".yaml", ".yml", ".ico", ".svg")
_SEARCH_RESULTS_PATH_RE = re.compile(r"(?:^|/)(?:search|aclick)(?:/|$)", re.IGNORECASE)
_SEARCH_QUERY_KEYS = frozenset({"q", "s", "search", "query", "keyword", "keywords"})
_LOCAL_REF_SUFFIXES = frozenset({".pdf", ".pptx"})
_BLOCKED_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def is_broken_title(title: str) -> bool:
    """Return True when a page title indicates a bot challenge, Cloudflare gate, login, or 403/404 page."""
    cleaned = title.strip()
    if not cleaned:
        return False
    return bool(_BLOCKED_TITLE_RE.search(cleaned))


def is_non_html_or_search_url(url: str) -> bool:
    """Return True for robots.txt, XML/JSON feeds, ad-click trackers, or search-results pages."""
    parsed = urlparse(url)
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith("/robots.txt") or path_lower.endswith(_NON_HTML_PATH_SUFFIXES):
        return True
    if _SEARCH_RESULTS_PATH_RE.search(path_lower):
        return True
    query_keys = {k.lower() for k in parse_qs(parsed.query or "")}
    if query_keys.intersection(_SEARCH_QUERY_KEYS):
        return True
    return False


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


def is_pinterest_pin_url(url: str) -> bool:
    """Return True when the URL points to an individual Pinterest pin or ``pin.it`` short link."""
    if not is_pinterest_url(url):
        return False
    parsed = urlparse(url)
    host = _normalize_domain(url)
    path_lower = (parsed.path or "").lower()
    if host == "pin.it":
        return bool(path_lower.strip("/"))
    return "/pin/" in path_lower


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
        if not is_pinterest_pin_url(url):
            return True

    if host in _BLOCKED_HOST_EXACT or host.endswith(".youtube.com"):
        return True
    if any(host.startswith(prefix) for prefix in _BLOCKED_HOST_PREFIXES):
        return True

    if _LOGIN_PATH_RE.search(parsed.path or ""):
        return True

    if is_non_html_or_search_url(url):
        return True

    query_lower = (parsed.query or "").lower()
    if ("redirect_uri=" in query_lower or "return_to=" in query_lower) and "login" in query_lower:
        return True

    if is_broken_title(title):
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
    pinterest_only: bool = False,
) -> None:
    """Filter, deduplicate, and rank hits by allowlist relevance and depth."""
    ranked: list[tuple[int, str, str, str]] = []
    for hit in raw_hits:
        cleaned_url = _clean_http_url(hit.get("url", ""))
        if cleaned_url is None:
            continue
        title = hit.get("title", "").strip()
        if _is_filtered_reference(cleaned_url, title, include_pinterest=include_pinterest):
            continue

        is_pin = is_pinterest_pin_url(cleaned_url)
        if pinterest_only and not is_pin:
            continue

        domain = _normalize_domain(cleaned_url)
        parsed = urlparse(cleaned_url)
        dedupe_key = (
            f"{domain}{parsed.path.rstrip('/')}".lower()
            if (pinterest_only or is_pin)
            else domain
        )
        if not domain or not dedupe_key or dedupe_key in seen_domains:
            continue

        is_deep = len(parsed.path.strip("/")) > 0
        in_allowlist = any(domain == d or domain.endswith(f".{d}") for d in allowlist_set)
        priority = (2 if in_allowlist else 0) + (1 if is_deep else 0)
        ranked.append((priority, dedupe_key, cleaned_url, title or domain))

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, dedupe_key, cleaned_url, title in ranked:
        if len(collected) >= count:
            break
        if dedupe_key in seen_domains:
            continue
        seen_domains.add(dedupe_key)
        collected.append({"url": cleaned_url, "title": title})


def find_niche_references(
    niche: str,
    target_format: TargetFormat,
    count: int = 3,
    custom_urls: list[str] | None = None,
    include_pinterest: bool = True,
    active_settings: Settings | None = None,
) -> list[dict[str, str]]:
    """Discover up to ``count`` curated live-site + Pinterest reference URLs across Tavily, Serper, or DDGS."""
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
    pin_hint = _PINTEREST_FORMAT_HINTS[target_format]
    site_clause = " OR ".join(f"site:{domain}" for domain in allowlist)

    tavily_key = _resolve_api_key(cfg, "TAVILY_API_KEY")
    serper_key = _resolve_api_key(cfg, "SERPER_API_KEY")

    web_target = min(2, count) if (include_pinterest and count >= 2) else count
    pin_max_target = 2 if count >= 4 else 1

    bucket_a_all: list[dict[str, str]] = []
    seen_web_keys: set[str] = set()
    fetch_limit = max(count * 4, 10)

    def _run_bucket_a_tavily() -> None:
        if not tavily_key or len(bucket_a_all) >= count:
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
                bucket_a_all,
                seen_web_keys,
                allowlist_set,
                count,
                include_pinterest=False,
            )
            if len(bucket_a_all) < count:
                broad_hits = _search_tavily(
                    f"{cleaned_niche} {hint}",
                    tavily_key,
                    fetch_limit,
                    include_domains=None,
                )
                _collect_filtered_hits(
                    broad_hits,
                    bucket_a_all,
                    seen_web_keys,
                    allowlist_set,
                    count,
                    include_pinterest=False,
                )
        except Exception as exc:
            logger.warning("Tavily live-site search failed, falling back: %s", exc)

    def _run_bucket_a_serper() -> None:
        if not serper_key or len(bucket_a_all) >= count:
            return
        try:
            hits = _search_serper(
                f"{cleaned_niche} {hint} ({site_clause})",
                serper_key,
                fetch_limit,
            )
            _collect_filtered_hits(
                hits,
                bucket_a_all,
                seen_web_keys,
                allowlist_set,
                count,
                include_pinterest=False,
            )
            if len(bucket_a_all) < count:
                broad_hits = _search_serper(f"{cleaned_niche} {hint}", serper_key, fetch_limit)
                _collect_filtered_hits(
                    broad_hits,
                    bucket_a_all,
                    seen_web_keys,
                    allowlist_set,
                    count,
                    include_pinterest=False,
                )
        except Exception as exc:
            logger.warning("Serper live-site search failed, falling back: %s", exc)

    def _run_bucket_a_ddgs() -> None:
        if len(bucket_a_all) >= count:
            return
        initial_queries = [
            f"{cleaned_niche} {hint} ({site_clause})",
            f"{cleaned_niche} {hint}",
        ]
        try:
            with ThreadPoolExecutor(max_workers=2) as ddgs_pool:
                batch_results = list(ddgs_pool.map(lambda q: _search_ddgs(q, fetch_limit), initial_queries, timeout=15.0))
        except Exception as exc:
            logger.warning("DDGS initial batch query failed: %s", exc)
            batch_results = []
        for hits in batch_results:
            if len(bucket_a_all) >= count:
                break
            _collect_filtered_hits(
                hits,
                bucket_a_all,
                seen_web_keys,
                allowlist_set,
                count,
                include_pinterest=False,
            )

        for domain in allowlist:
            if len(bucket_a_all) >= count:
                break
            query = f"{cleaned_niche} site:{domain}"
            try:
                hits = _search_ddgs(query, fetch_limit)
                _collect_filtered_hits(
                    hits,
                    bucket_a_all,
                    seen_web_keys,
                    allowlist_set,
                    count,
                    include_pinterest=False,
                )
            except Exception as exc:
                logger.warning("DDGS live-site query failed (%s): %s", query, exc)

    def _run_bucket_a() -> None:
        _run_bucket_a_tavily()
        _run_bucket_a_serper()
        _run_bucket_a_ddgs()

    bucket_b: list[dict[str, str]] = []

    def _run_bucket_b() -> None:
        if not include_pinterest or (count < 2 and len(bucket_a_all) > 0):
            return
        pin_target = min(2, max(pin_max_target, count - web_target))
        seen_pin_keys: set[str] = set()
        pin_queries = [
            f'site:pinterest.com/pin "{cleaned_niche}" {pin_hint}',
            f"site:pinterest.com/pin {cleaned_niche} {pin_hint}",
        ]

        provider_runners: list[tuple[str, Any]] = []
        if tavily_key:
            provider_runners.append(
                ("Tavily", lambda q: _search_tavily(q, tavily_key, fetch_limit, include_domains=["pinterest.com"]))
            )
        if serper_key:
            provider_runners.append(("Serper", lambda q: _search_serper(q, serper_key, fetch_limit)))
        provider_runners.append(("DDGS", lambda q: _search_ddgs(q, fetch_limit)))

        for provider_name, runner_fn in provider_runners:
            if len(bucket_b) >= pin_target:
                break
            for query in pin_queries:
                if len(bucket_b) >= pin_target:
                    break
                try:
                    hits = runner_fn(query)
                    _collect_filtered_hits(
                        hits,
                        bucket_b,
                        seen_pin_keys,
                        allowlist_set,
                        pin_target,
                        include_pinterest=True,
                        pinterest_only=True,
                    )
                except Exception as exc:
                    logger.warning("%s Pinterest pin search failed (%s): %s", provider_name, query, exc)

    if include_pinterest and count >= 2:
        with ThreadPoolExecutor(max_workers=2) as search_pool:
            fut_a = search_pool.submit(_run_bucket_a)
            fut_b = search_pool.submit(_run_bucket_b)
            fut_a.result(timeout=20.0)
            fut_b.result(timeout=20.0)
    else:
        _run_bucket_a()
        if include_pinterest and not bucket_a_all:
            _run_bucket_b()

    bucket_a = [row for row in bucket_a_all if not is_pinterest_url(row["url"])][:web_target]
    bucket_a_urls = {row["url"] for row in bucket_a}
    bucket_a_overflow = [row for row in bucket_a_all if row["url"] not in bucket_a_urls]

    merged: list[dict[str, str]] = []
    seen_final: set[str] = set()
    for row in [*bucket_a, *bucket_b, *bucket_a_overflow]:
        url = row["url"]
        if url in seen_final:
            continue
        seen_final.add(url)
        merged.append(row)
        if len(merged) >= count:
            break

    return merged


__all__ = [
    "find_niche_references",
    "is_broken_title",
    "is_non_html_or_search_url",
    "is_pinterest_pin_url",
    "is_pinterest_url",
    "is_public_http_url",
]
