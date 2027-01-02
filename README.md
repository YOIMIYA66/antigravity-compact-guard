<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Zero-Injection, Ban-Safe, Fully Customizable Context Window Advisor for Google Antigravity</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#architecture">Architecture</a> ·
    <a href="#empirical-defaults-512k-replay">Empirical Defaults</a> ·
    <a href="#compact-guard-vs-auto-compact">Plugin Matrix</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration-4-persistent-layers">Configuration</a> ·
    <a href="#visual-settings-panel-mcp-app-v180">Visual Settings Panel</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml">CI</a> ·
    <code>0-Token Injection</code> ·
    <code>Zero Ban Risk (Official Hooks)</code> ·
    <code>App · CLI · Web · Mobile</code> ·
    <code>Python 3 Stdlib Only</code> ·
    <code>MIT</code>
  </p>
</div>

---

## Why Compact Guard?

In long **Google Antigravity** sessions (especially on 512K-window models), built-in automatic compaction only triggers near **`~495k–512k` (`~97%`)**. Waiting that long burns quota rapidly:

- **High uncached input penalties** when a pause (`> 5–10 min`, e.g., waiting for external code review or switching accounts) expires your KV prompt cache.
- **Compounding summary bloat** when a single thread is compacted `5+` times instead of handing off cleanly to a fresh session.
- **No threshold slider in Antigravity App** (unlike Antigravity CLI, which supports `AGY_CLI_AUTO_COMPACT_OVERRIDE`).

**Compact Guard v1.8.0** monitors your active session locally and renders crisp, customizable inline cards (with a 10-segment progress bar and optional native desktop toasts) across **Antigravity App, CLI, and Remote Control (Web & Mobile)** right when you hit your customizable **sweet spot (`48%`)**, **hard ceiling (`62%`)**, **session-aging handoff (`4` compactions)**, **high-context cold cache miss (`>= 180K`, `< 20%` hit)**, **post-account-switch cold-read risk**, or **post-model-switch cold-read risk (`35%`)**.

> Want **Wait-for-Focus + 5-gate automatic `/compact` execution** on Antigravity Desktop too? Pair with our sister plugin **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback, with automatic cross-plugin card deduplication!).

---

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Compact Guard v1.8.0 Zero-Injection Pipeline" width="100%" />
</picture>

---

## What's New in v1.8.0

- **Incremental Token-Savings ROI Engine**: `--doctor` now scans local `conversations/*.db` strictly read-only and reports `tokenSavingsSummary` for `7D` / `30D` / `lifetime` windows with dual metrics — `grossInputAvoided` (context payload avoided) and `netUncachedEquivSaved` (uncached-equivalent estimate after compaction rebuild and call cost) — cached incrementally in a locked, atomically written `.agy_token_savings_cache.json` (`schemaVersion: 1`, mtime + size invalidation, deleted-DB pruning). Hook latency is unchanged because `evaluate_hook()` never runs this engine.
- **5-Category Cache-Miss Attribution**: `cacheMissAttribution` attributes uncached input to `newContent`, `compactionRebuild`, `modelSwitch`, `accountSwitch`, and `idleTtlOrCold` with call counts, uncached tokens, and share percentages, plus `guardedEvents` counts and `estimatedColdReadTokensGuarded`.
- **Diagnostics UI Parity & Fast Saves**: New **Compaction ROI & Estimated Token Savings** card with a `7D` / `30D` / `All` selector, **Cache-Miss Attribution (5 Root Causes)** bars, Copy Diagnostics lines, and EN/ZH parity; `get_settings(includeDoctor=false)` keeps returning `tokenSavingsSummary: null` so fast saves do zero database scanning.

---

## What's New in v1.6.3

- **Fast Saves & Lazy Diagnostics**: The visual settings panel now saves with `save_settings(includeDoctor=false)` for instant persistence, preserves existing diagnostics in memory, and lazily refreshes full `--doctor` data via `get_settings(includeDoctor=true)` when opening the Diagnostics tab or clicking Refresh.
- **Settings UI Polish**: Duplicate `+ Claude` / `+ Gemini` preset clicks focus the existing rule with a localized "Rule already exists" toast instead of creating dead `claude-2` patterns; per-model `idleColdReadMode` uses an inherit/advise/guard/off `<select>`; `account_switch` and `idle_cold_read` live previews dynamically derive a consistent sample percentage from the draft threshold; cosmetic env overrides such as `COMPACT_GUARD_LANG` no longer light the Diagnostics warning dot.
- **Cross-Plugin Parity with Auto-Compact v1.7.2**: Surfaces the new `dual_plugin_idle_cold_read_conflict` health warning and `lastCallTsProbe` diagnostics probe with localized EN/ZH copy, plus Wave 1's severity-aware deduplication, `/handoff` exemption, and faster hook startup.

---

## What's New in v1.6.2

- **Patch Release**: Fixed hidden tab panels in the visual settings sidebar that could block clicks, and compacted the Antigravity Plugins page metadata/badge bar into a single compact line (with Auto-Compact v1.7.1 cross-plugin parity).

---

## What's New in v1.6.1

- **Hardening**: Token-verified `_FileLock` (closes the fd on acquire, eliminating Windows stale-lock spin-loops), read-only SQLite `sqlite_master` probe with `immutable=1` fallback, and log-rotation `logHeaderHash` with a 1 MiB incremental cap and 72h TTL.
- **UI & Accessibility**: Fixed cold-read idle badges (`idle_blocked` / `idle_advised` / `suppressed_by_switch`) and WCAG AA dark-mode danger contrast.
- **Cross-Plugin Parity with Auto-Compact v1.7.2**: Shared `.agy_handoff_*` atomic claim, shared `.agy_toast_dedup.json` (`\x00` hash parity), bidirectional 5s notice deduplication, `PLUGIN_DATA` tombstones, `idleMinutes` history telemetry, and a dual-plugin guard conflict `--doctor` health warning.

---

## v1.6.0 Highlights

- **Long-Idle / KV-Cache TTL Cold-Read Guard (`idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`)**: Opt-in (`0` = off by default) `PreInvocation` protection when returning to a high-context session after a long pause (per-model overridable via `thresholdsByModel`, e.g., `5m` for Claude), with 4 notice styles, `/compact` exemption, and atomic `.agy_idle_cold_*.claim` coordination with Auto-Compact.
- **Event History Ring Buffer & Doctor Health Warnings**: Strictly sanitized 20-event local telemetry ring buffer (`.compact_guard_history.json`) with ROI summary chips (`advisories`, `coldReadsGuarded`, `handoffs`) and 6 actionable `healthWarnings` surfaced directly in `--doctor` and Diagnostics.
- **Visual Settings Panel v1.6.0 Interactive Upgrades**: Multi-window (`200K | 512K | 1M`) ruler scale toggle, 3-step Account-Switch visual explainer strip, 6-tier live draft-interpolated notice previews (`sweet_spot` / `hard_ceiling` / `cold_miss` / `handoff` / `account_switch` / `idle_cold_read`), dirty-tab indicators, per-conversation `Warm`/`Cold` cache badges, one-click Copy Diagnostics, host-aware Open Config (`toggle-aux-pane`), and fast `save_settings(includeDoctor=False)` option.
- **Built on v1.5.1 Foundations**:
  - Accurate `steps.metadata` parsing for the account-switch guard, read-only `--doctor` 72h cache fallback, lazy hook imports, WCAG AA contrast & custom host theme token sync, and CI inline JS syntax checks.
- **4 Customizable Notice Styles (`noticeStyle`, default `"card"`)**:
  - **`card`** *(default)*: 2-line native GitHub Alert Callout (`[!TIP]`, `[!WARNING]`, `[!IMPORTANT]`, `[!NOTE]`) with colored accent border and a 10-segment Unicode progress bar (`▰▰▰▰▰▱▱▱▱▱`) across Antigravity Desktop, Web, and Mobile.
  - **`compact`**: Ultra-minimal 1-line blockquote pill (`> 🟢 ...`) with progress bar — ideal for Antigravity CLI TUI or minimalists.
  - **`detailed`**: Classic multi-line explanatory reminder format.
  - **`off`**: Silent inline mode (0 injected steps, while still updating state and optional desktop toasts).
- **Optional Detached Desktop Toast Notifications (`desktopToast`, default `false`)**: Pure Python stdlib, strictly non-blocking native OS alerts on **Windows** (`ToastNotificationManager`), **macOS** (`osascript`), and **Linux** (`notify-send`). Pair `noticeStyle=off` with `desktopToast=true` for zero-clutter toast-only alerts.
- **Built on v1.2 Foundations**: UTF-8 / ASCII-safe hook I/O (Windows `cp936` & Web/Mobile Remote Control safe), high-context cold-cache-miss diagnostics, 4-layer config + `thresholdsByModel`, dual-plugin deduplication with **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)**, bundled Skill, and `--doctor` diagnostics.

---

## Account-Switch Cold-Read Guard

Switching Google accounts re-sends the full conversation and can force an expensive cold KV-cache read. Compact Guard detects account switches with **zero privacy impact** by tailing the local `language_server.log` for `[auth-login] ... attempt=N done` lines (read-only, local only, no credentials, no network), and caches the latest switch event for **72 hours** as a fallback when Antigravity restarts or rotates the log.

Tiered `PreInvocation` strategy (`accountSwitchGuard`, default `"guard"`; `accountSwitchThreshold`, default `"40%"`):

- **`< 40%`**: allow the send and show a low-context advice card.
- **`40%–62%`**: one-shot soft-block once per switch with a `/compact` reminder; resending or running `/compact` continues.
- **`>= 62%` (hard ceiling) or `>= 4` compactions**: handoff soft-block recommending a fresh session.
- **`/compact` is always exempt** — never blocked or advised, so recovery is one command away.
- Modes: `guard` (tiered protection), `advise` (never blocks, only reminds), `off` (disabled).
- Per-model override: `thresholdsByModel` accepts `accountSwitchThreshold`.
- Dual-plugin coordination: a race-free `O_CREAT | O_EXCL` atomic claim file coordinates with Auto-Compact so neither plugin double-blocks or double-notifies the same switch.

---

## Visual Settings Panel (MCP App, v1.8.0)

Configure everything visually inside Antigravity App — no terminal required. Compact Guard ships a zero-dependency Antigravity MCP App (`mcp_config.json` + `scripts/settings_mcp.py` + `assets/settings-ui.html`):

- **Open it from**:
  1. **Left Sidebar > Plugins** full-page view (`global` entrypoint),
  2. **Side panel > `+` menu** / **Overview > Plugins** (`aux_pane` entrypoint), or
  3. The plugin detail page's **Suggested Prompts** chip: **Open Compact Guard visual settings panel** (`open_settings`).
- **What it configures**:
  - `noticeStyle` (`card` / `compact` / `detailed` / `off`) with a **7-tier interactive live preview** (`sweet_spot` / `hard_ceiling` / `cold_miss` / `handoff` / `account_switch` / `model_switch` / `idle_cold_read`) and live `guard` / `advise` mode switching aligned with backend output,
  - `desktopToast` toggle with one-click **Send Test Toast**,
  - `language` (`auto` / `client` / `zh` / `en`),
  - All context thresholds (`sweetSpot`, `hardCeiling`, `resetBelow`, `maxCompactionsBeforeHandoff`, `hardBrake` / `hardBrakeAt`, `coldMiss*`) with live resolved 512K badges and staggered ruler pins,
  - **Account-Switch Cold-Read Guard** (`accountSwitchGuard` mode chips, `accountSwitchThreshold` with quick presets),
  - **Model-Switch Cold-Read Guard** (`modelSwitchGuard` mode chips, `modelSwitchThreshold` with `20%` / `25%` / `35%` / `150K` presets),
  - **Long-Idle / KV-Cache TTL Cold-Read Guard** (`idleColdReadMinutes`, `idleColdReadMode`, `idleColdReadThreshold`),
  - Per-model `thresholdsByModel` rules (including `accountSwitchThreshold`, `modelSwitchGuard`, `modelSwitchThreshold`, `idleColdReadMinutes`, `idleColdReadMode`, and `idleColdReadThreshold`),
  - Live `--doctor` diagnostics (sibling Auto-Compact detection, active config layers, recent conversations, last account-switch probe, per-session switch and model-switch action badges, `modelSwitchStatus`, `idleColdReadStatus`, 20-event `recentHistory`, `tokenSavingsSummary` ROI with `7D` / `30D` / `All` windows, 5-category `cacheMissAttribution`, and `healthWarnings`).
- **App-only tools**: `open_settings` is visible to the model and UI entrypoints; `get_settings`, `save_settings`, `reset_settings`, and `test_toast` use `"visibility": ["app"]`, so they stay hidden from the model in Antigravity App. Saving validates every value and atomically writes to `~/.gemini/config/compact-guard.json`.
- **Zero external dependencies**: the UI is a single self-contained HTML file, the MCP server is pure Python 3 stdlib (reusing `compact_guard.py` config/threshold logic), and `scripts/mcp_launcher.mjs` uses Node.js built-ins only (Antigravity falls back to its bundled Node runtime).
- **Prefer zero MCP processes?** Disable only the settings server with `agy mcp disable compact-guard_settings` — 100% of hook functionality (`hooks.json` + `scripts/compact_guard.py`) keeps working unchanged.

---

## Core Guarantees

| Guarantee | How Compact Guard Enforces It |
| :--- | :--- |
| **Zero Prompt Injection (`0` Tokens)** | Uses Antigravity's official `PreInvocation` `systemMessage.metadata.user_markdown` field with `systemMessage: ""`. The UI displays an inline card **only to you** — **0 tokens are sent to the LLM**, keeping your KV prompt cache **100% intact**. |
| **Zero Account-Ban / ToS Risk** | 100% official `hooks.json` lifecycle plugin + local **read-only** SQLite (`?mode=ro`). Zero network requests, zero undocumented RPCs, zero UI/DOM auto-clicking, zero client patching, zero credential access. |
| **Works on Desktop, CLI & Remote Control (Web/Mobile)** | Inline `user_markdown` steps sync directly from your local host trajectory to **Antigravity Web** and **Antigravity Mobile** Remote Control sessions. *(Cloud-hosted Remote Agents run in Google VMs and do not read local host plugins unless installed there.)* |
| **Fully Customizable (Zero Hardcoding)** | Every threshold accepts **percentage (`"48%"`) OR exact tokens (`"260K"`, `"0.3M"`, `260000`)**, or `null`/`"off"` to disable a tier, plus workspace and per-model overrides. |
| **Zero Dependencies & Fail-Open** | Pure Python 3 standard library (`sqlite3`, `json`, `pathlib`) — `< 5ms` read-only DB query and always fails open (`{}`) so your agent loop is never interrupted. |

---

## Compact Guard vs Auto-Compact

| Capability | **Compact Guard** (This Plugin) | **Auto-Compact** ([Sister Plugin](https://github.com/YOIMIYA66/antigravity-auto-compact)) |
| :--- | :---: | :---: |
| **Model Token Injection** | `0` tokens | `0` tokens |
| **Account-Ban / Patching Risk** | Zero (pure advisory hook) | Ultra-low (official hooks + OS keystrokes) |
| **Desktop App / CLI** | Inline cards | 5-gate automatic `/compact` + inline skip cards |
| **Web / Mobile Remote Control** | Full inline cards | Safe yield + inline skip cards when host minimized |
| **Background Multi-Session Queue (`1800s`)** | N/A (instant inline card) | Polls cleanly until you return to any queued tab |
| **Account-Switch Guard & Settings UI** | Built-in (zero-privacy log + MCP App) | Built-in (same architecture, atomic mutual exclusion) |
| **Cold-Cache-Miss Diagnostic (`>=180K`)** | Built-in (`coldMissEnabled`) | Delegates to Compact Guard |
| **Dual-Plugin Deduplication** | Auto-syncs with Auto-Compact | Auto-syncs with Compact Guard |
| **Recommended Paired Setup** | `sweetSpot: 48%`, `hardCeiling: 62%` | `trigger: 55%`, `cooldown: 900s`, `minCalls: 12` |

---

## Empirical Defaults (512K Replay)

Defaults were calibrated via counterfactual replay across **47 real 512K development sessions (15,799 model calls, 141 compactions, 500 cold cache misses)**:

- Below `220k` (`43%`): compresses too frequently (`~33–43` calls / `12–16 min` per cycle), disrupting flow and exhausting summary budget early.
- **`48%` (`~246k` on 512K) — Default `sweetSpot`**: cuts input cost by **`~30%`** vs waiting until `480k` while giving ~51–54 calls (~19–20 min active coding) per cycle — ideal for an early heads-up before pauses or milestones.
- **`62%` (`~317k` on 512K) — Default `hardCeiling`**: catches sessions right past the `280k–300k` cost knee where uncached cache-miss penalties spike sharply.

Every default is 100% overridable!

---

## Quick Install

### Prerequisites

- **Google Antigravity** (App, CLI, or IDE with plugin/hook support)
- **Python 3.9+** available as `python`, `python3`, or `py -3` on your `PATH` (stdlib only — no `pip install` needed)
- **Node.js** (Antigravity's bundled runtime works; only used to launch the optional visual settings MCP App via `scripts/mcp_launcher.mjs`)

### macOS / Linux

```bash
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git ~/.gemini/config/plugins/compact-guard
```

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git "$env:USERPROFILE\.gemini\config\plugins\compact-guard"
```

---

## Configuration (4 Persistent Layers)

Settings resolve in order (highest priority wins):
1. **Environment variables** (`COMPACT_GUARD_SWEET_SPOT=260K`, etc.)
2. **User persistent config** (`~/.gemini/config/compact-guard.json` — **survives `git pull`!**)
3. **Workspace config** (`<repo>/.agents/compact-guard.json` — shareable per-project overrides)
4. **Bundled defaults** (`config.json` inside the plugin folder)

Per-model overrides in `thresholdsByModel` apply on top using longest case-insensitive substring match against the active model name.

### One-Command CLI Customization & Diagnostics

```bash
# Run full diagnostics (config layers, resolved thresholds, sibling plugin, live sessions, idleColdReadStatus, recentHistory, healthWarnings)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --doctor

# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# Switch notice style (card | compact | detailed | off) or enable native OS desktop toasts
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set noticeStyle=compact
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set noticeStyle=off --set desktopToast=true

# Customize with percentages OR exact tokens (saved to ~/.gemini/config/compact-guard.json)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set coldMissMinTokens=200K --set maxCompactionsBeforeHandoff=5

# Account-switch cold-read guard
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set accountSwitchGuard=guard --set accountSwitchThreshold=40%

# Long-idle / KV-cache TTL cold-read guard (0 minutes disables; per-model overridable)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set idleColdReadMinutes=15 --set idleColdReadMode=advise --set idleColdReadThreshold=35%

# Set per-model threshold overrides
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"55%","hardCeiling":"72%","idleColdReadMinutes":5,"idleColdReadMode":"guard"},"gemini":{"accountSwitchThreshold":"28%","idleColdReadThreshold":"40%"}}'

# Disable any tier with off / null, or reset to empirical defaults
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set hardCeiling=off
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --reset
```

### Default `config.json`

```json
{
  "sweetSpot": "48%",
  "hardCeiling": "62%",
  "resetBelow": "25%",
  "maxCompactionsBeforeHandoff": 4,
  "skipSubagents": true,
  "language": "auto",
  "noticeStyle": "card",
  "desktopToast": false,
  "hardBrake": false,
  "hardBrakeAt": "70%",
  "deduplicateWithAutoCompact": true,
  "coldMissEnabled": true,
  "coldMissMinTokens": "180K",
  "coldMissMaxHitPct": 20,
  "accountSwitchGuard": "guard",
  "accountSwitchThreshold": "40%",
  "idleColdReadMinutes": 0,
  "idleColdReadMode": "advise",
  "idleColdReadThreshold": "35%",
  "thresholdsByModel": {}
}
```

| Field | Env Var Override | Default | Accepts |
| :--- | :--- | :---: | :--- |
| `sweetSpot` | `COMPACT_GUARD_SWEET_SPOT` | `"48%"` | `%` (`"48%"`, `48`), tokens (`"250K"`, `"0.3M"`, `250000`), or `null`/`"off"` |
| `hardCeiling` | `COMPACT_GUARD_HARD_CEILING` | `"62%"` | `%`, tokens, or `null`/`"off"` |
| `resetBelow` | `COMPACT_GUARD_RESET_BELOW` | `"25%"` | `%`, tokens, or `null`/`"off"` |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | Integer (`0` disables aging notice) |
| `coldMissEnabled` | `COMPACT_GUARD_COLD_MISS_ENABLED` | `true` | `true` / `false` |
| `coldMissMinTokens` | `COMPACT_GUARD_COLD_MISS_MIN_TOKENS` | `"180K"` | `%`, tokens, or `null`/`"off"` |
| `coldMissMaxHitPct` | `COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT` | `20` | Number (`0–100`) |
| `accountSwitchGuard` | `COMPACT_GUARD_ACCOUNT_SWITCH_GUARD` | `"guard"` | `"guard"`, `"advise"`, or `"off"` |
| `accountSwitchThreshold` | `COMPACT_GUARD_ACCOUNT_SWITCH_THRESHOLD` | `"40%"` | `%`, tokens, or `null`/`"off"` |
| `idleColdReadMinutes` | `COMPACT_GUARD_IDLE_COLD_READ_MINUTES` | `0` | Integer `0–1440` (`0` / `"off"` disables) |
| `idleColdReadMode` | `COMPACT_GUARD_IDLE_COLD_READ_MODE` | `"advise"` | `"advise"`, `"guard"`, or `"off"` |
| `idleColdReadThreshold` | `COMPACT_GUARD_IDLE_COLD_READ_THRESHOLD` | `"35%"` | `%`, tokens, or `null`/`"off"` |
| `deduplicateWithAutoCompact` | `COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT` | `true` | `true` / `false` |
| `thresholdsByModel` | `COMPACT_GUARD_THRESHOLDS_BY_MODEL` | `{}` | JSON map of model substring → threshold overrides (including `idleColdReadMinutes`, `idleColdReadThreshold`, and `idleColdReadMode`) |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | `true` / `false` |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"` (session-sticky conversation detection with Antigravity client fallback), `"client"` (follow Antigravity client locale), `"en"`, or `"zh"` |
| `noticeStyle` | `COMPACT_GUARD_NOTICE_STYLE` | `"card"` | `"card"`, `"compact"`, `"detailed"`, or `"off"` |
| `desktopToast` | `COMPACT_GUARD_DESKTOP_TOAST` | `false` | `true` / `false` (detached OS toast notification) |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | Opt-in once-per-cycle pre-turn pause |
| `hardBrakeAt` | `COMPACT_GUARD_HARD_BRAKE_AT` | `"70%"` | `%`, tokens, or `null`/`"off"` |

> **Runtime & path overrides:** `COMPACT_GUARD_CONFIG` (custom user config JSON path), `COMPACT_GUARD_LS_LOG_PATH` (custom `language_server.log` path), `COMPACT_GUARD_PYTHON` (Python binary for `mcp_launcher.mjs`), `COMPACT_GUARD_UI_HTML` (custom settings UI HTML path for `settings_mcp.py`), and optional `PLUGIN_DATA/config.json` (layer between workspace `.agents/compact-guard.json` and user `~/.gemini/config/compact-guard.json`).
>
> **Using Antigravity CLI (`agy` v1.5.15+)?** Pair Compact Guard (App) with Google's official CLI env var: `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K` (or `55%`).

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 YOIMIYA66
