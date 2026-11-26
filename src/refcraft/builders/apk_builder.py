"""Stage 4 APK UI builder generating Jetpack Compose theme/screen files plus a 390x844 HTML preview."""

from __future__ import annotations

from pathlib import Path

from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from refcraft.builders.base import (
    build_css_tokens,
    ensure_tokens_in_html,
    format_critique_patch,
    generate_content_with_retry,
    get_genai_client,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.schemas import CritiqueResult, DesignSpec


class ApkUiBundle(BaseModel):
    """Structured Jetpack Compose theme + screen code paired with a visual HTML mirror."""

    model_config = ConfigDict(str_strip_whitespace=True)

    theme_kt: str = Field(description="Complete Jetpack Compose Theme.kt with Material 3 ColorScheme and Typography.")
    main_screen_kt: str = Field(description="Complete Jetpack Compose MainScreen.kt implementing the mobile UI.")
    preview_html: str = Field(description="Complete 390x844 mobile HTML/CSS preview mirroring MainScreen.kt.")


def _to_compose_color_literal(hex_color: str) -> str:
    """Convert #RGB or #RRGGBB into Jetpack Compose Color(0xFFRRGGBB)."""
    cleaned = hex_color.strip().lstrip("#").upper()
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    return f"Color(0xFF{cleaned})"


def _build_apk_prompt(
    user_prompt: str,
    spec: DesignSpec,
    tokens_block: str,
    critique_feedback: CritiqueResult | None,
) -> str:
    """Build the structured ApkUiBundle prompt locked to DesignSpec tokens."""
    p = spec.palette
    cadence = ", ".join(spec.section_cadence) if spec.section_cadence else "top-app-bar, primary-card, segmented-filter, action-list, bottom-nav"
    anti_slop = "\n".join(f"  - {rule}" for rule in spec.anti_slop_rules)
    critique_patch = format_critique_patch(critique_feedback)
    critique_section = f"\n\n{critique_patch}" if critique_patch else ""

    compose_colors = (
        f"bg={_to_compose_color_literal(p.bg)}, "
        f"surface={_to_compose_color_literal(p.surface)}, "
        f"surfaceVariant={_to_compose_color_literal(p.surface_alt)}, "
        f"onBackground/onSurface={_to_compose_color_literal(p.ink)}, "
        f"onSurfaceVariant={_to_compose_color_literal(p.muted)}, "
        f"primary={_to_compose_color_literal(p.accent)}, "
        f"onPrimary={_to_compose_color_literal(p.accent_ink)}, "
        f"outline={_to_compose_color_literal(p.border)}"
    )

    safe_prompt = redact_sensitive_text(user_prompt.strip())

    return (
        "You are a senior Android Jetpack Compose UI architect and mobile design engineer.\n"
        "Generate a cohesive Material 3 Compose UI bundle AND an exact 390x844 mobile HTML preview mirror "
        "strictly locked to the DesignSpec below.\n\n"
        f"NICHE: {spec.niche}\n"
        f"USER APP BRIEF: {safe_prompt}\n"
        f"SCREEN CADENCE: {cadence}\n"
        f"COMPOSE COLOR TOKENS: {compose_colors}\n"
        f"TYPOGRAPHY: display={spec.typography.display_font} ({spec.typography.h1_size}), "
        f"headline={spec.typography.h2_size}, body={spec.typography.body_font} ({spec.typography.body_size}), "
        f"mono={spec.typography.mono_font}\n"
        f"SHAPE / ELEVATION: cardCornerRadius={spec.border_radius_card}, elevation={spec.shadow_style}\n"
        f"ANTI-SLOP RULES:\n{anti_slop or '  - Avoid neon blobs, generic purple gradients, and crammed touch targets.'}\n\n"
        "REQUIRED OUTPUT FIELDS (JSON matching ApkUiBundle):\n"
        "1. `theme_kt`: Valid Kotlin (`package com.refcraft.ui.theme`) defining `RefCraftLightColors` / "
        "`ColorScheme`, `RefCraftTypography`, `RefCraftShapes`, and `@Composable fun RefCraftTheme(...)` locked to the exact Compose color literals above.\n"
        "2. `main_screen_kt`: Valid Kotlin (`package com.refcraft.ui`) using `Scaffold`, `MaterialTheme.colorScheme`, "
        "`MaterialTheme.typography`, >=48dp touch targets, `1dp` outline borders instead of heavy shadows, and authentic app data.\n"
        "3. `preview_html`: Self-contained mobile HTML centered in a 390x844 viewport mirroring the exact layout, "
        "copy, hierarchy, and controls of `MainScreen.kt`. Include this exact token block inside `<head>`:\n"
        f"{tokens_block}\n"
        "Use `var(--bg)`, `var(--surface)`, `var(--surface-alt)`, `var(--ink)`, `var(--muted)`, `var(--accent)`, "
        "`var(--accent-ink)`, `var(--border)`, `var(--radius-card)` across the mobile preview.\n"
        "Return ONLY valid JSON matching ApkUiBundle (no markdown wrappers inside the JSON string fields)."
        f"{critique_section}"
    )


def build_apk(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    critique_feedback: CritiqueResult | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
) -> Path:
    """Generate Theme.kt, MainScreen.kt, and a 390x844 preview.html under out_dir/apk_ui."""
    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    tokens_block = build_css_tokens(spec)
    prompt = _build_apk_prompt(user_prompt, spec, tokens_block, critique_feedback)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ApkUiBundle,
            temperature=0.3,
        ),
    )

    raw_json = getattr(response, "text", None)
    if not raw_json or not str(raw_json).strip():
        raise ValueError("Gemini returned empty ApkUiBundle JSON during APK UI generation.")

    bundle = ApkUiBundle.model_validate_json(strip_code_fences(str(raw_json)))

    theme_code = strip_code_fences(bundle.theme_kt)
    screen_code = strip_code_fences(bundle.main_screen_kt)
    preview_html = ensure_tokens_in_html(strip_code_fences(bundle.preview_html), tokens_block)

    apk_dir = out_dir / "apk_ui"
    apk_dir.mkdir(parents=True, exist_ok=True)
    (apk_dir / "Theme.kt").write_text(theme_code, encoding="utf-8")
    (apk_dir / "MainScreen.kt").write_text(screen_code, encoding="utf-8")
    preview_path = apk_dir / "preview.html"
    preview_path.write_text(preview_html, encoding="utf-8")
    return preview_path


__all__ = [
    "ApkUiBundle",
    "build_apk",
]
