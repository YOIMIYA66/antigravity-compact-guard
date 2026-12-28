#!/usr/bin/env python3
"""Compact Guard v1.1.0: Zero-injection, ban-safe, fully customizable context advisor.

Official Antigravity PreInvocation lifecycle hook:
- Reads local conversation SQLite strictly read-only (?mode=ro, immutable=1 fallback).
- Zero network calls, zero undocumented RPCs, zero UI automation.
- Emits inline UI reminders via `systemMessage.metadata.user_markdown` with an
  empty `systemMessage` string so 0 tokens are injected into the model prompt
  and KV prompt cache stays 100% intact.
- Supports flexible percentage ("48%", 48) OR absolute token ("250K", "0.3M", 250000)
  thresholds, user-persistent config (~/.gemini/config/compact-guard.json),
  environment overrides, and CLI `--show` / `--set key=value` / `--reset`.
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
    "sweetSpot": "48%",
    "hardCeiling": "62%",
    "resetBelow": "25%",
    "maxCompactionsBeforeHandoff": 4,
    "skipSubagents": True,
    "language": "auto",
    "hardBrake": False,
    "hardBrakeAt": "70%",
}

# Backward-compatibility aliases for v1.0.0 configs
_LEGACY_KEY_MAP = {
    "sweetSpotPct": "sweetSpot",
    "hardCeilingPct": "hardCeiling",
    "resetBelowPct": "resetBelow",
    "hardBrakePct": "hardBrakeAt",
}

DEFAULT_CTX_CAP = 512_000
COMPACTION_STEP_TYPE = 23
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_THRESH_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(%|k|m)?\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Flexible threshold parsing (% or K/M/raw tokens, or null/off to disable)
# ---------------------------------------------------------------------------

def parse_threshold(value: Any, ctx_cap: int) -> Optional[int]:
    """Resolve a user threshold into absolute tokens, or None if disabled.

    Formats:
      - None / False / "" / "off" / "none" / 0  -> None (disabled)
      - "48%" or number in (0, 100]             -> percentage of ctx_cap
      - "250K" / "0.3M" / number > 100          -> absolute token count
    """
    if value is None or value is False:
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        if value <= 100:
            return max(1, int(round(ctx_cap * (float(value) / 100.0))))
        return int(round(value))

    text = str(value).strip()
    if not text or text.lower() in ("off", "none", "null", "false", "0"):
        return None
    m = _THRESH_RE.match(text)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if num <= 0:
        return None
    if unit == "%":
        return max(1, int(round(ctx_cap * (min(num, 100.0) / 100.0))))
    if unit == "k":
        return int(round(num * 1_000))
    if unit == "m":
        return int(round(num * 1_000_000))
    if num <= 100:
        return max(1, int(round(ctx_cap * (num / 100.0))))
    return int(round(num))


def format_threshold_label(raw_value: Any, resolved_tokens: Optional[int], ctx_cap: int) -> str:
    if resolved_tokens is None:
        return "off"
    pct = int(round((resolved_tokens / max(1, ctx_cap)) * 100.0))
    tok_k = f"{resolved_tokens / 1000.0:.0f}k"
    if isinstance(raw_value, str) and raw_value.strip().lower().endswith(("k", "m")):
        return f"{tok_k} ({pct}%)"
    return f"{pct}% (~{tok_k})"


# ---------------------------------------------------------------------------
# Lightweight stdlib-only protobuf wire parser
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
# 3-layer configuration (bundled defaults < user override file < env vars)
# ---------------------------------------------------------------------------

def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def user_config_path() -> Path:
    custom = os.environ.get("COMPACT_GUARD_CONFIG")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".gemini" / "config" / "compact-guard.json"


def _merge_dict_with_legacy(cfg: Dict[str, Any], loaded: Dict[str, Any]) -> None:
    for k, v in loaded.items():
        canonical = _LEGACY_KEY_MAP.get(k, k)
        if canonical in DEFAULT_CONFIG:
            cfg[canonical] = v


def load_config(
    plugin_root: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)

    # Layer 1: Plugin bundled defaults (config.json)
    roots: List[Path] = []
    if plugin_root is not None:
        roots.append(plugin_root)
    else:
        env_root = os.environ.get("PLUGIN_ROOT")
        if env_root:
            roots.append(Path(env_root))
        roots.append(Path(__file__).resolve().parent.parent)

    seen_files: List[Path] = []
    for root in roots:
        f = root / "config.json"
        if f.is_file() and f not in seen_files:
            seen_files.append(f)

    # Layer 2: Persistent user overrides (survive git pull / plugin updates)
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data:
        df = Path(env_data) / "config.json"
        if df.is_file():
            seen_files.append(df)

    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()
    if ufile.is_file():
        seen_files.append(ufile)

    for cfg_file in seen_files:
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _merge_dict_with_legacy(cfg, loaded)
        except Exception:
            pass

    # Layer 3: Environment variable overrides (accepts both v1.1 and legacy names)
    thresh_envs = {
        "COMPACT_GUARD_SWEET_SPOT": "sweetSpot",
        "COMPACT_GUARD_SWEET_SPOT_PCT": "sweetSpot",
        "COMPACT_GUARD_HARD_CEILING": "hardCeiling",
        "COMPACT_GUARD_HARD_CEILING_PCT": "hardCeiling",
        "COMPACT_GUARD_RESET_BELOW": "resetBelow",
        "COMPACT_GUARD_RESET_BELOW_PCT": "resetBelow",
        "COMPACT_GUARD_HARD_BRAKE_AT": "hardBrakeAt",
        "COMPACT_GUARD_HARD_BRAKE_PCT": "hardBrakeAt",
    }
    for env_key, cfg_key in thresh_envs.items():
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip() != "":
            cfg[cfg_key] = raw.strip()

    if os.environ.get("COMPACT_GUARD_MAX_COMPACTIONS"):
        try:
            cfg["maxCompactionsBeforeHandoff"] = max(0, int(float(os.environ["COMPACT_GUARD_MAX_COMPACTIONS"])))
        except ValueError:
            pass
    if os.environ.get("COMPACT_GUARD_SKIP_SUBAGENTS"):
        cfg["skipSubagents"] = _parse_bool(os.environ["COMPACT_GUARD_SKIP_SUBAGENTS"])
    if os.environ.get("COMPACT_GUARD_HARD_BRAKE"):
        cfg["hardBrake"] = _parse_bool(os.environ["COMPACT_GUARD_HARD_BRAKE"])
    if os.environ.get("COMPACT_GUARD_LANG"):
        cfg["language"] = os.environ["COMPACT_GUARD_LANG"].strip().lower()

    # Coerce non-threshold scalars cleanly without overriding user's custom thresholds
    try:
        cfg["maxCompactionsBeforeHandoff"] = max(0, int(cfg.get("maxCompactionsBeforeHandoff", 4)))
    except (TypeError, ValueError):
        cfg["maxCompactionsBeforeHandoff"] = 4
    cfg["skipSubagents"] = bool(cfg.get("skipSubagents", True))
    cfg["hardBrake"] = bool(cfg.get("hardBrake", False))
    cfg["language"] = str(cfg.get("language", "auto")).strip().lower() or "auto"
    return cfg


def resolve_app_data_dir(payload: Dict[str, Any]) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        p = Path(art_dir).resolve()
        if p.parent.name == "brain":
            return p.parent.parent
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
    conn = _open_readonly_sqlite(app_data_dir / "conversation_summaries.db")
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
    conn = _open_readonly_sqlite(app_data_dir / "conversations" / f"{conversation_id}.db")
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
# Dynamic bilingual message formatting (zero hardcoded threshold numbers)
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
    cfg: Dict[str, Any],
    resolved: Dict[str, Optional[int]],
) -> str:
    ctx_cap = int(metrics["ctxCap"])
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{ctx_cap // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))
    max_comp = int(cfg["maxCompactionsBeforeHandoff"])
    sweet_lbl = format_threshold_label(cfg["sweetSpot"], resolved["sweetSpot"], ctx_cap)
    hard_lbl = format_threshold_label(cfg["hardCeiling"], resolved["hardCeiling"], ctx_cap)

    if lang == "zh":
        stats = f"`{used_k} / {cap_k}`（**{pct_i}%**）· 缓存命中 `{hit}` · 已压缩 `{compactions}` 次"
        if tier == "handoff":
            return (
                f"**[Compact Guard] 建议开新会话交接（已累计压缩 {compactions} 次）**\n"
                f"- 当前上下文：{stats}\n"
                f"- 已达到你设定的 `{max_comp}` 次压缩阈值，继续原地压缩会导致摘要底座膨胀，建议本里程碑结束后生成 `handoff` 开启新对话。"
            )
        if tier == "hard_ceiling":
            extra = (
                f"（已压缩 `{compactions}` 次，建议直接 `handoff` 开新对话）"
                if max_comp > 0 and compactions >= max_comp
                else "（建议本轮后立即 `/compact <下一步指令>`）"
            )
            return (
                f"**[Compact Guard] 上下文已触及硬上限阈值（`{hard_lbl}`）** {extra}\n"
                f"- 当前上下文：{stats}\n"
                f"- 超过硬上限后长停顿/缓存未命中代价显著放大；若接下来需要等外部审核或切换账号，请先执行 `/compact`。"
            )
        return (
            f"**[Compact Guard] 已进入你设定的 `/compact` 甜品区（`{sweet_lbl}`）**\n"
            f"- 当前上下文：{stats}\n"
            f"- 建议在当前小节点完成后执行 `/compact <下一步指令>`；若即将离开超过 `5–10` 分钟（等待外部审核或换号），现在压缩最省额度。（零 Token 注入，不影响模型缓存）"
        )

    stats = f"`{used_k} / {cap_k}` (**{pct_i}%**) · cache hit `{hit}` · compactions `{compactions}`"
    if tier == "handoff":
        return (
            f"**[Compact Guard] Session aging — recommend fresh handoff ({compactions} compactions)**\n"
            f"- Current context: {stats}\n"
            f"- Reached your configured `{max_comp}`-compaction limit. Prefer a clean handoff + new conversation after this milestone."
        )
    if tier == "hard_ceiling":
        extra = (
            f"(`{compactions}` compactions so far — consider a fresh handoff)"
            if max_comp > 0 and compactions >= max_comp
            else "(run `/compact <next-step>` after this turn)"
        )
        return (
            f"**[Compact Guard] Context reached hard ceiling (`{hard_lbl}`)** {extra}\n"
            f"- Current context: {stats}\n"
            f"- Cache misses and idle TTL drops get expensive past your ceiling. Compact now if an external wait or account switch is coming."
        )
    return (
        f"**[Compact Guard] Context entered your `/compact` sweet spot (`{sweet_lbl}`)**\n"
        f"- Current context: {stats}\n"
        f"- Run `/compact <next-step>` at your next natural milestone — or before any `5–10+ min` pause to avoid cold-cache penalties. *(0 tokens injected into model context.)*"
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
# Core evaluation logic
# ---------------------------------------------------------------------------

def evaluate_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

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
    total_input = int(metrics["totalInput"])
    pct = (total_input / ctx_cap) * 100.0
    compactions = int(metrics["compactionCount"])

    resolved = {
        "sweetSpot": parse_threshold(cfg.get("sweetSpot"), ctx_cap),
        "hardCeiling": parse_threshold(cfg.get("hardCeiling"), ctx_cap),
        "resetBelow": parse_threshold(cfg.get("resetBelow"), ctx_cap),
        "hardBrakeAt": parse_threshold(cfg.get("hardBrakeAt"), ctx_cap),
    }

    state_path = _state_file_path(payload, app_dir)
    all_state = _load_state(state_path)
    conv_state = all_state.get(conversation_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_compactions = int(conv_state.get("compactionCount", -1))
    notified: List[str] = list(conv_state.get("notified", []))
    brake_used = bool(conv_state.get("hardBrakeUsed", False))

    reset_tok = resolved["resetBelow"]
    if (last_compactions >= 0 and compactions != last_compactions) or (
        reset_tok is not None and total_input < reset_tok
    ):
        notified = [t for t in notified if t == "handoff"]
        brake_used = False

    lang = detect_language(str(cfg.get("language", "auto")), last_input)
    max_comp = int(cfg.get("maxCompactionsBeforeHandoff", 4))

    # Optional opt-in hard brake (once per cycle)
    brake_tok = resolved["hardBrakeAt"]
    if cfg.get("hardBrake", False) and not brake_used and brake_tok is not None and total_input >= brake_tok:
        all_state[conversation_id] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": True,
            "lastPct": round(pct, 1),
            "updatedAt": int(time.time()),
        }
        _save_state(state_path, all_state)
        return {
            "injectSteps": [
                {"errorMessage": {"userMessage": build_hard_brake_message(metrics, pct, lang)}}
            ],
            "terminationBehavior": "terminate",
        }

    # Evaluate tiers in descending priority
    tier_to_emit: Optional[str] = None
    hard_tok = resolved["hardCeiling"]
    sweet_tok = resolved["sweetSpot"]

    if hard_tok is not None and total_input >= hard_tok and "hard_ceiling" not in notified:
        tier_to_emit = "hard_ceiling"
        if "sweet_spot" not in notified:
            notified.append("sweet_spot")
        notified.append("hard_ceiling")
    elif sweet_tok is not None and total_input >= sweet_tok and "sweet_spot" not in notified:
        tier_to_emit = "sweet_spot"
        notified.append("sweet_spot")
    elif max_comp > 0 and compactions >= max_comp and "handoff" not in notified:
        tier_to_emit = "handoff"
        notified.append("handoff")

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

    markdown = build_notice_markdown(tier_to_emit, metrics, pct, lang, cfg, resolved)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {"user_markdown": markdown},
                }
            }
        ]
    }


# ---------------------------------------------------------------------------
# User-friendly CLI configurator (--show / --set key=val / --reset)
# ---------------------------------------------------------------------------

def _coerce_cli_value(key: str, raw: str) -> Any:
    low = raw.strip().lower()
    if low in ("null", "none", "off"):
        return None
    if key in ("skipSubagents", "hardBrake"):
        return _parse_bool(raw)
    if key == "maxCompactionsBeforeHandoff":
        return max(0, int(float(raw)))
    if key == "language":
        return low
    # Threshold keys: keep strings like "48%" / "260K" or parse plain ints
    if raw.strip().isdigit():
        return int(raw.strip())
    return raw.strip()


def run_cli_config(argv: List[str], user_cfg_file: Optional[Path] = None) -> int:
    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()

    if "--reset" in argv:
        if ufile.is_file():
            ufile.unlink()
        print(json.dumps({"status": "reset", "userConfigPath": str(ufile), "effective": load_config(user_cfg_file=ufile)}, ensure_ascii=False, indent=2))
        return 0

    if "--set" in argv:
        existing: Dict[str, Any] = {}
        if ufile.is_file():
            try:
                existing = json.loads(ufile.read_text(encoding="utf-8"))
                if not isinstance(existing, dict):
                    existing = {}
            except Exception:
                existing = {}
        i = 0
        updated: Dict[str, Any] = {}
        while i < len(argv):
            if argv[i] == "--set" and i + 1 < len(argv):
                pair = argv[i + 1]
                if "=" not in pair:
                    print(f"Invalid --set argument (expected key=value): {pair}", file=sys.stderr)
                    return 2
                k, v = pair.split("=", 1)
                k = _LEGACY_KEY_MAP.get(k.strip(), k.strip())
                if k not in DEFAULT_CONFIG:
                    print(f"Unknown config key '{k}'. Valid keys: {', '.join(DEFAULT_CONFIG.keys())}", file=sys.stderr)
                    return 2
                coerced = _coerce_cli_value(k, v)
                existing[k] = coerced
                updated[k] = coerced
                i += 2
            else:
                i += 1
        ufile.parent.mkdir(parents=True, exist_ok=True)
        ufile.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": "updated", "userConfigPath": str(ufile), "updated": updated, "effective": load_config(user_cfg_file=ufile)}, ensure_ascii=False, indent=2))
        return 0

    if "--show" in argv:
        cfg = load_config(user_cfg_file=ufile)
        preview_512k = {
            k: format_threshold_label(cfg[k], parse_threshold(cfg[k], 512_000), 512_000)
            for k in ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt")
        }
        print(json.dumps({
            "userConfigPath": str(ufile),
            "userConfigExists": ufile.is_file(),
            "effective": cfg,
            "resolvedOn512k": preview_512k,
        }, ensure_ascii=False, indent=2))
        return 0

    return -1


def main() -> int:
    if len(sys.argv) > 1 and any(a in ("--show", "--set", "--reset") for a in sys.argv[1:]):
        return run_cli_config(sys.argv[1:])
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw and raw.strip() else {}
        result = evaluate_hook(payload)
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    except Exception:
        sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
