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

from refcraft.schemas import ColorPalette, CritiqueIssue, DesignSpec, ExtractedStyles, TargetFormat

logger = logging.getLogger(__name__)

_STYLE_SCRIPT_RE = re.compile(r"<(?:style|script)\b[^>]*>.*?</(?:style|script)>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SLOP_PHRASES = (
    "unlock the future",
    "next-gen ai platform",
    "supercharge your workflow",
    "lorem ipsum",
    "empower your team today",
    "revolutionize your",
)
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


def auto_fix_palette_contrast(spec: DesignSpec) -> DesignSpec:
    """Guarantee WCAG AA (>=4.5:1) ink and accent_ink tokens without shifting palette mood."""
    p = spec.palette
    updates: dict[str, str] = {}

    if contrast_ratio(p.accent_ink, p.accent) < 4.5:
        candidate = _best_ink_for_ground(p.accent, light="#FFFFFF", dark="#111111")
        if contrast_ratio(candidate, p.accent) > contrast_ratio(p.accent_ink, p.accent):
            updates["accent_ink"] = candidate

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


def audit_html_slop(html_text: str, spec: DesignSpec | None = None) -> list[CritiqueIssue]:
    """Run static anti-slop copy, gradient, and design-token checks on HTML outputs."""
    issues: list[CritiqueIssue] = []
    if 'id="refcraft-design-tokens"' not in html_text:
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


async def audit_html_dom(html_path: Path, target_format: TargetFormat) -> list[CritiqueIssue]:
    """Verify horizontal overflow, broken images, and rendered text visibility in Chromium."""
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
                    try:
                        await page.goto(uri, wait_until="domcontentloaded", timeout=10000)
                    except PlaywrightTimeoutError:
                        continue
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
    "audit_html_slop",
    "audit_html_dom",
    "audit_pptx_geometry",
    "run_deterministic_quality_gate",
]
