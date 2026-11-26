"""Unit tests for RefCraft configuration and Pydantic v2 design/critique schemas."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from refcraft.config import DOMAIN_ALLOWLISTS, Settings, load_settings
from refcraft.schemas import (
    ColorPalette,
    CritiqueIssue,
    CritiqueResult,
    DesignSpec,
    ExtractedStyles,
    ReferenceSourceNote,
    TypographySpec,
)


def _sample_palette() -> ColorPalette:
    return ColorPalette(
        bg="#F8F7F4",
        surface="#FFFFFF",
        surface_alt="#EFECE6",
        ink="#141413",
        muted="#6B6A65",
        accent="#D94E1F",
        accent_ink="#FFF",
        border="#DFDDD6",
    )


def _sample_typography() -> TypographySpec:
    return TypographySpec(
        display_font="Instrument Serif",
        body_font="Plus Jakarta Sans",
        mono_font="JetBrains Mono",
        h1_size="clamp(2.5rem, 5vw, 4.25rem)",
        h2_size="2rem",
        body_size="1rem",
        line_height=1.5,
        letter_spacing_display="-0.03em",
    )


def _sample_design_spec() -> DesignSpec:
    return DesignSpec(
        niche="Architectural acoustic studio landing page",
        target_format="web",
        reference_urls=[
            "https://godly.website/example-studio",
            "https://land-book.com/example-acoustic",
        ],
        palette=_sample_palette(),
        typography=_sample_typography(),
        grid_columns=12,
        border_radius_card="6px",
        shadow_style="1px solid hairline border, zero drop shadow",
        section_cadence=[
            "asymmetric-hero",
            "material-metrics-strip",
            "split-case-study-grid",
            "editorial-footer",
        ],
        anti_slop_rules=[
            "No purple-indigo hero gradients",
            "No symmetrical 3-column icon card grid",
            "Use editorial left alignment and generous whitespace",
        ],
        synthesis_notes="Warm limestone canvas paired with burnt vermilion accent derived from reference editorial layouts.",
    )


def test_design_spec_round_trip_serialization() -> None:
    spec = _sample_design_spec()
    payload = spec.model_dump_json()
    restored = DesignSpec.model_validate_json(payload)

    assert restored == spec
    assert restored.target_format == "web"
    assert restored.palette.accent == "#D94E1F"
    assert restored.palette.accent_ink == "#FFF"
    assert restored.typography.line_height == "1.5"
    assert restored.grid_columns == 12


@pytest.mark.parametrize(
    "bad_hex",
    [
        "0F172A",          # missing leading #
        "#12",             # too short
        "#1234",           # invalid 4-char length
        "#12345",          # invalid 5-char length
        "#1234567",        # too long
        "#GGGGGG",         # non-hex characters
        "rgb(10, 20, 30)", # non-hex CSS function
        "rebeccapurple",   # named CSS color
        "",                # empty
        "   ",             # whitespace only
    ],
)
def test_color_palette_rejects_invalid_hex_colors(bad_hex: str) -> None:
    with pytest.raises(ValidationError):
        ColorPalette(
            bg=bad_hex,
            surface="#FFFFFF",
            surface_alt="#F2F2F2",
            ink="#111111",
            muted="#666666",
            accent="#0055FF",
            accent_ink="#FFFFFF",
            border="#E0E0E0",
        )


def test_color_palette_strips_whitespace_around_valid_hex() -> None:
    palette = ColorPalette(
        bg="  #0f172a ",
        surface="#1e293b",
        surface_alt="#334155",
        ink="#f8fafc",
        muted="#94a3b8",
        accent="#f97316",
        accent_ink="#0f172a",
        border="#475569",
    )
    assert palette.bg == "#0f172a"


def test_design_spec_validates_target_format_and_grid_columns() -> None:
    base = _sample_design_spec().model_dump()

    with pytest.raises(ValidationError):
        DesignSpec.model_validate({**base, "target_format": "docx"})

    with pytest.raises(ValidationError):
        DesignSpec.model_validate({**base, "grid_columns": 0})


def test_critique_result_serialization_and_bounds() -> None:
    critique = CritiqueResult(
        score=8,
        passed=True,
        slop_detected=[],
        issues=[
            CritiqueIssue(
                severity="low",
                area="Hero subheadline",
                problem="Line measure reaches 78ch on 1440px viewports.",
                exact_fix="Constrain .hero-subtitle to max-width: 58ch.",
            )
        ],
        summary="Strong editorial pacing and crisp contrast; minor measure refinement suggested.",
    )

    as_json = critique.model_dump_json()
    restored = CritiqueResult.model_validate_json(as_json)

    assert restored == critique
    assert restored.score == 8
    assert restored.passed is True
    assert restored.issues[0].severity == "low"

    with pytest.raises(ValidationError):
        CritiqueResult(
            score=0,
            passed=False,
            slop_detected=["generic gradient"],
            issues=[],
            summary="Score below valid range.",
        )

    with pytest.raises(ValidationError):
        CritiqueResult(
            score=11,
            passed=True,
            slop_detected=[],
            issues=[],
            summary="Score above valid range.",
        )


def test_extracted_styles_model() -> None:
    styles = ExtractedStyles(
        url="https://godly.website/example",
        title="Studio Monograph",
        screenshot_paths=["cache/web_ref_1.png"],
        fonts=["Newsreader", "Inter"],
        colors_hex=["#F9F8F6", "#18181B"],
        border_radii=["0px", "4px"],
        spacing_notes=["80px section padding", "24px grid gutter"],
        layout_summary="2-column asymmetrical editorial grid with sticky left index.",
    )
    restored = ExtractedStyles.model_validate(styles.model_dump())
    assert restored == styles


def test_config_defaults_and_domain_allowlists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "GEMINI_CRITIC_MODEL",
        "TAVILY_API_KEY",
        "SERPER_API_KEY",
        "REFCRAFT_HTTP_TOKEN",
        "CACHE_DIR",
        "OUTPUT_DIR",
    ):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "GEMINI_API_KEY=\n"
        "GEMINI_MODEL=gemini-4-hydrogen\n"
        "GEMINI_CRITIC_MODEL=gemini-4-hydrogen\n"
        "REFCRAFT_HTTP_TOKEN=secret-token-check\n",
        encoding="utf-8",
    )

    loaded: Settings = load_settings(env_file=env_file)
    assert loaded.GEMINI_API_KEY == ""
    assert loaded.GEMINI_MODEL == "gemini-4-hydrogen"
    assert loaded.GEMINI_CRITIC_MODEL == "gemini-4-hydrogen"
    assert loaded.REFCRAFT_HTTP_TOKEN == "secret-token-check"
    assert loaded.CACHE_DIR == Path("./cache")
    assert loaded.OUTPUT_DIR == Path("./outputs")
    assert set(DOMAIN_ALLOWLISTS.keys()) == {"web", "apk", "ppt", "pdf"}
    assert "godly.website" in loaded.get_allowlist("web")
    assert "mobbin.com" in loaded.get_allowlist("apk")
    assert "pitch.com" in loaded.get_allowlist("ppt")
    assert "arxiv.org" in loaded.get_allowlist("pdf")


def test_models_export_valid_json_schemas() -> None:
    design_schema = DesignSpec.model_json_schema()
    critique_schema = CritiqueResult.model_json_schema()
    extracted_schema = ExtractedStyles.model_json_schema()

    assert "palette" in design_schema["properties"]
    assert "typography" in design_schema["properties"]
    assert "score" in critique_schema["properties"]
    assert "issues" in critique_schema["properties"]
    assert "url" in extracted_schema["properties"]


def test_typography_line_height_validation() -> None:
    with pytest.raises(ValidationError):
        TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="3rem",
            h2_size="2rem",
            body_size="1rem",
            line_height=0,
            letter_spacing_display="-0.02em",
        )

    with pytest.raises(ValidationError):
        TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="3rem",
            h2_size="2rem",
            body_size="1rem",
            line_height=True,  # type: ignore[arg-type]
            letter_spacing_display="-0.02em",
        )


def test_source_notes_and_clone_risk_fields_with_gemini_schema_compat() -> None:
    from google.genai import _transformers

    note = ReferenceSourceNote(
        url="https://godly.website/example-studio",
        dimension_borrowed="spacing_grid",
        what_was_abstracted="12-column editorial rhythm with 80px section vertical breathing room.",
        what_was_deliberately_changed="Replaced monochrome sans stack with serif display and warm stone ground.",
    )
    spec = _sample_design_spec().model_copy(update={"source_notes": [note]})
    restored = DesignSpec.model_validate_json(spec.model_dump_json())
    assert len(restored.source_notes) == 1
    assert restored.source_notes[0].dimension_borrowed == "spacing_grid"

    with pytest.raises(ValidationError):
        ReferenceSourceNote(
            url="https://example.com",
            dimension_borrowed="hero_geometry",  # type: ignore[arg-type]
            what_was_abstracted="x",
            what_was_deliberately_changed="y",
        )

    critique = CritiqueResult(
        score=8,
        passed=True,
        clone_risk_score=2,
        clone_flags=["similar sticky subheader rhythm"],
        summary="Original visual hierarchy.",
    )
    assert CritiqueResult.model_validate_json(critique.model_dump_json()) == critique

    with pytest.raises(ValidationError):
        CritiqueResult(score=8, passed=True, clone_risk_score=11, summary="Out of range")

    assert _transformers.t_schema(None, DesignSpec) is not None
    assert _transformers.t_schema(None, CritiqueResult) is not None
