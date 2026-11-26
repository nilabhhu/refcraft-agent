"""Tests for RefCraft Stage 1 search, Stage 2 multimodal capture, and local caching."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pymupdf
import pytest
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt

from refcraft import search as search_mod
from refcraft.cache import get_cache_dir, load_cached_refs, save_cached_refs, slugify
from refcraft.capture import MAX_FULLPAGE_HEIGHT, capture_local_apk_screen, capture_references
from refcraft.config import PROJECT_ROOT
from refcraft.schemas import ExtractedStyles

_STRICT_HEX6_RE = re.compile(r"^#[0-9A-F]{6}$")
_STRICT_SLUG_RE = re.compile(r"^[a-z0-9-]+$")


def _resolve_captured_path(raw_path: str, out_dir: Path) -> Path:
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    in_out = out_dir / candidate
    if in_out.exists():
        return in_out
    return PROJECT_ROOT / candidate


def test_capture_references_web_example(tmp_path: Path) -> None:
    results = asyncio.run(capture_references(["https://example.com"], "web", tmp_path))

    assert len(results) >= 1
    first = results[0]
    assert isinstance(first, ExtractedStyles)
    assert first.url == "https://example.com"
    assert first.layout_summary

    viewport_rel = [p for p in first.screenshot_paths if p.endswith("viewport.png")]
    assert len(viewport_rel) == 1
    viewport_file = _resolve_captured_path(viewport_rel[0], tmp_path)
    assert viewport_file.is_file()
    assert viewport_file.stat().st_size > 0

    fullpage_rel = [p for p in first.screenshot_paths if p.endswith("fullpage.png")]
    assert len(fullpage_rel) == 1
    fullpage_file = _resolve_captured_path(fullpage_rel[0], tmp_path)
    assert fullpage_file.is_file()
    with Image.open(fullpage_file) as img:
        assert img.height <= MAX_FULLPAGE_HEIGHT

    assert len(first.colors_hex) > 0
    for hex_code in first.colors_hex:
        assert _STRICT_HEX6_RE.fullmatch(hex_code), f"Unexpected color format: {hex_code!r}"


def test_capture_references_resilient_to_bad_url(tmp_path: Path) -> None:
    results = asyncio.run(
        capture_references(
            ["https://nonexistent.invalid.refcraft.test", "https://example.com"],
            "web",
            tmp_path,
        )
    )
    assert len(results) == 1
    assert results[0].url == "https://example.com"


def test_capture_local_pdf_and_pptx(tmp_path: Path) -> None:
    pdf_path = tmp_path / "editorial_sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 96), "Editorial Monograph", fontsize=24, fontname="helv", color=(0.08, 0.08, 0.08))
    page.insert_text((72, 136), "Body copy sample", fontsize=11, fontname="helv", color=(0.85, 0.30, 0.12))
    doc.save(str(pdf_path))
    doc.close()

    pptx_path = tmp_path / "deck_sample.pptx"
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    textbox = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(2))
    run = textbox.text_frame.paragraphs[0].add_run()
    run.text = "Quarterly Product Brief"
    run.font.name = "Georgia"
    run.font.size = Pt(36)
    run.font.color.rgb = RGBColor(0x1E, 0x29, 0x3B)
    prs.save(str(pptx_path))

    pdf_refs = asyncio.run(capture_references([str(pdf_path)], "pdf", tmp_path / "pdf_out"))
    assert len(pdf_refs) == 1
    assert any(p.endswith("page_1.png") for p in pdf_refs[0].screenshot_paths)
    assert (_resolve_captured_path(pdf_refs[0].screenshot_paths[0], tmp_path / "pdf_out")).is_file()
    assert len(pdf_refs[0].fonts) >= 1
    assert len(pdf_refs[0].colors_hex) >= 1

    ppt_refs = asyncio.run(capture_references([str(pptx_path)], "ppt", tmp_path / "ppt_out"))
    assert len(ppt_refs) == 1
    assert "Georgia" in ppt_refs[0].fonts
    assert "#1E293B" in ppt_refs[0].colors_hex
    assert "13.33in x 7.50in" in ppt_refs[0].spacing_notes[0]


def test_capture_local_apk_screen_returns_none_without_adb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("refcraft.capture.shutil.which", lambda _: None)
    assert capture_local_apk_screen(tmp_path) is None


def test_cache_round_trip_and_missing_screenshot_invalidation(tmp_path: Path) -> None:
    niche = "Minimalist FinTech / Crypto & AI SaaS — 2026 Edition! " * 3
    slug = slugify(niche, max_length=64, context="web")
    assert len(slug) <= 64
    assert _STRICT_SLUG_RE.fullmatch(slug)

    entry_dir = get_cache_dir("web", niche, cache_dir=tmp_path)
    img_dir = entry_dir / "ref_01_example"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_file = img_dir / "viewport.png"
    Image.new("RGB", (64, 64), "#F8F7F4").save(img_file)

    styles = ExtractedStyles(
        url="https://example.com",
        title="Example Domain",
        screenshot_paths=["ref_01_example/viewport.png"],
        fonts=["Inter"],
        colors_hex=["#F8F7F4", "#111111"],
        border_radii=["4px"],
        spacing_notes=["container max-width: 600px"],
        layout_summary="Minimal landmark structure",
    )

    refs_json = save_cached_refs("web", niche, [styles], cache_dir=tmp_path)
    assert refs_json.is_file()
    assert refs_json.parent == entry_dir

    loaded = load_cached_refs("web", niche, cache_dir=tmp_path)
    assert loaded == [styles]

    img_file.unlink()
    assert load_cached_refs("web", niche, cache_dir=tmp_path) is None


def test_search_custom_urls_and_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("Search backend should not be called when custom_urls are provided")

    monkeypatch.setattr(search_mod, "_search_tavily", boom)
    monkeypatch.setattr(search_mod, "_search_serper", boom)
    monkeypatch.setattr(search_mod, "_search_ddgs", boom)

    custom = search_mod.find_niche_references(
        "fintech",
        "web",
        count=3,
        custom_urls=["https://example.com", "https://stripe.com/docs"],
    )
    assert custom == [
        {"url": "https://example.com/", "title": "example.com"},
        {"url": "https://stripe.com/docs", "title": "stripe.com"},
    ]

    with pytest.raises(ValueError):
        search_mod.find_niche_references("fintech", "web", custom_urls=["not-a-valid-url"])

    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("SERPER_API_KEY", "")
    monkeypatch.setattr(search_mod.settings, "TAVILY_API_KEY", "")
    monkeypatch.setattr(search_mod.settings, "SERPER_API_KEY", "")

    def fake_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
        return [
            {"url": "https://www.pinterest.com/pin/12345/", "title": "Pin board"},
            {"url": "https://www.youtube.com/watch?v=abc", "title": "Video"},
            {"url": "https://mobbin.com/login", "title": "Sign in"},
            {"url": "not a url", "title": "Broken"},
            {"url": "https://godly.website/website/mercury-app", "title": "Mercury"},
            {"url": "https://godly.website/website/duplicate-domain", "title": "Duplicate"},
            {"url": "https://land-book.com/websites/100-linear", "title": "Linear"},
            {"url": "https://lapa.ninja/post/stripe-radar/", "title": "Stripe Radar"},
        ]

    monkeypatch.setattr(search_mod, "_search_ddgs", fake_ddgs)
    filtered_editorial_only = search_mod.find_niche_references(
        "fintech dashboard",
        "web",
        count=3,
        include_pinterest=False,
    )
    assert [row["url"] for row in filtered_editorial_only] == [
        "https://godly.website/website/mercury-app",
        "https://land-book.com/websites/100-linear",
        "https://lapa.ninja/post/stripe-radar/",
    ]

    filtered_mixed = search_mod.find_niche_references("fintech dashboard", "web", count=3, include_pinterest=True)
    assert [row["url"] for row in filtered_mixed] == [
        "https://godly.website/website/mercury-app",
        "https://land-book.com/websites/100-linear",
        "https://www.pinterest.com/pin/12345/",
    ]


def test_search_provider_priority_order(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_tavily(query: str, api_key: str, max_results: int, include_domains=None):
        calls.append("tavily")
        if include_domains == ["pinterest.com"] or "site:pinterest.com/pin" in query:
            return [{"url": "https://www.pinterest.com/pin/777888999/", "title": "SaaS Pin"}]
        return [
            {"url": "https://godly.website/website/a", "title": "A"},
            {"url": "https://awwwards.com/sites/b", "title": "B"},
            {"url": "https://land-book.com/websites/c", "title": "C"},
        ]

    def fake_serper(query: str, api_key: str, max_results: int):
        calls.append("serper")
        return [{"url": "https://lapa.ninja/post/d", "title": "D"}]

    def fake_ddgs(query: str, max_results: int):
        calls.append("ddgs")
        return [{"url": "https://mobbin.com/apps/e", "title": "E"}]

    monkeypatch.setattr(search_mod, "_search_tavily", fake_tavily)
    monkeypatch.setattr(search_mod, "_search_serper", fake_serper)
    monkeypatch.setattr(search_mod, "_search_ddgs", fake_ddgs)

    monkeypatch.setattr(search_mod.settings, "TAVILY_API_KEY", "tavily-test")
    monkeypatch.setattr(search_mod.settings, "SERPER_API_KEY", "serper-test")
    res_no_pin = search_mod.find_niche_references("saas", "web", count=3, include_pinterest=False)
    assert len(res_no_pin) == 3
    assert calls == ["tavily"]

    calls.clear()
    res_tavily = search_mod.find_niche_references("saas", "web", count=3, include_pinterest=True)
    assert len(res_tavily) == 3
    assert all(provider == "tavily" for provider in calls)

    calls.clear()
    monkeypatch.setattr(search_mod.settings, "TAVILY_API_KEY", "")
    res_serper = search_mod.find_niche_references("saas", "web", count=1)
    assert len(res_serper) == 1
    assert calls == ["serper"]
