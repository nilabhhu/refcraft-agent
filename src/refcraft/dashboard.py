"""Local Web UI workbench for RefCraft runs, previews, and interactive builds."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import mimetypes
from pathlib import Path
import re
import secrets
from typing import Any, Awaitable, Callable, get_args
import uuid
import webbrowser

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.routing import Route
import uvicorn

from refcraft.builders.base import redact_sensitive_text
from refcraft.config import load_settings, settings
from refcraft.pipeline import run_build_pipeline
from refcraft.schemas import TargetFormat
from refcraft.search import is_public_http_url

BuildRunner = Callable[..., Awaitable[dict[str, Any]]]
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
_ARTIFACT_ORDER = (
    "index.html",
    "document.pdf",
    "document.html",
    "deck.pptx",
    "slides_preview.html",
    "SOURCES.md",
    "report.json",
    "design_spec.json",
)


def is_loopback_host(host: str) -> bool:
    """Return True when the bind host targets only the local loopback interface."""
    normalized = host.strip().lower().strip("[]")
    return normalized in {"127.0.0.1", "localhost", "::1"}


def _validate_run_id(run_id: str) -> str | None:
    if not _SAFE_RUN_ID_RE.match(run_id) or ".." in run_id:
        return None
    return run_id


def _safe_json_load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _collect_run_summary(run_dir: Path) -> dict[str, Any]:
    run_id = run_dir.name
    report = _safe_json_load(run_dir / "report.json") or {}
    spec = _safe_json_load(run_dir / "design_spec.json") or {}

    previews: list[str] = []
    for round_dir in sorted(run_dir.glob("round_*_previews")):
        if round_dir.is_dir():
            for png in sorted(round_dir.glob("*.png")):
                rel = png.relative_to(run_dir).as_posix()
                previews.append(rel)

    artifacts: list[str] = []
    for name in _ARTIFACT_ORDER:
        if (run_dir / name).is_file():
            artifacts.append(name)
    for folder_name in ("apk_ui", "compose"):
        sub_dir = run_dir / folder_name
        if sub_dir.is_dir():
            for artifact in sorted(sub_dir.rglob("*")):
                if artifact.is_file() and artifact.suffix.lower() in {".kt", ".html"}:
                    artifacts.append(artifact.relative_to(run_dir).as_posix())

    palette = spec.get("palette") if isinstance(spec.get("palette"), dict) else {}
    typography = spec.get("typography") if isinstance(spec.get("typography"), dict) else {}

    stat = run_dir.stat()
    modified_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()

    rounds = report.get("rounds") if isinstance(report.get("rounds"), list) else []
    latest_round = rounds[-1] if rounds and isinstance(rounds[-1], dict) else {}
    raw_refs = report.get("reference_urls") if isinstance(report.get("reference_urls"), list) else []
    raw_notes = spec.get("source_notes") if isinstance(spec.get("source_notes"), list) else (
        report.get("source_notes") if isinstance(report.get("source_notes"), list) else []
    )
    clone_risk = report.get("clone_risk_score", latest_round.get("clone_risk_score", 0))
    clone_flags = report.get("clone_flags") or latest_round.get("clone_flags") or []

    return {
        "run_id": run_id,
        "format": report.get("target_format") or report.get("format") or spec.get("target_format") or "unknown",
        "niche": report.get("niche") or spec.get("niche") or run_id,
        "prompt": report.get("prompt") or "",
        "final_score": report.get("final_score"),
        "passed": bool(report.get("passed")) if "passed" in report else False,
        "clone_risk_score": clone_risk if clone_risk is not None else 0,
        "clone_flags": [str(f) for f in clone_flags],
        "rounds_count": len(rounds),
        "slop_detected": latest_round.get("slop_detected") or [],
        "reference_urls": [str(u) for u in raw_refs],
        "source_notes": [n for n in raw_notes if isinstance(n, dict)],
        "sources_path": report.get("sources_path") or ("SOURCES.md" if (run_dir / "SOURCES.md").is_file() else ""),
        "palette": {
            "bg": palette.get("bg") or palette.get("primary_bg"),
            "surface": palette.get("surface") or palette.get("surface_bg"),
            "surface_alt": palette.get("surface_alt"),
            "ink": palette.get("ink") or palette.get("primary_text"),
            "muted": palette.get("muted"),
            "accent": palette.get("accent"),
        },
        "typography": {
            "display_font": typography.get("display_font") or typography.get("heading_font"),
            "body_font": typography.get("body_font"),
            "mono_font": typography.get("mono_font"),
        },
        "previews": previews,
        "artifacts": artifacts,
        "updated_at": modified_iso,
    }


def list_runs(output_dir: Path) -> list[dict[str, Any]]:
    """List completed and partial run directories under ``output_dir`` newest first."""
    if not output_dir.exists():
        return []
    dirs = [
        p for p in output_dir.iterdir()
        if p.is_dir() and _validate_run_id(p.name) is not None and (
            (p / "report.json").is_file()
            or (p / "design_spec.json").is_file()
            or any(p.glob("round_*_previews"))
        )
    ]
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [_collect_run_summary(d) for d in dirs]


def _check_bearer_token(request: Request, expected_token: str | None) -> JSONResponse | None:
    if not expected_token:
        return None
    auth_header = request.headers.get("authorization", "")
    prefix = "Bearer "
    if not auth_header.startswith(prefix):
        return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
    provided = auth_header[len(prefix):].strip()
    if not secrets.compare_digest(provided, expected_token):
        return JSONResponse({"error": "Invalid Bearer token"}, status_code=403)
    return None


def _render_dashboard_html() -> str:
    return r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>RefCraft Workbench</title>
<style>
  :root {
    --bg: #F6F5F1;
    --surface: #FFFFFF;
    --surface-alt: #EFECE4;
    --ink: #141413;
    --muted: #5A5853;
    --border: #D9D6CE;
    --accent: #C84B31;
    --accent-ink: #FFFFFF;
    --pass: #256D4A;
    --warn: #A45D18;
    --mono: ui-monospace, "Cascadia Mono", Consolas, monospace;
    --sans: "Inter", "Segoe UI", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    line-height: 1.5;
  }
  header {
    border-bottom: 1px solid var(--border);
    background: var(--surface);
    padding: 18px 28px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
  }
  .brand {
    display: flex;
    align-items: baseline;
    gap: 12px;
  }
  .brand h1 {
    margin: 0;
    font-size: 18px;
    letter-spacing: -0.02em;
    font-weight: 700;
  }
  .brand span {
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
  }
  .meta-pill {
    font-family: var(--mono);
    font-size: 12px;
    padding: 4px 10px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--muted);
  }
  main {
    max-width: 1400px;
    margin: 0 auto;
    padding: 24px 28px 48px;
    display: grid;
    grid-template-columns: 360px 1fr;
    gap: 24px;
    align-items: start;
  }
  @media (max-width: 980px) {
    main { grid-template-columns: 1fr; }
  }
  .panel {
    background: var(--surface);
    border: 1px solid var(--border);
    padding: 18px;
  }
  .panel + .panel { margin-top: 18px; }
  .panel h2 {
    margin: 0 0 14px;
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
    font-weight: 600;
  }
  label {
    display: block;
    font-size: 12px;
    font-weight: 600;
    margin: 10px 0 4px;
  }
  input, select, textarea {
    width: 100%;
    padding: 8px 10px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    font-size: 13px;
  }
  textarea { min-height: 78px; resize: vertical; }
  .row-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .check-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 10px;
    font-size: 12px;
    color: var(--muted);
  }
  .check-row input { width: auto; }
  button.primary {
    margin-top: 14px;
    width: 100%;
    padding: 10px 14px;
    border: 1px solid var(--accent);
    background: var(--accent);
    color: var(--accent-ink);
    font-weight: 600;
    font-size: 13px;
    cursor: pointer;
  }
  button.primary:disabled {
    opacity: 0.55;
    cursor: wait;
  }
  button.secondary {
    padding: 5px 10px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font-size: 12px;
    cursor: pointer;
  }
  .job-banner {
    margin-top: 12px;
    padding: 10px;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    font-family: var(--mono);
    font-size: 12px;
    display: none;
  }
  .runs-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    max-height: 440px;
    overflow-y: auto;
  }
  .run-item {
    text-align: left;
    width: 100%;
    padding: 10px 12px;
    border: 1px solid var(--border);
    background: var(--bg);
    cursor: pointer;
    display: grid;
    gap: 4px;
  }
  .run-item.active {
    border-color: var(--ink);
    background: var(--surface-alt);
  }
  .run-top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-family: var(--mono);
    font-size: 11px;
  }
  .score-badge {
    padding: 2px 6px;
    border: 1px solid var(--border);
    font-weight: 600;
  }
  .score-badge.pass { color: var(--pass); border-color: var(--pass); }
  .score-badge.warn { color: var(--warn); border-color: var(--warn); }
  .run-niche { font-size: 13px; font-weight: 600; }
  .detail-header {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--border);
  }
  .detail-title {
    margin: 0;
    font-size: 20px;
    letter-spacing: -0.02em;
  }
  .detail-sub {
    margin: 4px 0 0;
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
  }
  .swatches {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
    margin: 14px 0;
  }
  .swatch {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 8px;
    border: 1px solid var(--border);
    font-family: var(--mono);
    font-size: 11px;
  }
  .swatch-dot {
    width: 12px;
    height: 12px;
    border: 1px solid rgba(0,0,0,0.2);
  }
  .artifact-bar {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 12px 0 18px;
  }
  .artifact-link {
    text-decoration: none;
    color: var(--ink);
    border: 1px solid var(--border);
    background: var(--bg);
    padding: 5px 10px;
    font-family: var(--mono);
    font-size: 12px;
  }
  .artifact-link:hover { border-color: var(--ink); }
  .preview-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 14px;
  }
  .preview-card {
    border: 1px solid var(--border);
    background: var(--bg);
    padding: 8px;
  }
  .preview-card img {
    max-width: 100%;
    max-height: 540px;
    width: auto;
    height: auto;
    margin: 0 auto;
    object-fit: contain;
    display: block;
    border: 1px solid var(--border);
    background: #FFFFFF;
  }
  .preview-cap {
    margin-top: 6px;
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
  }
  .rounds-box {
    margin-top: 18px;
    border-top: 1px solid var(--border);
    padding-top: 14px;
  }
  .issue-list {
    margin: 8px 0 0;
    padding-left: 18px;
    font-size: 13px;
  }
  .empty {
    color: var(--muted);
    font-size: 13px;
    padding: 16px 0;
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>RefCraft Workbench</h1>
    <span>reference-grounded synthesis &amp; visual critique</span>
  </div>
  <div class="meta-pill" id="modelPill">loading config...</div>
</header>
<main>
  <section>
    <div class="panel">
      <h2>New Build</h2>
      <form id="buildForm">
        <div class="row-2">
          <div>
            <label for="formatSelect">Format</label>
            <select id="formatSelect" name="format">
              <option value="web">web</option>
              <option value="ppt">ppt</option>
              <option value="pdf">pdf</option>
              <option value="apk">apk</option>
            </select>
          </div>
          <div>
            <label for="roundsInput">Max Rounds</label>
            <input id="roundsInput" name="max_rounds" type="number" min="1" max="5" value="2" />
          </div>
        </div>
        <label for="nicheInput">Niche</label>
        <input id="nicheInput" name="niche" placeholder="minimalist developer SaaS" required />
        <label for="promptInput">Prompt</label>
        <textarea id="promptInput" name="prompt" placeholder="Concrete product, audience, sections, and numeric proof..." required></textarea>
        <label for="urlsInput">Custom Reference URLs (comma-separated, optional)</label>
        <input id="urlsInput" name="urls" placeholder="https://example.com" />
        <label class="check-row">
          <input id="cacheCheck" type="checkbox" checked />
          Use cached reference patterns when available
        </label>
        <button class="primary" id="buildBtn" type="submit">Run RefCraft Build</button>
      </form>
      <div class="job-banner" id="jobBanner"></div>
    </div>
    <div class="panel">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
        <h2 style="margin:0;">Run History</h2>
        <button class="secondary" id="refreshBtn" type="button">Refresh</button>
      </div>
      <div class="runs-list" id="runsList">
        <div class="empty">Loading runs...</div>
      </div>
    </div>
  </section>
  <section class="panel" id="detailPanel">
    <div class="empty">Select a run from the left or launch a new build.</div>
  </section>
</main>
<script>
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[c]));

let selectedRunId = null;
let pollTimer = null;

async function fetchJson(url, opts) {
  const res = await fetch(url, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

async function loadHealth() {
  try {
    const h = await fetchJson("/api/health");
    document.getElementById("modelPill").textContent =
      "gen: " + h.model + " | critic: " + h.critic_model;
  } catch (e) {
    document.getElementById("modelPill").textContent = "health error";
  }
}

async function loadRuns(autoSelectFirst = true) {
  const container = document.getElementById("runsList");
  try {
    const data = await fetchJson("/api/runs");
    const runs = data.runs || [];
    if (!runs.length) {
      container.innerHTML = '<div class="empty">No outputs recorded yet.</div>';
      return;
    }
    if (!selectedRunId && autoSelectFirst) selectedRunId = runs[0].run_id;
    container.innerHTML = runs.map((r) => {
      const active = r.run_id === selectedRunId ? " active" : "";
      const score = r.final_score != null ? (r.final_score + "/10") : "n/a";
      const cls = r.passed ? "pass" : "warn";
      return `<button class="run-item${active}" data-id="${esc(r.run_id)}">
        <div class="run-top">
          <span>${esc(r.format).toUpperCase()} · ${esc(r.rounds_count)}r</span>
          <span class="score-badge ${cls}">${esc(score)}</span>
        </div>
        <div class="run-niche">${esc(r.niche)}</div>
        <div class="run-top"><span>${esc(r.run_id)}</span></div>
      </button>`;
    }).join("");
    container.querySelectorAll(".run-item").forEach((btn) => {
      btn.addEventListener("click", () => selectRun(btn.dataset.id));
    });
    if (selectedRunId) await selectRun(selectedRunId);
  } catch (e) {
    container.innerHTML = '<div class="empty">' + esc(e.message) + '</div>';
  }
}

async function selectRun(runId) {
  selectedRunId = runId;
  document.querySelectorAll(".run-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.id === runId);
  });
  const panel = document.getElementById("detailPanel");
  try {
    const data = await fetchJson("/api/runs/" + encodeURIComponent(runId));
    const s = data.summary;
    const report = data.report || {};
    const rounds = Array.isArray(report.rounds) ? report.rounds : [];
    const swatches = Object.entries(s.palette || {})
      .filter(([, hex]) => hex)
      .map(([k, hex]) => `<div class="swatch"><span class="swatch-dot" style="background:${esc(hex)}"></span>${esc(k)}: ${esc(hex)}</div>`)
      .join("");
    const artifacts = (s.artifacts || []).map((a) =>
      `<a class="artifact-link" href="/runs/${encodeURIComponent(runId)}/files/${encodeURI(a)}" target="_blank" rel="noopener">${esc(a)}</a>`
    ).join("");
    const previews = (s.previews || []).map((p) =>
      `<div class="preview-card">
        <a href="/runs/${encodeURIComponent(runId)}/files/${encodeURI(p)}" target="_blank" rel="noopener">
          <img src="/runs/${encodeURIComponent(runId)}/files/${encodeURI(p)}" alt="${esc(p)}" loading="lazy" />
        </a>
        <div class="preview-cap">${esc(p)}</div>
      </div>`
    ).join("");
    const roundsHtml = rounds.map((rd) => {
      const issues = (rd.issues || []).map((it) => {
        const area = it.area || it.category || "issue";
        const problem = it.problem || it.description || "";
        const fix = it.exact_fix ? ` — Fix: ${it.exact_fix}` : "";
        return `<li><strong>[${esc(it.severity || "low")}] ${esc(area)}:</strong> ${esc(problem)}${esc(fix)}</li>`;
      }).join("");
      const slop = (rd.slop_detected || []).length
        ? `<div class="detail-sub">Slop detected: ${esc(rd.slop_detected.join(", "))}</div>`
        : `<div class="detail-sub">Slop detected: none</div>`;
      const rdClone = rd.clone_risk_score != null ? ` · Clone Risk ${esc(rd.clone_risk_score)}/10` : "";
      const rdCloneFlags = (rd.clone_flags || []).length
        ? `<div class="detail-sub">Clone flags: ${esc(rd.clone_flags.join(", "))}</div>`
        : "";
      const rdNum = rd.round ?? rd.round_number ?? "?";
      const summary = rd.summary || rd.verdict || "";
      return `<div style="margin-bottom:12px;">
        <strong>Round ${esc(rdNum)} — ${esc(rd.score)}/10${rdClone}</strong>${summary ? `: ${esc(summary)}` : ""}
        ${slop}
        ${rdCloneFlags}
        ${issues ? `<ul class="issue-list">${issues}</ul>` : ""}
      </div>`;
    }).join("");
    const sourceNotesHtml = (s.source_notes || []).map((note) => {
      const safeUrl = String(note.url || "");
      const lower = safeUrl.toLowerCase();
      const urlHtml = (lower.startsWith("https://") || lower.startsWith("http://"))
        ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(safeUrl)}</a>`
        : esc(safeUrl);
      return `<li><strong>[${esc(note.dimension_borrowed || "trait")}]</strong> ${urlHtml}<br/>
        <span class="detail-sub">Abstracted: ${esc(note.what_was_abstracted || "")} · Changed: ${esc(note.what_was_deliberately_changed || "")}</span>
      </li>`;
    }).join("");
    const refsHtml = (s.reference_urls || []).map((u) => {
      const safeStr = String(u || "");
      const lower = safeStr.toLowerCase();
      if (lower.startsWith("https://") || lower.startsWith("http://")) {
        return `<li><a href="${esc(safeStr)}" target="_blank" rel="noopener noreferrer">${esc(safeStr)}</a></li>`;
      }
      return `<li>${esc(safeStr)}</li>`;
    }).join("");
    const cloneScore = s.clone_risk_score != null ? Number(s.clone_risk_score) : 0;
    const cloneFlags = Array.isArray(s.clone_flags) ? s.clone_flags : [];
    const cloneOk = cloneScore < 5 && cloneFlags.length === 0;
    const warningBanner = report.warning
      ? `<div class="job-banner" style="display:block;margin-bottom:12px;">${esc(report.warning)}</div>`
      : "";

    panel.innerHTML = `
      <div class="detail-header">
        <div>
          <h3 class="detail-title">${esc(s.niche)}</h3>
          <div class="detail-sub">${esc(s.run_id)} · format=${esc(s.format)} · fonts=${esc(s.typography?.display_font || "?")} / ${esc(s.typography?.body_font || "?")}</div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <span class="score-badge ${cloneOk ? "pass" : "warn"}">Clone Risk ${esc(cloneScore)}/10</span>
          <span class="score-badge ${s.passed ? "pass" : "warn"}">Final ${esc(s.final_score ?? "n/a")}/10</span>
        </div>
      </div>
      ${warningBanner}
      ${s.prompt ? `<p style="font-size:14px;margin:12px 0;">${esc(s.prompt)}</p>` : ""}
      <div class="swatches">${swatches}</div>
      <div class="artifact-bar">${artifacts || '<span class="empty">No artifacts found</span>'}</div>
      <div class="preview-grid">${previews || '<div class="empty">No preview images recorded.</div>'}</div>
      <div class="rounds-box">
        <h2>Critique &amp; References</h2>
        ${roundsHtml || '<div class="empty">No round critique stored.</div>'}
        ${sourceNotesHtml ? `<div class="detail-sub" style="margin-top:8px;">Reference Sources &amp; Trait Decomposition:</div><ul class="issue-list">${sourceNotesHtml}</ul>` : ""}
        ${refsHtml ? `<div class="detail-sub" style="margin-top:8px;">References:</div><ul class="issue-list">${refsHtml}</ul>` : ""}
      </div>
    `;
  } catch (e) {
    panel.innerHTML = '<div class="empty">' + esc(e.message) + '</div>';
  }
}

async function pollJob(jobId) {
  const banner = document.getElementById("jobBanner");
  const btn = document.getElementById("buildBtn");
  try {
    const job = await fetchJson("/api/jobs/" + encodeURIComponent(jobId));
    banner.style.display = "block";
    banner.textContent = "Job " + job.job_id + ": " + job.status + (job.run_id ? " (" + job.run_id + ")" : "") + (job.error ? " - " + job.error : "");
    if (job.status === "completed" || job.status === "failed") {
      clearInterval(pollTimer);
      pollTimer = null;
      btn.disabled = false;
      if (job.run_id) selectedRunId = job.run_id;
      await loadRuns(false);
    }
  } catch (e) {
    clearInterval(pollTimer);
    pollTimer = null;
    btn.disabled = false;
    banner.textContent = "Poll error: " + e.message;
  }
}

document.getElementById("buildForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const btn = document.getElementById("buildBtn");
  const banner = document.getElementById("jobBanner");
  const urlsRaw = document.getElementById("urlsInput").value.trim();
  const urls = urlsRaw ? urlsRaw.split(",").map((s) => s.trim()).filter(Boolean) : [];
  const payload = {
    format: document.getElementById("formatSelect").value,
    niche: document.getElementById("nicheInput").value.trim(),
    prompt: document.getElementById("promptInput").value.trim(),
    max_rounds: Number(document.getElementById("roundsInput").value) || 2,
    use_cache: document.getElementById("cacheCheck").checked,
    urls,
  };
  btn.disabled = true;
  banner.style.display = "block";
  banner.textContent = "Submitting build job...";
  try {
    const created = await fetchJson("/api/build", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    banner.textContent = "Job " + created.job_id + ": running...";
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => pollJob(created.job_id), 2000);
  } catch (e) {
    btn.disabled = false;
    banner.textContent = "Failed: " + e.message;
  }
});

document.getElementById("refreshBtn").addEventListener("click", () => loadRuns(false));
loadHealth();
loadRuns(true);
</script>
</body>
</html>
"""


def create_dashboard_app(
    output_dir: Path | None = None,
    runner: BuildRunner | None = None,
    expected_token: str | None = None,
) -> Starlette:
    """Create the RefCraft local Starlette dashboard application."""
    base_dir = (output_dir or settings.resolve_dir(settings.OUTPUT_DIR)).resolve()
    build_fn: BuildRunner = runner or run_build_pipeline
    jobs: dict[str, dict[str, Any]] = {}
    background_tasks: set[asyncio.Task[Any]] = set()

    async def index(request: Request) -> HTMLResponse | JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        return HTMLResponse(_render_dashboard_html())

    async def api_health(request: Request) -> JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        return JSONResponse(
            {
                "status": "ok",
                "model": settings.GEMINI_MODEL,
                "critic_model": settings.GEMINI_CRITIC_MODEL,
            }
        )

    async def api_runs(request: Request) -> JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        return JSONResponse({"runs": list_runs(base_dir)})

    async def api_run_detail(request: Request) -> JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        run_id = _validate_run_id(request.path_params["run_id"])
        if run_id is None:
            return JSONResponse({"error": "Invalid run ID"}, status_code=400)
        run_dir = (base_dir / run_id).resolve()
        if not run_dir.is_relative_to(base_dir) or not run_dir.is_dir():
            return JSONResponse({"error": "Run not found"}, status_code=404)
        return JSONResponse(
            {
                "summary": _collect_run_summary(run_dir),
                "report": _safe_json_load(run_dir / "report.json"),
                "design_spec": _safe_json_load(run_dir / "design_spec.json"),
            }
        )

    async def api_run_file(request: Request) -> FileResponse | JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        run_id = _validate_run_id(request.path_params["run_id"])
        if run_id is None:
            return JSONResponse({"error": "Invalid run ID"}, status_code=400)
        run_dir = (base_dir / run_id).resolve()
        if not run_dir.is_relative_to(base_dir) or not run_dir.is_dir():
            return JSONResponse({"error": "Run not found"}, status_code=404)
        rel_path = request.path_params["file_path"]
        target = (run_dir / rel_path).resolve()
        if not target.is_relative_to(run_dir) or not target.is_file():
            return JSONResponse({"error": "File not found"}, status_code=404)
        media_type, _ = mimetypes.guess_type(str(target))
        return FileResponse(target, media_type=media_type or "application/octet-stream")

    async def _run_job(job_id: str, params: dict[str, Any]) -> None:
        try:
            result = await build_fn(
                target_format=params["format"],
                niche=params["niche"],
                user_prompt=params["prompt"],
                custom_urls=params["urls"] or None,
                max_rounds=params["max_rounds"],
                use_cache=params["use_cache"],
            )
            report_path = Path(str(result.get("report_path") or result.get("artifact_path") or ""))
            run_id = report_path.parent.name if report_path.name else ""
            jobs[job_id].update(
                {
                    "status": "completed",
                    "run_id": run_id,
                    "final_score": result.get("final_score"),
                    "passed": result.get("passed"),
                    "finished_at": datetime.now(tz=timezone.utc).isoformat(),
                }
            )
        except Exception as exc:
            jobs[job_id].update(
                {
                    "status": "failed",
                    "error": redact_sensitive_text(str(exc)),
                    "finished_at": datetime.now(tz=timezone.utc).isoformat(),
                }
            )

    async def api_build(request: Request) -> JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "JSON object required"}, status_code=400)

        allowed_formats = set(get_args(TargetFormat))
        fmt_raw = str(payload.get("format", "web")).strip().lower()
        if fmt_raw not in allowed_formats:
            return JSONResponse(
                {"error": f"Invalid format; expected one of {sorted(allowed_formats)}"},
                status_code=400,
            )
        fmt: TargetFormat = fmt_raw  # type: ignore[assignment]

        niche = str(payload.get("niche") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        if not niche or not prompt:
            return JSONResponse({"error": "Both 'niche' and 'prompt' are required"}, status_code=400)

        try:
            max_rounds = max(1, min(5, int(payload.get("max_rounds", 2))))
        except (TypeError, ValueError):
            max_rounds = 2

        raw_urls = payload.get("urls") or []
        urls = [str(u).strip() for u in raw_urls if str(u).strip()] if isinstance(raw_urls, list) else []
        allow_local = bool(settings.REFCRAFT_ALLOW_LOCAL_REFS)
        if urls and not allow_local:
            for item in urls:
                if not item.lower().startswith(("http://", "https://")) or not is_public_http_url(item):
                    return JSONResponse(
                        {"error": f"Blocked non-public or local reference target: {item}"},
                        status_code=400,
                    )

        job_id = uuid.uuid4().hex[:12]
        jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "format": fmt,
            "niche": niche,
            "started_at": datetime.now(tz=timezone.utc).isoformat(),
            "run_id": None,
            "error": None,
        }
        task = asyncio.create_task(
            _run_job(
                job_id,
                {
                    "format": fmt,
                    "niche": niche,
                    "prompt": prompt,
                    "max_rounds": max_rounds,
                    "use_cache": bool(payload.get("use_cache", True)),
                    "urls": urls,
                },
            )
        )
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return JSONResponse(jobs[job_id], status_code=202)

    async def api_job_detail(request: Request) -> JSONResponse:
        auth_err = _check_bearer_token(request, expected_token)
        if auth_err is not None:
            return auth_err
        job = jobs.get(request.path_params["job_id"])
        if job is None:
            return JSONResponse({"error": "Job not found"}, status_code=404)
        return JSONResponse(job)

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/api/health", api_health, methods=["GET"]),
        Route("/api/runs", api_runs, methods=["GET"]),
        Route("/api/runs/{run_id}", api_run_detail, methods=["GET"]),
        Route("/runs/{run_id}/files/{file_path:path}", api_run_file, methods=["GET"]),
        Route("/api/build", api_build, methods=["POST"]),
        Route("/api/jobs/{job_id}", api_job_detail, methods=["GET"]),
    ]
    return Starlette(routes=routes)


def run_dashboard(
    host: str = "127.0.0.1",
    port: int = 8780,
    output_dir: Path | None = None,
    open_browser: bool = False,
) -> None:
    """Run the local RefCraft Web UI dashboard via uvicorn."""
    current = load_settings()
    token = current.REFCRAFT_HTTP_TOKEN.strip() or None
    loopback = is_loopback_host(host)
    if not loopback and not token:
        raise ValueError(
            f"Refusing to bind dashboard on non-loopback host '{host}' without REFCRAFT_HTTP_TOKEN configured."
        )
    app = create_dashboard_app(output_dir=output_dir, expected_token=None if loopback else token)
    if open_browser and loopback:
        webbrowser.open(f"http://{host}:{port}/")
    uvicorn.run(app, host=host, port=port, log_level="info")


__all__ = ["create_dashboard_app", "is_loopback_host", "list_runs", "run_dashboard"]
