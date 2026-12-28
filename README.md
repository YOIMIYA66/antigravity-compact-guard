<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Zero-Injection, Ban-Safe, Fully Customizable Context Window Advisor for Google Antigravity</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#why-compact-guard">Why?</a> ·
    <a href="#empirical-defaults-512k-replay">Empirical Defaults</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration">Configuration</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Account_Ban_Risk-Zero_(Official_Hooks)-38BDF8?style=flat-square" alt="Zero Ban Risk" />
    <img src="https://img.shields.io/badge/Thresholds-Custom_%25_or_Tokens-8B5CF6?style=flat-square" alt="Custom Thresholds" />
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

**Compact Guard** monitors your active session locally and renders crisp, non-repeating inline cards right when you hit your **customizable** sweet spot, hard ceiling, or session-aging limit — shipped with **empirically optimized defaults (`48%` / `62%` / `4` compactions)** out of the box.

> Want **5-gate automatic `/compact` execution** on Antigravity Desktop too? Pair with our sister plugin **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** (`48%` early heads-up → `55%` safe auto-compact → `62%` redline fallback!).

---

## Core Guarantees

| Guarantee | How Compact Guard Enforces It |
| :--- | :--- |
| **Zero Prompt Injection (`0` Tokens)** | Uses Antigravity's official `PreInvocation` `systemMessage.metadata.user_markdown` field with `systemMessage: ""`. The UI displays an inline card **only to you** — **0 tokens are sent to the LLM**, so your KV prompt cache stays **100% intact**. |
| **Zero Account-Ban / ToS Risk** | 100% official `hooks.json` lifecycle plugin + local **read-only** SQLite (`?mode=ro`). Zero network requests, zero undocumented RPCs, zero UI/DOM auto-clicking, zero client binary patching, zero credential access. |
| **Fully Customizable (Zero Hardcoding)** | Every threshold accepts **percentage (`"48%"`) OR exact tokens (`"260K"`, `"0.3M"`, `260000`)**, or `null`/`"off"` to disable a tier. User overrides live in `~/.gemini/config/compact-guard.json` so `git pull` never wipes your settings. |
| **Zero Nagging / No Frequent Compaction** | Checks only at turn start (`invocationNum == 0`), skips subagents automatically, fires **at most once per tier per compaction cycle**, and resets cleanly after `/compact` drops context below `resetBelow`. |
| **Zero Dependencies & Fail-Open** | Pure Python 3 standard library (`sqlite3`, `json`, `pathlib`) — `< 5ms` read-only DB query (`~0.1s` total hook run) and always fails open (`{}`) so your agent loop is never interrupted. |

---

## Empirical Defaults (512K Replay)

Defaults were calibrated via counterfactual replay across **47 real 512K development sessions (15,799 model calls, 141 compactions, 500 cold cache misses)**:

- Below `220k` (`43%`): compresses too frequently (`~33–43` calls / `12–16 min` per cycle), disrupting flow and exhausting summary budget early.
- **`48%` (`~246k` on 512K) — Default `sweetSpot`**: cuts input cost by **`~30%`** vs waiting until `480k` while giving ~51–54 calls (~19–20 min active coding) per cycle — ideal for an early heads-up before pauses or milestones.
- **`62%` (`~317k` on 512K) — Default `hardCeiling`**: catches sessions right past the `280k–300k` cost knee where uncached cache-miss penalties spike sharply.

Every single default is 100% overridable to match your own model window and workflow!

---

## Quick Install

### Prerequisites

- **Google Antigravity** (App, CLI, or IDE with plugin/hook support)
- **Python 3.8+** available as `python`, `python3`, or `py -3` on your `PATH` (stdlib only — no `pip install` needed)

### macOS / Linux

```bash
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git ~/.gemini/config/plugins/compact-guard
```

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git "$env:USERPROFILE\.gemini\config\plugins\compact-guard"
```

---

## Configuration (3 Persistent Layers)

Settings are resolved in order (highest priority wins):
1. **Environment variables** (`COMPACT_GUARD_SWEET_SPOT=260K`, etc.)
2. **User persistent config** (`~/.gemini/config/compact-guard.json` — **survives `git pull`!**)
3. **Bundled defaults** (`config.json` inside the plugin folder)

### One-Command CLI Customization

```bash
# View effective config and resolved token counts on 512K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# Customize with percentages OR exact tokens (saved to ~/.gemini/config/compact-guard.json)
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=50% --set maxCompactionsBeforeHandoff=5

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
  "hardBrakeAt": "70%"
}
```

| Field | Env Var Override | Default | Accepts |
| :--- | :--- | :---: | :--- |
| `sweetSpot` | `COMPACT_GUARD_SWEET_SPOT` | `"48%"` | `%` (`"48%"`, `48`), tokens (`"250K"`, `"0.3M"`, `250000`), or `null`/`"off"` |
| `hardCeiling` | `COMPACT_GUARD_HARD_CEILING` | `"62%"` | `%`, tokens, or `null`/`"off"` |
| `resetBelow` | `COMPACT_GUARD_RESET_BELOW` | `"25%"` | `%`, tokens, or `null`/`"off"` |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | Integer (`0` disables aging notice) |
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
