"""Stage 3 multimodal DesignSpec synthesis grounded in captured real-world references."""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

from google import genai
from google.genai import types
from PIL import Image

from refcraft.builders.base import (
    GEMINI_TIMEOUT_MS,
    GEMINI_TIMEOUT_SECONDS,
    _summarize_error_line,
    generate_content_with_retry,
    is_hospitality_niche,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.cache import get_cache_dir, get_pinned_dir
from refcraft.config import PROJECT_ROOT, Settings, settings
from refcraft.quality_gate import auto_fix_palette_contrast, enforce_palette_originality
from refcraft.schemas import DesignSpec, ExtractedStyles, TargetFormat

logger = logging.getLogger(__name__)

_MAX_IMAGES_PER_REF = 2
_MAX_TOTAL_IMAGES = 6
_BARE_HEX_RE = re.compile(r"^[0-9A-Fa-f]{3}(?:[0-9A-Fa-f]{3})?$")


def _normalize_design_spec_payload(raw_text: str) -> DesignSpec:
    """Parse DesignSpec JSON (stripping fences and adding missing '#' on hex palette values)."""
    cleaned = strip_code_fences(raw_text)
    payload = json.loads(cleaned)
    if isinstance(payload, dict) and isinstance(payload.get("palette"), dict):
        palette = dict(payload["palette"])
        for key, val in palette.items():
            if isinstance(val, str):
                candidate = val.strip()
                if _BARE_HEX_RE.match(candidate):
                    palette[key] = f"#{candidate.upper()}"
        payload["palette"] = palette
    return DesignSpec.model_validate(payload)

_FORMAT_TOKEN_GUIDANCE: dict[TargetFormat, str] = {
    "web": (
        "Target format is WEB: use responsive CSS typography units (e.g. 'clamp(2.5rem, 5vw, 4.5rem)' for h1_size, "
        "'2rem' for h2_size, '1rem' for body_size, line_height ~ '1.5', letter_spacing_display ~ '-0.03em'), "
        "grid_columns=12, px/rem radii, and a rhythmic multi-section landing cadence (asymmetric hero, editorial "
        "proof strip, split showcase, structured footer). Pair an expressive display face with a crisp readable "
        "body font and tabular mono font rather than generic default stacks."
    ),
    "pdf": (
        "Target format is PDF: use print-calibrated point units (e.g. '28pt' for h1_size, '18pt' for h2_size, "
        "'10.5pt' for body_size, line_height ~ '1.45', letter_spacing_display ~ '-0.02em'), grid_columns between "
        "2 and 12 suited to editorial multi-column layout, restrained 0px-4px radii, hairline rules instead of "
        "drop shadows, and a structured publication cadence (cover-header, executive-summary, data-table, "
        "analytical-spread, colophon-footer)."
    ),
    "ppt": (
        "Target format is PPT (16:9 widescreen deck): use presentation-legible point units (e.g. '42pt' for h1_size, "
        "'26pt' for h2_size, '15pt' for body_size, line_height ~ '1.3', letter_spacing_display ~ '-0.02em'), "
        "grid_columns=12, restrained card radii (0px-8px), flat tonal surface hierarchy without muddy drop shadows, "
        "and a varied slide cadence (cover-title, thesis-statement, metric-spotlight, split-comparison, "
        "architecture-diagram, closing-cta)."
    ),
    "apk": (
        "Target format is APK (Android mobile UI theme): use mobile density-independent units (e.g. '28sp' for "
        "h1_size, '20sp' for h2_size, '15sp' for body_size, line_height ~ '1.4', letter_spacing_display ~ '-0.02em', "
        "dp card radii like '12dp' or '16dp'), grid_columns=4, crisp surface elevation via tonal contrast + 1dp "
        "hairline borders, 48dp touch targets, and a mobile screen cadence (top-app-bar, primary-status-card, "
        "segmented-filter, action-list, bottom-navigation)."
    ),
}


def _prepare_image_part(path: Path, max_width: int = 1400) -> types.Part:
    """Load an image, composite alpha to RGB if needed, downscale proportionally, and return a JPEG Part."""
    if max_width < 1:
        raise ValueError(f"max_width must be >= 1, got {max_width}")

    with Image.open(path) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            rgb = background
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img.copy()

        try:
            if rgb.width > max_width:
                target_height = max(1, round(rgb.height * (max_width / rgb.width)))
                rgb = rgb.resize((max_width, target_height), Image.Resampling.LANCZOS)

            buffer = io.BytesIO()
            rgb.save(buffer, format="JPEG", quality=85, optimize=True)
        finally:
            rgb.close()

    return types.Part.from_bytes(data=buffer.getvalue(), mime_type="image/jpeg")


def _build_cross_pollination_rule(ref_count: int) -> str:
    """Return strict 3-way trait decomposition guidance tailored to reference count."""
    if ref_count >= 3:
        return (
            "1. Cross-pollinate, never clone (Strict 3-Way Trait Decomposition): take AT MOST ONE abstract "
            "structural dimension from any single reference — Ref 1: `spacing_grid` (spacing/grid proportions "
            "only), Ref 2: `type_scale` (typographic scale ratio only, using a DIFFERENT display/body/mono font "
            "pairing), Ref 3: `tonal_temperature` (surface temperature/contrast polarity only, with hue-shifted "
            "accents). Explicitly NEVER copy any reference's hero geometry, nav bar structure, exact brand hexes, "
            "exact font pairing, or copy."
        )
    if ref_count == 2:
        return (
            "1. Cross-pollinate, never clone (Strict Trait Decomposition): take AT MOST ONE abstract structural "
            "dimension per reference — Ref 1: `spacing_grid` or `layout_rhythm` only; Ref 2: `type_scale` or "
            "`tonal_temperature` only — while choosing a DIFFERENT font pairing, hue-shifted accent colors, and "
            "original hero/nav geometry. Never copy brand hexes, font pairings, or copy."
        )
    if ref_count == 1:
        return (
            "1. Cross-pollinate, never clone (Strict Trait Decomposition): take AT MOST ONE abstract structural "
            "dimension from Ref 1 (`spacing_grid` or `layout_rhythm`), and deliberately invent a fresh font "
            "pairing, hue-shifted palette, and original hero/nav structure. Never copy brand hexes, font pairings, "
            "hero geometry, or copy."
        )
    return (
        "1. First-principles editorial synthesis: no reference screenshots were captured, so derive a cohesive, "
        "human-crafted layout rhythm, disciplined typography pairing, and restrained palette directly for the niche."
    )


def _format_ref_block(index: int, ref: ExtractedStyles) -> str:
    """Serialize one ExtractedStyles instance into a structured prompt context block."""
    fonts = ", ".join(ref.fonts) if ref.fonts else "none detected"
    colors = ", ".join(ref.colors_hex) if ref.colors_hex else "none detected"
    radii = ", ".join(ref.border_radii) if ref.border_radii else "none detected"
    spacing = "; ".join(ref.spacing_notes) if ref.spacing_notes else "none recorded"
    layout = redact_sensitive_text(ref.layout_summary.strip()) or "not summarized"
    safe_title = redact_sensitive_text(ref.title) if ref.title else "Untitled"

    return (
        f"Reference {index}:\n"
        f"  - URL: {ref.url}\n"
        f"  - Title: {safe_title}\n"
        f"  - Fonts: {fonts}\n"
        f"  - Colors (hex): {colors}\n"
        f"  - Border radii: {radii}\n"
        f"  - Spacing notes: {spacing}\n"
        f"  - Layout summary: {layout}"
    )


_CORE_ANTI_SLOP_BANS: tuple[str, ...] = (
    "No boxy filter or tab bars: ban stacked rows of bordered rectangular buttons; use borderless editorial tab strips with an active underline and a minimal bottom-border-only search trigger.",
    "No box-in-a-box CRUD card grids: ban wrapping every catalog, metric, or listing item in identical bordered white rectangles; use open borderless 2-column hairline-divided rows and unframed asymmetric visuals.",
    "No robotic AI copywriting: ban formulaic 3-noun comma lists, buzzwords ('Next-gen', 'Seamless', 'Curated', 'Elevated'), and database-style labels ('Section Table 07'); write warm, varied human copy.",
)

_HOSPITALITY_ANTI_SLOP_BAN = (
    "Hospitality copy & layout discipline: never use clichéd dining phrases ('& Ember', 'Artisan X, Y glaze, spiced Z.'), "
    "table codes ('Menu Table 07'), stacked bordered dietary filter pills, or boxed 'Featured Tasting Highlight' delivery card grids."
)


def _ensure_anti_slop_baseline(spec: DesignSpec, user_prompt: str = "") -> DesignSpec:
    """Guarantee every synthesized DesignSpec includes anti-boxy and domain-appropriate human-copy guardrails."""
    existing = list(spec.anti_slop_rules)
    joined = " ".join(existing).lower()
    checks: list[tuple[str, str]] = [
        ("boxy filter", _CORE_ANTI_SLOP_BANS[0]),
        ("crud card", _CORE_ANTI_SLOP_BANS[1]),
        ("robotic ai copy", _CORE_ANTI_SLOP_BANS[2]),
    ]
    if is_hospitality_niche(spec.niche, user_prompt):
        checks.append(("hospitality copy", _HOSPITALITY_ANTI_SLOP_BAN))
    additions = [rule for marker, rule in checks if marker not in joined]
    if not additions:
        return spec
    return spec.model_copy(update={"anti_slop_rules": [*existing, *additions]})


def _build_synthesis_prompt(
    niche: str,
    target_format: TargetFormat,
    user_prompt: str,
    refs: list[ExtractedStyles],
) -> str:
    """Build the multimodal DesignSpec synthesis prompt embedding reference tokens and anti-slop rules."""
    ref_blocks = "\n\n".join(_format_ref_block(idx, ref) for idx, ref in enumerate(refs, start=1))
    if not ref_blocks:
        ref_blocks = "No external reference captures provided."

    cross_pollination = _build_cross_pollination_rule(len(refs))
    format_guidance = _FORMAT_TOKEN_GUIDANCE[target_format]
    safe_niche = redact_sensitive_text(niche.strip())
    safe_brief = redact_sensitive_text(user_prompt.strip())

    is_hospitality = is_hospitality_niche(safe_niche, safe_brief)
    copy_rule = (
        "   - Robotic AI Copywriting: formulaic 3-ingredient comma lists ('Artisan X, Y glaze, spiced Z.'), cliché buzzwords "
        "('Artisan', 'Curated', 'Crafted', 'Elevated', '& Ember'), and database-like headers ('Menu Table 07'). Require warm, "
        "natural, human-sounding editorial copy with varied sentence rhythm.\n"
        if is_hospitality
        else "   - Robotic AI Copywriting: formulaic 3-noun comma lists ('Fast sync, clean UI, smart AI.'), cliché buzzwords "
        "('Next-gen', 'Seamless', 'Curated', 'Elevated', 'Supercharge'), and database-like headers ('Section Table 07'). "
        "Require specific, concrete domain-authentic editorial copy with varied sentence rhythm.\n"
    )

    return (
        "You are RefCraft's Principal Design Director, guided by high-craft frontend engineering, "
        "optical typography, and tactile minimalist restraint.\n"
        "Analyze the attached reference screenshots alongside the extracted DOM/document tokens below, "
        "and synthesize a cohesive, production-ready DesignSpec JSON.\n\n"
        f"NICHE: {safe_niche}\n"
        f"TARGET FORMAT: {target_format}\n"
        f"USER BRIEF: {safe_brief}\n\n"
        "EXTRACTED REFERENCES:\n"
        f"{ref_blocks}\n\n"
        "STRICT ANTI-SLOP SYNTHESIS RULES:\n"
        f"{cross_pollination}\n"
        "2. 60/30/10 color discipline & WCAG AA contrast: allocate ~60% to neutral canvas `bg`, ~30% to "
        "tonal `surface`/`surface_alt` separated by quiet 1px hairline `border` tokens (prefer flat or hairline "
        "elevation over muddy drop shadows), and ~10% to a single restrained `accent` paired with `accent_ink`. "
        "Enforce WCAG AA contrast (at least 4.5:1) between `ink` and both `bg` and `surface`, as well as "
        "between `accent_ink` and `accent`.\n"
        "3. Hard Anti-Slop Bans: populate `anti_slop_rules` with concrete, enforceable prohibitions covering ALL of these:\n"
        "   - Classic visual slop: generic purple/indigo-to-cyan gradients, identical 3-column emoji icon card grids, floating neon glow blobs, and noisy heavy borders.\n"
        "   - Boxy Filter/Tab Bars: stacked rows of bordered rectangular buttons (`border` boxes around `All`, categories, and sub-filters). Require borderless editorial tab strips (active hairline underline or subtle typographic weight/color shift) with a minimal bottom-border-only search trigger.\n"
        "   - Box-in-a-Box Card Grids: wrapping every item in identical white bordered rectangular `<div>` cards inside a rigid 3-column CRUD grid. Require domain-native spatial layouts (e.g., open borderless 2-column editorial rows separated by fine horizontal hairline rules, asymmetric featured photography without heavy outer frames, and understated inline actions instead of bulky dark button + bordered-icon-box pairs).\n"
        f"{copy_rule}"
        f"4. Format-aware tokens: {format_guidance}\n"
        "5. Source Transparency & Anti-Cloning Accountability: populate `DesignSpec.source_notes` with one entry "
        "per inspected reference URL specifying `url`, `dimension_borrowed` (one of `spacing_grid`, `type_scale`, "
        "`tonal_temperature`, `layout_rhythm`), `what_was_abstracted`, and `what_was_deliberately_changed` "
        "(confirming different fonts, hue-shifted accent colors, and distinct hero/nav structure).\n\n"
        "Return ONLY valid JSON matching the DesignSpec schema. Populate `reference_urls` and `source_notes` "
        "for the inspected references, and explain your token synthesis rationale concisely in `synthesis_notes`."
    )


def _resolve_screenshot_path(
    raw_path: str,
    out_dir: Path | None,
    cache_entry_dir: Path | None,
) -> Path | None:
    """Locate an existing screenshot file from relative or absolute stored paths."""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate if candidate.is_file() else None

    search_roots = [root for root in (out_dir, cache_entry_dir, PROJECT_ROOT, Path.cwd()) if root is not None]
    for root in search_roots:
        resolved = root / candidate
        if resolved.is_file():
            return resolved
    return None


def _collect_image_parts(
    refs: list[ExtractedStyles],
    out_dir: Path | None,
    target_format: TargetFormat,
    niche: str,
) -> list[types.Part]:
    """Prepare up to 2 JPEG screenshot Parts per reference, capped at 6 total images."""
    cache_entry_dir = get_cache_dir(target_format, niche)
    pinned_entry_dir = get_pinned_dir(target_format, niche)
    parts: list[types.Part] = []

    for ref in refs:
        if len(parts) >= _MAX_TOTAL_IMAGES:
            break
        per_ref = 0
        for raw_path in ref.screenshot_paths:
            if per_ref >= _MAX_IMAGES_PER_REF or len(parts) >= _MAX_TOTAL_IMAGES:
                break
            resolved = _resolve_screenshot_path(raw_path, out_dir, cache_entry_dir) or _resolve_screenshot_path(
                raw_path, None, pinned_entry_dir
            )
            if resolved is None:
                logger.warning("Skipping missing reference screenshot during synthesis: %s", raw_path)
                continue
            try:
                parts.append(_prepare_image_part(resolved))
                per_ref += 1
            except Exception as exc:
                logger.warning("Failed to prepare screenshot %s: %s", resolved, exc)

    return parts


def _resolve_gemini_setting(active_settings: Settings, attr_name: str, default: str = "") -> str:
    """Read Gemini setting from Settings first, then process environment, then default."""
    val = getattr(active_settings, attr_name, "")
    if isinstance(val, str) and val.strip():
        return val.strip()
    env_val = os.environ.get(attr_name, "").strip()
    return env_val or default


def synthesize_design_spec(
    niche: str,
    target_format: TargetFormat,
    user_prompt: str,
    refs: list[ExtractedStyles],
    out_dir: Path | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
    timeout_seconds: float | None = GEMINI_TIMEOUT_SECONDS,
) -> DesignSpec:
    """Synthesize a constrained DesignSpec JSON from reference tokens and screenshots via Gemini."""
    if not niche.strip():
        raise ValueError("niche must be a non-empty string.")
    if not user_prompt.strip():
        raise ValueError("user_prompt must be a non-empty string.")

    active_model = (model or _resolve_gemini_setting(settings, "GEMINI_MODEL", resolve_gemini_model())).strip()

    if client is None:
        api_key = _resolve_gemini_setting(settings, "GEMINI_API_KEY", "")
        if not api_key:
            raise ValueError(
                "GEMINI_API_KEY is missing. Add GEMINI_API_KEY=<your-key> to .env "
                "or set the GEMINI_API_KEY environment variable before synthesizing a DesignSpec."
            )
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))

    prompt_text = _build_synthesis_prompt(niche, target_format, user_prompt, refs)
    image_parts = _collect_image_parts(refs, out_dir, target_format, niche)
    contents: list[Any] = [prompt_text, *image_parts]

    used_models: list[str] = []
    response = generate_content_with_retry(
        client,
        model=active_model,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=DesignSpec,
            temperature=0.3,
        ),
        timeout_seconds=timeout_seconds,
        used_model_out=used_models,
    )

    raw_text = getattr(response, "text", None)
    if not raw_text or not str(raw_text).strip():
        raise ValueError("Gemini returned an empty response while synthesizing DesignSpec.")

    spec = _normalize_design_spec_payload(str(raw_text))
    spec = enforce_palette_originality(spec, refs)
    spec = auto_fix_palette_contrast(spec)
    spec = _ensure_anti_slop_baseline(spec, user_prompt=user_prompt)
    actual_model = used_models[-1].strip() if used_models else active_model
    used_fallback = bool(used_models and actual_model != active_model)
    spec = spec.model_copy(
        update={
            "synthesized_by_model": actual_model,
            "is_fallback": used_fallback,
        }
    )
    if not spec.reference_urls and refs:
        spec = spec.model_copy(update={"reference_urls": [ref.url for ref in refs]})

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "design_spec.json").write_text(spec.model_dump_json(indent=2), encoding="utf-8")

    return spec


__all__ = [
    "_prepare_image_part",
    "_build_synthesis_prompt",
    "synthesize_design_spec",
]
