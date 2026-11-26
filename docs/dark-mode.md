---
status: reference
summary: Light/dark theme, the sunrise/sunset schedule, the colour-token contract, and the accessibility baseline.
---

# Theme: light, dark, and sunrise/sunset

## What a household member sees

Settings → Display → **Theme**: *Light* (default), *Dark*, or *Sunrise / sunset*. The
last shows today's switch times under the control. The choice is viewer presentation,
stored per browser in `localStorage` (`mission-control.theme`) — the same class as the
colour-mode and week-start prefs. It never touches the server.

Dark is not night mode. Night mode (Display → Night mode) dims the *panel backlight*
through the backend; the dark theme changes the *pixels*. They compose: a dark theme on
a dimmed panel is the lowest-glare state the wall has.

## Sunrise / sunset

- `src/theme/sun.ts` is a pure function of (date, latitude, longitude): the standard
  sunrise equation, upper limb at −0.833° (refraction + solar radius), good to about a
  minute. Polar day/night resolve to all-light / all-dark.
- Coordinates come from backend config, `MISSION_CONTROL_LATITUDE` /
  `MISSION_CONTROL_LONGITUDE`, read once via `GET /api/location` (LAN-gated, read-only).
  The household is one place; the browser's geolocation is never asked (a kiosk prompt
  nobody can answer).
- Unset or unreachable → fixed 07:00 / 19:00, and Settings says so plainly.
- The app clock ticks every 30 s, so the switch lands within 30 s of the real time.
  Sun times are recomputed once per calendar day.
- `index.html` re-applies the last resolved theme before first paint, so a reload at
  night never flashes light.

## The colour-token contract (`App.css`)

- Every surface/text colour resolves through a custom property in `:root`. The dark
  theme is **only** a token block (`:root[data-theme='dark']`) — no per-rule dark
  overrides. A new rule uses existing tokens; a genuinely new colour role adds a token
  to *both* blocks.
- Roles: `--ink*` / `--muted` text, `--canvas` / `--surface` / `--warm` surfaces,
  `--line*` / `--hairline` rules; identity `--<name>` (marker fill), `--<name>-tint` +
  `--<name>-text` (event wash + its text); `--*-solid` fills that carry white text;
  `--on-ink` for text on an `--ink` fill (inverts in dark); `--danger-text`,
  `--error-text`, `--alert-*`, `--today-*`, `--focus`.
- Category colour stays data-driven: the text mix target `--category-mix-ink` flips
  from near-black to near-white so a provider hex stays readable on either surface.
- Deliberately *not* themed: sticky notes (paper is paper), photo/clip media and their
  scrims, the QR code (needs white for scanners), provider logo SVGs.

## Accessibility baseline

- Text tokens meet WCAG AA 4.5:1 against the surfaces they sit on, in both themes; the
  focus ring meets 3:1. The pass darkened `--muted`, `--ink-soft`, and the gold/fern/
  violet event text in light mode, and moved white-on-coral/fern controls to darker
  `--coral-solid` / `--fern-solid` fills (the old pairs were ~2.9–3.3:1).
- Coral used *as text* goes through `--coral-ink`, never the marker `--coral`.
- One visible focus ring for every focusable element, not just buttons.
- `prefers-reduced-motion` collapses animations and transitions app-wide (alarms keep
  their sound; they stop strobing).
- Modal sheets carry `aria-modal="true"`.

To re-check contrast after changing a token, compute the ratio of each text token
against its surface in both blocks (relative-luminance formula, WCAG 2.x).
