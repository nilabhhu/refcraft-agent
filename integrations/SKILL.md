---
name: refcraft
description: Reference-driven design synthesis and anti-slop generation for Web pages, PDFs, PPTX decks, and Android APK UIs. Use whenever asked to design or generate polished, non-generic visual artifacts grounded in real-world niche references.
---

# RefCraft Skill

Use RefCraft whenever the user wants a high-craft, reference-grounded **Web page (`web`)**, **editorial PDF (`pdf`)**, **widescreen PPTX deck (`ppt`)**, or **Android Compose APK UI (`apk`)** without generic AI slop.

## Preferred Invocation (MCP Tools)

If the `refcraft` MCP server is connected, call these tools directly:

1. **`refcraft_inspect_refs`** — Inspect 2–3 real-world niche references (including public Pinterest moodboard pins when `include_pinterest=true`) and synthesize a locked `DesignSpec` JSON before writing or planning:
   - `target_format`: `"web" | "pdf" | "ppt" | "apk"`
   - `niche`: Specific aesthetic/domain query (e.g., `"climate telemetry SaaS"`, `"editorial VC annual report"`)
   - `urls`: Optional override list of reference URLs, `pinterest.com/pin/...` links, or local `.pdf`/`.pptx` files
   - `use_cache`: `true` (default) or `false`
   - `include_pinterest`: `true` (default) or `false`

2. **`refcraft_prepare_scroll_frames`** — Slice a Google Flow / MP4 video clip into progressive WebP scroll-scrubbed frames (`frames/<band_id>/frame_%04d.webp` + `manifest.json`) ready for web pages:
   - `video_path`: In-repo path to `.mp4`/`.mov`/`.webm` clip
   - `band_id`: Band slug (e.g., `"band_01"`)
   - `label`, `title`, `caption`: HUD metadata rendered with `DesignSpec` tokens

3. **`refcraft_build`** — Run the full pipeline (Search -> Capture -> DesignSpec -> Constrained Build -> Visual Self-Critique Loop):
   - `target_format`: `"web" | "pdf" | "ppt" | "apk"`
   - `niche`: Target niche
   - `prompt`: Concrete brief, data points, and structural requirements
   - `urls`: Optional custom reference URLs or Pinterest pins
   - `max_rounds`: `2` (default)
   - `use_cache`: `true` (default)
   - `include_pinterest`: `true` (default) or `false`
   - `scroll_videos`: Optional list of 1–4 clips (`"Label|Title|clips/band_01.mp4"` or `manifest.json`) for interleaved scroll-scrubbed `<canvas>` bands (`web` only)
   - `generate_flow_prompts`: `true` to write `flow_prompts.md` with tailored Google Flow (Veo) multi-band prompts

## CLI Fallback (Windows PowerShell)

When running via terminal instead of MCP:

```powershell
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe inspect-refs --format web --niche "architectural acoustic studio" --include-pinterest
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe slice-video --video "clips\hero.mp4" --out "outputs\scroll_pack" --label "01 / SIGNATURE HERO" --title "Acoustic Chamber"
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe build --format web --niche "architectural acoustic studio" --prompt "Build an editorial studio landing page with real acoustic metrics." --generate-flow-prompts --scroll-video "01 / HERO|Acoustic Chamber|clips\hero.mp4"
```

Pass `--no-pinterest` to `inspect-refs` or `build` when only editorial web domains should be researched.

## Quality Expectations

- Always surface the returned `artifact_path`, `design_spec_path`, `sources_path`, `reference_urls`, `clone_risk_score`, `final_score`, and `passed` status to the user.
- Never replace synthesized `DesignSpec` palette/font tokens with generic purple gradients, 3-column emoji icon grids, or placeholder copy.
