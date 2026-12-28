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
    <a href="#configuration-4-persistent-layers">Configuration</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Account_Ban_Risk-Zero_(Official_Hooks)-38BDF8?style=flat-square" alt="Zero Ban Risk" />
    <img src="https://img.shields.io/badge/Surfaces-App_%C2%B7_CLI_%C2%B7_Web_%C2%B7_Mobile-8B5CF6?style=flat-square" alt="All Surfaces" />
    <img src="https://img.shields.io/badge/Dependencies-Python_3_Stdlib_Only-6366F1?style=flat-square" alt="Zero Dependencies" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## Why Compact Guard?

In long **Google Antigravity** sessions (especially on 512K-window models), built-in automatic compaction only triggers near **`~495k–512k` (`~97%`)**. Waiting that long burns quota rapidly:

- **High uncached input penalties** when a pause (`> 5–10 min`, e.g., waiting for external code review or switching accounts) expires your KV prompt cache.
- **Compounding summary bloat** when a single thread is compacted `5+` times instead of handing off cleanly to a fresh session.
- **No threshold slider in Antigravity App** (unlike Antigravity CLI, which supports `AGY_CLI_AUTO_COMPACT_OVERRIDE`).

**Compact Guard v1.2** monitors your active session locally and renders crisp, non-repeating inline cards across **Antigravity App, CLI, and Remote Control (Web & Mobile)** right when you hit your customizable **sweet spot (`48%`)**, **hard ceiling (`62%`)**, **session-aging handoff (`4` compactions)**, or **high-context cold cache miss (`>= 180K`, `< 20%` hit)**.

> Want **Wait-for-Focus + 5-gate automatic `/compact` execution** on Antigravity Desktop too? Pair with our sister plugin **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback, with automatic cross-plugin card deduplication!).

---

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Compact Guard v1.2 Zero-Injection Pipeline" width="100%" />
</picture>

---

## What's New in v1.2.0

- **Cross-Locale & Remote Control (Web / Mobile) Fix**: Hook stdin is decoded strictly as UTF-8 bytes and hook stdout emits pure ASCII-escaped JSON (`ensure_ascii=True`), eliminating Windows `cp936`/CJK `protojson` UTF-8 rejections so inline cards render reliably across **Desktop App, Web Remote Control, and Antigravity Mobile**.
- **High-Context Cold-Cache-Miss Diagnostic**: Detects sudden KV cache drops (`< 20%` hit at `>= 180K` tokens, excluding post-compaction summary rebuilds) and advises compacting before future `5–10+ min` pauses.
- **4-Layer Configuration & Per-Model Overrides (`thresholdsByModel`)**: Supports workspace-level `.agents/compact-guard.json` plus per-model substring overrides (e.g., separate thresholds for `"claude"` vs `"gemini"`).
- **Dual-Plugin Deduplication**: Automatically coordinates with **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** so you never see stacked duplicate handoff or redline cards.
- **Bundled Skill (`skills/compact-guard/SKILL.md`) & `--doctor` CLI**: Out-of-the-box chat prompts plus one-command diagnostics across config layers and live active sessions.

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
| **Wait-for-Focus Window (`180s`)** | N/A (instant inline card) | Polls cleanly until you return to the tab |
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
# Run full diagnostics (config layers, resolved thresholds, sibling plugin, live sessions)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --doctor

# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# Customize with percentages OR exact tokens (saved to ~/.gemini/config/compact-guard.json)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set coldMissMinTokens=200K --set maxCompactionsBeforeHandoff=5

# Set per-model threshold overrides
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"55%","hardCeiling":"72%"}}'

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
  "hardBrake": false,
  "hardBrakeAt": "70%",
  "deduplicateWithAutoCompact": true,
  "coldMissEnabled": true,
  "coldMissMinTokens": "180K",
  "coldMissMaxHitPct": 20,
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
| `deduplicateWithAutoCompact` | `COMPACT_GUARD_DEDUPLICATE` | `true` | `true` / `false` |
| `thresholdsByModel` | — | `{}` | JSON map of model substring → threshold overrides |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | `true` / `false` |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"`, `"en"`, or `"zh"` |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | Opt-in once-per-cycle pre-turn pause |
| `hardBrakeAt` | `COMPACT_GUARD_HARD_BRAKE_AT` | `"70%"` | `%`, tokens, or `null`/`"off"` |

> **Using Antigravity CLI (`agy` v1.5.15+)?** Pair Compact Guard (App) with Google's official CLI env var: `export AGY_CLI_AUTO_COMPACT_OVERRIDE=280K` (or `55%`).

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 YOIMIYA66
