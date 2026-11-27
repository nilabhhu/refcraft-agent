"""Tests for live/local URL auditing (React/Vite/Next.js) via audit_live_site, CLI, and MCP."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from typer.testing import CliRunner

from refcraft import mcp_server, pipeline
from refcraft.cli import app
from refcraft.schemas import ColorPalette, CritiqueIssue, CritiqueResult, DesignSpec, TypographySpec


def _sample_spec() -> DesignSpec:
    return DesignSpec(
        niche="Precision robotics telemetry app",
        target_format="web",
        reference_urls=["https://godly.website/website/linear"],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink="#141413",
            muted="#5F5B52",
            accent="#C8461E",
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
        section_cadence=["hero", "metrics", "showcase", "footer"],
        anti_slop_rules=["No boxy CRUD card grids", "No bordered filter button rows"],
    )


class _FakePage:
    def __init__(self, viewport: dict[str, int], *, overflow: bool = False) -> None:
        self.viewport = viewport
        self.overflow = overflow
        self.url = "http://localhost:5173/"

    async def goto(self, url: str, wait_until: str = "networkidle", timeout: int = 15000) -> None:
        self.url = url

    async def wait_for_load_state(self, state: str, timeout: int = 5000) -> None:
        return None

    async def wait_for_timeout(self, ms: int) -> None:
        return None

    async def screenshot(self, *, path: str, full_page: bool = False, animations: str = "disabled") -> None:
        Image.new("RGB", (self.viewport["width"], self.viewport["height"]), "#F6F5F1").save(path)

    async def content(self) -> str:
        return "<!doctype html><html><head><title>App</title></head><body><main><h1>Telemetry</h1><p>Clean editorial copy with varied rhythm.</p></main></body></html>"

    async def evaluate(self, script: str) -> Any:
        if "Promise.race" in script:
            return None
        if "maxBoxedCards" in script:
            return {"maxBoxedCards": 0, "maxBoxedFilterButtons": 0}
        width = self.viewport["width"]
        return {
            "scrollWidth": width + (120 if self.overflow else 0),
            "clientWidth": width,
            "textLen": 240,
            "brokenImgs": 0,
        }


class _FakeContext:
    def __init__(self, viewport: dict[str, int], *, overflow: bool = False) -> None:
        self._page = _FakePage(viewport, overflow=overflow)

    async def new_page(self) -> _FakePage:
        return self._page

    async def close(self) -> None:
        return None


class _FakeBrowser:
    def __init__(self, *, overflow: bool = False) -> None:
        self._overflow = overflow

    async def new_context(self, *, viewport: dict[str, int], device_scale_factor: int = 1) -> _FakeContext:
        return _FakeContext(viewport, overflow=self._overflow)

    async def close(self) -> None:
        return None


def _make_fake_playwright(*, overflow: bool = False) -> Any:
    class _FakePWManager:
        async def __aenter__(self) -> SimpleNamespace:
            return SimpleNamespace(chromium=SimpleNamespace(launch=self._launch))

        async def _launch(self, headless: bool = True) -> _FakeBrowser:
            return _FakeBrowser(overflow=overflow)

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

    return _FakePWManager


def test_audit_live_site_returns_report_and_handles_pass_and_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _sample_spec()
    spec_path = tmp_path / "design_spec.json"
    spec_path.write_text(spec.model_dump_json(indent=2), encoding="utf-8")

    ref_dir = tmp_path / "refs"
    ref_dir.mkdir()
    Image.new("RGB", (640, 360), "#ECEAE3").save(ref_dir / "ref_1.png")

    monkeypatch.setattr(pipeline, "async_playwright", _make_fake_playwright(overflow=False))

    passing_critique = CritiqueResult(
        score=9,
        passed=True,
        clone_risk_score=1,
        clone_flags=[],
        slop_detected=[],
        issues=[],
        summary="Clean editorial layout aligned with DesignSpec.",
    )
    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(text=passing_critique.model_dump_json())
        )
    )

    out_pass = tmp_path / "audit_pass"
    report = asyncio.run(
        pipeline.audit_live_site(
            "http://localhost:5173",
            spec_path,
            out_pass,
            ref_dir=ref_dir,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert report["final_score"] == 9
    assert report["clone_risk_score"] == 1
    assert report["passed"] is True
    assert report["issues"] == []
    assert (out_pass / "desktop.png").is_file()
    assert (out_pass / "mobile.png").is_file()
    assert (out_pass / "audit_report.json").is_file()
    saved = json.loads((out_pass / "audit_report.json").read_text(encoding="utf-8"))
    assert saved["final_score"] == 9

    # Overflow triggers deterministic high issue, capping final_score <= 6 and passed=False.
    monkeypatch.setattr(pipeline, "async_playwright", _make_fake_playwright(overflow=True))
    out_fail = tmp_path / "audit_fail"
    failed_report = asyncio.run(
        pipeline.audit_live_site(
            "http://localhost:5173",
            spec_path,
            out_fail,
            ref_dir=ref_dir,
            client=fake_client,  # type: ignore[arg-type]
        )
    )
    assert failed_report["passed"] is False
    assert failed_report["final_score"] <= 6
    assert any("Horizontal overflow" in it["problem"] for it in failed_report["issues"])


def test_mcp_refcraft_audit_site_and_cli_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec_path = tmp_path / "design_spec.json"
    spec_path.write_text(_sample_spec().model_dump_json(), encoding="utf-8")

    expected_payload = {
        "url": "http://localhost:5173",
        "spec_path": str(spec_path),
        "audit_report_path": str(tmp_path / "out" / "audit_report.json"),
        "final_score": 8,
        "clone_risk_score": 2,
        "clone_flags": [],
        "passed": True,
        "slop_detected": [],
        "issues": [
            CritiqueIssue(
                severity="low",
                area="Spacing",
                problem="Minor padding tighten suggestion.",
                exact_fix="Add 8px bottom margin to footer.",
            ).model_dump()
        ],
        "summary": "Strong editorial craft.",
        "screenshot_paths": ["desktop.png", "mobile.png"],
    }

    async def _fake_audit_live_site(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["url"] == "http://localhost:5173"
        assert kwargs["spec_path"] == spec_path.resolve()
        return expected_payload

    monkeypatch.setattr(mcp_server, "audit_live_site", _fake_audit_live_site)
    monkeypatch.setenv("REFCRAFT_ALLOW_LOCAL_REFS", "0")
    monkeypatch.setattr(mcp_server.settings, "REFCRAFT_ALLOW_LOCAL_REFS", False)
    with pytest.raises(mcp_server.RefCraftToolError, match="blocked in MCP mode"):
        asyncio.run(
            mcp_server.refcraft_audit_site(
                url="http://localhost:5173",
                spec_path=str(spec_path),
                out_dir=str(tmp_path / "out"),
            )
        )

    monkeypatch.setenv("REFCRAFT_ALLOW_LOCAL_REFS", "1")
    result = asyncio.run(
        mcp_server.refcraft_audit_site(
            url="http://localhost:5173",
            spec_path=str(spec_path),
            out_dir=str(tmp_path / "out"),
        )
    )
    assert result["final_score"] == 8
    assert result["clone_risk_score"] == 2
    assert result["passed"] is True
    assert len(result["issues"]) == 1

    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert "refcraft_audit_site" in {t.name for t in tools}

    runner = CliRunner()
    help_res = runner.invoke(app, ["audit-url", "--help"])
    assert help_res.exit_code == 0
    assert "--url" in help_res.stdout
    assert "--spec" in help_res.stdout
