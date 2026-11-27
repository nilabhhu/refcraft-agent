"""Stage 4 Web builder generating token-locked self-contained HTML/Tailwind pages."""

from __future__ import annotations

import html as html_lib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types

from refcraft.builders.base import (
    build_css_tokens,
    ensure_tokens_in_html,
    format_critique_patch,
    generate_content_with_retry,
    get_genai_client,
    is_hospitality_niche,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.cache import slugify
from refcraft.schemas import CritiqueResult, DesignSpec

_SCROLL_MARKER_TEMPLATE = "<!-- REFCRAFT_SCROLL_BAND_{index} -->"

_SCROLL_CSS = """<style id="refcraft-scroll-styles">
.rc-scroll-band {
  position: relative;
  min-height: 260vh;
  max-width: 1360px;
  margin: clamp(2rem, 5vw, 4.5rem) auto;
  padding: 0 clamp(1rem, 3vw, 2rem);
}
.rc-scroll-stage {
  position: sticky;
  top: 5rem;
  height: calc(100vh - 6.5rem);
  min-height: 420px;
  border-radius: 24px;
  overflow: hidden;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  box-shadow: var(--shadow-card, 0 20px 50px rgba(0, 0, 0, 0.14));
  isolation: isolate;
}
.rc-scroll-canvas,
.rc-scroll-fallback-img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  display: block;
}
.rc-scroll-fallback-img {
  display: none;
  object-fit: cover;
}
.rc-scroll-scrim {
  position: absolute;
  inset: 0;
  pointer-events: none;
  background: linear-gradient(
    180deg,
    color-mix(in srgb, var(--bg) 28%, transparent) 0%,
    transparent 34%,
    transparent 56%,
    color-mix(in srgb, var(--bg) 78%, transparent) 100%
  );
  z-index: 1;
}
.rc-scroll-topbar {
  position: absolute;
  top: clamp(0.875rem, 2vw, 1.5rem);
  left: clamp(0.875rem, 2vw, 1.5rem);
  right: clamp(0.875rem, 2vw, 1.5rem);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  z-index: 2;
}
.rc-scroll-pill,
.rc-scroll-status,
.rc-auto-loop-btn {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  padding: 0.45rem 0.9rem;
  border-radius: 9999px;
  border: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 88%, transparent);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 500;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  line-height: 1.2;
}
.rc-accent-dot {
  width: 7px;
  height: 7px;
  border-radius: 9999px;
  background: var(--accent);
  flex: none;
}
.rc-scroll-controls {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}
.rc-auto-loop-btn {
  cursor: pointer;
  transition: border-color 160ms ease, background-color 160ms ease, transform 160ms ease;
}
.rc-auto-loop-btn:hover {
  border-color: var(--accent);
}
.rc-auto-loop-btn[aria-pressed="true"] {
  background: var(--accent);
  color: var(--accent-ink);
  border-color: var(--accent);
}
.rc-kinetic-stage {
  position: absolute;
  inset: 4.5rem clamp(1.25rem, 4vw, 3.5rem) clamp(10.5rem, 22vh, 13.5rem) clamp(1.25rem, 4vw, 3.5rem);
  display: grid;
  place-items: center start;
  pointer-events: none;
  z-index: 2;
}
.rc-kinetic-beat {
  grid-area: 1 / 1;
  max-width: min(46rem, 100%);
  padding: clamp(0.85rem, 2vw, 1.5rem) clamp(1rem, 2.5vw, 1.75rem);
  border-radius: var(--radius-card, 16px);
  background: radial-gradient(
    120% 140% at 18% 50%,
    color-mix(in srgb, var(--bg) 78%, transparent) 0%,
    color-mix(in srgb, var(--bg) 42%, transparent) 68%,
    transparent 100%
  );
  opacity: 0;
  transform: translate3d(0, 28px, 0);
  will-change: transform, opacity;
}
.rc-kinetic-eyebrow {
  display: inline-block;
  margin-bottom: 0.45rem;
  font-family: var(--font-mono);
  font-size: 0.72rem;
  font-weight: 600;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--accent);
  will-change: transform, opacity;
}
.rc-kinetic-headline {
  margin: 0 0 0.5rem 0;
  font-family: var(--font-display);
  font-size: clamp(1.75rem, 4.4vw, 3.75rem);
  line-height: 1.04;
  letter-spacing: -0.025em;
  color: var(--ink);
  text-shadow: 0 2px 24px color-mix(in srgb, var(--bg) 70%, transparent);
  will-change: transform, opacity, clip-path;
}
.rc-kinetic-divider {
  width: min(8rem, 40%);
  height: 2px;
  margin: 0 0 0.6rem 0;
  background: var(--accent);
  transform-origin: left center;
  transform: scaleX(0.2);
  will-change: transform;
}
.rc-kinetic-subtext {
  margin: 0;
  max-width: 38ch;
  font-family: var(--font-body);
  font-size: clamp(0.92rem, 1.3vw, 1.08rem);
  line-height: 1.45;
  color: var(--ink);
  opacity: 0.9;
  will-change: transform, opacity;
}
.rc-scroll-card {
  position: absolute;
  left: clamp(0.875rem, 2vw, 1.5rem);
  bottom: clamp(0.875rem, 2vw, 1.5rem);
  width: min(28rem, calc(100% - 2 * clamp(0.875rem, 2vw, 1.5rem)));
  padding: clamp(1rem, 2vw, 1.4rem);
  border-radius: var(--radius-card, 16px);
  border: 1px solid var(--border);
  background: color-mix(in srgb, var(--surface) 90%, transparent);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  color: var(--ink);
  z-index: 3;
}
.rc-scroll-card-title {
  margin: 0 0 0.35rem 0;
  font-family: var(--font-display);
  font-size: clamp(1.1rem, 2vw, 1.5rem);
  line-height: 1.2;
  color: var(--ink);
}
.rc-scroll-card-caption {
  margin: 0 0 0.9rem 0;
  font-family: var(--font-body);
  font-size: 0.92rem;
  line-height: 1.45;
  color: var(--muted);
}
.rc-scroll-progress-track {
  width: 100%;
  height: 3px;
  border-radius: 9999px;
  background: color-mix(in srgb, var(--border) 85%, transparent);
  overflow: hidden;
}
.rc-scroll-progress-bar {
  width: 100%;
  height: 100%;
  border-radius: 9999px;
  background: var(--accent);
  transform-origin: left center;
  transform: scaleX(0);
  will-change: transform;
}
@media (max-width: 640px) {
  .rc-scroll-band {
    min-height: 210vh;
  }
  .rc-scroll-stage {
    top: 3.5rem;
    height: calc(100vh - 5rem);
    min-height: 380px;
    border-radius: 18px;
  }
  .rc-kinetic-stage {
    inset: 4.5rem 1rem 10rem 1rem;
  }
}
@media (prefers-reduced-motion: reduce) {
  .rc-scroll-band {
    min-height: auto;
  }
  .rc-scroll-stage {
    position: relative;
    top: 0;
    height: clamp(360px, 62vh, 640px);
  }
  .rc-scroll-canvas,
  .rc-auto-loop-btn {
    display: none;
  }
  .rc-scroll-fallback-img {
    display: block;
  }
  .rc-kinetic-beat {
    display: none;
    opacity: 1 !important;
    transform: none !important;
  }
  .rc-kinetic-beat[data-beat-index="0"] {
    display: block;
  }
  .rc-kinetic-eyebrow,
  .rc-kinetic-headline,
  .rc-kinetic-subtext {
    transform: none !important;
    clip-path: none !important;
  }
  .rc-kinetic-divider {
    transform: scaleX(1) !important;
  }
  .rc-scroll-progress-bar {
    transform: scaleX(1);
  }
}
</style>"""

_SCROLL_JS_TEMPLATE = """<script id="refcraft-scroll-engine">
(() => {{
  const BAND_DATA = {band_json};
  const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const bandEls = Array.from(document.querySelectorAll(".rc-scroll-band"));
  if (!bandEls.length || !BAND_DATA.length) return;

  const clamp01 = (v) => Math.max(0, Math.min(1, v));
  const smoothstep = (x) => {{
    const t = clamp01(x);
    return t * t * (3 - 2 * t);
  }};

  const states = bandEls.map((el, idx) => {{
    const meta = BAND_DATA[idx] || BAND_DATA[0];
    const frames = Array.isArray(meta.frames) ? meta.frames : [];
    const beatsMeta = Array.isArray(meta.kinetic_beats) ? meta.kinetic_beats : [];
    const canvas = el.querySelector(".rc-scroll-canvas");
    const ctx = canvas ? canvas.getContext("2d") : null;
    const pctEl = el.querySelector(".rc-scroll-pct");
    const barEl = el.querySelector(".rc-scroll-progress-bar");
    const loopBtn = el.querySelector(".rc-auto-loop-btn");
    const beatEls = Array.from(el.querySelectorAll(".rc-kinetic-beat")).map((beatEl, bIdx) => ({{
      root: beatEl,
      eyebrow: beatEl.querySelector(".rc-kinetic-eyebrow"),
      headline: beatEl.querySelector(".rc-kinetic-headline"),
      divider: beatEl.querySelector(".rc-kinetic-divider"),
      subtext: beatEl.querySelector(".rc-kinetic-subtext"),
      center: clamp01((Number((beatsMeta[bIdx] && beatsMeta[bIdx].at_percent) ?? beatEl.dataset.atPercent) || 50) / 100),
      style: String((beatsMeta[bIdx] && beatsMeta[bIdx].motion_style) || beatEl.dataset.motionStyle || "slide_up_mask"),
    }}));

    const state = {{
      el,
      canvas,
      ctx,
      pctEl,
      barEl,
      loopBtn,
      beatEls,
      frames,
      images: new Array(frames.length),
      loadedCount: 0,
      lastDrawn: -1,
      progress: 0,
      autoLoop: false,
      loopPhase: 0,
      lastTick: 0,
    }};

    const renderKineticBeats = (p) => {{
      if (reducedMotion || !state.beatEls.length) return;
      const halfWindow = 0.26;
      const firstCenter = state.beatEls[0].center;
      const lastCenter = state.beatEls[state.beatEls.length - 1].center;

      for (let i = 0; i < state.beatEls.length; i += 1) {{
        const b = state.beatEls[i];
        const rawDelta = p - b.center;
        let strength = clamp01(1 - Math.abs(rawDelta) / halfWindow);
        if (i === 0 && p <= firstCenter) {{
          strength = Math.max(strength, 0.92);
        }} else if (i === state.beatEls.length - 1 && p >= lastCenter) {{
          strength = Math.max(strength, 0.78);
        }}
        const smooth = smoothstep(strength);
        const signed = Math.max(-1.2, Math.min(1.2, rawDelta / halfWindow));

        b.root.style.opacity = smooth.toFixed(4);
        if (b.divider) {{
          b.divider.style.transform = `scaleX(${{(0.18 + 0.82 * smooth).toFixed(4)}})`;
        }}

        if (b.style === "horizontal_parallax") {{
          b.root.style.transform = "translate3d(0, 0, 0)";
          if (b.eyebrow) b.eyebrow.style.transform = `translate3d(${{(-signed * 54).toFixed(2)}}px, 0, 0)`;
          if (b.headline) {{
            b.headline.style.transform = `translate3d(${{(signed * 88).toFixed(2)}}px, 0, 0)`;
            b.headline.style.clipPath = "none";
          }}
          if (b.subtext) b.subtext.style.transform = `translate3d(${{(-signed * 36).toFixed(2)}}px, 0, 0)`;
        }} else if (b.style === "scale_focus") {{
          const scale = 0.90 + smooth * 0.12;
          const shiftY = (1 - smooth) * 16;
          b.root.style.transform = `translate3d(0, ${{shiftY.toFixed(2)}}px, 0) scale(${{scale.toFixed(4)}})`;
          if (b.eyebrow) b.eyebrow.style.transform = "translate3d(0, 0, 0)";
          if (b.headline) {{
            b.headline.style.transform = "translate3d(0, 0, 0)";
            b.headline.style.clipPath = "none";
          }}
          if (b.subtext) b.subtext.style.transform = "translate3d(0, 0, 0)";
        }} else if (b.style === "split_reveal") {{
          const spread = (1 - smooth) * 44 + Math.abs(signed) * 14;
          b.root.style.transform = "translate3d(0, 0, 0)";
          if (b.eyebrow) b.eyebrow.style.transform = `translate3d(${{(-spread).toFixed(2)}}px, 0, 0)`;
          if (b.headline) {{
            b.headline.style.transform = `translate3d(0, ${{(1 - smooth) * 18}}px, 0)`;
            b.headline.style.clipPath = "none";
          }}
          if (b.subtext) b.subtext.style.transform = `translate3d(${{spread.toFixed(2)}}px, 0, 0)`;
        }} else {{
          const shiftY = (1 - smooth) * 32;
          b.root.style.transform = `translate3d(0, ${{shiftY.toFixed(2)}}px, 0)`;
          if (b.eyebrow) b.eyebrow.style.transform = `translate3d(0, ${{((1 - smooth) * 12).toFixed(2)}}px, 0)`;
          if (b.headline) {{
            b.headline.style.transform = "translate3d(0, 0, 0)";
            b.headline.style.clipPath = `inset(0 0 ${{Math.round((1 - smooth) * 45)}}% 0)`;
          }}
          if (b.subtext) b.subtext.style.transform = `translate3d(0, ${{((1 - smooth) * 18).toFixed(2)}}px, 0)`;
        }}
      }}
    }};

    const updateHud = (p) => {{
      const clamped = clamp01(p);
      if (state.pctEl) state.pctEl.textContent = `${{Math.round(clamped * 100)}}%`;
      if (state.barEl) state.barEl.style.transform = `scaleX(${{clamped.toFixed(4)}})`;
      renderKineticBeats(clamped);
    }};

    const resizeCanvas = () => {{
      if (!state.canvas) return;
      const rect = state.canvas.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const targetW = Math.max(1, Math.round(rect.width * dpr));
      const targetH = Math.max(1, Math.round(rect.height * dpr));
      if (state.canvas.width !== targetW || state.canvas.height !== targetH) {{
        state.canvas.width = targetW;
        state.canvas.height = targetH;
        state.lastDrawn = -1;
      }}
    }};

    const pickBestLoadedIndex = (targetIdx) => {{
      const img = state.images[targetIdx];
      if (img && img.complete && img.naturalWidth > 0) return targetIdx;
      for (let offset = 1; offset < state.frames.length; offset += 1) {{
        const lo = targetIdx - offset;
        if (lo >= 0 && state.images[lo] && state.images[lo].complete && state.images[lo].naturalWidth > 0) return lo;
        const hi = targetIdx + offset;
        if (hi < state.images.length && state.images[hi] && state.images[hi].complete && state.images[hi].naturalWidth > 0) return hi;
      }}
      return -1;
    }};

    const drawFrameAtProgress = (p) => {{
      updateHud(p);
      if (reducedMotion || !state.ctx || !state.canvas || !state.frames.length) return;
      resizeCanvas();
      const targetIdx = Math.min(
        state.frames.length - 1,
        Math.max(0, Math.round(Math.max(0, Math.min(1, p)) * (state.frames.length - 1)))
      );
      const bestIdx = pickBestLoadedIndex(targetIdx);
      if (bestIdx < 0 || (bestIdx === state.lastDrawn && state.lastDrawn !== -1)) return;
      const img = state.images[bestIdx];
      if (!img) return;
      const cw = state.canvas.width;
      const ch = state.canvas.height;
      const iw = img.naturalWidth || img.width;
      const ih = img.naturalHeight || img.height;
      if (!cw || !ch || !iw || !ih) return;
      const scale = Math.max(cw / iw, ch / ih);
      const dw = iw * scale;
      const dh = ih * scale;
      const dx = (cw - dw) * 0.5;
      const dy = (ch - dh) * 0.5;
      state.ctx.clearRect(0, 0, cw, ch);
      state.ctx.drawImage(img, dx, dy, dw, dh);
      state.lastDrawn = bestIdx;
    }};

    const loadFrame = (frameIdx) => {{
      return new Promise((resolve) => {{
        if (frameIdx < 0 || frameIdx >= state.frames.length || state.images[frameIdx]) {{
          resolve();
          return;
        }}
        const img = new Image();
        img.decoding = "async";
        img.onload = () => {{
          state.images[frameIdx] = img;
          state.loadedCount += 1;
          if (frameIdx === 0 || Math.abs(frameIdx - Math.round(state.progress * (state.frames.length - 1))) <= 1) {{
            drawFrameAtProgress(state.autoLoop ? state.loopPhase : state.progress);
          }}
          resolve();
        }};
        img.onerror = () => resolve();
        img.src = state.frames[frameIdx];
      }});
    }};

    const preloadProgressively = async () => {{
      if (!state.frames.length) return;
      await loadFrame(0);
      if (reducedMotion) return;
      let cursor = 1;
      const concurrency = 4;
      const pump = async () => {{
        while (cursor < state.frames.length) {{
          const next = cursor;
          cursor += 1;
          await loadFrame(next);
        }}
      }};
      await Promise.all(Array.from({{ length: Math.min(concurrency, Math.max(1, state.frames.length - 1)) }}, pump));
    }};

    const computeScrollProgress = () => {{
      const rect = state.el.getBoundingClientRect();
      const total = Math.max(1, state.el.offsetHeight - window.innerHeight);
      return Math.max(0, Math.min(1, -rect.top / total));
    }};

    const setAutoLoop = (enabled) => {{
      state.autoLoop = enabled;
      if (state.loopBtn) {{
        state.loopBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
        state.loopBtn.textContent = enabled ? "❚❚ Pause Loop" : "▶ Auto Loop";
      }}
      if (enabled) {{
        state.loopPhase = state.progress;
        state.lastTick = performance.now();
        requestAnimationFrame(tickAutoLoop);
      }}
    }};

    const tickAutoLoop = (now) => {{
      if (!state.autoLoop || reducedMotion) return;
      const dt = Math.min(0.1, Math.max(0, (now - state.lastTick) / 1000));
      state.lastTick = now;
      state.loopPhase = (state.loopPhase + dt / 6.0) % 1.0;
      drawFrameAtProgress(state.loopPhase);
      requestAnimationFrame(tickAutoLoop);
    }};

    if (state.loopBtn) {{
      state.loopBtn.addEventListener("click", () => setAutoLoop(!state.autoLoop));
    }}

    state.drawFrameAtProgress = drawFrameAtProgress;
    state.computeScrollProgress = computeScrollProgress;
    state.setAutoLoop = setAutoLoop;
    preloadProgressively();
    drawFrameAtProgress(0);
    return state;
  }});

  let lastScrollY = window.scrollY || window.pageYOffset || 0;
  let rafScheduled = false;

  const syncAllBands = () => {{
    rafScheduled = false;
    for (const st of states) {{
      const p = st.computeScrollProgress();
      st.progress = p;
      if (!st.autoLoop) {{
        st.drawFrameAtProgress(p);
      }}
    }}
  }};

  window.addEventListener("scroll", () => {{
    const currentY = window.scrollY || window.pageYOffset || 0;
    if (Math.abs(currentY - lastScrollY) > 2) {{
      lastScrollY = currentY;
      for (const st of states) {{
        if (st.autoLoop) st.setAutoLoop(false);
      }}
    }}
    if (!rafScheduled) {{
      rafScheduled = true;
      requestAnimationFrame(syncAllBands);
    }}
  }}, {{ passive: true }});

  window.addEventListener("resize", () => {{
    for (const st of states) {{
      st.lastDrawn = -1;
      st.drawFrameAtProgress(st.autoLoop ? st.loopPhase : st.progress);
    }}
  }}, {{ passive: true }});

  syncAllBands();
}})();
</script>"""


def _default_band_beats(label: str, title: str, caption: str) -> list[dict[str, Any]]:
    """Synthesize clean default kinetic moving-text beats when a band has no explicit beats."""
    clean_label = label or "01 / SIGNATURE CRAFT"
    clean_title = title or "Continuous Reveal"
    clean_cap = caption or "Scroll through the scene or toggle Auto Loop for smooth playback."
    return [
        {
            "at_percent": 12,
            "eyebrow": clean_label,
            "headline": clean_title,
            "subtext": clean_cap,
            "motion_style": "slide_up_mask",
        },
        {
            "at_percent": 52,
            "eyebrow": "ARCHITECTURAL PACE",
            "headline": "Tactile Detail In Motion",
            "subtext": "Every transition locks directly to your DesignSpec hierarchy.",
            "motion_style": "horizontal_parallax",
        },
        {
            "at_percent": 84,
            "eyebrow": "OPTICAL FINISH",
            "headline": "Precision Scroll Cadence",
            "subtext": "Scrub manually or engage Auto Loop for uninterrupted inspection.",
            "motion_style": "scale_focus",
        },
    ]


def _normalize_scroll_bands(
    scroll_bands: list[dict[str, Any]],
    out_dir: Path | None,
) -> list[dict[str, Any]]:
    """Validate max 4 bands, stage frames into ``out_dir/frames/<band_id>``, and normalize kinetic beats."""
    if len(scroll_bands) > 4:
        raise ValueError(f"RefCraft supports at most 4 scroll bands per page, got {len(scroll_bands)}")

    normalized: list[dict[str, Any]] = []
    resolved_out = out_dir.resolve() if out_dir is not None else None

    for idx, raw_band in enumerate(scroll_bands, start=1):
        band_id = slugify(str(raw_band.get("band_id") or f"band-{idx:02d}"), max_length=32, context="band")
        label = str(raw_band.get("label") or f"{idx:02d} / SIGNATURE MOTION").strip()
        title = str(raw_band.get("title") or f"Sequence {idx:02d}").strip()
        caption = str(raw_band.get("caption") or "").strip()
        frames = [str(f).replace("\\", "/") for f in raw_band.get("frames", []) if str(f).strip()]

        raw_beats = raw_band.get("kinetic_beats") or []
        beats: list[dict[str, Any]] = []
        for b_idx, beat in enumerate(raw_beats):
            if hasattr(beat, "model_dump"):
                beat_dict = beat.model_dump()
            elif isinstance(beat, dict):
                beat_dict = beat
            else:
                continue
            beats.append(
                {
                    "at_percent": max(0, min(100, int(beat_dict.get("at_percent", 15 + b_idx * 35)))),
                    "eyebrow": str(beat_dict.get("eyebrow") or label).strip(),
                    "headline": str(beat_dict.get("headline") or title).strip(),
                    "subtext": str(beat_dict.get("subtext") or caption).strip(),
                    "motion_style": str(beat_dict.get("motion_style") or "slide_up_mask").strip(),
                }
            )
        if not beats:
            beats = _default_band_beats(label, title, caption)
        beats.sort(key=lambda item: item["at_percent"])

        base_dir_val = raw_band.get("base_dir")
        if resolved_out is not None and base_dir_val and frames:
            src_base = Path(str(base_dir_val)).resolve()
            if src_base != resolved_out:
                target_frames_dir = out_dir / "frames" / band_id  # type: ignore[operator]
                copied_frames: list[str] = []
                for rel_frame in frames:
                    src_file = src_base / rel_frame
                    if not src_file.is_file():
                        copied_frames.append(rel_frame)
                        continue
                    target_frames_dir.mkdir(parents=True, exist_ok=True)
                    dest_file = target_frames_dir / src_file.name
                    if not dest_file.exists():
                        shutil.copy2(src_file, dest_file)
                    copied_frames.append(f"frames/{band_id}/{dest_file.name}")
                frames = copied_frames

        normalized.append(
            {
                "band_id": band_id,
                "label": label,
                "title": title,
                "caption": caption,
                "frames": frames,
                "kinetic_beats": beats,
            }
        )
    return normalized


def _render_kinetic_beats_markup(beats: list[dict[str, Any]]) -> str:
    """Render semantic DOM overlays driven at 60fps by the GPU scroll-scrubbed engine."""
    beat_nodes: list[str] = []
    for b_idx, beat in enumerate(beats):
        at_pct = int(beat.get("at_percent", 15))
        style_attr = html_lib.escape(str(beat.get("motion_style") or "slide_up_mask"), quote=True)
        eyebrow = html_lib.escape(str(beat.get("eyebrow") or ""), quote=False)
        headline = html_lib.escape(str(beat.get("headline") or ""), quote=False)
        subtext = html_lib.escape(str(beat.get("subtext") or ""), quote=False)
        sub_html = f'<p class="rc-kinetic-subtext">{subtext}</p>' if subtext else ""
        beat_nodes.append(
            f'      <article class="rc-kinetic-beat" data-beat-index="{b_idx}" '
            f'data-at-percent="{at_pct}" data-motion-style="{style_attr}">\n'
            f'        <span class="rc-kinetic-eyebrow">{eyebrow}</span>\n'
            f'        <h3 class="rc-kinetic-headline">{headline}</h3>\n'
            '        <div class="rc-kinetic-divider" aria-hidden="true"></div>\n'
            f"        {sub_html}\n"
            "      </article>"
        )
    return "\n".join(beat_nodes)


def _render_scroll_band_markup(band: dict[str, Any], zero_index: int) -> str:
    """Build semantic HTML markup for one sticky scroll-scrubbed canvas band."""
    band_id = html_lib.escape(str(band["band_id"]), quote=True)
    label = html_lib.escape(str(band["label"]), quote=False)
    title = html_lib.escape(str(band["title"]), quote=False)
    caption = html_lib.escape(str(band["caption"]), quote=False)
    aria_title = html_lib.escape(str(band["title"]), quote=True)
    frames = band.get("frames") or []
    first_frame_attr = html_lib.escape(str(frames[0]), quote=True) if frames else ""

    fallback_img = (
        f'<img class="rc-scroll-fallback-img" src="{first_frame_attr}" alt="{aria_title}" loading="eager">'
        if first_frame_attr
        else ""
    )
    caption_html = f'<p class="rc-scroll-card-caption">{caption}</p>' if caption else ""
    kinetic_html = _render_kinetic_beats_markup(band.get("kinetic_beats") or [])

    return (
        f'<section class="rc-scroll-band" data-band-index="{zero_index}" data-band-id="{band_id}">\n'
        '  <div class="rc-scroll-stage">\n'
        f'    <canvas class="rc-scroll-canvas" aria-label="{aria_title} interactive frame sequence"></canvas>\n'
        f"    {fallback_img}\n"
        '    <div class="rc-scroll-scrim" aria-hidden="true"></div>\n'
        '    <div class="rc-scroll-topbar">\n'
        f'      <span class="rc-scroll-pill"><span class="rc-accent-dot" aria-hidden="true"></span>{label}</span>\n'
        '      <div class="rc-scroll-controls">\n'
        '        <span class="rc-scroll-status" aria-live="polite">SCROLL TO EXPLORE <span class="rc-scroll-pct">0%</span></span>\n'
        '        <button type="button" class="rc-auto-loop-btn" aria-pressed="false">▶ Auto Loop</button>\n'
        "      </div>\n"
        "    </div>\n"
        '    <div class="rc-kinetic-stage">\n'
        f"{kinetic_html}\n"
        "    </div>\n"
        '    <div class="rc-scroll-card">\n'
        f'      <h3 class="rc-scroll-card-title">{title}</h3>\n'
        f"      {caption_html}\n"
        '      <div class="rc-scroll-progress-track" aria-hidden="true">'
        '<div class="rc-scroll-progress-bar"></div></div>\n'
        "    </div>\n"
        "  </div>\n"
        "</section>"
    )


def inject_scroll_bands_into_html(
    html: str,
    scroll_bands: list[dict[str, Any]],
    out_dir: Path | None = None,
) -> str:
    """Inject multi-band scroll-scrubbed canvas CSS, sections, and JS into HTML deterministically."""
    if not scroll_bands:
        return html

    normalized = _normalize_scroll_bands(scroll_bands, out_dir=out_dir)

    updated = html
    unplaced: list[str] = []
    for zero_idx, band in enumerate(normalized):
        markup = _render_scroll_band_markup(band, zero_idx)
        marker = _SCROLL_MARKER_TEMPLATE.format(index=zero_idx + 1)
        if marker in updated:
            updated = updated.replace(marker, markup, 1)
        else:
            unplaced.append(markup)

    if unplaced:
        section_close_matches = list(re.finditer(r"</section>", updated, flags=re.IGNORECASE))
        if section_close_matches:
            # Spread unplaced bands cleanly across existing section boundaries so bands stay interleaved.
            anchor_indices: list[int] = []
            step = max(1, len(section_close_matches) // len(unplaced))
            for k in range(len(unplaced)):
                match_idx = min(len(section_close_matches) - 1, k * step)
                anchor_indices.append(section_close_matches[match_idx].end())
            # Insert from back to front to preserve character offsets.
            paired = sorted(zip(anchor_indices, unplaced), key=lambda pair: pair[0], reverse=True)
            for pos, markup in paired:
                updated = f"{updated[:pos]}\n{markup}\n{updated[pos:]}"
        else:
            body_close = re.search(r"</body>", updated, flags=re.IGNORECASE)
            joined = "\n".join(unplaced)
            if body_close:
                pos = body_close.start()
                updated = f"{updated[:pos]}\n{joined}\n{updated[pos:]}"
            else:
                updated = f"{updated}\n{joined}"

    if 'id="refcraft-scroll-styles"' not in updated:
        head_close = re.search(r"</head>", updated, flags=re.IGNORECASE)
        if head_close:
            pos = head_close.start()
            updated = f"{updated[:pos]}\n{_SCROLL_CSS}\n{updated[pos:]}"
        else:
            updated = f"{_SCROLL_CSS}\n{updated}"

    safe_json = json.dumps(normalized, ensure_ascii=False).replace("</", "<\\/")
    script_block = _SCROLL_JS_TEMPLATE.format(band_json=safe_json)
    if 'id="refcraft-scroll-engine"' not in updated:
        body_close = re.search(r"</body>", updated, flags=re.IGNORECASE)
        if body_close:
            pos = body_close.start()
            updated = f"{updated[:pos]}\n{script_block}\n{updated[pos:]}"
        else:
            updated = f"{updated}\n{script_block}"

    return updated


def _build_web_prompt(
    user_prompt: str,
    spec: DesignSpec,
    tokens_block: str,
    critique_feedback: CritiqueResult | None,
    scroll_bands: list[dict[str, Any]] | None = None,
) -> str:
    """Construct the constrained web generation prompt anchored to DesignSpec tokens."""
    cadence_lines = "\n".join(f"  {i}. {sec}" for i, sec in enumerate(spec.section_cadence, start=1))
    if not cadence_lines:
        cadence_lines = "  1. asymmetric-hero\n  2. structured-proof\n  3. editorial-showcase\n  4. compact-footer"

    anti_slop_lines = "\n".join(f"  - {rule}" for rule in spec.anti_slop_rules)
    if not anti_slop_lines:
        anti_slop_lines = "  - Avoid generic purple/cyan gradients, identical 3-card emoji grids, and filler slogans."

    scroll_section = ""
    if scroll_bands:
        band_lines = []
        for idx, band in enumerate(scroll_bands[:4], start=1):
            marker = _SCROLL_MARKER_TEMPLATE.format(index=idx)
            band_lines.append(
                f"  - Place `{marker}` verbatim at an editorial beat for `{band.get('label', idx)}` — "
                f"\"{band.get('title', f'Band {idx}')}\"."
            )
        scroll_section = (
            "\n\nINTERLEAVED SCROLL-SCRUBBED STORY BANDS (MANDATORY PLACEHOLDERS):\n"
            "Do NOT hand-code any `<canvas>` video scrubber or scroll script yourself — RefCraft injects the verified "
            "DesignSpec-styled canvas engine directly at these HTML comments:\n"
            + "\n".join(band_lines)
            + "\nPlace each comment BETWEEN distinct narrative/spec sections (e.g. band 1 right after hero, remaining bands "
            "interleaved between proof, detail, and closing editorial sections), never stacked back-to-back."
        )

    critique_patch = format_critique_patch(critique_feedback)
    critique_section = f"\n\n{critique_patch}" if critique_patch else ""

    safe_prompt = redact_sensitive_text(user_prompt.strip())
    is_hospitality = is_hospitality_niche(spec.niche, safe_prompt)
    secondary_filter_examples = "dietary, sort, tags" if is_hospitality else "sort, tags, attributes"
    item_kind_examples = "catalog item, menu dish, or listing" if is_hospitality else "catalog item, entry, or feature row"
    metric_label = "price/metric" if is_hospitality else "metric/value"
    focal_examples = (
        "Featured Tasting Highlight or Order Summary"
        if is_hospitality
        else "Featured Case Study or Summary Highlight"
    )
    banned_copy_examples = (
        "'Artisan X, Y glaze, spiced Z.', cliché buzzwords ('Artisan', 'Curated', 'Crafted', 'Elevated', '& Ember'), "
        "database-style section codes ('Menu Table 07')"
        if is_hospitality
        else "'Fast sync, clean UI, smart AI.', cliché buzzwords ('Next-gen', 'Seamless', 'Curated', 'Elevated'), "
        "database-style section codes ('Section Table 07')"
    )

    return (
        "You are an expert design engineer building a self-contained single-file `index.html` web artifact.\n"
        "Apply disciplined editorial layout pacing, optical typography, crisp hairline borders, and tactile "
        "restraint. You MUST obey the DesignSpec tokens below verbatim — zero drift.\n\n"
        f"NICHE: {spec.niche}\n"
        f"USER BRIEF: {safe_prompt}\n\n"
        "REQUIRED HEAD TOKEN BLOCK (include verbatim inside <head> alongside Tailwind CDN):\n"
        '<script src="https://cdn.tailwindcss.com"></script>\n'
        f"{tokens_block}\n\n"
        "DESIGN SPECIFICATION CONSTRAINTS:\n"
        f"- Primary grid columns: {spec.grid_columns}\n"
        f"- Display font: {spec.typography.display_font} (h1={spec.typography.h1_size}, tracking={spec.typography.letter_spacing_display})\n"
        f"- Section H2 size: {spec.typography.h2_size}\n"
        f"- Body font: {spec.typography.body_font} (size={spec.typography.body_size}, line-height={spec.typography.line_height})\n"
        f"- Mono font: {spec.typography.mono_font} (for tabular numbers, badges, metadata, metrics)\n"
        "- Tailwind typography sizing rule: ALWAYS size display headings with `text-[length:var(--h1-size)]` and "
        "`text-[length:var(--h2-size)]` (NEVER write `text-[var(--h1-size)]`, which Tailwind treats as a text color).\n"
        f"- Surface palette: bg={spec.palette.bg}, surface={spec.palette.surface}, surface_alt={spec.palette.surface_alt}, "
        f"ink={spec.palette.ink}, muted={spec.palette.muted}, accent={spec.palette.accent}, accent_ink={spec.palette.accent_ink}, border={spec.palette.border}\n"
        f"- Card radius: {spec.border_radius_card}; elevation style: {spec.shadow_style}\n"
        "- Required section cadence (render in exact order):\n"
        f"{cadence_lines}\n"
        "- Mandatory Anti-Slop Rules:\n"
        f"{anti_slop_lines}\n\n"
        "DOMAIN-NATIVE ANTI-BOXY LAYOUT DIRECTIVES (CRITICAL — ELIMINATE CRUD TEMPLATE SLOP):\n"
        "- Category & Filter Controls: Render a SINGLE horizontal borderless typographic tab strip (text-only links/tabs "
        f"with an animated active underline indicator, max 1 row). Tuck secondary filters ({secondary_filter_examples}) into a "
        "sleek minimal inline toggle or quiet text links and a bottom-border-only search field — NEVER render stacked rows "
        "of outlined/bordered rectangular buttons or filter pills.\n"
        f"- Open-Canvas Item & Catalog Lists: NEVER wrap every {item_kind_examples} in identical white "
        "bordered rectangular cards inside a rigid multi-column CRUD grid. Default to open canvas composition: generous "
        "whitespace, 2-column or clean editorial rows separated ONLY by `1px` warm hairline horizontal dividers (`border-b "
        "var(--border)`), crisp typographic hierarchy (item title + evocative human description + tabular right-aligned "
        f"{metric_label}), and borderless editorial imagery with generous aspect ratios. Reserve `var(--surface)` boxed cards "
        f"strictly for 1–2 special focal callouts (e.g. a {focal_examples}), never every row.\n"
        "- Tactile Inline Action Controls: Avoid heavy dark solid rectangular `+ Add` buttons paired with bordered "
        "sliders/icon boxes. Use quiet, tactile inline controls — an underlined `Add +` link or clean hairline circular "
        "`+` button that smoothly transitions into a compact inline `− 1 +` stepper on click.\n\n"
        "CRAFT & COPY RULES:\n"
        "1. Use CSS variables (`var(--bg)`, `var(--surface)`, `var(--surface-alt)`, `var(--ink)`, `var(--muted)`, "
        "`var(--accent)`, `var(--accent-ink)`, `var(--border)`, `var(--font-display)`, `var(--font-body)`, "
        "`var(--font-mono)`, `var(--radius-card)`, `var(--shadow-card)`) across layout surfaces and typography.\n"
        "2. Write warm, natural, domain-authentic copy tailored to the user brief with varied sentence cadence. NEVER use "
        f"Lorem Ipsum, formulaic 3-noun comma lists ({banned_copy_examples}), or cliché slogans "
        "('Unlock the future of...', 'Supercharge your workflow', 'Next-gen AI...').\n"
        "3. Never reference external unverified image URLs that could 404; use clean inline SVGs, structured data tables, "
        "editorial diagrams, or crisp CSS geometric compositions instead.\n"
        "4. Ensure WCAG AA contrast (>= 4.5:1) on all body text, buttons, and subtle muted captions, plus responsive "
        "layout at both 1440px desktop and 390px mobile viewports.\n"
        "5. Output ONLY complete, valid HTML starting with `<!DOCTYPE html>` and no markdown fences."
        f"{scroll_section}"
        f"{critique_section}"
    )


_TAILWIND_VAR_SIZE_RE = re.compile(r"\btext-\[var\(--(h1-size|h2-size|body-size)\)\]")


def _fix_tailwind_size_classes(html: str) -> str:
    """Rewrite Tailwind text-[var(--h1-size)] color-ambiguity bug into text-[length:var(--h1-size)]."""
    return _TAILWIND_VAR_SIZE_RE.sub(r"text-[length:var(--\1)]", html)


def build_web(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    critique_feedback: CritiqueResult | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
    scroll_bands: list[dict[str, Any]] | None = None,
) -> Path:
    """Generate a token-locked self-contained index.html in out_dir and return its Path."""
    if scroll_bands and len(scroll_bands) > 4:
        raise ValueError(f"RefCraft supports at most 4 scroll bands per page, got {len(scroll_bands)}")

    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    tokens_block = build_css_tokens(spec)
    prompt = _build_web_prompt(user_prompt, spec, tokens_block, critique_feedback, scroll_bands=scroll_bands)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.35),
    )

    raw_html = getattr(response, "text", None)
    if not raw_html or not str(raw_html).strip():
        raise ValueError("Gemini returned empty HTML during Web generation.")

    html = strip_code_fences(str(raw_html))
    html = _fix_tailwind_size_classes(html)
    html = ensure_tokens_in_html(html, tokens_block)

    out_dir.mkdir(parents=True, exist_ok=True)
    if scroll_bands:
        html = inject_scroll_bands_into_html(html, scroll_bands, out_dir=out_dir)

    out_path = out_dir / "index.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path


__all__ = ["build_web", "inject_scroll_bands_into_html"]
