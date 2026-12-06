# Design Reference Analysis — Ardia (`ardia.png`)

## 0. Reference Asset Audit & Video Limitation

- **Supplied video (`/mnt/data/ardia_1.mp4` / uploaded `media_1796554242478_af179a3c.mp4` / `/home/dhyandevp/Downloads/ardia_1.mp4`)**:
  - Size: `4,547` bytes.
  - Format inspection (`file`, `ffprobe`): **Not a valid MP4 video.** It is an HTML document (`<!DOCTYPE html> ... <title>Attention Required! | Cloudflare</title>`); `ffprobe` reports `moov atom not found / Invalid data found when processing input`.
  - Per Phase 1.2 protocol, this Cloudflare block page is rejected as a visual reference and reported explicitly. All visual, structural, typographic, and color measurements are extracted from the full-resolution reference screenshot (`/home/dhyandevp/Downloads/ardia.png`, `1920 × 12343` px, 8-bit sRGB PNG, 4.4 MiB; uploaded preview `media_1796554242802_863ff814.png` is `159 × 1024`).
  - **Motion limitation**: Because the supplied `.mp4` is a Cloudflare HTML block page rather than a screen recording, exact scroll-triggered keyframes and video playback timings cannot be measured from video frames; standard subtle scroll/hover polish and existing Air Mouse micro-interactions are implemented with `prefers-reduced-motion` support and documented in `docs/visual-match-report.md`.

---

## 1. Overall Design Language

- **Aesthetic**: Editorial impasto oil-painting meets tactile craft-paper engineering showcase.
- **Signature visual markers**:
  1. **Impasto oil-paint canvas texture** across every full-bleed section (`0` flat sterile SaaS bands).
  2. **Continuous tonal journey** from sunlit daytime meadow (`#f1ece2` / `#ebcf96`) → warm terracotta rose (`#d7a094`) → deep dusk plum (`#473967`) → twilight indigo (`#383c68`) → midnight starfield (`#162038` → `#0e1527`).
  3. **Painterly torn-paper & brushstroke transitions** between bands (grass-blade cream edge under the hero, torn-paper deckle edge entering Rose and Plum sections, hairline rules inside dark indigo sections).
  4. **Strict `1360px` container grid** (`x = 280..1640` at `1920px` viewport, `20px` gutters, 4-column and 2-column alignments).
  5. **Editorial bold grotesque display typography** (`-0.04em` tight tracking, heavy `700`/`800` weight, period-terminated headings: `Touch grass.`, `CLI.`, `Benchmarks.`, `What people say.`, `Fair questions.`, `Better view.`, `Painted by many hands.`, `Paid for by a few more.`, `Just a browser.`).
  6. **Tactile paper cards** (`#f7f0df` / `#f5f0e6` / `#ece9dc`, subtle hairline border, crisp dark pill badges, textured horizontal progress bars, stamped badges).

---

## 2. Full Section Inventory (1920 × 12343 Reference)

| # | Reference Section | Y Range (px) | Height (px) | Background / Texture | Air Mouse Equivalent |
|---|---|---:|---:|---|---|
| 0 | **Top Navigation Bar** | `0–62` | `62` | Full-width `#f1ece2` / `#e9e4db` warm canvas bar, hairline bottom | Full-width bar: Logo + `Air Mouse`, 5 nav links, GitHub + MIT badge, Yellow `Web Flasher` pill, Black `Get Started` pill |
| 1 | **Hero (`Touch grass.`)** | `62–1070` | `1008` | Full-bleed oil-painted sky, glowing sun (right), rolling green hills, foreground meadow + sketchy cream grass transition | H1 `Point` / `in air.` (`~120px`), frosted linen subtitle card, 2 split-divider pill CTAs (`Get Started \| Flatpak & Source`, `Web Flasher \| WebSerial`), painted ESP8266+MPU-6050 in meadow |
| 2 | **Interactive Showcase** | `1070–2250` | `1180` | `#f1ece2` textured linen canvas; centered `1360px` rounded-2xl painted meadow frame + floating app window + bottom button | Floating black callout badge (`NOT A SCREENSHOT. GO ON, CLICK AROUND`), interactive GTK4 / Libadwaita window with clickable sidebar tabs (`Receiver`, `Balloon Pop`, `Wiring`, `Demo Video`, `Controls`), bottom `Try Balloon Calibration` button |
| 3 | **Pipeline & Architecture (`CLI.`)** | `2250–3320` | `1070` | `#f1e7d4` → `#ecd3a0` textured warm cream-to-straw gradient | Eyebrow `● HARDWARE TO KERNEL`, H2 `Pipeline.`, subtitle, 3-item legend, 2 side-by-side paper cards (`Signal & Filter Pipeline` + `Tap & Hold Button Cadence`), hairline divider, `THE SMALL PRINT` 2-col footnotes + GitHub link |
| 4 | **Technical Specs Bento (`Benchmarks.`)** | `3320–5330` | `2010` | `#ebcf96` → `#e0b382` warm ochre impasto canvas | Eyebrow `● VERIFIED IN HARDWARE & CODE`, H2 `Specs.`, 4-column irregular bento grid (`4` rows × `~350px` height, `20px` gap): `125 Hz` Wi-Fi UDP (2-col), `20 Hz` DLPF, `100 ms` Click Freeze, `2.5 s` Drift Zero, `115200` USB Serial (2-col), `/dev/uinput`, `4 Wires` Pinout (2-col), `150 ms` Tap Window, `0 ms` Lock, `~$8` Parts (`PARTS` stamp), `4-Axis` Balloon Pop (2-col), `THE SMALL PRINT` column |
| 5 | **Real Hardware & Build (`What people say.`)** | `5330–7050` | `1720` | `#d7a094` dusty rose impasto canvas with torn-paper top edge | Eyebrow `● REAL HARDWARE & BUILD`, H2 `In the build.`, 2-column torn-paper cards (`282px` top pair featuring real hardware photos & receiver highlights + `4` rows of `160px` torn-paper engineering & real-world build notes with component tags) |
| 6 | **FAQ (`Fair questions.`)** | `7050–8260` | `1210` | `#473967` deep plum impasto canvas with jagged torn-paper top edge | Asymmetric 2-col (`42%` / `58%`): Left `● FAQ` + H2 `Fair questions.`; Right stacked accessible Q&A accordion items |
| 7 | **Quick Start & Emblem (`Better view.`)** | `8260–9550` | `1290` | `#3d3864` → `#343c68` twilight indigo impasto canvas | Left column: `● LINUX WAYLAND & X11`, H2 `Better` / `control.`, split yellow `Download Flatpak \| x86_64` + split dark `Web Flasher \| WebSerial`, GitHub links, interactive `[Wayland \| X11]` + `[1. Clone] [2. Flash] [3. Perms] [4. Run]` command selector with Copy button. Right column: 3D oil-painted glowing sun over sculpted green hills emblem |
| 8 | **Open Source & Gallery (`Painted by many hands.`)** | `9550–10400` | `850` | `#283b63` deep slate blue impasto canvas | `● OPEN SOURCE`, H2 `Built in` / `the open.`, circular contributor/stack avatars + real hardware prototype photo strip + `Pick a good first issue` & `Read the contributing guide` links |
| 9 | **Connection Modes & Stack (`Paid for by a few more.`)** | `10400–11350` | `950` | `#1d2b4c` deep navy impasto canvas | `● CONNECTION MODES`, H2 `Wired or` / `wireless.`, 2 glass-bordered cards (`Wi-Fi UDP :4210` vs `USB Serial 115200`), `TESTED ENVIRONMENTS` pill chips, yellow `★ Star on GitHub` pill CTA |
| 10 | **Closing Display & Footer (`Just a browser.`)** | `11350–12343` | `993` | `#162038` → `#0e1527` midnight impasto canvas with golden star speckles | Giant display `Just an ` (white) + `air mouse.` (gold `#f4b932`), hairline divider, 3-column footer (`PROJECT` underlined link stack, `NOTES`, `BUILT ON`) |

---

## 3. Color Palette (Sampled Hex Tokens)

- **Canvases / Section Backgrounds**:
  - `--ref-nav-bg`: `#e9e4db` / `#f1ece2`
  - `--ref-linen`: `#f1ece2`
  - `--ref-cream`: `#f1e7d4`
  - `--ref-straw`: `#ecd3a0`
  - `--ref-ochre-top`: `#eacc90`
  - `--ref-ochre-bottom`: `#e0b382`
  - `--ref-rose`: `#d7a094`
  - `--ref-plum`: `#473967`
  - `--ref-indigo`: `#383c68`
  - `--ref-slate`: `#283b63`
  - `--ref-navy`: `#1d2b4c`
  - `--ref-midnight-top`: `#1b2847`
  - `--ref-midnight-bottom`: `#0e1527`
- **Surfaces / Cards**:
  - `--ref-card-cream`: `#f7f0df`
  - `--ref-card-chart`: `#f7f3e8`
  - `--ref-card-torn`: `#f2ede3`
  - `--ref-hero-frost`: `rgba(241, 236, 226, 0.78)`
- **Ink & Accents**:
  - `--ref-ink`: `#181715`
  - `--ref-ink-muted`: `#57534a`
  - `--ref-forest`: `#1f4536`
  - `--ref-meadow`: `#4d6b3c`
  - `--ref-terracotta`: `#9b4e34`
  - `--ref-gold`: `#f4b932`
  - `--ref-gold-deep`: `#d4952b`
  - `--ref-white`: `#f7f4ec`
  - `--ref-lavender`: `#cfc8e0`

---

## 4. Typography & Layout Measurements

- **Container**: `max-w-[1360px]` centered (`280px` side margins at `1920px` viewport), `gap-5` (`20px`) between grid columns.
- **Display Font**: Bold geometric grotesque (`Plus Jakarta Sans` / `Inter` weight `700`/`800`, `-0.045em` letter-spacing, `leading-[0.9]`).
  - Hero H1: `clamp(3.75rem, 6.4vw, 7.6rem)` (`~122px` at `1920px`).
  - Section H2: `clamp(2.75rem, 4.2vw, 4.5rem)` (`~72px` at `1920px`).
  - Closing Display (`Just an air mouse.`): `clamp(3rem, 5.8vw, 7rem)` (`~112px`).
- **Body Font**: `Inter`, `16px–18px`, `leading-[1.5]`.
- **Eyebrow / Labels**: `JetBrains Mono` / uppercase sans, `12px` (`0.75rem`), `letter-spacing: 0.12em`, preceded by a `10px × 7px` painted oval pigment dot.
- **Buttons**:
  - Split-divider action buttons (`rounded-lg`, `h-[48px]`, internal vertical divider separating primary label from secondary spec tag like `Flatpak & Source` or `WebSerial`).
  - Nav pills (`rounded-full`, `h-[34px]`, `px-4`, `text-[13px] font-medium`).
