# RefCraft

**Reference-driven AI design agent that eliminates generic AI slop across Web pages, editorial PDFs, widescreen PPTX decks, and Android Jetpack Compose APK UIs.**

Instead of letting an LLM default to generic purple-to-cyan gradients, identical 3-column emoji card grids, and placeholder copy, RefCraft researches 2–3 real-world references in your target niche, captures rendered screenshots and computed tokens, synthesizes a constrained `DesignSpec` JSON, locks output generation to those tokens, and runs a multimodal visual self-critique loop before returning the final artifact.

---

## 5-Stage Pipeline

1. **Stage 1 — Curated Niche Search (`src/refcraft/search.py`)**
   Queries curated domain allowlists per format (`godly.website`, `awwwards.com`, `land-book.com`, `mobbin.com`, `pitch.com`, `speakerdeck.com`, `arxiv.org`, etc.) using Tavily, Serper, or zero-key `ddgs` fallback—or accepts explicit `--urls` / local `.pdf` / `.pptx` files—while filtering out login walls, Pinterest pins, YouTube links, and duplicate domains.
2. **Stage 2 — Multimodal Capture & Local Cache (`src/refcraft/capture.py`, `src/refcraft/cache.py`)**
   Captures desktop (`1440x900`) and mobile (`390x844`) Playwright Chromium screenshots and computed CSS tokens (fonts, `#RRGGBB` colors, border radii, spacing, landmarks), renders `.pdf` references via PyMuPDF, parses `.pptx` decks via `python-pptx` (+ optional LibreOffice/`pypdfium2`), supports optional `adb` Android screen capture, and caches verified captures under `cache/<format>/<slug>/`.
3. **Stage 3 — Multimodal DesignSpec Synthesis (`src/refcraft/synthesizer.py`)**
   Sends captured screenshots and extracted tokens to Gemini Structured Outputs to cross-pollinate layout cadence, typographic hierarchy, 60/30/10 WCAG AA color palettes, and explicit `anti_slop_rules` into `design_spec.json`.
4. **Stage 4 — Token-Locked Format Builders (`src/refcraft/builders/`)**
   - `web_builder.py` → Self-contained `index.html` locked to injected `:root` CSS variables and Google Fonts.
   - `pdf_builder.py` → Print-calibrated `document.html` (`@page` A4 + `break-inside: avoid`) rendered to `document.pdf` via Playwright headless Chromium.
   - `ppt_builder.py` → Structured `DeckPlan` JSON rendered into a 16:9 `deck.pptx` via `python-pptx` across 5 non-overlapping slide archetypes (`cover`, `split_metrics`, `two_column`, `table`, `closing`), paired with a 1:1 `slides_preview.html` Playwright mirror.
   - `apk_builder.py` → Jetpack Compose `apk_ui/Theme.kt` + `apk_ui/MainScreen.kt` paired with a `390x844` `apk_ui/preview.html` mirror.
5. **Stage 5 — Deterministic Quality Gate + Visual Self-Critique (`src/refcraft/quality_gate.py`, `src/refcraft/critic.py`)**
   Runs zero-token deterministic checks (WCAG AA contrast math, Chromium desktop/mobile horizontal overflow & slop copy checks, and `python-pptx` bounds/overlap inspection) alongside `GEMINI_CRITIC_MODEL` vision audits on rendered PNG previews (`1440x900`, `390x844`, A4 PDF pages, LibreOffice `soffice` or Playwright `slides_preview.html`), iterating up to `--max-rounds`.

---

## Setup (Windows PowerShell & Cross-Platform)

### 1. Create Virtual Environment & Install

**Windows 11 (PowerShell):**

```powershell
cd refcraft-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --prefer-binary --default-timeout=120 -e .
.\.venv\Scripts\playwright.exe install chromium
```

**macOS / Linux:**

```bash
cd refcraft-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --prefer-binary --default-timeout=120 -e .
playwright install chromium
```

> **Optional (for native LibreOffice PPTX conversion):** Install LibreOffice so `soffice` is available on `PATH` (on Windows: `winget install TheDocumentFoundation.LibreOffice`). When `soffice` is absent, RefCraft automatically uses its 1:1 Playwright `slides_preview.html` slide mirror for full-color `1280x720` previews (falling back to Pillow wireframes only when needed).

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and add your `GEMINI_API_KEY`:

**Windows PowerShell:**
```powershell
Copy-Item .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

Edit `.env` (gitignored and local-only):

```env
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-4-hydrogen
# Set GEMINI_CRITIC_MODEL=gemini-4-argon (or gemini-4-neon) on Paid Tier for stronger critique reasoning.
GEMINI_CRITIC_MODEL=gemini-4-hydrogen
TAVILY_API_KEY=
SERPER_API_KEY=
REFCRAFT_HTTP_TOKEN=
REFCRAFT_ALLOW_LOCAL_REFS=0
```

`TAVILY_API_KEY` and `SERPER_API_KEY` are optional—when omitted, RefCraft uses `ddgs` search automatically.

### 3. Free Tier Resilience & Privacy Notes

- **Rate-Limit Resilience:** RefCraft uses `gemini-4-hydrogen` by default for Free Tier compatibility, automatically retries transient `429` / `503` Gemini responses with exponential backoff + jitter, and falls back to `GEMINI_MODEL` (`gemini-4-hydrogen`) if a custom `GEMINI_CRITIC_MODEL` (such as `gemini-4-argon`) hits Free Tier quota caps (`limit: 0` / `429`). You can also pass `--max-rounds 1`.
- **Free Tier vs. Paid Tier Privacy:** Under Google's Gemini API *Unpaid Services* (Free Tier) terms, prompts, screenshots, and responses may be used to improve Google products and reviewed by human annotators; do not send confidential or proprietary data on an unpaid key. Linking a Cloud Billing account transitions usage to *Paid Services* data-governance terms.
- **Built-in Input, SSRF & Device Guards:** RefCraft scrubs accidental API keys, `Bearer` tokens, `?key=` query secrets, and user-home directory paths before calling Gemini, keeps Android `adb` device capture strictly opt-in (`--include-adb`), blocks loopback/private/link-local SSRF URLs and out-of-repo local file paths in MCP and Web UI modes unless `REFCRAFT_ALLOW_LOCAL_REFS=1` is set, and requires `REFCRAFT_HTTP_TOKEN` whenever binding `serve-mcp` or `ui` to a non-loopback host.

---

## CLI Usage

Run from inside `refcraft-agent/` using `.\.venv\Scripts\refcraft.exe` (or `refcraft` inside an activated `.venv`):

```powershell
# Inspect niche references and synthesize a DesignSpec without building
.\.venv\Scripts\refcraft.exe inspect-refs --format web --niche "architectural acoustic studio"

# Build a self-contained web landing page (with visual self-critique loop)
.\.venv\Scripts\refcraft.exe build --format web --niche "minimalist developer SaaS" --prompt "Landing page for a local-first API testing tool called PulseKit"

# Build an editorial A4 PDF briefing
.\.venv\Scripts\refcraft.exe build --format pdf --niche "grid engineering monograph" --prompt "Create a 4-page technical brief on regional HVDC grid balancing metrics."

# Build an executive 16:9 PPTX deck
.\.venv\Scripts\refcraft.exe build --format ppt --niche "clean energy series b pitch" --prompt "Build a 6-slide investor review covering Q4 grid telemetry milestones."

# Build Jetpack Compose Material 3 UI files + 390x844 mobile preview
.\.venv\Scripts\refcraft.exe build --format apk --niche "field technician telemetry app" --prompt "Design an Android substation diagnostic dashboard with live alerts."

# Pass custom reference URLs or local PDF/PPTX files and bypass cache
.\.venv\Scripts\refcraft.exe build --format web --niche "custom studio" --prompt "Editorial portfolio" --urls "https://example.com" --max-rounds 1 --no-cache

# Pin a bot-proof local reference screenshot (or URL / PDF / PPTX) for a niche
.\.venv\Scripts\refcraft.exe pin-ref --format web --niche "minimalist developer SaaS" --source path\to\reference.png --title "Favorite SaaS ref"
```

Outputs and `report.json` are saved under `./outputs/<timestamp>_<format>_<niche>/`.

### Local Web UI Workbench

Browse past runs, preview screenshots, inspect DesignSpecs/critiques, and launch new builds from your browser:

```powershell
.\.venv\Scripts\refcraft.exe ui --host 127.0.0.1 --port 8780
```

Non-loopback bindings refuse to start unless `REFCRAFT_HTTP_TOKEN` is set in `.env`.

---

## Using RefCraft across Antigravity, Claude & ChatGPT

Templates for all three clients live in `integrations/SKILL.md` and `integrations/mcp_configs.json`. Replace `<PATH_TO_REFCRAFT>` with your local `refcraft-agent` directory path.

### Google Antigravity
1. Copy `integrations/SKILL.md` to `%USERPROFILE%\.gemini\config\skills\refcraft\SKILL.md` (replacing `<PATH_TO_REFCRAFT>` with your local path).
2. Add the `antigravity_and_claude_desktop` entry from `integrations/mcp_configs.json` (pointing to `<PATH_TO_REFCRAFT>\.venv\Scripts\refcraft-mcp.exe`) to your MCP configuration.

### Claude Code & Claude Desktop
Share the Antigravity skill folder with zero duplicate files on Windows via a directory junction:

```cmd
mkdir "%USERPROFILE%\.claude\skills" 2>nul & mklink /J "%USERPROFILE%\.claude\skills\refcraft" "%USERPROFILE%\.gemini\config\skills\refcraft"
```

Register the stdio MCP server in Claude Code CLI:

```powershell
claude mcp add refcraft -- <PATH_TO_REFCRAFT>\.venv\Scripts\refcraft-mcp.exe
```

For Claude Desktop, paste the `antigravity_and_claude_desktop` block from `integrations/mcp_configs.json` into your Claude Desktop MCP settings.

### ChatGPT / Codex CLI (Streamable HTTP MCP)
Set `REFCRAFT_HTTP_TOKEN` in `.env` to protect the local HTTP endpoint with Bearer authentication, then launch the Streamable HTTP server:

```powershell
.\.venv\Scripts\refcraft.exe serve-mcp --transport streamable-http --host 127.0.0.1 --port 8765
```

Connect your MCP client to `http://127.0.0.1:8765/mcp` (exposing `refcraft_inspect_refs` and `refcraft_build`).

---

## Development & Verification

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
