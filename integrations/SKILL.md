---
name: refcraft
description: Reference-driven design synthesis, live-site auditing, and anti-slop generation for Web pages, React/Vite/Next.js repos, PDFs, PPTX decks, and Android APK UIs. Use whenever asked to design, restyle, audit, or generate polished, non-generic visual artifacts grounded in real-world niche references.
---

# RefCraft Skill — Greenfield & Existing Repo Anti-Slop Orchestration

Use RefCraft whenever the user wants a high-craft, reference-grounded **Web page (`web`)**, **existing React / Vite / Next.js web app**, **editorial PDF (`pdf`)**, **widescreen PPTX deck (`ppt`)**, or **Android Compose APK UI (`apk`)** — even when **zero reference URLs or videos are supplied**.

---

## Mode 1: Greenfield Mode (New Standalone Site / PDF / PPTX / APK)

When building a brand-new standalone artifact from scratch:

1. **Discover & Synthesize References (`refcraft_inspect_refs`)** — Do NOT ask the user for URLs:
   - Leave `urls=None` and `include_pinterest=true`.
   - RefCraft searches and captures **2 curated live design sites** + **1–2 public Pinterest moodboard pins**, producing `design_spec.json` and `SOURCES.md` while enforcing `is_public_http_url` SSRF guards and anti-cloning trait decomposition.
   - Parameters: `target_format="web" | "pdf" | "ppt" | "apk"`, `niche`, `use_cache=true`, `include_pinterest=true`.

2. *(Optional for Web Scroll-Scrubbed Google Flow)* **Plan & Slice Motion (`refcraft_plan_motion_bands` -> `refcraft_prepare_scroll_frames`)**:
   - Call `refcraft_plan_motion_bands` -> writes `motion_plan.json` + `flow_prompts.md` (`cinematic_broll` + `kinetic_typography_3d` + 3 `kinetic_beats` per band).
   - Generate `.mp4` clips in Google Flow, then call `refcraft_prepare_scroll_frames` with `motion_plan_path` set.

3. **Build & Visual Self-Critique (`refcraft_build`)**:
   - Call `refcraft_build` (passing `scroll_videos` if sliced, `urls=None`).
   - RefCraft writes token-locked output, runs zero-token DOM/box-slop/contrast gates + VLM critique, and iterates until passing.

---

## Mode 2: Existing Repo Mode (React / Vite / Next.js Apps)

When editing or redesigning an **existing React, Vite, or Next.js codebase** (instead of generating a standalone `index.html`):

1. **Discover & Lock Tokens (`refcraft_inspect_refs`)**:
   - Call `refcraft_inspect_refs(target_format="web", niche=..., include_pinterest=true)` to generate `design_spec.json` and `SOURCES.md` (save or copy `design_spec.json` inside your repo's `.refcraft/` or `outputs/` folder).
2. **Edit Existing Components Using `design_spec.json`**:
   - Apply the `DesignSpec` palette (`bg`, `surface`, `surface_alt`, `ink`, `muted`, `accent`, `accent_ink`, `border`), typography (`display_font`, `body_font`, `mono_font`), spacing rhythm, and `anti_slop_rules` (borderless horizontal tab strips, open hairline-divided rows, natural human copy — zero boxy CRUD card grids or bordered filter-button rows) directly into the repo's CSS/Tailwind theme and React components.
3. **Start the App Dev Server & Run Live Audit (`refcraft_audit_site`)**:
   - Start the local dev server (e.g., `http://localhost:5173` or `http://localhost:3000`).
   - Call `refcraft_audit_site(url="http://localhost:5173", spec_path=".../design_spec.json", out_dir=".../refcraft_audit", ref_dir=...)`.
   - RefCraft captures `desktop.png` (`1440x900`) + `mobile.png` (`390x844`), runs `quality_gate.py` (WCAG contrast, overflow, DOM box-slop, copy-slop) + `critic.py` (VLM critique + clone-risk audit), and writes `audit_report.json`.
4. **Fix & Re-Audit Until Passing (`passed == true`)**:
   - Fix every reported `CritiqueIssue` or high `clone_risk_score` in the React/Vite/Next.js components and re-run `refcraft_audit_site` until `passed == true`.
   - Always report `final_score` and `clone_risk_score` (plus `audit_report_path`) in the final summary.

---

## CLI Fallback (Windows PowerShell)

```powershell
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe inspect-refs --format web --niche "architectural acoustic studio" --include-pinterest
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe audit-url --url "http://localhost:5173" --spec "design_spec.json" --out "outputs\live_audit"
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe plan-motion --niche "architectural acoustic studio" --prompt "Editorial studio showcase with live NRC telemetry" --bands 3
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe slice-video --video "outputs\clips\band-01.mp4" --out "outputs\scroll_pack" --band-id "band-01" --plan-json "outputs\...\motion_plan.json"
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe build --format web --niche "architectural acoustic studio" --prompt "Build an editorial studio landing page with real acoustic metrics." --plan-motion --scroll-video "outputs\scroll_pack\frames\band-01\manifest.json"
```

Pass `--no-pinterest` to restrict autonomous discovery strictly to editorial allowlist domains.

## Quality & Reporting Expectations

- Always surface `final_score`, `clone_risk_score`, `passed`, and `artifact_path` / `audit_report_path` to the user.
- Never replace synthesized `DesignSpec` palette/font tokens with generic purple gradients, boxy CRUD card grids, bordered filter bars, or placeholder copy.
