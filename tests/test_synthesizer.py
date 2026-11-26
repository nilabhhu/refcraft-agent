"""Unit tests for Stage 3 multimodal DesignSpec synthesis."""

from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from PIL import Image

from refcraft import synthesizer as synth_mod
from refcraft.schemas import (
    ColorPalette,
    DesignSpec,
    ExtractedStyles,
    TypographySpec,
)
from refcraft.synthesizer import (
    _build_synthesis_prompt,
    _prepare_image_part,
    synthesize_design_spec,
)


def _sample_spec_json() -> str:
    spec = DesignSpec(
        niche="Precision robotics telemetry dashboard",
        target_format="web",
        reference_urls=[
            "https://godly.website/website/linear",
            "https://land-book.com/websites/stripe",
            "https://lapa.ninja/post/vercel",
        ],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink="#141413",
            muted="#63625C",
            accent="#C8461E",
            accent_ink="#FFFFFF",
            border="#DBD8CE",
        ),
        typography=TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.75rem, 5vw, 4.25rem)",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="6px",
        shadow_style="1px solid hairline border, flat tonal elevation",
        section_cadence=[
            "asymmetric-hero-telemetry",
            "precision-metrics-strip",
            "split-architecture-showcase",
            "editorial-colophon-footer",
        ],
        anti_slop_rules=[
            "No purple or indigo-to-cyan gradients",
            "No symmetrical 3-column emoji icon grids",
            "No floating neon glow blobs",
            "No generic slogans like 'Unlock the future of'",
        ],
        synthesis_notes="Cross-pollinated Ref 1 cadence, Ref 2 editorial spacing, and Ref 3 warm stone ground.",
    )
    return spec.model_dump_json()


class _FakeModels:
    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.calls: list[dict[str, Any]] = []

    def generate_content(
        self,
        *,
        model: str,
        contents: list[Any],
        config: types.GenerateContentConfig,
    ) -> SimpleNamespace:
        self.calls.append({"model": model, "contents": contents, "config": config})
        return SimpleNamespace(text=self._response_text)


class _FakeGenAIClient:
    def __init__(self, response_text: str) -> None:
        self.models = _FakeModels(response_text)


def test_prepare_image_part_downscales_large_png(tmp_path: Path) -> None:
    src_path = tmp_path / "wide_mockup.png"
    Image.new("RGB", (2000, 1000), color="#1E293B").save(src_path)

    part = _prepare_image_part(src_path, max_width=1400)
    assert isinstance(part, types.Part)
    assert part.inline_data is not None
    assert part.inline_data.mime_type == "image/jpeg"
    assert part.inline_data.data

    with Image.open(io.BytesIO(part.inline_data.data)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == (1400, 700)

    rgba_path = tmp_path / "alpha_mockup.png"
    Image.new("RGBA", (800, 400), color=(20, 30, 40, 128)).save(rgba_path)
    rgba_part = _prepare_image_part(rgba_path, max_width=1400)
    assert rgba_part.inline_data is not None
    with Image.open(io.BytesIO(rgba_part.inline_data.data)) as decoded_rgba:
        assert decoded_rgba.size == (800, 400)


def test_build_synthesis_prompt_includes_references_and_anti_slop_rules() -> None:
    refs = [
        ExtractedStyles(
            url="https://godly.website/website/linear",
            title="Linear Showcase",
            fonts=["Inter", "JetBrains Mono"],
            colors_hex=["#0B0C0E", "#F7F8F8"],
            border_radii=["8px"],
            spacing_notes=["80px section padding"],
            layout_summary="Editorial hero + precision grid",
        ),
        ExtractedStyles(
            url="https://land-book.com/websites/stripe",
            title="Stripe Press",
            fonts=["Newsreader"],
            colors_hex=["#FAF9F6", "#1A1918"],
            border_radii=["4px"],
            spacing_notes=["64px whitespace"],
            layout_summary="Two-column editorial layout",
        ),
        ExtractedStyles(
            url="https://lapa.ninja/post/vercel",
            title="Vercel Ship",
            fonts=["Geist"],
            colors_hex=["#FFFFFF", "#111111", "#E11D48"],
            border_radii=["6px"],
            spacing_notes=["24px gutter"],
            layout_summary="Monochrome tonal cards",
        ),
    ]

    prompt = _build_synthesis_prompt(
        niche="Precision robotics telemetry dashboard",
        target_format="web",
        user_prompt="Create an authoritative telemetry landing page.",
        refs=refs,
    )

    assert "https://godly.website/website/linear" in prompt
    assert "60/30/10" in prompt
    assert "WCAG AA" in prompt
    assert "Cross-pollinate, never clone" in prompt
    assert "Strict 3-Way Trait Decomposition" in prompt
    assert "spacing_grid" in prompt and "type_scale" in prompt and "tonal_temperature" in prompt
    assert "source_notes" in prompt
    assert "Ref 1" in prompt and "Ref 2" in prompt and "Ref 3" in prompt
    assert "purple/indigo-to-cyan" in prompt


def test_synthesize_design_spec_requires_api_key_without_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setattr(synth_mod.settings, "GEMINI_API_KEY", "")

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        synthesize_design_spec(
            niche="Robotics dashboard",
            target_format="web",
            user_prompt="Build a robotics dashboard",
            refs=[],
        )


def test_synthesize_design_spec_with_mock_client_writes_json_and_caps_images(tmp_path: Path) -> None:
    refs: list[ExtractedStyles] = []
    for ref_idx in range(1, 5):
        shots: list[str] = []
        for shot_idx in range(1, 4):
            img_path = tmp_path / f"ref_{ref_idx}_shot_{shot_idx}.png"
            Image.new("RGB", (1600, 900), color="#F6F5F1").save(img_path)
            shots.append(img_path.name)
        refs.append(
            ExtractedStyles(
                url=f"https://example.org/ref-{ref_idx}",
                title=f"Reference {ref_idx}",
                screenshot_paths=shots,
                fonts=["Instrument Serif", "Plus Jakarta Sans"],
                colors_hex=["#F6F5F1", "#141413", "#2563EB"],
                border_radii=["6px"],
                spacing_notes=["48px section rhythm"],
                layout_summary="Asymmetric editorial grid",
            )
        )

    fake_client = _FakeGenAIClient(_sample_spec_json())
    spec = synthesize_design_spec(
        niche="Precision robotics telemetry dashboard",
        target_format="web",
        user_prompt="Create a clean editorial landing page for robotics telemetry.",
        refs=refs,
        out_dir=tmp_path,
        model="gemini-4-hydrogen",
        client=fake_client,  # type: ignore[arg-type]
    )

    assert isinstance(spec, DesignSpec)
    assert spec.palette.accent == "#C8461E"
    assert len(spec.anti_slop_rules) >= 4

    out_json = tmp_path / "design_spec.json"
    assert out_json.is_file()
    reloaded = DesignSpec.model_validate_json(out_json.read_text(encoding="utf-8"))
    assert reloaded == spec

    assert len(fake_client.models.calls) == 1
    call = fake_client.models.calls[0]
    assert call["model"] == "gemini-4-hydrogen"
    assert call["config"].response_mime_type == "application/json"
    assert call["config"].response_schema is DesignSpec
    assert call["config"].temperature == 0.3

    contents = call["contents"]
    assert isinstance(contents[0], str)
    image_parts = contents[1:]
    assert len(image_parts) == 6
    assert all(isinstance(part, types.Part) for part in image_parts)


def test_synthesize_normalizes_bare_hex_palette_colors(tmp_path: Path) -> None:
    bare_json = _sample_spec_json().replace("#F6F5F1", "FAFAF8").replace("#FFFFFF", "ffffff")
    fake_client = _FakeGenAIClient(bare_json)
    spec = synthesize_design_spec(
        niche="Clean energy Series B deck",
        target_format="ppt",
        user_prompt="5-slide deck",
        refs=[],
        out_dir=tmp_path,
        model="gemini-4-hydrogen",
        client=fake_client,  # type: ignore[arg-type]
    )
    assert spec.palette.bg == "#FAFAF8"
    assert spec.palette.surface == "#FFFFFF"


def test_synthesize_shifts_accent_when_matching_reference_brand_color(tmp_path: Path) -> None:
    refs = [
        ExtractedStyles(
            url="https://example.org/brand-ref",
            title="Brand Ref",
            colors_hex=["#F6F5F1", "#141413", "#C8461E"],
        )
    ]
    fake_client = _FakeGenAIClient(_sample_spec_json())
    spec = synthesize_design_spec(
        niche="Precision robotics telemetry dashboard",
        target_format="web",
        user_prompt="Create an original telemetry dashboard",
        refs=refs,
        out_dir=tmp_path,
        model="gemini-4-hydrogen",
        client=fake_client,  # type: ignore[arg-type]
    )
    assert spec.palette.accent != "#C8461E"
