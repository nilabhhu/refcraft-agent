"""Tests for Pinterest visual reference capture and the Google Flow scroll-frame canvas engine."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from typer.testing import CliRunner

from refcraft.builders.web_builder import build_web, inject_scroll_bands_into_html
from refcraft.capture import _capture_pinterest_pin, _fetch_public_with_ssrf_redirects
from refcraft.cli import app
from refcraft.config import Settings
from refcraft.mcp_server import refcraft_prepare_scroll_frames
from refcraft.schemas import ColorPalette, DesignSpec, TypographySpec
from refcraft.scroll_frames import extract_scroll_band, generate_flow_prompts, parse_scroll_video_spec
from refcraft.search import find_niche_references, is_pinterest_url


def _make_spec() -> DesignSpec:
    return DesignSpec(
        niche="Architectural acoustic studio",
        target_format="web",
        reference_urls=["https://www.pinterest.com/pin/123456789/"],
        palette=ColorPalette(
            bg="#F4F2ED",
            surface="#FFFFFF",
            surface_alt="#E9E5DC",
            ink="#171614",
            muted="#5F5B53",
            accent="#B84A27",
            accent_ink="#FFFFFF",
            border="#D8D2C5",
        ),
        typography=TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.5rem, 5vw, 4.25rem)",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="8px",
        shadow_style="1px solid hairline border, flat tonal elevation",
        section_cadence=["hero", "acoustics", "materials", "footer"],
        anti_slop_rules=["No purple gradients", "No emoji card grids"],
    )


def _png_bytes(color: tuple[int, int, int] = (184, 74, 39)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 48), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_pinterest_url_matching_and_search_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_pinterest_url("https://www.pinterest.com/pin/987654321/") is True
    assert is_pinterest_url("https://in.pinterest.com/pin/1122334455/") is True
    assert is_pinterest_url("https://pin.it/abc123") is True
    assert is_pinterest_url("https://example.com/design") is False

    fake_results = [
        {"url": "https://www.pinterest.com/pin/555111222/", "title": "Warm acoustic wood studio pin"},
        {"url": "https://godly.website/website/acoustic-studio", "title": "Editorial Acoustic Studio"},
        {"url": "https://land-book.com/websites/studio-two", "title": "Studio Two"},
    ]
    monkeypatch.setattr("refcraft.search._search_ddgs", lambda query, max_results: fake_results)
    cfg = Settings(TAVILY_API_KEY="", SERPER_API_KEY="")

    with_pin = find_niche_references(
        "acoustic studio",
        "web",
        count=3,
        include_pinterest=True,
        active_settings=cfg,
    )
    assert [r["url"] for r in with_pin] == [
        "https://godly.website/website/acoustic-studio",
        "https://land-book.com/websites/studio-two",
        "https://www.pinterest.com/pin/555111222/",
    ]

    without_pin = find_niche_references(
        "acoustic studio",
        "web",
        count=2,
        include_pinterest=False,
        active_settings=cfg,
    )
    assert [r["url"] for r in without_pin] == [
        "https://godly.website/website/acoustic-studio",
        "https://land-book.com/websites/studio-two",
    ]

    custom = find_niche_references(
        "acoustic studio",
        "web",
        count=1,
        custom_urls=["https://www.pinterest.com/pin/987654321/"],
        include_pinterest=False,
        active_settings=cfg,
    )
    assert [r["url"] for r in custom] == ["https://www.pinterest.com/pin/987654321/"]


def test_capture_pinterest_pin_extracts_highest_res_and_blocks_ssrf(tmp_path: Path) -> None:
    sample_png = _png_bytes((184, 74, 39))
    pin_html = """<!doctype html>
<html>
  <head>
    <meta property="og:title" content="Limestone & Cedar Studio" />
    <meta property="og:image" content="https://i.pinimg.com/736x/aa/bb/cc/aabbcc.jpg" />
    <script type="application/ld+json">
      {"@type": "ImageObject", "contentUrl": "https://i.pinimg.com/originals/aa/bb/cc/aabbcc_orig.png"}
    </script>
  </head>
  <body><img src="https://i.pinimg.com/564x/aa/bb/cc/aabbcc.jpg" /></body>
</html>"""

    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == "https://www.pinterest.com/pin/123456789/":
            return httpx.Response(200, text=pin_html, headers={"content-type": "text/html"})
        if url == "https://i.pinimg.com/originals/aa/bb/cc/aabbcc_orig.png":
            return httpx.Response(200, content=sample_png, headers={"content-type": "image/png"})
        if url == "https://www.pinterest.com/pin/redirect-ssrf/":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/internal"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    async def _run() -> tuple[object, bool]:
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            extracted = await _capture_pinterest_pin(
                "https://www.pinterest.com/pin/123456789/",
                tmp_path,
                http_client=client,
            )
            ssrf_blocked = False
            try:
                await _fetch_public_with_ssrf_redirects(
                    client,
                    "https://www.pinterest.com/pin/redirect-ssrf/",
                )
            except ValueError:
                ssrf_blocked = True
            return extracted, ssrf_blocked

    extracted, ssrf_blocked = asyncio.run(_run())
    assert extracted is not None
    assert extracted.title == "Limestone & Cedar Studio"
    assert extracted.layout_summary == "Autonomous Pinterest visual moodboard reference"
    assert "https://i.pinimg.com/originals/aa/bb/cc/aabbcc_orig.png" in requested_urls
    assert extracted.colors_hex, "Expected sampled hex palette from Pinterest PNG"
    assert (tmp_path / extracted.screenshot_paths[0]).is_file()
    assert ssrf_blocked is True
    assert "http://127.0.0.1:8080/internal" not in requested_urls


def test_generate_flow_prompts_and_parse_spec(tmp_path: Path) -> None:
    spec = _make_spec()
    out_file = generate_flow_prompts(
        "Architectural timber diffuser wall with warm grazing light",
        spec,
        tmp_path,
        band_count=3,
    )
    assert out_file.is_file()
    text = out_file.read_text(encoding="utf-8")
    assert "## Band 01" in text
    assert "## Band 02" in text
    assert "## Band 03" in text
    assert spec.palette.bg in text
    assert spec.palette.accent in text
    assert "zero text, zero titles, zero watermarks" in text
    assert "refcraft slice-video" in text

    band_id, label, title, caption, path = parse_scroll_video_spec(
        "02 / DETAIL|Joinery Reveal|Close inspection of mortised cedar slats|clips/band_02.mp4",
        2,
    )
    assert band_id == "band-02"
    assert label == "02 / DETAIL"
    assert title == "Joinery Reveal"
    assert "cedar slats" in caption
    assert path == Path("clips/band_02.mp4")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg binary not available on PATH")
def test_extract_scroll_band_and_cli_slice_and_mcp(tmp_path: Path) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin is not None

    sample_mp4 = tmp_path / "synthetic_flow.mp4"
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x180:rate=12",
            "-pix_fmt",
            "yuv420p",
            str(sample_mp4),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not sample_mp4.is_file():
        pytest.skip(f"ffmpeg could not encode synthetic MP4 in this environment: {proc.stderr[:200]}")

    out_pack = tmp_path / "pack"
    manifest = extract_scroll_band(
        video_path=sample_mp4,
        band_id="band_01",
        label="01 / SIGNATURE HERO",
        title="Orbital Acoustic Reveal",
        caption="Scroll to inspect baffle geometry.",
        out_dir=out_pack,
        fps=8,
        max_frames=10,
        max_width=320,
    )
    assert manifest["band_id"] == "band-01"
    assert 1 <= manifest["frame_count"] <= 10
    assert manifest["width"] == 320
    assert manifest["height"] == 180
    assert (out_pack / manifest["frames"][0]).is_file()
    assert (out_pack / "frames" / manifest["band_id"] / "manifest.json").is_file()

    cli_out = tmp_path / "cli_pack"
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "slice-video",
            "--video",
            str(sample_mp4),
            "--out",
            str(cli_out),
            "--label",
            "01 / CLI TEST",
            "--title",
            "CLI Frame Pack",
            "--fps",
            "6",
            "--max-frames",
            "6",
        ],
    )
    assert res.exit_code == 0, res.output
    assert (cli_out / "frames" / "band-01" / "manifest.json").is_file()

    # MCP path guard rejects escapes outside PROJECT_ROOT when REFCRAFT_ALLOW_LOCAL_REFS is unset.
    with pytest.raises(ValueError, match="blocked in MCP mode"):
        asyncio.run(refcraft_prepare_scroll_frames(video_path=str(sample_mp4), out_dir=str(tmp_path)))


def test_build_web_with_scroll_bands_and_reduced_motion(tmp_path: Path) -> None:
    spec = _make_spec()
    mock_html = """<!DOCTYPE html>
<html lang="en">
<head><title>Acoustic Studio</title></head>
<body>
  <section id="hero"><h1>Acoustic Craft</h1></section>
  <!-- REFCRAFT_SCROLL_BAND_1 -->
  <section id="metrics"><h2>NRC 0.95 Measurement</h2></section>
  <footer>Built with RefCraft</footer>
</body>
</html>"""

    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(text=mock_html)
        )
    )

    # Create a tiny dummy frame inside a separate base_dir to also exercise asset staging.
    staged_dir = tmp_path / "staged"
    (staged_dir / "frames" / "band_01").mkdir(parents=True)
    (staged_dir / "frames" / "band_01" / "frame_0001.webp").write_bytes(b"RIFFdemoWEBP")

    band = {
        "band_id": "band_01",
        "label": "01 / SIGNATURE HERO",
        "title": "Orbital Reveal",
        "caption": "Scrub across the full acoustic baffle.",
        "frames": ["frames/band_01/frame_0001.webp"],
        "base_dir": str(staged_dir),
    }

    web_out = tmp_path / "web_out"
    html_path = build_web(
        "Design an acoustic engineering showcase",
        spec,
        web_out,
        client=fake_client,  # type: ignore[arg-type]
        scroll_bands=[band],
    )
    rendered = html_path.read_text(encoding="utf-8")
    assert "<canvas" in rendered
    assert "Auto Loop" in rendered
    assert "SCROLL TO EXPLORE" in rendered
    assert "@media (prefers-reduced-motion: reduce)" in rendered
    assert "rc-scroll-progress-bar" in rendered
    assert "frames/band-01/frame_0001.webp" in rendered
    assert (web_out / "frames" / "band-01" / "frame_0001.webp").is_file()

    # Fallback interleaving when markers are omitted, plus max-4 enforcement.
    no_marker_html = "<!doctype html><html><head></head><body><section>One</section><section>Two</section></body></html>"
    multi = inject_scroll_bands_into_html(
        no_marker_html,
        [
            {"band_id": "b1", "label": "01 / A", "title": "One", "caption": "Cap 1", "frames": ["f1.webp"]},
            {"band_id": "b2", "label": "02 / B", "title": "Two", "caption": "Cap 2", "frames": ["f2.webp"]},
        ],
    )
    assert multi.count('class="rc-scroll-band"') == 2

    with pytest.raises(ValueError, match="at most 4"):
        inject_scroll_bands_into_html(
            no_marker_html,
            [{"band_id": f"b{i}", "frames": []} for i in range(5)],
        )
