---
name: refcraft
description: Reference-driven design synthesis and anti-slop generation for Web pages, PDFs, PPTX decks, and Android APK UIs. Use whenever asked to design or generate polished, non-generic visual artifacts grounded in real-world niche references.
---

# RefCraft Skill

Use RefCraft whenever the user wants a high-craft, reference-grounded **Web page (`web`)**, **editorial PDF (`pdf`)**, **widescreen PPTX deck (`ppt`)**, or **Android Compose APK UI (`apk`)** without generic AI slop.

## Preferred Invocation (MCP Tools)

If the `refcraft` MCP server is connected, call these tools directly:

1. **`refcraft_inspect_refs`** — Inspect 2–3 real-world niche references and synthesize a locked `DesignSpec` JSON before writing or planning:
   - `target_format`: `"web" | "pdf" | "ppt" | "apk"`
   - `niche`: Specific aesthetic/domain query (e.g., `"climate telemetry SaaS"`, `"editorial VC annual report"`)
   - `urls`: Optional override list of reference URLs or local `.pdf`/`.pptx` files
   - `use_cache`: `true` (default) or `false`

2. **`refcraft_build`** — Run the full pipeline (Search -> Capture -> DesignSpec -> Constrained Build -> Visual Self-Critique Loop):
   - `target_format`: `"web" | "pdf" | "ppt" | "apk"`
   - `niche`: Target niche
   - `prompt`: Concrete brief, data points, and structural requirements
   - `urls`: Optional custom reference URLs
   - `max_rounds`: `2` (default)
   - `use_cache`: `true` (default)

## CLI Fallback (Windows PowerShell)

When running via terminal instead of MCP:

```powershell
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe inspect-refs --format web --niche "architectural acoustic studio"
<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft.exe build --format web --niche "architectural acoustic studio" --prompt "Build an editorial studio landing page with real acoustic metrics."
```

## Quality Expectations

- Always surface the returned `artifact_path`, `design_spec_path`, `reference_urls`, `final_score`, and `passed` status to the user.
- Never replace synthesized `DesignSpec` palette/font tokens with generic purple gradients, 3-column emoji icon grids, or placeholder copy.
