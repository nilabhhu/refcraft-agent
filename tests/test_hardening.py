"""Tests for RefCraft Free-Tier resilience, async offloading, ADB opt-in, and privacy/MCP guards."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from PIL import Image

from refcraft import critic as critic_mod
from refcraft.critic import critique_output
from refcraft import mcp_server
from refcraft import pipeline as pipeline_mod
from refcraft.builders import base as base_mod
from refcraft.builders.base import generate_content_with_retry, redact_sensitive_text
from refcraft.schemas import (
    ColorPalette,
    CritiqueIssue,
    CritiqueResult,
    DesignSpec,
    ExtractedStyles,
    TypographySpec,
)


def _sample_spec(target_format: str = "web") -> DesignSpec:
    return DesignSpec(
        niche="Developer API platform",
        target_format=target_format,  # type: ignore[arg-type]
        reference_urls=["https://example.com"],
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
            h1_size="3rem",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="6px",
        shadow_style="1px solid hairline border, flat elevation",
        section_cadence=["hero", "metrics", "footer"],
        anti_slop_rules=["No purple gradients"],
        synthesis_notes="Restrained stone surface.",
    )


def test_redact_sensitive_text_scrubs_secrets_and_user_paths() -> None:
    fake_google = "AI" + "zaSyDemoTestKey1234567890ABCDEF"
    fake_tavily = "tv" + "ly-dev-demoSecretToken98765"
    fake_sk = "sk-" + "proj-demoSecretValue1234567890"
    fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    fake_user_path = "C:\\" + "Users\\demo_person\\Documents\\private.pdf"

    raw = (
        f"Build page using {fake_google}, {fake_tavily}, {fake_sk}, "
        f"header '{fake_bearer}', and read {fake_user_path} for PulseKit."
    )
    cleaned = redact_sensitive_text(raw)

    assert fake_google not in cleaned
    assert fake_tavily not in cleaned
    assert fake_sk not in cleaned
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned
    assert "demo_person" not in cleaned
    assert "[REDACTED_GOOGLE_KEY]" in cleaned
    assert "[REDACTED_TAVILY_KEY]" in cleaned
    assert "[REDACTED_API_KEY]" in cleaned
    assert "Bearer [REDACTED_TOKEN]" in cleaned
    assert "[REDACTED_USER_PATH]" in cleaned
    assert "PulseKit" in cleaned


def test_generate_content_with_retry_handles_429_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr(base_mod.time, "sleep", lambda sec: sleep_calls.append(sec))

    class _RateLimitModels:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.calls.append(model)
            if model == "gemini-4-argon":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: Free tier quota exceeded")
            if len(self.calls) == 3:
                raise RuntimeError("503 UNAVAILABLE: temporary overload")
            return SimpleNamespace(text='{"ok": true}')

    client = SimpleNamespace(models=_RateLimitModels())
    resp = generate_content_with_retry(
        client,  # type: ignore[arg-type]
        model="gemini-4-argon",
        contents="audit",
        config=types.GenerateContentConfig(temperature=0.2),
        fallback_model="gemini-4-hydrogen",
        max_retries=1,
        base_delay=0.05,
    )

    assert resp.text == '{"ok": true}'
    assert client.models.calls == [
        "gemini-4-argon",
        "gemini-4-argon",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen",
    ]
    assert len(sleep_calls) == 2

    class _ZeroQuotaModels:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.calls.append(model)
            if model == "gemini-4-argon":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: limit: 0 on FreeTier")
            return SimpleNamespace(text='{"ok": true}')

    sleep_calls.clear()
    zero_client = SimpleNamespace(models=_ZeroQuotaModels())
    zero_resp = generate_content_with_retry(
        zero_client,  # type: ignore[arg-type]
        model="gemini-4-argon",
        contents="audit",
        config=types.GenerateContentConfig(temperature=0.2),
        max_retries=2,
        base_delay=0.5,
    )
    assert zero_resp.text == '{"ok": true}'
    assert zero_client.models.calls == ["gemini-4-argon", "gemini-4-hydrogen"]
    assert sleep_calls == []

    class _OverloadedHydrogenModels:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.calls.append(model)
            if model == "gemini-4-hydrogen":
                raise RuntimeError("503 UNAVAILABLE: high demand")
            return SimpleNamespace(text='{"fallback": "lite"}')

    lite_client = SimpleNamespace(models=_OverloadedHydrogenModels())
    lite_resp = generate_content_with_retry(
        lite_client,  # type: ignore[arg-type]
        model="gemini-4-hydrogen",
        contents="build",
        config=types.GenerateContentConfig(temperature=0.3),
        max_retries=1,
        base_delay=0.01,
    )
    assert lite_resp.text == '{"fallback": "lite"}'
    assert lite_client.models.calls == ["gemini-4-hydrogen", "gemini-4-hydrogen", "gemini-3.5-flash-lite"]

    class _BadRequestModels:
        def __init__(self) -> None:
            self.calls = 0

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.calls += 1
            raise ValueError("400 INVALID_ARGUMENT: malformed schema")

    bad_client = SimpleNamespace(models=_BadRequestModels())
    with pytest.raises(ValueError, match="INVALID_ARGUMENT"):
        generate_content_with_retry(
            bad_client,  # type: ignore[arg-type]
            model="gemini-4-argon",
            contents="audit",
            config=types.GenerateContentConfig(temperature=0.2),
            fallback_model="gemini-4-hydrogen",
            max_retries=2,
            base_delay=0.01,
        )
    assert bad_client.models.calls == 1


def test_critique_output_falls_back_to_hydrogen_when_argon_hits_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(base_mod.time, "sleep", lambda _: None)
    preview_png = tmp_path / "preview.png"
    Image.new("RGB", (320, 200), "#F6F5F1").save(preview_png)

    critique_json = CritiqueResult(
        score=9,
        passed=True,
        slop_detected=[],
        issues=[],
        summary="Clean hierarchy.",
    ).model_dump_json()

    class _FallbackModels:
        def __init__(self) -> None:
            self.models_tried: list[str] = []

        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            self.models_tried.append(model)
            if "argon" in model:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return SimpleNamespace(text=critique_json)

    fake_client = SimpleNamespace(models=_FallbackModels())
    monkeypatch.setattr(critic_mod.settings, "GEMINI_CRITIC_MODEL", "gemini-4-argon")
    monkeypatch.setattr(base_mod.settings, "GEMINI_MODEL", "gemini-4-hydrogen")

    res = critique_output(
        [preview_png],
        [],
        _sample_spec("web"),
        "Build dashboard",
        client=fake_client,  # type: ignore[arg-type]
    )
    assert res.passed is True
    assert res.score == 9
    assert "gemini-4-argon" in fake_client.models.models_tried
    assert fake_client.models.models_tried[-1] == "gemini-4-hydrogen"


def test_pipeline_adb_opt_in_and_partial_round_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adb_calls: list[Path] = []
    ref_png = tmp_path / "ref.png"
    Image.new("RGB", (390, 844), "#F6F5F1").save(ref_png)
    spec_apk = _sample_spec("apk")

    monkeypatch.setattr(
        pipeline_mod,
        "find_niche_references",
        lambda **kwargs: [{"url": "https://example.com", "title": "Example"}],
    )

    async def fake_capture(urls, target_format, out_dir):
        return [ExtractedStyles(url="https://example.com", screenshot_paths=[str(ref_png)])]

    def fake_adb(out_dir: Path) -> ExtractedStyles:
        adb_calls.append(out_dir)
        return ExtractedStyles(url="adb://emulator-5554", screenshot_paths=[str(ref_png)])

    monkeypatch.setattr(pipeline_mod, "capture_references", fake_capture)
    monkeypatch.setattr(pipeline_mod, "capture_local_apk_screen", fake_adb)

    class _SpecClient:
        def __init__(self, json_text: str) -> None:
            self.models = SimpleNamespace(
                generate_content=lambda **kwargs: SimpleNamespace(text=json_text)
            )

    refs_default, _ = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "apk",
            "wallet ui",
            use_cache=False,
            out_dir=tmp_path / "no_adb",
            client=_SpecClient(spec_apk.model_dump_json()),  # type: ignore[arg-type]
        )
    )
    assert adb_calls == []
    assert all(not r.url.startswith("adb://") for r in refs_default)

    refs_opt_in, _ = asyncio.run(
        pipeline_mod.inspect_niche_references(
            "apk",
            "wallet ui",
            use_cache=False,
            include_adb=True,
            out_dir=tmp_path / "with_adb",
            client=_SpecClient(spec_apk.model_dump_json()),  # type: ignore[arg-type]
        )
    )
    assert len(adb_calls) == 1
    assert any(r.url == "adb://emulator-5554" for r in refs_opt_in)

    spec_web = _sample_spec("web")
    r1_critique = CritiqueResult(
        score=6,
        passed=False,
        slop_detected=["needs contrast"],
        issues=[
            CritiqueIssue(
                severity="high",
                area="Hero",
                problem="Low contrast",
                exact_fix="Use var(--ink)",
            )
        ],
        summary="Round 1 needs fix.",
    ).model_dump_json()

    responses = [
        spec_web.model_dump_json(),
        "<!DOCTYPE html><html><body><h1>Round 1</h1></body></html>",
        r1_critique,
    ]

    class _RoundFailModels:
        def generate_content(self, **kwargs) -> SimpleNamespace:
            if responses:
                return SimpleNamespace(text=responses.pop(0))
            raise RuntimeError("400 unexpected fatal error on round 2")

    run_dir = tmp_path / "partial_run"
    report = asyncio.run(
        pipeline_mod.run_build_pipeline(
            "web",
            "Developer API platform",
            "Build PulseKit page",
            max_rounds=2,
            use_cache=False,
            out_dir=run_dir,
            client=SimpleNamespace(models=_RoundFailModels()),  # type: ignore[arg-type]
        )
    )
    assert report["final_score"] == 6
    assert report["passed"] is False
    assert len(report["rounds"]) == 1
    assert "warning" in report
    assert Path(report["artifact_path"]).is_file()
    assert (run_dir / "report.json").is_file()


def test_mcp_http_auth_and_local_path_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REFCRAFT_HTTP_TOKEN", "")
    monkeypatch.setattr(mcp_server.settings, "REFCRAFT_HTTP_TOKEN", "")

    with pytest.raises(ValueError, match="REFCRAFT_HTTP_TOKEN"):
        mcp_server.run_http(host="0.0.0.0", port=8765)

    monkeypatch.setenv("REFCRAFT_ALLOW_LOCAL_REFS", "0")
    monkeypatch.setattr(mcp_server.settings, "REFCRAFT_ALLOW_LOCAL_REFS", False)

    outside_pdf = tmp_path / "confidential.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4\n")

    with pytest.raises(ValueError, match="REFCRAFT_ALLOW_LOCAL_REFS"):
        asyncio.run(mcp_server.refcraft_inspect_refs("pdf", "finance", urls=[str(outside_pdf)]))

    with pytest.raises(ValueError, match="REFCRAFT_ALLOW_LOCAL_REFS"):
        asyncio.run(
            mcp_server.refcraft_build(
                "pdf", "finance", "Make brief", urls=[str(outside_pdf)]
            )
        )

    assert mcp_server._validate_mcp_urls(["https://example.com"]) == ["https://example.com"]

    monkeypatch.setenv("REFCRAFT_ALLOW_LOCAL_REFS", "1")
    assert mcp_server._validate_mcp_urls([str(outside_pdf)]) == [str(outside_pdf)]
