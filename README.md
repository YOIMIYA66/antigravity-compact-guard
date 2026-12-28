<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Zero-Injection, Ban-Safe Context Window Advisor for Google Antigravity</strong></p>

  <p>
    <a href="./README_zh.md">中文文档</a> ·
    <a href="#why-compact-guard">Why?</a> ·
    <a href="#quick-install">Quick Install</a> ·
    <a href="#configuration">Configuration</a> ·
    <a href="#how-it-works">How It Works</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Model_Token_Injection-0_tokens-10B981?style=flat-square" alt="0 Token Injection" />
    <img src="https://img.shields.io/badge/Account_Ban_Risk-Zero_(Official_Hooks)-38BDF8?style=flat-square" alt="Zero Ban Risk" />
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

**Compact Guard** solves this with a lightweight, purely local Antigravity plugin that monitors your active session's real token usage and renders crisp, non-repeating inline cards right when you hit the **`/compact` sweet spot (`45%` / `~230k` on 512K)**, **hard ceiling (`59%` / `~300k`)**, or **session-aging threshold (`4+` compactions)**.

---

## Core Guarantees

| Guarantee | How Compact Guard Enforces It |
| :--- | :--- |
| **Zero Prompt Injection (`0` Tokens)** | Uses Antigravity's official `PreInvocation` `systemMessage.metadata.user_markdown` field with `systemMessage: ""`. The UI displays an inline card **only to you** — **0 tokens are sent to the LLM**, so your KV prompt cache stays **100% intact**. |
| **Zero Account-Ban / ToS Risk** | 100% official `hooks.json` lifecycle plugin + local **read-only** SQLite (`?mode=ro`). Zero network requests, zero undocumented RPCs, zero UI/DOM auto-clicking, zero client binary patching, zero credential access. |
| **Zero Nagging / No Frequent Compaction** | Checks only at turn start (`invocationNum == 0`), skips subagent threads automatically, fires **at most once per threshold tier per compaction cycle**, and resets cleanly after `/compact` drops context below `25%`. |
| **Zero Dependencies & Fail-Open** | Pure Python 3 standard library (`sqlite3`, `json`, `pathlib`) — `< 5ms` read-only DB query (`~0.1s` total hook run) and always fails open (`{}`) if anything is unreadable so your agent loop is never interrupted. |
| **Bilingual Auto-Detection** | Automatically renders Chinese or English cards based on your prompt language (`"language": "auto"`), or force `"en"` / `"zh"`. |

---

## What It Looks Like

When a conversation crosses **`45%`** (`~230k / 512k`), Compact Guard injects a **human-only** inline card once:

> **[Compact Guard] Context entered the `/compact` sweet spot**
> - Current context: `238.4k / 512k` (**47%**) · cache hit `96.2%` · compactions `1`
> - Run `/compact <next-step>` at your next natural milestone — or right before any `5–10+ min` pause to avoid cold-cache penalties. *(0 tokens injected into model context.)*

And if a thread crosses **`59%`** (`~300k`) or reaches **`4+` compactions**, it emits a single escalation card recommending `/compact` or a clean `handoff` into a fresh conversation.

---

## Architecture (`How It Works`)

```mermaid
flowchart LR
    A["Turn Start<br/>(PreInvocation · invocationNum == 0)"] --> B["Read-Only SQLite<br/>conversations/&lt;id&gt;.db"]
    B --> C{"Subagent?<br/>nesting_depth &gt; 0"}
    C -- Yes --> Z["Return {} (Silent)"]
    C -- No --> D["Decode Latest gen_metadata<br/>&amp; Compaction Count"]
    D --> E{"Crossed Unnotified Tier?<br/>45% · 59% · 4+ Compactions"}
    E -- No --> Z
    E -- Yes --> F["Emit user_markdown Card<br/>(systemMessage: '')"]
    F --> G["Human Sees Inline Card<br/>Model Sees 0 Extra Tokens"]
```

### Why Not Silently Auto-Execute `/compact`?

Antigravity App's official Hook and `ConversationService` contracts intentionally do not expose a programmatic `compact` trigger. Simulating keyboard/mouse clicks or calling undocumented internal endpoints risks breaking across updates or violating Terms of Service. Compact Guard deliberately stays **100% inside official documented APIs** so your account stays completely safe.

> **Using Antigravity CLI (`agy` v1.5.15+)?**
> Antigravity CLI natively supports a 100% official auto-compaction threshold environment variable:
> ```bash
> export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K   # or 48%
> ```
> Pair `AGY_CLI_AUTO_COMPACT_OVERRIDE` for CLI sessions with **Compact Guard** for Antigravity App desktop sessions!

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

Antigravity automatically discovers plugins in `~/.gemini/config/plugins/`. Open **Plugins → Installed → Compact Guard** to verify it is enabled (refresh or restart the desktop app if the UI cache hasn't picked up the new folder yet).

---

## Configuration

Edit `config.json` inside the plugin directory (or override via environment variables):

```json
{
  "sweetSpotPct": 45,
  "hardCeilingPct": 59,
  "resetBelowPct": 25,
  "maxCompactionsBeforeHandoff": 4,
  "skipSubagents": true,
  "language": "auto",
  "hardBrake": false,
  "hardBrakePct": 65
}
```

| Field | Env Var Override | Default | Description |
| :--- | :--- | :---: | :--- |
| `sweetSpotPct` | `COMPACT_GUARD_SWEET_SPOT_PCT` | `45` | First gentle advisory (`~230k` on 512K window). |
| `hardCeilingPct` | `COMPACT_GUARD_HARD_CEILING_PCT` | `59` | Strong warning before cache-miss costs spike (`~300k` on 512K). |
| `resetBelowPct` | `COMPACT_GUARD_RESET_BELOW_PCT` | `25` | Automatically resets per-cycle reminders after `/compact`. |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | Recommends a fresh handoff thread after N compactions. |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | Ignores child/subagent sessions (`nesting_depth > 0`). |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"` (matches your prompt), `"en"`, or `"zh"`. |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | Opt-in: pauses **once** before sending a turn at `>= hardBrakePct` via `terminationBehavior: "terminate"`; resending proceeds immediately. |
| `hardBrakePct` | `COMPACT_GUARD_HARD_BRAKE_PCT` | `65` | Threshold for optional `hardBrake` (`~333k` on 512K). |

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 YOIMIYA66
