"""Strict Pydantic v2 schemas for RefCraft design extraction, synthesis, and critique."""

from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

TargetFormat = Literal["web", "pdf", "ppt", "apk"]

_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _validate_hex_color(value: str) -> str:
    """Validate that a color token is a #RGB or #RRGGBB hex string."""
    cleaned = value.strip()
    if not _HEX_COLOR_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid hex color {value!r}; expected #RGB or #RRGGBB format (e.g. '#0F172A')."
        )
    return cleaned


def _validate_non_empty(value: str) -> str:
    """Ensure required text tokens are not empty or whitespace-only."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Value must be a non-empty string.")
    return cleaned


def _coerce_line_height(value: Any) -> str:
    """Normalize numeric or string line-height values to a positive non-empty string."""
    if isinstance(value, bool):
        raise ValueError("line_height cannot be a boolean.")
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"line_height must be positive and finite, got {value!r}.")
        return str(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("line_height must be a non-empty string.")
        return cleaned
    raise ValueError(f"Unsupported line_height type: {type(value).__name__}.")


HexColor = Annotated[str, AfterValidator(_validate_hex_color)]
NonEmptyStr = Annotated[str, AfterValidator(_validate_non_empty)]
LineHeightValue = Annotated[str, BeforeValidator(_coerce_line_height)]


class ExtractedStyles(BaseModel):
    """Raw design tokens and layout notes extracted from a single reference URL."""

    model_config = ConfigDict(str_strip_whitespace=True)

    url: NonEmptyStr = Field(description="Reference URL that was inspected.")
    title: str = Field(default="", description="Page or showcase title of the reference.")
    screenshot_paths: list[str] = Field(
        default_factory=list,
        description="Relative paths to captured screenshots of the reference.",
    )
    fonts: list[str] = Field(
        default_factory=list,
        description="Font families detected in computed styles or CSS declarations.",
    )
    colors_hex: list[str] = Field(
        default_factory=list,
        description="Observed hex color tokens extracted from the reference.",
    )
    border_radii: list[str] = Field(
        default_factory=list,
        description="Observed corner radius values from containers, cards, and buttons.",
    )
    spacing_notes: list[str] = Field(
        default_factory=list,
        description="Notes on spacing scale, padding density, and vertical rhythm.",
    )
    layout_summary: str = Field(
        default="",
        description="Concise summary of the reference's grid and visual hierarchy.",
    )


class ColorPalette(BaseModel):
    """Semantic hex color tokens forming a cohesive, anti-slop palette."""

    model_config = ConfigDict(str_strip_whitespace=True)

    bg: HexColor = Field(description="Primary canvas background hex color.")
    surface: HexColor = Field(description="Elevated card or panel background hex color.")
    surface_alt: HexColor = Field(description="Secondary subtle surface or recessed tint hex color.")
    ink: HexColor = Field(description="Primary high-contrast foreground text hex color.")
    muted: HexColor = Field(description="Secondary/caption text hex color.")
    accent: HexColor = Field(description="Primary brand or interactive focal hex color.")
    accent_ink: HexColor = Field(description="Foreground text hex color placed atop accent fills.")
    border: HexColor = Field(description="Hairline border or divider hex color.")


class TypographySpec(BaseModel):
    """Constrained typography hierarchy pairing display, body, and monospace faces."""

    model_config = ConfigDict(str_strip_whitespace=True)

    display_font: NonEmptyStr = Field(description="Font family for primary headlines and hero titles.")
    body_font: NonEmptyStr = Field(description="Font family for readable body copy and UI labels.")
    mono_font: NonEmptyStr = Field(description="Monospace font family for metrics, code, or metadata.")
    h1_size: NonEmptyStr = Field(description="Display H1 size token (e.g., 'clamp(2.5rem, 5vw, 4rem)' or '48pt').")
    h2_size: NonEmptyStr = Field(description="Section H2 size token (e.g., '2rem' or '28pt').")
    body_size: NonEmptyStr = Field(description="Base body text size token (e.g., '1rem' or '11pt').")
    line_height: LineHeightValue = Field(description="Base line-height ratio or unit (e.g., '1.5').")
    letter_spacing_display: NonEmptyStr = Field(
        description="Tracking for display headings (e.g., '-0.03em' or '-0.5pt')."
    )


class ReferenceSourceNote(BaseModel):
    """Per-reference attribution and anti-cloning trait decomposition record."""

    model_config = ConfigDict(str_strip_whitespace=True)

    url: str = Field(description="Reference URL inspected during synthesis.")
    dimension_borrowed: Literal[
        "spacing_grid", "type_scale", "tonal_temperature", "layout_rhythm"
    ] = Field(description="Single abstract structural dimension borrowed from this reference.")
    what_was_abstracted: str = Field(
        description="Abstract structural principle extracted without copying brand surfaces."
    )
    what_was_deliberately_changed: str = Field(
        description="Visual elements deliberately altered for originality (fonts, colors, hero, copy)."
    )


class DesignSpec(BaseModel):
    """Synthesized design specification driving constrained format generation."""

    model_config = ConfigDict(str_strip_whitespace=True)

    niche: NonEmptyStr = Field(description="Product domain, subject, or aesthetic niche.")
    target_format: TargetFormat = Field(description="Target output format: web, pdf, ppt, or apk.")
    reference_urls: list[str] = Field(
        default_factory=list,
        description="Real-world reference URLs that grounded this specification.",
    )
    source_notes: list[ReferenceSourceNote] = Field(
        default_factory=list,
        description="Per-reference trait decomposition explaining what was abstracted vs deliberately changed.",
    )
    palette: ColorPalette = Field(description="Semantic hex color tokens.")
    typography: TypographySpec = Field(description="Font pairing, scale, and spacing specification.")
    grid_columns: int = Field(ge=1, le=24, description="Column count for the primary layout grid.")
    border_radius_card: NonEmptyStr = Field(
        description="Consistent surface corner radius token (e.g., '8px', '0px', '12dp')."
    )
    shadow_style: NonEmptyStr = Field(
        description="Surface separation style (e.g., '1px hairline border, flat elevation')."
    )
    section_cadence: list[str] = Field(
        default_factory=list,
        description="Ordered sequence of sections, slides, pages, or screens.",
    )
    anti_slop_rules: list[str] = Field(
        default_factory=list,
        description="Explicit design constraints prohibiting generic AI aesthetics.",
    )
    synthesis_notes: str = Field(
        default="",
        description="Rationale linking extracted reference tokens to final spec decisions.",
    )
    synthesized_by_model: str = Field(
        default="",
        description="Model identifier that actually synthesized this specification.",
    )
    is_fallback: bool = Field(
        default=False,
        description="True when synthesized via a fallback model while primary model quota was unavailable.",
    )


class CritiqueIssue(BaseModel):
    """Specific visual, typographic, or layout defect detected during self-critique."""

    model_config = ConfigDict(str_strip_whitespace=True)

    severity: Literal["high", "medium", "low"] = Field(
        description="Severity rating of the visual or hierarchy defect."
    )
    area: NonEmptyStr = Field(description="Affected section, slide, page, or UI component.")
    problem: NonEmptyStr = Field(description="Concrete description of the defect or slop signal.")
    exact_fix: NonEmptyStr = Field(description="Targeted code, token, or layout change to resolve it.")


class CritiqueResult(BaseModel):
    """Structured outcome from the multimodal visual self-critique loop."""

    model_config = ConfigDict(str_strip_whitespace=True)

    score: int = Field(ge=1, le=10, description="Design craft score from 1 (slop) to 10 (publication quality).")
    passed: bool = Field(description="True when the output meets the visual quality threshold.")
    slop_detected: list[str] = Field(
        default_factory=list,
        description="Generic AI slop anti-patterns observed in the rendered artifact.",
    )
    clone_risk_score: int = Field(
        default=0,
        ge=0,
        le=10,
        description="Visual clone risk from 0 (fully original) to 10 (obvious recognizable clone).",
    )
    clone_flags: list[str] = Field(
        default_factory=list,
        description="Specific derivative similarities flagged between output and reference screenshots.",
    )
    issues: list[CritiqueIssue] = Field(
        default_factory=list,
        description="Actionable defects ordered by severity.",
    )
    summary: NonEmptyStr = Field(description="Overall critique summary covering hierarchy, contrast, and craft.")


__all__ = [
    "TargetFormat",
    "ExtractedStyles",
    "ColorPalette",
    "TypographySpec",
    "ReferenceSourceNote",
    "DesignSpec",
    "CritiqueIssue",
    "CritiqueResult",
]
