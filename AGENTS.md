# AGENTS.md — Air Mouse Repository Guide

## Repository Layout
- `air_mouse/` — ESP8266 Arduino firmware (`secrets.example.h` is the template; never commit `secrets.h`).
- `air_mouse.py` — Linux GTK4 / Libadwaita receiver + One Euro Filter + `/dev/uinput` injector.
- `flatpak/` — Flatpak manifest (`dev.dhyandev.AirMouse`).
- `web-flasher/` — Browser WebSerial ESP8266 flasher (`airmouseflasher.dhyandev.sbs`).
- `product website/` — TanStack Start + Nitro + Cloudflare Workers marketing site (`air-mouse.dhyandev.sbs`).
  - `src/data/air-mouse.ts` — Framework-agnostic product specs, FAQs, wiring, and nav data.
  - `src/lib/site-config.ts` — Centralized URLs, SEO metadata, and JSON-LD.
  - `src/components/site/` — Section-scoped UI components (`Nav`, `Hero`, `ProductDemo`, `HowItWorks`, `Specs`, `Calibration`, `Modes`, `Gallery`, `QuickStart`, `Community`, `Faq`, `FinalCta`).
  - `src/server.ts` — Cloudflare Workers SSR wrapper + `/health` endpoint.

## Verification Commands
- **Python receiver:** `python3 -m py_compile air_mouse.py`
- **Firmware:** `cp air_mouse/secrets.example.h air_mouse/secrets.h && arduino-cli compile --fqbn esp8266:esp8266:nodemcuv2 air_mouse`
- **Product website (run in `product website/`):**
  - `bun run typecheck`
  - `bun run lint` (must pass with 0 errors and 0 warnings)
  - `bun run test`
  - `bun run build`

## Invariants
- Never commit `air_mouse/secrets.h` or `.env` credentials.
- Never compress responses inside `src/server.ts` (Cloudflare edge compresses responses).
- Keep all micro-labels >= `12px` (`text-xs` / `0.75rem`) and ensure `375px` mobile viewports have zero element overlaps.
