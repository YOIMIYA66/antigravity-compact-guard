---
name: compact-guard
description: >-
  Check, diagnose, and customize Compact Guard context-window thresholds,
  notice styles (card/compact/detailed/off), optional desktop toasts,
  per-model overrides, workspace overrides, cold-cache-miss alerts, the
  account-switch cold-read guard, model-switch cold-read guard,
  long-idle KV-cache TTL cold-read guard,
  and the v1.8.0 visual MCP App settings panel for Antigravity (Desktop, Web,
  and Mobile Remote Control).
---

# Compact Guard

Compact Guard is a zero-injection `PreInvocation` advisor that shows inline
`/compact` and session-aging cards without adding tokens to model prompts or
breaking KV prompt cache. Hook stdout uses ASCII-escaped UTF-8 JSON so reminders
render reliably across Windows CJK locales, Desktop, Web, and Mobile Remote Control.

## Visual Settings Panel (MCP App, v1.8.0)

Use `open_settings` (or the plugin detail page starter prompt "Open Compact Guard visual settings panel") to open the zero-dependency visual settings panel. The panel registers both Antigravity UI entrypoints:

- **Left Sidebar > Plugins** full-page view (`global` entrypoint)
- **Side panel > `+` menu** / **Overview > Plugins** (`aux_pane` entrypoint)

The panel configures every setting with live notice previews: `noticeStyle` (`card`/`compact`/`detailed`/`off`), `desktopToast` with one-click test toast, `language` (`auto` session-sticky conversation detection with client fallback / `client` follow Antigravity UI locale / `zh` / `en`), all context thresholds, `hardBrake`, `coldMiss*`, the account-switch cold-read guard (`accountSwitchGuard` mode chips + `accountSwitchThreshold` with quick presets), the model-switch cold-read guard (`modelSwitchGuard` mode chips + `modelSwitchThreshold` with `20%`/`25%`/`35%`/`150K` presets), the long-idle KV-cache TTL cold-read guard (`idleColdRead*`), deduplication, `skipSubagents`, per-model `thresholdsByModel` rows (including `accountSwitchThreshold`, `modelSwitchGuard`, `modelSwitchThreshold`, `idleColdReadMinutes`, `idleColdReadMode`, and `idleColdReadThreshold`), a 7-tier live preview (`sweet_spot`/`hard_ceiling`/`cold_miss`/`handoff`/`account_switch`/`model_switch`/`idle_cold_read`), and live `--doctor` diagnostics with recent conversations, switch/model-switch status badges, and last-switch metadata.

- v1.8.0 features: incremental token-savings ROI engine (`tokenSavingsSummary` with `7D` / `30D` / `lifetime` windows, dual `grossInputAvoided` + `netUncachedEquivSaved` metrics, `.agy_token_savings_cache.json` schema 1 with mtime/size reuse and deleted-DB pruning), 5-category `cacheMissAttribution` (`newContent`, `compactionRebuild`, `modelSwitch`, `accountSwitch`, `idleTtlOrCold`) plus `guardedEvents`, Diagnostics **Compaction ROI & Estimated Token Savings** card with `7D` / `30D` / `All` selector and attribution bars, Copy Diagnostics ROI lines, and `includeDoctor=false` fast saves that skip all DB scanning.
- v1.6.3 polish: fast saves (`save_settings(includeDoctor=false)`) with preserved in-memory doctor data and lazy `get_settings(includeDoctor=true)` refresh on the Diagnostics tab or Refresh, duplicate `+ Claude` / `+ Gemini` presets focus the existing rule instead of creating dead `claude-2` rules, per-model `idleColdReadMode` uses an inherit/advise/guard/off select, `account_switch` / `idle_cold_read` preview samples track draft thresholds, cosmetic env overrides no longer light the Diagnostics warning dot, and `dual_plugin_idle_cold_read_conflict` + `lastCallTsProbe` render with localized EN/ZH copy (Auto-Compact v1.7.2 parity).
- v1.6.2 patch: fixed hidden tab panels in the visual settings sidebar blocking clicks, compacted the Antigravity Plugins page metadata/badge bar into a single line, and kept cross-plugin parity with Auto-Compact v1.7.1.
- v1.6.1 hardening & cross-plugin parity: token-verified `_FileLock` (closes the fd on acquire, no Windows stale-lock spin-loop), read-only SQLite `sqlite_master` probe with `immutable=1` fallback, log-rotation `logHeaderHash` + 1 MiB incremental cap + 72h TTL, fixed cold-read idle badges (`idle_blocked` / `idle_advised` / `suppressed_by_switch`) and WCAG AA dark-mode danger contrast, plus full coexistence parity with Auto-Compact v1.7.2 (shared `.agy_handoff_*` atomic claim, shared `.agy_toast_dedup.json` `\x00` hash parity, bidirectional 5s notice dedup, `PLUGIN_DATA` tombstones, `idleMinutes` history telemetry, and dual-plugin guard conflict `--doctor` health warning).
- v1.6.0 UI upgrades: 6-tier interactive live draft-interpolated preview (`sweet_spot` / `hard_ceiling` / `cold_miss` / `handoff` / `account_switch` / `idle_cold_read`), `200K | 512K | 1M` ruler scale toggle, 3-step account-switch explainer strip, long-idle cold-read controls (`idleColdRead*`), dirty-tab dots, health warnings banner, sanitized 20-event history ROI summary, per-session `Warm`/`Cold` cache health badges, one-click Copy Diagnostics, and host-aware Open Config (`toggle-aux-pane`).
- `open_settings` is visible to the model and Antigravity UI entrypoints.
- `get_settings`, `save_settings`, `reset_settings`, and `test_toast` use `"visibility": ["app"]`, so only the settings UI calls them and the model does not see them in Antigravity App.
- Saving writes validated overrides atomically (temp file + `os.replace`) to `~/.gemini/config/compact-guard.json`; Reset removes that user override file.
- To run with zero MCP processes, disable only the settings server with `agy mcp disable compact-guard_settings`; 100% of hook functionality (`hooks.json` + `scripts/compact_guard.py`) keeps working unchanged.

## Account-Switch Cold-Read Guard

Switching Google accounts re-sends high-context conversations and triggers expensive cold KV-cache reads. Compact Guard detects switches with zero privacy impact by tailing the local `language_server.log` for `[auth-login] ... attempt=N done` lines (read-only, local only, no credentials, no network) and caches the latest switch event for 72 hours as a fallback when Antigravity restarts or rotates the log.

Tiered `PreInvocation` protection (`accountSwitchGuard`, default `"guard"`; `accountSwitchThreshold`, default `"40%"`):

- **`< 40%`**: allow the send and show a low-context advice card.
- **`40%–62%`**: one-shot soft-block once per switch with a `/compact` reminder; resending or running `/compact` continues.
- **`>= 62%` (hard ceiling) or `>= 4` compactions**: handoff soft-block recommending a fresh session.
- **`/compact` is always exempt** — never blocked or advised, so recovery is one command away.
- Modes: `guard` (tiered protection), `advise` (never blocks, only reminds), `off` (disabled).
- Per-model override: `thresholdsByModel` accepts `accountSwitchThreshold`.
- Dual-plugin coordination: an atomic `O_CREAT | O_EXCL` claim file coordinates with Auto-Compact so the two plugins never double-block or double-notify the same switch.

## Model-Switch Cold-Read Guard

Switching models mid-session invalidates the warm KV prompt cache and triggers an expensive `0%` cold read at high context. Compact Guard compares the previous model recorded in conversation `gen_metadata` against the incoming payload `modelName` using normalized keys (`canonical_model_key()`), so display names (`Claude Sonnet 5.5 (Medium)`) and slugs (`claude-sonnet-5-5-medium`) never false-trigger.

- **Default mode/threshold**: `modelSwitchGuard` defaults to `"guard"` and `modelSwitchThreshold` to `"35%"`.
- **Modes**: `guard` (one-shot soft-block; resending proceeds), `advise` (inline reminder only), `off` (disabled).
- **Tiering**: below `hardCeiling` emits a high-tier notice; at `maxCompactionsBeforeHandoff` or `>= hardCeiling` escalates to a handoff-tier card recommending a fresh `handoff`.
- **`/compact` and `/handoff` are always exempt** and mark the pending switch as `manual_compact`.
- **Target-model override**: `thresholdsByModel` accepts `modelSwitchGuard` and `modelSwitchThreshold`, resolved against the incoming target model (for example `{"claude":{"modelSwitchGuard":"guard","modelSwitchThreshold":"20%"}}`).
- **Sibling dedup**: an atomic `.agy_model_switch_*.claim` file plus sibling state check coordinates with Auto-Compact so the two plugins never double-block or double-notify the same switch.
- **CLI examples**:
  ```bash
  python scripts/compact_guard.py --set modelSwitchGuard=guard --set modelSwitchThreshold=35%
  python scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"modelSwitchGuard":"guard","modelSwitchThreshold":"20%"}}'
  ```

## Long-Idle / KV-Cache TTL Cold-Read Guard

Returning to a high-context session after a long pause can trigger an expensive cold KV prompt cache read once the server TTL expires (for example `5` minutes on Claude). Compact Guard's opt-in `PreInvocation` idle cold-read guard fires when a conversation has been idle longer than `idleColdReadMinutes` at or above `idleColdReadThreshold`.

- **Opt-in by default**: `idleColdReadMinutes` defaults to `0` (off); valid range is `0–1440` minutes.
- **Modes** (`idleColdReadMode`, default `"advise"`): `advise` (inline card only), `guard` (one-shot soft-block before the costly send), or `off` (disabled).
- **Threshold** (`idleColdReadThreshold`, default `"35%"`): accepts `%`, exact tokens, or `off`/`null`.
- **`/compact` is always exempt**, and a one-shot atomic `.agy_idle_cold_*.claim` file coordinates with Auto-Compact so the two plugins never double-block or double-notify the same idle return.
- **Per-model override**: `thresholdsByModel` accepts `idleColdReadMinutes`, `idleColdReadThreshold`, and `idleColdReadMode`.
- **CLI examples**:
  ```bash
  python scripts/compact_guard.py --set idleColdReadMinutes=15 --set idleColdReadMode=advise --set idleColdReadThreshold=35%
  python scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"idleColdReadMinutes":5,"idleColdReadThreshold":"40%","idleColdReadMode":"guard"}}'
  ```

## Diagnostic & Config CLI

Run from the plugin root (or via `$PLUGIN_ROOT/scripts/compact_guard.py`):

- **Diagnostics**: `python scripts/compact_guard.py --doctor [--cwd <workspace>]`
  Reports Python/encoding info, active `noticeStyle`/`desktopToast`, 4-layer config
  sources, resolved 512k/200k thresholds, `modelSwitchStatus`, `idleColdReadStatus`, sibling `auto-compact`
  detection, up to 8 recent conversations with live read-only SQLite metrics,
  sanitized 20-event `recentHistory`, incremental `tokenSavingsSummary`
  (`7D` / `30D` / `lifetime`) & 5-category `cacheMissAttribution`, and
  actionable `healthWarnings`.
- **Show active config**: `python scripts/compact_guard.py --show [--cwd <workspace>]`
- **Customize thresholds**:
  `python scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=320K`
  Accepts `%` (`"48%"`), tokens (`"260K"`, `"0.3M"`), or `off`/`null` to disable.
- **Notice style (`card | compact | detailed | off`)**:
  `python scripts/compact_guard.py --set noticeStyle=card`
  - `card` *(default)*: 2-line GFM colored alert callout (`[!TIP]`/`[!WARNING]`/`[!IMPORTANT]`/`[!NOTE]`) with 10-segment progress bar (`▰▰▰▰▰▱▱▱▱▱`).
  - `compact`: ultra-minimal 1-line blockquote pill (great for CLI TUI).
  - `detailed`: classic multi-line explanatory format.
  - `off`: suppress inline chat cards (still updates state and optional desktop toast).
- **Optional native desktop toast (`true | false`, default `false`)**:
  `python scripts/compact_guard.py --set desktopToast=true`
  Hardened, detached, non-blocking OS notification (Windows WinRT Toast, macOS `osascript`, Linux `notify-send`) with sanitized single-line text and safe argument/env quoting. Combine with `noticeStyle=off` for toast-only alerts.
- **Account-switch cold-read guard**:
  `python scripts/compact_guard.py --set accountSwitchGuard=guard --set accountSwitchThreshold=40%`
  Accepts `guard`, `advise`, or `off` for the mode; `accountSwitchThreshold` accepts any threshold format or `off`.
- **Model-switch cold-read guard**:
  `python scripts/compact_guard.py --set modelSwitchGuard=guard --set modelSwitchThreshold=35%`
  Accepts `guard`, `advise`, or `off` for the mode; `modelSwitchThreshold` accepts any threshold format or `off`.
- **Long-idle cold-read guard**:
  `python scripts/compact_guard.py --set idleColdReadMinutes=15 --set idleColdReadMode=advise --set idleColdReadThreshold=35%`
  Accepts `advise`, `guard`, or `off` for the mode; `idleColdReadMinutes=0` or `off` disables the guard.
- **Cold-cache-miss alert**:
  `--set coldMissEnabled=true --set coldMissMinTokens=180K --set coldMissMaxHitPct=20`
- **Per-model overrides (`thresholdsByModel`)**:
  `python scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"45%","hardCeiling":"60%","modelSwitchThreshold":"20%","idleColdReadMinutes":5,"idleColdReadMode":"guard"},"gemini":{"sweetSpot":"50%","accountSwitchThreshold":"28%"}}'`
  Matches case-insensitive substrings of the active model name (longest match wins).
- **Atomic persistence**: runtime state files and CLI `--set` / `--reset` writes (plus MCP saves) use temp-file + atomic replace so concurrent hooks or sibling plugins never observe partial JSON.
- **Reset user overrides**: `python scripts/compact_guard.py --reset`

## 4-Layer Precedence

1. Bundled `config.json` (lowest)
2. Workspace `<repo>/.agents/compact-guard.json` (team-shareable per-repo defaults)
3. Persistent user `~/.gemini/config/compact-guard.json` (survives plugin updates)
4. `COMPACT_GUARD_*` environment variables (highest)
