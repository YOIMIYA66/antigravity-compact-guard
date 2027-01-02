#!/usr/bin/env python3
"""Compact Guard v1.8.0: Zero-injection, ban-safe, fully customizable context advisor.

Official Antigravity PreInvocation lifecycle hook:
- Reads local conversation SQLite strictly read-only (?mode=ro, immutable=1 fallback).
- Zero network calls, zero undocumented RPCs, zero UI automation.
- Emits inline UI reminders via `systemMessage.metadata.user_markdown` with an
  empty `systemMessage` string so 0 tokens are injected into the model prompt
  and KV prompt cache stays 100% intact.
- Supports 4 customizable notice styles (`card` default GFM callout with Unicode
  progress bar, `compact` 1-line pill, `detailed` multi-line, `off` silent) plus
  optional non-blocking native desktop toast notifications (`desktopToast`).
- Zero-privacy Google account-switch cold-read guard: tail-reads the local
  read-only `language_server.log` for `[auth-login] ... done` events (with a
  short-lived restart/rotation cache) and blocks/advises high-context turns
  right after an account switch before expensive cold cache reads happen.
- Reads hook stdin as raw UTF-8 bytes and writes ASCII-escaped JSON UTF-8 bytes
  to stdout so Windows CJK locales (cp936), Desktop, Web, and Mobile Remote
  Control always parse reminders cleanly via Go protojson.
- Supports 4-layer config (bundled < workspace .agents/compact-guard.json <
  user ~/.gemini/config/compact-guard.json < env vars), per-model threshold
  overrides (`thresholdsByModel`), high-context cold-cache-miss diagnostics,
  race-free dual-plugin coordination with Auto Compact, and CLI `--show` /
  `--set` / `--reset` / `--doctor`.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def __getattr__(name: str) -> Any:
    if name == "sqlite3":
        import sqlite3
        return sqlite3
    if name == "subprocess":
        import subprocess
        return subprocess
    if name == "platform":
        import platform
        return platform
    if name == "shutil":
        import shutil
        return shutil
    if name == "datetime":
        from datetime import datetime
        return datetime
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


VERSION = "1.8.0"
VALID_NOTICE_STYLES = ("card", "compact", "detailed", "off")
VALID_ACCOUNT_SWITCH_MODES = ("guard", "advise", "off")
VALID_MODEL_SWITCH_MODES = ("guard", "advise", "off")
VALID_IDLE_COLD_READ_MODES = ("advise", "guard", "off")
VALID_AUTO_HANDOFF_MODES = ("off", "ask", "auto")
VALID_LANGUAGES = ("auto", "client", "zh", "en")

DEFAULT_CONFIG: Dict[str, Any] = {
    "sweetSpot": "48%",
    "hardCeiling": "62%",
    "resetBelow": "25%",
    "maxCompactionsBeforeHandoff": 4,
    "skipSubagents": True,
    "language": "auto",
    "noticeStyle": "card",
    "desktopToast": False,
    "hardBrake": False,
    "hardBrakeAt": "70%",
    "deduplicateWithAutoCompact": True,
    "coldMissEnabled": True,
    "coldMissMinTokens": "180K",
    "coldMissMaxHitPct": 20,
    "accountSwitchGuard": "guard",
    "accountSwitchThreshold": "40%",
    "modelSwitchGuard": "guard",
    "modelSwitchThreshold": "35%",
    "idleColdReadMinutes": 0,
    "idleColdReadMode": "advise",
    "idleColdReadThreshold": "35%",
    "thresholdsByModel": {},
}

# Backward-compatibility aliases for v1.0.0 configs
_LEGACY_KEY_MAP = {
    "sweetSpotPct": "sweetSpot",
    "hardCeilingPct": "hardCeiling",
    "resetBelowPct": "resetBelow",
    "hardBrakePct": "hardBrakeAt",
}

_MODEL_OVERRIDE_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
    "coldMissMaxHitPct",
    "maxCompactionsBeforeHandoff",
    "accountSwitchThreshold",
    "modelSwitchGuard",
    "modelSwitchThreshold",
    "idleColdReadThreshold",
    "idleColdReadMinutes",
    "idleColdReadMode",
)

_PREVIEW_THRESHOLD_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
    "accountSwitchThreshold",
    "modelSwitchThreshold",
    "idleColdReadThreshold",
)

_THRESHOLD_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
    "accountSwitchThreshold",
    "modelSwitchThreshold",
    "idleColdReadThreshold",
)

DEFAULT_CTX_CAP = 512_000
COMPACTION_STEP_TYPE = 23
TOKEN_SAVINGS_CACHE_FILENAME = ".agy_token_savings_cache.json"
TOKEN_SAVINGS_CACHE_SCHEMA_VERSION = 1
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_THRESH_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(%|k|m)?\s*$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Safe UTF-8 / ASCII-escaped stdio helpers (Windows cp936 / protojson safe)
# ---------------------------------------------------------------------------

def _read_stdin_utf8() -> str:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return sys.stdin.read()


def _write_hook_json(result: Dict[str, Any]) -> None:
    encoded = (json.dumps(result, ensure_ascii=True) + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(encoded)
        buf.flush()
    else:
        sys.stdout.write(encoded.decode("ascii"))
        sys.stdout.flush()


def _write_cli_output(text: str) -> None:
    encoded = (text + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(encoded)
        buf.flush()
    else:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def _write_cli_error(text: str) -> None:
    encoded = (text + "\n").encode("utf-8")
    buf = getattr(sys.stderr, "buffer", None)
    if buf is not None:
        buf.write(encoded)
        buf.flush()
    else:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()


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
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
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
    if not math.isfinite(num) or num <= 0:
        return None
    unit = (m.group(2) or "").lower()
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


def _coerce_hit_pct(value: Any, default: float = 20) -> Any:
    if isinstance(value, bool) or value is None:
        return default
    try:
        if isinstance(value, (int, float)):
            num = float(value)
        else:
            num = float(str(value).strip().rstrip("%").strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    num = max(0.0, min(100.0, num))
    return int(num) if num.is_integer() else round(num, 2)


def _coerce_notice_style(value: Any, default: str = "card") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip().lower()
    return text if text in VALID_NOTICE_STYLES else default


def _coerce_account_switch_mode(value: Any, default: str = "guard") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip().lower()
    return text if text in VALID_ACCOUNT_SWITCH_MODES else default


def _coerce_model_switch_mode(value: Any, default: str = "guard") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip().lower()
    return text if text in VALID_MODEL_SWITCH_MODES else default


_EFFORT_RE = re.compile(r"\b(xhigh|high|medium|low)\b", re.IGNORECASE)
_CLAUDE_VER_RE = re.compile(r"\b(\d+)[._-](\d+)\b")
_UNKNOWN_MODEL_SENTINELS = frozenset({"", "auto", "default", "unknown"})


def canonical_model_key(model_name: Optional[str]) -> str:
    """Normalize display names ('Gemini Neon (High)') and slugs ('gemini-4-neon-high')
    into one stable key so same-model turns never false-trigger."""
    raw = str(model_name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in _UNKNOWN_MODEL_SENTINELS:
        return ""
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", low) if tok]
    if not tokens:
        return ""
    joined = "-".join(tokens)
    if joined in _UNKNOWN_MODEL_SENTINELS:
        return ""
    m_eff = _EFFORT_RE.search(low)
    effort = m_eff.group(1).lower() if m_eff else ""
    tiered = "tiered" in tokens
    if "orchestrator" in tokens:
        for variant in ("neon", "carbon", "hydrogen", "helium", "opus", "sonnet"):
            if variant in tokens:
                return f"orchestrator-{variant}"
        return "orchestrator"
    if "opus" in tokens or "sonnet" in tokens or "haiku" in tokens:
        family = "opus" if "opus" in tokens else ("sonnet" if "sonnet" in tokens else "haiku")
        ver_m = _CLAUDE_VER_RE.search(low)
        ver = f"-{ver_m.group(1)}-{ver_m.group(2)}" if ver_m else ""
        eff_part = f"-{effort}" if effort else ""
        return f"claude-{family}{ver}{eff_part}"
    for g_model in ("neon", "carbon", "hydrogen", "helium"):
        if g_model in tokens:
            tier_part = "-tiered" if tiered else ""
            eff_part = f"-{effort}" if effort else ""
            return f"gemini-{g_model}{tier_part}{eff_part}"
    if "flash" in tokens:
        return "gemini-flash-lite" if "lite" in tokens else "gemini-flash"
    return joined


def format_model_display(model_name: Optional[str]) -> str:
    raw = str(model_name or "").strip()
    if not raw:
        return "unknown"
    if " " in raw or any(ch.isupper() for ch in raw):
        return raw
    low = raw.lower()
    m_eff = _EFFORT_RE.search(low)
    effort_label = ""
    if m_eff:
        eff_raw = m_eff.group(1).lower()
        effort_label = "XHigh" if eff_raw == "xhigh" else eff_raw.capitalize()
    if "orchestrator" in low:
        for variant in ("neon", "carbon"):
            if variant in low:
                return f"Orchestrator ({variant.capitalize()})"
        return "Orchestrator"
    for family in ("opus", "sonnet", "haiku"):
        if family in low:
            ver_m = _CLAUDE_VER_RE.search(low)
            ver = f" {ver_m.group(1)}.{ver_m.group(2)}" if ver_m else ""
            eff = f" ({effort_label})" if effort_label else ""
            return f"Claude {family.capitalize()}{ver}{eff}"
    for g_model in ("neon", "carbon", "hydrogen", "helium"):
        if g_model in low:
            eff = f" ({effort_label})" if effort_label else ""
            return f"Gemini {g_model.capitalize()}{eff}"
    return raw


def _coerce_idle_cold_read_mode(value: Any, default: str = "advise") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip().lower()
    return text if text in VALID_IDLE_COLD_READ_MODES else default


def _coerce_idle_cold_read_minutes(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            return default
        num = int(round(float(value)))
    else:
        text = str(value).strip().lower()
        if not text:
            return default
        if text in ("off", "false", "none", "null"):
            return 0
        try:
            parsed = float(text)
        except ValueError:
            return default
        if not math.isfinite(parsed):
            return default
        num = int(round(parsed))
    return max(0, min(1440, num))


def _coerce_integer_value(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        if not math.isfinite(parsed) or not parsed.is_integer():
            return None
        return int(parsed)
    return None


def _finite_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def render_progress_bar(pct: float, width: int = 10) -> str:
    """Render a clamped Unicode progress bar using ▰ and ▱."""
    if width <= 0:
        return ""
    try:
        val = float(pct)
    except (TypeError, ValueError):
        val = 0.0
    if val != val:  # NaN
        val = 0.0
    clamped = max(0.0, min(100.0, val))
    filled = int(round((clamped / 100.0) * width))
    filled = max(0, min(width, filled))
    return ("▰" * filled) + ("▱" * (width - filled))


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

    model_name = ""
    for raw_model in _get_fields(f1, 21):
        if isinstance(raw_model, (bytes, bytearray)):
            candidate = raw_model.decode("utf-8", "replace").strip()
            if candidate:
                model_name = candidate
                break
    if not model_name:
        for raw_model in _get_fields(top, 21):
            if isinstance(raw_model, (bytes, bytearray)):
                candidate = raw_model.decode("utf-8", "replace").strip()
                if candidate:
                    model_name = candidate
                    break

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
# Protobuf timestamp extraction (account-switch last-LLM-call detection)
# ---------------------------------------------------------------------------

_STEP_TIMESTAMP_FIELDS = (7, 8, 6, 32, 1)
_MIN_PROTO_EPOCH = 946_684_800.0      # 2000-01-01T00:00:00Z
_MAX_PROTO_EPOCH = 4_102_444_800.0    # 2100-01-01T00:00:00Z


def _timestamp_from_varint(value: Any) -> Optional[float]:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    if _MIN_PROTO_EPOCH <= value <= _MAX_PROTO_EPOCH:
        return float(value)
    if 1_000_000_000_000 <= value <= 10_000_000_000_000:
        return value / 1000.0
    if 1_000_000_000_000_000 <= value <= 10_000_000_000_000_000:
        return value / 1_000_000.0
    return None


def _timestamp_from_message(fields: Optional[List[Tuple[int, int, Any]]]) -> Optional[float]:
    """Parse a google.protobuf.Timestamp-like message ({1: seconds, 2: nanos})."""
    if not fields:
        return None
    seconds: Optional[int] = None
    nanos = 0
    for field_num, wire_type, val in fields:
        if wire_type != 0 or not isinstance(val, int) or isinstance(val, bool):
            continue
        if field_num == 1:
            seconds = val
        elif field_num == 2:
            if val < 0 or val >= 1_000_000_000:
                return None
            nanos = val
    if seconds is None:
        return None
    if _MIN_PROTO_EPOCH <= seconds <= _MAX_PROTO_EPOCH:
        return round(float(seconds) + (nanos / 1_000_000_000.0), 6)
    return _timestamp_from_varint(seconds)


def _timestamp_value(wire_type: int, value: Any, depth: int = 0) -> Optional[float]:
    if wire_type == 0:
        return _timestamp_from_varint(value)
    if wire_type == 2 and isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        sub = decode_protobuf(raw)
        if sub:
            ts = _timestamp_from_message(sub)
            if ts is not None:
                return ts
    return None


def _parse_proto_timestamp(buf: Any, _depth: int = 0) -> Optional[float]:
    """Extract a unix timestamp from a protobuf Timestamp or step container blob.

    Only explicit timestamp fields (7, 8, 6, 32), a bare Timestamp message, and
    the step metadata wrapper (field 1) are traversed so arbitrary nested
    varint IDs can never be mistaken for timestamps.
    """
    if _depth > 5:
        return None
    if isinstance(buf, memoryview):
        buf = buf.tobytes()
    if isinstance(buf, (bytes, bytearray)):
        fields = decode_protobuf(bytes(buf))
    elif isinstance(buf, (list, tuple)):
        fields = list(buf)
    else:
        return None
    if not fields:
        return None

    has_specific_fields = any(f in (7, 8, 6, 32) for f, _wt, _val in fields)
    if not has_specific_fields:
        ts = _timestamp_from_message(fields)
        if ts is not None:
            return ts

    for candidate in _STEP_TIMESTAMP_FIELDS:
        if candidate == 1:
            continue
        for field_num, wire_type, val in fields:
            if field_num != candidate:
                continue
            ts = _timestamp_value(wire_type, val, _depth)
            if ts is not None:
                return ts

    if _depth < 4:
        for field_num, wire_type, val in fields:
            if (
                field_num == 1
                and wire_type == 2
                and isinstance(val, (bytes, bytearray, memoryview))
            ):
                ts = _parse_proto_timestamp(val, _depth=_depth + 1)
                if ts is not None:
                    return ts
    return None


def _fields_usage_total(fields: Optional[List[Tuple[int, int, Any]]]) -> int:
    if not fields:
        return 0
    usage_map: Dict[int, int] = {}
    for field_num, wire_type, val in fields:
        if wire_type == 0 and isinstance(val, int) and not isinstance(val, bool):
            usage_map[field_num] = val
    return int(usage_map.get(2, 0) or 0) + int(usage_map.get(5, 0) or 0)


def _step_fields_have_usage(fields: Optional[List[Tuple[int, int, Any]]]) -> bool:
    """Check explicit LLM usage locations only (never arbitrary nested messages)."""
    if not fields:
        return False
    for field_num, wire_type, val in fields:
        if wire_type != 2 or not isinstance(val, (bytes, bytearray, memoryview)):
            continue
        if field_num in (9, 4):
            sub = decode_protobuf(bytes(val))
            if sub and _fields_usage_total(sub) > 0:
                return True
        elif field_num == 1:
            sub = decode_protobuf(bytes(val))
            if not sub:
                continue
            for sub_field, sub_wt, sub_val in sub:
                if (
                    sub_field == 4
                    and sub_wt == 2
                    and isinstance(sub_val, (bytes, bytearray, memoryview))
                ):
                    usage = decode_protobuf(bytes(sub_val))
                    if usage and _fields_usage_total(usage) > 0:
                        return True
    return False


def _step_blob_has_positive_usage(blob: bytes) -> bool:
    try:
        fields = decode_protobuf(blob)
    except Exception:
        return False
    if not fields:
        return False
    return _step_fields_have_usage(fields)


# ---------------------------------------------------------------------------
# 4-layer configuration (bundled < workspace < user override < env vars)
# ---------------------------------------------------------------------------

def _parse_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def user_config_path() -> Path:
    custom = os.environ.get("COMPACT_GUARD_CONFIG")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".gemini" / "config" / "compact-guard.json"


def resolve_workspace_dir(payload: Dict[str, Any]) -> Optional[Path]:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd).expanduser()
    ws_paths = payload.get("workspacePaths")
    if isinstance(ws_paths, list):
        for item in ws_paths:
            if isinstance(item, str) and item.strip():
                return Path(item).expanduser()
    return None


def _merge_dict_with_legacy(cfg: Dict[str, Any], loaded: Dict[str, Any]) -> None:
    for k, v in loaded.items():
        canonical = _LEGACY_KEY_MAP.get(k, k)
        if canonical not in DEFAULT_CONFIG:
            continue
        if canonical == "thresholdsByModel":
            if isinstance(v, dict):
                merged = dict(cfg.get("thresholdsByModel") or {})
                for mk, mv in v.items():
                    if not isinstance(mk, str) or not mk.strip():
                        continue
                    mk_norm = mk.strip()
                    mk_low = mk_norm.lower()
                    existing_keys = [
                        ek
                        for ek in list(merged.keys())
                        if isinstance(ek, str) and ek.strip().lower() == mk_low
                    ]
                    prev: Dict[str, Any] = {}
                    for ek in existing_keys:
                        existing_val = merged.pop(ek, None)
                        if isinstance(existing_val, dict):
                            prev.update(existing_val)
                    if mv is None:
                        continue
                    if isinstance(mv, dict):
                        merged[mk_norm] = {**prev, **mv}
                cfg["thresholdsByModel"] = merged
        else:
            cfg[canonical] = v


def _load_json_layer(path: Optional[Path], cfg: Dict[str, Any]) -> Dict[str, Any]:
    if path is None:
        return {"path": None, "exists": False, "loaded": False}
    exists = path.is_file()
    loaded_ok = False
    if exists:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                _merge_dict_with_legacy(cfg, loaded)
                loaded_ok = True
        except Exception:
            loaded_ok = False
    return {"path": str(path), "exists": exists, "loaded": loaded_ok}


def _resolve_bundled_config_path(plugin_root: Optional[Path] = None) -> Path:
    if plugin_root is not None:
        return Path(plugin_root) / "config.json"
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root:
        candidate = Path(env_root) / "config.json"
        if candidate.is_file():
            return candidate
    return Path(__file__).resolve().parent.parent / "config.json"


def collect_lower_layer_model_keys(
    cwd: Optional[Any] = None, *, plugin_root: Optional[Path] = None
) -> List[str]:
    """Return thresholdsByModel keys from bundled + workspace layers only."""
    keys: List[str] = []
    seen: set[str] = set()

    def _collect(path: Optional[Path]) -> None:
        if path is None:
            return
        data = _load_json_dict(path)
        by_model = data.get("thresholdsByModel")
        if not isinstance(by_model, dict):
            return
        for raw_key in by_model.keys():
            if not isinstance(raw_key, str):
                continue
            name = raw_key.strip()
            if not name:
                continue
            low = name.lower()
            if low in seen:
                continue
            seen.add(low)
            keys.append(name)

    _collect(_resolve_bundled_config_path(plugin_root))
    if cwd is not None:
        _collect(Path(cwd).expanduser() / ".agents" / "compact-guard.json")
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data and env_data.strip():
        _collect(Path(env_data.strip()) / "config.json")
    return keys


def _load_config_with_sources(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["thresholdsByModel"] = {}

    # Layer 1: Plugin bundled config.json
    bundled_file = _resolve_bundled_config_path(plugin_root=plugin_root)
    bundled_info = _load_json_layer(bundled_file, cfg)

    # Layer 2: Workspace <workspace_dir>/.agents/compact-guard.json
    ws_file = (Path(workspace_dir) / ".agents" / "compact-guard.json") if workspace_dir is not None else None
    workspace_info = _load_json_layer(ws_file, cfg)

    # Layer 3: Persistent user overrides (PLUGIN_DATA/config.json, then ~/.gemini/config/compact-guard.json)
    env_data = os.environ.get("PLUGIN_DATA")
    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()
    pd_file: Optional[Path] = None
    if env_data:
        cand = Path(env_data) / "config.json"
        try:
            if cand.resolve() != ufile.resolve():
                pd_file = cand
        except Exception:
            if cand != ufile:
                pd_file = cand
    plugin_data_info = _load_json_layer(pd_file, cfg)
    user_info = _load_json_layer(ufile, cfg)

    # Layer 4: Environment variable overrides (legacy checked before canonical)
    applied_envs: List[str] = []
    thresh_envs = [
        ("COMPACT_GUARD_SWEET_SPOT_PCT", "sweetSpot"),
        ("COMPACT_GUARD_SWEET_SPOT", "sweetSpot"),
        ("COMPACT_GUARD_HARD_CEILING_PCT", "hardCeiling"),
        ("COMPACT_GUARD_HARD_CEILING", "hardCeiling"),
        ("COMPACT_GUARD_RESET_BELOW_PCT", "resetBelow"),
        ("COMPACT_GUARD_RESET_BELOW", "resetBelow"),
        ("COMPACT_GUARD_HARD_BRAKE_PCT", "hardBrakeAt"),
        ("COMPACT_GUARD_HARD_BRAKE_AT", "hardBrakeAt"),
        ("COMPACT_GUARD_COLD_MISS_MIN_TOKENS", "coldMissMinTokens"),
        ("COMPACT_GUARD_ACCOUNT_SWITCH_THRESHOLD", "accountSwitchThreshold"),
        ("COMPACT_GUARD_MODEL_SWITCH_THRESHOLD", "modelSwitchThreshold"),
        ("COMPACT_GUARD_IDLE_COLD_READ_THRESHOLD", "idleColdReadThreshold"),
    ]
    for env_key, cfg_key in thresh_envs:
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip() != "":
            cfg[cfg_key] = raw.strip()
            applied_envs.append(env_key)

    def _nonempty_env(name: str) -> Optional[str]:
        raw = os.environ.get(name)
        if raw is None or raw.strip() == "":
            return None
        return raw

    raw_max_comp = _nonempty_env("COMPACT_GUARD_MAX_COMPACTIONS")
    if raw_max_comp is not None:
        parsed_max_comp = _coerce_integer_value(raw_max_comp)
        if parsed_max_comp is not None:
            cfg["maxCompactionsBeforeHandoff"] = max(0, parsed_max_comp)
            applied_envs.append("COMPACT_GUARD_MAX_COMPACTIONS")
    raw_skip = _nonempty_env("COMPACT_GUARD_SKIP_SUBAGENTS")
    if raw_skip is not None:
        cfg["skipSubagents"] = _parse_bool(raw_skip)
        applied_envs.append("COMPACT_GUARD_SKIP_SUBAGENTS")
    raw_brake = _nonempty_env("COMPACT_GUARD_HARD_BRAKE")
    if raw_brake is not None:
        cfg["hardBrake"] = _parse_bool(raw_brake)
        applied_envs.append("COMPACT_GUARD_HARD_BRAKE")
    raw_dedup = _nonempty_env("COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT")
    if raw_dedup is not None:
        cfg["deduplicateWithAutoCompact"] = _parse_bool(raw_dedup)
        applied_envs.append("COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT")
    raw_cold = _nonempty_env("COMPACT_GUARD_COLD_MISS_ENABLED")
    if raw_cold is not None:
        cfg["coldMissEnabled"] = _parse_bool(raw_cold)
        applied_envs.append("COMPACT_GUARD_COLD_MISS_ENABLED")
    raw_hit = _nonempty_env("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT")
    if raw_hit is not None:
        try:
            parsed_hit = float(raw_hit.strip().rstrip("%").strip())
        except ValueError:
            parsed_hit = float("nan")
        if math.isfinite(parsed_hit):
            cfg["coldMissMaxHitPct"] = _coerce_hit_pct(raw_hit, 20)
            applied_envs.append("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT")
    raw_lang = _nonempty_env("COMPACT_GUARD_LANG")
    if raw_lang is not None:
        cfg["language"] = raw_lang.strip().lower()
        applied_envs.append("COMPACT_GUARD_LANG")
    raw_style = _nonempty_env("COMPACT_GUARD_NOTICE_STYLE")
    if raw_style is not None:
        cfg["noticeStyle"] = raw_style.strip().lower()
        applied_envs.append("COMPACT_GUARD_NOTICE_STYLE")
    raw_toast = _nonempty_env("COMPACT_GUARD_DESKTOP_TOAST")
    if raw_toast is not None:
        cfg["desktopToast"] = _parse_bool(raw_toast)
        applied_envs.append("COMPACT_GUARD_DESKTOP_TOAST")
    raw_sw_guard = _nonempty_env("COMPACT_GUARD_ACCOUNT_SWITCH_GUARD")
    if raw_sw_guard is not None:
        cfg["accountSwitchGuard"] = raw_sw_guard.strip().lower()
        applied_envs.append("COMPACT_GUARD_ACCOUNT_SWITCH_GUARD")
    raw_ms_guard = _nonempty_env("COMPACT_GUARD_MODEL_SWITCH_GUARD")
    if raw_ms_guard is not None:
        cfg["modelSwitchGuard"] = raw_ms_guard.strip().lower()
        applied_envs.append("COMPACT_GUARD_MODEL_SWITCH_GUARD")
    raw_idle_min = _nonempty_env("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
    if raw_idle_min is not None:
        raw_idle_text = raw_idle_min.strip().lower()
        if raw_idle_text in ("off", "false", "none", "null"):
            cfg["idleColdReadMinutes"] = 0
            applied_envs.append("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
        else:
            try:
                parsed_idle = float(raw_idle_text)
            except ValueError:
                parsed_idle = float("nan")
            if math.isfinite(parsed_idle):
                cfg["idleColdReadMinutes"] = _coerce_idle_cold_read_minutes(parsed_idle, 0)
                applied_envs.append("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
    raw_idle_mode = _nonempty_env("COMPACT_GUARD_IDLE_COLD_READ_MODE")
    if raw_idle_mode is not None:
        cfg["idleColdReadMode"] = raw_idle_mode.strip().lower()
        applied_envs.append("COMPACT_GUARD_IDLE_COLD_READ_MODE")
    raw_models = _nonempty_env("COMPACT_GUARD_THRESHOLDS_BY_MODEL")
    if raw_models is not None:
        try:
            parsed_models = json.loads(raw_models)
            if isinstance(parsed_models, dict):
                _merge_dict_with_legacy(cfg, {"thresholdsByModel": parsed_models})
                applied_envs.append("COMPACT_GUARD_THRESHOLDS_BY_MODEL")
        except Exception:
            pass

    # Coerce non-threshold scalars cleanly without overriding user's custom thresholds
    parsed_max_comp = _coerce_integer_value(cfg.get("maxCompactionsBeforeHandoff", 4))
    cfg["maxCompactionsBeforeHandoff"] = max(0, parsed_max_comp) if parsed_max_comp is not None else 4
    cfg["skipSubagents"] = bool(cfg.get("skipSubagents", True))
    cfg["hardBrake"] = bool(cfg.get("hardBrake", False))
    cfg["deduplicateWithAutoCompact"] = bool(cfg.get("deduplicateWithAutoCompact", True))
    cfg["coldMissEnabled"] = bool(cfg.get("coldMissEnabled", True))
    cfg["coldMissMaxHitPct"] = _coerce_hit_pct(cfg.get("coldMissMaxHitPct", 20), 20)
    raw_lang_cfg = cfg.get("language", "auto")
    lang_norm = raw_lang_cfg.strip().lower() if isinstance(raw_lang_cfg, str) else ""
    if lang_norm in ("zh-cn", "cn") or lang_norm.startswith("zh-"):
        lang_norm = "zh"
    elif lang_norm in ("en-us",) or lang_norm.startswith("en-"):
        lang_norm = "en"
    cfg["language"] = lang_norm if lang_norm in VALID_LANGUAGES else "auto"
    cfg["noticeStyle"] = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    cfg["desktopToast"] = bool(cfg.get("desktopToast", False))
    cfg["accountSwitchGuard"] = _coerce_account_switch_mode(
        cfg.get("accountSwitchGuard", "guard"), "guard"
    )
    cfg["modelSwitchGuard"] = _coerce_model_switch_mode(
        cfg.get("modelSwitchGuard", "guard"), "guard"
    )
    cfg["idleColdReadMinutes"] = _coerce_idle_cold_read_minutes(
        cfg.get("idleColdReadMinutes", 0), 0
    )
    cfg["idleColdReadMode"] = _coerce_idle_cold_read_mode(
        cfg.get("idleColdReadMode", "advise"), "advise"
    )
    if not isinstance(cfg.get("thresholdsByModel"), dict):
        cfg["thresholdsByModel"] = {}

    sources = {
        "bundled": bundled_info,
        "workspace": workspace_info,
        "pluginData": plugin_data_info,
        "user": user_info,
        "env": applied_envs,
    }
    return cfg, sources


def load_config(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg, _sources = _load_config_with_sources(
        plugin_root=plugin_root,
        workspace_dir=workspace_dir,
        user_cfg_file=user_cfg_file,
    )
    return cfg


def resolve_effective_config_for_model(
    cfg: Dict[str, Any],
    model_name: Optional[str],
) -> Dict[str, Any]:
    """Overlay per-model thresholds using longest case-insensitive substring match."""
    effective = dict(cfg)
    if not model_name or not isinstance(model_name, str):
        return effective
    by_model = cfg.get("thresholdsByModel")
    if not isinstance(by_model, dict) or not by_model:
        return effective

    target = model_name.strip().lower()
    if not target:
        return effective

    best_len = -1
    best_overrides: Optional[Dict[str, Any]] = None
    for pattern, overrides in by_model.items():
        if not isinstance(pattern, str) or not isinstance(overrides, dict):
            continue
        pat = pattern.strip().lower()
        if not pat:
            continue
        if pat in target and len(pat) > best_len:
            best_len = len(pat)
            best_overrides = overrides

    if not best_overrides:
        return effective

    for raw_key, val in best_overrides.items():
        canonical = _LEGACY_KEY_MAP.get(raw_key, raw_key)
        if canonical not in _MODEL_OVERRIDE_KEYS:
            continue
        if canonical == "maxCompactionsBeforeHandoff":
            parsed_comp = _coerce_integer_value(val)
            if parsed_comp is not None:
                effective[canonical] = max(0, parsed_comp)
        elif canonical == "modelSwitchGuard":
            current_ms = _coerce_model_switch_mode(
                effective.get("modelSwitchGuard", "guard"), "guard"
            )
            effective[canonical] = _coerce_model_switch_mode(val, current_ms)
        elif canonical == "idleColdReadMinutes":
            effective[canonical] = _coerce_idle_cold_read_minutes(
                val, int(effective.get("idleColdReadMinutes", 0) or 0)
            )
        elif canonical == "idleColdReadMode":
            current_mode = _coerce_idle_cold_read_mode(
                effective.get("idleColdReadMode", "advise"), "advise"
            )
            effective[canonical] = _coerce_idle_cold_read_mode(val, current_mode)
        elif canonical == "coldMissMaxHitPct":
            effective[canonical] = _coerce_hit_pct(val, float(effective.get("coldMissMaxHitPct", 20)))
        else:
            effective[canonical] = val
    return effective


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
    import sqlite3
    from urllib.parse import quote

    encoded = quote(db_path.resolve().as_posix(), safe="/:")
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(f"file:{encoded}{suffix}", uri=True, timeout=0.5)
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return conn
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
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


def _read_conversation_titles(app_data_dir: Path, conversation_ids: List[str]) -> Dict[str, str]:
    ids = [str(cid) for cid in conversation_ids if cid]
    if not ids:
        return {}
    conn = _open_readonly_sqlite(app_data_dir / "conversation_summaries.db")
    if conn is None:
        return {}
    titles: Dict[str, str] = {}
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
            tuple(ids),
        ).fetchall()
        for row in rows:
            if row and row[0]:
                title = str(row[1] or "").strip()
                if title:
                    titles[str(row[0])] = title
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return titles


def _extract_last_llm_call_ts(conn: sqlite3.Connection) -> Optional[float]:
    """Find the newest steps metadata blob with real LLM usage and a timestamp."""
    queries = (
        "SELECT metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx DESC LIMIT 200",
        "SELECT * FROM steps ORDER BY idx DESC LIMIT 200",
        "SELECT * FROM steps ORDER BY rowid DESC LIMIT 200",
    )
    cursor = None
    for query in queries:
        try:
            cursor = conn.execute(query)
            break
        except Exception:
            cursor = None
            continue
    if cursor is None:
        return None
    while True:
        try:
            row = cursor.fetchone()
        except Exception:
            return None
        if row is None:
            return None
        blobs: List[bytes] = []
        for val in row:
            if isinstance(val, memoryview):
                val = val.tobytes()
            if isinstance(val, (bytes, bytearray)) and val:
                blobs.append(bytes(val))
        if not blobs:
            continue
        row_ts: Optional[float] = None
        row_has_usage = False
        for blob in blobs:
            if not _step_blob_has_positive_usage(blob):
                continue
            ts = _parse_proto_timestamp(blob)
            if ts is not None and (row_ts is None or ts > row_ts):
                row_ts = ts
            row_has_usage = True
        if row_has_usage and row_ts is not None:
            return row_ts


def read_conversation_metrics(
    app_data_dir: Path,
    conversation_id: str,
    *,
    include_last_call_ts: bool = True,
    row_limit: int = 5,
) -> Optional[Dict[str, Any]]:
    conn = _open_readonly_sqlite(app_data_dir / "conversations" / f"{conversation_id}.db")
    if conn is None:
        return None
    try:
        effective_row_limit = max(1, int(row_limit))
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx DESC LIMIT ?",
            (effective_row_limit,),
        ).fetchall()
        parsed_rows: List[Tuple[int, Dict[str, Any]]] = []
        for row_idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            parsed = parse_gen_metadata(data)
            if parsed is not None:
                parsed_rows.append((int(row_idx), parsed))
                if len(parsed_rows) >= 2:
                    break
        if not parsed_rows:
            return None

        last_gen_idx, latest = parsed_rows[0]
        previous = parsed_rows[1][1] if len(parsed_rows) > 1 else None
        latest["lastGenIdx"] = last_gen_idx
        latest["prevTotalInput"] = int(previous["totalInput"]) if previous is not None else 0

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
        latest["lastLlmCallTs"] = (
            _extract_last_llm_call_ts(conn) if include_last_call_ts else None
        )
        return latest
    except Exception:
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Anti-nagging state management & sibling Auto Compact deduplication
# ---------------------------------------------------------------------------

_FALLBACK_STATE_GLOB = ".compact_guard_state_*.json"
_FALLBACK_STATE_MAX_FILES = 200
_FALLBACK_STATE_MAX_AGE_S = 30 * 86_400
_ACCOUNT_SWITCH_CLAIM_MAX_AGE_S = 86_400
_ACCOUNT_SWITCH_CACHE_TTL_S = 259_200  # 72h
_SHARED_STATE_MAX_ENTRIES = 500
_VISIBLE_COLD_READ_ACTIONS = frozenset(
    {
        "guard_blocked",
        "advised",
        "idle_blocked",
        "idle_advised",
        "manual_compact",
        "suppressed_by_switch",
        "suppressed_by_model_switch",
        "model_switch_blocked",
        "model_switch_advised",
    }
)


class _FileLock:
    """Lightweight cross-process/thread file lock using O_CREAT | O_EXCL.

    Fail-open on timeout or filesystem errors so hooks never hang or crash.
    """

    def __init__(
        self,
        target_path: Path,
        *,
        timeout: float = 1.0,
        stale_after: float = 10.0,
        poll_interval: float = 0.02,
    ) -> None:
        self.target_path = Path(target_path)
        self.lock_path = self.target_path.with_name(f"{self.target_path.name}.lock")
        self.timeout = float(timeout)
        self.stale_after = float(stale_after)
        self.poll_interval = float(poll_interval)
        self._fd: Optional[int] = None
        self._acquired = False
        self._token = os.urandom(16).hex()

    def acquire(self) -> bool:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fd = os.open(
                    str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                try:
                    payload = json.dumps(
                        {
                            "pid": os.getpid(),
                            "startedAt": time.time(),
                            "token": self._token,
                        }
                    ).encode("utf-8")
                    try:
                        os.write(fd, payload)
                    except OSError:
                        pass
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                self._fd = None
                self._acquired = True
                return True
            except FileExistsError:
                try:
                    if time.time() - self.lock_path.stat().st_mtime > self.stale_after:
                        try:
                            self.lock_path.unlink()
                        except OSError:
                            pass
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    return False
                time.sleep(self.poll_interval)
            except OSError:
                return False

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if not self._acquired:
            return
        self._acquired = False
        try:
            raw = _read_text_with_retries(self.lock_path)
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict) or data.get("token") != self._token:
            return
        try:
            self.lock_path.unlink()
        except OSError:
            pass

    def __enter__(self) -> "_FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False


def _locked_file(target_path: Path) -> _FileLock:
    return _FileLock(target_path)


def _read_text_with_retries(
    path: Path, *, attempts: int = 4, base_delay: float = 0.02
) -> str:
    for attempt in range(max(1, attempts)):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(base_delay * (attempt + 1))
    raise PermissionError(str(path))


def _unlink_with_retry(
    path: Path, *, attempts: int = 6, delay: float = 0.02
) -> None:
    """Unlink a file with a short retry loop for transient Windows sharing errors."""
    last_err: Optional[BaseException] = None
    for attempt in range(max(1, attempts)):
        try:
            Path(path).unlink(missing_ok=True)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < max(1, attempts):
                time.sleep(delay * (attempt + 1))
    if last_err is not None:
        raise last_err


def _unlink_claim(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        Path(path).unlink()
    except OSError:
        pass


def _safe_conversation_id(conversation_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(conversation_id or "")[:16]) or "conv"


def _account_switch_claim_prefix(conversation_id: str) -> str:
    return _safe_conversation_id(conversation_id)


def _shared_claim_dir(
    state_path: Path, app_data_dir: Path, conversation_id: str
) -> Path:
    if state_path.name == ".compact_guard_state.json" and state_path.parent.name == "scratch":
        return state_path.parent
    return Path(app_data_dir) / ".agy_claims"


def _account_switch_claim_name(conversation_id: str, switch_ts: float) -> str:
    return (
        f".agy_account_switch_{_account_switch_claim_prefix(conversation_id)}"
        f"_{int(switch_ts)}.claim"
    )


def _idle_cold_claim_name(conversation_id: str, last_call_ts: float) -> str:
    return (
        f".agy_idle_cold_{_account_switch_claim_prefix(conversation_id)}"
        f"_{int(last_call_ts)}.claim"
    )


def _model_switch_claim_name(conversation_id: str, ms_key: str) -> str:
    digest = hashlib.sha256(str(ms_key).encode("utf-8", errors="replace")).hexdigest()[:16]
    return (
        f".agy_model_switch_{_account_switch_claim_prefix(conversation_id)}"
        f"_{digest}.claim"
    )


def _account_switch_claim_path(state_path: Path, conversation_id: str, switch_ts: float) -> Path:
    return state_path.parent / _account_switch_claim_name(conversation_id, switch_ts)


def _idle_cold_claim_path(state_path: Path, conversation_id: str, last_call_ts: float) -> Path:
    return state_path.parent / _idle_cold_claim_name(conversation_id, last_call_ts)


def _handoff_claim_name(conversation_id: str, compactions: int) -> str:
    return (
        f".agy_handoff_{_account_switch_claim_prefix(conversation_id)}"
        f"_{int(compactions)}.claim"
    )


def _prune_fallback_state_files(
    directory: Path,
    *,
    now: Optional[float] = None,
    max_files: int = _FALLBACK_STATE_MAX_FILES,
    max_age_s: int = _FALLBACK_STATE_MAX_AGE_S,
) -> int:
    try:
        if not directory.is_dir():
            return 0
        files = list(directory.glob(_FALLBACK_STATE_GLOB))
        if len(files) <= max_files:
            return 0
        cutoff = (float(now) if now is not None else time.time()) - max_age_s
        removed = 0
        remaining: List[Tuple[float, Path]] = []
        for path in files:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                try:
                    path.unlink()
                    removed += 1
                    continue
                except OSError:
                    pass
            remaining.append((mtime, path))
        excess = len(remaining) - max(0, int(max_files))
        if excess > 0:
            remaining.sort(key=lambda item: item[0])
            for _mtime, path in remaining[:excess]:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed
    except Exception:
        return 0


def _prune_stale_claims(
    directory: Optional[Path],
    *,
    now: Optional[float] = None,
    max_age_s: int = _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S,
) -> int:
    try:
        if directory is None:
            return 0
        claim_dir = Path(directory)
        if not claim_dir.is_dir():
            return 0
        now_s = float(now) if now is not None else time.time()
        cutoff = now_s - float(max_age_s)
        removed = 0
        for claim in claim_dir.glob(".agy_*.claim"):
            try:
                if not claim.is_file():
                    continue
                if claim.stat().st_mtime < cutoff:
                    claim.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
    except Exception:
        return 0


_CLAIM_SWEEP_INTERVAL_S = 120.0
_claim_sweep_last: Dict[str, float] = {}


def _maybe_prune_stale_claims(directory: Optional[Path], *, now: Optional[float] = None) -> int:
    try:
        if directory is None:
            return 0
        claim_dir = Path(directory)
        if not claim_dir.is_dir():
            return 0
        key = str(claim_dir)
        now_s = float(now) if now is not None else time.time()
        last = _claim_sweep_last.get(key, 0.0)
        if last > 0 and (now_s - last) < _CLAIM_SWEEP_INTERVAL_S:
            return 0
        _claim_sweep_last[key] = now_s
        removed = _prune_stale_claims(claim_dir, now=now_s)
        nested = claim_dir / ".agy_claims"
        if nested.is_dir():
            removed += _prune_stale_claims(nested, now=now_s)
        return removed
    except Exception:
        return 0


def _prune_stale_claims_for_app(
    app_data_dir: Path, *, now: Optional[float] = None
) -> int:
    try:
        base = Path(app_data_dir)
        directories: List[Path] = [base, base / ".agy_claims"]
        brain = base / "brain"
        if brain.is_dir():
            directories.extend(brain.glob("*/scratch"))
        seen: set[str] = set()
        removed = 0
        for directory in directories:
            key = str(directory)
            if key in seen:
                continue
            seen.add(key)
            removed += _prune_stale_claims(directory, now=now)
        return removed
    except Exception:
        return 0


def _prune_state_entries(
    state: Dict[str, Any], max_entries: int = _SHARED_STATE_MAX_ENTRIES
) -> Dict[str, Any]:
    if not isinstance(state, dict) or len(state) <= max_entries:
        return state

    def _entry_ts(item: Tuple[Any, Any]) -> float:
        entry = item[1]
        if not isinstance(entry, dict):
            return 0.0
        return _finite_float(entry.get("updatedAt", 0), 0.0)

    kept = sorted(state.items(), key=_entry_ts, reverse=True)[:max(0, int(max_entries))]
    return dict(kept)


def _atomic_write_json_file(
    path: Path, data: Any, *, trailing_newline: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + ("\n" if trailing_newline else "")
    try:
        for attempt in range(5):
            try:
                tmp.write_text(text, encoding="utf-8")
                break
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt >= 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _state_file_path(payload: Dict[str, Any], app_data_dir: Path) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        return Path(art_dir) / "scratch" / ".compact_guard_state.json"
    env_data = os.environ.get("PLUGIN_DATA")
    if env_data and env_data.strip():
        return Path(env_data) / "compact_guard_state.json"
    safe_cid = _safe_conversation_id(str(payload.get("conversationId") or ""))
    return app_data_dir / f".compact_guard_state_{safe_cid}.json"


def _load_state(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(_read_text_with_retries(path))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: Dict[str, Any], *, locked: bool = False) -> bool:
    try:
        pruned_state = _prune_state_entries(state)
        if locked:
            _atomic_write_json_file(path, pruned_state)
        else:
            with _locked_file(path):
                _atomic_write_json_file(path, pruned_state)
        if path.name == "compact_guard_state.json" or (
            path.name.startswith(".compact_guard_state_") and path.name.endswith(".json")
        ):
            _prune_fallback_state_files(path.parent)
        _maybe_prune_stale_claims(path.parent)
        return True
    except Exception:
        return False


def _persist_state(path: Path, state: Dict[str, Any], *, locked: bool = False) -> bool:
    try:
        result = _save_state(path, state, locked=locked)
    except Exception:
        return False
    return result is not False


def _commit_conversation_state(
    state_path: Path,
    conversation_id: str,
    updates: Dict[str, Any],
    *,
    remove_keys: Tuple[str, ...] = (),
) -> bool:
    """Atomic locked read-modify-write merging only this conversation's updates."""
    try:
        with _locked_file(state_path):
            disk_state = _load_state(state_path)
            current = disk_state.get(conversation_id)
            merged = dict(current) if isinstance(current, dict) else {}
            for key in remove_keys:
                merged.pop(key, None)
            merged.update(updates)
            disk_state[conversation_id] = merged
            return _persist_state(state_path, disk_state, locked=True)
    except Exception:
        return False


def _load_sibling_auto_compact_conv(
    state_path: Path, conversation_id: str, app_data_dir: Optional[Path] = None
) -> Dict[str, Any]:
    candidates = [
        state_path.parent / ".auto_compact_state.json",
        state_path.parent / "auto_compact_state.json",
    ]
    if app_data_dir is not None:
        candidates.append(Path(app_data_dir) / "auto_compact_state.json")
        candidates.append(Path(app_data_dir) / ".auto_compact_state.json")
    for sibling in candidates:
        try:
            if not sibling.is_file():
                continue
        except OSError:
            continue
        auto_state = _load_state(sibling)
        entry = auto_state.get(conversation_id)
        if isinstance(entry, dict):
            return entry
    return {}


def _sibling_handled_ts(entry: Dict[str, Any], ts_key: str, action_key: str) -> float:
    if not isinstance(entry, dict):
        return 0.0
    raw_action = entry.get(action_key)
    if raw_action is not None:
        action = str(raw_action).strip().lower()
        if action and action not in _VISIBLE_COLD_READ_ACTIONS:
            return 0.0
    return _finite_float(entry.get(ts_key, 0.0) or 0.0, 0.0)


def _resolve_claim_dir(
    state_path: Path,
    conversation_id: str,
    claim_dir: Optional[Path],
    app_data_dir: Optional[Path],
) -> Path:
    if claim_dir is not None:
        return Path(claim_dir)
    effective_app_data = Path(app_data_dir) if app_data_dir is not None else state_path.parent
    return _shared_claim_dir(state_path, effective_app_data, conversation_id)


def _try_claim_account_switch(
    state_path: Path,
    conversation_id: str,
    switch_ts: float,
    *,
    now: Optional[float] = None,
    claim_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> bool:
    try:
        target_dir = _resolve_claim_dir(state_path, conversation_id, claim_dir, app_data_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        claim_path = target_dir / _account_switch_claim_name(conversation_id, switch_ts)
        for old_claim in target_dir.glob(".agy_account_switch_*.claim"):
            if old_claim == claim_path:
                continue
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
    except OSError:
        return True
    try:
        fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    try:
        payload = json.dumps(
            {"plugin": "compact-guard", "ts": _clean_timestamp(now_s)}
        ).encode("utf-8")
        os.write(fd, payload)
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


def _try_claim_idle_cold(
    state_path: Path,
    conversation_id: str,
    last_call_ts: float,
    *,
    now: Optional[float] = None,
    claim_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> bool:
    try:
        target_dir = _resolve_claim_dir(state_path, conversation_id, claim_dir, app_data_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        claim_path = target_dir / _idle_cold_claim_name(conversation_id, last_call_ts)
        for old_claim in target_dir.glob(".agy_idle_cold_*.claim"):
            if old_claim == claim_path:
                continue
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
    except OSError:
        return True
    try:
        fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    try:
        payload = json.dumps(
            {
                "owner": "compact-guard",
                "plugin": "compact-guard",
                "ts": _clean_timestamp(last_call_ts),
                "claimedAt": _clean_timestamp(now_s),
            }
        ).encode("utf-8")
        os.write(fd, payload)
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


def _try_claim_handoff(
    state_path: Path,
    conversation_id: str,
    compactions: int,
    *,
    now: Optional[float] = None,
    claim_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> bool:
    try:
        target_dir = _resolve_claim_dir(state_path, conversation_id, claim_dir, app_data_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        claim_path = target_dir / _handoff_claim_name(conversation_id, compactions)
        for old_claim in target_dir.glob(".agy_handoff_*.claim"):
            if old_claim == claim_path:
                continue
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
    except OSError:
        return True
    try:
        fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    try:
        payload = json.dumps(
            {
                "owner": "compact-guard",
                "plugin": "compact-guard",
                "ts": _clean_timestamp(now_s),
                "compactions": int(compactions),
            }
        ).encode("utf-8")
        os.write(fd, payload)
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


def _try_claim_model_switch(
    state_path: Path,
    conversation_id: str,
    ms_key: str,
    *,
    now: Optional[float] = None,
    claim_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> bool:
    try:
        target_dir = _resolve_claim_dir(state_path, conversation_id, claim_dir, app_data_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        claim_path = target_dir / _model_switch_claim_name(conversation_id, ms_key)
        for old_claim in target_dir.glob(".agy_model_switch_*.claim"):
            if old_claim == claim_path:
                continue
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
    except OSError:
        return True
    try:
        fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    try:
        payload = json.dumps(
            {
                "owner": "compact-guard",
                "plugin": "compact-guard",
                "ts": _clean_timestamp(now_s),
                "key": str(ms_key),
            }
        ).encode("utf-8")
        os.write(fd, payload)
    except OSError:
        return True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return True


_TOAST_DEDUP_FILENAME = ".agy_toast_dedup.json"
_TOAST_DEDUP_HANDOFF_COOLDOWN_S = 600.0
_TOAST_DEDUP_MESSAGE_COOLDOWN_S = 120.0
_TOAST_DEDUP_MAX_AGE_S = 86_400.0


def _is_handoff_toast_tier(tier: str) -> bool:
    normalized = str(tier or "").strip().lower()
    return normalized == "handoff" or normalized.endswith("_handoff")


def _toast_message_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\x00{body}".encode("utf-8", errors="replace")).hexdigest()


def _toast_dedup_file(app_data_dir: Path) -> Path:
    return Path(app_data_dir) / _TOAST_DEDUP_FILENAME


def _check_toast_dedup(
    app_data_dir: Path,
    conversation_id: str,
    tier: str,
    title: str,
    body: str,
    *,
    now: Optional[float] = None,
    dry_run: bool = False,
) -> bool:
    """Return True when a toast should be suppressed as a shared duplicate."""
    if dry_run:
        return False
    now_s = float(now) if now is not None else time.time()
    dedup_path = _toast_dedup_file(app_data_dir)
    cid = str(conversation_id or "")
    msg_hash = _toast_message_hash(title, body)
    is_handoff = _is_handoff_toast_tier(tier)
    try:
        with _locked_file(dedup_path):
            try:
                if dedup_path.is_file():
                    raw = json.loads(_read_text_with_retries(dedup_path))
                else:
                    raw = {}
            except Exception:
                raw = {}
            state = raw if isinstance(raw, dict) else {}
            handoff_map = state.get("handoff")
            if not isinstance(handoff_map, dict):
                handoff_map = {}
            messages_map = state.get("messages")
            if not isinstance(messages_map, dict):
                messages_map = {}
            if is_handoff and cid:
                last_handoff = _finite_float(handoff_map.get(cid), 0.0)
                if (
                    last_handoff > 0
                    and -1.0
                    <= now_s - last_handoff
                    < _TOAST_DEDUP_HANDOFF_COOLDOWN_S
                ):
                    return True
            last_message = _finite_float(messages_map.get(msg_hash), 0.0)
            if (
                last_message > 0
                and -1.0
                <= now_s - last_message
                < _TOAST_DEDUP_MESSAGE_COOLDOWN_S
            ):
                return True
            if is_handoff and cid:
                handoff_map[cid] = now_s
            messages_map[msg_hash] = now_s
            cutoff = now_s - _TOAST_DEDUP_MAX_AGE_S
            for mapping in (handoff_map, messages_map):
                stale_keys = [
                    key
                    for key, value in mapping.items()
                    if _finite_float(value, 0.0) < cutoff
                ]
                for key in stale_keys:
                    mapping.pop(key, None)
            state["handoff"] = handoff_map
            state["messages"] = messages_map
            state["updatedAt"] = now_s
            _atomic_write_json_file(dedup_path, state)
            return False
    except Exception:
        return False


def _send_toast(
    app_dir: Path,
    conversation_id: str,
    tier: str,
    title: str,
    body: str,
    *,
    now: Optional[float],
    toast_sender: Optional[Callable[[str, str], Any]],
    dry_run: bool = False,
) -> bool:
    if _check_toast_dedup(
        app_dir, conversation_id, tier, title, body, now=now, dry_run=dry_run
    ):
        return False
    sender = toast_sender if toast_sender is not None else send_desktop_toast
    try:
        sender(title, body)
        return True
    except Exception:
        return False


_HISTORY_FILENAME = ".compact_guard_history.json"
_HISTORY_MAX_ENTRIES = 20
_HISTORY_ADVISORY_ACTIONS = ("sweet_spot", "hard_ceiling", "hard_brake")
_HISTORY_COLD_READ_ACTIONS = (
    "cold_miss",
    "switch_blocked",
    "switch_advised",
    "model_switch_blocked",
    "model_switch_advised",
    "idle_blocked",
    "idle_advised",
)


def load_history(app_dir: Path) -> List[Dict[str, Any]]:
    path = Path(app_dir) / _HISTORY_FILENAME
    try:
        if not path.is_file():
            return []
        data = json.loads(_read_text_with_retries(path))
    except Exception:
        return []
    if isinstance(data, dict):
        events = data.get("events")
    elif isinstance(data, list):
        events = data
    else:
        events = None
    if not isinstance(events, list):
        return []
    return [e for e in events if isinstance(e, dict)][:_HISTORY_MAX_ENTRIES]


def _record_history_event(
    app_dir: Path, event: Dict[str, Any], max_entries: int = _HISTORY_MAX_ENTRIES
) -> None:
    try:
        if not isinstance(event, dict):
            return
        now_default = time.time()
        ts = round(_finite_float(event.get("ts", now_default), now_default), 3)
        pct_val = round(_finite_float(event.get("pct", 0.0), 0.0), 1)
        hit_raw = event.get("cacheHitPct")
        if hit_raw is None:
            hit_val: Optional[float] = None
        else:
            hit_num = _finite_float(hit_raw, float("nan"))
            hit_val = round(hit_num, 1) if math.isfinite(hit_num) else None
        total_val = int(_finite_float(event.get("totalInput", 0), 0.0))
        cap_val = int(_finite_float(event.get("ctxCap", DEFAULT_CTX_CAP), float(DEFAULT_CTX_CAP)))
        clean: Dict[str, Any] = {
            "ts": ts,
            "cidPrefix": str(event.get("cidPrefix") or "")[:12],
            "action": str(event.get("action") or ""),
            "tier": str(event.get("tier") or ""),
            "pct": pct_val,
            "totalInput": total_val,
            "ctxCap": cap_val,
            "cacheHitPct": hit_val,
        }
        if "idleMinutes" in event and event.get("idleMinutes") is not None:
            clean["idleMinutes"] = round(_finite_float(event.get("idleMinutes"), 0.0), 1)
        hist_path = Path(app_dir) / _HISTORY_FILENAME
        with _locked_file(hist_path):
            events = load_history(app_dir)
            events.insert(0, clean)
            limit = max(0, int(max_entries))
            events = events[:limit]
            _atomic_write_json_file(hist_path, events)
    except Exception:
        pass


def summarize_history(events: List[Dict[str, Any]]) -> Dict[str, int]:
    advisories = 0
    cold_reads_guarded = 0
    handoffs = 0
    total = 0
    for event in events or []:
        if not isinstance(event, dict):
            continue
        total += 1
        action = str(event.get("action") or "")
        if action in _HISTORY_ADVISORY_ACTIONS:
            advisories += 1
        if action in _HISTORY_COLD_READ_ACTIONS:
            cold_reads_guarded += 1
        if action == "handoff":
            handoffs += 1
    return {
        "totalEvents": total,
        "advisories": advisories,
        "coldReadsGuarded": cold_reads_guarded,
        "handoffs": handoffs,
    }


def _auto_compact_notified_handoff(
    state_path: Path,
    conversation_id: str,
    compactions: int,
    app_data_dir: Optional[Path] = None,
    *,
    sibling_entry: Optional[Dict[str, Any]] = None,
) -> bool:
    entry = (
        sibling_entry
        if isinstance(sibling_entry, dict)
        else _load_sibling_auto_compact_conv(
            state_path, conversation_id, app_data_dir=app_data_dir
        )
    )
    if not entry:
        return False
    try:
        count_matches = int(entry.get("compactionCount", -1)) == compactions
    except (TypeError, ValueError):
        count_matches = False
    if entry.get("handoffNotified") is True:
        return count_matches
    if entry.get("autoHandoffTriggered") is True:
        if entry.get("compactionCount") is None:
            return True
        return count_matches
    return False


_TIER_SEVERITY: Dict[str, int] = {
    "low": 1,
    "sweet_spot": 2,
    "cold_miss": 2,
    "high": 3,
    "hard_ceiling": 4,
    "handoff": 5,
    "armed": 5,
    "hard_brake": 6,
}


def _tier_severity(raw: Any) -> Optional[int]:
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    if not key:
        return None
    for prefix in ("account_switch_", "model_switch_", "idle_cold_read_", "idle_"):
        if key.startswith(prefix):
            key = key[len(prefix):]
            break
    return _TIER_SEVERITY.get(key)


def _sibling_recently_notified(
    state_path: Path,
    conversation_id: str,
    app_data_dir: Optional[Path],
    now_ts: float,
    *,
    window_s: float = 5.0,
    our_tier: Optional[str] = None,
    sibling_entry: Optional[Dict[str, Any]] = None,
) -> bool:
    entry = (
        sibling_entry
        if isinstance(sibling_entry, dict)
        else _load_sibling_auto_compact_conv(
            state_path, conversation_id, app_data_dir=app_data_dir
        )
    )
    if not entry:
        return False
    for action_key in (
        "lastNotifiedAction",
        "lastAction",
        "accountSwitchLastAction",
        "modelSwitchLastAction",
        "idleColdReadLastAction",
        "lastNotifiedTier",
    ):
        raw_action = entry.get(action_key)
        if isinstance(raw_action, str) and raw_action.strip().lower() == "silent_skipped":
            return False
    last_notified = _finite_float(entry.get("lastNotifiedAt"), 0.0)
    if last_notified <= 0:
        return False
    delta = float(now_ts) - last_notified
    if not (-1.0 <= delta <= window_s):
        return False
    if our_tier is not None:
        our_sev = _tier_severity(our_tier)
        if our_sev is not None:
            sibling_tier_raw = entry.get("lastNotifiedTier")
            if sibling_tier_raw is None:
                sibling_tier_raw = entry.get("accountSwitchLastTier")
            if sibling_tier_raw is None:
                sibling_tier_raw = entry.get("modelSwitchLastTier")
            if sibling_tier_raw is None:
                sibling_tier_raw = entry.get("idleColdReadLastTier")
            sibling_sev = _tier_severity(sibling_tier_raw)
            if sibling_sev is None:
                if our_sev > _TIER_SEVERITY["sweet_spot"]:
                    return False
            elif sibling_sev < our_sev:
                return False
    return True


# ---------------------------------------------------------------------------
# Zero-privacy Google account-switch detection (read-only log tail + cache)
# ---------------------------------------------------------------------------

_AUTH_LOGIN_DONE_RE = re.compile(
    r"[IWEF](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s+.*\[auth-login\]\s+attempt=(\d+)\s+done\b"
)
_ACCOUNT_SWITCH_TAIL_WINDOWS = (65_536, 262_144, 1_048_576)
_LOG_HEADER_HASH_BYTES = 256
_ACCOUNT_SWITCH_INCREMENTAL_MAX_BYTES = 1_048_576


def language_server_log_path() -> Path:
    override = os.environ.get("COMPACT_GUARD_LS_LOG_PATH")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata and appdata.strip() else (Path.home() / "AppData" / "Roaming")
        return base / "Antigravity" / "logs" / "language_server.log"
    if sys.platform == "darwin":
        return (
            Path.home()
            / "Library"
            / "Application Support"
            / "Antigravity"
            / "logs"
            / "language_server.log"
        )
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg and xdg.strip() else (Path.home() / ".config")
    return base / "Antigravity" / "logs" / "language_server.log"


def _default_account_switch_cache_path() -> Path:
    return Path.home() / ".gemini" / "antigravity" / ".agy_last_account_switch.json"


def _resolve_ls_log_path_arg(ls_log_path: Optional[Any]) -> Optional[Any]:
    if ls_log_path is not None:
        return ls_log_path
    override = os.environ.get("COMPACT_GUARD_LS_LOG_PATH")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    return None


def _clean_timestamp(ts: float) -> Any:
    return int(ts) if float(ts).is_integer() else float(ts)


def _log_header_fingerprint(path: Path) -> Optional[str]:
    try:
        with path.open("rb") as fh:
            header = fh.read(_LOG_HEADER_HASH_BYTES)
    except OSError:
        return None
    return hashlib.sha256(header).hexdigest()


def _iter_auth_login_matches(text: str, ref_ts: float, max_ts: Optional[float] = None):
    from datetime import datetime

    ref_ts_f = float(ref_ts)
    try:
        ref_year = datetime.fromtimestamp(ref_ts_f).year
    except (ValueError, OverflowError, OSError):
        ref_year = datetime.now().year
    max_candidate_ts = float(max_ts) if max_ts is not None else ref_ts_f + 300.0
    for match in _AUTH_LOGIN_DONE_RE.finditer(text):
        try:
            month = int(match.group(1))
            day = int(match.group(2))
            hour = int(match.group(3))
            minute = int(match.group(4))
            second = int(match.group(5))
            frac_digits = match.group(6)
            frac = float("0." + frac_digits) if frac_digits else 0.0
            attempt = int(match.group(7))
        except (TypeError, ValueError):
            continue
        cand_ts: Optional[float] = None
        for cand_year in (ref_year, ref_year - 1):
            best_for_year: Optional[float] = None
            for fold in (0, 1):
                try:
                    base = datetime(
                        cand_year, month, day, hour, minute, second, fold=fold
                    ).timestamp()
                except (ValueError, OverflowError, OSError):
                    continue
                candidate = round(base + frac, 6)
                if candidate <= max_candidate_ts and (
                    best_for_year is None or candidate > best_for_year
                ):
                    best_for_year = candidate
            if best_for_year is not None:
                cand_ts = best_for_year
                break
        if cand_ts is None:
            continue
        yield cand_ts, attempt


def _read_cached_account_switch(
    cache_path: Optional[Path], now_ts: float
) -> Optional[Dict[str, Any]]:
    if cache_path is None or not cache_path.is_file():
        return None
    try:
        cached = json.loads(_read_text_with_retries(cache_path))
    except Exception:
        return None
    if not isinstance(cached, dict):
        return None
    try:
        cts = float(cached.get("timestamp"))
        c_attempt = int(cached.get("attempt", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(cts):
        return None
    if cts <= now_ts + 300.0 and (now_ts - cts) <= _ACCOUNT_SWITCH_CACHE_TTL_S:
        return {
            "timestamp": _clean_timestamp(round(cts, 6)),
            "attempt": c_attempt,
            "fromCache": True,
        }
    return None


def detect_latest_account_switch(
    log_path: Optional[Any] = None,
    *,
    now: Optional[float] = None,
    cache_path: Optional[Any] = None,
    write_cache: bool = True,
) -> Optional[Dict[str, Any]]:
    now_ts = float(now) if now is not None else time.time()
    effective_path = (
        Path(log_path).expanduser() if log_path is not None else language_server_log_path()
    )

    if cache_path is not None:
        effective_cache: Optional[Path] = Path(cache_path).expanduser()
    elif log_path is None:
        effective_cache = _default_account_switch_cache_path()
    else:
        effective_cache = None

    latest_ts: Optional[float] = None
    latest_attempt: int = 0
    log_size: Optional[int] = None
    log_mtime_ns: Optional[int] = None
    log_ino: Optional[int] = None
    log_header_hash: Optional[str] = None
    if effective_path.is_file():
        try:
            st = effective_path.stat()
        except OSError:
            st = None
        if st is not None:
            size = int(st.st_size)
            try:
                mtime_ns = int(
                    getattr(st, "st_mtime_ns", int(float(st.st_mtime) * 1_000_000_000))
                )
            except (TypeError, ValueError, OverflowError, OSError):
                mtime_ns = 0
            log_size = size
            log_mtime_ns = mtime_ns
            try:
                log_ino = int(getattr(st, "st_ino", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                log_ino = 0
            log_header_hash = _log_header_fingerprint(effective_path)
            scanned_incrementally = False
            if effective_cache is not None:
                try:
                    if effective_cache.is_file():
                        cached = json.loads(_read_text_with_retries(effective_cache))
                        if isinstance(cached, dict):
                            c_path = cached.get("logPath")
                            c_size = _coerce_integer_value(cached.get("logSize"))
                            c_mtime = _coerce_integer_value(cached.get("logMtimeNs"))
                            c_hash = cached.get("logHeaderHash")
                            same_log = (
                                isinstance(c_path, str)
                                and c_path == str(effective_path)
                            )
                            hash_matches = (
                                isinstance(c_hash, str)
                                and log_header_hash is not None
                                and c_hash == log_header_hash
                            )
                            max_candidate_ts = min(
                                now_ts + 300.0, float(st.st_mtime) + 300.0
                            )
                            c_ino = _coerce_integer_value(cached.get("logIno"))
                            ino_matches = (
                                c_ino is None
                                or not c_ino
                                or not log_ino
                                or c_ino == log_ino
                            )
                            if (
                                same_log
                                and c_size == size
                                and c_mtime == mtime_ns
                                and hash_matches
                            ):
                                cts = _finite_float(cached.get("timestamp"), float("nan"))
                                if (
                                    math.isfinite(cts)
                                    and cts <= now_ts + 300.0
                                    and (now_ts - cts) <= _ACCOUNT_SWITCH_CACHE_TTL_S
                                ):
                                    return {
                                        "timestamp": _clean_timestamp(round(cts, 6)),
                                        "attempt": int(
                                            _finite_float(cached.get("attempt", 0), 0.0)
                                        ),
                                        "fromCache": True,
                                    }
                                return None
                            elif (
                                same_log
                                and hash_matches
                                and ino_matches
                                and c_size is not None
                                and c_size >= 0
                                and size > c_size
                                and (size - c_size)
                                <= _ACCOUNT_SWITCH_INCREMENTAL_MAX_BYTES
                            ):
                                overlap_start = max(0, c_size - 256)
                                try:
                                    with effective_path.open("rb") as fh:
                                        fh.seek(overlap_start)
                                        raw_inc = fh.read(size - overlap_start)
                                except Exception:
                                    raw_inc = None
                                if raw_inc is not None:
                                    scanned_incrementally = True
                                    text_inc = raw_inc.decode("utf-8", errors="replace")
                                    best_ts_inc: Optional[float] = None
                                    best_attempt_inc = 0
                                    for cand_ts, attempt in _iter_auth_login_matches(
                                        text_inc, now_ts, max_candidate_ts
                                    ):
                                        if best_ts_inc is None or cand_ts >= best_ts_inc:
                                            best_ts_inc = cand_ts
                                            best_attempt_inc = attempt
                                    if best_ts_inc is not None:
                                        latest_ts = best_ts_inc
                                        latest_attempt = best_attempt_inc
                except Exception:
                    pass
            if not scanned_incrementally:
                max_candidate_ts = min(now_ts + 300.0, float(st.st_mtime) + 300.0)
                overlap = 256
                prev_cut = size
                for window in _ACCOUNT_SWITCH_TAIL_WINDOWS:
                    seg_start = max(0, size - window)
                    seg_end = prev_cut
                    if seg_start >= seg_end:
                        break
                    read_end = min(size, seg_end + overlap)
                    try:
                        with effective_path.open("rb") as fh:
                            fh.seek(seg_start)
                            raw = fh.read(read_end - seg_start)
                    except Exception:
                        raw = None
                    if raw is None:
                        break
                    if seg_start > 0:
                        nl = raw.find(b"\n")
                        raw = raw[nl + 1 :] if nl != -1 else b""
                    text = raw.decode("utf-8", errors="replace")
                    best_ts: Optional[float] = None
                    best_attempt = 0
                    for cand_ts, attempt in _iter_auth_login_matches(
                        text, now_ts, max_candidate_ts
                    ):
                        if best_ts is None or cand_ts >= best_ts:
                            best_ts = cand_ts
                            best_attempt = attempt
                    if best_ts is not None:
                        latest_ts = best_ts
                        latest_attempt = best_attempt
                        break
                    prev_cut = seg_start
                    if seg_start == 0:
                        break

    if latest_ts is not None:
        cleaned_ts = _clean_timestamp(round(latest_ts, 6))
        result: Dict[str, Any] = {"timestamp": cleaned_ts, "attempt": int(latest_attempt)}
        if effective_cache is not None and write_cache:
            should_write = True
            try:
                if effective_cache.is_file():
                    existing = json.loads(_read_text_with_retries(effective_cache))
                    if isinstance(existing, dict):
                        ets = _finite_float(existing.get("timestamp"), float("nan"))
                        eattempt = _coerce_integer_value(existing.get("attempt", 0))
                        e_size = _coerce_integer_value(existing.get("logSize"))
                        e_mtime = _coerce_integer_value(existing.get("logMtimeNs"))
                        e_ino_raw = existing.get("logIno")
                        e_ino = (
                            _coerce_integer_value(e_ino_raw)
                            if e_ino_raw is not None
                            else log_ino
                        )
                        if (
                            math.isfinite(ets)
                            and abs(ets - float(cleaned_ts)) < 1e-6
                            and eattempt == int(latest_attempt)
                            and existing.get("logPath") == str(effective_path)
                            and e_size == log_size
                            and e_mtime == log_mtime_ns
                            and existing.get("logHeaderHash") == log_header_hash
                            and (not log_ino or e_ino == log_ino)
                        ):
                            should_write = False
            except Exception:
                should_write = True
            if should_write:
                try:
                    cache_payload: Dict[str, Any] = {
                        "timestamp": cleaned_ts,
                        "attempt": int(latest_attempt),
                        "logPath": str(effective_path),
                        "recordedAt": int(now_ts),
                        "logSize": log_size,
                        "logMtimeNs": log_mtime_ns,
                        "logHeaderHash": log_header_hash,
                        "lastScannedAt": int(now_ts),
                    }
                    if log_ino:
                        cache_payload["logIno"] = int(log_ino)
                    with _locked_file(effective_cache):
                        _atomic_write_json_file(effective_cache, cache_payload)
                except Exception:
                    pass
        return result

    if (
        effective_cache is not None
        and write_cache
        and log_size is not None
        and log_mtime_ns is not None
    ):
        _write_no_match_scan_cache(
            effective_cache,
            effective_path,
            log_size,
            log_mtime_ns,
            now_ts,
            log_header_hash=log_header_hash,
            log_ino=log_ino,
        )
    return _read_cached_account_switch(effective_cache, now_ts)


def _write_no_match_scan_cache(
    cache_path: Path,
    log_path: Path,
    log_size: int,
    log_mtime_ns: int,
    now_ts: float,
    *,
    log_header_hash: Optional[str] = None,
    log_ino: Optional[int] = None,
) -> None:
    """Record that this exact (logPath, size, mtime_ns) was scanned with no match.

    A still-valid cached switch timestamp is preserved so the TTL restart
    fallback keeps working; the scan metadata lets later turns skip log I/O.
    """
    try:
        prev_ts: Any = None
        prev_attempt = 0
        if cache_path.is_file():
            existing = json.loads(_read_text_with_retries(cache_path))
            if not isinstance(existing, dict):
                existing = {}
            existing_path = existing.get("logPath")
            if existing_path is None or existing_path == str(log_path):
                ets = _finite_float(existing.get("timestamp"), float("nan"))
                if math.isfinite(ets):
                    prev_ts = _clean_timestamp(round(ets, 6))
                    prev_attempt = int(_coerce_integer_value(existing.get("attempt", 0)) or 0)
        payload: Dict[str, Any] = {
            "timestamp": prev_ts,
            "attempt": prev_attempt,
            "logPath": str(log_path),
            "recordedAt": int(now_ts),
            "logSize": int(log_size),
            "logMtimeNs": int(log_mtime_ns),
            "logHeaderHash": log_header_hash,
            "lastScannedAt": int(now_ts),
        }
        if log_ino:
            payload["logIno"] = int(log_ino)
        with _locked_file(cache_path):
            _atomic_write_json_file(cache_path, payload)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Antigravity client-locale & 4-mode language detection (fail-open, 0 deps)
# ---------------------------------------------------------------------------

_APP_STORAGE_MAX_BYTES = 2 * 1024 * 1024
_BCP47_LOCALE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z0-9]{2,8})*$")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_NEUTRAL_SYSTEM_PREFIXES = (
    "<system_message",
    "<context_summary",
    "<subagent",
    "<background_task",
    "[system",
)
_LANG_UNSET: Any = object()


def antigravity_app_storage_path(
    platform_name: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the cross-platform path to Antigravity's app_storage.json."""
    plat = sys.platform if platform_name is None else platform_name
    env_map = os.environ if env is None else env
    base_home = Path.home() if home is None else Path(home)
    if plat == "win32":
        appdata = str(env_map.get("APPDATA") or "").strip()
        if appdata:
            return Path(appdata) / "Antigravity" / "app_storage.json"
        return base_home / "AppData" / "Roaming" / "Antigravity" / "app_storage.json"
    if plat == "darwin":
        return base_home / "Library" / "Application Support" / "Antigravity" / "app_storage.json"
    xdg = str(env_map.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "Antigravity" / "app_storage.json"
    return base_home / ".config" / "Antigravity" / "app_storage.json"


def antigravity_argv_path(home: Optional[Path] = None) -> Path:
    """Return the path to ~/.antigravity/argv.json."""
    base_home = Path.home() if home is None else Path(home)
    return base_home / ".antigravity" / "argv.json"


def _strip_jsonc_comments(raw: str) -> str:
    """Strip // line comments, /* ... */ block comments, and trailing commas outside JSON strings."""
    if not raw:
        return ""
    # Pass 1: strip // and /* ... */ comments outside double-quoted strings.
    no_comments: List[str] = []
    n = len(raw)
    i = 0
    in_string = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_string:
            no_comments.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            no_comments.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
            continue
        no_comments.append(ch)
        i += 1

    # Pass 2: strip trailing commas before '}' or ']' outside double-quoted strings.
    cleaned = "".join(no_comments)
    out: List[str] = []
    m = len(cleaned)
    j = 0
    in_string = False
    escaped = False
    while j < m:
        ch = cleaned[j]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            j += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and cleaned[k] in " \t\r\n":
                k += 1
            if k < m and cleaned[k] in "}]":
                j += 1
                continue
        out.append(ch)
        j += 1
    return "".join(out)


def _normalize_client_locale(value: Any) -> Optional[str]:
    """Normalize a locale string to 'zh', 'en', or None (unknown/unset)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    if not text:
        return None
    low = text.lower()
    low = re.split(r"[.@]", low, maxsplit=1)[0].strip()
    low = low.replace("_", "-").strip()
    if not low or low in ("auto", "system", "default", "c", "posix"):
        return None
    if low == "zh" or low.startswith("zh-") or low.startswith("chinese"):
        return "zh"
    if low == "en" or low.startswith("en-") or low.startswith("english"):
        return "en"
    if _BCP47_LOCALE_RE.match(low):
        return "en"
    return None


def detect_antigravity_locale(
    storage_path: Optional[Path] = None,
    argv_path: Optional[Path] = None,
) -> Optional[str]:
    """Detect Antigravity client UI locale ('zh' / 'en' / None), fail-open with 2 MB guard."""
    sp = antigravity_app_storage_path() if storage_path is None else Path(storage_path)
    try:
        if sp.is_file() and sp.stat().st_size <= _APP_STORAGE_MAX_BYTES:
            raw = sp.read_text(encoding="utf-8-sig", errors="replace")
            data = json.loads(raw)
            if isinstance(data, dict):
                norm = _normalize_client_locale(data.get("agy.locale"))
                if norm in ("zh", "en"):
                    return norm
    except Exception:
        pass

    ap = antigravity_argv_path() if argv_path is None else Path(argv_path)
    try:
        if ap.is_file() and ap.stat().st_size <= _APP_STORAGE_MAX_BYTES:
            raw = ap.read_text(encoding="utf-8-sig", errors="replace")
            data = json.loads(_strip_jsonc_comments(raw))
            if isinstance(data, dict):
                norm = _normalize_client_locale(data.get("locale"))
                if norm in ("zh", "en"):
                    return norm
    except Exception:
        pass

    return None


def _detect_os_locale() -> Optional[str]:
    """Detect OS locale ('zh' / 'en' / None) from env vars, Win32 UI lang, or locale module."""
    try:
        for env_key in ("LC_ALL", "LC_MESSAGES", "LANG"):
            val = os.environ.get(env_key)
            if val:
                norm = _normalize_client_locale(val)
                if norm in ("zh", "en"):
                    return norm
        language_env = os.environ.get("LANGUAGE")
        if language_env:
            for part in language_env.split(":"):
                part = part.strip()
                if not part:
                    continue
                norm = _normalize_client_locale(part)
                if norm in ("zh", "en"):
                    return norm
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import ctypes

            lang_id = int(ctypes.windll.kernel32.GetUserDefaultUILanguage())
            primary = lang_id & 0x3FF
            if primary == 0x04:
                return "zh"
            if primary == 0x09:
                return "en"
        except Exception:
            pass

    try:
        import locale

        loc = locale.getlocale()[0]
        norm = _normalize_client_locale(loc)
        if norm in ("zh", "en"):
            return norm
    except Exception:
        pass

    return None


def _is_neutral_language_input(text: str) -> bool:
    """Return True if text carries no reliable conversation-language signal."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    if stripped.startswith("/"):
        return True
    low = stripped.lower()
    if low.startswith(_NEUTRAL_SYSTEM_PREFIXES):
        return True
    if "<system_message>" in low or "<context_summary>" in low:
        return True
    if len(_LATIN_WORD_RE.findall(stripped)) < 2:
        return True
    return False


def infer_input_language(text: str) -> Optional[str]:
    """Infer 'zh', 'en', or None (neutral input) from a user message."""
    if text and _CJK_RE.search(text):
        return "zh"
    if _is_neutral_language_input(text):
        return None
    return "en"


# ---------------------------------------------------------------------------
# Dynamic bilingual message formatting (zero hardcoded threshold numbers)
# ---------------------------------------------------------------------------

def detect_language(
    cfg_lang: str,
    last_user_input: str,
    *,
    session_lang: Optional[str] = None,
    title: str = "",
    client_locale: Any = _LANG_UNSET,
    os_locale: Any = _LANG_UNSET,
) -> str:
    raw = str(cfg_lang or "").strip().lower()
    if raw in ("zh", "zh-cn", "cn") or raw.startswith("zh-"):
        return "zh"
    if raw in ("en", "en-us") or raw.startswith("en-"):
        return "en"
    if raw == "client":
        c = (
            detect_antigravity_locale()
            if client_locale is _LANG_UNSET
            else _normalize_client_locale(client_locale)
        )
        if c in ("zh", "en"):
            return c
        o = (
            _detect_os_locale()
            if os_locale is _LANG_UNSET
            else _normalize_client_locale(os_locale)
        )
        if o in ("zh", "en"):
            return o
        return "en"
    # Default: "auto" (conversation-aware with session-sticky, title, and client fallback)
    if last_user_input and _CJK_RE.search(last_user_input):
        return "zh"
    if _is_neutral_language_input(last_user_input):
        if session_lang in ("zh", "en"):
            return session_lang
        if title and _CJK_RE.search(title):
            return "zh"
        c = (
            detect_antigravity_locale()
            if client_locale is _LANG_UNSET
            else _normalize_client_locale(client_locale)
        )
        if c in ("zh", "en"):
            return c
        return "en"
    return "en"


def _fmt_k(tokens: int) -> str:
    return f"{tokens / 1000.0:.1f}k"


def _account_switch_subtier(tier: str) -> str:
    if tier == "account_switch":
        return "high"
    if tier.startswith("account_switch_"):
        sub = tier[len("account_switch_"):]
        if sub in ("low", "high", "handoff"):
            return sub
    return "high"


def _is_account_switch_tier(tier: str) -> bool:
    return tier == "account_switch" or tier.startswith("account_switch_")


def _account_switch_at_compaction_limit(metrics: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    try:
        compactions = int(metrics.get("compactionCount", 0))
        max_comp = int(cfg.get("maxCompactionsBeforeHandoff", 4))
    except (TypeError, ValueError):
        return False
    return max_comp > 0 and compactions >= max_comp


def _is_idle_cold_tier(tier: str) -> bool:
    return tier in ("idle_high", "idle_handoff") or tier.startswith("idle_cold_")


def _idle_cold_subtier(tier: str) -> str:
    if tier in ("handoff", "idle_handoff"):
        return "handoff"
    if tier.startswith("idle_cold_"):
        sub = tier[len("idle_cold_"):]
        if sub in ("high", "handoff"):
            return sub
    return "high"


def _fmt_idle_minutes(minutes: Any) -> str:
    try:
        m = float(minutes)
    except (TypeError, ValueError):
        m = 0.0
    if not math.isfinite(m) or m < 0:
        m = 0.0
    if abs(m - round(m)) < 0.05:
        return str(int(round(m)))
    return f"{m:.1f}"


def _resolve_idle_threshold(
    cfg: Dict[str, Any],
    resolved: Optional[Dict[str, Optional[int]]],
    ctx_cap: int,
) -> Optional[int]:
    if isinstance(resolved, dict) and "idleColdReadThreshold" in resolved:
        return resolved.get("idleColdReadThreshold")
    return parse_threshold(cfg.get("idleColdReadThreshold", "35%"), ctx_cap)


def build_idle_cold_read_notice(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    resolved: Optional[Dict[str, Optional[int]]] = None,
    idle_minutes: Optional[float] = None,
    mode: Optional[str] = None,
    at_handoff: Optional[bool] = None,
    blocking: Optional[bool] = None,
) -> str:
    style = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    if style == "off":
        return ""
    ctx_cap = max(1, int(metrics.get("ctxCap", DEFAULT_CTX_CAP)))
    used_k = _fmt_k(int(metrics.get("totalInput", 0)))
    cap_k = f"{ctx_cap // 1000}k"
    compactions = int(metrics.get("compactionCount", 0))
    pct_i = int(round(pct))
    bar = render_progress_bar(pct, width=10)
    eff_mode = _coerce_idle_cold_read_mode(
        mode if mode is not None else cfg.get("idleColdReadMode", "advise"), "advise"
    )
    blocking = bool(blocking) if blocking is not None else eff_mode == "guard"
    if idle_minutes is None:
        try:
            idle_min = float(cfg.get("idleColdReadMinutes", 0) or 0)
        except (TypeError, ValueError):
            idle_min = 0.0
    else:
        try:
            idle_min = float(idle_minutes)
        except (TypeError, ValueError):
            idle_min = 0.0
    dur = _fmt_idle_minutes(idle_min)
    sub = (
        "handoff"
        if (at_handoff if at_handoff is not None else _idle_cold_subtier(tier) == "handoff")
        else "high"
    )
    idle_tok = _resolve_idle_threshold(cfg, resolved, ctx_cap)
    idle_lbl = format_threshold_label(
        cfg.get("idleColdReadThreshold", "35%"), idle_tok, ctx_cap
    )
    note_zh = f"（≥ `{idle_lbl}`）" if idle_tok is not None else ""
    note_en = f" (`≥ {idle_lbl}`)" if idle_tok is not None else ""

    if style == "card":
        if lang == "zh":
            if sub == "handoff":
                head = "闲置冷读保护（建议交接）" if blocking else "闲置冷读提醒（建议交接）"
                cause = (
                    f"且已达压缩上限（已压 `{compactions}` 次）"
                    if at_handoff
                    else "且上下文已达硬上限"
                )
                if blocking:
                    body = (
                        f"检测到长时间闲置（已闲置 {dur} 分钟）{cause}，服务端 KV 缓存可能已过期，"
                        "继续发送将触发高额 0% 冷读；本轮已暂停发送，建议直接 `handoff` 开新对话，"
                        "或先 `/compact <下一步>` 后重新发送"
                    )
                else:
                    body = (
                        f"检测到长时间闲置（已闲置 {dur} 分钟）{cause}，服务端 KV 缓存可能已过期，"
                        "继续发送将触发高额 0% 冷读；建议直接 `handoff` 开新对话，或先 `/compact <下一步>`"
                        "（当前为 advise 模式，不拦截发送）"
                    )
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {dur} 分钟 · 已压 `{compactions}` 次  \n"
                    f"> {body}"
                )
            if blocking:
                head = "闲置冷读保护"
                body = (
                    f"检测到长时间闲置（已闲置 {dur} 分钟）且上下文较高{note_zh}，服务端 KV 缓存可能已过期，"
                    "继续发送将触发高额 0% 冷读；本轮已暂停发送，建议先 `/compact <下一步>` 压缩后再继续，"
                    "重新发送即可放行"
                )
            else:
                head = "闲置冷读提醒"
                body = (
                    f"检测到长时间闲置（已闲置 {dur} 分钟）且上下文较高{note_zh}，服务端 KV 缓存可能已过期，"
                    "继续发送将触发高额 0% 冷读；建议先 `/compact <下一步>` 压缩后再继续"
                    "（当前为 advise 模式，不拦截发送）"
                )
            return (
                f"> [!WARNING]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已闲置 {dur} 分钟  \n"
                f"> {body}"
            )

        if sub == "handoff":
            head = "Idle Cold-Read Guard (Handoff)" if blocking else "Idle Cold-Read Alert (Handoff)"
            cause = (
                f"at the compaction limit ({compactions} compactions)"
                if at_handoff
                else "with context at the hard ceiling"
            )
            if blocking:
                body = (
                    f"Long idle detected (idle {dur}m) {cause}; the server KV prompt cache may have expired, "
                    f"so sending now would trigger an expensive 0% cold read. This send was paused — prefer a fresh "
                    "`handoff`, or run `/compact <next-step>` then resend"
                )
            else:
                body = (
                    f"Long idle detected (idle {dur}m) {cause}; the server KV prompt cache may have expired, "
                    "so sending now would trigger an expensive 0% cold read — prefer a fresh `handoff` or run "
                    "`/compact <next-step>` (advise mode: not blocking)"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {dur}m · compactions `{compactions}`  \n"
                f"> {body}"
            )
        if blocking:
            head = "Idle Cold-Read Guard"
            body = (
                f"Long idle detected (idle {dur}m) with high context{note_en}; the server KV prompt cache may have expired, "
                "so sending now would trigger an expensive 0% cold read. This send was paused once — run `/compact <next-step>` "
                "to rebuild a small cache, or resend to continue"
            )
        else:
            head = "Idle Cold-Read Alert"
            body = (
                f"Long idle detected (idle {dur}m) with high context{note_en}; the server KV prompt cache may have expired, "
                "so sending now would trigger an expensive 0% cold read — run `/compact <next-step>` now "
                "(advise mode: not blocking)"
            )
        return (
            f"> [!WARNING]\n"
            f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · idle {dur}m  \n"
            f"> {body}"
        )

    if style == "compact":
        if lang == "zh":
            if sub == "handoff":
                if blocking:
                    return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {dur} 分钟 · 闲置冷读保护，已拦截，建议 `handoff`"
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {dur} 分钟 · 闲置冷读提醒（advise，不拦截），建议 `handoff`"
            if blocking:
                return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {dur} 分钟 · 闲置冷读保护，已拦截，建议 `/compact`"
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已闲置 {dur} 分钟 · 闲置冷读提醒，建议立即 `/compact`"

        if sub == "handoff":
            if blocking:
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {dur}m · idle cold-read guard, paused — prefer `handoff`"
            return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {dur}m · idle cold-read alert (advise) — prefer `handoff`"
        if blocking:
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {dur}m · idle cold-read guard, paused — run `/compact`"
        return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · idle {dur}m · idle cold-read alert, run `/compact`"

    # style == "detailed"
    if lang == "zh":
        stats = f"`{used_k} / {cap_k}`（**{pct_i}%**）· 已压缩 `{compactions}` 次"
        if sub == "handoff":
            head = "闲置冷读保护" if blocking else "闲置冷读提醒"
            if blocking:
                action = (
                    "服务端 KV 缓存已可能过期，继续发送将触发高额 0% 冷读，本轮已暂停；"
                    "建议直接 `handoff` 开新对话，或执行 `/compact <下一步指令>` 后重新发送（零 Token 注入）。"
                )
            else:
                action = (
                    "服务端 KV 缓存已可能过期，继续发送将触发高额 0% 冷读；"
                    "建议直接 `handoff` 开新对话，或先执行 `/compact <下一步指令>`（当前为 advise 模式不拦截发送）。"
                )
            return (
                f"**[Compact Guard] 检测到长时间闲置（已闲置 {dur} 分钟），{head}**\n"
                f"- 当前上下文：{stats}\n"
                f"- {action}"
            )
        head = "闲置冷读保护" if blocking else "闲置冷读提醒"
        if blocking:
            action = (
                "服务端 KV 缓存已可能过期，继续发送将触发高额 0% 冷读；本轮发送已暂停一次，"
                "请先执行 `/compact <下一步指令>` 压缩后再继续，或重新发送消息继续（零 Token 注入，不阻断缓存）。"
            )
        else:
            action = (
                "服务端 KV 缓存已可能过期，继续发送将触发高额 0% 冷读；"
                "建议先执行 `/compact <下一步指令>` 压缩后再继续（当前 advise 模式不拦截发送）。"
            )
        return (
            f"**[Compact Guard] 检测到长时间闲置（已闲置 {dur} 分钟）且上下文较高（{head}）**\n"
            f"- 当前上下文：{stats}\n"
            f"- {action}"
        )

    stats = f"`{used_k} / {cap_k}` (**{pct_i}%**) · compactions `{compactions}`"
    if sub == "handoff":
        head = "idle cold-read guard" if blocking else "idle cold-read alert"
        if blocking:
            action = (
                "The server KV prompt cache may have expired and continuing would trigger a costly 0% cold read, "
                "so this send was paused; prefer a fresh `handoff` or run `/compact <next-step>` then resend. *(0 tokens injected.)*"
            )
        else:
            action = (
                "The server KV prompt cache may have expired and continuing would trigger a costly 0% cold read; "
                "prefer a fresh `handoff` or run `/compact <next-step>` (advise mode: not blocking). *(0 tokens injected.)*"
            )
        return (
            f"**[Compact Guard] Long idle detected (idle {dur}m) ({head})**\n"
            f"- Current context: {stats}\n"
            f"- {action}"
        )
    head = "idle cold-read guard" if blocking else "idle cold-read alert"
    if blocking:
        action = (
            "The server KV prompt cache may have expired and continuing would trigger a costly 0% cold read; "
            "this send was paused once — run `/compact <next-step>` to shrink the cache, or resend to continue. *(0 tokens injected.)*"
        )
    else:
        action = (
            "The server KV prompt cache may have expired and continuing would trigger a costly 0% cold read; "
            "run `/compact <next-step>` now to shrink the cache (advise mode: not blocking). *(0 tokens injected.)*"
        )
    return (
        f"**[Compact Guard] Long idle detected (idle {dur}m) with high context ({head})**\n"
        f"- Current context: {stats}\n"
        f"- {action}"
    )


def build_idle_cold_block_message(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    idle_minutes: float,
    *,
    at_handoff: Optional[bool] = None,
) -> str:
    used_k = _fmt_k(int(metrics.get("totalInput", 0)))
    cap_k = f"{int(metrics.get('ctxCap', DEFAULT_CTX_CAP)) // 1000}k"
    pct_i = int(round(pct))
    dur = _fmt_idle_minutes(idle_minutes)
    sub = (
        "handoff"
        if (at_handoff if at_handoff is not None else _idle_cold_subtier(tier) == "handoff")
        else "high"
    )
    if lang == "zh":
        cause = "且已达压缩上限" if sub == "handoff" else "且当前上下文较高"
        tail = "建议直接 `handoff` 开新对话，或输入 `/compact <下一步>`" if sub == "handoff" else "建议先输入 `/compact <下一步>`"
        return (
            f"[Compact Guard 闲置冷读保护] 检测到长时间闲置（已闲置 {dur} 分钟），{cause}"
            f"（{used_k} / {cap_k}，{pct_i}%）。为避免高额冷读消耗，本轮已拦截发送——"
            f"{tail}；若仍需直接继续，重新发送消息即可自动放行。"
        )
    cause = "at the compaction limit" if sub == "handoff" else "with high context"
    tail = (
        "prefer a fresh `handoff` or run `/compact <next-step>`"
        if sub == "handoff"
        else "run `/compact <next-step>`"
    )
    return (
        f"[Compact Guard Idle Cold-Read Guard] Long idle detected (idle {dur}m) {cause} "
        f"({used_k} / {cap_k}, {pct_i}%). Paused this send to avoid a costly 0% cold read — "
        f"{tail}, or resend your message to continue."
    )


def build_model_switch_notice(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    *,
    from_model: Optional[str] = None,
    to_model: Optional[str] = None,
    mode: Optional[str] = None,
    at_handoff: Optional[bool] = None,
) -> str:
    style = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    if style == "off":
        return ""
    ctx_cap = max(1, int(metrics.get("ctxCap", DEFAULT_CTX_CAP)))
    used_k = _fmt_k(int(metrics.get("totalInput", 0)))
    cap_k = f"{ctx_cap // 1000}k"
    compactions = int(metrics.get("compactionCount", 0))
    pct_i = int(round(pct))
    bar = render_progress_bar(pct, width=10)
    eff_mode = _coerce_model_switch_mode(
        mode if mode is not None else cfg.get("modelSwitchGuard", "guard"), "guard"
    )
    blocking = eff_mode == "guard"
    sub = (
        "handoff"
        if (at_handoff is True or str(tier or "").strip().lower() == "handoff")
        else "high"
    )
    src_raw = from_model if from_model is not None else metrics.get("fromModel")
    dst_raw = to_model if to_model is not None else metrics.get("toModel")
    route = f"{format_model_display(src_raw)} → {format_model_display(dst_raw)}"
    ms_raw = cfg.get("modelSwitchThreshold", "35%")
    ms_tok = parse_threshold(ms_raw, ctx_cap)
    ms_lbl = format_threshold_label(ms_raw, ms_tok, ctx_cap)
    note_zh = f"（≥ `{ms_lbl}`）" if ms_tok is not None else ""
    note_en = f" (`≥ {ms_lbl}`)" if ms_tok is not None else ""

    if style == "card":
        if lang == "zh":
            if sub == "handoff":
                head = "换模型冷读保护（建议交接）" if blocking else "换模型冷读提醒（建议交接）"
                cause = (
                    f"且已达压缩上限（已压 `{compactions}` 次）"
                    if at_handoff
                    else "且上下文已达硬上限"
                )
                if blocking:
                    body = (
                        f"检测到模型切换（{route}）{cause}，继续发送将触发高额 0% 冷读；"
                        "本轮已暂停发送，建议直接 `handoff` 开新对话，或先 `/compact <下一步>` 后重新发送"
                    )
                else:
                    body = (
                        f"检测到模型切换（{route}）{cause}，继续发送将触发高额 0% 冷读；"
                        "建议直接 `handoff` 开新对话，或先 `/compact <下一步>`（当前为 advise 模式，不拦截发送）"
                    )
                return (
                    f"> [!WARNING]\n"
                    f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {route} · 已压 `{compactions}` 次  \n"
                    f"> {body}"
                )
            head = "换模型冷读保护" if blocking else "换模型冷读提醒"
            if blocking:
                body = (
                    f"检测到模型切换（{route}）且上下文较高{note_zh}，继续发送将触发高额 0% 冷读；"
                    "本轮已暂停发送，建议直接 `handoff` 开新对话或先 `/compact <下一步>`；重新发送即可继续"
                )
            else:
                body = (
                    f"检测到模型切换（{route}）且上下文较高{note_zh}，继续发送将触发高额 0% 冷读；"
                    "建议直接 `handoff` 开新对话或先 `/compact <下一步>`（当前为 advise 模式，不拦截发送）"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {route} · 已压 `{compactions}` 次  \n"
                f"> {body}"
            )

        if sub == "handoff":
            head = (
                "Model-Switch Cold-Read Guard (Handoff)"
                if blocking
                else "Model-Switch Cold-Read Alert (Handoff)"
            )
            cause = (
                f"at the compaction limit ({compactions} compactions)"
                if at_handoff
                else "with context at the hard ceiling"
            )
            if blocking:
                body = (
                    f"Model switch detected ({route}) {cause}; continuing would trigger an expensive 0% cold read. "
                    "This send was paused — prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` then resend"
                )
            else:
                body = (
                    f"Model switch detected ({route}) {cause}; continuing would trigger an expensive 0% cold read — "
                    "prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` (advise mode: not blocking)"
                )
            return (
                f"> [!WARNING]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {route} · compactions `{compactions}`  \n"
                f"> {body}"
            )
        head = "Model-Switch Cold-Read Guard" if blocking else "Model-Switch Cold-Read Alert"
        if blocking:
            body = (
                f"Model switch detected ({route}) with high context{note_en}; continuing would trigger an expensive 0% cold read. "
                "This send was paused once — prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` first, or resend to continue"
            )
        else:
            body = (
                f"Model switch detected ({route}) with high context{note_en}; continuing would trigger an expensive 0% cold read — "
                "prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` first (advise mode: not blocking)"
            )
        return (
            f"> [!IMPORTANT]\n"
            f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · {route} · compactions `{compactions}`  \n"
            f"> {body}"
        )

    if style == "compact":
        if lang == "zh":
            if sub == "handoff":
                if blocking:
                    return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · 换模型冷读保护（0% 冷读），已拦截，建议 `handoff`"
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · 换模型冷读提醒（advise，不拦截，0% 冷读），建议 `handoff`"
            if blocking:
                return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · 换模型冷读保护（0% 冷读），已拦截，建议 `handoff` 或 `/compact`"
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · 换模型冷读提醒（advise，不拦截，0% 冷读），建议 `/compact`"

        if sub == "handoff":
            if blocking:
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · model switch cold-read guard (0% cold read), paused — prefer `handoff`"
            return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · model switch cold-read alert (advise, 0% cold read) — prefer `handoff`"
        if blocking:
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · model switch cold-read guard (0% cold read), paused — prefer `handoff` or `/compact`"
        return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {route} · model switch cold-read alert (advise, 0% cold read) — run `/compact`"

    # style == "detailed"
    if lang == "zh":
        stats = f"`{used_k} / {cap_k}`（**{pct_i}%**）· 已压缩 `{compactions}` 次 · 路线 {route}"
        if sub == "handoff":
            head = "换模型冷读保护" if blocking else "换模型冷读提醒"
            cause = "且已达压缩上限" if at_handoff else "且上下文已达硬上限"
            if blocking:
                action = (
                    "切换模型后原有缓存失效，继续发送将触发高额 0% 冷读，本轮已暂停；"
                    "建议直接 `handoff` 开新对话，或执行 `/compact <下一步指令>` 后重新发送（零 Token 注入）。"
                )
            else:
                action = (
                    "切换模型后原有缓存失效，继续发送将触发高额 0% 冷读；"
                    "建议直接 `handoff` 开新对话，或先执行 `/compact <下一步指令>`（当前为 advise 模式不拦截发送）。"
                )
            return (
                f"**[Compact Guard] 检测到模型切换（{route}），{cause}（{head}）**\n"
                f"- 当前上下文：{stats}\n"
                f"- {action}"
            )
        head = "换模型冷读保护" if blocking else "换模型冷读提醒"
        thr_suffix = f"，阈值 `{ms_lbl}`" if ms_tok is not None else ""
        if blocking:
            action = (
                "切换模型后原有缓存失效，继续发送将触发高额 0% 冷读；本轮发送已暂停一次，"
                "建议直接 `handoff` 开新对话或先执行 `/compact <下一步指令>`，也可重新发送消息继续（零 Token 注入）。"
            )
        else:
            action = (
                "切换模型后原有缓存失效，继续发送将触发高额 0% 冷读；"
                "建议直接 `handoff` 开新对话或先执行 `/compact <下一步指令>`（当前 advise 模式不拦截发送）。"
            )
        return (
            f"**[Compact Guard] 检测到模型切换（{route}）且上下文较高（{head}{thr_suffix}）**\n"
            f"- 当前上下文：{stats}\n"
            f"- {action}"
        )

    stats = f"`{used_k} / {cap_k}` (**{pct_i}%**) · compactions `{compactions}` · route {route}"
    if sub == "handoff":
        head = "model-switch cold-read guard" if blocking else "model-switch cold-read alert"
        cause = "at compaction limit" if at_handoff else "at hard ceiling"
        if blocking:
            action = (
                "Switching models invalidates the warm KV cache and continuing would trigger a costly 0% cold read, "
                "so this send was paused; prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` then resend. *(0 tokens injected.)*"
            )
        else:
            action = (
                "Switching models invalidates the warm KV cache and continuing would trigger a costly 0% cold read; "
                "prefer a fresh `handoff` into a new chat, or run `/compact <next-step>` (advise mode: not blocking). *(0 tokens injected.)*"
            )
        return (
            f"**[Compact Guard] Model switch detected {cause} ({head})**\n"
            f"- Current context: {stats}\n"
            f"- {action}"
        )
    head = "model-switch cold-read guard" if blocking else "model-switch cold-read alert"
    thr_suffix = f", `≥ {ms_lbl}`" if ms_tok is not None else ""
    if blocking:
        action = (
            "Switching models invalidates the warm KV cache and continuing would trigger a costly 0% cold read; "
            "this send was paused once — prefer a fresh `handoff` into a new chat or run `/compact <next-step>` first, or resend your message to continue. *(0 tokens injected.)*"
        )
    else:
        action = (
            "Switching models invalidates the warm KV cache and continuing would trigger a costly 0% cold read; "
            "prefer a fresh `handoff` into a new chat or run `/compact <next-step>` first (advise mode: not blocking). *(0 tokens injected.)*"
        )
    return (
        f"**[Compact Guard] Model switch detected with high context ({head}{thr_suffix})**\n"
        f"- Current context: {stats}\n"
        f"- {action}"
    )


def build_model_switch_block_message(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    *,
    from_model: Optional[str] = None,
    to_model: Optional[str] = None,
    at_handoff: Optional[bool] = None,
) -> str:
    used_k = _fmt_k(int(metrics.get("totalInput", 0)))
    cap_k = f"{int(metrics.get('ctxCap', DEFAULT_CTX_CAP)) // 1000}k"
    pct_i = int(round(pct))
    sub = (
        "handoff"
        if (at_handoff is True or str(tier or "").strip().lower() == "handoff")
        else "high"
    )
    src_raw = from_model if from_model is not None else metrics.get("fromModel")
    dst_raw = to_model if to_model is not None else metrics.get("toModel")
    route = f"{format_model_display(src_raw)} → {format_model_display(dst_raw)}"
    if lang == "zh":
        cause = "且当前已达压缩上限" if sub == "handoff" else "且当前上下文较高"
        return (
            f"[Compact Guard 换模型冷读保护] 检测到模型切换（{route}），{cause}"
            f"（{used_k} / {cap_k}，{pct_i}%）。切换模型将触发高额 0% 冷读，本轮已拦截发送——"
            "建议直接 `handoff` 开新对话，或先输入 `/compact <下一步>`；若仍需直接继续，重新发送消息即可自动放行。"
        )
    cause = "at the compaction limit" if sub == "handoff" else "with high context"
    return (
        f"[Compact Guard Model-Switch Cold-Read Guard] Model switch detected ({route}) {cause} "
        f"({used_k} / {cap_k}, {pct_i}%). Paused this send to avoid a costly 0% cold read — "
        "prefer a fresh `handoff` into a new chat or run `/compact <next-step>` first, or resend your message to continue."
    )


def _build_account_switch_markdown(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    resolved: Dict[str, Optional[int]],
    style: str,
) -> str:
    sub = _account_switch_subtier(tier)
    ctx_cap = int(metrics["ctxCap"])
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{ctx_cap // 1000}k"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))
    bar = render_progress_bar(pct, width=10)
    guard_tok = resolved.get("accountSwitchThreshold")
    guard_lbl = format_threshold_label(
        cfg.get("accountSwitchThreshold", "40%"),
        guard_tok,
        ctx_cap,
    )
    mode = _coerce_account_switch_mode(cfg.get("accountSwitchGuard", "guard"), "guard")
    blocking = mode == "guard" and sub != "low"
    at_comp_limit = _account_switch_at_compaction_limit(metrics, cfg)
    guard_note_zh = f"（`≥ {guard_lbl}`）" if guard_tok is not None else ""
    guard_note_en = f" (`≥ {guard_lbl}`)" if guard_tok is not None else ""
    low_note_zh = f"（低于 `{guard_lbl}`）" if guard_tok is not None else ""
    low_note_en = f" (below `{guard_lbl}`)" if guard_tok is not None else ""

    if style == "card":
        if lang == "zh":
            if sub == "handoff":
                head = "换号冷读保护（建议交接）" if blocking else "换号冷读提醒（建议交接）"
                cause = (
                    f"且已达压缩上限（已压 `{compactions}` 次）"
                    if at_comp_limit
                    else "且上下文已达硬上限"
                )
                if blocking:
                    body = (
                        f"检测到 Google 账号切换（刚换号）{cause}，本轮已暂停以避免高额冷读；"
                        "建议直接 `handoff` 开新对话，或 `/compact <下一步>` 后重新发送"
                    )
                else:
                    body = (
                        f"检测到 Google 账号切换（刚换号）{cause}，冷读代价较高；"
                        "建议直接 `handoff` 开新对话，或先输入 `/compact <下一步>`（当前为 advise 模式，不拦截发送）"
                    )
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                    f"> {body}"
                )
            if sub == "high":
                if blocking:
                    body = (
                        f"检测到 Google 账号切换（刚换号）且上下文较高{guard_note_zh}，已暂停本轮发送以避免高额冷读；"
                        "建议先输入 `/compact <下一步>`，重新发送即可继续"
                    )
                    head = "换号冷读保护"
                else:
                    body = (
                        f"检测到 Google 账号切换（刚换号）且上下文较高{guard_note_zh}，冷读代价较高；"
                        "强烈建议先输入 `/compact <下一步>`（当前为 advise 模式，不拦截发送）"
                    )
                    head = "换号冷读提醒"
                return (
                    f"> [!WARNING]\n"
                    f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                    f"> {body}"
                )
            return (
                f"> [!NOTE]\n"
                f"> **Compact Guard · 换号冷读提醒** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                f"> 检测到 Google 账号切换（刚换号），当前上下文较低{low_note_zh}，可继续；若即将停顿建议 `/compact <下一步>`"
            )

        if sub == "handoff":
            head = (
                "Account Switch Cold-Read Guard (Handoff)"
                if blocking
                else "Account Switch Cold-Read Alert (Handoff)"
            )
            cause = (
                f"at the compaction limit ({compactions} compactions)"
                if at_comp_limit
                else "with context at the hard ceiling"
            )
            if blocking:
                body = (
                    f"A recent Google account switch was detected {cause} and this send was paused to avoid a costly cold read; "
                    "prefer a fresh `handoff` or run `/compact <next-step>` then resend"
                )
            else:
                body = (
                    f"A recent Google account switch was detected {cause}; cold cache reads are expensive — "
                    "prefer a fresh `handoff` or run `/compact <next-step>` (advise mode: not blocking)"
                )
            return (
                f"> [!IMPORTANT]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · compactions `{compactions}`  \n"
                f"> {body}"
            )
        if sub == "high":
            if blocking:
                body = (
                    f"A recent Google account switch was detected with high context{guard_note_en}; this send was paused once to avoid a costly cold read — "
                    "run `/compact <next-step>`, or resend to continue"
                )
                head = "Account Switch Cold-Read Guard"
            else:
                body = (
                    f"A recent Google account switch was detected with high context{guard_note_en}; cold cache reads are expensive — "
                    "run `/compact <next-step>` (advise mode: not blocking)"
                )
                head = "Account Switch Cold-Read Alert"
            return (
                f"> [!WARNING]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · compactions `{compactions}`  \n"
                f"> {body}"
            )
        return (
            f"> [!NOTE]\n"
            f"> **Compact Guard · Account Switch Notice** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · compactions `{compactions}`  \n"
            f"> A recent Google account switch was detected with low context{low_note_en}; you can continue — consider `/compact <next-step>` before pauses"
        )

    if style == "compact":
        if lang == "zh":
            if sub == "handoff":
                if blocking:
                    return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 换号冷读保护，已拦截，建议 `handoff`"
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 换号冷读提醒（advise，不拦截），建议 `handoff`"
            if sub == "high":
                action = "换号冷读保护，已拦截，建议 `/compact`" if blocking else "换号冷读提醒，建议立即 `/compact`"
                return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {action}"
            return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 换号冷读提醒，可继续"

        if sub == "handoff":
            if blocking:
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · account switch cold-read guard, paused — prefer `handoff`"
            return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · account switch alert (advise) — prefer `handoff`"
        if sub == "high":
            action = (
                "account switch cold-read guard, paused — run `/compact`"
                if blocking
                else "account switch alert, run `/compact`"
            )
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {action}"
        return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · account switch notice, safe to continue"

    # style == "detailed"
    if lang == "zh":
        stats = f"`{used_k} / {cap_k}`（**{pct_i}%**）· 已压缩 `{compactions}` 次"
        if sub == "handoff":
            head = "换号冷读保护" if blocking else "换号冷读提醒"
            cause = "且已达压缩上限" if at_comp_limit else "且上下文已达硬上限"
            if blocking:
                action = "换号后的高上下文冷读代价昂贵，本轮已暂停；建议直接 `handoff` 开新对话，或执行 `/compact <下一步指令>` 后重新发送。"
            else:
                action = "换号后的高上下文冷读代价较高；建议直接 `handoff` 开新对话，或先执行 `/compact <下一步指令>`（当前为 advise 模式不拦截发送）。"
            return (
                f"**[Compact Guard] 检测到 Google 账号切换（刚换号），{cause}（{head}）**\n"
                f"- 当前上下文：{stats}\n"
                f"- {action}"
            )
        if sub == "high":
            guard_suffix = f"，阈值 `{guard_lbl}`" if guard_tok is not None else ""
            if blocking:
                return (
                    f"**[Compact Guard] 检测到 Google 账号切换（刚换号）且上下文较高（换号冷读保护{guard_suffix}）**\n"
                    f"- 当前上下文：{stats}\n"
                    f"- 本轮发送已暂停一次以避免高额冷读；请先执行 `/compact <下一步指令>`，或重新发送消息继续（零 Token 注入）。"
                )
            return (
                f"**[Compact Guard] 检测到 Google 账号切换（刚换号）且上下文较高（换号冷读提醒{guard_suffix}）**\n"
                f"- 当前上下文：{stats}\n"
                f"- 换号后的高上下文冷读代价较高；建议先执行 `/compact <下一步指令>`（当前 advise 模式不拦截发送）。"
            )
        if guard_tok is not None:
            low_line = f"当前上下文低于换号保护阈值 `{guard_lbl}`，可继续；若即将停顿建议 `/compact <下一步指令>`（零 Token 注入）。"
        else:
            low_line = f"当前上下文较低，可继续；若即将停顿建议 `/compact <下一步指令>`（零 Token 注入）。"
        return (
            f"**[Compact Guard] 检测到 Google 账号切换（刚换号）（上下文较低）**\n"
            f"- 当前上下文：{stats}\n"
            f"- {low_line}"
        )

    stats = f"`{used_k} / {cap_k}` (**{pct_i}%**) · compactions `{compactions}`"
    if sub == "handoff":
        head = "cold-read guard" if blocking else "cold-read alert"
        cause = "at compaction limit" if at_comp_limit else "at hard ceiling"
        if blocking:
            action = "Cold reads after an account switch are expensive, so this send was paused; prefer a fresh `handoff` or run `/compact <next-step>` then resend. *(0 tokens injected.)*"
        else:
            action = "Cold reads after an account switch are expensive; prefer a fresh `handoff` or run `/compact <next-step>` (advise mode: not blocking). *(0 tokens injected.)*"
        return (
            f"**[Compact Guard] Account switch detected {cause} ({head})**\n"
            f"- Current context: {stats}\n"
            f"- {action}"
        )
    if sub == "high":
        guard_suffix = f", `≥ {guard_lbl}`" if guard_tok is not None else ""
        if blocking:
            return (
                f"**[Compact Guard] Account switch detected with high context (cold-read guard{guard_suffix})**\n"
                f"- Current context: {stats}\n"
                f"- This send was paused once to avoid a costly cold read; run `/compact <next-step>`, or resend your message to continue. *(0 tokens injected.)*"
            )
        return (
            f"**[Compact Guard] Account switch detected with high context (cold-read alert{guard_suffix})**\n"
            f"- Current context: {stats}\n"
            f"- High-context cold cache reads after an account switch are expensive; run `/compact <next-step>` now (advise mode: not blocking). *(0 tokens injected.)*"
        )
    if guard_tok is not None:
        low_line = f"Context is below the account-switch guard threshold (`{guard_lbl}`), so you can continue; consider `/compact <next-step>` before any pause. *(0 tokens injected.)*"
    else:
        low_line = "Context is low, so you can continue; consider `/compact <next-step>` before any pause. *(0 tokens injected.)*"
    return (
        f"**[Compact Guard] Account switch detected (low context)**\n"
        f"- Current context: {stats}\n"
        f"- {low_line}"
    )


def build_notice_markdown(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    resolved: Dict[str, Optional[int]],
) -> str:
    style = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    if style == "off":
        return ""
    if _is_account_switch_tier(tier):
        return _build_account_switch_markdown(tier, metrics, pct, lang, cfg, resolved, style)
    if _is_idle_cold_tier(tier):
        return build_idle_cold_read_notice(
            tier,
            metrics,
            pct,
            lang,
            cfg,
            resolved,
            at_handoff=_account_switch_at_compaction_limit(metrics, cfg),
        )

    ctx_cap = int(metrics["ctxCap"])
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{ctx_cap // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))
    max_comp = int(cfg["maxCompactionsBeforeHandoff"])
    bar = render_progress_bar(pct, width=10)
    sweet_lbl = format_threshold_label(cfg["sweetSpot"], resolved["sweetSpot"], ctx_cap)
    hard_lbl = format_threshold_label(cfg["hardCeiling"], resolved["hardCeiling"], ctx_cap)
    cold_lbl = format_threshold_label(
        cfg.get("coldMissMinTokens"), resolved.get("coldMissMinTokens"), ctx_cap
    )
    max_hit_val = cfg.get("coldMissMaxHitPct", 20)
    max_hit_lbl = f"{float(max_hit_val):g}%"
    over_max_comp = max_comp > 0 and compactions >= max_comp

    if style == "card":
        if lang == "zh":
            if tier == "handoff":
                return (
                    f"> [!IMPORTANT]\n"
                    f"> **Compact Guard · 建议交接** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                    f"> 已达 `{max_comp}` 次压缩上限，摘要底座偏厚，建议本里程碑后 `handoff` 开新对话"
                )
            if tier == "hard_ceiling":
                extra_concise = (
                    f"已压 `{compactions}` 次，建议直接 `handoff` 开新对话"
                    if over_max_comp
                    else "建议本轮后立即 `/compact <下一步>`"
                )
                return (
                    f"> [!WARNING]\n"
                    f"> **Compact Guard · 硬上限** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 命中 `{hit}` · 已压 `{compactions}` 次  \n"
                    f"> 已触及硬上限（`{hard_lbl}`），{extra_concise}"
                )
            if tier == "cold_miss":
                return (
                    f"> [!NOTE]\n"
                    f"> **Compact Guard · 冷缓存提醒** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 命中 `{hit}`  \n"
                    f"> 高上下文冷读开销较大；若将停顿 `5–10+` 分钟或换号，建议先 `/compact <下一步>`"
                )
            return (
                f"> [!TIP]\n"
                f"> **Compact Guard · 甜品区** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 命中 `{hit}` · 已压 `{compactions}` 次  \n"
                f"> 建议节点完成后 `/compact <下一步>`（长停顿或换号前最省额度 · `0` Token 注入）"
            )

        if tier == "handoff":
            return (
                f"> [!IMPORTANT]\n"
                f"> **Compact Guard · Handoff Recommended** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · compactions `{compactions}`  \n"
                f"> Reached `{max_comp}`-compaction limit; prefer a fresh `handoff` + new conversation after this milestone"
            )
        if tier == "hard_ceiling":
            extra_concise = (
                f"`{compactions}` compactions so far, consider a fresh `handoff`"
                if over_max_comp
                else "run `/compact <next-step>` after this turn"
            )
            return (
                f"> [!WARNING]\n"
                f"> **Compact Guard · Hard Ceiling** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · hit `{hit}` · compactions `{compactions}`  \n"
                f"> Reached hard ceiling (`{hard_lbl}`), {extra_concise}"
            )
        if tier == "cold_miss":
            return (
                f"> [!NOTE]\n"
                f"> **Compact Guard · Cold Cache Miss** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · hit `{hit}`  \n"
                f"> High-context cold read is costly; run `/compact <next-step>` before any `5–10+ min` pause or account switch"
            )
        return (
            f"> [!TIP]\n"
            f"> **Compact Guard · Sweet Spot** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · hit `{hit}` · compactions `{compactions}`  \n"
            f"> Run `/compact <next-step>` at your next milestone (saves most before pauses/switches · `0` tokens injected)"
        )

    if style == "compact":
        if lang == "zh":
            if tier == "handoff":
                return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已压 `{compactions}` 次，建议 `handoff`"
            if tier == "hard_ceiling":
                action = "硬上限，建议 `handoff`" if over_max_comp else "硬上限，建议立即 `/compact`"
                return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {action}"
            if tier == "cold_miss":
                return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 命中 `{hit}`，停顿前建议 `/compact`"
            return f"> 🟢 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 建议 `/compact`"

        if tier == "handoff":
            return f"> 🟣 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{compactions}` compactions, prefer `handoff`"
        if tier == "hard_ceiling":
            action = "ceiling, consider `handoff`" if over_max_comp else "ceiling, run `/compact`"
            return f"> 🟠 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · {action}"
        if tier == "cold_miss":
            return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · hit `{hit}`, `/compact` before pauses"
        return f"> 🟢 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · consider `/compact`"

    # style == "detailed"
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
                if over_max_comp
                else "（建议本轮后立即 `/compact <下一步指令>`）"
            )
            return (
                f"**[Compact Guard] 上下文已触及硬上限阈值（`{hard_lbl}`）** {extra}\n"
                f"- 当前上下文：{stats}\n"
                f"- 超过硬上限后长停顿/缓存未命中代价显著放大；若接下来需要等外部审核或切换账号，请先执行 `/compact`。"
            )
        if tier == "cold_miss":
            return (
                f"**[Compact Guard] 检测到高上下文冷缓存未命中（`≥ {cold_lbl}` 且命中率 `< {max_hit_lbl}`）**\n"
                f"- 当前上下文：{stats}\n"
                f"- 长时间停顿、缓存 TTL 过期或切换账号会导致高上下文全量重算；若即将暂停 `5–10+` 分钟或切换账号，建议先执行 `/compact <下一步指令>`。（零 Token 注入，不影响模型缓存）"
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
            if over_max_comp
            else "(run `/compact <next-step>` after this turn)"
        )
        return (
            f"**[Compact Guard] Context reached hard ceiling (`{hard_lbl}`)** {extra}\n"
            f"- Current context: {stats}\n"
            f"- Cache misses and idle TTL drops get expensive past your ceiling. Compact now if an external wait or account switch is coming."
        )
    if tier == "cold_miss":
        return (
            f"**[Compact Guard] High-context cold cache miss detected (`≥ {cold_lbl}` with hit `< {max_hit_lbl}`)**\n"
            f"- Current context: {stats}\n"
            f"- Idle TTL expiry or account switches trigger expensive full-prompt recomputation at high context. Run `/compact <next-step>` before any `5–10+ min` pause or account switch. *(0 tokens injected into model context.)*"
        )
    return (
        f"**[Compact Guard] Context entered your `/compact` sweet spot (`{sweet_lbl}`)**\n"
        f"- Current context: {stats}\n"
        f"- Run `/compact <next-step>` at your next natural milestone — or before any `5–10+ min` pause to avoid cold-cache penalties. *(0 tokens injected into model context.)*"
    )


def build_armed_handoff_notice(
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    *,
    mode: str = "auto",
    trigger_tokens: Optional[int] = None,
    trigger_pct: Optional[float] = None,
) -> str:
    """Calm informational note when the sibling auto-compact handoff is armed."""
    style = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    if style == "off":
        return ""
    ctx_cap = max(1, int(metrics.get("ctxCap", DEFAULT_CTX_CAP)))
    used_k = _fmt_k(int(metrics.get("totalInput", 0)))
    cap_k = f"{ctx_cap // 1000}k"
    compactions = int(metrics.get("compactionCount", 0))
    pct_i = int(round(pct))
    bar = render_progress_bar(pct, width=10)
    eff_mode = "ask" if str(mode or "").strip().lower() == "ask" else "auto"
    trigger_k = ""
    if trigger_tokens is not None and int(trigger_tokens) > 0:
        tok = int(trigger_tokens)
        trigger_k = (
            f"{tok / 1000.0:.0f}k" if tok % 1000 == 0 else f"{tok / 1000.0:.1f}k"
        )
    trig_parts: List[str] = []
    if trigger_pct is not None:
        trig_parts.append(f"`{int(round(float(trigger_pct)))}%`")
    if trigger_k:
        trig_parts.append(f"`{trigger_k}`")
    trig_label = " / ".join(trig_parts)
    trig_zh = f"（触发阈值 {trig_label}）" if trig_label else ""
    trig_en = f" (trigger {trig_label})" if trig_label else ""
    detail_zh = f"，触发阈值 {trig_label}" if trig_label else ""
    detail_en = f", trigger {trig_label}" if trig_label else ""

    if style == "card":
        if lang == "zh":
            if eff_mode == "ask":
                head = "交接草案已就绪"
                body = (
                    f"Auto Compact 已进入交接草案模式{trig_zh}，将在回合结束生成交接文档并请你确认；"
                    "本插件不再重复手动 `handoff` 提醒"
                )
            else:
                head = "自动交接已就绪"
                body = (
                    f"Auto Compact 已进入自动交接模式{trig_zh}，将在回合结束自动生成交接文档并新开会话；"
                    "本插件不再重复手动 `handoff` 提醒"
                )
            return (
                f"> [!NOTE]\n"
                f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · 已压 `{compactions}` 次  \n"
                f"> {body}"
            )
        if eff_mode == "ask":
            head = "Handoff Draft Armed"
            body = (
                f"Auto Compact is in handoff-draft mode{trig_en}; it will prepare a handoff draft "
                "for your confirmation at turn end. This plugin will not repeat a manual handoff reminder"
            )
        else:
            head = "Auto-Handoff Armed"
            body = (
                f"Auto Compact is in auto-handoff mode{trig_en}; it will write the handoff and "
                "open a fresh session at turn end. This plugin will not repeat a manual handoff reminder"
            )
        return (
            f"> [!NOTE]\n"
            f"> **Compact Guard · {head}** · `{bar}` **{pct_i}%** (`{used_k} / {cap_k}`) · compactions `{compactions}`  \n"
            f"> {body}"
        )

    if style == "compact":
        if lang == "zh":
            tail = (
                "自动交接已就绪，由 Auto Compact 处理"
                if eff_mode == "auto"
                else "交接草案已就绪，由 Auto Compact 处理"
            )
            if trig_label:
                tail = f"{tail}（达 {trig_label} 触发）"
            return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · 已压 `{compactions}` 次 · {tail}"
        tail = (
            "auto-handoff armed, handled by Auto Compact"
            if eff_mode == "auto"
            else "handoff draft armed, handled by Auto Compact"
        )
        if trig_label:
            tail = f"{tail} (fires at {trig_label})"
        return f"> 🔵 **Compact Guard** · `{bar}` **{pct_i}%** (`{used_k}/{cap_k}`) · `{compactions}` compactions · {tail}"

    if lang == "zh":
        head = "自动交接已就绪" if eff_mode == "auto" else "交接草案已就绪"
        return (
            f"**[Compact Guard] {head}（Auto Compact `{eff_mode}` 模式{detail_zh}）**\n"
            f"- 当前上下文：`{used_k} / {cap_k}`（**{pct_i}%**）· 已压缩 `{compactions}` 次\n"
            "- Auto Compact 已接管本次交接，本插件不再重复手动 `handoff` 提醒。"
        )
    head = "auto-handoff armed" if eff_mode == "auto" else "handoff draft armed"
    return (
        f"**[Compact Guard] {head} (Auto Compact `{eff_mode}` mode{detail_en})**\n"
        f"- Current context: `{used_k} / {cap_k}` (**{pct_i}%**) · compactions `{compactions}`\n"
        "- Auto Compact owns this handoff; this plugin will not repeat a manual handoff reminder."
    )


# ---------------------------------------------------------------------------
# Optional detached native desktop toast notifications (100% stdlib, fail-open)
# ---------------------------------------------------------------------------

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_single_line(text: str) -> str:
    cleaned = _CONTROL_CHAR_RE.sub(" ", str(text))
    return " ".join(cleaned.split())


def _build_windows_toast_command(title: str = "", body: str = "") -> List[str]:
    app_id = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$title = [System.Security.SecurityElement]::Escape([string]$env:CG_TOAST_TITLE); "
        "$body = [System.Security.SecurityElement]::Escape([string]$env:CG_TOAST_BODY); "
        "$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">' + $title + '</text><text id=\"2\">' + $body + '</text></binding></visual></toast>'); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app_id}').Show($toast)"
    )
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        ps_script,
    ]


def _build_macos_toast_command(title: str, body: str) -> List[str]:
    return [
        "osascript",
        "-e",
        "on run argv",
        "-e",
        "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e",
        "end run",
        "--",
        _sanitize_single_line(title),
        _sanitize_single_line(body),
    ]


def build_toast_content(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
    *,
    idle_minutes: Optional[float] = None,
    mode: Optional[str] = None,
    at_handoff: Optional[bool] = None,
) -> Tuple[str, str]:
    ctx_cap = int(metrics["ctxCap"])
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{ctx_cap // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))
    max_comp = int(cfg.get("maxCompactionsBeforeHandoff", 4))
    over_max_comp = max_comp > 0 and compactions >= max_comp

    if tier == "hard_brake":
        if lang == "zh":
            return (
                f"Compact Guard · 硬刹车 ({pct_i}%)",
                f"{used_k} / {cap_k} · 已拦截本轮发送，建议立即 /compact 或重新发送",
            )
        return (
            f"Compact Guard · Hard Brake ({pct_i}%)",
            f"{used_k} / {cap_k} · paused once · run /compact or resend",
        )

    if _is_idle_cold_tier(tier):
        sub = (
            "handoff"
            if (
                at_handoff
                if at_handoff is not None
                else _idle_cold_subtier(tier) == "handoff"
            )
            else "high"
        )
        eff_mode = _coerce_idle_cold_read_mode(
            mode if mode is not None else cfg.get("idleColdReadMode", "advise"), "advise"
        )
        blocking = eff_mode == "guard"
        if idle_minutes is None:
            try:
                idle_val = float(cfg.get("idleColdReadMinutes", 0) or 0)
            except (TypeError, ValueError):
                idle_val = 0.0
        else:
            try:
                idle_val = float(idle_minutes)
            except (TypeError, ValueError):
                idle_val = 0.0
        dur = _fmt_idle_minutes(idle_val)
        if lang == "zh":
            if sub == "handoff":
                head = "闲置冷读保护（建议交接）" if blocking else "闲置冷读提醒（建议交接）"
                action = (
                    "已拦截 · 建议 handoff 或 /compact 后重发"
                    if blocking
                    else "建议 handoff 或先执行 /compact"
                )
                return (
                    f"Compact Guard · {head} ({pct_i}%)",
                    f"{used_k} / {cap_k} · 已闲置 {dur} 分钟 · {action}",
                )
            title = (
                "Compact Guard · 闲置冷读保护"
                if blocking
                else "Compact Guard · 闲置冷读提醒"
            )
            action = "已拦截 · 建议 /compact 后重发" if blocking else "建议立即 /compact"
            return (
                f"{title} ({pct_i}%)",
                f"{used_k} / {cap_k} · 已闲置 {dur} 分钟 · {action}",
            )
        if sub == "handoff":
            head = (
                "Idle Cold-Read Guard (Handoff)"
                if blocking
                else "Idle Cold-Read Alert (Handoff)"
            )
            action = (
                "paused · prefer handoff or /compact then resend"
                if blocking
                else "prefer handoff or run /compact"
            )
            return (
                f"Compact Guard · {head} ({pct_i}%)",
                f"{used_k} / {cap_k} · idle {dur}m · {action}",
            )
        title = (
            "Compact Guard · Idle Cold-Read Guard"
            if blocking
            else "Compact Guard · Idle Cold-Read Alert"
        )
        action = "paused · run /compact then resend" if blocking else "run /compact now"
        return (
            f"{title} ({pct_i}%)",
            f"{used_k} / {cap_k} · idle {dur}m · {action}",
        )

    if _is_account_switch_tier(tier):
        sub = _account_switch_subtier(tier)
        mode = _coerce_account_switch_mode(cfg.get("accountSwitchGuard", "guard"), "guard")
        blocking = mode == "guard" and sub != "low"
        at_comp_limit = _account_switch_at_compaction_limit(metrics, cfg)
        if lang == "zh":
            if sub == "handoff":
                head = "换号冷读保护（建议交接）" if blocking else "换号冷读提醒（建议交接）"
                cause = (
                    f"已达压缩上限（已压 {compactions} 次）"
                    if at_comp_limit
                    else "上下文已达硬上限"
                )
                action = (
                    "建议 handoff 或 /compact 后重发"
                    if blocking
                    else "建议 handoff 或先执行 /compact"
                )
                return (
                    f"Compact Guard · {head} ({pct_i}%)",
                    f"{used_k} / {cap_k} · {cause} · {action}",
                )
            if sub == "high":
                title = "Compact Guard · 换号冷读保护" if blocking else "Compact Guard · 换号冷读提醒"
                action = "已拦截 · 建议 /compact 后重发" if blocking else "建议立即 /compact"
                return (f"{title} ({pct_i}%)", f"{used_k} / {cap_k} · {action}")
            return (
                f"Compact Guard · 换号冷读提醒 ({pct_i}%)",
                f"{used_k} / {cap_k} · 检测到账号切换（刚换号），上下文较低可继续",
            )
        if sub == "handoff":
            head = (
                "Account Switch Cold-Read Guard (Handoff)"
                if blocking
                else "Account Switch Cold-Read Alert (Handoff)"
            )
            cause = (
                f"at compaction limit ({compactions} compactions)"
                if at_comp_limit
                else "context at hard ceiling"
            )
            action = (
                "prefer handoff or /compact then resend"
                if blocking
                else "prefer handoff or run /compact"
            )
            return (
                f"Compact Guard · {head} ({pct_i}%)",
                f"{used_k} / {cap_k} · {cause} · {action}",
            )
        if sub == "high":
            title = (
                "Compact Guard · Account Switch Cold-Read Guard"
                if blocking
                else "Compact Guard · Account Switch Cold-Read Alert"
            )
            action = "paused · run /compact then resend" if blocking else "run /compact now"
            return (f"{title} ({pct_i}%)", f"{used_k} / {cap_k} · {action}")
        return (
            f"Compact Guard · Account Switch Notice ({pct_i}%)",
            f"{used_k} / {cap_k} · account switch detected, low context — safe to continue",
        )

    if lang == "zh":
        if tier == "handoff":
            return (
                f"Compact Guard · 建议交接 ({compactions} 次压缩)",
                f"{used_k} / {cap_k} ({pct_i}%) · 建议本里程碑后 handoff 开新对话",
            )
        if tier == "hard_ceiling":
            body = (
                f"{used_k} / {cap_k} · 已压 {compactions} 次 · 建议直接 handoff 开新对话"
                if over_max_comp
                else f"{used_k} / {cap_k} · 命中 {hit} · 建议立即 /compact"
            )
            return (f"Compact Guard · 硬上限 ({pct_i}%)", body)
        if tier == "cold_miss":
            return (
                f"Compact Guard · 冷缓存提醒 ({pct_i}%)",
                f"{used_k} / {cap_k} · 命中 {hit} · 停顿或换号前建议 /compact",
            )
        return (
            f"Compact Guard · 甜品区 ({pct_i}%)",
            f"{used_k} / {cap_k} · 命中 {hit} · 建议节点完成后 /compact",
        )

    if tier == "handoff":
        return (
            f"Compact Guard · Handoff Recommended ({compactions} compactions)",
            f"{used_k} / {cap_k} ({pct_i}%) · prefer a fresh handoff after this milestone",
        )
    if tier == "hard_ceiling":
        body = (
            f"{used_k} / {cap_k} · {compactions} compactions · consider a fresh handoff"
            if over_max_comp
            else f"{used_k} / {cap_k} · hit {hit} · run /compact after this turn"
        )
        return (f"Compact Guard · Hard Ceiling ({pct_i}%)", body)
    if tier == "cold_miss":
        return (
            f"Compact Guard · Cold Cache Miss ({pct_i}%)",
            f"{used_k} / {cap_k} · hit {hit} · run /compact before pauses",
        )
    return (
        f"Compact Guard · Sweet Spot ({pct_i}%)",
        f"{used_k} / {cap_k} · hit {hit} · consider /compact at next milestone",
    )


def send_desktop_toast(title: str, body: str) -> bool:
    """Dispatch a detached, non-blocking OS toast notification (stdlib only, fail-open)."""
    try:
        import shutil
        import subprocess

        clean_title = _sanitize_single_line(title)[:120].rstrip()
        clean_body = _sanitize_single_line(body)[:400].rstrip()
        if sys.platform == "win32":
            if not shutil.which("powershell.exe"):
                return False
            cmd = _build_windows_toast_command(clean_title, clean_body)
            env = dict(os.environ)
            env["CG_TOAST_TITLE"] = clean_title
            env["CG_TOAST_BODY"] = clean_body
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
                env=env,
            )
            return True
        if sys.platform == "darwin":
            if not shutil.which("osascript"):
                return False
            cmd = _build_macos_toast_command(clean_title, clean_body)
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            return True
        notify_bin = shutil.which("notify-send")
        if not notify_bin:
            return False
        subprocess.Popen(
            [notify_bin, "--", clean_title, clean_body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return True
    except Exception:
        return False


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


def build_account_switch_block_message(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> str:
    sub = _account_switch_subtier(tier)
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{metrics['ctxCap'] // 1000}k"
    pct_i = int(round(pct))
    cfg_dict = cfg if isinstance(cfg, dict) else {}
    mode = _coerce_account_switch_mode(cfg_dict.get("accountSwitchGuard", "guard"), "guard")
    blocking = mode == "guard" and sub != "low"
    at_comp_limit = _account_switch_at_compaction_limit(metrics, cfg_dict)
    if lang == "zh":
        if sub == "handoff":
            cause = "且当前已达压缩上限" if at_comp_limit else "且当前上下文已达硬上限"
            if blocking:
                return (
                    f"[Compact Guard 换号冷读保护] 检测到 Google 账号切换（刚换号），{cause}（{used_k} / {cap_k}，{pct_i}%）。"
                    "为避免高额冷读消耗，本轮已拦截发送——建议直接 `handoff` 开新对话，或输入 `/compact <下一步>` 后重新发送。"
                )
            return (
                f"[Compact Guard 换号冷读提醒] 检测到 Google 账号切换（刚换号），{cause}（{used_k} / {cap_k}，{pct_i}%）。"
                "建议直接 `handoff` 开新对话，或先输入 `/compact <下一步>`（当前为 advise 模式，不拦截发送）。"
            )
        if blocking:
            return (
                f"[Compact Guard 换号冷读保护] 检测到 Google 账号切换（刚换号）且上下文较高（{used_k} / {cap_k}，{pct_i}%）。"
                "为避免高额冷读消耗，本轮已拦截发送——建议先输入 `/compact <下一步>`；若仍需直接继续，重新发送消息即可自动放行。"
            )
        return (
            f"[Compact Guard 换号冷读提醒] 检测到 Google 账号切换（刚换号）且上下文较高（{used_k} / {cap_k}，{pct_i}%）。"
            "建议先输入 `/compact <下一步>`（当前为 advise 模式，不拦截发送）。"
        )
    if sub == "handoff":
        cause = "at the compaction limit" if at_comp_limit else "at the hard ceiling"
        if blocking:
            return (
                f"[Compact Guard Account Switch Cold-Read Guard] A recent Google account switch was detected {cause} "
                f"({used_k} / {cap_k}, {pct_i}%). Paused this send to avoid a costly cold read — start a fresh `handoff` "
                "or run `/compact <next-step>` then resend."
            )
        return (
            f"[Compact Guard Account Switch Cold-Read Alert] A recent Google account switch was detected {cause} "
            f"({used_k} / {cap_k}, {pct_i}%). Consider starting a fresh `handoff` or running `/compact <next-step>` "
            "(advise mode: not blocking)."
        )
    if blocking:
        return (
            f"[Compact Guard Account Switch Cold-Read Guard] A recent Google account switch was detected with high context "
            f"({used_k} / {cap_k}, {pct_i}%). Paused this send to avoid a costly cold read — run `/compact <next-step>`, "
            "or resend your message to continue."
        )
    return (
        f"[Compact Guard Account Switch Cold-Read Alert] A recent Google account switch was detected with high context "
        f"({used_k} / {cap_k}, {pct_i}%). Consider running `/compact <next-step>` (advise mode: not blocking)."
    )


# ---------------------------------------------------------------------------
# Core evaluation logic
# ---------------------------------------------------------------------------

_COMPACT_COMMAND_RE = re.compile(r"^\s*/(?:compact|handoff)(?:\s|$)", re.IGNORECASE)


def _idle_cold_read_enabled_in_config(cfg: Dict[str, Any]) -> bool:
    if not isinstance(cfg, dict):
        return False
    global_mode = _coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise")
    global_minutes = _coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    if global_mode != "off" and global_minutes > 0:
        return True
    by_model = cfg.get("thresholdsByModel")
    if isinstance(by_model, dict):
        for pattern, overrides in by_model.items():
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            if not isinstance(overrides, dict):
                continue
            mode = global_mode
            if "idleColdReadMode" in overrides:
                mode = _coerce_idle_cold_read_mode(overrides.get("idleColdReadMode"), global_mode)
            minutes = global_minutes
            if "idleColdReadMinutes" in overrides:
                minutes = _coerce_idle_cold_read_minutes(
                    overrides.get("idleColdReadMinutes"), global_minutes
                )
            if mode != "off" and minutes > 0:
                return True
    return False


def _config_needs_last_call_ts(cfg: Dict[str, Any]) -> bool:
    if _coerce_account_switch_mode(cfg.get("accountSwitchGuard", "guard"), "guard") != "off":
        return True
    return _idle_cold_read_enabled_in_config(cfg)


def _emit_hard_brake_response(
    app_dir: Path,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    eff_cfg: Dict[str, Any],
    now_epoch: float,
    conversation_id: str,
    total_input: int,
    ctx_cap: int,
    cache_hit_pct: float,
    *,
    toast_sender: Optional[Callable[[str, str], Any]] = None,
    desktop_toast: Optional[bool] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    _record_history_event(
        app_dir,
        {
            "ts": now_epoch,
            "cidPrefix": conversation_id[:12],
            "action": "hard_brake",
            "tier": "hard_brake",
            "pct": round(pct, 1),
            "totalInput": total_input,
            "ctxCap": ctx_cap,
            "cacheHitPct": round(cache_hit_pct, 1),
        },
    )
    if desktop_toast is None:
        desktop_toast = bool(eff_cfg.get("desktopToast", False))
    if desktop_toast:
        toast_title, toast_body = build_toast_content("hard_brake", metrics, pct, lang, eff_cfg)
        _send_toast(
            app_dir,
            conversation_id,
            "hard_brake",
            toast_title,
            toast_body,
            now=now_epoch,
            toast_sender=toast_sender,
            dry_run=dry_run,
        )
    return {
        "injectSteps": [
            {"errorMessage": {"userMessage": build_hard_brake_message(metrics, pct, lang)}}
        ],
        "terminationBehavior": "terminate",
    }


def evaluate_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    toast_sender: Optional[Callable[[str, str], Any]] = None,
    ls_log_path: Optional[Any] = None,
    now: Optional[float] = None,
    dry_run: bool = False,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

    last_input = str(payload.get("lastUserInput") or "")
    workspace_dir = resolve_workspace_dir(payload)
    base_cfg = (
        cfg
        if cfg is not None
        else load_config(plugin_root=plugin_root, workspace_dir=workspace_dir)
    )
    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    now_epoch = float(now) if now is not None else time.time()
    now_ts = int(now_epoch)
    state_path = _state_file_path(payload, app_dir)
    sibling_conv_cache: Optional[Dict[str, Any]] = None

    def _get_sibling_conv() -> Dict[str, Any]:
        nonlocal sibling_conv_cache
        if sibling_conv_cache is None:
            sibling_conv_cache = _load_sibling_auto_compact_conv(
                state_path, conversation_id, app_data_dir=app_dir
            )
        return sibling_conv_cache

    detect_log_arg = _resolve_ls_log_path_arg(ls_log_path)
    sw_cache = app_dir / ".agy_last_account_switch.json"
    override_present = ls_log_path is not None or bool(
        os.environ.get("COMPACT_GUARD_LS_LOG_PATH", "").strip()
    )
    sw_cache_arg: Optional[Path] = None if override_present else sw_cache

    base_sw_mode = _coerce_account_switch_mode(base_cfg.get("accountSwitchGuard", "guard"), "guard")
    if _COMPACT_COMMAND_RE.match(last_input):
        if base_sw_mode != "off":
            try:
                sw = detect_latest_account_switch(
                    detect_log_arg, now=now_epoch, cache_path=sw_cache_arg
                )
            except Exception:
                sw = None
            if sw is not None:
                saved_ok = _commit_conversation_state(
                    state_path,
                    conversation_id,
                    {
                        "accountSwitchHandledTs": sw["timestamp"],
                        "accountSwitchLastAction": "manual_compact",
                        "updatedAt": now_ts,
                    },
                    remove_keys=("accountSwitchLastTier",),
                )
                if saved_ok and base_cfg.get("deduplicateWithAutoCompact", True):
                    try:
                        _try_claim_account_switch(
                            state_path,
                            conversation_id,
                            sw["timestamp"],
                            now=now_epoch,
                            claim_dir=_shared_claim_dir(state_path, app_dir, conversation_id),
                            app_data_dir=app_dir,
                        )
                    except Exception:
                        pass
        if _idle_cold_read_enabled_in_config(base_cfg):
            try:
                compact_metrics = read_conversation_metrics(app_dir, conversation_id)
            except Exception:
                compact_metrics = None
            if isinstance(compact_metrics, dict):
                compact_last_ts = compact_metrics.get("lastLlmCallTs")
                if compact_last_ts is not None:
                    compact_model = str(
                        compact_metrics.get("modelName") or payload.get("modelName") or ""
                    ).strip()
                    compact_cfg = resolve_effective_config_for_model(base_cfg, compact_model)
                    compact_idle_mode = _coerce_idle_cold_read_mode(
                        compact_cfg.get("idleColdReadMode", "advise"), "advise"
                    )
                    compact_idle_minutes = _coerce_idle_cold_read_minutes(
                        compact_cfg.get("idleColdReadMinutes", 0), 0
                    )
                    if compact_idle_mode != "off" and compact_idle_minutes > 0:
                        try:
                            idle_state_path = _state_file_path(payload, app_dir)
                            saved_idle = _commit_conversation_state(
                                idle_state_path,
                                conversation_id,
                                {
                                    "idleColdReadHandledLastCallTs": compact_last_ts,
                                    "idleColdReadLastAction": "manual_compact",
                                    "updatedAt": now_ts,
                                },
                            )
                            if saved_idle and compact_cfg.get(
                                "deduplicateWithAutoCompact", True
                            ):
                                try:
                                    _try_claim_idle_cold(
                                        idle_state_path,
                                        conversation_id,
                                        float(compact_last_ts),
                                        now=now_epoch,
                                        claim_dir=_shared_claim_dir(
                                            idle_state_path, app_dir, conversation_id
                                        ),
                                        app_data_dir=app_dir,
                                    )
                                except Exception:
                                    pass
                        except Exception:
                            pass
        compact_ms_model = str(payload.get("modelName") or "").strip()
        compact_ms_cfg = resolve_effective_config_for_model(base_cfg, compact_ms_model)
        compact_ms_mode = _coerce_model_switch_mode(
            compact_ms_cfg.get("modelSwitchGuard", "guard"), "guard"
        )
        ms_compact_metrics: Optional[Dict[str, Any]] = None
        if compact_ms_mode != "off":
            try:
                ms_compact_metrics = read_conversation_metrics(
                    app_dir, conversation_id, include_last_call_ts=False
                )
            except Exception:
                ms_compact_metrics = None
        if isinstance(ms_compact_metrics, dict):
            ms_prev_raw = str(ms_compact_metrics.get("modelName") or "").strip()
            ms_next_raw = str(payload.get("modelName") or "").strip()
            ms_prev_key = canonical_model_key(ms_prev_raw)
            ms_next_key = canonical_model_key(ms_next_raw)
            if ms_prev_key and ms_next_key and ms_prev_key != ms_next_key:
                try:
                    ms_last_gen_idx = int(ms_compact_metrics.get("lastGenIdx") or 0)
                except (TypeError, ValueError):
                    ms_last_gen_idx = 0
                ms_compact_key = f"{ms_last_gen_idx}:{ms_prev_key}->{ms_next_key}"
                try:
                    _commit_conversation_state(
                        state_path,
                        conversation_id,
                        {
                            "modelSwitchHandledKey": ms_compact_key,
                            "modelSwitchLastAction": "manual_compact",
                            "modelSwitchLastFrom": ms_prev_key,
                            "modelSwitchLastTo": ms_next_key,
                            "updatedAt": now_ts,
                        },
                        remove_keys=("modelSwitchLastTier",),
                    )
                except Exception:
                    pass
        return {}

    if base_cfg.get("skipSubagents", True) and is_subagent_conversation(app_dir, conversation_id):
        return {}

    metrics = read_conversation_metrics(
        app_dir,
        conversation_id,
        include_last_call_ts=_config_needs_last_call_ts(base_cfg),
    )
    if metrics is None:
        return {}

    effective_model = str(metrics.get("modelName") or payload.get("modelName") or "").strip()
    eff_cfg = resolve_effective_config_for_model(base_cfg, effective_model)

    ctx_cap = max(1, int(metrics["ctxCap"]))
    total_input = int(metrics["totalInput"])
    prev_total_input = int(metrics.get("prevTotalInput", 0))
    cache_hit_pct = float(metrics.get("cacheHitPct", 100.0))
    pct = (total_input / ctx_cap) * 100.0
    compactions = int(metrics["compactionCount"])

    resolved = {
        "sweetSpot": parse_threshold(eff_cfg.get("sweetSpot"), ctx_cap),
        "hardCeiling": parse_threshold(eff_cfg.get("hardCeiling"), ctx_cap),
        "resetBelow": parse_threshold(eff_cfg.get("resetBelow"), ctx_cap),
        "hardBrakeAt": parse_threshold(eff_cfg.get("hardBrakeAt"), ctx_cap),
        "coldMissMinTokens": parse_threshold(eff_cfg.get("coldMissMinTokens"), ctx_cap),
        "accountSwitchThreshold": parse_threshold(
            eff_cfg.get("accountSwitchThreshold", "40%"), ctx_cap
        ),
        "idleColdReadThreshold": parse_threshold(
            eff_cfg.get("idleColdReadThreshold", "35%"), ctx_cap
        ),
    }

    conv_state = _load_state(state_path).get(conversation_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_compactions = int(conv_state.get("compactionCount", -1))
    notified: List[str] = list(conv_state.get("notified", []))
    brake_used = bool(conv_state.get("hardBrakeUsed", False))
    raw_prev_lang = conv_state.get("detectedLang")
    prev_lang: Optional[str] = raw_prev_lang if raw_prev_lang in ("zh", "en") else None
    inferred_lang = infer_input_language(last_input)
    session_lang_for_detect: Optional[str] = (
        inferred_lang if inferred_lang in ("zh", "en") else prev_lang
    )
    eff_lang_cfg = str(eff_cfg.get("language", "auto")).strip().lower() or "auto"
    conv_title = ""
    if (
        eff_lang_cfg == "auto"
        and _is_neutral_language_input(last_input)
        and not prev_lang
    ):
        try:
            conv_title = _read_conversation_titles(app_dir, [conversation_id]).get(
                conversation_id, ""
            )
        except Exception:
            conv_title = ""
    lang = detect_language(
        eff_lang_cfg,
        last_input,
        session_lang=session_lang_for_detect,
        title=conv_title,
    )

    def _with_lang(updates: Dict[str, Any]) -> Dict[str, Any]:
        if session_lang_for_detect in ("zh", "en"):
            updates["detectedLang"] = session_lang_for_detect
        return updates

    max_comp = int(eff_cfg.get("maxCompactionsBeforeHandoff", 4))

    is_post_compaction_drop = (
        (prev_total_input >= 100_000 and total_input <= prev_total_input * 0.65)
        or (last_compactions >= 0 and compactions != last_compactions)
    )

    reset_tok = resolved["resetBelow"]
    if (last_compactions >= 0 and compactions != last_compactions) or (
        reset_tok is not None and total_input < reset_tok
    ):
        notified = [t for t in notified if t == "handoff"]
        brake_used = False
    if "handoff" in notified and not (max_comp > 0 and compactions >= max_comp):
        notified = [t for t in notified if t != "handoff"]

    sw_mode = _coerce_account_switch_mode(eff_cfg.get("accountSwitchGuard", "guard"), "guard")
    last_llm_call_ts = metrics.get("lastLlmCallTs")
    hard_brake_tok = resolved["hardBrakeAt"]
    hb_eligible = (
        bool(eff_cfg.get("hardBrake", False))
        and not brake_used
        and hard_brake_tok is not None
        and total_input >= hard_brake_tok
    )

    # Account-switch cold-read guard runs before hardBrake and all normal tiers.
    if sw_mode != "off" and total_input > 0 and last_llm_call_ts is not None:
        try:
            sw = detect_latest_account_switch(
                detect_log_arg, now=now_epoch, cache_path=sw_cache_arg
            )
        except Exception:
            sw = None
        if sw is not None:
            try:
                sw_ts = float(sw["timestamp"])
            except (TypeError, ValueError, KeyError):
                sw_ts = None
            handled_ts = _finite_float(conv_state.get("accountSwitchHandledTs", 0.0), 0.0)
            if sw_ts is not None and sw_ts > float(last_llm_call_ts) and handled_ts < sw_ts:
                notice_style = _coerce_notice_style(eff_cfg.get("noticeStyle", "card"), "card")
                desktop_toast = bool(eff_cfg.get("desktopToast", False))
                silent_advise = sw_mode == "advise" and notice_style == "off"
                silent_skipped = silent_advise and not hb_eligible
                dedup_enabled = bool(eff_cfg.get("deduplicateWithAutoCompact", True))
                claim_dir = _shared_claim_dir(state_path, app_dir, conversation_id)
                ac_claim_path: Optional[Path] = None
                ac_claim_created = False
                if dedup_enabled:
                    ac_conv = _get_sibling_conv()
                    ac_handled_ts = _sibling_handled_ts(
                        ac_conv, "accountSwitchHandledTs", "accountSwitchLastAction"
                    )
                    sibling_handled = ac_handled_ts >= sw_ts - 1e-3
                    claimed = True
                    if not sibling_handled and not silent_skipped:
                        try:
                            claimed = _try_claim_account_switch(
                                state_path,
                                conversation_id,
                                sw_ts,
                                now=now_epoch,
                                claim_dir=claim_dir,
                                app_data_dir=app_dir,
                            )
                        except Exception:
                            claimed = True
                        if claimed:
                            ac_claim_path = claim_dir / _account_switch_claim_name(
                                conversation_id, sw_ts
                            )
                            ac_claim_created = True
                    if sibling_handled or not claimed:
                        _commit_conversation_state(
                            state_path,
                            conversation_id,
                            _with_lang(
                                {
                                    "accountSwitchHandledTs": sw["timestamp"],
                                    "accountSwitchLastAction": "deduped_by_sibling",
                                    "compactionCount": compactions,
                                    "lastPct": round(pct, 1),
                                    "updatedAt": now_ts,
                                    "notified": notified,
                                    "hardBrakeUsed": brake_used,
                                }
                            ),
                        )
                        return {}

                guard_tok = resolved["accountSwitchThreshold"]
                hard_tok = resolved["hardCeiling"]
                at_handoff = max_comp > 0 and compactions >= max_comp
                floor_tok = guard_tok if guard_tok is not None else hard_tok
                handoff_by_limit = (
                    at_handoff and floor_tok is not None and total_input >= floor_tok
                )
                if hard_tok is not None and guard_tok is not None:
                    very_high_floor: Optional[int] = max(guard_tok, hard_tok)
                elif hard_tok is not None:
                    very_high_floor = hard_tok
                else:
                    very_high_floor = None
                over_hard = very_high_floor is not None and total_input >= very_high_floor
                is_very_high = handoff_by_limit or over_hard
                is_high = is_very_high or (
                    guard_tok is not None and total_input >= guard_tok
                )
                tier = "handoff" if is_very_high else ("high" if is_high else "low")
                should_block = sw_mode == "guard" and is_high
                action = (
                    "silent_skipped"
                    if silent_skipped
                    else ("guard_blocked" if should_block else "advised")
                )

                guard_updates: Dict[str, Any] = {
                    "accountSwitchHandledTs": sw["timestamp"],
                    "accountSwitchLastTier": tier,
                    "accountSwitchLastAction": action,
                    "updatedAt": now_ts,
                    "compactionCount": compactions,
                    "lastPct": round(pct, 1),
                    "notified": notified,
                    "hardBrakeUsed": True if hb_eligible else brake_used,
                }
                if not silent_skipped:
                    guard_updates["lastNotifiedAt"] = now_ts
                    guard_updates["lastNotifiedTier"] = f"account_switch_{tier}"
                    guard_updates["idleColdReadHandledLastCallTs"] = last_llm_call_ts
                    guard_updates["idleColdReadLastAction"] = "suppressed_by_switch"
                saved_ok = _commit_conversation_state(
                    state_path, conversation_id, _with_lang(guard_updates)
                )
                if not saved_ok:
                    if ac_claim_created:
                        _unlink_claim(ac_claim_path)
                    return {}
                if silent_skipped:
                    return {}

                if dedup_enabled:
                    try:
                        _try_claim_idle_cold(
                            state_path,
                            conversation_id,
                            float(last_llm_call_ts),
                            now=now_epoch,
                            claim_dir=claim_dir,
                            app_data_dir=app_dir,
                        )
                    except Exception:
                        pass

                if hb_eligible and not should_block:
                    return _emit_hard_brake_response(
                        app_dir,
                        metrics,
                        pct,
                        lang,
                        eff_cfg,
                        now_epoch,
                        conversation_id,
                        total_input,
                        ctx_cap,
                        cache_hit_pct,
                        toast_sender=toast_sender,
                        desktop_toast=desktop_toast,
                        dry_run=dry_run,
                    )

                if (
                    not should_block
                    and dedup_enabled
                    and _sibling_recently_notified(
                        state_path,
                        conversation_id,
                        app_dir,
                        now_epoch,
                        our_tier=tier,
                        sibling_entry=_get_sibling_conv(),
                    )
                ):
                    return {}

                _record_history_event(
                    app_dir,
                    {
                        "ts": now_epoch,
                        "cidPrefix": conversation_id[:12],
                        "action": "switch_blocked" if should_block else "switch_advised",
                        "tier": tier,
                        "pct": round(pct, 1),
                        "totalInput": total_input,
                        "ctxCap": ctx_cap,
                        "cacheHitPct": round(cache_hit_pct, 1),
                    },
                )

                tier_key = f"account_switch_{tier}"

                if should_block:
                    if notice_style == "off":
                        return {
                            "injectSteps": [
                                {
                                    "errorMessage": {
                                        "userMessage": build_account_switch_block_message(
                                            tier, metrics, pct, lang, eff_cfg
                                        )
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }
                    markdown = build_notice_markdown(
                        tier_key, metrics, pct, lang, eff_cfg, resolved
                    )
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {"user_markdown": markdown},
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }
                if notice_style != "off":
                    markdown = build_notice_markdown(
                        tier_key, metrics, pct, lang, eff_cfg, resolved
                    )
                    if markdown:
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
                return {}

    # Model-switch cold-read guard (runs after account-switch, before idle/hardBrake)
    prev_model_raw = str(metrics.get("modelName") or "").strip()
    next_model_raw = str(payload.get("modelName") or "").strip()
    prev_model_key = canonical_model_key(prev_model_raw)
    next_model_key = canonical_model_key(next_model_raw)
    if (
        total_input > 0
        and prev_model_key
        and next_model_key
        and prev_model_key != next_model_key
    ):
        eff_ms_cfg = resolve_effective_config_for_model(base_cfg, next_model_raw)
        ms_mode = _coerce_model_switch_mode(
            eff_ms_cfg.get("modelSwitchGuard", "guard"), "guard"
        )
        ms_tok = parse_threshold(
            eff_ms_cfg.get("modelSwitchThreshold", "35%"), ctx_cap
        )
        try:
            last_gen_idx = int(metrics.get("lastGenIdx") or 0)
        except (TypeError, ValueError):
            last_gen_idx = 0
        ms_key = f"{last_gen_idx}:{prev_model_key}->{next_model_key}"
        if (
            ms_mode != "off"
            and ms_tok is not None
            and total_input >= ms_tok
            and conv_state.get("modelSwitchHandledKey") != ms_key
        ):
            notice_style = _coerce_notice_style(
                eff_ms_cfg.get("noticeStyle", "card"), "card"
            )
            dedup_enabled = bool(
                eff_ms_cfg.get("deduplicateWithAutoCompact", True)
            )
            at_handoff = max_comp > 0 and compactions >= max_comp
            hard_tok_ms = parse_threshold(eff_ms_cfg.get("hardCeiling"), ctx_cap)
            is_very_high = at_handoff or (
                hard_tok_ms is not None
                and total_input >= max(ms_tok, hard_tok_ms)
            )
            tier = "handoff" if is_very_high else "high"
            should_block = ms_mode == "guard"
            silent_advise = ms_mode == "advise" and notice_style == "off"
            silent_skipped = silent_advise and not hb_eligible
            claim_dir = _shared_claim_dir(state_path, app_dir, conversation_id)
            ms_claim_path: Optional[Path] = None
            ms_claim_created = False
            if dedup_enabled:
                sibling_conv = _get_sibling_conv()
                sibling_action = str(
                    sibling_conv.get("modelSwitchLastAction") or ""
                ).strip().lower()
                sibling_handled = (
                    sibling_conv.get("modelSwitchHandledKey") == ms_key
                    and sibling_action
                    in (
                        "guard_blocked",
                        "advised",
                        "manual_compact",
                        "model_switch_blocked",
                        "model_switch_advised",
                    )
                )
                claimed = True
                if not sibling_handled and not silent_skipped:
                    try:
                        claimed = _try_claim_model_switch(
                            state_path,
                            conversation_id,
                            ms_key,
                            now=now_epoch,
                            claim_dir=claim_dir,
                            app_data_dir=app_dir,
                        )
                    except Exception:
                        claimed = True
                    if claimed:
                        ms_claim_path = claim_dir / _model_switch_claim_name(
                            conversation_id, ms_key
                        )
                        ms_claim_created = True
                if sibling_handled or not claimed:
                    _commit_conversation_state(
                        state_path,
                        conversation_id,
                        _with_lang(
                            {
                                "modelSwitchHandledKey": ms_key,
                                "modelSwitchLastAction": "deduped_by_sibling",
                                "modelSwitchLastFrom": prev_model_key,
                                "modelSwitchLastTo": next_model_key,
                                "updatedAt": now_ts,
                            }
                        ),
                    )
                    return {}
            action = (
                "silent_skipped"
                if silent_skipped
                else ("guard_blocked" if should_block else "advised")
            )
            ms_updates: Dict[str, Any] = {
                "modelSwitchHandledKey": ms_key,
                "modelSwitchLastTier": tier,
                "modelSwitchLastAction": action,
                "modelSwitchLastFrom": prev_model_key,
                "modelSwitchLastTo": next_model_key,
                "modelSwitchLastPct": round(pct, 1),
                "compactionCount": compactions,
                "lastPct": round(pct, 1),
                "updatedAt": now_ts,
                "notified": notified,
                "hardBrakeUsed": True if hb_eligible else brake_used,
            }
            if not silent_skipped:
                ms_updates["lastNotifiedAt"] = now_ts
                ms_updates["lastNotifiedTier"] = f"model_switch_{tier}"
                if last_llm_call_ts is not None:
                    ms_updates["idleColdReadHandledLastCallTs"] = last_llm_call_ts
                    ms_updates["idleColdReadLastAction"] = (
                        "suppressed_by_model_switch"
                    )
            try:
                saved_ok = _commit_conversation_state(
                    state_path, conversation_id, _with_lang(ms_updates)
                )
            except Exception:
                saved_ok = False
            if not saved_ok:
                if ms_claim_created:
                    _unlink_claim(ms_claim_path)
                return {}
            if silent_skipped:
                return {}
            if dedup_enabled and last_llm_call_ts is not None:
                try:
                    _try_claim_idle_cold(
                        state_path,
                        conversation_id,
                        float(last_llm_call_ts),
                        now=now_epoch,
                        claim_dir=claim_dir,
                        app_data_dir=app_dir,
                    )
                except Exception:
                    pass
            _record_history_event(
                app_dir,
                {
                    "ts": now_epoch,
                    "cidPrefix": conversation_id[:12],
                    "action": (
                        "model_switch_blocked"
                        if should_block
                        else "model_switch_advised"
                    ),
                    "tier": tier,
                    "pct": round(pct, 1),
                    "totalInput": total_input,
                    "ctxCap": ctx_cap,
                    "cacheHitPct": round(cache_hit_pct, 1),
                },
            )
            if should_block:
                if notice_style == "off":
                    return {
                        "injectSteps": [
                            {
                                "errorMessage": {
                                    "userMessage": build_model_switch_block_message(
                                        tier,
                                        metrics,
                                        pct,
                                        lang,
                                        from_model=prev_model_raw,
                                        to_model=next_model_raw,
                                        at_handoff=at_handoff,
                                    )
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }
                markdown = build_model_switch_notice(
                    tier,
                    metrics,
                    pct,
                    lang,
                    eff_ms_cfg,
                    from_model=prev_model_raw,
                    to_model=next_model_raw,
                    mode=ms_mode,
                    at_handoff=at_handoff,
                )
                if markdown:
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {"user_markdown": markdown},
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }
                return {
                    "injectSteps": [
                        {
                            "errorMessage": {
                                "userMessage": build_model_switch_block_message(
                                    tier,
                                    metrics,
                                    pct,
                                    lang,
                                    from_model=prev_model_raw,
                                    to_model=next_model_raw,
                                    at_handoff=at_handoff,
                                )
                            }
                        }
                    ],
                    "terminationBehavior": "terminate",
                }
            if notice_style != "off":
                markdown = build_model_switch_notice(
                    tier,
                    metrics,
                    pct,
                    lang,
                    eff_ms_cfg,
                    from_model=prev_model_raw,
                    to_model=next_model_raw,
                    mode=ms_mode,
                    at_handoff=at_handoff,
                )
                if markdown:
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
            return {}

    # Optional long-idle / KV-cache TTL cold-read guard (account-switch takes priority)
    idle_mode = _coerce_idle_cold_read_mode(eff_cfg.get("idleColdReadMode", "advise"), "advise")
    idle_minutes = _coerce_idle_cold_read_minutes(eff_cfg.get("idleColdReadMinutes", 0), 0)
    idle_tok = resolved.get("idleColdReadThreshold")
    if (
        idle_mode != "off"
        and idle_minutes > 0
        and last_llm_call_ts is not None
        and total_input > 0
        and idle_tok is not None
        and total_input >= idle_tok
    ):
        last_call_ts_f: Optional[float] = None
        try:
            last_call_ts_f = float(last_llm_call_ts)
        except (TypeError, ValueError, OverflowError):
            last_call_ts_f = None
        if (
            last_call_ts_f is not None
            and math.isfinite(last_call_ts_f)
            and (now_epoch - last_call_ts_f) >= idle_minutes * 60
        ):
            idle_handled_ts = _finite_float(
                conv_state.get("idleColdReadHandledLastCallTs"), 0.0
            )
            if idle_handled_ts < last_call_ts_f - 1.0:
                at_handoff = max_comp > 0 and compactions >= max_comp
                hard_tok_idle = resolved["hardCeiling"]
                is_very_high = (
                    hard_tok_idle is not None
                    and total_input >= max(idle_tok, hard_tok_idle)
                ) or at_handoff
                tier = "handoff" if is_very_high else "high"
                should_block = idle_mode == "guard"
                notice_style = _coerce_notice_style(eff_cfg.get("noticeStyle", "card"), "card")
                desktop_toast = bool(eff_cfg.get("desktopToast", False))
                silent_advise = idle_mode == "advise" and notice_style == "off"
                silent_skipped = silent_advise and not hb_eligible
                dedup_enabled = bool(eff_cfg.get("deduplicateWithAutoCompact", True))
                claim_dir = _shared_claim_dir(state_path, app_dir, conversation_id)
                idle_claim_path: Optional[Path] = None
                idle_claim_created = False
                idle_elapsed_minutes = round((now_epoch - last_call_ts_f) / 60.0, 1)

                if dedup_enabled:
                    ac_conv = _get_sibling_conv()
                    sibling_idle_ts = _sibling_handled_ts(
                        ac_conv, "idleColdReadHandledLastCallTs", "idleColdReadLastAction"
                    )
                    if sibling_idle_ts >= last_call_ts_f - 1.0:
                        try:
                            _commit_conversation_state(
                                state_path,
                                conversation_id,
                                _with_lang(
                                    {
                                        "idleColdReadHandledLastCallTs": last_llm_call_ts,
                                        "idleColdReadLastAction": "deduped_by_sibling",
                                        "idleColdReadLastMinutes": idle_elapsed_minutes,
                                        "updatedAt": now_ts,
                                        "compactionCount": compactions,
                                        "lastPct": round(pct, 1),
                                        "notified": notified,
                                        "hardBrakeUsed": brake_used,
                                    }
                                ),
                            )
                        except Exception:
                            pass
                        return {}
                    if not silent_skipped:
                        try:
                            claimed = _try_claim_idle_cold(
                                state_path,
                                conversation_id,
                                last_call_ts_f,
                                now=now_epoch,
                                claim_dir=claim_dir,
                                app_data_dir=app_dir,
                            )
                        except Exception:
                            claimed = True
                        if not claimed:
                            try:
                                _commit_conversation_state(
                                    state_path,
                                    conversation_id,
                                    _with_lang(
                                        {
                                            "idleColdReadHandledLastCallTs": last_llm_call_ts,
                                            "idleColdReadLastAction": "deduped_by_sibling",
                                            "idleColdReadLastMinutes": idle_elapsed_minutes,
                                            "updatedAt": now_ts,
                                            "compactionCount": compactions,
                                            "lastPct": round(pct, 1),
                                            "notified": notified,
                                            "hardBrakeUsed": brake_used,
                                        }
                                    ),
                                )
                            except Exception:
                                pass
                            return {}
                        idle_claim_path = claim_dir / _idle_cold_claim_name(
                            conversation_id, last_call_ts_f
                        )
                        idle_claim_created = True

                action = (
                    "silent_skipped"
                    if silent_skipped
                    else ("idle_blocked" if should_block else "idle_advised")
                )
                saved_ok = False
                try:
                    idle_updates: Dict[str, Any] = {
                        "idleColdReadHandledLastCallTs": last_llm_call_ts,
                        "idleColdReadLastTier": tier,
                        "idleColdReadLastAction": action,
                        "idleColdReadLastMinutes": idle_elapsed_minutes,
                        "updatedAt": now_ts,
                        "compactionCount": compactions,
                        "lastPct": round(pct, 1),
                        "notified": notified,
                        "hardBrakeUsed": True if hb_eligible else brake_used,
                    }
                    if not silent_skipped:
                        idle_updates["lastNotifiedAt"] = now_ts
                        idle_updates["lastNotifiedTier"] = f"idle_{tier}"
                    saved_ok = _commit_conversation_state(
                        state_path, conversation_id, _with_lang(idle_updates)
                    )
                except Exception:
                    saved_ok = False
                if not saved_ok:
                    if idle_claim_created:
                        _unlink_claim(idle_claim_path)
                    return {}
                if silent_skipped:
                    return {}

                if hb_eligible and not should_block:
                    return _emit_hard_brake_response(
                        app_dir,
                        metrics,
                        pct,
                        lang,
                        eff_cfg,
                        now_epoch,
                        conversation_id,
                        total_input,
                        ctx_cap,
                        cache_hit_pct,
                        toast_sender=toast_sender,
                        desktop_toast=desktop_toast,
                        dry_run=dry_run,
                    )

                if (
                    not should_block
                    and dedup_enabled
                    and _sibling_recently_notified(
                        state_path,
                        conversation_id,
                        app_dir,
                        now_epoch,
                        our_tier=tier,
                        sibling_entry=_get_sibling_conv(),
                    )
                ):
                    return {}

                _record_history_event(
                    app_dir,
                    {
                        "ts": now_epoch,
                        "cidPrefix": conversation_id[:12],
                        "action": action,
                        "tier": tier,
                        "pct": round(pct, 1),
                        "totalInput": total_input,
                        "ctxCap": ctx_cap,
                        "cacheHitPct": round(cache_hit_pct, 1),
                        "idleMinutes": idle_elapsed_minutes,
                    },
                )

                tier_key = f"idle_{tier}"

                if should_block:
                    if notice_style == "off":
                        return {
                            "injectSteps": [
                                {
                                    "errorMessage": {
                                        "userMessage": build_idle_cold_block_message(
                                            tier,
                                            metrics,
                                            pct,
                                            lang,
                                            idle_elapsed_minutes,
                                            at_handoff=at_handoff,
                                        )
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }
                    markdown = build_idle_cold_read_notice(
                        tier_key,
                        metrics,
                        pct,
                        lang,
                        eff_cfg,
                        resolved,
                        idle_minutes=idle_elapsed_minutes,
                        mode=idle_mode,
                        at_handoff=at_handoff,
                    )
                    if markdown:
                        return {
                            "injectSteps": [
                                {
                                    "systemMessage": {
                                        "systemMessage": "",
                                        "metadata": {"user_markdown": markdown},
                                    }
                                }
                            ],
                            "terminationBehavior": "terminate",
                        }
                    return {
                        "injectSteps": [
                            {
                                "errorMessage": {
                                    "userMessage": build_idle_cold_block_message(
                                        tier,
                                        metrics,
                                        pct,
                                        lang,
                                        idle_elapsed_minutes,
                                        at_handoff=at_handoff,
                                    )
                                }
                            }
                        ],
                        "terminationBehavior": "terminate",
                    }
                if notice_style != "off":
                    markdown = build_idle_cold_read_notice(
                        tier_key,
                        metrics,
                        pct,
                        lang,
                        eff_cfg,
                        resolved,
                        idle_minutes=idle_elapsed_minutes,
                        mode=idle_mode,
                        at_handoff=at_handoff,
                    )
                    if markdown:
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
                return {}

    # Optional opt-in hard brake (once per cycle)
    brake_tok = resolved["hardBrakeAt"]
    if eff_cfg.get("hardBrake", False) and not brake_used and brake_tok is not None and total_input >= brake_tok:
        brake_updates: Dict[str, Any] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": True,
            "lastPct": round(pct, 1),
            "updatedAt": now_ts,
            "lastNotifiedAt": now_ts,
            "lastNotifiedTier": "hard_brake",
        }
        if not _commit_conversation_state(state_path, conversation_id, _with_lang(brake_updates)):
            return {}
        return _emit_hard_brake_response(
            app_dir,
            metrics,
            pct,
            lang,
            eff_cfg,
            now_epoch,
            conversation_id,
            total_input,
            ctx_cap,
            cache_hit_pct,
            toast_sender=toast_sender,
            dry_run=dry_run,
        )

    # Evaluate tiers in descending priority
    tier_to_emit: Optional[str] = None
    handoff_armed_info: Optional[Dict[str, Any]] = None
    hard_ceiling_over_max = False
    hard_tok = resolved["hardCeiling"]
    sweet_tok = resolved["sweetSpot"]
    over_max_comp = max_comp > 0 and compactions >= max_comp
    tier_dedup_enabled = bool(eff_cfg.get("deduplicateWithAutoCompact", True))
    tier_claim_dir = _shared_claim_dir(state_path, app_dir, conversation_id)

    if hard_tok is not None and total_input >= hard_tok and "hard_ceiling" not in notified:
        tier_to_emit = "hard_ceiling"
        hard_ceiling_over_max = over_max_comp and "handoff" not in notified
    elif sweet_tok is not None and total_input >= sweet_tok and "sweet_spot" not in notified:
        tier_to_emit = "sweet_spot"
    elif max_comp > 0 and compactions >= max_comp and "handoff" not in notified:
        handoff_deduped = False
        if tier_dedup_enabled:
            if _auto_compact_notified_handoff(
                state_path,
                conversation_id,
                compactions,
                app_data_dir=app_dir,
                sibling_entry=_get_sibling_conv(),
            ):
                handoff_deduped = True
            else:
                armed_info = _sibling_auto_handoff_state(
                    state_path,
                    conversation_id,
                    app_dir,
                    compactions=compactions,
                    ctx_cap=ctx_cap,
                    workspace_dir=workspace_dir,
                    plugin_root=plugin_root,
                    sibling_entry=_get_sibling_conv(),
                )
                if armed_info.get("armed"):
                    handoff_armed_info = armed_info
                    handoff_deduped = True
        if handoff_deduped:
            notified.append("handoff")
        else:
            tier_to_emit = "handoff"

    # High-context cold-cache-miss diagnostic (only when no higher tier is firing)
    cold_miss_suppressed_ts: Optional[float] = None
    idle_cold_miss_suppressed_ts: Optional[float] = None
    if tier_to_emit is None and eff_cfg.get("coldMissEnabled", True):
        cold_tok = resolved["coldMissMinTokens"]
        max_hit = _finite_float(eff_cfg.get("coldMissMaxHitPct", 20), 20.0)
        if (
            cold_tok is not None
            and total_input >= cold_tok
            and cache_hit_pct < max_hit
            and not is_post_compaction_drop
            and "cold_miss" not in notified
        ):
            handled_sw_ts = _finite_float(
                conv_state.get("accountSwitchHandledTs", 0.0), 0.0
            )
            handled_idle_ts = _finite_float(
                conv_state.get("idleColdReadHandledLastCallTs", 0.0), 0.0
            )
            if eff_cfg.get("deduplicateWithAutoCompact", True):
                sibling_conv = _get_sibling_conv()
                handled_sw_ts = max(
                    handled_sw_ts,
                    _sibling_handled_ts(
                        sibling_conv, "accountSwitchHandledTs", "accountSwitchLastAction"
                    ),
                )
                handled_idle_ts = max(
                    handled_idle_ts,
                    _sibling_handled_ts(
                        sibling_conv, "idleColdReadHandledLastCallTs", "idleColdReadLastAction"
                    ),
                )
            prev_suppressed = _finite_float(
                conv_state.get("accountSwitchColdMissSuppressedTs", 0.0), 0.0
            )
            prev_idle_suppressed = _finite_float(
                conv_state.get("idleColdReadColdMissSuppressedTs", 0.0), 0.0
            )
            sw_suppressed = handled_sw_ts > 0 and prev_suppressed < handled_sw_ts
            idle_suppressed = handled_idle_ts > 0 and prev_idle_suppressed < handled_idle_ts
            if sw_suppressed:
                cold_miss_suppressed_ts = handled_sw_ts
            if idle_suppressed:
                idle_cold_miss_suppressed_ts = handled_idle_ts
            if not sw_suppressed and not idle_suppressed:
                tier_to_emit = "cold_miss"

    suppressed_by_sibling = False
    if tier_to_emit is not None and tier_dedup_enabled:
        suppressed_by_sibling = _sibling_recently_notified(
            state_path,
            conversation_id,
            app_dir,
            now_epoch,
            our_tier=tier_to_emit,
            sibling_entry=_get_sibling_conv(),
        )

    if tier_to_emit is not None and not suppressed_by_sibling:
        if tier_to_emit == "hard_ceiling":
            if "sweet_spot" not in notified:
                notified.append("sweet_spot")
            notified.append("hard_ceiling")
            if hard_ceiling_over_max and "handoff" not in notified:
                should_claim_handoff = tier_dedup_enabled
                if should_claim_handoff:
                    if _auto_compact_notified_handoff(
                        state_path,
                        conversation_id,
                        compactions,
                        app_data_dir=app_dir,
                        sibling_entry=_get_sibling_conv(),
                    ):
                        should_claim_handoff = False
                    else:
                        armed_info = _sibling_auto_handoff_state(
                            state_path,
                            conversation_id,
                            app_dir,
                            compactions=compactions,
                            ctx_cap=ctx_cap,
                            workspace_dir=workspace_dir,
                            plugin_root=plugin_root,
                            sibling_entry=_get_sibling_conv(),
                        )
                        if armed_info.get("armed"):
                            should_claim_handoff = False
                if should_claim_handoff:
                    try:
                        _try_claim_handoff(
                            state_path,
                            conversation_id,
                            compactions,
                            now=now_epoch,
                            claim_dir=tier_claim_dir,
                            app_data_dir=app_dir,
                        )
                    except Exception:
                        pass
                notified.append("handoff")
        elif tier_to_emit == "sweet_spot":
            notified.append("sweet_spot")
        elif tier_to_emit == "handoff":
            handoff_claim_failed = False
            if tier_dedup_enabled:
                try:
                    claimed_handoff = _try_claim_handoff(
                        state_path,
                        conversation_id,
                        compactions,
                        now=now_epoch,
                        claim_dir=tier_claim_dir,
                        app_data_dir=app_dir,
                    )
                except Exception:
                    claimed_handoff = True
                if not claimed_handoff:
                    handoff_claim_failed = True
            notified.append("handoff")
            if handoff_claim_failed:
                tier_to_emit = None
        elif tier_to_emit == "cold_miss":
            notified.append("cold_miss")

    armed_handoff_emitted = handoff_armed_info is not None

    if (
        tier_to_emit is not None
        or suppressed_by_sibling
        or armed_handoff_emitted
        or last_compactions != compactions
        or conv_state.get("notified") != notified
        or conv_state.get("hardBrakeUsed") != brake_used
        or cold_miss_suppressed_ts is not None
        or idle_cold_miss_suppressed_ts is not None
        or (inferred_lang in ("zh", "en") and inferred_lang != prev_lang)
    ):
        tier_updates: Dict[str, Any] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": brake_used,
            "lastPct": round(pct, 1),
            "updatedAt": now_ts,
        }
        if cold_miss_suppressed_ts is not None:
            tier_updates["accountSwitchColdMissSuppressedTs"] = cold_miss_suppressed_ts
        if idle_cold_miss_suppressed_ts is not None:
            tier_updates["idleColdReadColdMissSuppressedTs"] = idle_cold_miss_suppressed_ts
        if tier_to_emit is not None and not suppressed_by_sibling:
            tier_updates["lastNotifiedAt"] = now_ts
            tier_updates["lastNotifiedTier"] = tier_to_emit
        elif armed_handoff_emitted:
            tier_updates["lastNotifiedAt"] = now_ts
            tier_updates["lastNotifiedTier"] = "armed"
        _commit_conversation_state(state_path, conversation_id, _with_lang(tier_updates))

    if tier_to_emit is None or suppressed_by_sibling:
        if armed_handoff_emitted and handoff_armed_info is not None:
            _record_history_event(
                app_dir,
                {
                    "ts": now_epoch,
                    "cidPrefix": conversation_id[:12],
                    "action": "handoff",
                    "tier": "armed",
                    "pct": round(pct, 1),
                    "totalInput": total_input,
                    "ctxCap": ctx_cap,
                    "cacheHitPct": round(cache_hit_pct, 1),
                },
            )
            if _coerce_notice_style(eff_cfg.get("noticeStyle", "card"), "card") != "off":
                armed_markdown = build_armed_handoff_notice(
                    metrics,
                    pct,
                    lang,
                    eff_cfg,
                    mode=str(handoff_armed_info.get("mode", "auto")),
                    trigger_tokens=handoff_armed_info.get("triggerTokens"),
                    trigger_pct=handoff_armed_info.get("triggerPct"),
                )
                if armed_markdown:
                    return {
                        "injectSteps": [
                            {
                                "systemMessage": {
                                    "systemMessage": "",
                                    "metadata": {"user_markdown": armed_markdown},
                                }
                            }
                        ]
                    }
        return {}

    _record_history_event(
        app_dir,
        {
            "ts": now_epoch,
            "cidPrefix": conversation_id[:12],
            "action": tier_to_emit,
            "tier": tier_to_emit,
            "pct": round(pct, 1),
            "totalInput": total_input,
            "ctxCap": ctx_cap,
            "cacheHitPct": round(cache_hit_pct, 1),
        },
    )

    if eff_cfg.get("desktopToast", False) and tier_to_emit == "handoff":
        toast_title, toast_body = build_toast_content(tier_to_emit, metrics, pct, lang, eff_cfg)
        _send_toast(
            app_dir,
            conversation_id,
            tier_to_emit,
            toast_title,
            toast_body,
            now=now_epoch,
            toast_sender=toast_sender,
            dry_run=dry_run,
        )

    if _coerce_notice_style(eff_cfg.get("noticeStyle", "card"), "card") == "off":
        return {}

    markdown = build_notice_markdown(tier_to_emit, metrics, pct, lang, eff_cfg, resolved)
    if not markdown:
        return {}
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
# Diagnostics (--doctor)
# ---------------------------------------------------------------------------

def _load_json_dict(path: Path) -> Dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(_read_text_with_retries(path))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _auto_compact_own_enabled(
    sibling_dirs: List[Path], workspace_dir: Optional[Path] = None
) -> bool:
    raw_env = os.environ.get("AUTO_COMPACT_ENABLED")
    if raw_env is not None and raw_env.strip() != "":
        return _parse_bool(raw_env)
    layer_files: List[Path] = [Path.home() / ".gemini" / "config" / "auto-compact.json"]
    if workspace_dir is not None:
        layer_files.append(
            Path(workspace_dir).expanduser() / ".agents" / "auto-compact.json"
        )
    layer_files.extend(Path(d) / "config.json" for d in sibling_dirs)
    for path in layer_files:
        data = _load_json_dict(path)
        if "enabled" in data and isinstance(data.get("enabled"), bool):
            return data["enabled"]
    return True


def _resolve_auto_compact_account_switch_guard(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
) -> Optional[str]:
    raw_env = os.environ.get("AUTO_COMPACT_ACCOUNT_SWITCH_GUARD")
    if raw_env is not None and raw_env.strip() != "":
        env_mode = raw_env.strip().lower()
        if env_mode in VALID_ACCOUNT_SWITCH_MODES:
            return env_mode
    candidates: List[Path] = [Path.home() / ".gemini" / "config" / "auto-compact.json"]
    if workspace_dir is not None:
        candidates.append(
            Path(workspace_dir).expanduser() / ".agents" / "auto-compact.json"
        )
    root = Path(plugin_root) if plugin_root is not None else Path(__file__).resolve().parent.parent
    bases: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root and env_root.strip():
        bases.append(Path(env_root).expanduser().parent)
    bases.append(root.parent)
    bases.append(Path.home() / ".gemini" / "config" / "plugins")
    seen_bases = set()
    seen_candidates = {str(path) for path in candidates}
    for base in bases:
        try:
            base_key = str(base.resolve())
        except Exception:
            base_key = str(base)
        if base_key in seen_bases:
            continue
        seen_bases.add(base_key)
        for folder in ("auto-compact", "antigravity-auto-compact"):
            cfg_path = base / folder / "config.json"
            key = str(cfg_path)
            if key not in seen_candidates:
                seen_candidates.add(key)
                candidates.append(cfg_path)
    for path in candidates:
        data = _load_json_dict(path)
        if "accountSwitchGuard" not in data:
            continue
        raw_mode = data.get("accountSwitchGuard")
        if isinstance(raw_mode, str) and raw_mode.strip().lower() in VALID_ACCOUNT_SWITCH_MODES:
            return raw_mode.strip().lower()
    return None


def _auto_compact_config_layer_files(
    app_data_dir: Optional[Path] = None,
    *,
    workspace_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
) -> List[Path]:
    layer_files: List[Path] = []
    root = Path(plugin_root) if plugin_root is not None else Path(__file__).resolve().parent.parent
    bases: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root and env_root.strip():
        bases.append(Path(env_root).expanduser().parent)
    bases.append(root.parent)
    bases.append(Path.home() / ".gemini" / "config" / "plugins")
    seen_bundled: set[str] = set()
    for base in bases:
        try:
            base_key = str(base.resolve())
        except Exception:
            base_key = str(base)
        if base_key in seen_bundled:
            continue
        seen_bundled.add(base_key)
        for folder in ("auto-compact", "antigravity-auto-compact"):
            layer_files.append(base / folder / "config.json")

    if workspace_dir is not None:
        layer_files.append(
            Path(workspace_dir).expanduser() / ".agents" / "auto-compact.json"
        )

    for env_key in ("AUTO_COMPACT_PLUGIN_DATA", "PLUGIN_DATA"):
        raw_data_dir = os.environ.get(env_key)
        if raw_data_dir and raw_data_dir.strip():
            layer_files.append(Path(raw_data_dir.strip()).expanduser() / "config.json")

    if app_data_dir is not None:
        app_base = Path(app_data_dir).expanduser()
        layer_files.extend(
            (
                app_base / "plugin_data" / "auto-compact" / "config.json",
                app_base / "pluginData" / "auto-compact" / "config.json",
                app_base / "auto-compact" / "config.json",
                app_base / "auto-compact.json",
                app_base / ".auto-compact.json",
            )
        )

    layer_files.append(Path.home() / ".gemini" / "config" / "auto-compact.json")

    deduped: List[Path] = []
    seen_files: set[str] = set()
    for path in layer_files:
        key = str(path)
        if key in seen_files:
            continue
        seen_files.add(key)
        deduped.append(path)
    return deduped


def _resolve_auto_compact_idle_cold_read(
    app_data_dir: Optional[Path] = None,
    *,
    workspace_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved: Dict[str, Any] = {
        "idleColdReadMode": None,
        "idleColdReadMinutes": None,
    }

    def _parse_minutes(raw: Any) -> Optional[int]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            if not math.isfinite(float(raw)):
                return None
            return _coerce_idle_cold_read_minutes(raw, 0)
        text = str(raw).strip().lower()
        if not text:
            return None
        if text in ("off", "false", "none", "null"):
            return 0
        try:
            parsed = float(text)
        except ValueError:
            return None
        if not math.isfinite(parsed):
            return None
        return _coerce_idle_cold_read_minutes(parsed, 0)

    def _apply(data: Dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        if "idleColdReadMode" in data:
            raw_mode = data.get("idleColdReadMode")
            if isinstance(raw_mode, str) and raw_mode.strip().lower() in VALID_IDLE_COLD_READ_MODES:
                resolved["idleColdReadMode"] = raw_mode.strip().lower()
        if "idleColdReadMinutes" in data:
            parsed_min = _parse_minutes(data.get("idleColdReadMinutes"))
            if parsed_min is not None:
                resolved["idleColdReadMinutes"] = parsed_min

    for path in _auto_compact_config_layer_files(
        app_data_dir, workspace_dir=workspace_dir, plugin_root=plugin_root
    ):
        data = _load_json_dict(path)
        if data:
            _apply(data)

    raw_env_mode = os.environ.get("AUTO_COMPACT_IDLE_COLD_READ_MODE")
    if raw_env_mode is not None and raw_env_mode.strip() != "":
        env_mode = raw_env_mode.strip().lower()
        if env_mode in VALID_IDLE_COLD_READ_MODES:
            resolved["idleColdReadMode"] = env_mode
    raw_env_minutes = os.environ.get("AUTO_COMPACT_IDLE_COLD_READ_MINUTES")
    if raw_env_minutes is not None and raw_env_minutes.strip() != "":
        env_minutes = _parse_minutes(raw_env_minutes)
        if env_minutes is not None:
            resolved["idleColdReadMinutes"] = env_minutes
    return resolved


def _resolve_auto_compact_auto_handoff(
    app_data_dir: Optional[Path] = None,
    *,
    workspace_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
) -> Dict[str, Any]:
    resolved: Dict[str, Any] = {
        "enabled": None,
        "autoHandoffMode": None,
        "maxAutoCompactions": None,
        "trigger": None,
    }

    def _apply(data: Dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        if "enabled" in data and isinstance(data.get("enabled"), bool):
            resolved["enabled"] = data["enabled"]
        if "autoHandoffMode" in data:
            raw_mode = data.get("autoHandoffMode")
            if isinstance(raw_mode, str) and raw_mode.strip().lower() in VALID_AUTO_HANDOFF_MODES:
                resolved["autoHandoffMode"] = raw_mode.strip().lower()
        if "maxAutoCompactions" in data:
            parsed_max = _coerce_integer_value(data.get("maxAutoCompactions"))
            if parsed_max is not None:
                resolved["maxAutoCompactions"] = max(0, parsed_max)
        if "trigger" in data:
            raw_trigger = data.get("trigger")
            if raw_trigger is not None and str(raw_trigger).strip() != "":
                resolved["trigger"] = raw_trigger

    for path in _auto_compact_config_layer_files(
        app_data_dir, workspace_dir=workspace_dir, plugin_root=plugin_root
    ):
        data = _load_json_dict(path)
        if data:
            _apply(data)

    raw_env_enabled = os.environ.get("AUTO_COMPACT_ENABLED")
    if raw_env_enabled is not None and raw_env_enabled.strip() != "":
        resolved["enabled"] = _parse_bool(raw_env_enabled)
    raw_env_mode = os.environ.get("AUTO_COMPACT_AUTO_HANDOFF_MODE")
    if raw_env_mode is not None and raw_env_mode.strip() != "":
        env_mode = raw_env_mode.strip().lower()
        if env_mode in VALID_AUTO_HANDOFF_MODES:
            resolved["autoHandoffMode"] = env_mode
    raw_env_max = os.environ.get("AUTO_COMPACT_MAX_COMPACTIONS")
    if raw_env_max is not None and raw_env_max.strip() != "":
        parsed_env_max = _coerce_integer_value(raw_env_max)
        if parsed_env_max is not None:
            resolved["maxAutoCompactions"] = max(0, parsed_env_max)
    raw_env_trigger = os.environ.get("AUTO_COMPACT_TRIGGER")
    if raw_env_trigger is not None and raw_env_trigger.strip() != "":
        resolved["trigger"] = raw_env_trigger.strip()
    return resolved


def _sibling_auto_handoff_state(
    state_path: Optional[Path],
    conversation_id: str,
    app_data_dir: Optional[Path],
    *,
    compactions: int,
    ctx_cap: int = DEFAULT_CTX_CAP,
    workspace_dir: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    sibling_entry: Optional[Dict[str, Any]] = None,
    resolved_cfg: Optional[Dict[str, Any]] = None,
    sibling_detected: Optional[bool] = None,
) -> Dict[str, Any]:
    """Resolve whether the sibling Auto Compact plugin has an armed auto-handoff.

    Mirrors auto-compact's ``auto_ho_armed`` gate: plugin installed/enabled
    (via ``detect_sibling_auto_compact``) + mode in {ask, auto}
    + maxAutoCompactions > 0 + compactions >= maxAutoCompactions + resolvable
    trigger + not already autoHandoffTriggered + no budget block.
    """
    resolved = (
        resolved_cfg
        if isinstance(resolved_cfg, dict)
        else _resolve_auto_compact_auto_handoff(
            app_data_dir, workspace_dir=workspace_dir, plugin_root=plugin_root
        )
    )
    enabled_raw = resolved.get("enabled")
    enabled = True if enabled_raw is None else bool(enabled_raw)
    mode = str(resolved.get("autoHandoffMode") or "off").strip().lower()
    if mode not in VALID_AUTO_HANDOFF_MODES:
        mode = "off"
    max_auto_raw = resolved.get("maxAutoCompactions")
    max_auto = 4
    if max_auto_raw is not None:
        parsed_max = _coerce_integer_value(max_auto_raw)
        if parsed_max is not None:
            max_auto = max(0, parsed_max)
    trigger_raw = resolved.get("trigger")
    if trigger_raw is None:
        trigger_raw = "55%"
    cap = max(1, int(ctx_cap or DEFAULT_CTX_CAP))
    trigger_tok = parse_threshold(trigger_raw, cap)
    entry: Dict[str, Any] = {}
    if isinstance(sibling_entry, dict):
        entry = sibling_entry
    elif state_path is not None and conversation_id:
        entry = _load_sibling_auto_compact_conv(
            state_path, conversation_id, app_data_dir=app_data_dir
        )
    budget_block = str(entry.get("autoHandoffBudgetBlockReason") or "").strip()
    already_triggered = bool(entry.get("autoHandoffTriggered", False))
    config_armed = (
        enabled and mode in ("ask", "auto") and max_auto > 0 and trigger_tok is not None
    )
    if config_armed:
        sibling_active = sibling_detected if isinstance(sibling_detected, bool) else None
        if sibling_active is None:
            try:
                sibling_active = detect_sibling_auto_compact(
                    plugin_root=plugin_root,
                    app_data_dir=app_data_dir,
                    workspace_dir=workspace_dir,
                )
            except Exception:
                sibling_active = False
        if not sibling_active:
            config_armed = False
    armed = (
        config_armed
        and int(compactions) >= max_auto
        and not already_triggered
        and not bool(budget_block)
    )
    return {
        "armed": armed,
        "mode": mode,
        "enabled": enabled,
        "maxAutoCompactions": max_auto,
        "trigger": trigger_raw,
        "triggerTokens": trigger_tok,
        "triggerPct": ((trigger_tok / cap) * 100.0) if trigger_tok is not None else None,
        "alreadyTriggered": already_triggered,
        "budgetBlocked": bool(budget_block),
        "suppressesManualHandoff": config_armed,
    }


def detect_sibling_auto_compact(
    plugin_root: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
) -> bool:
    root = Path(plugin_root) if plugin_root is not None else Path(__file__).resolve().parent.parent
    bases: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root and env_root.strip():
        bases.append(Path(env_root).expanduser().parent)
    bases.append(root.parent)
    bases.append(Path.home() / ".gemini" / "config" / "plugins")

    sibling_names = ("auto-compact", "antigravity-auto-compact")
    seen_bases = set()
    unique_bases: List[Path] = []
    for base in bases:
        try:
            base_key = str(base.resolve())
        except Exception:
            base_key = str(base)
        if base_key in seen_bases:
            continue
        seen_bases.add(base_key)
        unique_bases.append(base)

    host_cfg_files: List[Path] = []
    seen_host = set()
    for base in unique_bases:
        hcfg = base.parent / "config.json"
        hkey = str(hcfg)
        if hkey not in seen_host:
            seen_host.add(hkey)
            host_cfg_files.append(hcfg)
    global_host_cfg = Path.home() / ".gemini" / "config" / "config.json"
    if str(global_host_cfg) not in seen_host:
        host_cfg_files.append(global_host_cfg)

    host_config_seen = False
    disabled_plugin_names: set[str] = set()
    explicitly_disabled_names: set[str] = set()
    for hcfg in host_cfg_files:
        try:
            if not hcfg.is_file():
                continue
        except OSError:
            continue
        host_config_seen = True
        host_cfg = _load_json_dict(hcfg)
        raw_plugins = host_cfg.get("plugins")
        host_plugins: Dict[str, Any] = raw_plugins if isinstance(raw_plugins, dict) else {}
        for entry_name, entry in host_plugins.items():
            if not isinstance(entry_name, str):
                continue
            if isinstance(entry, dict) and entry.get("enabled") is False:
                disabled_plugin_names.add(entry_name)
                if entry_name in sibling_names:
                    explicitly_disabled_names.add(entry_name)

    sibling_dirs: List[Tuple[Path, set[str]]] = []
    for base in unique_bases:
        for folder in sibling_names:
            plugin_dir = base / folder
            plugin_json = plugin_dir / "plugin.json"
            try:
                if not plugin_json.is_file():
                    continue
            except OSError:
                continue
            names = {folder}
            meta_name = _load_json_dict(plugin_json).get("name")
            if isinstance(meta_name, str) and meta_name.strip():
                names.add(meta_name.strip())
            sibling_dirs.append((plugin_dir, names))

    active_dirs: List[Path] = []
    for plugin_dir, names in sibling_dirs:
        if any(name in disabled_plugin_names for name in names):
            explicitly_disabled_names.update(names)
        else:
            active_dirs.append(plugin_dir)

    if active_dirs:
        return _auto_compact_own_enabled(active_dirs, workspace_dir)
    if explicitly_disabled_names:
        return False
    if host_config_seen:
        return False

    if app_data_dir is not None:
        try:
            brain_dir = Path(app_data_dir) / "brain"
            if brain_dir.is_dir() and any(
                brain_dir.glob("*/scratch/.auto_compact_state.json")
            ):
                return _auto_compact_own_enabled([], workspace_dir)
        except Exception:
            pass
    return False


def collect_recent_conversations(app_data_dir: Path, limit: int = 8) -> List[Dict[str, Any]]:
    brain_dir = app_data_dir / "brain"
    if not brain_dir.is_dir():
        return []

    by_cid: Dict[str, Tuple[int, Dict[str, Any]]] = {}
    try:
        state_files = list(brain_dir.glob("*/scratch/.compact_guard_state.json"))
    except Exception:
        return []

    file_entries: List[Tuple[float, Path]] = []
    for sf in state_files:
        try:
            mtime = float(sf.stat().st_mtime)
        except Exception:
            mtime = 0.0
        file_entries.append((mtime, sf))
    file_entries.sort(key=lambda item: item[0], reverse=True)

    for mtime, sf in file_entries:
        data = _load_state(sf)
        fallback_ts = int(mtime)
        for cid, entry in data.items():
            if not isinstance(cid, str) or not isinstance(entry, dict):
                continue
            try:
                updated_at = int(entry.get("updatedAt", fallback_ts))
            except (TypeError, ValueError):
                updated_at = fallback_ts
            prev = by_cid.get(cid)
            if prev is None or updated_at > prev[0]:
                by_cid[cid] = (updated_at, entry)

    ranked = sorted(by_cid.items(), key=lambda kv: kv[1][0], reverse=True)[:limit]
    titles = _read_conversation_titles(app_data_dir, [cid for cid, _ in ranked])
    results: List[Dict[str, Any]] = []
    for cid, (updated_at, entry) in ranked:
        live = read_conversation_metrics(app_data_dir, cid, include_last_call_ts=False)
        item: Dict[str, Any] = {
            "conversationIdPrefix": cid[:8],
            "title": titles.get(cid, ""),
            "updatedAt": updated_at,
            "notified": entry.get("notified", []),
            "lastNotifiedTier": entry.get("lastNotifiedTier"),
            "lastNotifiedAt": entry.get("lastNotifiedAt"),
            "accountSwitchLastAction": entry.get("accountSwitchLastAction"),
            "accountSwitchLastTier": entry.get("accountSwitchLastTier"),
            "modelSwitchLastAction": entry.get("modelSwitchLastAction"),
            "modelSwitchLastTier": entry.get("modelSwitchLastTier"),
            "modelSwitchLastFrom": entry.get("modelSwitchLastFrom"),
            "modelSwitchLastTo": entry.get("modelSwitchLastTo"),
            "idleColdReadLastAction": entry.get("idleColdReadLastAction"),
            "idleColdReadLastTier": entry.get("idleColdReadLastTier"),
            "idleColdReadLastMinutes": entry.get("idleColdReadLastMinutes"),
        }
        if live is not None:
            cap = max(1, int(live["ctxCap"]))
            tot = int(live["totalInput"])
            item.update(
                {
                    "totalInput": tot,
                    "ctxCap": cap,
                    "pct": round((tot / cap) * 100.0, 1),
                    "cacheHitPct": round(float(live["cacheHitPct"]), 1),
                    "compactionCount": int(live["compactionCount"]),
                    "modelName": str(live.get("modelName", "")),
                }
            )
        else:
            item.update(
                {
                    "totalInput": None,
                    "ctxCap": None,
                    "pct": entry.get("lastPct"),
                    "cacheHitPct": None,
                    "compactionCount": int(entry.get("compactionCount", 0)),
                    "modelName": "",
                }
            )
        results.append(item)
    return results


# ---------------------------------------------------------------------------
# Incremental token-savings ROI & 5-category cache-miss attribution engine
# ---------------------------------------------------------------------------

_SAVINGS_DB_ATTRIBUTION_KEYS = (
    "newContent",
    "compactionRebuild",
    "modelSwitch",
    "idleTtlOrCold",
)
_SAVINGS_ALL_BUCKETS = (
    "newContent",
    "compactionRebuild",
    "modelSwitch",
    "accountSwitch",
    "idleTtlOrCold",
)


def _empty_attribution_buckets(keys: Tuple[str, ...]) -> Dict[str, Dict[str, int]]:
    return {key: {"calls": 0, "uncached": 0} for key in keys}


def _empty_token_savings_entry(
    mtime_ns: int, mtime: float, size: int
) -> Dict[str, Any]:
    return {
        "mtimeNs": int(mtime_ns),
        "mtime": float(mtime),
        "size": int(size),
        "compactions": 0,
        "matchedDrops": 0,
        "positiveRoiDrops": 0,
        "llmCalls": 0,
        "totalInput": 0,
        "cachedInput": 0,
        "uncachedInput": 0,
        "grossInputAvoided": 0,
        "netUncachedEquivSaved": 0,
        "attribution": _empty_attribution_buckets(_SAVINGS_DB_ATTRIBUTION_KEYS),
    }


def _is_sharp_compaction_drop(prev_ti: int, curr_ti: int) -> bool:
    return (
        prev_ti >= 40_000
        and curr_ti < prev_ti * 0.72
        and (prev_ti - curr_ti) >= 20_000
    )


def _scan_conversation_savings_db(
    db_path: Path, mtime_ns: int, mtime: float, size: int
) -> Dict[str, Any]:
    entry = _empty_token_savings_entry(mtime_ns, mtime, size)
    conn = _open_readonly_sqlite(db_path)
    if conn is None:
        return entry
    parsed: List[Dict[str, Any]] = []
    compactions = 0
    try:
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            if row and row[0] is not None
        }
        if "gen_metadata" not in tables:
            return entry
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx ASC"
        ).fetchall()
        for _idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            if not isinstance(data, (bytes, bytearray)):
                continue
            parsed_item = parse_gen_metadata(bytes(data))
            if parsed_item is not None:
                parsed.append(parsed_item)
        if "steps" in tables:
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM steps WHERE step_type = ?",
                    (COMPACTION_STEP_TYPE,),
                ).fetchone()
                if row and row[0]:
                    compactions = int(row[0])
            except Exception:
                compactions = 0
    except Exception:
        return entry
    finally:
        try:
            conn.close()
        except Exception:
            pass

    drop_indices: List[int] = []
    for i in range(1, len(parsed)):
        prev_ti = int(parsed[i - 1].get("totalInput", 0))
        curr_ti = int(parsed[i].get("totalInput", 0))
        if _is_sharp_compaction_drop(prev_ti, curr_ti):
            drop_indices.append(i)
    drop_set = set(drop_indices)

    gross_avoided = 0
    net_saved = 0
    matched_drops = 0
    positive_roi_drops = 0
    if compactions > 0 and drop_indices:
        total_rows = len(parsed)
        for pos, drop_i in enumerate(drop_indices):
            next_i = (
                drop_indices[pos + 1] if pos + 1 < len(drop_indices) else total_rows
            )
            if next_i <= drop_i:
                next_i = drop_i + 1
            seg = parsed[drop_i:next_i]
            prev_ti = int(parsed[drop_i - 1].get("totalInput", 0))
            curr_m = parsed[drop_i]
            curr_ti = int(curr_m.get("totalInput", 0))
            drop_tok = prev_ti - curr_ti
            cold_calls = sum(
                1 for x in seg[1:] if float(x.get("cacheHitPct", 0.0)) < 50.0
            )
            warm_calls = max(0, len(seg) - 1 - cold_calls)
            gross_avoided += drop_tok * len(seg)
            compact_call_est = int(0.1 * prev_ti) + 12_000
            seg_net = int(
                round(
                    drop_tok * (0.1 * warm_calls + 1.0 * cold_calls)
                    - int(curr_m.get("uncached", 0))
                    - compact_call_est
                )
            )
            net_saved += seg_net
            matched_drops += 1
            if seg_net > 0:
                positive_roi_drops += 1

    attribution = _empty_attribution_buckets(_SAVINGS_DB_ATTRIBUTION_KEYS)
    llm_calls = len(parsed)
    total_input = 0
    cached_input = 0
    uncached_input = 0
    for i, row in enumerate(parsed):
        curr_ti = int(row.get("totalInput", 0))
        cached = int(row.get("cached", 0))
        uncached = int(row.get("uncached", 0))
        total_input += curr_ti
        cached_input += cached
        uncached_input += uncached
        if curr_ti <= 0 or uncached <= 0:
            continue
        hit = float(row.get("cacheHitPct", 0.0))
        if i == 0:
            bucket = "newContent"
        elif i in drop_set:
            bucket = "compactionRebuild"
        else:
            prev_model = canonical_model_key(parsed[i - 1].get("modelName"))
            curr_model = canonical_model_key(row.get("modelName"))
            if prev_model and curr_model and prev_model != curr_model and hit < 50.0:
                bucket = "modelSwitch"
            elif hit < 50.0 and curr_ti >= 50_000:
                bucket = "idleTtlOrCold"
            else:
                bucket = "newContent"
        attribution[bucket]["calls"] += 1
        attribution[bucket]["uncached"] += uncached

    entry.update(
        {
            "compactions": compactions,
            "matchedDrops": matched_drops,
            "positiveRoiDrops": positive_roi_drops,
            "llmCalls": llm_calls,
            "totalInput": total_input,
            "cachedInput": cached_input,
            "uncachedInput": uncached_input,
            "grossInputAvoided": gross_avoided,
            "netUncachedEquivSaved": net_saved,
            "attribution": attribution,
        }
    )
    return entry


def _load_token_savings_cache(
    cache_path: Path,
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    if not cache_path.is_file():
        return {}, True
    try:
        raw = json.loads(_read_text_with_retries(cache_path))
    except Exception:
        return {}, True
    if not isinstance(raw, dict):
        return {}, True
    try:
        version = int(raw.get("schemaVersion", -1))
    except (TypeError, ValueError):
        return {}, True
    if version != TOKEN_SAVINGS_CACHE_SCHEMA_VERSION:
        return {}, True
    entries = raw.get("dbs")
    if not isinstance(entries, dict):
        return {}, True
    cleaned: Dict[str, Dict[str, Any]] = {}
    _int_fields = (
        "mtimeNs",
        "size",
        "compactions",
        "matchedDrops",
        "positiveRoiDrops",
        "llmCalls",
        "totalInput",
        "cachedInput",
        "uncachedInput",
        "grossInputAvoided",
        "netUncachedEquivSaved",
    )
    for key, value in entries.items():
        if not (
            isinstance(key, str)
            and isinstance(value, dict)
            and isinstance(value.get("attribution"), dict)
        ):
            continue
        try:
            float(value.get("mtime", 0.0))
            for fname in _int_fields:
                v = value.get(fname, 0)
                if isinstance(v, bool):
                    raise TypeError("bool")
                int(v or 0)
            for bdict in value["attribution"].values():
                if not isinstance(bdict, dict):
                    raise TypeError("bucket")
                int(bdict.get("calls", 0) or 0)
                int(bdict.get("uncached", 0) or 0)
        except (TypeError, ValueError):
            continue
        cleaned[key] = value
    return cleaned, False


def _aggregate_token_savings_window(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    conversations = 0
    compacted_conversations = 0
    compactions = 0
    matched_drops = 0
    positive_roi_drops = 0
    llm_calls = 0
    total_input = 0
    cached_input = 0
    uncached_input = 0
    gross_avoided = 0
    net_saved = 0
    for entry in entries:
        conversations += 1
        entry_compactions = int(entry.get("compactions", 0) or 0)
        if entry_compactions > 0:
            compacted_conversations += 1
        compactions += entry_compactions
        matched_drops += int(entry.get("matchedDrops", 0) or 0)
        positive_roi_drops += int(entry.get("positiveRoiDrops", 0) or 0)
        llm_calls += int(entry.get("llmCalls", 0) or 0)
        total_input += int(entry.get("totalInput", 0) or 0)
        cached_input += int(entry.get("cachedInput", 0) or 0)
        uncached_input += int(entry.get("uncachedInput", 0) or 0)
        gross_avoided += int(entry.get("grossInputAvoided", 0) or 0)
        net_saved += int(entry.get("netUncachedEquivSaved", 0) or 0)
    return {
        "conversations": conversations,
        "compactedConversations": compacted_conversations,
        "compactions": compactions,
        "matchedDrops": matched_drops,
        "positiveRoiDrops": positive_roi_drops,
        "positiveRoiPct": (
            round(positive_roi_drops / matched_drops * 100.0, 1)
            if matched_drops > 0
            else 0.0
        ),
        "llmCalls": llm_calls,
        "totalInput": total_input,
        "cachedInput": cached_input,
        "uncachedInput": uncached_input,
        "cacheHitPct": (
            round(cached_input / total_input * 100.0, 1) if total_input > 0 else 0.0
        ),
        "grossInputAvoided": gross_avoided,
        "netUncachedEquivSaved": net_saved,
    }


def compute_token_savings_and_attribution(
    app_data_dir: Path,
    *,
    history_events: Optional[List[Dict[str, Any]]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    app_dir = Path(app_data_dir)
    now_ts = float(now) if now is not None else time.time()
    cache_path = app_dir / TOKEN_SAVINGS_CACHE_FILENAME
    cached_entries, cache_missing = _load_token_savings_cache(cache_path)

    conv_dir = app_dir / "conversations"
    db_files: List[Path] = []
    try:
        if conv_dir.is_dir():
            db_files = sorted(conv_dir.glob("*.db"), key=lambda p: p.name)
    except Exception:
        db_files = []

    entries: Dict[str, Dict[str, Any]] = {}
    current_stems: set[str] = set()
    scanned_dbs = 0
    cached_dbs = 0
    for db_path in db_files:
        try:
            st = db_path.stat()
        except OSError:
            continue
        stem = db_path.stem
        current_stems.add(stem)
        mtime_ns = int(st.st_mtime_ns)
        mtime = float(st.st_mtime)
        size = int(st.st_size)
        cached_entry = cached_entries.get(stem)
        if (
            isinstance(cached_entry, dict)
            and cached_entry.get("mtimeNs") == mtime_ns
            and cached_entry.get("size") == size
            and isinstance(cached_entry.get("attribution"), dict)
        ):
            entries[stem] = cached_entry
            cached_dbs += 1
            continue
        try:
            entries[stem] = _scan_conversation_savings_db(db_path, mtime_ns, mtime, size)
        except Exception:
            entries[stem] = _empty_token_savings_entry(mtime_ns, mtime, size)
        scanned_dbs += 1

    pruned = sum(1 for stem in cached_entries if stem not in current_stems)
    if scanned_dbs > 0 or pruned > 0 or cache_missing:
        payload = {
            "schemaVersion": TOKEN_SAVINGS_CACHE_SCHEMA_VERSION,
            "dbs": entries,
        }
        try:
            if app_dir.exists() or cache_path.exists():
                with _locked_file(cache_path):
                    _atomic_write_json_file(cache_path, payload)
        except Exception:
            pass

    all_entries = list(entries.values())
    cutoff_7d = now_ts - 7 * 86_400
    cutoff_30d = now_ts - 30 * 86_400
    last7d_entries = [
        e for e in all_entries if _finite_float(e.get("mtime", 0.0), 0.0) >= cutoff_7d
    ]
    last30d_entries = [
        e for e in all_entries if _finite_float(e.get("mtime", 0.0), 0.0) >= cutoff_30d
    ]

    bucket_totals = _empty_attribution_buckets(_SAVINGS_ALL_BUCKETS)
    for entry in all_entries:
        att = entry.get("attribution")
        if not isinstance(att, dict):
            continue
        for key in _SAVINGS_DB_ATTRIBUTION_KEYS:
            bucket = att.get(key)
            if isinstance(bucket, dict):
                bucket_totals[key]["calls"] += int(bucket.get("calls", 0) or 0)
                bucket_totals[key]["uncached"] += int(bucket.get("uncached", 0) or 0)

    if history_events is None:
        try:
            events = load_history(app_dir)
        except Exception:
            events = []
    else:
        events = [e for e in history_events if isinstance(e, dict)]

    guarded_events = {
        "accountSwitchBlocked": 0,
        "accountSwitchAdvised": 0,
        "modelSwitchBlocked": 0,
        "modelSwitchAdvised": 0,
        "idleBlocked": 0,
        "idleAdvised": 0,
        "totalColdReadsGuarded": 0,
        "estimatedColdReadTokensGuarded": 0,
    }
    blocked_actions = {"switch_blocked", "model_switch_blocked", "idle_blocked"}
    for event in events:
        action = str(event.get("action") or "")
        if action == "switch_blocked":
            guarded_events["accountSwitchBlocked"] += 1
        elif action == "switch_advised":
            guarded_events["accountSwitchAdvised"] += 1
            hit_raw = event.get("cacheHitPct")
            if hit_raw is not None:
                try:
                    hit_val = float(hit_raw)
                except (TypeError, ValueError):
                    hit_val = float("nan")
                if math.isfinite(hit_val) and hit_val < 50.0:
                    bucket_totals["accountSwitch"]["calls"] += 1
                    bucket_totals["accountSwitch"]["uncached"] += int(
                        _finite_float(event.get("totalInput", 0), 0.0)
                    )
        elif action == "model_switch_blocked":
            guarded_events["modelSwitchBlocked"] += 1
        elif action == "model_switch_advised":
            guarded_events["modelSwitchAdvised"] += 1
        elif action == "idle_blocked":
            guarded_events["idleBlocked"] += 1
        elif action == "idle_advised":
            guarded_events["idleAdvised"] += 1
        if action in blocked_actions:
            guarded_events["estimatedColdReadTokensGuarded"] += int(
                _finite_float(event.get("totalInput", 0), 0.0)
            )
    guarded_events["totalColdReadsGuarded"] = sum(
        guarded_events[key]
        for key in (
            "accountSwitchBlocked",
            "accountSwitchAdvised",
            "modelSwitchBlocked",
            "modelSwitchAdvised",
            "idleBlocked",
            "idleAdvised",
        )
    )

    total_uncached = sum(
        int(bucket_totals[key]["uncached"]) for key in _SAVINGS_ALL_BUCKETS
    )
    buckets_out: Dict[str, Dict[str, Any]] = {}
    for key in _SAVINGS_ALL_BUCKETS:
        calls = int(bucket_totals[key]["calls"])
        uncached = int(bucket_totals[key]["uncached"])
        buckets_out[key] = {
            "calls": calls,
            "uncached": uncached,
            "sharePct": (
                round(uncached / total_uncached * 100.0, 1)
                if total_uncached > 0
                else 0.0
            ),
        }

    return {
        "schemaVersion": TOKEN_SAVINGS_CACHE_SCHEMA_VERSION,
        "cacheStats": {
            "scannedDbs": scanned_dbs,
            "cachedDbs": cached_dbs,
            "totalDbs": len(entries),
        },
        "tokenSavingsSummary": {
            "last7d": _aggregate_token_savings_window(last7d_entries),
            "last30d": _aggregate_token_savings_window(last30d_entries),
            "lifetime": _aggregate_token_savings_window(all_entries),
            "methodology": "dual_metric_uncached_equiv",
        },
        "cacheMissAttribution": {
            "totalUncached": total_uncached,
            "buckets": buckets_out,
            "guardedEvents": guarded_events,
        },
    }


def _resolve_preview_map(cfg: Dict[str, Any], ctx_cap: int) -> Dict[str, str]:
    return {
        k: format_threshold_label(cfg.get(k), parse_threshold(cfg.get(k), ctx_cap), ctx_cap)
        for k in _PREVIEW_THRESHOLD_KEYS
    }


def compute_health_warnings(
    cfg: Dict[str, Any],
    *,
    ls_log_found: Optional[bool] = None,
    ctx_cap: int = DEFAULT_CTX_CAP,
    sibling_auto_compact_detected: bool = False,
    sibling_account_switch_guard: Optional[str] = None,
    sibling_idle_cold_read_mode: Optional[str] = None,
    sibling_idle_cold_read_minutes: Optional[int] = None,
    sibling_auto_handoff_mode: Optional[str] = None,
    sibling_auto_handoff_suppresses_manual: bool = False,
) -> List[Dict[str, str]]:
    warnings: List[Dict[str, str]] = []
    if not isinstance(cfg, dict):
        return warnings

    seen_codes: set[str] = set()

    def _add(code: str, en: str, zh: str) -> None:
        if code in seen_codes:
            return
        seen_codes.add(code)
        warnings.append({"code": code, "severity": "warn", "en": en, "zh": zh})

    caps: List[int] = []
    for candidate in (ctx_cap, DEFAULT_CTX_CAP, 200_000):
        try:
            cap_val = max(1, int(candidate))
        except (TypeError, ValueError):
            continue
        if cap_val not in caps:
            caps.append(cap_val)

    reset_raw = cfg.get("resetBelow")
    sweet_raw = cfg.get("sweetSpot")
    hard_raw = cfg.get("hardCeiling")
    sw_raw = cfg.get("accountSwitchThreshold", "40%")
    sw_mode = _coerce_account_switch_mode(cfg.get("accountSwitchGuard", "guard"), "guard")
    ms_raw = cfg.get("modelSwitchThreshold", "35%")
    ms_mode = _coerce_model_switch_mode(cfg.get("modelSwitchGuard", "guard"), "guard")

    for cap in caps:
        reset_tok = parse_threshold(reset_raw, cap)
        sweet_tok = parse_threshold(sweet_raw, cap)
        hard_tok = parse_threshold(hard_raw, cap)
        sw_tok = parse_threshold(sw_raw, cap)
        ms_tok = parse_threshold(ms_raw, cap)
        if reset_tok is not None and sweet_tok is not None and reset_tok >= sweet_tok:
            reset_lbl = format_threshold_label(reset_raw, reset_tok, cap)
            sweet_lbl = format_threshold_label(sweet_raw, sweet_tok, cap)
            _add(
                "reset_above_sweet",
                f"resetBelow ({reset_lbl}) is at or above sweetSpot ({sweet_lbl}); fresh sweet-spot notices will be reset right after compaction.",
                f"resetBelow（{reset_lbl}）大于或等于 sweetSpot（{sweet_lbl}），压缩后甜品区提醒会被立即重置。",
            )
        if sweet_tok is not None and hard_tok is not None and sweet_tok >= hard_tok:
            sweet_lbl = format_threshold_label(sweet_raw, sweet_tok, cap)
            hard_lbl = format_threshold_label(hard_raw, hard_tok, cap)
            _add(
                "sweet_above_hard",
                f"sweetSpot ({sweet_lbl}) is at or above hardCeiling ({hard_lbl}); the hard ceiling will shadow sweet-spot notices.",
                f"sweetSpot（{sweet_lbl}）大于或等于 hardCeiling（{hard_lbl}），硬上限会覆盖甜品区提醒。",
            )
        if sw_mode != "off" and sw_tok is not None and hard_tok is not None and sw_tok > hard_tok:
            sw_lbl = format_threshold_label(sw_raw, sw_tok, cap)
            hard_lbl = format_threshold_label(hard_raw, hard_tok, cap)
            _add(
                "switch_above_hard",
                f"accountSwitchThreshold ({sw_lbl}) is above hardCeiling ({hard_lbl}); account-switch guard will only trigger after the hard ceiling.",
                f"accountSwitchThreshold（{sw_lbl}）高于 hardCeiling（{hard_lbl}），换号冷读保护只会在超过硬上限后才触发。",
            )
        if ms_mode != "off" and ms_tok is not None and hard_tok is not None and ms_tok > hard_tok:
            ms_lbl = format_threshold_label(ms_raw, ms_tok, cap)
            hard_lbl = format_threshold_label(hard_raw, hard_tok, cap)
            _add(
                "model_switch_above_hard",
                f"modelSwitchThreshold ({ms_lbl}) is above hardCeiling ({hard_lbl}); model-switch guard will only trigger after the hard ceiling.",
                f"modelSwitchThreshold（{ms_lbl}）高于 hardCeiling（{hard_lbl}），换模型冷读保护只会在超过硬上限后才触发。",
            )

    if sw_mode != "off" and ls_log_found is False:
        _add(
            "ls_log_missing",
            "Account-switch guard is enabled but language_server.log was not found; set COMPACT_GUARD_LS_LOG_PATH or check the log path.",
            "换号冷读保护已启用，但未找到 language_server.log；请设置 COMPACT_GUARD_LS_LOG_PATH 或检查日志路径。",
        )

    if sibling_auto_compact_detected and isinstance(sibling_account_switch_guard, str):
        sibling_sw_mode = sibling_account_switch_guard.strip().lower()
        if sibling_sw_mode in VALID_ACCOUNT_SWITCH_MODES and (
            (sw_mode == "guard") != (sibling_sw_mode == "guard")
        ):
            _add(
                "dual_plugin_account_switch_conflict",
                f"compact-guard and auto-compact are both active but accountSwitchGuard differs (compact-guard='{sw_mode}', auto-compact='{sibling_sw_mode}'); one plugin may block turns independently while the other only advises or is off. Align both settings to avoid surprising blocks.",
                f"compact-guard 与 auto-compact 同时启用，但 accountSwitchGuard 设置不一致（compact-guard='{sw_mode}'，auto-compact='{sibling_sw_mode}'）；一个插件会独立拦截发送，而另一个仅提示或已关闭。请将两侧设置对齐，避免意外拦截。",
            )

    idle_minutes = _coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_mode = _coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise")
    idle_threshold_raw = cfg.get("idleColdReadThreshold", "35%")

    if sibling_auto_compact_detected and sibling_idle_cold_read_mode is not None:
        sibling_idle_mode = _coerce_idle_cold_read_mode(
            sibling_idle_cold_read_mode, "advise"
        )
        sibling_idle_minutes = _coerce_idle_cold_read_minutes(
            sibling_idle_cold_read_minutes, 0
        )
        if (
            sibling_idle_mode == "guard"
            and sibling_idle_minutes > 0
            and (idle_mode != "guard" or idle_minutes <= 0)
        ):
            _add(
                "dual_plugin_idle_cold_read_conflict",
                f"compact-guard and auto-compact are both active but idle cold-read guard differs (compact-guard='{idle_mode}', {idle_minutes}m; auto-compact='{sibling_idle_mode}', {sibling_idle_minutes}m); auto-compact may block idle turns independently while compact-guard only advises or is off. Align both idleColdReadMode/idleColdReadMinutes settings to avoid surprising blocks.",
                f"compact-guard 与 auto-compact 同时启用，但闲置冷读保护设置不一致（compact-guard='{idle_mode}'，{idle_minutes} 分钟；auto-compact='{sibling_idle_mode}'，{sibling_idle_minutes} 分钟）；auto-compact 会独立拦截闲置后的发送，而 compact-guard 仅提示或已关闭。请对齐两侧 idleColdReadMode/idleColdReadMinutes 设置，避免意外拦截。",
            )

    if (
        sibling_auto_compact_detected
        and sibling_auto_handoff_suppresses_manual
        and isinstance(sibling_auto_handoff_mode, str)
        and sibling_auto_handoff_mode.strip().lower() in ("ask", "auto")
    ):
        ho_mode = sibling_auto_handoff_mode.strip().lower()
        _add(
            "dual_plugin_auto_handoff_suppression",
            f"compact-guard and auto-compact are both active and auto-compact autoHandoffMode='{ho_mode}' suppresses compact-guard manual handoff notices; at the compaction limit compact-guard defers (no handoff claim, manual notice, or toast) so auto-compact's armed handoff takes over.",
            f"compact-guard 与 auto-compact 同时启用，且 auto-compact 的 autoHandoffMode='{ho_mode}' 会抑制 compact-guard 的手动交接提醒；达到压缩上限时 compact-guard 让位（不抢占交接锁，也不再发出手动提醒或桌面通知），由 auto-compact 已就绪的自动交接接管。",
        )

    def _check_idle_contradictions(
        minutes: int,
        mode: str,
        threshold_raw: Any,
        model_label: Optional[str] = None,
    ) -> None:
        suffix_en = f" for model '{model_label}'" if model_label else ""
        suffix_zh = f"（模型 {model_label}）" if model_label else ""
        if minutes > 0 and mode == "off":
            _add(
                "idle_mode_off_with_minutes",
                f"idleColdReadMinutes is {minutes}{suffix_en} but idleColdReadMode is 'off'; the idle cold-read guard will never fire.",
                f"idleColdReadMinutes 为 {minutes}{suffix_zh}，但 idleColdReadMode 为 off，闲置冷读保护不会生效。",
            )
        if minutes > 0 and mode != "off":
            if any(
                parse_threshold(threshold_raw, cap) is None for cap in (512_000, 200_000)
            ):
                _add(
                    "idle_threshold_off_with_minutes",
                    f"idleColdReadMinutes is enabled{suffix_en} but idleColdReadThreshold resolves to off; the idle cold-read guard will never fire.",
                    f"idleColdReadMinutes 已启用{suffix_zh}，但 idleColdReadThreshold 解析为 off，闲置冷读保护不会生效。",
                )

    _check_idle_contradictions(idle_minutes, idle_mode, idle_threshold_raw)

    by_model = cfg.get("thresholdsByModel")
    if isinstance(by_model, dict):
        for pattern, overrides in by_model.items():
            if not isinstance(pattern, str) or not pattern.strip():
                continue
            if not isinstance(overrides, dict):
                continue
            model_minutes = idle_minutes
            if "idleColdReadMinutes" in overrides:
                model_minutes = _coerce_idle_cold_read_minutes(
                    overrides.get("idleColdReadMinutes"), idle_minutes
                )
            model_mode = idle_mode
            if "idleColdReadMode" in overrides:
                model_mode = _coerce_idle_cold_read_mode(
                    overrides.get("idleColdReadMode"), idle_mode
                )
            model_threshold = overrides.get(
                "idleColdReadThreshold", idle_threshold_raw
            )
            _check_idle_contradictions(
                model_minutes, model_mode, model_threshold, pattern.strip()
            )
    return warnings


def _most_recent_active_conversation_id(app_data_dir: Path) -> str:
    brain_dir = Path(app_data_dir) / "brain"
    best: Optional[Tuple[int, str]] = None
    try:
        if brain_dir.is_dir():
            state_files = list(brain_dir.glob("*/scratch/.compact_guard_state.json"))
            for sf in state_files:
                try:
                    mtime = float(sf.stat().st_mtime)
                except Exception:
                    mtime = 0.0
                data = _load_state(sf)
                fallback_ts = int(mtime)
                for cid, entry in data.items():
                    if not isinstance(cid, str) or not isinstance(entry, dict):
                        continue
                    try:
                        updated_at = int(entry.get("updatedAt", fallback_ts))
                    except (TypeError, ValueError):
                        updated_at = fallback_ts
                    try:
                        if not (Path(app_data_dir) / "conversations" / f"{cid}.db").is_file():
                            continue
                    except OSError:
                        continue
                    if best is None or updated_at > best[0]:
                        best = (updated_at, cid)
    except Exception:
        best = None
    if best is not None:
        return best[1]
    try:
        conv_dir = Path(app_data_dir) / "conversations"
        if not conv_dir.is_dir():
            return ""
        dbs: List[Tuple[float, Path]] = []
        for db in conv_dir.glob("*.db"):
            try:
                if db.is_file():
                    dbs.append((float(db.stat().st_mtime), db))
            except OSError:
                continue
        if not dbs:
            return ""
        dbs.sort(key=lambda item: item[0], reverse=True)
        return dbs[0][1].stem
    except Exception:
        return ""


def _probe_last_call_ts(app_data_dir: Path) -> Dict[str, Any]:
    probe: Dict[str, Any] = {"checked": False, "ok": False, "cidPrefix": ""}
    try:
        cid = _most_recent_active_conversation_id(app_data_dir)
        if not cid:
            return probe
        probe["cidPrefix"] = cid[:12]
        probe["checked"] = True
        metrics = read_conversation_metrics(app_data_dir, cid, include_last_call_ts=True)
        if not isinstance(metrics, dict):
            return probe
        raw_ts = metrics.get("lastLlmCallTs")
        if raw_ts is None:
            return probe
        ts_val = float(raw_ts)
        probe["ok"] = math.isfinite(ts_val) and ts_val > 0
        return probe
    except Exception:
        return probe


def build_doctor_report(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
    ls_log_path: Optional[Any] = None,
    now: Optional[float] = None,
    _preloaded: Optional[Tuple[Dict[str, Any], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if _preloaded is not None:
        cfg, sources = _preloaded
    else:
        cfg, sources = _load_config_with_sources(
            plugin_root=plugin_root,
            workspace_dir=workspace_dir,
            user_cfg_file=user_cfg_file,
        )
    app_dir = app_data_dir if app_data_dir is not None else (Path.home() / ".gemini" / "antigravity")

    effective_log = (
        Path(ls_log_path).expanduser() if ls_log_path is not None else language_server_log_path()
    )
    log_found = effective_log.is_file()
    env_override_present = bool(os.environ.get("COMPACT_GUARD_LS_LOG_PATH", "").strip())
    override_supplied = ls_log_path is not None or env_override_present
    sw_cache = app_dir / ".agy_last_account_switch.json"
    cache_arg: Optional[Path] = None if override_supplied else sw_cache
    sw_event: Optional[Dict[str, Any]] = None
    try:
        if override_supplied or log_found:
            sw_event = detect_latest_account_switch(
                effective_log, now=now, cache_path=cache_arg, write_cache=False
            )
        else:
            sw_event = detect_latest_account_switch(
                None, now=now, cache_path=cache_arg, write_cache=False
            )
    except Exception:
        sw_event = None

    import platform

    account_sw_guard = _coerce_account_switch_mode(
        cfg.get("accountSwitchGuard", "guard"), "guard"
    )
    account_sw_threshold = cfg.get("accountSwitchThreshold", "40%")
    model_sw_guard = _coerce_model_switch_mode(
        cfg.get("modelSwitchGuard", "guard"), "guard"
    )
    model_sw_threshold = cfg.get("modelSwitchThreshold", "35%")
    idle_mode = _coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise")
    idle_minutes = _coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_threshold = cfg.get("idleColdReadThreshold", "35%")
    history_events = load_history(app_dir)
    sibling_detected = detect_sibling_auto_compact(
        plugin_root=plugin_root,
        app_data_dir=app_dir,
        workspace_dir=workspace_dir,
    )
    sibling_sw_guard = (
        _resolve_auto_compact_account_switch_guard(
            plugin_root=plugin_root, workspace_dir=workspace_dir
        )
        if sibling_detected
        else None
    )
    sibling_idle_cfg = (
        _resolve_auto_compact_idle_cold_read(
            app_dir, workspace_dir=workspace_dir, plugin_root=plugin_root
        )
        if sibling_detected
        else {"idleColdReadMode": None, "idleColdReadMinutes": None}
    )
    sibling_auto_handoff_status: Dict[str, Any] = {
        "enabled": None,
        "mode": None,
        "maxAutoCompactions": None,
        "trigger": None,
        "triggerResolvedOn512k": None,
        "triggerResolvedOn200k": None,
        "suppressesManualHandoff": False,
    }
    if sibling_detected:
        sibling_handoff_cfg = _resolve_auto_compact_auto_handoff(
            app_dir, workspace_dir=workspace_dir, plugin_root=plugin_root
        )
        sibling_handoff_state = _sibling_auto_handoff_state(
            None,
            "",
            app_dir,
            compactions=0,
            ctx_cap=DEFAULT_CTX_CAP,
            plugin_root=plugin_root,
            resolved_cfg=sibling_handoff_cfg,
            sibling_detected=sibling_detected,
        )
        sibling_trigger_raw = sibling_handoff_state.get("trigger")
        sibling_auto_handoff_status = {
            "enabled": bool(sibling_handoff_state.get("enabled", True)),
            "mode": sibling_handoff_state.get("mode"),
            "maxAutoCompactions": int(sibling_handoff_state.get("maxAutoCompactions", 4)),
            "trigger": sibling_trigger_raw,
            "triggerResolvedOn512k": parse_threshold(sibling_trigger_raw, 512_000),
            "triggerResolvedOn200k": parse_threshold(sibling_trigger_raw, 200_000),
            "suppressesManualHandoff": bool(
                sibling_handoff_state.get("suppressesManualHandoff")
            ),
        }
    _prune_stale_claims_for_app(app_dir, now=now)
    recent_convs = collect_recent_conversations(app_dir, limit=8)
    try:
        token_savings = compute_token_savings_and_attribution(
            app_dir, history_events=history_events, now=now
        )
    except Exception:
        token_savings = None
    return {
        "version": VERSION,
        "pythonVersion": platform.python_version(),
        "stdoutEncoding": getattr(sys.stdout, "encoding", None) or "unknown",
        "platform": platform.platform(),
        "noticeStyle": cfg.get("noticeStyle", "card"),
        "desktopToast": bool(cfg.get("desktopToast", False)),
        "accountSwitchGuard": account_sw_guard,
        "accountSwitchStatus": {
            "guardMode": account_sw_guard,
            "threshold": account_sw_threshold,
            "resolvedOn512k": parse_threshold(account_sw_threshold, 512_000),
            "resolvedOn200k": parse_threshold(account_sw_threshold, 200_000),
            "resolvedLabelOn512k": format_threshold_label(
                account_sw_threshold,
                parse_threshold(account_sw_threshold, 512_000),
                512_000,
            ),
            "resolvedLabelOn200k": format_threshold_label(
                account_sw_threshold,
                parse_threshold(account_sw_threshold, 200_000),
                200_000,
            ),
            "logPath": str(effective_log),
            "logFound": log_found,
            "lastSwitchTimestamp": (
                sw_event.get("timestamp") if isinstance(sw_event, dict) else None
            ),
            "lastSwitchAttempt": (
                sw_event.get("attempt") if isinstance(sw_event, dict) else None
            ),
        },
        "modelSwitchGuard": model_sw_guard,
        "modelSwitchStatus": {
            "mode": model_sw_guard,
            "threshold": model_sw_threshold,
            "resolvedOn512k": parse_threshold(model_sw_threshold, 512_000),
            "resolvedOn200k": parse_threshold(model_sw_threshold, 200_000),
            "resolvedLabelOn512k": format_threshold_label(
                model_sw_threshold,
                parse_threshold(model_sw_threshold, 512_000),
                512_000,
            ),
            "resolvedLabelOn200k": format_threshold_label(
                model_sw_threshold,
                parse_threshold(model_sw_threshold, 200_000),
                200_000,
            ),
        },
        "idleColdReadStatus": {
            "mode": idle_mode,
            "minutes": idle_minutes,
            "threshold": idle_threshold,
            "resolvedOn512k": parse_threshold(idle_threshold, 512_000),
            "resolvedOn200k": parse_threshold(idle_threshold, 200_000),
            "resolvedLabelOn512k": format_threshold_label(
                idle_threshold,
                parse_threshold(idle_threshold, 512_000),
                512_000,
            ),
            "resolvedLabelOn200k": format_threshold_label(
                idle_threshold,
                parse_threshold(idle_threshold, 200_000),
                200_000,
            ),
        },
        "healthWarnings": compute_health_warnings(
            cfg,
            ls_log_found=log_found,
            ctx_cap=DEFAULT_CTX_CAP,
            sibling_auto_compact_detected=sibling_detected,
            sibling_account_switch_guard=sibling_sw_guard,
            sibling_idle_cold_read_mode=sibling_idle_cfg.get("idleColdReadMode"),
            sibling_idle_cold_read_minutes=sibling_idle_cfg.get("idleColdReadMinutes"),
            sibling_auto_handoff_mode=sibling_auto_handoff_status.get("mode"),
            sibling_auto_handoff_suppresses_manual=bool(
                sibling_auto_handoff_status.get("suppressesManualHandoff")
            ),
        ),
        "configSources": sources,
        "effectiveConfig": cfg,
        "resolvedOn512k": _resolve_preview_map(cfg, 512_000),
        "resolvedOn200k": _resolve_preview_map(cfg, 200_000),
        "recentHistory": history_events,
        "historySummary": summarize_history(history_events),
        "siblingAutoCompactDetected": sibling_detected,
        "siblingAutoHandoff": sibling_auto_handoff_status,
        "lastCallTsProbe": _probe_last_call_ts(app_dir),
        "recentConversations": recent_convs,
        "tokenSavingsSummary": (
            token_savings.get("tokenSavingsSummary")
            if isinstance(token_savings, dict)
            else None
        ),
        "cacheMissAttribution": (
            token_savings.get("cacheMissAttribution")
            if isinstance(token_savings, dict)
            else None
        ),
        "tokenSavingsCacheStats": (
            token_savings.get("cacheStats")
            if isinstance(token_savings, dict)
            else None
        ),
    }


# ---------------------------------------------------------------------------
# User-friendly CLI configurator (--show / --set key=val / --reset / --doctor)
# ---------------------------------------------------------------------------

def _extract_cwd_arg(argv: List[str]) -> Optional[Path]:
    for idx, arg in enumerate(argv):
        if arg == "--cwd" and idx + 1 < len(argv):
            return Path(argv[idx + 1]).expanduser()
        if arg.startswith("--cwd="):
            val = arg.split("=", 1)[1].strip()
            if val:
                return Path(val).expanduser()
    return None


def _validate_cli_threshold(key: str, raw: Any) -> Any:
    if isinstance(raw, bool):
        raise ValueError(f"'{key}' must be a percentage, token count, or 'off'")
    if isinstance(raw, (int, float)):
        if not math.isfinite(float(raw)):
            raise ValueError(f"'{key}' must be a finite number")
        if raw == 0:
            return "off"
        if raw < 0:
            raise ValueError(f"'{key}' must be greater than zero (or 'off')")
        return int(raw) if float(raw).is_integer() else raw
    text = str(raw).strip()
    if not text:
        raise ValueError(f"'{key}' cannot be empty; use 'off' to disable")
    low = text.lower()
    if low in ("off", "none", "null", "false", "0"):
        return "off"
    match = _THRESH_RE.match(text)
    if not match:
        raise ValueError(f"invalid threshold {raw!r}; use e.g. '48%', '260K', or 'off'")
    num = float(match.group(1))
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"'{key}' must be greater than zero (or 'off')")
    unit = (match.group(2) or "").lower()
    if unit == "%" and num > 100:
        raise ValueError(f"'{key}' percentage must be <= 100")
    if text.isdigit():
        return int(text)
    return text


def _coerce_cli_value(key: str, raw: str) -> Any:
    key = _LEGACY_KEY_MAP.get(key, key)
    if key == "thresholdsByModel":
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("thresholdsByModel must be a JSON object")
        cleaned: Dict[str, Any] = {}
        seen_patterns: set[str] = set()
        for pattern, overrides in parsed.items():
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError("thresholdsByModel patterns must be non-empty strings")
            pattern_key = pattern.strip().lower()
            if pattern_key in seen_patterns:
                raise ValueError(
                    f"duplicate thresholdsByModel model key '{pattern.strip()}'"
                )
            seen_patterns.add(pattern_key)
            if overrides is None:
                cleaned[pattern.strip()] = None
                continue
            if not isinstance(overrides, dict):
                raise ValueError(f"thresholdsByModel['{pattern}'] must be an object")
            entry: Dict[str, Any] = {}
            for raw_ok, ov in overrides.items():
                if not isinstance(raw_ok, str):
                    raise ValueError("thresholdsByModel override keys must be strings")
                canon = _LEGACY_KEY_MAP.get(raw_ok.strip(), raw_ok.strip())
                if canon not in _MODEL_OVERRIDE_KEYS:
                    raise ValueError(
                        f"unknown model override key '{raw_ok}'. Allowed: {', '.join(_MODEL_OVERRIDE_KEYS)}"
                    )
                if canon in _THRESHOLD_KEYS:
                    entry[canon] = _validate_cli_threshold(canon, ov)
                elif canon == "coldMissMaxHitPct":
                    if isinstance(ov, bool) or not isinstance(ov, (int, float)) or not math.isfinite(float(ov)):
                        raise ValueError(f"'{canon}' must be a finite number")
                    entry[canon] = _coerce_hit_pct(ov, 20)
                elif canon == "maxCompactionsBeforeHandoff":
                    parsed_override_comp = _coerce_integer_value(ov)
                    if parsed_override_comp is None:
                        raise ValueError(f"'{canon}' must be a finite integer")
                    entry[canon] = max(0, parsed_override_comp)
                elif canon == "idleColdReadMinutes":
                    parsed_override_idle: Optional[int] = None
                    if isinstance(ov, str):
                        if ov.strip().lower() in ("off", "false", "none", "null"):
                            parsed_override_idle = 0
                        else:
                            parsed_override_idle = _coerce_integer_value(ov)
                    elif not isinstance(ov, bool):
                        parsed_override_idle = _coerce_integer_value(ov)
                    if (
                        parsed_override_idle is None
                        or parsed_override_idle < 0
                        or parsed_override_idle > 1440
                    ):
                        raise ValueError(f"'{canon}' must be an integer between 0 and 1440")
                    entry[canon] = parsed_override_idle
                elif canon == "modelSwitchGuard":
                    if not isinstance(ov, str) or ov.strip().lower() not in VALID_MODEL_SWITCH_MODES:
                        raise ValueError(
                            f"'{canon}' must be one of: {', '.join(VALID_MODEL_SWITCH_MODES)}"
                        )
                    entry[canon] = ov.strip().lower()
                elif canon == "idleColdReadMode":
                    if not isinstance(ov, str) or ov.strip().lower() not in VALID_IDLE_COLD_READ_MODES:
                        raise ValueError(
                            f"'{canon}' must be one of: {', '.join(VALID_IDLE_COLD_READ_MODES)}"
                        )
                    entry[canon] = ov.strip().lower()
            cleaned[pattern.strip()] = entry
        return cleaned

    low = raw.strip().lower()
    if key == "noticeStyle":
        if low not in VALID_NOTICE_STYLES:
            raise ValueError(f"must be one of: {', '.join(VALID_NOTICE_STYLES)}")
        return low
    if key == "accountSwitchGuard":
        if low not in VALID_ACCOUNT_SWITCH_MODES:
            raise ValueError(f"must be one of: {', '.join(VALID_ACCOUNT_SWITCH_MODES)}")
        return low
    if key == "modelSwitchGuard":
        if low not in VALID_MODEL_SWITCH_MODES:
            raise ValueError(f"must be one of: {', '.join(VALID_MODEL_SWITCH_MODES)}")
        return low
    if key == "idleColdReadMode":
        if low not in VALID_IDLE_COLD_READ_MODES:
            raise ValueError(f"must be one of: {', '.join(VALID_IDLE_COLD_READ_MODES)}")
        return low
    if key == "idleColdReadMinutes":
        if low in ("off", "none", "null", "false"):
            return 0
        try:
            num = float(low)
        except ValueError:
            raise ValueError("must be an integer between 0 and 1440 (or 'off')")
        if not math.isfinite(num) or not num.is_integer():
            raise ValueError("must be an integer between 0 and 1440 (or 'off')")
        ival = int(num)
        if ival < 0 or ival > 1440:
            raise ValueError("must be an integer between 0 and 1440 (or 'off')")
        return ival
    if key == "language":
        if low not in VALID_LANGUAGES:
            raise ValueError(f"must be one of: {', '.join(VALID_LANGUAGES)}")
        return low
    if key in (
        "desktopToast",
        "skipSubagents",
        "hardBrake",
        "deduplicateWithAutoCompact",
        "coldMissEnabled",
    ):
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError("must be true or false")
    if key == "maxCompactionsBeforeHandoff":
        parsed_cli_int = _coerce_integer_value(raw)
        if parsed_cli_int is None:
            raise ValueError("must be a non-negative integer")
        return max(0, parsed_cli_int)
    if key == "coldMissMaxHitPct":
        text = raw.strip()
        if text.lower().endswith("%"):
            text = text[:-1].strip()
        try:
            num = float(text)
        except ValueError:
            raise ValueError("must be a number between 0 and 100")
        if not math.isfinite(num):
            raise ValueError("must be a finite number")
        return _coerce_hit_pct(num, 20)
    if key in _THRESHOLD_KEYS:
        return _validate_cli_threshold(key, raw)
    return raw.strip()


def run_cli_config(
    argv: List[str],
    user_cfg_file: Optional[Path] = None,
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> int:
    ufile = user_cfg_file if user_cfg_file is not None else user_config_path()
    ws_dir = workspace_dir if workspace_dir is not None else (_extract_cwd_arg(argv) or Path.cwd())

    if "--doctor" in argv:
        report = build_doctor_report(
            plugin_root=plugin_root,
            workspace_dir=ws_dir,
            user_cfg_file=ufile,
            app_data_dir=app_data_dir,
        )
        _write_cli_output(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if "--reset" in argv:
        with _locked_file(ufile):
            if ufile.is_file():
                _unlink_with_retry(ufile)
        _write_cli_output(
            json.dumps(
                {
                    "status": "reset",
                    "userConfigPath": str(ufile),
                    "effective": load_config(
                        plugin_root=plugin_root, workspace_dir=ws_dir, user_cfg_file=ufile
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if "--set" in argv:
        updates: Dict[str, Any] = {}
        i = 0
        while i < len(argv):
            if argv[i] == "--set":
                if i + 1 >= len(argv):
                    _write_cli_error("Missing key=value argument after --set")
                    return 2
                pair = argv[i + 1]
                if "=" not in pair:
                    _write_cli_error(f"Invalid --set argument (expected key=value): {pair}")
                    return 2
                raw_key, v = pair.split("=", 1)
                k = _LEGACY_KEY_MAP.get(raw_key.strip(), raw_key.strip())
                if k not in DEFAULT_CONFIG:
                    _write_cli_error(
                        f"Unknown config key '{k}'. Valid keys: {', '.join(DEFAULT_CONFIG.keys())}"
                    )
                    return 2
                try:
                    coerced = _coerce_cli_value(k, v)
                except (ValueError, json.JSONDecodeError) as exc:
                    _write_cli_error(f"Invalid value for '{k}': {exc}")
                    return 2
                updates[k] = coerced
                i += 2
            elif argv[i] == "--cwd":
                i += 2
            else:
                i += 1
        try:
            with _locked_file(ufile):
                existing: Dict[str, Any] = {}
                if ufile.is_file():
                    try:
                        loaded_existing = json.loads(_read_text_with_retries(ufile))
                        if isinstance(loaded_existing, dict):
                            existing = loaded_existing
                    except Exception:
                        existing = {}
                for k, coerced in updates.items():
                    existing[k] = coerced
                    for legacy_key, canonical_key in _LEGACY_KEY_MAP.items():
                        if canonical_key == k and legacy_key in existing:
                            existing.pop(legacy_key, None)
                _atomic_write_json_file(ufile, existing, trailing_newline=True)
        except Exception as exc:
            _write_cli_error(f"Could not write user config '{ufile}': {exc}")
            return 1
        _write_cli_output(
            json.dumps(
                {
                    "status": "updated",
                    "userConfigPath": str(ufile),
                    "updated": updates,
                    "effective": load_config(
                        plugin_root=plugin_root, workspace_dir=ws_dir, user_cfg_file=ufile
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if "--show" in argv:
        cfg = load_config(plugin_root=plugin_root, workspace_dir=ws_dir, user_cfg_file=ufile)
        _write_cli_output(
            json.dumps(
                {
                    "version": VERSION,
                    "userConfigPath": str(ufile),
                    "userConfigExists": ufile.is_file(),
                    "noticeStyle": cfg.get("noticeStyle", "card"),
                    "desktopToast": bool(cfg.get("desktopToast", False)),
                    "effective": cfg,
                    "resolvedOn512k": _resolve_preview_map(cfg, 512_000),
                    "resolvedOn200k": _resolve_preview_map(cfg, 200_000),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return -1


def main() -> int:
    if len(sys.argv) > 1 and any(
        a in ("--show", "--set", "--reset", "--doctor") for a in sys.argv[1:]
    ):
        return run_cli_config(sys.argv[1:])
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw and raw.strip() else {}
        result = evaluate_hook(payload)
        _write_hook_json(result)
    except Exception:
        _write_hook_json({})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
