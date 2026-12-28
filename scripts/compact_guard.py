#!/usr/bin/env python3
"""Compact Guard: Zero-injection, ban-safe context window advisor for Antigravity.

Official Antigravity PreInvocation lifecycle hook:
- Reads local conversation SQLite read-only (?mode=ro with immutable fallback).
- Zero network calls, zero undocumented RPCs, zero UI automation.
- Emits inline UI reminders via `systemMessage.metadata.user_markdown` with an
  empty `systemMessage` string so 0 tokens are injected into the model prompt
  and KV prompt cache stays 100% untouched.
- Fires at most once per threshold bucket per compaction cycle and resets
  automatically once `/compact` lowers context below `resetBelowPct`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CONFIG: Dict[str, Any] = {
    "sweetSpotPct": 45,
    "hardCeilingPct": 59,
    "resetBelowPct": 25,
    "maxCompactionsBeforeHandoff": 4,
    "skipSubagents": True,
    "language": "auto",
    "hardBrake": False,
    "hardBrakePct": 65,
}

# Fallback default context window if model metadata omits capacity
DEFAULT_CTX_CAP = 512_000
# Step type used by Antigravity for compaction checkpoints
COMPACTION_STEP_TYPE = 23
# CJK Unicode range for automatic zh/en language detection
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")


# ---------------------------------------------------------------------------
# Lightweight stdlib-only protobuf wire parser (no external dependencies)
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    n = len(buf)
    while pos < n:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint overflow")
    raise ValueError("truncated varint")


def decode_protobuf(buf: bytes) -> Optional[List[Tuple[int, int, Any]]]:
    """Decode raw protobuf wire bytes into a list of (field_num, wire_type, value)."""
    if not isinstance(buf, (bytes, bytearray)) or not buf:
        return None
    pos = 0
    n = len(buf)
    out: List[Tuple[int, int, Any]] = []
    while pos < n:
        try:
            tag, pos = _read_varint(buf, pos)
        except ValueError:
            return None
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0 or field_num > 10_000:
            return None
        if wire_type == 0:
            try:
                val, pos = _read_varint(buf, pos)
            except ValueError:
                return None
            out.append((field_num, 0, val))
        elif wire_type == 1:
            if pos + 8 > n:
                return None
            out.append((field_num, 1, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:
            try:
                length, pos = _read_varint(buf, pos)
            except ValueError:
                return None
            if length < 0 or pos + length > n:
                return None
            out.append((field_num, 2, buf[pos : pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                return None
            out.append((field_num, 5, buf[pos : pos + 4]))
            pos += 4
        else:
            return None
    return out


def _get_fields(items: Optional[List[Tuple[int, int, Any]]], field_num: int) -> List[Any]:
    if not items:
        return []
    return [val for f, _wt, val in items if f == field_num]


def parse_gen_metadata(blob: bytes) -> Optional[Dict[str, Any]]:
    """Extract token usage, cache hit ratio, model name, and context cap from gen_metadata."""
    top = decode_protobuf(blob)
    f1_list = _get_fields(top, 1)
    if not f1_list or not isinstance(f1_list[0], (bytes, bytearray)):
        return None
    f1 = decode_protobuf(f1_list[0])
    f4_list = _get_fields(f1, 4)
    if not f4_list or not isinstance(f4_list[0], (bytes, bytearray)):
        return None
    usage = decode_protobuf(f4_list[0])
    if not usage:
        return None

    usage_map = {f: v for f, wt, v in usage if wt == 0}
    uncached = int(usage_map.get(2, 0))
    cached = int(usage_map.get(5, 0))
    total_input = uncached + cached
    if total_input <= 0:
        return None

    model_fields = _get_fields(f1, 21)
    model_name = (
        model_fields[0].decode("utf-8", "replace")
        if model_fields and isinstance(model_fields[0], (bytes, bytearray))
        else ""
    )

    ctx_cap = DEFAULT_CTX_CAP
    f9_list = _get_fields(f1, 9)
    if f9_list and isinstance(f9_list[0], (bytes, bytearray)):
        f9 = decode_protobuf(f9_list[0])
        f10_list = _get_fields(f9, 10)
        if f10_list and isinstance(f10_list[0], (bytes, bytearray)):
            f10 = decode_protobuf(f10_list[0])
            cap_fields = _get_fields(f10, 4)
            if cap_fields and isinstance(cap_fields[0], int) and cap_fields[0] >= 16_000:
                ctx_cap = int(cap_fields[0])

    return {
        "uncached": uncached,
        "cached": cached,
        "totalInput": total_input,
        "cacheHitPct": (cached / total_input) * 100.0,
        "ctxCap": ctx_cap,
        "modelName": model_name,
    }


# ---------------------------------------------------------------------------
# Configuration & path resolution
# ---------------------------------------------------------------------------

def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def load_config(plugin_root: Optional[Path] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    roots: List[Path] = []
    if plugin_root is not None:
        roots.append(plugin_root)
    else:
        env_root = os.environ.get("PLUGIN_ROOT")
        if env_root:
            roots.append(Path(env_root))
        roots.append(Path(__file__).resolve().parent.parent)

    env_data = os.environ.get("PLUGIN_DATA")
    if env_data:
        roots.append(Path(env_data))

    for root in roots:
        cfg_file = root / "config.json"
        if cfg_file.is_file():
            try:
                loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass

    # Environment variable overrides
    env_int_map = {
        "COMPACT_GUARD_SWEET_SPOT_PCT": "sweetSpotPct",
        "COMPACT_GUARD_HARD_CEILING_PCT": "hardCeilingPct",
        "COMPACT_GUARD_RESET_BELOW_PCT": "resetBelowPct",
        "COMPACT_GUARD_MAX_COMPACTIONS": "maxCompactionsBeforeHandoff",
        "COMPACT_GUARD_HARD_BRAKE_PCT": "hardBrakePct",
    }
    for env_key, cfg_key in env_int_map.items():
        raw = os.environ.get(env_key)
        if raw:
            try:
                cfg[cfg_key] = int(float(raw))
            except ValueError:
                pass

    if os.environ.get("COMPACT_GUARD_SKIP_SUBAGENTS"):
        cfg["skipSubagents"] = _parse_bool(os.environ["COMPACT_GUARD_SKIP_SUBAGENTS"])
    if os.environ.get("COMPACT_GUARD_HARD_BRAKE"):
        cfg["hardBrake"] = _parse_bool(os.environ["COMPACT_GUARD_HARD_BRAKE"])
    if os.environ.get("COMPACT_GUARD_LANG"):
        cfg["language"] = os.environ["COMPACT_GUARD_LANG"].strip().lower()

    # Clamp sane bounds
    cfg["sweetSpotPct"] = max(10, min(90, int(cfg["sweetSpotPct"])))
    cfg["hardCeilingPct"] = max(cfg["sweetSpotPct"] + 5, min(95, int(cfg["hardCeilingPct"])))
    cfg["resetBelowPct"] = max(5, min(cfg["sweetSpotPct"] - 5, int(cfg["resetBelowPct"])))
    cfg["maxCompactionsBeforeHandoff"] = max(1, int(cfg["maxCompactionsBeforeHandoff"]))
    cfg["hardBrakePct"] = max(cfg["hardCeilingPct"], min(98, int(cfg["hardBrakePct"])))
    return cfg


def resolve_app_data_dir(payload: Dict[str, Any]) -> Path:
    """Derive Antigravity's appDataDir dynamically without hardcoding usernames."""
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        p = Path(art_dir).resolve()
        # Standard layout: <appDataDir>/brain/<conversationId>
        if p.parent.name == "brain":
            return p.parent.parent
        # Fallback if artifact dir has extra nesting
        for parent in p.parents:
            if (parent / "conversations").is_dir():
                return parent

    transcript = payload.get("transcriptPath")
    if isinstance(transcript, str) and transcript.strip():
        for parent in Path(transcript).resolve().parents:
            if (parent / "conversations").is_dir():
                return parent

    return Path.home() / ".gemini" / "antigravity"


# ---------------------------------------------------------------------------
# Read-only SQLite inspection
# ---------------------------------------------------------------------------

def _open_readonly_sqlite(db_path: Path) -> Optional[sqlite3.Connection]:
    """Open SQLite strictly read-only, falling back to immutable mode if WAL-locked."""
    if not db_path.is_file():
        return None
    posix = db_path.as_posix()
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        try:
            return sqlite3.connect(f"file:{posix}{suffix}", uri=True, timeout=0.5)
        except Exception:
            continue
    return None


def is_subagent_conversation(app_data_dir: Path, conversation_id: str) -> bool:
    """Return True when conversation_summaries.db marks nesting_depth > 0."""
    sdb = app_data_dir / "conversation_summaries.db"
    conn = _open_readonly_sqlite(sdb)
    if conn is None:
        return False
    try:
        row = conn.execute(
            "SELECT nesting_depth FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
            (conversation_id,),
        ).fetchone()
        return bool(row and row[0] is not None and int(row[0]) > 0)
    except Exception:
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def read_conversation_metrics(app_data_dir: Path, conversation_id: str) -> Optional[Dict[str, Any]]:
    """Read latest context usage and compaction count from local conversation DB."""
    db_path = app_data_dir / "conversations" / f"{conversation_id}.db"
    conn = _open_readonly_sqlite(db_path)
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx DESC LIMIT 8"
        ).fetchall()
        latest: Optional[Dict[str, Any]] = None
        for _idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            parsed = parse_gen_metadata(data)
            if parsed is not None:
                latest = parsed
                break
        if latest is None:
            return None

        compactions = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM steps WHERE step_type = ?",
                (COMPACTION_STEP_TYPE,),
            ).fetchone()
            if row and row[0]:
                compactions = int(row[0])
        except Exception:
            compactions = 0

        latest["compactionCount"] = compactions
        return latest
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Anti-nagging state management
# ---------------------------------------------------------------------------

def _state_file_path(payload: Dict[str, Any], app_data_dir: Path) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        return Path(art_dir) / "scratch" / ".compact_guard_state.json"
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data:
        return Path(env_data) / "compact_guard_state.json"
    return app_data_dir / "compact_guard_state.json"


def _load_state(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Bilingual message formatting
# ---------------------------------------------------------------------------

def detect_language(cfg_lang: str, last_user_input: str) -> str:
    if cfg_lang in ("zh", "zh-cn", "cn"):
        return "zh"
    if cfg_lang in ("en", "en-us"):
        return "en"
    if last_user_input and _CJK_RE.search(last_user_input):
        return "zh"
    return "en"


def _fmt_k(tokens: int) -> str:
    return f"{tokens / 1000.0:.1f}k"


def build_notice_markdown(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    max_compactions: int,
) -> str:
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{metrics['ctxCap'] // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))

    if lang == "zh":
        stats = f"`{used_k} / {cap_k}`（**{pct_i}%**）· 缓存命中 `{hit}` · 已压缩 `{compactions}` 次"
        if tier == "handoff":
            return (
                f"**[Compact Guard] 建议开新会话交接（已累计压缩 {compactions} 次）**\n"
                f"- 当前上下文：{stats}\n"
                f"- 连续压缩超过 `{max_compactions}` 次后摘要底座会明显膨胀，建议在当前里程碑结束后生成 `handoff` 并开启新对话，而非继续原地 `/compact`。"
            )
        if tier == "hard_ceiling":
            extra = (
                f"（已压缩 `{compactions}` 次，建议直接 `handoff` 开新对话）"
                if compactions >= max_compactions
                else "（建议本轮后立即 `/compact <下一步指令>`）"
            )
            return (
                f"**[Compact Guard] 上下文已触及硬上限红线** {extra}\n"
                f"- 当前上下文：{stats}\n"
                f"- 超过 `60%` 后长停顿/缓存未命中代价显著放大；若接下来需要等外部审核或切换账号，请先执行 `/compact`。"
            )
        # sweet_spot
        return (
            f"**[Compact Guard] 已进入 `/compact` 甜品区间**\n"
            f"- 当前上下文：{stats}\n"
            f"- 建议在当前小节点完成后执行 `/compact <下一步指令>`；若即将离开超过 `5–10` 分钟（等待外部审核或换号），现在压缩最省额度。（零 Token 注入，不影响模型缓存）"
        )

    # English
    stats = f"`{used_k} / {cap_k}` (**{pct_i}%**) · cache hit `{hit}` · compactions `{compactions}`"
    if tier == "handoff":
        return (
            f"**[Compact Guard] Session aging — recommend fresh handoff ({compactions} compactions)**\n"
            f"- Current context: {stats}\n"
            f"- After `{max_compactions}+` compactions in one thread, summary overhead compounds. Prefer a clean handoff + new conversation after this milestone."
        )
    if tier == "hard_ceiling":
        extra = (
            f"(`{compactions}` compactions so far — consider a fresh handoff)"
            if compactions >= max_compactions
            else "(run `/compact <next-step>` after this turn)"
        )
        return (
            f"**[Compact Guard] Context reached hard ceiling** {extra}\n"
            f"- Current context: {stats}\n"
            f"- Beyond `60%`, cache misses and idle TTL drops become expensive. Compact now if an external wait or account switch is coming."
        )
    return (
        f"**[Compact Guard] Context entered the `/compact` sweet spot**\n"
        f"- Current context: {stats}\n"
        f"- Run `/compact <next-step>` at your next natural milestone — or right before any `5–10+ min` pause to avoid cold-cache penalties. *(0 tokens injected into model context.)*"
    )


def build_hard_brake_message(metrics: Dict[str, Any], pct: float, lang: str) -> str:
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{metrics['ctxCap'] // 1000}k"
    pct_i = int(round(pct))
    if lang == "zh":
        return (
            f"[Compact Guard 硬刹车] 当前上下文已达 {used_k} / {cap_k} ({pct_i}%)。"
            "为避免高额未命中消耗，已拦截一次发送——建议先输入 `/compact <下一步>`；"
            "若仍需直接继续，重新发送消息即可自动放行。"
        )
    return (
        f"[Compact Guard Hard Brake] Context is at {used_k} / {cap_k} ({pct_i}%). "
        "Paused once to protect quota — run `/compact <next-step>`, or resend your message to continue."
    )


# ---------------------------------------------------------------------------
# Core evaluation logic (pure & unit-testable)
# ---------------------------------------------------------------------------

def evaluate_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Evaluate a PreInvocation payload and return strict Antigravity hook JSON."""
    if not isinstance(payload, dict):
        return {}

    # Gate on turn start only (invocationNum == 0) to prevent mid-turn tool-loop spam
    inv_num = payload.get("invocationNum", 0)
    if inv_num != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

    # Never nag if the user is already running /compact
    last_input = str(payload.get("lastUserInput") or "")
    if last_input.lstrip().lower().startswith("/compact"):
        return {}

    cfg = cfg if cfg is not None else load_config()
    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)

    if cfg.get("skipSubagents", True) and is_subagent_conversation(app_dir, conversation_id):
        return {}

    metrics = read_conversation_metrics(app_dir, conversation_id)
    if metrics is None:
        return {}

    ctx_cap = max(1, int(metrics["ctxCap"]))
    pct = (metrics["totalInput"] / ctx_cap) * 100.0
    compactions = int(metrics["compactionCount"])

    state_path = _state_file_path(payload, app_dir)
    all_state = _load_state(state_path)
    conv_state = all_state.get(conversation_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_compactions = int(conv_state.get("compactionCount", -1))
    notified: List[str] = list(conv_state.get("notified", []))
    brake_used = bool(conv_state.get("hardBrakeUsed", False))

    # Reset cycle flags whenever a compaction happened or context dropped below reset floor
    if (last_compactions >= 0 and compactions != last_compactions) or pct < float(cfg["resetBelowPct"]):
        notified = [t for t in notified if t == "handoff"]
        brake_used = False

    lang = detect_language(str(cfg.get("language", "auto")), last_input)
    max_comp = int(cfg["maxCompactionsBeforeHandoff"])

    # Optional opt-in hard brake (fires at most once per compaction cycle)
    if cfg.get("hardBrake", False) and not brake_used and pct >= float(cfg["hardBrakePct"]):
        conv_state = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": True,
            "lastPct": round(pct, 1),
            "updatedAt": int(time.time()),
        }
        all_state[conversation_id] = conv_state
        _save_state(state_path, all_state)
        return {
            "injectSteps": [
                {
                    "errorMessage": {
                        "userMessage": build_hard_brake_message(metrics, pct, lang)
                    }
                }
            ],
            "terminationBehavior": "terminate",
        }

    # Determine highest unnotified advisory tier
    tier_to_emit: Optional[str] = None
    if pct >= float(cfg["hardCeilingPct"]) and "hard_ceiling" not in notified:
        tier_to_emit = "hard_ceiling"
        if "sweet_spot" not in notified:
            notified.append("sweet_spot")
        notified.append("hard_ceiling")
    elif pct >= float(cfg["sweetSpotPct"]) and "sweet_spot" not in notified:
        tier_to_emit = "sweet_spot"
        notified.append("sweet_spot")
    elif compactions >= max_comp and "handoff" not in notified:
        tier_to_emit = "handoff"
        notified.append("handoff")

    # Persist state if reset occurred or a new tier fired
    if (
        tier_to_emit is not None
        or last_compactions != compactions
        or conv_state.get("notified") != notified
        or conv_state.get("hardBrakeUsed") != brake_used
    ):
        all_state[conversation_id] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": brake_used,
            "lastPct": round(pct, 1),
            "updatedAt": int(time.time()),
        }
        _save_state(state_path, all_state)

    if tier_to_emit is None:
        return {}

    markdown = build_notice_markdown(tier_to_emit, metrics, pct, lang, max_comp)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {
                        "user_markdown": markdown,
                    },
                }
            }
        ]
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        result = evaluate_hook(payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception:
        # Always fail open so the agent loop is never disrupted
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
