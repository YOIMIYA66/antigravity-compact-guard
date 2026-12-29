#!/usr/bin/env python3
"""Compact Guard v1.6.0: Zero-injection, ban-safe, fully customizable context advisor.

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


VERSION = "1.6.0"
VALID_NOTICE_STYLES = ("card", "compact", "detailed", "off")
VALID_ACCOUNT_SWITCH_MODES = ("guard", "advise", "off")
VALID_IDLE_COLD_READ_MODES = ("advise", "guard", "off")
VALID_LANGUAGES = ("auto", "zh", "en")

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
    "idleColdReadThreshold",
    "idleColdReadMinutes",
)

_PREVIEW_THRESHOLD_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
    "accountSwitchThreshold",
    "idleColdReadThreshold",
)

_THRESHOLD_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
    "accountSwitchThreshold",
    "idleColdReadThreshold",
)

DEFAULT_CTX_CAP = 512_000
COMPACTION_STEP_TYPE = 23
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
        num = int(float(value))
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
        num = int(parsed)
    return max(0, min(1440, num))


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
            nanos = val
    if seconds is None:
        return None
    if _MIN_PROTO_EPOCH <= seconds <= _MAX_PROTO_EPOCH:
        if nanos < 0 or nanos >= 1_000_000_000:
            nanos = 0
        return float(seconds) + (nanos / 1_000_000_000.0)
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
        if depth < 4:
            return _parse_proto_timestamp(raw, _depth=depth + 1)
    return None


def _parse_proto_timestamp(buf: Any, _depth: int = 0) -> Optional[float]:
    """Extract a unix timestamp from a protobuf Timestamp or container blob.

    Handles a bare google.protobuf.Timestamp, the timestamp candidate fields
    (7, 8, 6, 32, 1) used across Antigravity step metadata layouts, and nested
    wrapper messages up to a shallow recursion depth.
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
        if candidate == 1 and not has_specific_fields:
            continue
        for field_num, wire_type, val in fields:
            if field_num != candidate:
                continue
            if candidate == 1:
                ts = _timestamp_from_message(fields)
                if ts is not None:
                    return ts
            ts = _timestamp_value(wire_type, val, _depth)
            if ts is not None:
                return ts

    if _depth < 4:
        for _field_num, wire_type, val in fields:
            if wire_type != 2 or not isinstance(val, (bytes, bytearray, memoryview)):
                continue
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
                    if mv is None:
                        mk_low = mk.lower()
                        for existing_k in [ek for ek in list(merged.keys()) if ek.lower() == mk_low]:
                            merged.pop(existing_k, None)
                    elif isinstance(mv, dict):
                        prev = merged.get(mk)
                        merged[mk] = {**(prev if isinstance(prev, dict) else {}), **mv}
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
        try:
            cfg["maxCompactionsBeforeHandoff"] = max(0, int(float(raw_max_comp)))
            applied_envs.append("COMPACT_GUARD_MAX_COMPACTIONS")
        except ValueError:
            pass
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
            float(raw_hit.strip().rstrip("%").strip())
            cfg["coldMissMaxHitPct"] = _coerce_hit_pct(raw_hit, 20)
            applied_envs.append("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT")
        except ValueError:
            pass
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
    raw_idle_min = _nonempty_env("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
    if raw_idle_min is not None:
        raw_idle_text = raw_idle_min.strip().lower()
        if raw_idle_text in ("off", "false", "none", "null"):
            cfg["idleColdReadMinutes"] = 0
            applied_envs.append("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
        else:
            try:
                parsed_idle = float(raw_idle_text)
                if math.isfinite(parsed_idle) and 0 <= parsed_idle <= 1440:
                    cfg["idleColdReadMinutes"] = int(parsed_idle)
                    applied_envs.append("COMPACT_GUARD_IDLE_COLD_READ_MINUTES")
            except ValueError:
                pass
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
    try:
        cfg["maxCompactionsBeforeHandoff"] = max(0, int(cfg.get("maxCompactionsBeforeHandoff", 4)))
    except (TypeError, ValueError):
        cfg["maxCompactionsBeforeHandoff"] = 4
    cfg["skipSubagents"] = bool(cfg.get("skipSubagents", True))
    cfg["hardBrake"] = bool(cfg.get("hardBrake", False))
    cfg["deduplicateWithAutoCompact"] = bool(cfg.get("deduplicateWithAutoCompact", True))
    cfg["coldMissEnabled"] = bool(cfg.get("coldMissEnabled", True))
    cfg["coldMissMaxHitPct"] = _coerce_hit_pct(cfg.get("coldMissMaxHitPct", 20), 20)
    cfg["language"] = str(cfg.get("language", "auto")).strip().lower() or "auto"
    cfg["noticeStyle"] = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    cfg["desktopToast"] = bool(cfg.get("desktopToast", False))
    cfg["accountSwitchGuard"] = _coerce_account_switch_mode(
        cfg.get("accountSwitchGuard", "guard"), "guard"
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
            try:
                effective[canonical] = max(0, int(val))
            except (TypeError, ValueError):
                pass
        elif canonical == "idleColdReadMinutes":
            effective[canonical] = _coerce_idle_cold_read_minutes(
                val, int(effective.get("idleColdReadMinutes", 0) or 0)
            )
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
    try:
        try:
            rows = conn.execute(
                "SELECT metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx DESC LIMIT 40"
            ).fetchall()
        except Exception:
            try:
                rows = conn.execute(
                    "SELECT * FROM steps ORDER BY idx DESC LIMIT 40"
                ).fetchall()
            except Exception:
                try:
                    rows = conn.execute(
                        "SELECT * FROM steps ORDER BY rowid DESC LIMIT 40"
                    ).fetchall()
                except Exception:
                    return None
    except Exception:
        return None
    for row in rows:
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
    return None


def read_conversation_metrics(app_data_dir: Path, conversation_id: str) -> Optional[Dict[str, Any]]:
    conn = _open_readonly_sqlite(app_data_dir / "conversations" / f"{conversation_id}.db")
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT idx, data FROM gen_metadata ORDER BY idx DESC LIMIT 8"
        ).fetchall()
        parsed_rows: List[Dict[str, Any]] = []
        for _idx, data in rows:
            if isinstance(data, memoryview):
                data = data.tobytes()
            parsed = parse_gen_metadata(data)
            if parsed is not None:
                parsed_rows.append(parsed)
                if len(parsed_rows) >= 2:
                    break
        if not parsed_rows:
            return None

        latest = parsed_rows[0]
        previous = parsed_rows[1] if len(parsed_rows) > 1 else None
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
        latest["lastLlmCallTs"] = _extract_last_llm_call_ts(conn)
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


def _safe_conversation_id(conversation_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(conversation_id or "")[:16]) or "conv"


def _account_switch_claim_prefix(conversation_id: str) -> str:
    return _safe_conversation_id(conversation_id)


def _account_switch_claim_path(state_path: Path, conversation_id: str, switch_ts: float) -> Path:
    return state_path.parent / f".agy_account_switch_{_account_switch_claim_prefix(conversation_id)}_{int(switch_ts)}.claim"


def _idle_cold_claim_path(state_path: Path, conversation_id: str, last_call_ts: float) -> Path:
    return state_path.parent / f".agy_idle_cold_{_account_switch_claim_prefix(conversation_id)}_{int(last_call_ts)}.claim"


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
        for path in files:
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
        return removed
    except Exception:
        return 0


def _atomic_write_json_file(
    path: Path, data: Any, *, trailing_newline: bool = False
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + ("\n" if trailing_newline else "")
    try:
        tmp.write_text(text, encoding="utf-8")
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
        fallback = Path(env_data)
        _prune_fallback_state_files(fallback)
        return fallback / "compact_guard_state.json"
    safe_cid = _safe_conversation_id(str(payload.get("conversationId") or ""))
    _prune_fallback_state_files(app_data_dir)
    return app_data_dir / f".compact_guard_state_{safe_cid}.json"


def _load_state(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: Dict[str, Any]) -> bool:
    try:
        _atomic_write_json_file(path, state)
        if path.name.startswith(".compact_guard_state_") and path.name.endswith(".json"):
            _prune_fallback_state_files(path.parent)
        return True
    except Exception:
        return False


def _persist_state(path: Path, state: Dict[str, Any]) -> bool:
    try:
        result = _save_state(path, state)
    except Exception:
        return False
    return result is not False


def _load_sibling_auto_compact_conv(state_path: Path, conversation_id: str) -> Dict[str, Any]:
    sibling = state_path.parent / ".auto_compact_state.json"
    if not sibling.is_file():
        return {}
    auto_state = _load_state(sibling)
    entry = auto_state.get(conversation_id)
    return entry if isinstance(entry, dict) else {}


def _try_claim_account_switch(
    state_path: Path,
    conversation_id: str,
    switch_ts: float,
    *,
    now: Optional[float] = None,
) -> bool:
    try:
        parent = state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        for old_claim in parent.glob(".agy_account_switch_*.claim"):
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
        claim_path = _account_switch_claim_path(state_path, conversation_id, switch_ts)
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
) -> bool:
    try:
        parent = state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        now_s = float(now) if now is not None else time.time()
        for old_claim in parent.glob(".agy_idle_cold_*.claim"):
            try:
                if now_s - old_claim.stat().st_mtime > _ACCOUNT_SWITCH_CLAIM_MAX_AGE_S:
                    old_claim.unlink()
            except OSError:
                pass
        claim_path = _idle_cold_claim_path(state_path, conversation_id, last_call_ts)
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


_HISTORY_FILENAME = ".compact_guard_history.json"
_HISTORY_MAX_ENTRIES = 20
_HISTORY_ADVISORY_ACTIONS = ("sweet_spot", "hard_ceiling", "hard_brake")
_HISTORY_COLD_READ_ACTIONS = (
    "cold_miss",
    "switch_blocked",
    "switch_advised",
    "idle_blocked",
    "idle_advised",
)


def load_history(app_dir: Path) -> List[Dict[str, Any]]:
    path = Path(app_dir) / _HISTORY_FILENAME
    try:
        if not path.is_file():
            return []
        data = json.loads(path.read_text(encoding="utf-8"))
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
        try:
            ts = round(float(event.get("ts", time.time())), 3)
        except (TypeError, ValueError):
            ts = round(time.time(), 3)
        try:
            pct_val = round(float(event.get("pct", 0.0)), 1)
        except (TypeError, ValueError):
            pct_val = 0.0
        hit_raw = event.get("cacheHitPct")
        try:
            hit_val: Optional[float] = (
                None if hit_raw is None else round(float(hit_raw), 1)
            )
        except (TypeError, ValueError):
            hit_val = None
        try:
            total_val = int(event.get("totalInput", 0))
        except (TypeError, ValueError):
            total_val = 0
        try:
            cap_val = int(event.get("ctxCap", DEFAULT_CTX_CAP))
        except (TypeError, ValueError):
            cap_val = DEFAULT_CTX_CAP
        clean = {
            "ts": ts,
            "cidPrefix": str(event.get("cidPrefix") or "")[:12],
            "action": str(event.get("action") or ""),
            "tier": str(event.get("tier") or ""),
            "pct": pct_val,
            "totalInput": total_val,
            "ctxCap": cap_val,
            "cacheHitPct": hit_val,
        }
        events = load_history(app_dir)
        events.insert(0, clean)
        limit = max(0, int(max_entries))
        events = events[:limit]
        _atomic_write_json_file(Path(app_dir) / _HISTORY_FILENAME, events)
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
    state_path: Path, conversation_id: str, compactions: int
) -> bool:
    entry = _load_sibling_auto_compact_conv(state_path, conversation_id)
    if not entry:
        return False
    if entry.get("handoffNotified") is not True:
        return False
    try:
        return int(entry.get("compactionCount", -1)) == compactions
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# Zero-privacy Google account-switch detection (read-only log tail + cache)
# ---------------------------------------------------------------------------

_AUTH_LOGIN_DONE_RE = re.compile(
    r"[IWEF](\d{2})(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?\s+.*\[auth-login\]\s+attempt=(\d+)\s+done\b"
)
_ACCOUNT_SWITCH_TAIL_WINDOWS = (65_536, 262_144, 1_048_576)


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


def _iter_auth_login_matches(text: str, ref_ts: float, max_ts: Optional[float] = None):
    from datetime import datetime

    ref_year = datetime.fromtimestamp(ref_ts).year
    max_candidate_ts = (float(max_ts) if max_ts is not None else float(ref_ts)) + 86_400.0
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
            try:
                base = datetime(cand_year, month, day, hour, minute, second).timestamp()
            except (ValueError, OverflowError, OSError):
                continue
            candidate = base + frac
            if candidate <= max_candidate_ts:
                cand_ts = candidate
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
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(cached, dict):
        return None
    try:
        cts = float(cached.get("timestamp"))
        c_attempt = int(cached.get("attempt", 0) or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(cts):
        return None
    if cts <= now_ts + 86_400.0 and (now_ts - cts) <= _ACCOUNT_SWITCH_CACHE_TTL_S:
        return {
            "timestamp": _clean_timestamp(cts),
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
    if effective_path.is_file():
        try:
            st = effective_path.stat()
        except OSError:
            st = None
        if st is not None:
            size = int(st.st_size)
            skew_ref = max(now_ts, float(st.st_mtime))
            for window in _ACCOUNT_SWITCH_TAIL_WINDOWS:
                start = max(0, size - window)
                try:
                    with effective_path.open("rb") as fh:
                        if start > 0:
                            fh.seek(start - 1)
                            raw = fh.read(window + 1)
                            if raw[:1] == b"\n":
                                raw = raw[1:]
                            else:
                                nl = raw.find(b"\n")
                                raw = raw[nl + 1 :] if nl != -1 else b""
                        else:
                            raw = fh.read(window)
                except Exception:
                    raw = None
                if raw is None:
                    break
                text = raw.decode("utf-8", errors="replace")
                best_ts: Optional[float] = None
                best_attempt = 0
                for cand_ts, attempt in _iter_auth_login_matches(text, now_ts, skew_ref):
                    if best_ts is None or cand_ts >= best_ts:
                        best_ts = cand_ts
                        best_attempt = attempt
                if best_ts is not None:
                    latest_ts = best_ts
                    latest_attempt = best_attempt
                    break
                if start == 0:
                    break

    if latest_ts is not None:
        cleaned_ts = _clean_timestamp(latest_ts)
        result: Dict[str, Any] = {"timestamp": cleaned_ts, "attempt": int(latest_attempt)}
        if effective_cache is not None and write_cache:
            should_write = True
            try:
                if effective_cache.is_file():
                    existing = json.loads(effective_cache.read_text(encoding="utf-8"))
                    if isinstance(existing, dict):
                        try:
                            ets = float(existing.get("timestamp"))
                            eattempt = int(existing.get("attempt", 0) or 0)
                        except (TypeError, ValueError):
                            ets = None
                            eattempt = None
                        if (
                            ets is not None
                            and math.isfinite(ets)
                            and ets == float(cleaned_ts)
                            and eattempt == int(latest_attempt)
                        ):
                            should_write = False
            except Exception:
                should_write = True
            if should_write:
                try:
                    _atomic_write_json_file(
                        effective_cache,
                        {
                            "timestamp": cleaned_ts,
                            "attempt": int(latest_attempt),
                            "logPath": str(effective_path),
                            "recordedAt": int(now_ts),
                        },
                    )
                except Exception:
                    pass
        return result

    return _read_cached_account_switch(effective_cache, now_ts)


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
        return build_idle_cold_read_notice(tier, metrics, pct, lang, cfg, resolved)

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


# ---------------------------------------------------------------------------
# Optional detached native desktop toast notifications (100% stdlib, fail-open)
# ---------------------------------------------------------------------------

def _sanitize_single_line(text: str) -> str:
    return " ".join(str(text).replace("\r", " ").replace("\n", " ").split())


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
                    else "建议 handoff 或 /compact 后重发"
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
                else "prefer handoff or /compact then resend"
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
                return (
                    f"Compact Guard · {head} ({pct_i}%)",
                    f"{used_k} / {cap_k} · {cause} · 建议 handoff 或 /compact 后重发",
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
            return (
                f"Compact Guard · {head} ({pct_i}%)",
                f"{used_k} / {cap_k} · {cause} · prefer handoff or /compact then resend",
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

def evaluate_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    toast_sender: Optional[Callable[[str, str], Any]] = None,
    ls_log_path: Optional[Any] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        return {}

    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return {}
    conversation_id = conversation_id.strip()

    last_input = str(payload.get("lastUserInput") or "")
    workspace_dir = resolve_workspace_dir(payload)
    base_cfg = cfg if cfg is not None else load_config(workspace_dir=workspace_dir)
    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)
    now_epoch = float(now) if now is not None else time.time()
    now_ts = int(now_epoch)
    detect_log_arg = _resolve_ls_log_path_arg(ls_log_path)
    sw_cache = app_dir / ".agy_last_account_switch.json"

    base_sw_mode = _coerce_account_switch_mode(base_cfg.get("accountSwitchGuard", "guard"), "guard")
    if last_input.lstrip().lower().startswith("/compact"):
        if base_sw_mode != "off":
            try:
                sw = detect_latest_account_switch(
                    detect_log_arg, now=now_epoch, cache_path=sw_cache
                )
            except Exception:
                sw = None
            if sw is not None:
                state_path = _state_file_path(payload, app_dir)
                all_state = _load_state(state_path)
                conv_state = all_state.get(conversation_id)
                if not isinstance(conv_state, dict):
                    conv_state = {}
                manual_state = dict(conv_state)
                manual_state["accountSwitchHandledTs"] = sw["timestamp"]
                manual_state["accountSwitchLastAction"] = "manual_compact"
                manual_state.pop("accountSwitchLastTier", None)
                manual_state["updatedAt"] = now_ts
                all_state[conversation_id] = manual_state
                _save_state(state_path, all_state)
                try:
                    _try_claim_account_switch(
                        state_path, conversation_id, sw["timestamp"], now=now_epoch
                    )
                except Exception:
                    pass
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
                        idle_all_state = _load_state(idle_state_path)
                        idle_conv = idle_all_state.get(conversation_id)
                        if not isinstance(idle_conv, dict):
                            idle_conv = {}
                        idle_manual = dict(idle_conv)
                        idle_manual["idleColdReadHandledLastCallTs"] = compact_last_ts
                        idle_manual["idleColdReadLastAction"] = "manual_compact"
                        idle_manual["updatedAt"] = now_ts
                        idle_all_state[conversation_id] = idle_manual
                        _persist_state(idle_state_path, idle_all_state)
                        try:
                            _try_claim_idle_cold(
                                idle_state_path,
                                conversation_id,
                                float(compact_last_ts),
                                now=now_epoch,
                            )
                        except Exception:
                            pass
                    except Exception:
                        pass
        return {}

    if base_cfg.get("skipSubagents", True) and is_subagent_conversation(app_dir, conversation_id):
        return {}

    metrics = read_conversation_metrics(app_dir, conversation_id)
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

    state_path = _state_file_path(payload, app_dir)
    all_state = _load_state(state_path)
    conv_state = all_state.get(conversation_id)
    if not isinstance(conv_state, dict):
        conv_state = {}

    last_compactions = int(conv_state.get("compactionCount", -1))
    notified: List[str] = list(conv_state.get("notified", []))
    brake_used = bool(conv_state.get("hardBrakeUsed", False))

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

    lang = detect_language(str(eff_cfg.get("language", "auto")), last_input)
    max_comp = int(eff_cfg.get("maxCompactionsBeforeHandoff", 4))
    sw_mode = _coerce_account_switch_mode(eff_cfg.get("accountSwitchGuard", "guard"), "guard")
    last_llm_call_ts = metrics.get("lastLlmCallTs")

    # Account-switch cold-read guard runs before hardBrake and all normal tiers.
    if sw_mode != "off" and total_input > 0 and last_llm_call_ts is not None:
        try:
            sw = detect_latest_account_switch(
                detect_log_arg, now=now_epoch, cache_path=sw_cache
            )
        except Exception:
            sw = None
        if sw is not None:
            try:
                sw_ts = float(sw["timestamp"])
            except (TypeError, ValueError, KeyError):
                sw_ts = None
            try:
                handled_ts = float(conv_state.get("accountSwitchHandledTs", 0.0) or 0.0)
            except (TypeError, ValueError):
                handled_ts = 0.0
            if sw_ts is not None and sw_ts > float(last_llm_call_ts) and handled_ts < sw_ts:
                notice_style = _coerce_notice_style(eff_cfg.get("noticeStyle", "card"), "card")
                desktop_toast = bool(eff_cfg.get("desktopToast", False))
                silent_advise = sw_mode == "advise" and notice_style == "off" and not desktop_toast
                if eff_cfg.get("deduplicateWithAutoCompact", True):
                    ac_conv = _load_sibling_auto_compact_conv(state_path, conversation_id)
                    try:
                        ac_handled_ts = float(ac_conv.get("accountSwitchHandledTs", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        ac_handled_ts = 0.0
                    if ac_handled_ts >= sw_ts:
                        claimed = False
                    elif silent_advise:
                        claimed = True
                    else:
                        claimed = _try_claim_account_switch(
                            state_path, conversation_id, sw_ts, now=now_epoch
                        )
                    if ac_handled_ts >= sw_ts or not claimed:
                        dedup_state = dict(conv_state)
                        dedup_state.update(
                            {
                                "accountSwitchHandledTs": sw["timestamp"],
                                "accountSwitchLastAction": "deduped_by_sibling",
                                "compactionCount": compactions,
                                "lastPct": round(pct, 1),
                                "updatedAt": now_ts,
                                "notified": notified,
                                "hardBrakeUsed": brake_used,
                            }
                        )
                        all_state[conversation_id] = dedup_state
                        _save_state(state_path, all_state)
                        return {}

                guard_tok = resolved["accountSwitchThreshold"]
                hard_tok = resolved["hardCeiling"]
                at_handoff = max_comp > 0 and compactions >= max_comp
                floor_tok = guard_tok if guard_tok is not None else hard_tok
                handoff_by_limit = (
                    at_handoff and floor_tok is not None and total_input >= floor_tok
                )
                over_hard = hard_tok is not None and total_input >= hard_tok
                is_very_high = handoff_by_limit or over_hard
                is_high = is_very_high or (
                    guard_tok is not None and total_input >= guard_tok
                )
                tier = "handoff" if is_very_high else ("high" if is_high else "low")
                should_block = sw_mode == "guard" and is_high
                action = "guard_blocked" if should_block else "advised"

                guard_state = dict(conv_state)
                guard_state.update(
                    {
                        "accountSwitchHandledTs": sw["timestamp"],
                        "accountSwitchLastTier": tier,
                        "accountSwitchLastAction": action,
                        "lastNotifiedAt": now_ts,
                        "lastNotifiedTier": f"account_switch_{tier}",
                        "updatedAt": now_ts,
                        "compactionCount": compactions,
                        "lastPct": round(pct, 1),
                        "notified": notified,
                        "hardBrakeUsed": brake_used,
                    }
                )
                all_state[conversation_id] = guard_state
                saved_ok = _persist_state(state_path, all_state)
                if should_block and not saved_ok:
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
                if desktop_toast:
                    toast_title, toast_body = build_toast_content(
                        tier_key, metrics, pct, lang, eff_cfg
                    )
                    sender = toast_sender if toast_sender is not None else send_desktop_toast
                    try:
                        sender(toast_title, toast_body)
                    except Exception:
                        pass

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
        except (TypeError, ValueError):
            last_call_ts_f = None
        if (
            last_call_ts_f is not None
            and (now_epoch - last_call_ts_f) >= idle_minutes * 60
        ):
            try:
                idle_handled_ts = float(conv_state.get("idleColdReadHandledLastCallTs") or 0.0)
            except (TypeError, ValueError):
                idle_handled_ts = 0.0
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
                silent_advise = (
                    idle_mode == "advise" and notice_style == "off" and not desktop_toast
                )

                if silent_advise:
                    claimed = True
                else:
                    try:
                        claimed = _try_claim_idle_cold(
                            state_path, conversation_id, last_call_ts_f, now=now_epoch
                        )
                    except Exception:
                        claimed = True

                idle_elapsed_minutes = round((now_epoch - last_call_ts_f) / 60.0, 1)

                if not claimed:
                    try:
                        dedup_state = dict(conv_state)
                        dedup_state.update(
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
                        )
                        all_state[conversation_id] = dedup_state
                        _persist_state(state_path, all_state)
                    except Exception:
                        pass
                    return {}

                action = "idle_blocked" if should_block else "idle_advised"
                saved_ok = False
                try:
                    idle_state = dict(conv_state)
                    idle_state.update(
                        {
                            "idleColdReadHandledLastCallTs": last_llm_call_ts,
                            "idleColdReadLastTier": tier,
                            "idleColdReadLastAction": action,
                            "idleColdReadLastMinutes": idle_elapsed_minutes,
                            "lastNotifiedAt": now_ts,
                            "lastNotifiedTier": f"idle_{tier}",
                            "updatedAt": now_ts,
                            "compactionCount": compactions,
                            "lastPct": round(pct, 1),
                            "notified": notified,
                            "hardBrakeUsed": brake_used,
                        }
                    )
                    all_state[conversation_id] = idle_state
                    saved_ok = _persist_state(state_path, all_state)
                except Exception:
                    saved_ok = False
                if should_block and not saved_ok:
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
                    },
                )

                tier_key = f"idle_{tier}"
                if desktop_toast:
                    try:
                        toast_title, toast_body = build_toast_content(
                            tier_key,
                            metrics,
                            pct,
                            lang,
                            eff_cfg,
                            idle_minutes=idle_elapsed_minutes,
                            mode=idle_mode,
                            at_handoff=at_handoff,
                        )
                        sender = toast_sender if toast_sender is not None else send_desktop_toast
                        sender(toast_title, toast_body)
                    except Exception:
                        pass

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
        brake_state = dict(conv_state)
        brake_state.update(
            {
                "compactionCount": compactions,
                "notified": notified,
                "hardBrakeUsed": True,
                "lastPct": round(pct, 1),
                "updatedAt": now_ts,
                "lastNotifiedAt": now_ts,
                "lastNotifiedTier": "hard_brake",
            }
        )
        all_state[conversation_id] = brake_state
        _save_state(state_path, all_state)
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
        if eff_cfg.get("desktopToast", False):
            toast_title, toast_body = build_toast_content("hard_brake", metrics, pct, lang, eff_cfg)
            sender = toast_sender if toast_sender is not None else send_desktop_toast
            try:
                sender(toast_title, toast_body)
            except Exception:
                pass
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
    over_max_comp = max_comp > 0 and compactions >= max_comp

    if hard_tok is not None and total_input >= hard_tok and "hard_ceiling" not in notified:
        tier_to_emit = "hard_ceiling"
        if "sweet_spot" not in notified:
            notified.append("sweet_spot")
        notified.append("hard_ceiling")
        if over_max_comp and "handoff" not in notified:
            notified.append("handoff")
    elif sweet_tok is not None and total_input >= sweet_tok and "sweet_spot" not in notified:
        tier_to_emit = "sweet_spot"
        notified.append("sweet_spot")
    elif max_comp > 0 and compactions >= max_comp and "handoff" not in notified:
        if eff_cfg.get("deduplicateWithAutoCompact", True) and _auto_compact_notified_handoff(
            state_path, conversation_id, compactions
        ):
            notified.append("handoff")
        else:
            tier_to_emit = "handoff"
            notified.append("handoff")

    # High-context cold-cache-miss diagnostic (only when no higher tier is firing)
    cold_miss_suppressed_ts: Optional[float] = None
    if tier_to_emit is None and eff_cfg.get("coldMissEnabled", True):
        cold_tok = resolved["coldMissMinTokens"]
        max_hit = float(eff_cfg.get("coldMissMaxHitPct", 20))
        if (
            cold_tok is not None
            and total_input >= cold_tok
            and cache_hit_pct < max_hit
            and not is_post_compaction_drop
            and "cold_miss" not in notified
        ):
            handled_sw_ts = 0.0
            try:
                handled_sw_ts = max(
                    handled_sw_ts, float(conv_state.get("accountSwitchHandledTs", 0.0) or 0.0)
                )
            except (TypeError, ValueError):
                pass
            if eff_cfg.get("deduplicateWithAutoCompact", True):
                sibling_conv = _load_sibling_auto_compact_conv(state_path, conversation_id)
                try:
                    handled_sw_ts = max(
                        handled_sw_ts,
                        float(sibling_conv.get("accountSwitchHandledTs", 0.0) or 0.0),
                    )
                except (TypeError, ValueError):
                    pass
            try:
                prev_suppressed = float(
                    conv_state.get("accountSwitchColdMissSuppressedTs", 0.0) or 0.0
                )
            except (TypeError, ValueError):
                prev_suppressed = 0.0
            if handled_sw_ts > 0 and prev_suppressed < handled_sw_ts:
                cold_miss_suppressed_ts = handled_sw_ts
            else:
                tier_to_emit = "cold_miss"
                notified.append("cold_miss")

    if (
        tier_to_emit is not None
        or last_compactions != compactions
        or conv_state.get("notified") != notified
        or conv_state.get("hardBrakeUsed") != brake_used
        or cold_miss_suppressed_ts is not None
    ):
        new_state = dict(conv_state)
        new_state.update(
            {
                "compactionCount": compactions,
                "notified": notified,
                "hardBrakeUsed": brake_used,
                "lastPct": round(pct, 1),
                "updatedAt": now_ts,
            }
        )
        if cold_miss_suppressed_ts is not None:
            new_state["accountSwitchColdMissSuppressedTs"] = cold_miss_suppressed_ts
        if tier_to_emit is not None:
            new_state["lastNotifiedAt"] = now_ts
            new_state["lastNotifiedTier"] = tier_to_emit
        else:
            if "lastNotifiedAt" in conv_state:
                new_state["lastNotifiedAt"] = conv_state["lastNotifiedAt"]
            if "lastNotifiedTier" in conv_state:
                new_state["lastNotifiedTier"] = conv_state["lastNotifiedTier"]
        all_state[conversation_id] = new_state
        _save_state(state_path, all_state)

    if tier_to_emit is None:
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

    if eff_cfg.get("desktopToast", False):
        toast_title, toast_body = build_toast_content(tier_to_emit, metrics, pct, lang, eff_cfg)
        sender = toast_sender if toast_sender is not None else send_desktop_toast
        try:
            sender(toast_title, toast_body)
        except Exception:
            pass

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
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def detect_sibling_auto_compact(
    plugin_root: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> bool:
    root = Path(plugin_root) if plugin_root is not None else Path(__file__).resolve().parent.parent
    bases: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root and env_root.strip():
        bases.append(Path(env_root).expanduser().parent)
    bases.append(root.parent)
    bases.append(Path.home() / ".gemini" / "config" / "plugins")

    sibling_names = ("auto-compact", "antigravity-auto-compact")
    explicitly_disabled = False
    host_config_seen = False
    seen_bases = set()
    for base in bases:
        try:
            base_key = str(base.resolve())
        except Exception:
            base_key = str(base)
        if base_key in seen_bases:
            continue
        seen_bases.add(base_key)

        host_cfg_path = base.parent / "config.json"
        if host_cfg_path.is_file():
            host_config_seen = True
        host_cfg = _load_json_dict(host_cfg_path)
        raw_plugins = host_cfg.get("plugins")
        host_plugins: Dict[str, Any] = raw_plugins if isinstance(raw_plugins, dict) else {}
        for entry_name, entry in host_plugins.items():
            if (
                isinstance(entry_name, str)
                and entry_name in sibling_names
                and isinstance(entry, dict)
                and entry.get("enabled") is False
            ):
                explicitly_disabled = True

        for folder in sibling_names:
            plugin_json = base / folder / "plugin.json"
            if not plugin_json.is_file():
                continue
            names = {folder}
            meta_name = _load_json_dict(plugin_json).get("name")
            if isinstance(meta_name, str) and meta_name.strip():
                names.add(meta_name.strip())
            disabled = False
            for name in names:
                entry = host_plugins.get(name)
                if isinstance(entry, dict) and entry.get("enabled") is False:
                    disabled = True
                    explicitly_disabled = True
                    break
            if not disabled:
                return True

    if explicitly_disabled:
        return False
    if host_config_seen:
        return False

    if app_data_dir is not None:
        try:
            brain_dir = Path(app_data_dir) / "brain"
            if brain_dir.is_dir() and any(
                brain_dir.glob("*/scratch/.auto_compact_state.json")
            ):
                return True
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

    for sf in state_files:
        data = _load_state(sf)
        try:
            fallback_ts = int(sf.stat().st_mtime)
        except Exception:
            fallback_ts = 0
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
        live = read_conversation_metrics(app_data_dir, cid)
        item: Dict[str, Any] = {
            "conversationIdPrefix": cid[:8],
            "title": titles.get(cid, ""),
            "updatedAt": updated_at,
            "notified": entry.get("notified", []),
            "lastNotifiedTier": entry.get("lastNotifiedTier"),
            "lastNotifiedAt": entry.get("lastNotifiedAt"),
            "accountSwitchLastAction": entry.get("accountSwitchLastAction"),
            "accountSwitchLastTier": entry.get("accountSwitchLastTier"),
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
) -> List[Dict[str, str]]:
    warnings: List[Dict[str, str]] = []
    if not isinstance(cfg, dict):
        return warnings
    cap = max(1, int(ctx_cap))
    reset_raw = cfg.get("resetBelow")
    sweet_raw = cfg.get("sweetSpot")
    hard_raw = cfg.get("hardCeiling")
    sw_raw = cfg.get("accountSwitchThreshold", "40%")
    reset_tok = parse_threshold(reset_raw, cap)
    sweet_tok = parse_threshold(sweet_raw, cap)
    hard_tok = parse_threshold(hard_raw, cap)
    sw_tok = parse_threshold(sw_raw, cap)
    sw_mode = _coerce_account_switch_mode(cfg.get("accountSwitchGuard", "guard"), "guard")
    idle_minutes = _coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_mode = _coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise")
    idle_tok = parse_threshold(cfg.get("idleColdReadThreshold", "35%"), cap)

    if reset_tok is not None and sweet_tok is not None and reset_tok >= sweet_tok:
        reset_lbl = format_threshold_label(reset_raw, reset_tok, cap)
        sweet_lbl = format_threshold_label(sweet_raw, sweet_tok, cap)
        warnings.append(
            {
                "code": "reset_above_sweet",
                "severity": "warn",
                "en": f"resetBelow ({reset_lbl}) is at or above sweetSpot ({sweet_lbl}); fresh sweet-spot notices will be reset right after compaction.",
                "zh": f"resetBelow（{reset_lbl}）大于或等于 sweetSpot（{sweet_lbl}），压缩后甜品区提醒会被立即重置。",
            }
        )
    if sweet_tok is not None and hard_tok is not None and sweet_tok >= hard_tok:
        sweet_lbl = format_threshold_label(sweet_raw, sweet_tok, cap)
        hard_lbl = format_threshold_label(hard_raw, hard_tok, cap)
        warnings.append(
            {
                "code": "sweet_above_hard",
                "severity": "warn",
                "en": f"sweetSpot ({sweet_lbl}) is at or above hardCeiling ({hard_lbl}); the hard ceiling will shadow sweet-spot notices.",
                "zh": f"sweetSpot（{sweet_lbl}）大于或等于 hardCeiling（{hard_lbl}），硬上限会覆盖甜品区提醒。",
            }
        )
    if sw_mode != "off" and sw_tok is not None and hard_tok is not None and sw_tok > hard_tok:
        sw_lbl = format_threshold_label(sw_raw, sw_tok, cap)
        hard_lbl = format_threshold_label(hard_raw, hard_tok, cap)
        warnings.append(
            {
                "code": "switch_above_hard",
                "severity": "warn",
                "en": f"accountSwitchThreshold ({sw_lbl}) is above hardCeiling ({hard_lbl}); account-switch guard will only trigger after the hard ceiling.",
                "zh": f"accountSwitchThreshold（{sw_lbl}）高于 hardCeiling（{hard_lbl}），换号冷读保护只会在超过硬上限后才触发。",
            }
        )
    if sw_mode != "off" and ls_log_found is False:
        warnings.append(
            {
                "code": "ls_log_missing",
                "severity": "warn",
                "en": "Account-switch guard is enabled but language_server.log was not found; set COMPACT_GUARD_LS_LOG_PATH or check the log path.",
                "zh": "换号冷读保护已启用，但未找到 language_server.log；请设置 COMPACT_GUARD_LS_LOG_PATH 或检查日志路径。",
            }
        )
    if idle_minutes > 0 and idle_mode == "off":
        warnings.append(
            {
                "code": "idle_mode_off_with_minutes",
                "severity": "warn",
                "en": f"idleColdReadMinutes is {idle_minutes} but idleColdReadMode is 'off'; the idle cold-read guard will never fire.",
                "zh": f"idleColdReadMinutes 为 {idle_minutes}，但 idleColdReadMode 为 off，闲置冷读保护不会生效。",
            }
        )
    if idle_minutes > 0 and idle_mode != "off" and idle_tok is None:
        warnings.append(
            {
                "code": "idle_threshold_off_with_minutes",
                "severity": "warn",
                "en": "idleColdReadMinutes is enabled but idleColdReadThreshold resolves to off; the idle cold-read guard will never fire.",
                "zh": "idleColdReadMinutes 已启用，但 idleColdReadThreshold 解析为 off，闲置冷读保护不会生效。",
            }
        )
    return warnings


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
    idle_mode = _coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise")
    idle_minutes = _coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0)
    idle_threshold = cfg.get("idleColdReadThreshold", "35%")
    history_events = load_history(app_dir)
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
            "logPath": str(effective_log),
            "logFound": log_found,
            "lastSwitchTimestamp": (
                sw_event.get("timestamp") if isinstance(sw_event, dict) else None
            ),
            "lastSwitchAttempt": (
                sw_event.get("attempt") if isinstance(sw_event, dict) else None
            ),
        },
        "idleColdReadStatus": {
            "mode": idle_mode,
            "minutes": idle_minutes,
            "threshold": idle_threshold,
            "resolvedOn512k": parse_threshold(idle_threshold, 512_000),
            "resolvedOn200k": parse_threshold(idle_threshold, 200_000),
        },
        "healthWarnings": compute_health_warnings(
            cfg, ls_log_found=log_found, ctx_cap=DEFAULT_CTX_CAP
        ),
        "configSources": sources,
        "effectiveConfig": cfg,
        "resolvedOn512k": _resolve_preview_map(cfg, 512_000),
        "resolvedOn200k": _resolve_preview_map(cfg, 200_000),
        "recentHistory": history_events,
        "historySummary": summarize_history(history_events),
        "siblingAutoCompactDetected": detect_sibling_auto_compact(
            plugin_root=plugin_root, app_data_dir=app_dir
        ),
        "recentConversations": collect_recent_conversations(app_dir, limit=8),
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
                    if isinstance(ov, bool) or not isinstance(ov, (int, float)) or not math.isfinite(float(ov)):
                        raise ValueError(f"'{canon}' must be a finite integer")
                    entry[canon] = max(0, int(ov))
                elif canon == "idleColdReadMinutes":
                    if (
                        isinstance(ov, bool)
                        or not isinstance(ov, (int, float))
                        or not math.isfinite(float(ov))
                        or not float(ov).is_integer()
                        or int(ov) < 0
                        or int(ov) > 1440
                    ):
                        raise ValueError(f"'{canon}' must be an integer between 0 and 1440")
                    entry[canon] = int(ov)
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
        try:
            num = float(raw.strip())
        except ValueError:
            raise ValueError("must be a non-negative integer")
        if not math.isfinite(num):
            raise ValueError("must be a finite number")
        return max(0, int(num))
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
        if ufile.is_file():
            ufile.unlink()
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
                existing[k] = coerced
                for legacy_key, canonical_key in _LEGACY_KEY_MAP.items():
                    if canonical_key == k and legacy_key in existing:
                        existing.pop(legacy_key, None)
                updated[k] = coerced
                i += 2
            else:
                i += 1
        try:
            _atomic_write_json_file(ufile, existing, trailing_newline=True)
        except Exception as exc:
            _write_cli_error(f"Could not write user config '{ufile}': {exc}")
            return 1
        _write_cli_output(
            json.dumps(
                {
                    "status": "updated",
                    "userConfigPath": str(ufile),
                    "updated": updated,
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
