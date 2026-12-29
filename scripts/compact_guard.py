#!/usr/bin/env python3
"""Compact Guard v1.3.0: Zero-injection, ban-safe, fully customizable context advisor.

Official Antigravity PreInvocation lifecycle hook:
- Reads local conversation SQLite strictly read-only (?mode=ro, immutable=1 fallback).
- Zero network calls, zero undocumented RPCs, zero UI automation.
- Emits inline UI reminders via `systemMessage.metadata.user_markdown` with an
  empty `systemMessage` string so 0 tokens are injected into the model prompt
  and KV prompt cache stays 100% intact.
- Supports 4 customizable notice styles (`card` default GFM callout with Unicode
  progress bar, `compact` 1-line pill, `detailed` multi-line, `off` silent) plus
  optional non-blocking native desktop toast notifications (`desktopToast`).
- Reads hook stdin as raw UTF-8 bytes and writes ASCII-escaped JSON UTF-8 bytes
  to stdout so Windows CJK locales (cp936), Desktop, Web, and Mobile Remote
  Control always parse reminders cleanly via Go protojson.
- Supports 4-layer config (bundled < workspace .agents/compact-guard.json <
  user ~/.gemini/config/compact-guard.json < env vars), per-model threshold
  overrides (`thresholdsByModel`), high-context cold-cache-miss diagnostics,
  dual-plugin deduplication with Auto Compact, and CLI `--show` / `--set` /
  `--reset` / `--doctor`.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape


VERSION = "1.3.0"
VALID_NOTICE_STYLES = ("card", "compact", "detailed", "off")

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
)

_PREVIEW_THRESHOLD_KEYS = (
    "sweetSpot",
    "hardCeiling",
    "resetBelow",
    "hardBrakeAt",
    "coldMissMinTokens",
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
    num = max(0.0, min(100.0, num))
    return int(num) if num.is_integer() else round(num, 2)


def _coerce_notice_style(value: Any, default: str = "card") -> str:
    if value is None or isinstance(value, bool):
        return default
    text = str(value).strip().lower()
    return text if text in VALID_NOTICE_STYLES else default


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
                        merged.pop(mk, None)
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
    ]
    for env_key, cfg_key in thresh_envs:
        raw = os.environ.get(env_key)
        if raw is not None and raw.strip() != "":
            cfg[cfg_key] = raw.strip()
            applied_envs.append(env_key)

    if os.environ.get("COMPACT_GUARD_MAX_COMPACTIONS"):
        try:
            cfg["maxCompactionsBeforeHandoff"] = max(
                0, int(float(os.environ["COMPACT_GUARD_MAX_COMPACTIONS"]))
            )
            applied_envs.append("COMPACT_GUARD_MAX_COMPACTIONS")
        except ValueError:
            pass
    if os.environ.get("COMPACT_GUARD_SKIP_SUBAGENTS"):
        cfg["skipSubagents"] = _parse_bool(os.environ["COMPACT_GUARD_SKIP_SUBAGENTS"])
        applied_envs.append("COMPACT_GUARD_SKIP_SUBAGENTS")
    if os.environ.get("COMPACT_GUARD_HARD_BRAKE"):
        cfg["hardBrake"] = _parse_bool(os.environ["COMPACT_GUARD_HARD_BRAKE"])
        applied_envs.append("COMPACT_GUARD_HARD_BRAKE")
    if os.environ.get("COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT"):
        cfg["deduplicateWithAutoCompact"] = _parse_bool(
            os.environ["COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT"]
        )
        applied_envs.append("COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT")
    if os.environ.get("COMPACT_GUARD_COLD_MISS_ENABLED"):
        cfg["coldMissEnabled"] = _parse_bool(os.environ["COMPACT_GUARD_COLD_MISS_ENABLED"])
        applied_envs.append("COMPACT_GUARD_COLD_MISS_ENABLED")
    if os.environ.get("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT"):
        raw_hit = os.environ["COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT"]
        try:
            float(raw_hit.strip().rstrip("%").strip())
            cfg["coldMissMaxHitPct"] = _coerce_hit_pct(raw_hit, 20)
            applied_envs.append("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT")
        except ValueError:
            pass
    if os.environ.get("COMPACT_GUARD_LANG"):
        cfg["language"] = os.environ["COMPACT_GUARD_LANG"].strip().lower()
        applied_envs.append("COMPACT_GUARD_LANG")
    if os.environ.get("COMPACT_GUARD_NOTICE_STYLE"):
        cfg["noticeStyle"] = os.environ["COMPACT_GUARD_NOTICE_STYLE"].strip().lower()
        applied_envs.append("COMPACT_GUARD_NOTICE_STYLE")
    if os.environ.get("COMPACT_GUARD_DESKTOP_TOAST"):
        cfg["desktopToast"] = _parse_bool(os.environ["COMPACT_GUARD_DESKTOP_TOAST"])
        applied_envs.append("COMPACT_GUARD_DESKTOP_TOAST")
    if os.environ.get("COMPACT_GUARD_THRESHOLDS_BY_MODEL"):
        try:
            parsed_models = json.loads(os.environ["COMPACT_GUARD_THRESHOLDS_BY_MODEL"])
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


def _auto_compact_notified_handoff(
    state_path: Path, conversation_id: str, compactions: int
) -> bool:
    sibling = state_path.parent / ".auto_compact_state.json"
    if not sibling.is_file():
        return False
    auto_state = _load_state(sibling)
    entry = auto_state.get(conversation_id)
    if not isinstance(entry, dict):
        return False
    if entry.get("handoffNotified") is not True:
        return False
    try:
        return int(entry.get("compactionCount", -1)) == compactions
    except (TypeError, ValueError):
        return False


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
    style = _coerce_notice_style(cfg.get("noticeStyle", "card"), "card")
    if style == "off":
        return ""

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


def _escape_toast_xml(text: str) -> str:
    return xml_escape(_sanitize_single_line(text), {'"': "&quot;", "'": "&apos;"})


def _escape_applescript_string(text: str) -> str:
    cleaned = _sanitize_single_line(text)
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def _build_windows_toast_command(title: str, body: str) -> List[str]:
    safe_title = _escape_toast_xml(title).replace("'", "''")
    safe_body = _escape_toast_xml(body).replace("'", "''")
    toast_xml = (
        f'<toast><visual><binding template="ToastText02">'
        f'<text id="1">{safe_title}</text>'
        f'<text id="2">{safe_body}</text>'
        f"</binding></visual></toast>"
    )
    app_id = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        f"$xml.LoadXml('{toast_xml}'); "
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
    safe_title = _escape_applescript_string(title)
    safe_body = _escape_applescript_string(body)
    return [
        "osascript",
        "-e",
        f'display notification "{safe_body}" with title "{safe_title}"',
    ]


def build_toast_content(
    tier: str,
    metrics: Dict[str, Any],
    pct: float,
    lang: str,
    cfg: Dict[str, Any],
) -> Tuple[str, str]:
    ctx_cap = int(metrics["ctxCap"])
    used_k = _fmt_k(metrics["totalInput"])
    cap_k = f"{ctx_cap // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    pct_i = int(round(pct))
    max_comp = int(cfg.get("maxCompactionsBeforeHandoff", 4))
    over_max_comp = max_comp > 0 and compactions >= max_comp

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
        if sys.platform == "win32":
            cmd = _build_windows_toast_command(title, body)
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            return True
        if sys.platform == "darwin":
            if not shutil.which("osascript"):
                return False
            cmd = _build_macos_toast_command(title, body)
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        notify_bin = shutil.which("notify-send")
        if not notify_bin:
            return False
        subprocess.Popen(
            [notify_bin, _sanitize_single_line(title), _sanitize_single_line(body)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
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


# ---------------------------------------------------------------------------
# Core evaluation logic
# ---------------------------------------------------------------------------

def evaluate_hook(
    payload: Dict[str, Any],
    cfg: Optional[Dict[str, Any]] = None,
    app_data_dir: Optional[Path] = None,
    toast_sender: Optional[Callable[[str, str], Any]] = None,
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

    workspace_dir = resolve_workspace_dir(payload)
    base_cfg = cfg if cfg is not None else load_config(workspace_dir=workspace_dir)
    app_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir(payload)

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
    now_ts = int(time.time())

    # Optional opt-in hard brake (once per cycle)
    brake_tok = resolved["hardBrakeAt"]
    if eff_cfg.get("hardBrake", False) and not brake_used and brake_tok is not None and total_input >= brake_tok:
        brake_state: Dict[str, Any] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": True,
            "lastPct": round(pct, 1),
            "updatedAt": now_ts,
        }
        if "lastNotifiedAt" in conv_state:
            brake_state["lastNotifiedAt"] = conv_state["lastNotifiedAt"]
        if "lastNotifiedTier" in conv_state:
            brake_state["lastNotifiedTier"] = conv_state["lastNotifiedTier"]
        all_state[conversation_id] = brake_state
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
        if eff_cfg.get("deduplicateWithAutoCompact", True) and _auto_compact_notified_handoff(
            state_path, conversation_id, compactions
        ):
            notified.append("handoff")
        else:
            tier_to_emit = "handoff"
            notified.append("handoff")

    # High-context cold-cache-miss diagnostic (only when no higher tier is firing)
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
            tier_to_emit = "cold_miss"
            notified.append("cold_miss")

    if (
        tier_to_emit is not None
        or last_compactions != compactions
        or conv_state.get("notified") != notified
        or conv_state.get("hardBrakeUsed") != brake_used
    ):
        new_state: Dict[str, Any] = {
            "compactionCount": compactions,
            "notified": notified,
            "hardBrakeUsed": brake_used,
            "lastPct": round(pct, 1),
            "updatedAt": now_ts,
        }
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

def detect_sibling_auto_compact(plugin_root: Optional[Path] = None) -> bool:
    root = Path(plugin_root) if plugin_root is not None else Path(__file__).resolve().parent.parent
    candidates: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root:
        candidates.append(Path(env_root).parent / "auto-compact" / "plugin.json")
    candidates.append(root.parent / "auto-compact" / "plugin.json")
    candidates.append(Path.home() / ".gemini" / "config" / "plugins" / "auto-compact" / "plugin.json")
    return any(p.is_file() for p in candidates)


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


def build_doctor_report(
    plugin_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = None,
    user_cfg_file: Optional[Path] = None,
    app_data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    cfg, sources = _load_config_with_sources(
        plugin_root=plugin_root,
        workspace_dir=workspace_dir,
        user_cfg_file=user_cfg_file,
    )
    app_dir = app_data_dir if app_data_dir is not None else (Path.home() / ".gemini" / "antigravity")
    return {
        "version": VERSION,
        "pythonVersion": platform.python_version(),
        "stdoutEncoding": getattr(sys.stdout, "encoding", None) or "unknown",
        "platform": platform.platform(),
        "noticeStyle": cfg.get("noticeStyle", "card"),
        "desktopToast": bool(cfg.get("desktopToast", False)),
        "configSources": sources,
        "effectiveConfig": cfg,
        "resolvedOn512k": _resolve_preview_map(cfg, 512_000),
        "resolvedOn200k": _resolve_preview_map(cfg, 200_000),
        "siblingAutoCompactDetected": detect_sibling_auto_compact(plugin_root=plugin_root),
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


def _coerce_cli_value(key: str, raw: str) -> Any:
    if key == "thresholdsByModel":
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("thresholdsByModel must be a JSON object")
        return parsed
    low = raw.strip().lower()
    if key == "noticeStyle":
        if low not in VALID_NOTICE_STYLES:
            raise ValueError(f"must be one of: {', '.join(VALID_NOTICE_STYLES)}")
        return low
    if key == "desktopToast":
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError("must be true or false")
    if low in ("null", "none", "off"):
        return None
    if key in ("skipSubagents", "hardBrake", "deduplicateWithAutoCompact", "coldMissEnabled"):
        return _parse_bool(raw)
    if key == "maxCompactionsBeforeHandoff":
        return max(0, int(float(raw)))
    if key == "coldMissMaxHitPct":
        # Validate numeric explicitly so garbage raises ValueError
        float(raw.strip().rstrip("%").strip())
        return _coerce_hit_pct(raw, 20)
    if key == "language":
        return low
    # Threshold keys: keep strings like "48%" / "260K" or parse plain ints
    if raw.strip().isdigit():
        return int(raw.strip())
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
            if argv[i] == "--set" and i + 1 < len(argv):
                pair = argv[i + 1]
                if "=" not in pair:
                    _write_cli_error(f"Invalid --set argument (expected key=value): {pair}")
                    return 2
                k, v = pair.split("=", 1)
                k = _LEGACY_KEY_MAP.get(k.strip(), k.strip())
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
                updated[k] = coerced
                i += 2
            else:
                i += 1
        ufile.parent.mkdir(parents=True, exist_ok=True)
        ufile.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
