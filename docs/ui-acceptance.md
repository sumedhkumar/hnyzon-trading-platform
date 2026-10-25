# UI acceptance checklist (FR-M10)

The acceptance heuristic: **a new user can answer, within 10 seconds of opening the dashboard, "Is the system safe? What did it decide? Why?"**
The Overview page is built around exactly those three questions (`1. Is the system safe? 2. What did it decide? 3. Why?`).

## The 10-second test (do it with someone who has never seen the app)
| # | Ask | Pass when they point at | Automated proof |
|---|---|---|---|
| 1 | "Is it safe to leave running?" | the coloured banner at the top of Overview and the badge in the top bar (Safe / Needs attention / Blocked) | `e2e/pages.spec.ts` (overview), `shell.test.tsx` |
| 2 | "Which account and environment is this?" | the PAPER / DEMO / LIVE badge - the same place on every page | `e2e/pages.spec.ts` (13 pages), `shell.test.tsx` |
| 3 | "What happened today?" | the "Today" card and the recent-decisions table | `shell.test.tsx` |
| 4 | "Is anything waiting for me?" | the "N decision(s) waiting for you" banner | `shell.test.tsx` |
| 5 | "Why did it take / skip that trade?" | the headline under "3. Why?", then the decision page | `e2e/flow.spec.ts` |
| 6 | "Stop everything." | the red Kill switch button in the top bar (every page) | `e2e/kill-switch.spec.ts` |

## Requirement -> where it is satisfied
| FR | Behaviour | Where | Proof |
|---|---|---|---|
| M10-01 | Every decision shows reason chain, provenance tags (measured vs model reasoning), confidence and calibration status | `ui/DecisionView.tsx` | `e2e/flow.spec.ts` |
| M10-02 | Execute is explicit; a disabled button states why (vetoed / venue not ready / kill switch / shadow / expired / no broker) | `ui/ExecuteButton.tsx`, server `execute_state` | `ui.test.tsx`, `test_api_ui.py::test_every_disabled_execute_state_carries_its_reason`, `e2e/kill-switch.spec.ts` |
| M10-03 | Kill switch on every page, typed confirmation, per-position result summary | `shell/KillSwitch.tsx` | `shell.test.tsx`, `e2e/kill-switch.spec.ts` |
| M10-04 | AUTO needs a checklist + typed word; an AUTO indicator is always visible | `pages/Strategies.tsx`, `shell/Shell.tsx` | `e2e/strategies.spec.ts`, `test_api_ui.py` |
| M10-05 | SSE for agent progress, WebSocket for chart frames (REST fallback), polling for state | `api/hooks.ts`, `pages/Desk.tsx`, `pages/Markets.tsx` | `e2e/flow.spec.ts`, `test_api_ui.py::test_the_chart_frame...` |
| M10-06 | Responsive to 375 px, light/dark tokens, keyboard operable, WCAG AA | `styles.css`, native `<dialog>` | `e2e/responsive.spec.ts`, `e2e/a11y.spec.ts` (axe, 28 views x light/dark), `e2e/keyboard.spec.ts`, `e2e/theme.spec.ts` |
| M10-07 | Broker/account switcher + environment badge on every screen | `shell/Shell.tsx` | `e2e/pages.spec.ts`, `shell.test.tsx` |
| M10-08 | Decision replay drawer: trigger -> data -> context -> analysts -> judge -> risk -> executor -> outcome, with what each stage saw | `ui/ReplayDrawer.tsx`, `GET /decisions/{id}/replay` | `e2e/flow.spec.ts` |
| M10-09 | PWA manifest + push approvals scaffold | `public/manifest.webmanifest`, `public/sw.js`, `notifications/webpush.py` | scaffold only: delivery needs a VAPID key and `pywebpush` (not live-verified) |
| M4-03 | Skill editor: markdown preview, lint as you type, version history/rollback, "test on a past signal" | `pages/Skills.tsx` | `e2e/skills.spec.ts`, `test_api_ui.py` |
| M9-08 | Backtest pages always show the LLM-in-backtest caveat | `pages/Backtests.tsx` | `test_api_backtests.py`, `e2e` (page renders `backtest-caveat`) |

## Accessibility notes
* Colour pairs are tokens with >= 4.5:1 contrast in both themes; status is never colour-only (every badge carries text).
* One landmark each for banner / navigation / main; a skip link; every table has a caption and column headers; the chart region has an
  accessible name and the same data is listed beside it.
* Dialogs use the native `<dialog>` element: focus is trapped, `Escape` closes, focus returns to the opener.
* Motion respects `prefers-reduced-motion` (CSS and `MotionConfig reducedMotion="user"`).

## Running the checks
```
uv run python scripts/dev.py web-test      # Vitest component tests
uv run python scripts/dev.py e2e           # builds the dashboard, starts scripts/e2e_server.py, runs Playwright + axe
E2E_SCREENS=1 uv run python scripts/dev.py e2e   # also refreshes docs/screens/*.png
```
Screenshots of every page (light, dark, 375 px) are in `docs/screens/`.

## Module 8 additions

| Screen / behaviour | Requirement | Proof |
|---|---|---|
| Sign-in, and first-run owner creation with the one-time setup code; authenticator code only when two-factor is on | FR-M11-01 | `frontend/src/pages/auth.test.tsx`, `frontend/e2e/auth.spec.ts` (incl. axe on the sign-in page) |
| Account: two-factor enrolment, documents to read and accept, country, live status per venue with the reasons, plan and usage, people and roles, support-access consent, download / delete my data | FR-M11-01/03/08/09/10 | `auth.test.tsx`, `auth.spec.ts`, axe on `/account` in `a11y.spec.ts` |
| Role chip, sign-out, read-only support-session banner; "not investment advice" footer on every page | FR-M11-08/10 | `shell.test.tsx`, `auth.spec.ts` |
| Getting-started card on the overview until the required steps are done; it never offers a way to turn real money on | FR-M11-12 | `test_api_ui.py::test_the_first_run_guide_...` |
| Admin: tenant health, plan change and starting a consented read-only session (administrators only) | FR-M11-10 | `test_api_security.py` |

## Visual redesign ("Obsidian & Gold")

- **Menu panel:** a slim icon rail on the left at every screen width. Hovering it (or focusing it with the keyboard, or pinning it with the first button) opens a glass panel that swings in on a hinge while the labels flip in one by one in 3D. The rail never moves the page; the panel opens over it. Nothing is hidden from screen readers when the rail is closed.
- **Palette:** obsidian with a green-teal undertone, gold as the one brand colour, ice-cyan as the cool counterpoint, mint for gains, coral for losses and danger, tangerine for caution. Light mode is "Ivory & Ink". Contrast of every text pair was checked against WCAG AA in both.
- **Type:** Sora for headings and figures, Geist for text, Geist Mono for numbers. All three are bundled with the app; nothing loads from a third party.
- **Layout:** a bento grid on the overview (safety ring and checks, today's result beside the decisions funnel, why and where side by side), a breadcrumb in the top bar, and a split-screen sign-in.
- **Motion and 3D:** a canvas globe (hero and sign-in) that spins and leans toward the cursor; cards tilt in 3D and light up along their edge where the cursor is; primary buttons are pulled toward the cursor; a spotlight grid and a trailing ring follow the pointer; page blocks rise into place one after another. Entrances move but never fade text, so contrast holds mid-animation. Touch screens get none of the cursor effects, and "reduce motion" turns off every animation, the tilt, the pull and the ring.
- Dark is the default; the theme button switches to light and remembers the choice. The e2e specs set the theme explicitly (`localStorage hnyzon.theme`) so axe audits both palettes; `overview-light.png` is the light capture.

## Design tooling used for the redesign

No dedicated UI/UX skill was installed on the build machine. The redesign used two of the skills that ship with Claude Code, plus the project's own tests as the check.

| Skill | What it contributed | Source |
|---|---|---|
| `dataviz` | Form choice for the decisions funnel, the one-hue-per-job color rule, status colors that carry an icon or a label, thin marks | Bundled with Claude Code (no public link) |
| `artifact-design` | Token-based theming for both palettes, type pairing, layout and spacing rules, dashboard guidance (summary first, state shown in form as well as in numbers) | Bundled with Claude Code (no public link) |

Other skills that exist on that machine but were not used for the look: `artifact-diagramming`, `artifact-capabilities`, `run`, `plugin-authoring`, and the browser and desktop skills (`chrome-browser`, `built-in-browser`, `computer-use`), which only help to check a UI. The visual direction (a funded-trader dashboard) is a reading of that style, not a copy of any site.

The proof that the result is usable is in the repository, not in the skills: contrast of every text pair checked against WCAG AA in both palettes, axe audits on every page in light and dark, the 375 px no-horizontal-scroll test, and the keyboard tests (`frontend/e2e/`).
