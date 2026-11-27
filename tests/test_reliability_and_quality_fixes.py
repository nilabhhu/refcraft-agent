"""Unit tests for the 13 reliability, contrast, typography, cache, PDF, and MCP security fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pymupdf
import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from refcraft import cache as cache_mod
from refcraft import capture as capture_mod
from refcraft import critic as critic_mod
from refcraft import mcp_server
from refcraft import pipeline as pipeline_mod
from refcraft import search as search_mod
from refcraft.builders import base as base_mod
from refcraft.builders.pdf_builder import _PAGE_RULE_CSS
from refcraft.builders.web_builder import _build_web_prompt, build_web
from refcraft.quality_gate import (
    audit_html_dom,
    audit_pdf_pages,
    auto_fix_palette_contrast,
    contrast_ratio,
)
from refcraft.schemas import ColorPalette, CritiqueIssue, CritiqueResult, DesignSpec, ExtractedStyles, TypographySpec
from refcraft.synthesizer import _build_synthesis_prompt


def _spec(
    *,
    niche: str = "Clean energy grid telemetry",
    target_format: str = "web",
    accent: str = "#C8461E",
    accent_ink: str = "#FFFFFF",
    display_font: str = "Instrument Serif",
    body_font: str = "Plus Jakarta Sans",
) -> DesignSpec:
    return DesignSpec(
        niche=niche,
        target_format=target_format,  # type: ignore[arg-type]
        reference_urls=["https://godly.website/website/linear"],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink="#141413",
            muted="#5F5B52",
            accent=accent,
            accent_ink=accent_ink,
            border="#DBD8CE",
        ),
        typography=TypographySpec(
            display_font=display_font,
            body_font=body_font,
            mono_font="JetBrains Mono",
            h1_size="clamp(2.5rem, 5vw, 4.25rem)" if target_format == "web" else "28pt",
            h2_size="2rem" if target_format == "web" else "18pt",
            body_size="1rem" if target_format == "web" else "11pt",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="8px",
        shadow_style="1px solid hairline border, flat elevation",
        section_cadence=["hero", "metrics", "footer"],
        anti_slop_rules=["No purple gradients"],
    )


def test_midtone_contrast_tries_black_and_hsl_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    # #C85A32 vs #FFFFFF (~4.46) and #111111 (~4.21) both fall short; #000000 (~4.71) succeeds immediately.
    terracotta = _spec(accent="#C85A32", accent_ink="#FFFFFF")
    assert contrast_ratio("#FFFFFF", "#C85A32") < 4.5
    assert contrast_ratio("#111111", "#C85A32") < 4.5
    fixed_black = auto_fix_palette_contrast(terracotta)
    assert fixed_black.palette.accent == "#C85A32"
    assert fixed_black.palette.accent_ink == "#000000"
    assert contrast_ratio(fixed_black.palette.accent_ink, fixed_black.palette.accent) >= 4.5

    # Verify iterative HSL darkening/lightening reaches >=4.5:1 against #FFFFFF/#111111 if #000000 fallback is insufficient.
    orig_contrast = contrast_ratio
    monkeypatch.setattr(
        "refcraft.quality_gate.contrast_ratio",
        lambda fg, bg: 4.1 if fg == "#000000" and bg == "#C85A32" else orig_contrast(fg, bg),
    )
    fixed_hsl = auto_fix_palette_contrast(terracotta)
    assert fixed_hsl.palette.accent != "#C85A32"
    assert orig_contrast(fixed_hsl.palette.accent_ink, fixed_hsl.palette.accent) >= 4.5


def test_h1_css_rule_tailwind_fix_and_computed_h1_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(display_font="Satoshi", body_font="Plus Jakarta Sans")
    tokens = base_mod.build_css_tokens(spec)
    assert "h1 {" in tokens
    assert "font-size: var(--h1-size);" in tokens
    assert "h2 {" in tokens
    assert "Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" in tokens
    assert "Satoshi" in tokens  # kept as primary name in stack with Google Font fallback

    # Unknown font returning 400 falls back cleanly without breaking tokens.
    monkeypatch.setitem(
        base_mod._GOOGLE_FONT_PROBE_CACHE,
        "https://fonts.googleapis.com/css2?family=ImaginaryFont999:wght@400;500;600;700&display=swap",
        False,
    )
    monkeypatch.setitem(
        base_mod._GOOGLE_FONT_PROBE_CACHE,
        "https://fonts.googleapis.com/css2?family=ImaginaryFont999&display=swap",
        False,
    )
    fallback_tokens = base_mod.build_css_tokens(_spec(display_font="ImaginaryFont999"))
    assert "Instrument+Serif:wght@400;500;600;700&display=swap" in fallback_tokens
    assert "ImaginaryFont999&display=swap" not in fallback_tokens

    # build_web rewrites accidental text-[var(--h1-size)] into text-[length:var(--h1-size)].
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(
                text='<!DOCTYPE html><html><head></head><body><h1 class="text-[var(--h1-size)]">Grid</h1></body></html>'
            )
        )
    )
    out_html = build_web("Energy grid dashboard", spec, tmp_path / "web", client=fake_client)  # type: ignore[arg-type]
    html_text = out_html.read_text(encoding="utf-8")
    assert "text-[length:var(--h1-size)]" in html_text
    assert "text-[var(--h1-size)]" not in html_text

    # audit_html_dom flags small computed <h1> (< 32px) as high severity.
    small_h1 = tmp_path / "small_h1.html"
    small_h1.write_text(
        "<!DOCTYPE html><html><body><h1 style='font-size:18px;margin:0;'>Collapsed Heading</h1>"
        "<p>Readable body paragraph text for layout check.</p></body></html>",
        encoding="utf-8",
    )
    issues = asyncio.run(audit_html_dom(small_h1, "web"))
    assert any(it.severity == "high" and it.area == "Typography hierarchy" for it in issues)


def test_pdf_css_allows_section_flow_and_flags_blank_page(tmp_path: Path) -> None:
    assert "section > div" not in _PAGE_RULE_CSS
    assert "section, main, table {\n    break-inside: auto;" in _PAGE_RULE_CSS

    pdf_path = tmp_path / "blank_middle.pdf"
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 160), "Substantive executive summary copy across multiple lines of real analysis.", fontsize=12)
    p2 = doc.new_page(width=595, height=842)
    # Header + footer only -> zero body text in middle 10%..90% zone!
    p2.insert_text((72, 32), "Q4 REPORT", fontsize=9)
    p2.insert_text((72, 810), "Page 2", fontsize=9)
    doc.save(str(pdf_path))
    doc.close()

    issues = audit_pdf_pages(pdf_path)
    assert len(issues) == 1
    assert issues[0].severity == "high"
    assert "page 2" in issues[0].area.lower()


def test_fallback_cache_key_brief_hash_and_quota_ttl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_mod._EXHAUSTED_DAILY_MODELS.clear()
    now = [1000.0]
    monkeypatch.setattr(base_mod.time, "monotonic", lambda: now[0])

    # Daily exhaustion flag expires after DAILY_QUOTA_COOLDOWN_SECONDS (60 minutes).
    base_mod._EXHAUSTED_DAILY_MODELS["gemini-primary"] = 1000.0
    assert base_mod._is_model_daily_exhausted("gemini-primary") is True
    now[0] = 1000.0 + base_mod.DAILY_QUOTA_COOLDOWN_SECONDS + 1.0
    assert base_mod._is_model_daily_exhausted("gemini-primary") is False

    # Setup cached refs and test fallback + brief-hash cache behavior.
    cache_root = tmp_path / "cache"
    monkeypatch.setattr(cache_mod.settings, "CACHE_DIR", cache_root)
    entry_dir = cache_mod.get_cache_dir("web", "Acoustic architecture", cache_dir=cache_root)
    entry_dir.mkdir(parents=True, exist_ok=True)
    shot = entry_dir / "ref.png"
    Image.new("RGB", (320, 200), "#F6F5F1").save(shot)
    cache_mod.save_cached_refs(
        "web",
        "Acoustic architecture",
        [ExtractedStyles(url="https://godly.website/website/acoustic", screenshot_paths=[shot.name])],
        cache_dir=cache_root,
    )

    monkeypatch.setattr(base_mod.settings, "GEMINI_MODEL", "gemini-primary")
    monkeypatch.setattr(base_mod.settings, "GEMINI_FALLBACK_MODEL", "gemini-fallback")

    call_log: list[str] = []

    class _QuotaModels:
        def __init__(self) -> None:
            self.primary_ok = False

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            call_log.append(model)
            if model == "gemini-primary" and not self.primary_ok:
                raise RuntimeError("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier retryDelay: 3600s")
            accent = "#0B5D4E" if model == "gemini-primary" else "#8A4F2B"
            return SimpleNamespace(text=_spec(niche="Acoustic architecture", accent=accent).model_dump_json())

    models = _QuotaModels()
    fake_client = SimpleNamespace(models=models)

    # 1. Primary daily quota fails -> fallback answers and saves fallback-flagged cache + actual model cache.
    _, spec_fb = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "web",
            "Acoustic architecture",
            user_prompt="Brief Alpha",
            use_cache=True,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert spec_fb.is_fallback is True
    assert spec_fb.synthesized_by_model == "gemini-fallback"
    assert call_log == ["gemini-primary", "gemini-fallback"]

    # 2. Same brief while primary is still cooling down -> hits fallback cache cleanly (0 Gemini calls).
    _, spec_cached_fb = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "web",
            "Acoustic architecture",
            user_prompt="Brief Alpha",
            use_cache=True,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert spec_cached_fb.synthesized_by_model == "gemini-fallback"
    assert len(call_log) == 2

    # 3. Different brief misses due to brief hash in cache key.
    _, _ = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "web",
            "Acoustic architecture",
            user_prompt="Brief Beta",
            use_cache=True,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert call_log[2] == "gemini-fallback"  # skipped exhausted primary automatically

    # 4. Primary quota expires (60+ mins) -> Brief Alpha auto-rebuilds using restored primary!
    now[0] += base_mod.DAILY_QUOTA_COOLDOWN_SECONDS + 5.0
    models.primary_ok = True
    _, spec_restored = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "web",
            "Acoustic architecture",
            user_prompt="Brief Alpha",
            use_cache=True,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert spec_restored.is_fallback is False
    assert spec_restored.synthesized_by_model == "gemini-primary"
    assert call_log[-1] == "gemini-primary"
    base_mod._EXHAUSTED_DAILY_MODELS.clear()


def test_dropped_connection_retries_bounded_max_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base_mod.time, "sleep", lambda _: None)
    monkeypatch.setattr(base_mod.settings, "GEMINI_FALLBACK_MODEL", "gemini-fb")

    attempts: list[str] = []

    class _DisconnectModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            attempts.append(model)
            if model == "gemini-primary":
                raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
            return SimpleNamespace(text="ok-after-fallback")

    resp = base_mod.generate_content_with_retry(
        SimpleNamespace(models=_DisconnectModels()),  # type: ignore[arg-type]
        model="gemini-primary",
        contents="hello",
        config=base_mod.types.GenerateContentConfig(temperature=0.1),
        max_retries=5,  # connection drops must still cap retries to max 2 (1 initial + 2 retries = 3 calls)
        base_delay=0.01,
    )
    assert resp.text == "ok-after-fallback"
    assert attempts == ["gemini-primary", "gemini-primary", "gemini-primary", "gemini-fb"]


def test_pinterest_regex_and_broken_reference_rejection() -> None:
    noisy_html = """
    background-image: url(https://i.pinimg.com/originals/11/22/33/clean_pin.webp);
    data-json={"img":"https://i.pinimg.com/736x/44/55/66/second.jpg"}
    not-image="https://i.pinimg.com/736x/99/88/77/page.html"
    """
    _, candidates = capture_mod._extract_pinterest_image_candidates(noisy_html, "https://www.pinterest.com/pin/1/")
    assert candidates == [
        "https://i.pinimg.com/originals/11/22/33/clean_pin.webp",
        "https://i.pinimg.com/736x/44/55/66/second.jpg",
    ]

    assert search_mod._is_filtered_reference("https://godly.website/robots.txt", "robots") is True
    assert search_mod._is_filtered_reference("https://godly.website/sitemap.xml", "sitemap") is True
    assert search_mod._is_filtered_reference("https://themeforest.net/search/luxury+dining", "Search") is True
    assert search_mod._is_filtered_reference("https://godly.website/website/linear", "Just a moment...") is True
    assert search_mod._is_filtered_reference("https://godly.website/website/linear", "Access Denied") is True

    assert (
        capture_mod.is_broken_web_capture(
            url="https://godly.website/robots.txt",
            final_url="https://godly.website/robots.txt",
            status_code=200,
            content_type="text/plain",
            title="robots.txt",
            body_text_len=200,
            body_text_sample="User-agent: *",
        )
        is not None
    )
    assert (
        capture_mod.is_broken_web_capture(
            url="https://themeforest.net/item/x",
            final_url="https://themeforest.net/item/x",
            status_code=403,
            content_type="text/html",
            title="Just a moment...",
            body_text_len=120,
            body_text_sample="Checking your browser before accessing",
        )
        is not None
    )
    assert (
        capture_mod.is_broken_web_capture(
            url="https://godly.website/website/linear",
            final_url="https://godly.website/website/linear",
            status_code=200,
            content_type="text/html; charset=utf-8",
            title="Linear — Plan and build products",
            body_text_len=480,
            body_text_sample="Linear streamlines issues, projects, and product roadmaps.",
        )
        is None
    )


def test_best_round_retention_and_non_hospitality_hygiene(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. SaaS/Energy prompts stay domain-neutral without restaurant-only anti-slop phrasing.
    saas_spec = _spec(niche="Enterprise observability SaaS")
    saas_synth = _build_synthesis_prompt("Enterprise observability SaaS", "web", "Telemetry console", [])
    saas_web = _build_web_prompt("Build a cloud telemetry dashboard", saas_spec, "", None)
    for blocked in ("& Ember", "Menu Table 07", "dietary", "Featured Tasting Highlight"):
        assert blocked not in saas_synth
        assert blocked not in saas_web

    # Hospitality niches keep tailored food/restaurant examples.
    bistro_web = _build_web_prompt("Seasonal tasting menu", _spec(niche="French bistro"), "", None)
    assert "Menu Table 07" in bistro_web

    # 2. Pipeline keeps Round 1 when Round 2 scores lower (does not blindly overwrite disk/report with Round 2).
    ref_png = tmp_path / "ref.png"
    Image.new("RGB", (640, 360), "#F6F5F1").save(ref_png)
    monkeypatch.setattr(
        pipeline_mod,
        "find_niche_references",
        lambda **kwargs: [{"url": "https://example.com", "title": "Example"}],
    )

    async def fake_capture(urls, target_format, out_dir):
        return [ExtractedStyles(url="https://example.com", title="Example", screenshot_paths=[str(ref_png)])]

    monkeypatch.setattr(pipeline_mod, "capture_references", fake_capture)

    r1_html = "<!DOCTYPE html><html><body><main><h1>ROUND ONE WINNER</h1><p>High-craft editorial energy analysis.</p></main></body></html>"
    r1_critique = CritiqueResult(score=7, passed=False, slop_detected=[], issues=[], summary="Round 1 solid 7.").model_dump_json()
    r2_html = "<!DOCTYPE html><html><body><main><h1>ROUND TWO REGRESSION</h1><p>Worse layout.</p></main></body></html>"
    r2_critique = CritiqueResult(score=5, passed=False, slop_detected=["weak layout"], issues=[], summary="Round 2 regressed.").model_dump_json()

    responses = [saas_spec.model_dump_json(), r1_html, r1_critique, r2_html, r2_critique]
    fake_client = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(text=responses.pop(0)))
    )

    run_dir = tmp_path / "best_round_run"
    report = asyncio.run(
        pipeline_mod.run_build_pipeline(
            target_format="web",
            niche="Enterprise observability SaaS",
            user_prompt="Telemetry console",
            max_rounds=2,
            use_cache=False,
            out_dir=run_dir,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert report["selected_round"] == 1
    assert report["final_score"] == 7
    on_disk = (run_dir / "index.html").read_text(encoding="utf-8")
    assert "ROUND ONE WINNER" in on_disk
    assert "ROUND TWO REGRESSION" not in on_disk


def test_critic_receives_all_slides_without_three_image_cap_and_mcp_tool_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 5-slide PPTX renders all 5 slides and critic receives all 5 images without capping at 3.
    pptx_file = tmp_path / "five_slides.pptx"
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    for i in range(1, 6):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        tb = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(1.5))
        tb.text_frame.text = f"Slide {i} Narrative"
    prs.save(str(pptx_file))

    monkeypatch.setattr("refcraft.critic.shutil.which", lambda _: None)
    slide_pngs = asyncio.run(critic_mod.render_artifact_to_pngs(pptx_file, "ppt", tmp_path / "ppt_previews"))
    assert len(slide_pngs) == 5

    captured_contents: list[Any] = []

    def _capture_critic(*, model: str, contents: Any, config: Any) -> SimpleNamespace:
        captured_contents.extend(contents)
        return SimpleNamespace(
            text=CritiqueResult(score=9, passed=True, slop_detected=[], issues=[], summary="All 5 slides reviewed.").model_dump_json()
        )

    res = critic_mod.critique_output(
        slide_pngs,
        [],
        _spec(target_format="ppt"),
        "5-slide deck",
        client=SimpleNamespace(models=SimpleNamespace(generate_content=_capture_critic)),  # type: ignore[arg-type]
    )
    assert res.passed is True
    assert len(captured_contents) == 6  # 1 prompt + all 5 slide PNGs

    # MCP handlers wrap failures in ToolError concisely.
    with pytest.raises(mcp_server.ToolError, match="Unsupported target_format"):
        asyncio.run(mcp_server.refcraft_build("invalid-fmt", "saas", "Build page"))
