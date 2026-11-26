---
name: refcraft
description: Reference-driven design synthesis and anti-slop generation for Web pages, PDFs, PPTX decks, and Android APK UIs. Use whenever asked to design or generate polished, non-generic visual artifacts grounded in real-world niche references.
---

# RefCraft Skill — Autonomous Zero-Link & Google Flow Orchestration

Use RefCraft whenever the user asks for a high-craft, reference-grounded **Web page (`web`)**, **editorial PDF (`pdf`)**, **widescreen PPTX deck (`ppt`)**, or **Android Compose APK UI (`apk`)** — even when **zero reference URLs or videos are supplied**.

## Hands-Free 4-Step Autonomous Workflow (Web + Scroll-Scrubbed Google Flow)

When the user triggers `/refcraft` (for a website, launch showcase, or interactive product page) without giving manual URLs:

1. **Discover & Synthesize References (`refcraft_inspect_refs`)** — Do NOT ask the user for URLs:
   - Leave `urls=None` and `include_pinterest=true`.
   - RefCraft automatically searches and captures **2 curated live design sites** + **1–2 public Pinterest moodboard pins**, producing `design_spec.json` and `SOURCES.md` while enforcing `is_public_http_url` SSRF guards and anti-cloning trait decomposition.
   - Parameters: `target_format="web"`, `niche`, `use_cache=true`, `include_pinterest=true`.

2. **Plan Google Flow & Kinetic Typography Bands (`refcraft_plan_motion_bands`)**:
   - Generates `motion_plan.json` + `flow_prompts.md` matched to `design_spec.json` (`palette` lighting warmth + `typography` voice).
   - Plans 1–4 bands combining **`cinematic_broll`** (smooth 6–8s continuous studio motion) and at least one **`kinetic_typography_3d`** prompt, plus 3 scroll-synced `kinetic_beats` per band (`slide_up_mask`, `horizontal_parallax`, `scale_focus`, `split_reveal`).

3. **Generate Clips in Google Flow & Slice into WebP Frames (`refcraft_prepare_scroll_frames`)**:
   - Open **Google Flow** using browser automation, generate each `.mp4` clip using the exact `flow_prompt` entries in `motion_plan.json`, and download them locally inside `<PATH_TO_REFCRAFT>/outputs/clips/` (e.g., `band-01.mp4`, `band-02.mp4`).
   - Call `refcraft_prepare_scroll_frames` for each downloaded clip with `motion_plan_path` set so FFmpeg slices progressive `.webp` frames (`frames/<band_id>/frame_%04d.webp`) and bundles `kinetic_beats` into each band's `manifest.json`.
   - *(If browser video generation is temporarily unavailable in the current environment, proceed cleanly to Step 4 using `urls=None` or tell the user only the missing clip download step.)*

4. **Build, Inject Scroll Canvases & Visual Self-Critique (`refcraft_build`)**:
   - Call `refcraft_build` with `scroll_videos` pointing to the sliced `manifest.json` files (or raw `.mp4` paths) and `urls=None`.
   - RefCraft generates token-locked HTML, injects interleaved sticky `<canvas>` bands with 60fps GPU-composited scroll-synced kinetic moving text, `SCROLL TO EXPLORE 0%–100%`, `▶ Auto Loop`, bottom-left synced card, and `@media (prefers-reduced-motion: reduce)` fallback, then verifies quality & `clone_risk_score` via the multimodal critic loop.

*(For `pdf`, `ppt`, or `apk`, Step 1 + Step 4 (`refcraft_build`) run directly without video bands.)*

## CLI Fallback (Windows PowerShell)

```powershell
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe inspect-refs --format web --niche "architectural acoustic studio" --include-pinterest
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe plan-motion --niche "architectural acoustic studio" --prompt "Editorial studio showcase with live NRC telemetry" --bands 3
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe slice-video --video "outputs\clips\band-01.mp4" --out "outputs\scroll_pack" --band-id "band-01" --plan-json "outputs\...\motion_plan.json"
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe build --format web --niche "architectural acoustic studio" --prompt "Build an editorial studio landing page with real acoustic metrics." --plan-motion --scroll-video "outputs\scroll_pack\frames\band-01\manifest.json"
```

Pass `--no-pinterest` to restrict autonomous discovery strictly to editorial allowlist domains.

## Quality & Reporting Expectations

- Always surface `artifact_path`, `design_spec_path`, `sources_path`, `reference_urls`, `clone_risk_score`, `final_score`, and `passed` status to the user.
- Never replace synthesized `DesignSpec` palette/font tokens with generic purple gradients, 3-column emoji icon grids, or placeholder copy.
