"""Tests for DesignSpec caching, force_rebuild, GEMINI_MODEL/FALLBACK overrides, and timeouts."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from PIL import Image

from refcraft import cache as cache_mod
from refcraft import capture as capture_mod
from refcraft import pipeline
from refcraft.builders import base as base_mod
from refcraft.schemas import ColorPalette, DesignSpec, ExtractedStyles, TypographySpec
from refcraft.synthesizer import synthesize_design_spec


def _sample_spec(accent: str = "#C8461E") -> DesignSpec:
    return DesignSpec(
        niche="Acoustic architecture studio",
        target_format="web",
        reference_urls=["https://godly.website/website/acoustic-one"],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink="#141413",
            muted="#5F5B52",
            accent=accent,
            accent_ink="#FFFFFF",
            border="#DBD8CE",
        ),
        typography=TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.5rem, 5vw, 4rem)",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="8px",
        shadow_style="1px solid hairline border, flat elevation",
        section_cadence=["hero", "acoustics", "footer"],
        anti_slop_rules=["No boxy CRUD card grids", "No bordered filter bars"],
    )


def test_design_spec_cache_hit_and_force_rebuild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(cache_mod.settings, "CACHE_DIR", cache_root)

    entry_dir = cache_mod.get_cache_dir("web", "Acoustic architecture studio", cache_dir=cache_root)
    entry_dir.mkdir(parents=True, exist_ok=True)
    shot_path = entry_dir / "ref_1.png"
    Image.new("RGB", (400, 300), "#ECEAE3").save(shot_path)

    cached_refs = [
        ExtractedStyles(
            url="https://godly.website/website/acoustic-one",
            title="Acoustic One",
            screenshot_paths=[shot_path.name],
            fonts=["Instrument Serif"],
            colors_hex=["#F6F5F1", "#141413"],
            layout_summary="Editorial studio showcase",
        )
    ]
    cache_mod.save_cached_refs("web", "Acoustic architecture studio", cached_refs, cache_dir=cache_root)

    gemini_calls: list[str] = []

    class _CountingModels:
        def __init__(self) -> None:
            self.turn = 0

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.turn += 1
            gemini_calls.append(model)
            accent = "#0B5D4E" if self.turn == 1 else "#2458A6"
            return SimpleNamespace(text=_sample_spec(accent=accent).model_dump_json())

    fake_client = SimpleNamespace(models=_CountingModels())

    # 1st call: refs cached, DesignSpec missing -> calls Gemini once & caches design_spec.<hash>.json
    refs_1, spec_1 = asyncio.run(
        pipeline.inspect_niche_references(
            target_format="web",
            niche="Acoustic architecture studio",
            use_cache=True,
            force_rebuild=False,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert len(refs_1) == 1
    assert len(gemini_calls) == 1
    assert (entry_dir / "design_spec.json").is_file()

    # 2nd call: refs + DesignSpec cached, force_rebuild=False -> ZERO Gemini calls!
    refs_2, spec_2 = asyncio.run(
        pipeline.inspect_niche_references(
            target_format="web",
            niche="Acoustic architecture studio",
            use_cache=True,
            force_rebuild=False,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert len(refs_2) == 1
    assert len(gemini_calls) == 1
    assert spec_2.palette.accent == spec_1.palette.accent

    # 3rd call: force_rebuild=True bypasses DesignSpec cache and invokes Gemini again.
    _, spec_3 = asyncio.run(
        pipeline.inspect_niche_references(
            target_format="web",
            niche="Acoustic architecture studio",
            use_cache=True,
            force_rebuild=True,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert len(gemini_calls) == 2
    assert spec_3.palette.accent != spec_1.palette.accent


def test_gemini_model_env_override_concise_logging_and_timeout_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    base_mod._EXHAUSTED_DAILY_MODELS.clear()
    monkeypatch.setattr(base_mod.settings, "GEMINI_MODEL", "")
    monkeypatch.setattr(base_mod.settings, "GEMINI_FALLBACK_MODEL", "")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-custom-primary")
    monkeypatch.setenv("GEMINI_FALLBACK_MODEL", "gemini-custom-fallback")

    assert base_mod.resolve_gemini_model() == "gemini-custom-primary"

    seen_models: list[str] = []

    class _SlowPrimaryThenFastFallback:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            seen_models.append(model)
            if model == "gemini-custom-primary":
                threading.Event().wait(0.4)
                return SimpleNamespace(text="too-late")
            return SimpleNamespace(text=_sample_spec().model_dump_json())

    monkeypatch.setattr(base_mod.time, "sleep", lambda _: None)
    caplog.set_level(logging.WARNING, logger="refcraft.builders.base")

    started = time.monotonic()
    spec = synthesize_design_spec(
        niche="Acoustic architecture studio",
        target_format="web",
        user_prompt="Create an editorial acoustic studio showcase.",
        refs=[],
        client=SimpleNamespace(models=_SlowPrimaryThenFastFallback()),  # type: ignore[arg-type]
        timeout_seconds=0.1,
    )
    elapsed = time.monotonic() - started

    assert isinstance(spec, DesignSpec)
    assert elapsed < 2.0
    assert seen_models[0] == "gemini-custom-primary"
    assert "gemini-custom-fallback" in seen_models
    assert caplog.records
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "\n" not in msg
        assert len(msg) <= 220

    # When both primary and fallback time out, TimeoutError propagates cleanly within budget.
    class _AlwaysHung:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            threading.Event().wait(0.4)
            return SimpleNamespace(text="{}")

    with pytest.raises(TimeoutError, match="timed out"):
        base_mod.generate_content_with_retry(
            SimpleNamespace(models=_AlwaysHung()),  # type: ignore[arg-type]
            model="gemini-custom-primary",
            contents="hello",
            config=types.GenerateContentConfig(temperature=0.1),
            max_retries=0,
            base_delay=0.0,
            timeout_seconds=0.08,
        )


def test_capture_references_enforces_per_site_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(capture_mod, "PER_SITE_CAPTURE_TIMEOUT_SECONDS", 0.1)

    async def _slow_pin(url: str, out_dir: Path, **kwargs: Any) -> ExtractedStyles | None:
        await asyncio.sleep(0.5)
        return None

    monkeypatch.setattr(capture_mod, "_capture_pinterest_pin", _slow_pin)

    started = time.monotonic()
    results = asyncio.run(
        capture_mod.capture_references(
            ["https://www.pinterest.com/pin/999888777/"],
            "web",
            tmp_path,
        )
    )
    elapsed = time.monotonic() - started
    assert results == []
    assert elapsed < 0.8
