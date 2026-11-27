"""Zero-token deterministic quality gates: WCAG contrast math, HTML/DOM audit, and PPTX geometry."""

from __future__ import annotations

import colorsys
import logging
import math
from pathlib import Path
import re

from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
import pymupdf

from refcraft.schemas import ColorPalette, CritiqueIssue, DesignSpec, ExtractedStyles, TargetFormat

logger = logging.getLogger(__name__)

_STYLE_SCRIPT_RE = re.compile(r"<(?:style|script)\b[^>]*>.*?</(?:style|script)>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_LEAF_TEXT_RE = re.compile(r"<(?:p|li|span|div|dd)\b[^>]*>([^<>]{12,110})</(?:p|li|span|div|dd)>", re.IGNORECASE)
_BUZZWORD_RE = re.compile(r"(?:\bartisan\b|\belevated\b|\bcurated\b|&\s*ember\b)", re.IGNORECASE)
_CRAFTED_RE = re.compile(r"\bcrafted\b", re.IGNORECASE)
_DB_HEADER_RE = re.compile(r"\b(?:menu|catalog|section)\s+table\s+0?\d+\b", re.IGNORECASE)
_SLOP_PHRASES = (
    "unlock the future",
    "next-gen ai platform",
    "supercharge your workflow",
    "lorem ipsum",
    "empower your team today",
    "revolutionize your",
)

_DOM_BOX_SLOP_JS = """() => {
    const parseRgba = (raw) => {
        if (!raw || raw === "transparent" || raw === "none") return [0, 0, 0, 0];
        const m = raw.match(/rgba?\\(\\s*(\\d+(?:\\.\\d+)?)[,\\s]+(\\d+(?:\\.\\d+)?)[,\\s]+(\\d+(?:\\.\\d+)?)(?:[,/\\s]+([\\d.]+%?))?\\s*\\)/i);
        if (!m) return [0, 0, 0, 1];
        let a = 1;
        if (m[4] !== undefined) {
            a = m[4].endsWith("%") ? parseFloat(m[4]) / 100 : parseFloat(m[4]);
        }
        return [Math.round(parseFloat(m[1])), Math.round(parseFloat(m[2])), Math.round(parseFloat(m[3])), a];
    };
    const isSameRgba = (a, b) => a[0] === b[0] && a[1] === b[1] && a[2] === b[2] && Math.abs(a[3] - b[3]) <= 0.05;
    const hasRectBorder = (st) => {
        const sides = [
            [st.borderTopWidth, st.borderTopStyle, st.borderTopColor],
            [st.borderRightWidth, st.borderRightStyle, st.borderRightColor],
            [st.borderBottomWidth, st.borderBottomStyle, st.borderBottomColor],
            [st.borderLeftWidth, st.borderLeftStyle, st.borderLeftColor],
        ];
        return sides.every(([w, s, c]) => parseFloat(w || "0") >= 0.5 && s !== "none" && s !== "hidden" && parseRgba(c)[3] > 0.05);
    };

    const bodyBg = parseRgba(window.getComputedStyle(document.body || document.documentElement).backgroundColor);
    const pageBg = bodyBg[3] <= 0.05
        ? parseRgba(window.getComputedStyle(document.documentElement).backgroundColor)
        : bodyBg;
    const effectivePageBg = pageBg[3] <= 0.05 ? [255, 255, 255, 1] : pageBg;

    let maxBoxedCards = 0;
    const containers = Array.from(document.querySelectorAll("div, ul, ol, section, main"));
    for (const container of containers) {
        if (container.closest(".rc-scroll-band")) continue;
        const cs = window.getComputedStyle(container);
        if (cs.display !== "grid" && cs.display !== "flex" && cs.display !== "inline-grid" && cs.display !== "inline-flex") {
            continue;
        }
        const children = Array.from(container.children).filter((ch) => {
            const r = ch.getBoundingClientRect();
            return r.width > 40 && r.height > 28;
        });
        if (children.length <= 6) continue;
        let boxed = 0;
        for (const ch of children) {
            const st = window.getComputedStyle(ch);
            const bg = parseRgba(st.backgroundColor);
            if (hasRectBorder(st) && bg[3] > 0.05 && !isSameRgba(bg, effectivePageBg)) {
                boxed += 1;
            }
        }
        if (boxed > maxBoxedCards) maxBoxedCards = boxed;
    }

    let maxBoxedFilterButtons = 0;
    const barCandidates = Array.from(document.querySelectorAll("nav, div, header, section, ul"));
    for (const bar of barCandidates) {
        if (bar.closest(".rc-scroll-band")) continue;
        const buttons = Array.from(bar.querySelectorAll(":scope > button, :scope > div > button, :scope > li > button"));
        if (buttons.length <= 6) continue;
        let borderedBtns = 0;
        for (const btn of buttons) {
            const r = btn.getBoundingClientRect();
            if (r.width <= 12 || r.height <= 12 || r.height > 68 || r.width > 320) continue;
            const st = window.getComputedStyle(btn);
            if (hasRectBorder(st)) borderedBtns += 1;
        }
        if (borderedBtns > maxBoxedFilterButtons) maxBoxedFilterButtons = borderedBtns;
    }

    return { maxBoxedCards, maxBoxedFilterButtons };
}"""
_PURPLE_CYAN_GRADIENT_RE = re.compile(
    r"(?:from-(?:purple|indigo|violet)-[456]00[^\"']*to-(?:cyan|sky|teal)-[456]00"
    r"|linear-gradient\([^)]*(?:#(?:7c3aed|8b5cf6|a855f7|6366f1)[^)]*#(?:06b6d4|22d3ee|0ea5e9)|"
    r"#(?:06b6d4|22d3ee|0ea5e9)[^)]*#(?:7c3aed|8b5cf6|a855f7|6366f1)))",
    re.IGNORECASE,
)


def parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    """Parse ``#RGB`` or ``#RRGGBB`` hex string into 0..255 RGB components."""
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        raise ValueError(f"Expected #RGB or #RRGGBB hex color, got {hex_color!r}")
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance in ``[0.0, 1.0]``."""
    channels = []
    for channel in rgb:
        srgb = channel / 255.0
        channels.append(srgb / 12.92 if srgb <= 0.04045 else ((srgb + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def contrast_ratio(hex_a: str, hex_b: str) -> float:
    """Compute WCAG 2.1 contrast ratio between two hex colors (``1.0`` to ``21.0``)."""
    lum_a = relative_luminance(parse_hex_rgb(hex_a))
    lum_b = relative_luminance(parse_hex_rgb(hex_b))
    hi, lo = (lum_a, lum_b) if lum_a >= lum_b else (lum_b, lum_a)
    return (hi + 0.05) / (lo + 0.05)


def _best_ink_for_ground(ground_hex: str, light: str = "#FFFFFF", dark: str = "#111111") -> str:
    return light if contrast_ratio(light, ground_hex) >= contrast_ratio(dark, ground_hex) else dark


def _is_non_neutral_rgb(rgb: tuple[int, int, int]) -> bool:
    """Return True when an RGB color carries perceptible chromatic brand hue."""
    r, g, b = rgb
    if max(r, g, b) - min(r, g, b) < 18:
        return False
    _, lightness, saturation = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    return saturation >= 0.12 and 0.08 <= lightness <= 0.94


def _rgb_distance(rgb_a: tuple[int, int, int], rgb_b: tuple[int, int, int]) -> float:
    """Compute Euclidean distance between two sRGB triples."""
    return math.sqrt(
        (rgb_a[0] - rgb_b[0]) ** 2
        + (rgb_a[1] - rgb_b[1]) ** 2
        + (rgb_a[2] - rgb_b[2]) ** 2
    )


def _shift_hue_hsl(hex_color: str, degrees: float = 30.0) -> str:
    """Shift a hex color's hue by ``degrees`` in HSL space while keeping lightness and saturation."""
    r, g, b = parse_hex_rgb(hex_color)
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    shifted_h = (h + degrees / 360.0) % 1.0
    nr, ng, nb = colorsys.hls_to_rgb(shifted_h, l, s)
    return (
        f"#{max(0, min(255, round(nr * 255))):02X}"
        f"{max(0, min(255, round(ng * 255))):02X}"
        f"{max(0, min(255, round(nb * 255))):02X}"
    )


def enforce_palette_originality(spec: DesignSpec, refs: list[ExtractedStyles]) -> DesignSpec:
    """Shift accent hue +30 deg in HSL if it sits within RGB distance < 28 of any non-neutral reference color."""
    if not refs:
        return spec

    try:
        accent_rgb = parse_hex_rgb(spec.palette.accent)
    except ValueError:
        return spec

    too_close = False
    for ref in refs:
        for raw_hex in ref.colors_hex:
            try:
                ref_rgb = parse_hex_rgb(raw_hex)
            except ValueError:
                continue
            if not _is_non_neutral_rgb(ref_rgb):
                continue
            if _rgb_distance(accent_rgb, ref_rgb) < 28.0:
                too_close = True
                break
        if too_close:
            break

    if not too_close:
        return spec

    shifted_accent = _shift_hue_hsl(spec.palette.accent, degrees=30.0)
    updated = spec.model_copy(update={"palette": spec.palette.model_copy(update={"accent": shifted_accent})})
    return auto_fix_palette_contrast(updated)


def _adjust_lightness_hsl(hex_color: str, lightness: float) -> str:
    """Return hex_color with HSL lightness set to ``lightness`` (clamped 0..1)."""
    r, g, b = parse_hex_rgb(hex_color)
    h, _, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    clamped_l = max(0.0, min(1.0, lightness))
    nr, ng, nb = colorsys.hls_to_rgb(h, clamped_l, s)
    return (
        f"#{max(0, min(255, round(nr * 255))):02X}"
        f"{max(0, min(255, round(ng * 255))):02X}"
        f"{max(0, min(255, round(nb * 255))):02X}"
    )


def _resolve_accessible_accent_pair(accent: str, accent_ink: str) -> tuple[str, str]:
    """Ensure accent_ink vs accent reaches >=4.5:1 using #FFFFFF/#111111/#000000, then small HSL steps."""
    if contrast_ratio(accent_ink, accent) >= 4.5:
        return accent, accent_ink

    candidate = _best_ink_for_ground(accent, light="#FFFFFF", dark="#111111")
    if contrast_ratio(candidate, accent) >= 4.5:
        return accent, candidate

    if contrast_ratio("#000000", accent) >= 4.5:
        return accent, "#000000"

    r, g, b = parse_hex_rgb(accent)
    _, base_l, _ = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    dark_ink = "#111111" if contrast_ratio("#111111", "#FFFFFF") >= 4.5 else "#000000"

    # Search outward in 0.015 HSL lightness steps for the smallest shift reaching >=4.5:1.
    for step in range(1, 68):
        delta = step * 0.015
        darker_l = base_l - delta
        lighter_l = base_l + delta
        options: list[tuple[str, str]] = []
        if darker_l >= 0.02:
            darker_accent = _adjust_lightness_hsl(accent, darker_l)
            if contrast_ratio("#FFFFFF", darker_accent) >= 4.5:
                options.append((darker_accent, "#FFFFFF"))
        if lighter_l <= 0.98:
            lighter_accent = _adjust_lightness_hsl(accent, lighter_l)
            if contrast_ratio(dark_ink, lighter_accent) >= 4.5:
                options.append((lighter_accent, dark_ink))
            elif contrast_ratio("#000000", lighter_accent) >= 4.5:
                options.append((lighter_accent, "#000000"))
        if options:
            # Prefer direction matching original candidate ink polarity when both hit at identical distance.
            if len(options) > 1 and contrast_ratio("#FFFFFF", accent) >= contrast_ratio("#000000", accent):
                return options[0]
            return options[0]

    fallback_ink = "#FFFFFF" if contrast_ratio("#FFFFFF", accent) >= contrast_ratio("#000000", accent) else "#000000"
    return accent, fallback_ink


def auto_fix_palette_contrast(spec: DesignSpec) -> DesignSpec:
    """Guarantee WCAG AA (>=4.5:1) ink and accent_ink tokens without shifting palette mood."""
    p = spec.palette
    updates: dict[str, str] = {}

    if contrast_ratio(p.accent_ink, p.accent) < 4.5:
        fixed_accent, fixed_ink = _resolve_accessible_accent_pair(p.accent, p.accent_ink)
        if fixed_accent != p.accent:
            updates["accent"] = fixed_accent
        if fixed_ink != p.accent_ink:
            updates["accent_ink"] = fixed_ink

    if contrast_ratio(p.ink, p.bg) < 4.5 or contrast_ratio(p.ink, p.surface) < 4.5:
        dark_score = min(contrast_ratio("#141413", p.bg), contrast_ratio("#141413", p.surface))
        light_score = min(contrast_ratio("#F8F7F4", p.bg), contrast_ratio("#F8F7F4", p.surface))
        best = "#141413" if dark_score >= light_score else "#F8F7F4"
        current_min = min(contrast_ratio(p.ink, p.bg), contrast_ratio(p.ink, p.surface))
        if max(dark_score, light_score) > current_min:
            updates["ink"] = best

    effective_ink = updates.get("ink", p.ink)
    if contrast_ratio(p.muted, p.bg) < 3.0:
        for muted_cand in ("#575654", "#A1A1AA") if effective_ink == "#141413" else ("#B4B2AA", "#575654"):
            if contrast_ratio(muted_cand, p.bg) >= 4.5:
                updates["muted"] = muted_cand
                break

    if not updates:
        return spec
    return spec.model_copy(update={"palette": p.model_copy(update=updates)})


def audit_palette_contrast(palette: ColorPalette) -> list[CritiqueIssue]:
    """Audit key WCAG contrast ratios across DesignSpec palette pairs."""
    issues: list[CritiqueIssue] = []
    checks = [
        ("ink vs bg", palette.ink, palette.bg, 4.5, "high"),
        ("ink vs surface", palette.ink, palette.surface, 4.5, "high"),
        ("accent_ink vs accent", palette.accent_ink, palette.accent, 4.5, "high"),
        ("muted vs bg", palette.muted, palette.bg, 3.0, "medium"),
    ]
    for label, fg, bg, minimum, severity in checks:
        ratio = contrast_ratio(fg, bg)
        if ratio < minimum:
            issues.append(
                CritiqueIssue(
                    severity=severity,  # type: ignore[arg-type]
                    area=f"Palette contrast ({label})",
                    problem=f"WCAG contrast ratio between {fg} and {bg} is {ratio:.2f}:1 (minimum {minimum:.1f}:1).",
                    exact_fix=f"Adjust {label} tokens so contrast reaches >= {minimum:.1f}:1.",
                )
            )
    return issues


def audit_html_slop(
    html_text: str,
    spec: DesignSpec | None = None,
    *,
    require_tokens_block: bool = True,
) -> list[CritiqueIssue]:
    """Run static anti-slop copy, gradient, and design-token checks on HTML outputs."""
    issues: list[CritiqueIssue] = []
    if require_tokens_block and 'id="refcraft-design-tokens"' not in html_text:
        issues.append(
            CritiqueIssue(
                severity="high",
                area="Design tokens",
                problem="Missing embedded refcraft-design-tokens stylesheet block.",
                exact_fix="Include the DesignSpec CSS token block cleanly inside <head>.",
            )
        )

    stripped = _HTML_TAG_RE.sub(" ", _STYLE_SCRIPT_RE.sub(" ", html_text))
    visible_text = " ".join(stripped.split())
    lowered = visible_text.lower()

    if len(visible_text) < 10:
        issues.append(
            CritiqueIssue(
                severity="high",
                area="Document body",
                problem="Generated HTML contains almost no visible text content.",
                exact_fix="Populate substantive domain copy across the required sections.",
            )
        )

    for phrase in _SLOP_PHRASES:
        if phrase in lowered:
            issues.append(
                CritiqueIssue(
                    severity="high" if phrase == "lorem ipsum" else "medium",
                    area="Copy craft",
                    problem=f"Generic placeholder or AI slop phrase detected: {phrase!r}.",
                    exact_fix=f"Replace {phrase!r} with concrete product metrics and domain copy.",
                )
            )

    buzzword_hits = _BUZZWORD_RE.findall(visible_text)
    crafted_hits = _CRAFTED_RE.findall(visible_text)
    db_header_hits = _DB_HEADER_RE.findall(visible_text)
    if len(buzzword_hits) >= 2 or (len(buzzword_hits) + len(crafted_hits)) >= 4 or db_header_hits:
        sample_terms = sorted({m.strip() for m in [*buzzword_hits, *db_header_hits][:4]})
        issues.append(
            CritiqueIssue(
                severity="medium",
                area="Copy craft",
                problem=(
                    f"Repetitive robotic AI cliché copy detected ({', '.join(sample_terms) or 'buzzword repetition'})."
                ),
                exact_fix=(
                    "Rewrite repetitive 'Artisan'/'Elevated'/'Curated'/'& Ember' or table-code phrasing into warm, "
                    "specific human editorial copy with varied sentence rhythm."
                ),
            )
        )

    three_part_list_count = 0
    for match in _LEAF_TEXT_RE.finditer(_STYLE_SCRIPT_RE.sub(" ", html_text)):
        fragment = " ".join(match.group(1).split())
        parts = [p.strip() for p in fragment.rstrip(".").split(",") if p.strip()]
        if len(parts) == 3 and all(1 <= len(p.split()) <= 5 for p in parts):
            three_part_list_count += 1
    if three_part_list_count > 4:
        issues.append(
            CritiqueIssue(
                severity="medium",
                area="Copy craft",
                problem=(
                    f"Detected {three_part_list_count} formulaic 3-part comma-list micro-descriptions across items."
                ),
                exact_fix=(
                    "Vary sentence structure across item descriptions with natural phrases rather than repeating "
                    "3-noun comma lists on every row."
                ),
            )
        )

    anti_slop_joined = " ".join(spec.anti_slop_rules).lower() if spec else ""
    if ("gradient" in anti_slop_joined or spec is None) and _PURPLE_CYAN_GRADIENT_RE.search(html_text):
        issues.append(
            CritiqueIssue(
                severity="high",
                area="Color discipline",
                problem="Detected banned purple/indigo-to-cyan gradient utility or CSS rule.",
                exact_fix="Replace multi-stop neon gradients with flat var(--surface) cards and hairline var(--border).",
            )
        )

    return issues


def _box_slop_issues_from_metrics(metrics: dict[str, int]) -> list[CritiqueIssue]:
    """Translate DOM box/filter metrics into structured layout_authenticity CritiqueIssues."""
    found: list[CritiqueIssue] = []
    boxed_cards = int(metrics.get("maxBoxedCards", 0))
    boxed_btns = int(metrics.get("maxBoxedFilterButtons", 0))
    if boxed_cards > 6:
        found.append(
            CritiqueIssue(
                severity="high" if boxed_cards >= 9 else "medium",
                area="layout_authenticity",
                problem=(
                    f"Detected {boxed_cards} repetitive sibling grid items with both solid outer borders and "
                    "non-canvas background fills (boxy CRUD card grid)."
                ),
                exact_fix=(
                    "Remove enclosed card borders/boxes on repeating items and switch to borderless editorial "
                    "typography rows separated only by 1px horizontal hairline dividers."
                ),
            )
        )
    if boxed_btns > 6:
        found.append(
            CritiqueIssue(
                severity="high" if boxed_cards > 6 else "medium",
                area="layout_authenticity",
                problem=(
                    f"Detected {boxed_btns} adjacent rectangular bordered buttons in a filter/tab bar (boxy toolbar)."
                ),
                exact_fix=(
                    "Replace outlined rectangular filter buttons with a single borderless horizontal typographic tab "
                    "strip using an active underline indicator and understated inline secondary toggles."
                ),
            )
        )
    return found


async def audit_web_dom_slop(html_path: Path) -> list[CritiqueIssue]:
    """Run Playwright DOM Box-Slop audit checking for repetitive boxed CRUD cards and bordered filter bars."""
    if not html_path.is_file():
        return []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1)
            try:
                page = await context.new_page()
                try:
                    await page.goto(html_path.resolve().as_uri(), wait_until="domcontentloaded", timeout=10000)
                except PlaywrightTimeoutError:
                    return []
                metrics = await page.evaluate(_DOM_BOX_SLOP_JS)
                return _box_slop_issues_from_metrics(metrics)
            finally:
                await context.close()
        finally:
            await browser.close()


_WEB_TYPOGRAPHY_JS = """() => {
    const h1 = document.querySelector("h1");
    const h1FontSize = h1 ? parseFloat(window.getComputedStyle(h1).fontSize || "0") : null;
    const fontLinks = Array.from(document.querySelectorAll('link[href*="fonts.googleapis.com"]'))
        .map((el) => el.getAttribute("href") || "")
        .filter(Boolean);
    const faces = document.fonts ? Array.from(document.fonts) : [];
    const loadedFaces = faces.filter((f) => f.status === "loaded");
    const declaredWeights = Array.from(new Set(faces.map((f) => String(f.weight || "").trim()).filter(Boolean)));
    const loadedWeights = Array.from(new Set(loadedFaces.map((f) => String(f.weight || "").trim()).filter(Boolean)));
    return {
        h1FontSize,
        fontLinks,
        declaredFontCount: faces.length,
        loadedFontCount: loadedFaces.length,
        declaredWeights,
        loadedWeights,
    };
}"""


def audit_web_typography_metrics(metrics: dict[str, object]) -> list[CritiqueIssue]:
    """Verify desktop <h1> computed scale (>=32px) and real multi-weight Google Font loading."""
    found: list[CritiqueIssue] = []
    h1_size = metrics.get("h1FontSize")
    if isinstance(h1_size, (int, float)) and not isinstance(h1_size, bool) and h1_size < 32.0:
        found.append(
            CritiqueIssue(
                severity="high",
                area="Typography hierarchy",
                problem=(
                    f"Primary <h1> computed fontSize is {float(h1_size):.1f}px (minimum 32px); "
                    "display scale collapsed (check h1 CSS rule or use text-[length:var(--h1-size)])."
                ),
                exact_fix=(
                    "Use explicit CSS `h1 { font-size: var(--h1-size); }` and Tailwind `text-[length:var(--h1-size)]` "
                    "(never `text-[var(--h1-size)]`)."
                ),
            )
        )

    font_links = metrics.get("fontLinks")
    if isinstance(font_links, list) and font_links:
        loaded_count = metrics.get("loadedFontCount")
        declared_weights = metrics.get("declaredWeights")
        if isinstance(loaded_count, int) and loaded_count == 0:
            found.append(
                CritiqueIssue(
                    severity="medium",
                    area="Typography loading",
                    problem="Google Fonts stylesheet linked but zero webfont faces reached 'loaded' status.",
                    exact_fix="Verify Google Font family names, add ':wght@400;500;600;700', and keep clean fallbacks.",
                )
            )
        elif any(":wght@" not in str(href) for href in font_links):
            has_multi_weight = isinstance(declared_weights, list) and any(
                str(w) in {"500", "600", "700"} for w in declared_weights
            )
            if not has_multi_weight:
                found.append(
                    CritiqueIssue(
                        severity="medium",
                        area="Typography weights",
                        problem="Google Fonts links did not request or load real multi-weight faces (500/600/700).",
                        exact_fix="Request ':wght@400;500;600;700' in Google Fonts CSS2 stylesheet URLs.",
                    )
                )
    return found


async def audit_html_dom(html_path: Path, target_format: TargetFormat) -> list[CritiqueIssue]:
    """Verify horizontal overflow, broken images, visible text, typography scale/weights, and DOM Box-Slop in Chromium."""
    if not html_path.is_file():
        return []

    viewports = [{"width": 390, "height": 844}]
    if target_format == "web":
        viewports.insert(0, {"width": 1440, "height": 900})
    elif target_format == "pdf":
        viewports = [{"width": 794, "height": 1123}]

    issues: list[CritiqueIssue] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            for vp in viewports:
                context = await browser.new_context(viewport=vp, device_scale_factor=1)
                try:
                    page = await context.new_page()
                    uri = html_path.resolve().as_uri()
                    wait_until = "networkidle" if (target_format == "web" and vp["width"] == 1440) else "domcontentloaded"
                    try:
                        await page.goto(uri, wait_until=wait_until, timeout=10000)
                    except PlaywrightTimeoutError:
                        if page.url == "about:blank":
                            try:
                                await page.goto(uri, wait_until="domcontentloaded", timeout=8000)
                            except PlaywrightTimeoutError:
                                continue
                    if target_format == "web" and vp["width"] == 1440:
                        await page.evaluate(
                            "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                            "new Promise(r => setTimeout(r, 2000))])"
                        )
                    metrics = await page.evaluate(
                        """() => {
                            const doc = document.documentElement;
                            const bodyText = (document.body?.innerText || "").trim();
                            const brokenImgs = Array.from(document.querySelectorAll("img"))
                                .filter((img) => img.complete && img.naturalWidth === 0).length;
                            return {
                                scrollWidth: doc.scrollWidth,
                                clientWidth: doc.clientWidth,
                                textLen: bodyText.length,
                                brokenImgs,
                            };
                        }"""
                    )
                    if metrics["scrollWidth"] > metrics["clientWidth"] + 4:
                        issues.append(
                            CritiqueIssue(
                                severity="high",
                                area=f"Viewport {vp['width']}px layout",
                                problem=(
                                    f"Horizontal overflow at {vp['width']}px viewport "
                                    f"(scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']})."
                                ),
                                exact_fix=(
                                    f"Ensure all grids, code blocks, and tables wrap or fit within "
                                    f"{vp['width']}px without exceeding 100% width."
                                ),
                            )
                        )
                    if metrics["brokenImgs"] > 0:
                        issues.append(
                            CritiqueIssue(
                                severity="high",
                                area="Broken media",
                                problem=f"{metrics['brokenImgs']} broken <img> element(s) failed to load.",
                                exact_fix="Remove external broken image URLs and use inline SVG or geometric UI previews.",
                            )
                        )
                    if metrics["textLen"] < 10:
                        issues.append(
                            CritiqueIssue(
                                severity="high",
                                area="Empty render",
                                problem=f"Rendered page text is unexpectedly empty ({metrics['textLen']} chars).",
                                exact_fix="Render complete HTML content inside visible body containers.",
                            )
                        )
                    if target_format == "web" and vp["width"] == 1440:
                        typo_metrics = await page.evaluate(_WEB_TYPOGRAPHY_JS)
                        issues.extend(audit_web_typography_metrics(typo_metrics))
                        box_metrics = await page.evaluate(_DOM_BOX_SLOP_JS)
                        issues.extend(_box_slop_issues_from_metrics(box_metrics))
                finally:
                    await context.close()
        finally:
            await browser.close()
    return issues


def _rects_intersect(a: tuple[int, int, int, int], b: tuple[int, int, int, int], tol: int = 36000) -> bool:
    """Return True when two EMU rectangles overlap beyond hairline touching tolerance."""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix = min(ax2, bx2) - max(ax1, bx1)
    iy = min(ay2, by2) - max(ay1, by1)
    return ix > tol and iy > tol


def audit_pptx_geometry(pptx_path: Path) -> list[CritiqueIssue]:
    """Inspect real deck.pptx XML bounds, empty foreground textboxes, and text/table collisions."""
    if not pptx_path.is_file():
        return []

    prs = Presentation(str(pptx_path))
    slide_w = int(prs.slide_width or 0)
    slide_h = int(prs.slide_height or 0)
    edge_tol = 64000  # ~0.07 in
    issues: list[CritiqueIssue] = []

    for s_idx, slide in enumerate(prs.slides, start=1):
        foreground_boxes: list[tuple[tuple[int, int, int, int], str]] = []
        for shape in slide.shapes:
            left = int(shape.left or 0)
            top = int(shape.top or 0)
            width = int(shape.width or 0)
            height = int(shape.height or 0)
            right = left + width
            bottom = top + height

            if slide_w and slide_h and (
                left < -edge_tol
                or top < -edge_tol
                or right > slide_w + edge_tol
                or bottom > slide_h + edge_tol
            ):
                issues.append(
                    CritiqueIssue(
                        severity="high",
                        area=f"Slide {s_idx} bounds",
                        problem=f"Shape extends outside 16:9 slide bounds on Slide {s_idx}.",
                        exact_fix="Keep all textboxes, cards, and tables inside slide margins.",
                    )
                )

            if shape.shape_type == MSO_SHAPE_TYPE.TEXT_BOX and shape.has_text_frame:
                txt = shape.text_frame.text.strip()
                if not txt:
                    issues.append(
                        CritiqueIssue(
                            severity="high",
                            area=f"Slide {s_idx} empty container",
                            problem=f"Slide {s_idx} contains an empty textbox with zero content.",
                            exact_fix=f"Populate concise bullets or supporting copy on Slide {s_idx} so no panel renders blank.",
                        )
                    )
                else:
                    foreground_boxes.append(((left, top, right, bottom), txt[:32]))
            elif shape.has_table:
                foreground_boxes.append(((left, top, right, bottom), "table"))

        for i in range(len(foreground_boxes)):
            box_a, name_a = foreground_boxes[i]
            for j in range(i + 1, len(foreground_boxes)):
                box_b, name_b = foreground_boxes[j]
                if _rects_intersect(box_a, box_b):
                    issues.append(
                        CritiqueIssue(
                            severity="high",
                            area=f"Slide {s_idx} overlap",
                            problem=f"Text/table shapes overlap on Slide {s_idx} ({name_a!r} vs {name_b!r}).",
                            exact_fix=f"Shorten text or adjust bounding heights on Slide {s_idx} to prevent collisions.",
                        )
                    )
                    break

    return issues


def audit_pdf_pages(pdf_path: Path) -> list[CritiqueIssue]:
    """Flag blank or header/footer-only PDF pages caused by oversized break-inside: avoid blocks."""
    if not pdf_path.is_file():
        return []

    issues: list[CritiqueIssue] = []
    with pymupdf.open(str(pdf_path)) as doc:
        if len(doc) == 0:
            issues.append(
                CritiqueIssue(
                    severity="high",
                    area="PDF pagination",
                    problem="Generated PDF has 0 pages.",
                    exact_fix="Ensure document.html renders non-empty printable content.",
                )
            )
            return issues

        for page_idx, page in enumerate(doc, start=1):
            page_h = float(page.rect.height or 842.0)
            blocks = page.get_text("blocks")
            total_chars = 0
            body_chars = 0
            for block in blocks:
                if len(block) < 7 or block[6] != 0:
                    continue
                compact = "".join(str(block[4]).split())
                if not compact:
                    continue
                total_chars += len(compact)
                mid_y = (float(block[1]) + float(block[3])) * 0.5
                if 0.10 * page_h < mid_y < 0.90 * page_h:
                    body_chars += len(compact)

            has_images = len(page.get_images()) > 0
            if total_chars < 30 or (body_chars <= 25 and not has_images):
                issues.append(
                    CritiqueIssue(
                        severity="high",
                        area=f"PDF page {page_idx} layout",
                        problem=(
                            f"PDF page {page_idx} contains near-zero body text "
                            f"({body_chars} body chars, {total_chars} total chars; blank or header/footer only)."
                        ),
                        exact_fix=(
                            "Remove break-inside: avoid from tall sections, tables, and wrapper divs so "
                            "content flows across pages without blank gaps."
                        ),
                    )
                )

    return issues


async def run_deterministic_quality_gate(
    artifact_path: Path,
    target_format: TargetFormat,
    spec: DesignSpec,
) -> list[CritiqueIssue]:
    """Execute all zero-token deterministic checks appropriate for ``target_format``."""
    issues = audit_palette_contrast(spec.palette)

    if target_format in ("web", "apk"):
        if artifact_path.is_file():
            issues.extend(audit_html_slop(artifact_path.read_text(encoding="utf-8", errors="ignore"), spec))
            issues.extend(await audit_html_dom(artifact_path, target_format))
    elif target_format == "pdf":
        issues.extend(audit_pdf_pages(artifact_path))
        doc_html = artifact_path.parent / "document.html"
        if doc_html.is_file():
            issues.extend(audit_html_slop(doc_html.read_text(encoding="utf-8", errors="ignore"), spec))
            issues.extend(await audit_html_dom(doc_html, "pdf"))
    elif target_format == "ppt":
        issues.extend(audit_pptx_geometry(artifact_path))
        slides_html = artifact_path.parent / "slides_preview.html"
        if slides_html.is_file():
            issues.extend(audit_html_slop(slides_html.read_text(encoding="utf-8", errors="ignore"), spec))

    return issues


__all__ = [
    "parse_hex_rgb",
    "relative_luminance",
    "contrast_ratio",
    "auto_fix_palette_contrast",
    "enforce_palette_originality",
    "audit_palette_contrast",
    "audit_web_typography_metrics",
    "audit_html_slop",
    "audit_html_dom",
    "audit_web_dom_slop",
    "audit_pdf_pages",
    "audit_pptx_geometry",
    "run_deterministic_quality_gate",
]
