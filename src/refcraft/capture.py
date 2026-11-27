"""Multimodal reference capture and design-token extraction across Web, PDF, PPTX, and APK."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import httpx
import pymupdf
import pypdfium2
from PIL import Image
from playwright.async_api import Browser, Page, TimeoutError as PlaywrightTimeoutError, async_playwright
from pptx import Presentation

from refcraft.builders.base import _summarize_error_line
from refcraft.cache import slugify
from refcraft.config import PROJECT_ROOT
from refcraft.schemas import ExtractedStyles, TargetFormat
from refcraft.search import is_broken_title, is_non_html_or_search_url, is_pinterest_url, is_public_http_url

logger = logging.getLogger(__name__)

MAX_FULLPAGE_HEIGHT = 4500
PER_SITE_CAPTURE_TIMEOUT_SECONDS = 25.0
_PDF_RENDER_DPI = 150
_MAX_RENDERED_PAGES = 3

_COOKIE_BANNER_HIDE_CSS = """
#onetrust-banner-sdk,
.onetrust-pc-dark-filter,
#CybotCookiebotDialog,
#CybotCookiebotDialogBodyUnderlay,
.cc-window,
.cc-banner,
.osano-cm-window,
#didomi-host,
[id*="cookie-banner" i],
[class*="cookie-banner" i],
[id*="cookie-consent" i],
[class*="cookie-consent" i],
[aria-label*="cookie" i][role="dialog"] {
    display: none !important;
    visibility: hidden !important;
    pointer-events: none !important;
}
"""

_DOM_EXTRACT_JS = """
() => {
    const genericFonts = new Set([
        "sans-serif", "serif", "monospace", "cursive", "fantasy",
        "system-ui", "ui-sans-serif", "ui-serif", "ui-monospace", "emoji", "math"
    ]);

    const canvas = document.createElement("canvas");
    canvas.width = 1;
    canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });

    function toHexColor(raw) {
        if (!raw || raw === "transparent" || raw === "none") return null;
        const rgbMatch = raw.match(/rgba?\\(\\s*(\\d+(?:\\.\\d+)?)[,\\s]+(\\d+(?:\\.\\d+)?)[,\\s]+(\\d+(?:\\.\\d+)?)(?:[,/\\s]+([\\d.]+%?))?\\s*\\)/i);
        if (rgbMatch) {
            const alphaRaw = rgbMatch[4];
            if (alphaRaw !== undefined) {
                const alpha = alphaRaw.endsWith("%") ? parseFloat(alphaRaw) / 100 : parseFloat(alphaRaw);
                if (alpha <= 0.05) return null;
            }
            const r = Math.max(0, Math.min(255, Math.round(parseFloat(rgbMatch[1]))));
            const g = Math.max(0, Math.min(255, Math.round(parseFloat(rgbMatch[2]))));
            const b = Math.max(0, Math.min(255, Math.round(parseFloat(rgbMatch[3]))));
            return "#" + [r, g, b].map(v => v.toString(16).padStart(2, "0")).join("").toUpperCase();
        }
        if (ctx) {
            ctx.clearRect(0, 0, 1, 1);
            ctx.fillStyle = "rgba(0,0,0,0)";
            ctx.fillStyle = raw;
            ctx.fillRect(0, 0, 1, 1);
            const data = ctx.getImageData(0, 0, 1, 1).data;
            if (data[3] <= 12) return null;
            return "#" + [data[0], data[1], data[2]].map(v => v.toString(16).padStart(2, "0")).join("").toUpperCase();
        }
        return null;
    }

    function isVisible(el, style) {
        if (!style || style.display === "none" || style.visibility === "hidden") return false;
        if (parseFloat(style.opacity || "1") <= 0.05) return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 1 && rect.height > 1;
    }

    const fontCounts = new Map();
    const genericCounts = new Map();
    const colorCounts = new Map();
    const radiusCounts = new Map();
    const spacingNotes = [];
    const seenSpacing = new Set();

    function bump(map, key, weight = 1) {
        if (!key) return;
        map.set(key, (map.get(key) || 0) + weight);
    }

    const candidates = Array.from(document.querySelectorAll("body, header, nav, main, section, article, aside, footer, div, h1, h2, h3, p, a, button, input, span, img"));
    const limit = Math.min(candidates.length, 500);

    for (let i = 0; i < limit; i++) {
        const el = candidates[i];
        const style = window.getComputedStyle(el);
        if (!isVisible(el, style)) continue;

        const rect = el.getBoundingClientRect();
        const tag = el.tagName.toLowerCase();
        const weight = tag === "body" || tag === "main" || tag === "header" || tag === "h1" ? 3 : 1;

        const families = (style.fontFamily || "")
            .split(",")
            .map(f => f.trim().replace(/^["']|["']$/g, ""))
            .filter(Boolean);
        let pickedNamed = false;
        for (const fam of families) {
            if (genericFonts.has(fam.toLowerCase())) {
                if (!pickedNamed) bump(genericCounts, fam, 1);
            } else {
                bump(fontCounts, fam, weight);
                pickedNamed = true;
                break;
            }
        }

        const bgHex = toHexColor(style.backgroundColor);
        if (bgHex) bump(colorCounts, bgHex, rect.width * rect.height > 20000 ? 3 : 1);

        const fgHex = toHexColor(style.color);
        if (fgHex) bump(colorCounts, fgHex, tag.startsWith("h") || tag === "a" || tag === "button" ? 2 : 1);

        const br = (style.borderRadius || "").trim();
        if (br && !br.includes("%")) {
            const firstToken = br.split(/\\s+/)[0];
            if (firstToken) bump(radiusCounts, firstToken, tag === "button" || tag === "input" || tag === "a" ? 2 : 1);
        } else if (br) {
            bump(radiusCounts, br, 1);
        }

        if (["main", "section", "header", "footer", "div"].includes(tag) && spacingNotes.length < 6) {
            if (style.maxWidth && style.maxWidth !== "none" && style.maxWidth !== "0px") {
                const note = `container max-width: ${style.maxWidth}`;
                if (!seenSpacing.has(note)) {
                    seenSpacing.add(note);
                    spacingNotes.push(note);
                }
            }
            if ((tag === "section" || tag === "main" || tag === "div") && style.paddingTop && style.paddingTop !== "0px") {
                const note = `${tag} vertical padding: ${style.paddingTop} / ${style.paddingBottom}`;
                if (!seenSpacing.has(note)) {
                    seenSpacing.add(note);
                    spacingNotes.push(note);
                }
            }
            if ((style.display === "grid" || style.display === "flex") && style.gap && style.gap !== "normal" && style.gap !== "0px") {
                const note = `${style.display} gap: ${style.gap}`;
                if (!seenSpacing.has(note)) {
                    seenSpacing.add(note);
                    spacingNotes.push(note);
                }
            }
        }
    }

    const sortedNamedFonts = Array.from(fontCounts.entries()).sort((a, b) => b[1] - a[1]).map(e => e[0]);
    const sortedGenericFonts = Array.from(genericCounts.entries()).sort((a, b) => b[1] - a[1]).map(e => e[0]);
    const fonts = (sortedNamedFonts.length ? sortedNamedFonts : sortedGenericFonts).slice(0, 6);

    const colors_hex = Array.from(colorCounts.entries()).sort((a, b) => b[1] - a[1]).slice(0, 10).map(e => e[0]);
    const border_radii = Array.from(radiusCounts.entries()).sort((a, b) => b[1] - a[1]).slice(0, 5).map(e => e[0]);

    const landmarkParts = [];
    for (const sel of ["header", "nav", "main", "main > section", "footer"]) {
        const matches = document.querySelectorAll(sel);
        if (matches.length > 0) {
            const firstStyle = window.getComputedStyle(matches[0]);
            const disp = firstStyle.display;
            const cols = disp === "grid" && firstStyle.gridTemplateColumns !== "none"
                ? ` (${firstStyle.gridTemplateColumns.split(/\\s+/).length} cols)`
                : "";
            landmarkParts.push(`${sel} x${matches.length} [${disp}${cols}]`);
        }
    }

    const bodyText = (document.body ? (document.body.innerText || "") : "").trim();
    const docHeight = Math.max(document.documentElement.scrollHeight || 0, document.body ? document.body.scrollHeight : 0);
    const bodyChildren = document.body ? document.body.children.length : 0;
    const layout_summary = landmarkParts.length > 0
        ? `Landmarks: ${landmarkParts.join(", ")}; docHeight=${docHeight}px`
        : `Minimal landmark structure (${bodyChildren} body children); viewport=${window.innerWidth}x${window.innerHeight}, docHeight=${docHeight}px`;

    return {
        title: (document.title || "").trim(),
        fonts,
        colors_hex,
        border_radii,
        spacing_notes: spacingNotes.slice(0, 6),
        layout_summary,
        bodyTextLen: bodyText.length,
        bodyTextSample: bodyText.slice(0, 300),
    };
}
"""

_SUBSET_FONT_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")
_VALID_HEX_RE = re.compile(r"^#[0-9A-F]{6}$")
_PINIMG_URL_RE = re.compile(
    r"https://i\.pinimg\.com/(?:originals|1200x|736x|564x|[0-9]+x)/[^\s\"'<>\\){}]+?\.(?:jpe?g|png|webp)(?=$|[\s\"'<>\\){},;])",
    re.IGNORECASE,
)
_PINTEREST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _format_screenshot_path(image_path: Path, out_dir: Path) -> str:
    """Format screenshot path relative to PROJECT_ROOT when inside repo, else relative to out_dir."""
    resolved_img = image_path.resolve()
    resolved_root = PROJECT_ROOT.resolve()
    try:
        return resolved_img.relative_to(resolved_root).as_posix()
    except ValueError:
        return resolved_img.relative_to(out_dir.resolve()).as_posix()


def _sample_image_hex_colors(image_path: Path, limit: int = 10) -> list[str]:
    """Extract dominant #RRGGBB hex colors from a rendered PNG using Pillow quantization."""
    with Image.open(image_path) as raw_img:
        rgb = raw_img.convert("RGB")
        rgb.thumbnail((256, 256))
        quantized = rgb.quantize(colors=max(limit * 2, 16), method=Image.Quantize.MEDIANCUT)
        palette = quantized.getpalette() or []
        counts = quantized.getcolors(maxcolors=256) or []

    sorted_colors = sorted(counts, key=lambda item: item[0], reverse=True)
    hex_colors: list[str] = []
    seen: set[str] = set()
    for _, idx in sorted_colors:
        base = idx * 3
        if base + 2 >= len(palette):
            continue
        r, g, b = palette[base], palette[base + 1], palette[base + 2]
        hex_code = f"#{r:02X}{g:02X}{b:02X}"
        if hex_code not in seen:
            seen.add(hex_code)
            hex_colors.append(hex_code)
        if len(hex_colors) >= limit:
            break
    return hex_colors


def _float_rgb_to_hex(rgb_tuple: tuple[float, ...] | list[float] | None) -> str | None:
    """Convert a PyMuPDF 0..1 float RGB/gray sequence into #RRGGBB."""
    if not rgb_tuple:
        return None
    if len(rgb_tuple) == 1:
        val = max(0, min(255, round(rgb_tuple[0] * 255)))
        return f"#{val:02X}{val:02X}{val:02X}"
    if len(rgb_tuple) >= 3:
        r = max(0, min(255, round(rgb_tuple[0] * 255)))
        g = max(0, min(255, round(rgb_tuple[1] * 255)))
        b = max(0, min(255, round(rgb_tuple[2] * 255)))
        return f"#{r:02X}{g:02X}{b:02X}"
    return None


async def _fetch_public_with_ssrf_redirects(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_hops: int = 6,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Fetch a public HTTP(S) URL while validating is_public_http_url on every redirect hop."""
    current = url.strip()
    for _ in range(max_hops + 1):
        if not is_public_http_url(current):
            raise ValueError(f"Blocked non-public or invalid URL target: {current!r}")
        response = await client.get(current, follow_redirects=False, headers=headers)
        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("location")
            if not location:
                break
            current = urljoin(str(response.url), location.strip())
            continue
        response.raise_for_status()
        return response
    raise ValueError(f"Exceeded max redirect hops ({max_hops}) while fetching {url!r}")


def _pinimg_resolution_rank(url: str) -> tuple[int, int]:
    """Score Pinterest image URLs so originals and 1200x rank highest."""
    lower = url.lower()
    if "i.pinimg.com/originals/" in lower:
        return (5, len(url))
    if "i.pinimg.com/1200x/" in lower:
        return (4, len(url))
    if "i.pinimg.com/736x/" in lower:
        return (3, len(url))
    if "i.pinimg.com/564x/" in lower:
        return (2, len(url))
    if "i.pinimg.com/" in lower:
        return (1, len(url))
    return (0, len(url))


def _walk_json_for_images(node: Any, out: list[str]) -> None:
    """Collect ImageObject and i.pinimg.com URLs recursively from JSON-LD payloads."""
    if isinstance(node, dict):
        node_type = str(node.get("@type") or "").lower()
        keys = ("contentUrl", "url", "image", "thumbnailUrl") if "imageobject" in node_type else ("image", "contentUrl")
        for key in keys:
            val = node.get(key)
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                out.append(val)
            elif isinstance(val, (dict, list)):
                _walk_json_for_images(val, out)
        for v in node.values():
            if isinstance(v, str) and "i.pinimg.com/" in v:
                out.append(v)
            elif isinstance(v, (dict, list)):
                _walk_json_for_images(v, out)
    elif isinstance(node, list):
        for item in node:
            _walk_json_for_images(item, out)


def _extract_pinterest_image_candidates(html: str, base_url: str) -> tuple[str, list[str]]:
    """Extract page title and prioritized public image candidates from Pinterest HTML."""
    soup = BeautifulSoup(html, "html.parser")
    raw_candidates: list[str] = []

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.IGNORECASE)}):
        text = script.string or script.get_text() or ""
        if not text.strip():
            continue
        try:
            parsed = json.loads(text)
            _walk_json_for_images(parsed, raw_candidates)
        except Exception:
            pass

    for attr_name, attr_val in (("property", "og:image"), ("property", "og:image:secure_url"), ("name", "twitter:image")):
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            raw_candidates.append(str(tag["content"]).strip())

    for match in _PINIMG_URL_RE.findall(html):
        raw_candidates.append(match.rstrip("\\"))

    for img in soup.find_all("img"):
        src = img.get("src")
        if isinstance(src, str) and "i.pinimg.com/" in src:
            raw_candidates.append(src.strip())

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in raw_candidates:
        cleaned = raw.strip().rstrip("\\)}\"'")
        resolved = urljoin(base_url, cleaned)
        if resolved in seen:
            continue
        if not is_public_http_url(resolved):
            continue
        seen.add(resolved)
        deduped.append(resolved)

    deduped.sort(key=_pinimg_resolution_rank, reverse=True)

    title = ""
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content"):
        title = str(og_title["content"]).strip()
    elif soup.title and soup.title.string:
        title = soup.title.string.strip()

    return title, deduped


async def _capture_pinterest_pin(
    url: str,
    out_dir: Path,
    *,
    ref_dir: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> ExtractedStyles | None:
    """Capture public high-res i.pinimg.com visual reference without logging into Pinterest."""
    if not is_public_http_url(url):
        logger.warning("Blocked non-public Pinterest URL: %s", url)
        return None

    target_dir = ref_dir if ref_dir is not None else _make_ref_dir(out_dir, 1, url)
    target_dir.mkdir(parents=True, exist_ok=True)

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=False, timeout=20.0)
    try:
        page_resp = await _fetch_public_with_ssrf_redirects(client, url, headers=_PINTEREST_HEADERS)
        title, candidates = _extract_pinterest_image_candidates(page_resp.text, str(page_resp.url))
        if not candidates:
            logger.warning("No public i.pinimg.com/og:image candidate found for %s", url)
            return None

        saved_path: Path | None = None
        width = 0
        height = 0
        for img_url in candidates[:5]:
            try:
                img_resp = await _fetch_public_with_ssrf_redirects(
                    client,
                    img_url,
                    headers={"User-Agent": _PINTEREST_HEADERS["User-Agent"], "Accept": "image/*,*/*;q=0.8"},
                )
                with Image.open(io.BytesIO(img_resp.content)) as pil_img:
                    rgb = pil_img.convert("RGB")
                    width, height = rgb.size
                    saved_path = target_dir / "pinterest_ref.png"
                    rgb.save(saved_path, format="PNG")
                break
            except Exception as exc:
                logger.warning("Pinterest image candidate failed (%s): %s", img_url, exc)

        if saved_path is None or not saved_path.is_file():
            return None

        colors_hex = _sample_image_hex_colors(saved_path, limit=10)
        return ExtractedStyles(
            url=url,
            title=title or "Pinterest Moodboard Reference",
            screenshot_paths=[_format_screenshot_path(saved_path, out_dir)],
            fonts=[],
            colors_hex=colors_hex,
            border_radii=[],
            spacing_notes=[f"image resolution: {width}x{height}px"],
            layout_summary="Autonomous Pinterest visual moodboard reference",
        )
    except Exception as exc:
        logger.warning("Pinterest capture failed for %s: %s", url, exc)
        return None
    finally:
        if owns_client:
            await client.aclose()


def _make_ref_dir(out_dir: Path, index: int, label: str) -> Path:
    """Create a deterministic, collision-free per-reference output directory."""
    safe = slugify(label, max_length=40, context=str(index))
    ref_dir = out_dir / f"ref_{index:02d}_{safe}"
    ref_dir.mkdir(parents=True, exist_ok=True)
    return ref_dir


_BOT_BODY_RE = re.compile(
    r"(?:just\s+a\s+moment|checking\s+your\s+browser|verify\s+you\s+are\s+human|"
    r"enable\s+javascript\s+and\s+cookies|attention\s+required|403\s+forbidden|access\s+denied)",
    re.IGNORECASE,
)


def is_broken_web_capture(
    *,
    url: str,
    final_url: str,
    status_code: int | None,
    content_type: str,
    title: str,
    body_text_len: int,
    body_text_sample: str,
) -> str | None:
    """Return a concise rejection reason when a captured web page is broken, blocked, non-HTML, or empty."""
    if is_non_html_or_search_url(url) or is_non_html_or_search_url(final_url):
        return "non-HTML path or search-results URL"
    if status_code is not None and status_code >= 400:
        return f"HTTP status {status_code}"
    ct_lower = (content_type or "").lower()
    if ct_lower and not any(tok in ct_lower for tok in ("text/html", "application/xhtml")):
        return f"non-HTML content-type {ct_lower.split(';', 1)[0]}"
    if is_broken_title(title):
        return f"blocked or error title {title!r}"
    if _BOT_BODY_RE.search(body_text_sample or ""):
        return "bot/Cloudflare challenge page content"
    if body_text_len < 40:
        return f"near-empty capture ({body_text_len} chars)"
    final_host = (urlparse(final_url or url).hostname or "").lower().removeprefix("www.")
    title_clean = title.strip().lower().removeprefix("www.")
    if body_text_len < 100 and final_host and title_clean == final_host:
        return f"sparse bare-domain challenge shell ({body_text_len} chars)"
    return None


async def _capture_web_url(
    browser: Browser,
    url: str,
    target_format: TargetFormat,
    out_dir: Path,
    ref_dir: Path,
) -> ExtractedStyles:
    """Capture desktop/mobile viewport + capped fullpage PNGs and extract computed DOM styles."""
    if is_non_html_or_search_url(url):
        shutil.rmtree(ref_dir, ignore_errors=True)
        raise ValueError(f"Rejected non-HTML or search-results reference URL: {url}")

    viewport = {"width": 390, "height": 844} if target_format == "apk" else {"width": 1440, "height": 900}
    user_agent = (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        if target_format == "apk"
        else "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )

    context = await browser.new_context(
        viewport=viewport,
        device_scale_factor=1,
        user_agent=user_agent,
    )
    try:
        page: Page = await context.new_page()
        goto_response = None
        try:
            goto_response = await page.goto(url, wait_until="networkidle", timeout=10000)
        except PlaywrightTimeoutError:
            logger.warning("networkidle timed out for %s; falling back to domcontentloaded", url)
            if page.url == "about:blank":
                goto_response = await page.goto(url, wait_until="domcontentloaded", timeout=8000)
            else:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            await page.wait_for_timeout(1000)

        await page.add_style_tag(content=_COOKIE_BANNER_HIDE_CSS)
        await page.evaluate(
            "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
            "new Promise(r => setTimeout(r, 2000))])"
        )
        await page.wait_for_timeout(250)

        dom_data = await page.evaluate(_DOM_EXTRACT_JS)
        status_code = goto_response.status if goto_response is not None else None
        content_type = (goto_response.headers.get("content-type", "") if goto_response is not None else "")
        page_title = str(dom_data.get("title") or "")
        rejection = is_broken_web_capture(
            url=url,
            final_url=page.url or url,
            status_code=status_code,
            content_type=content_type,
            title=page_title,
            body_text_len=int(dom_data.get("bodyTextLen") or 0),
            body_text_sample=str(dom_data.get("bodyTextSample") or ""),
        )
        if rejection is not None:
            shutil.rmtree(ref_dir, ignore_errors=True)
            raise ValueError(f"Rejected broken reference {url}: {rejection}")

        viewport_path = ref_dir / "viewport.png"
        fullpage_path = ref_dir / "fullpage.png"

        await page.screenshot(path=str(viewport_path), full_page=False, animations="disabled")
        await page.screenshot(path=str(fullpage_path), full_page=True, animations="disabled")

        with Image.open(fullpage_path) as img:
            if img.height > MAX_FULLPAGE_HEIGHT:
                cropped = img.crop((0, 0, img.width, MAX_FULLPAGE_HEIGHT))
                cropped.save(fullpage_path)

        colors_hex = [
            c.upper()
            for c in dom_data.get("colors_hex", [])
            if isinstance(c, str) and _VALID_HEX_RE.fullmatch(c.upper())
        ][:10]
        if not colors_hex:
            colors_hex = _sample_image_hex_colors(viewport_path, limit=10)

        screenshot_paths = [
            _format_screenshot_path(viewport_path, out_dir),
            _format_screenshot_path(fullpage_path, out_dir),
        ]

        return ExtractedStyles(
            url=url,
            title=page_title or (urlparse(url).hostname or url),
            screenshot_paths=screenshot_paths,
            fonts=[str(f) for f in dom_data.get("fonts", []) if f][:6],
            colors_hex=colors_hex,
            border_radii=[str(r) for r in dom_data.get("border_radii", []) if r][:5],
            spacing_notes=[str(s) for s in dom_data.get("spacing_notes", []) if s][:6],
            layout_summary=str(dom_data.get("layout_summary") or "Web document layout"),
        )
    finally:
        await context.close()


def _extract_pdf_styles(
    pdf_path: Path,
    source_url: str,
    out_dir: Path,
    ref_dir: Path,
) -> ExtractedStyles:
    """Render up to 3 PDF pages at 150 DPI and extract real fonts, sizes, and hex colors."""
    font_weights: Counter[str] = Counter()
    size_counts: Counter[float] = Counter()
    color_counts: Counter[str] = Counter()
    screenshot_paths: list[str] = []
    block_counts: list[int] = []
    page_size_note = ""
    title = pdf_path.stem

    with pymupdf.open(str(pdf_path)) as doc:
        total_pages = len(doc)
        meta_title = (doc.metadata or {}).get("title", "")
        if isinstance(meta_title, str) and meta_title.strip():
            title = meta_title.strip()

        pages_to_inspect = min(total_pages, _MAX_RENDERED_PAGES)
        for page_idx in range(pages_to_inspect):
            page = doc[page_idx]
            if page_idx == 0:
                rect = page.rect
                page_size_note = f"page size: {rect.width:.0f}x{rect.height:.0f}pt ({total_pages} pages)"

            pix = page.get_pixmap(dpi=_PDF_RENDER_DPI)
            img_path = ref_dir / f"page_{page_idx + 1}.png"
            pix.save(str(img_path))
            screenshot_paths.append(_format_screenshot_path(img_path, out_dir))

            text_dict = page.get_text("dict")
            blocks = text_dict.get("blocks", [])
            block_counts.append(len(blocks))
            for block in blocks:
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        text = str(span.get("text") or "").strip()
                        if not text:
                            continue
                        weight = max(1, len(text))
                        raw_font = str(span.get("font") or "").strip()
                        clean_font = _SUBSET_FONT_PREFIX_RE.sub("", raw_font)
                        if clean_font:
                            font_weights[clean_font] += weight

                        span_size = span.get("size")
                        if isinstance(span_size, (int, float)) and span_size > 0:
                            size_counts[round(float(span_size), 1)] += weight

                        span_color = span.get("color")
                        if isinstance(span_color, int):
                            color_counts[f"#{span_color & 0xFFFFFF:06X}"] += weight

            for drawing in page.get_drawings():
                for key in ("fill", "color"):
                    hex_col = _float_rgb_to_hex(drawing.get(key))
                    if hex_col:
                        color_counts[hex_col] += 2

    colors_hex = [c for c, _ in color_counts.most_common(10)]
    if screenshot_paths:
        first_img = ref_dir / "page_1.png"
        if first_img.is_file():
            for sampled in _sample_image_hex_colors(first_img, limit=10):
                if sampled not in colors_hex:
                    colors_hex.append(sampled)
                if len(colors_hex) >= 10:
                    break

    top_sizes = sorted({sz for sz, _ in size_counts.most_common(6)}, reverse=True)
    spacing_notes: list[str] = []
    if page_size_note:
        spacing_notes.append(page_size_note)
    if top_sizes:
        spacing_notes.append("font sizes: " + ", ".join(f"{s:g}pt" for s in top_sizes))

    avg_blocks = round(sum(block_counts) / len(block_counts), 1) if block_counts else 0
    layout_summary = (
        f"PDF document: {total_pages} page(s), rendered {pages_to_inspect} at {_PDF_RENDER_DPI} DPI, "
        f"avg {avg_blocks} layout blocks/page"
    )
    if page_size_note:
        layout_summary = f"{layout_summary}; {page_size_note}"

    return ExtractedStyles(
        url=source_url,
        title=title,
        screenshot_paths=screenshot_paths,
        fonts=[f for f, _ in font_weights.most_common(6)],
        colors_hex=colors_hex[:10],
        border_radii=[],
        spacing_notes=spacing_notes,
        layout_summary=layout_summary,
    )


def _extract_pptx_styles(
    pptx_path: Path,
    out_dir: Path,
    ref_dir: Path,
) -> ExtractedStyles:
    """Parse slide geometry, fonts, and theme colors via python-pptx; render via soffice + pypdfium2 if available."""
    prs = Presentation(str(pptx_path))
    width_in = (prs.slide_width or 0) / 914400
    height_in = (prs.slide_height or 0) / 914400
    slide_count = len(prs.slides)

    font_counts: Counter[str] = Counter()
    size_counts: Counter[float] = Counter()
    color_counts: Counter[str] = Counter()
    layout_names: list[str] = []

    if prs.slide_masters:
        master_el = prs.slide_masters[0].element
        for node in master_el.iter():
            local = node.tag.rsplit("}", 1)[-1]
            if local in {"srgbClr", "sysClr"}:
                val = node.attrib.get("val") or node.attrib.get("lastClr") or ""
                if re.fullmatch(r"[0-9a-fA-F]{6}", val):
                    color_counts[f"#{val.upper()}"] += 2
            elif local in {"latin", "ea", "cs"}:
                typeface = node.attrib.get("typeface", "").strip()
                if typeface and not typeface.startswith("+"):
                    font_counts[typeface] += 2

    for slide in prs.slides:
        if slide.slide_layout and slide.slide_layout.name:
            if slide.slide_layout.name not in layout_names:
                layout_names.append(slide.slide_layout.name)
        for shape in slide.shapes:
            try:
                if shape.fill and shape.fill.fore_color and shape.fill.fore_color.rgb:
                    color_counts[f"#{str(shape.fill.fore_color.rgb).upper()}"] += 1
            except Exception:
                pass
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                for run in para.runs:
                    text_len = max(1, len(run.text.strip()))
                    if run.font.name:
                        font_counts[run.font.name.strip()] += text_len
                    if run.font.size is not None:
                        size_counts[round(run.font.size.pt, 1)] += text_len
                    try:
                        if run.font.color and run.font.color.rgb:
                            color_counts[f"#{str(run.font.color.rgb).upper()}"] += text_len
                    except Exception:
                        pass

    screenshot_paths: list[str] = []
    soffice_bin = shutil.which("soffice") or shutil.which("soffice.exe")
    if soffice_bin:
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                subprocess.run(
                    [
                        soffice_bin,
                        "--headless",
                        "--convert-to",
                        "pdf",
                        "--outdir",
                        tmp_dir,
                        str(pptx_path),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                )
                converted_pdf = Path(tmp_dir) / f"{pptx_path.stem}.pdf"
                if converted_pdf.is_file():
                    pdf_doc = pypdfium2.PdfDocument(str(converted_pdf))
                    try:
                        render_count = min(len(pdf_doc), _MAX_RENDERED_PAGES)
                        for idx in range(render_count):
                            page = pdf_doc[idx]
                            bitmap = page.render(scale=_PDF_RENDER_DPI / 72.0)
                            pil_img = bitmap.to_pil()
                            slide_img = ref_dir / f"slide_{idx + 1}.png"
                            pil_img.save(str(slide_img))
                            screenshot_paths.append(_format_screenshot_path(slide_img, out_dir))
                    finally:
                        pdf_doc.close()
        except Exception as exc:
            logger.warning("LibreOffice PPTX rendering failed for %s: %s", pptx_path, exc)

    spacing_notes = [f"slide size: {width_in:.2f}in x {height_in:.2f}in ({slide_count} slides)"]
    if size_counts:
        top_sizes = sorted({s for s, _ in size_counts.most_common(6)}, reverse=True)
        spacing_notes.append("font sizes: " + ", ".join(f"{s:g}pt" for s in top_sizes))

    layout_desc = ", ".join(layout_names[:5]) if layout_names else "custom slide layouts"
    layout_summary = (
        f"PPTX deck: {slide_count} slide(s), {width_in:.2f}x{height_in:.2f}in; layouts: {layout_desc}"
    )

    return ExtractedStyles(
        url=pptx_path.as_posix(),
        title=pptx_path.stem,
        screenshot_paths=screenshot_paths,
        fonts=[f for f, _ in font_counts.most_common(6)],
        colors_hex=[c for c, _ in color_counts.most_common(10)],
        border_radii=[],
        spacing_notes=spacing_notes,
        layout_summary=layout_summary,
    )


def capture_local_apk_screen(out_dir: Path) -> ExtractedStyles | None:
    """Capture the active Android device/emulator screen and UI dump via adb if attached."""
    adb_bin = shutil.which("adb")
    if not adb_bin:
        return None

    try:
        devices_proc = subprocess.run(
            [adb_bin, "devices"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        logger.warning("adb devices check failed: %s", exc)
        return None

    if devices_proc.returncode != 0:
        return None

    attached = [
        line.split("\t", 1)[0].strip()
        for line in devices_proc.stdout.splitlines()[1:]
        if "\tdevice" in line
    ]
    if not attached:
        return None

    out_dir.mkdir(parents=True, exist_ok=True)
    viewport_path = out_dir / "viewport.png"
    xml_path = out_dir / "window_dump.xml"

    try:
        cap_proc = subprocess.run(
            [adb_bin, "exec-out", "screencap", "-p"],
            capture_output=True,
            timeout=15,
            check=True,
        )
        if not cap_proc.stdout.startswith(b"\x89PNG\r\n\x1a\n"):
            logger.warning("adb screencap did not return valid PNG bytes")
            return None
        viewport_path.write_bytes(cap_proc.stdout)
    except Exception as exc:
        logger.warning("adb screencap failed: %s", exc)
        return None

    layout_summary = "Android UI screen capture"
    spacing_notes: list[str] = []
    with Image.open(viewport_path) as img:
        spacing_notes.append(f"screen resolution: {img.width}x{img.height}px")

    try:
        subprocess.run(
            [adb_bin, "shell", "uiautomator", "dump", "/sdcard/window_dump.xml"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        xml_proc = subprocess.run(
            [adb_bin, "exec-out", "cat", "/sdcard/window_dump.xml"],
            capture_output=True,
            timeout=10,
            check=True,
        )
        xml_bytes = xml_proc.stdout
        if xml_bytes.strip():
            xml_path.write_bytes(xml_bytes)
            root = ET.fromstring(xml_bytes)
            classes = Counter(
                elem.attrib.get("class", "").rsplit(".", 1)[-1]
                for elem in root.iter("node")
                if elem.attrib.get("class")
            )
            top_widgets = ", ".join(f"{name} x{cnt}" for name, cnt in classes.most_common(6))
            node_count = sum(1 for _ in root.iter("node"))
            layout_summary = f"Android UI hierarchy ({node_count} nodes): {top_widgets or 'empty tree'}"
    except Exception as exc:
        logger.warning("adb uiautomator dump failed: %s", exc)

    colors_hex = _sample_image_hex_colors(viewport_path, limit=10)
    return ExtractedStyles(
        url=f"adb://{attached[0]}",
        title=f"Android Screen ({attached[0]})",
        screenshot_paths=[_format_screenshot_path(viewport_path, out_dir)],
        fonts=["Roboto"],
        colors_hex=colors_hex,
        border_radii=[],
        spacing_notes=spacing_notes,
        layout_summary=layout_summary,
    )


async def capture_references(
    urls: list[str],
    target_format: TargetFormat,
    out_dir: Path,
) -> list[ExtractedStyles]:
    """Capture visual screenshots and extract style tokens for a list of reference URLs/files."""
    if not urls:
        return []

    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[ExtractedStyles] = []

    classified: list[tuple[int, str, str]] = []
    needs_browser = False
    for idx, raw_item in enumerate(urls, start=1):
        item = raw_item.strip()
        if not item:
            continue
        lower = item.lower()
        parsed = urlparse(item)
        if lower.startswith(("http://", "https://")):
            if is_pinterest_url(item):
                classified.append((idx, item, "pinterest"))
            elif target_format == "pdf" and parsed.path.lower().endswith(".pdf"):
                classified.append((idx, item, "pdf_url"))
            else:
                classified.append((idx, item, "web"))
                needs_browser = True
        else:
            local = Path(item)
            suffix = local.suffix.lower()
            if suffix == ".pdf":
                classified.append((idx, item, "pdf_file"))
            elif suffix == ".pptx":
                classified.append((idx, item, "pptx_file"))
            else:
                classified.append((idx, item, "unknown"))

    playwright_cm = async_playwright() if needs_browser else None
    playwright_obj = await playwright_cm.__aenter__() if playwright_cm is not None else None
    browser: Browser | None = None
    try:
        if playwright_obj is not None:
            browser = await playwright_obj.chromium.launch(headless=True)

        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as http_client:
            sem = asyncio.Semaphore(4)

            async def _capture_one(idx: int, item: str, kind: str) -> ExtractedStyles | None:
                ref_dir = _make_ref_dir(out_dir, idx, item)
                async with sem:
                    try:
                        if kind == "pinterest":
                            return await asyncio.wait_for(
                                _capture_pinterest_pin(
                                    item,
                                    out_dir,
                                    ref_dir=ref_dir,
                                    http_client=http_client,
                                ),
                                timeout=PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                            )
                        if kind == "web":
                            assert browser is not None
                            return await asyncio.wait_for(
                                _capture_web_url(browser, item, target_format, out_dir, ref_dir),
                                timeout=PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                            )
                        if kind == "pdf_url":
                            resp = await asyncio.wait_for(
                                http_client.get(item),
                                timeout=PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                            )
                            resp.raise_for_status()
                            if resp.content.startswith(b"%PDF-"):
                                pdf_path = ref_dir / "source.pdf"
                                pdf_path.write_bytes(resp.content)
                                return _extract_pdf_styles(pdf_path, item, out_dir, ref_dir)
                            logger.info("URL %s did not return PDF bytes; falling back to Chromium capture", item)
                            if browser is not None:
                                return await asyncio.wait_for(
                                    _capture_web_url(browser, item, target_format, out_dir, ref_dir),
                                    timeout=PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                                )
                            async with async_playwright() as fallback_pw:
                                fb_browser = await fallback_pw.chromium.launch(headless=True)
                                try:
                                    return await asyncio.wait_for(
                                        _capture_web_url(fb_browser, item, target_format, out_dir, ref_dir),
                                        timeout=PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                                    )
                                finally:
                                    await fb_browser.close()
                        if kind == "pdf_file":
                            pdf_path = Path(item)
                            if not pdf_path.is_file():
                                raise FileNotFoundError(f"Local PDF not found: {item}")
                            return _extract_pdf_styles(pdf_path, pdf_path.as_posix(), out_dir, ref_dir)
                        if kind == "pptx_file":
                            pptx_path = Path(item)
                            if not pptx_path.is_file():
                                raise FileNotFoundError(f"Local PPTX not found: {item}")
                            return _extract_pptx_styles(pptx_path, out_dir, ref_dir)
                        logger.warning("Skipping unsupported reference target: %s", item)
                        return None
                    except (asyncio.TimeoutError, TimeoutError):
                        shutil.rmtree(ref_dir, ignore_errors=True)
                        logger.warning(
                            "Capture timed out after %.1fs for %s",
                            PER_SITE_CAPTURE_TIMEOUT_SECONDS,
                            item,
                        )
                        return None
                    except Exception as exc:
                        shutil.rmtree(ref_dir, ignore_errors=True)
                        logger.warning("Capture failed for %s: %s", item, _summarize_error_line(exc))
                        return None

            ordered = await asyncio.gather(
                *(_capture_one(idx, item, kind) for idx, item, kind in classified)
            )
            results = [item for item in ordered if item is not None]
    finally:
        if browser is not None:
            await browser.close()
        if playwright_cm is not None:
            await playwright_cm.__aexit__(None, None, None)

    return results


__all__ = [
    "capture_references",
    "capture_local_apk_screen",
    "is_broken_web_capture",
    "_capture_pinterest_pin",
]
