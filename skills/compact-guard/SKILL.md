---
name: compact-guard
description: >-
  Check, diagnose, and customize Compact Guard context-window thresholds,
  notice styles (card/compact/detailed/off), optional desktop toasts,
  per-model overrides, workspace overrides, cold-cache-miss alerts, and the
  v1.4.0 visual MCP App settings panel for Antigravity (Desktop, Web, and
  Mobile Remote Control).
---

# Compact Guard

Compact Guard is a zero-injection `PreInvocation` advisor that shows inline
`/compact` and session-aging cards without adding tokens to model prompts or
breaking KV prompt cache. Hook stdout uses ASCII-escaped UTF-8 JSON so reminders
render reliably across Windows CJK locales, Desktop, Web, and Mobile Remote Control.

## Visual Settings Panel (MCP App, v1.4.0)

Use `open_settings` (or the plugin detail page starter prompt "Open Compact Guard visual settings panel") to open the zero-dependency visual settings panel. The panel registers both Antigravity UI entrypoints:

- **Left Sidebar > Plugins** full-page view (`global` entrypoint)
- **Side panel > `+` menu** / **Overview > Plugins** (`aux_pane` entrypoint)

The panel configures every setting with live notice previews: `noticeStyle` (`card`/`compact`/`detailed`/`off`), `desktopToast` with one-click test toast, `language`, all context thresholds, `hardBrake`, `coldMiss*`, deduplication, `skipSubagents`, per-model `thresholdsByModel` rows, and live `--doctor` diagnostics with recent conversations.

- `open_settings` is visible to the model and Antigravity UI entrypoints.
- `get_settings`, `save_settings`, `reset_settings`, and `test_toast` use `"visibility": ["app"]`, so only the settings UI calls them and the model does not see them in Antigravity App.
- Saving writes validated overrides atomically to `~/.gemini/config/compact-guard.json`; Reset removes that user override file.
- To run with zero MCP processes, disable only the settings server with `agy mcp disable compact-guard_settings`; 100% of hook functionality (`hooks.json` + `scripts/compact_guard.py`) keeps working unchanged.

## Diagnostic & Config CLI

Run from the plugin root (or via `$PLUGIN_ROOT/scripts/compact_guard.py`):

- **Diagnostics**: `python scripts/compact_guard.py --doctor [--cwd <workspace>]`
  Reports Python/encoding info, active `noticeStyle`/`desktopToast`, 4-layer config
  sources, resolved 512k/200k thresholds, sibling `auto-compact` detection, and
  up to 8 recent conversations with live read-only SQLite metrics.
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
  Detached, non-blocking OS notification (Windows WinRT Toast, macOS `osascript`, Linux `notify-send`). Combine with `noticeStyle=off` for toast-only alerts.
- **Cold-cache-miss alert**:
  `--set coldMissEnabled=true --set coldMissMinTokens=180K --set coldMissMaxHitPct=20`
- **Per-model overrides (`thresholdsByModel`)**:
  `python scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"45%","hardCeiling":"60%"},"gemini":{"sweetSpot":"50%"}}'`
  Matches case-insensitive substrings of the active model name (longest match wins).
- **Reset user overrides**: `python scripts/compact_guard.py --reset`

## 4-Layer Precedence

1. Bundled `config.json` (lowest)
2. Workspace `<repo>/.agents/compact-guard.json` (team-shareable per-repo defaults)
3. Persistent user `~/.gemini/config/compact-guard.json` (survives plugin updates)
4. `COMPACT_GUARD_*` environment variables (highest)
