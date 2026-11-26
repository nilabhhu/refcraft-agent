"""Tests for RefCraft local Web UI dashboard and security guards."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from refcraft.dashboard import create_dashboard_app, is_loopback_host, list_runs, run_dashboard


def _seed_sample_run(output_dir: Path, run_id: str = "20261126_120000_web_test-niche") -> Path:
    run_dir = output_dir / run_id
    previews = run_dir / "round_1_previews"
    previews.mkdir(parents=True, exist_ok=True)
    (previews / "output_viewport.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (run_dir / "index.html").write_text("<html><body><h1>PulseKit</h1></body></html>", encoding="utf-8")
    (run_dir / "design_spec.json").write_text(
        json.dumps(
            {
                "target_format": "web",
                "niche": "test niche",
                "source_notes": [
                    {
                        "url": "https://example.com",
                        "dimension_borrowed": "spacing_grid",
                        "what_was_abstracted": "12-column rhythm",
                        "what_was_deliberately_changed": "Distinct typography and hue-shifted accent",
                    }
                ],
                "palette": {
                    "bg": "#F6F5F1",
                    "surface": "#FFFFFF",
                    "surface_alt": "#EFECE4",
                    "ink": "#141413",
                    "muted": "#5A5853",
                    "accent": "#C84B31",
                    "accent_ink": "#FFFFFF",
                    "border": "#D9D6CE",
                },
                "typography": {"display_font": "Space Grotesk", "body_font": "Inter", "mono_font": "JetBrains Mono"},
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "report.json").write_text(
        json.dumps(
            {
                "target_format": "web",
                "niche": "test niche",
                "final_score": 8,
                "clone_risk_score": 1,
                "clone_flags": [],
                "passed": True,
                "reference_urls": ["https://example.com"],
                "rounds": [
                    {
                        "round": 1,
                        "score": 8,
                        "clone_risk_score": 1,
                        "clone_flags": [],
                        "passed": True,
                        "summary": "Clean layout alignment.",
                        "slop_detected": [],
                        "issues": [
                            {
                                "severity": "low",
                                "area": "hero",
                                "problem": "Minor margin tweak",
                                "exact_fix": "Add margin-top: 1rem",
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return run_dir


def test_dashboard_lists_and_serves_runs(tmp_path: Path) -> None:
    run_dir = _seed_sample_run(tmp_path)
    (run_dir / "SOURCES.md").write_text("# Sources\n- https://example.com\n", encoding="utf-8")
    app = create_dashboard_app(output_dir=tmp_path)
    with TestClient(app) as client:
        html = client.get("/")
        assert html.status_code == 200
        assert "RefCraft Workbench" in html.text

        runs = client.get("/api/runs").json()["runs"]
        assert len(runs) == 1
        assert runs[0]["final_score"] == 8
        assert runs[0]["passed"] is True
        assert runs[0]["clone_risk_score"] == 1
        assert len(runs[0]["source_notes"]) == 1
        assert "index.html" in runs[0]["artifacts"]
        assert "SOURCES.md" in runs[0]["artifacts"]
        assert "round_1_previews/output_viewport.png" in runs[0]["previews"]

        detail = client.get(f"/api/runs/{runs[0]['run_id']}").json()
        assert detail["report"]["rounds"][0]["summary"] == "Clean layout alignment."

        png = client.get(f"/runs/{runs[0]['run_id']}/files/round_1_previews/output_viewport.png")
        assert png.status_code == 200
        assert png.content.startswith(b"\x89PNG")

        bad = client.get("/api/runs/../../secret")
        assert bad.status_code in (400, 404)


def test_dashboard_async_build_job_and_redaction(tmp_path: Path) -> None:
    secret_stub = "".join(["AI", "za", "FakeSecretKey999999999"])

    async def fake_runner(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("niche") == "boom":
            raise RuntimeError(f"Upstream failure key={secret_stub}")
        run_dir = _seed_sample_run(tmp_path, "20261126_120100_web_custom")
        return {
            "report_path": str(run_dir / "report.json"),
            "artifact_path": str(run_dir / "index.html"),
            "final_score": 9,
            "passed": True,
        }

    app = create_dashboard_app(output_dir=tmp_path, runner=fake_runner)
    with TestClient(app) as client:
        res = client.post(
            "/api/build",
            json={"format": "web", "niche": "custom", "prompt": "Build landing page", "max_rounds": 2},
        )
        assert res.status_code == 202
        job_id = res.json()["job_id"]
        client.get(f"/api/jobs/{job_id}")
        job = client.get(f"/api/jobs/{job_id}").json()
        assert job["status"] == "completed"
        assert job["run_id"] == "20261126_120100_web_custom"

        fail_res = client.post(
            "/api/build",
            json={"format": "web", "niche": "boom", "prompt": "Trigger failure"},
        )
        assert fail_res.status_code == 202
        fail_job = client.get(f"/api/jobs/{fail_res.json()['job_id']}").json()
        assert fail_job["status"] == "failed"
        assert secret_stub not in (fail_job.get("error") or "")
        assert "[REDACTED_" in (fail_job.get("error") or "")


def test_dashboard_token_and_non_loopback_guard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("REFCRAFT_HTTP_TOKEN", "")
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("0.0.0.0") is False
    try:
        run_dashboard(host="0.0.0.0", port=8780, output_dir=tmp_path)
    except ValueError as exc:
        assert "REFCRAFT_HTTP_TOKEN" in str(exc)
    else:
        raise AssertionError("Expected ValueError on non-loopback bind without token")

    app = create_dashboard_app(output_dir=tmp_path, expected_token="secret-tok")
    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        assert client.get("/api/runs", headers={"Authorization": "Bearer wrong"}).status_code == 403
        assert client.get("/api/runs", headers={"Authorization": "Bearer secret-tok"}).status_code == 200
    assert list_runs(tmp_path) == []


def test_dashboard_html_parses_with_zero_js_syntax_errors() -> None:
    import asyncio
    from playwright.async_api import async_playwright
    from refcraft.dashboard import _render_dashboard_html

    async def _check() -> None:
        errors: list[str] = []
        html = _render_dashboard_html()
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                await page.route("https://refcraft.local/", lambda route: route.fulfill(content_type="text/html", body=html))
                await page.route("https://refcraft.local/api/health", lambda route: route.fulfill(json={"status": "ok", "model": "gemini-4-hydrogen", "critic_model": "gemini-4-hydrogen"}))
                await page.route("https://refcraft.local/api/runs", lambda route: route.fulfill(json={"runs": []}))
                await page.goto("https://refcraft.local/", wait_until="domcontentloaded")
                await page.wait_for_timeout(150)
                pill = await page.locator("#modelPill").inner_text()
                runs_txt = await page.locator("#runsList").inner_text()
                assert "gemini-4-hydrogen" in pill
                assert "No outputs recorded yet" in runs_txt
                assert errors == []
            finally:
                await browser.close()

    asyncio.run(_check())
