#!/usr/bin/env python3
"""Compact Guard Settings MCP App server (v1.8.0).

Pure Python 3 standard library stdio MCP server implementing:
- MCP 2025-03-26 JSON-RPC over newline-delimited UTF-8 stdin/stdout
- MCP Apps SEP-1865 (2026-01-26) UI resource + host bridge metadata
- Antigravity UI entrypoints (`aux_pane` + `global`) on `open_settings`

All threshold parsing and config loading is delegated to `compact_guard.py`;
this server never prints anything except JSON-RPC responses to stdout.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import compact_guard as cg  # noqa: E402

VERSION = "1.8.0"
APP_VERSION = VERSION
SERVER_NAME = "compact-guard-settings"
APP_URI = "ui://compact-guard/settings.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")

VALID_LANGUAGES = ("auto", "client", "zh", "en")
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
_BOOL_KEYS = (
    "skipSubagents",
    "desktopToast",
    "hardBrake",
    "deduplicateWithAutoCompact",
    "coldMissEnabled",
)
_PREVIEW_TIER_METRICS = {
    "sweet_spot": {
        "totalInput": 250_000,
        "ctxCap": 512_000,
        "cacheHitPct": 88.0,
        "compactionCount": 1,
        "pct": 48.8,
    },
    "hard_ceiling": {
        "totalInput": 332_800,
        "ctxCap": 512_000,
        "cacheHitPct": 85.0,
        "compactionCount": 2,
        "pct": 65.0,
    },
    "cold_miss": {
        "totalInput": 200_000,
        "ctxCap": 512_000,
        "cacheHitPct": 8.0,
        "compactionCount": 1,
        "pct": 39.1,
    },
    "handoff": {
        "totalInput": 266_240,
        "ctxCap": 512_000,
        "cacheHitPct": 82.0,
        "compactionCount": 4,
        "pct": 52.0,
    },
    "account_switch": {
        "totalInput": 230_400,
        "ctxCap": 512_000,
        "cacheHitPct": 0.0,
        "compactionCount": 1,
        "pct": 45.0,
    },
    "model_switch": {
        "totalInput": 180_000,
        "ctxCap": 512_000,
        "cacheHitPct": 0.0,
        "compactionCount": 1,
        "pct": 35.2,
        "fromModel": "Gemini Neon (High)",
        "toModel": "Claude Sonnet 5.5 (Medium)",
    },
    "idle_cold_read": {
        "totalInput": 200_000,
        "ctxCap": 512_000,
        "cacheHitPct": 0.0,
        "compactionCount": 1,
        "pct": 39.1,
        "idleMinutes": 25,
    },
}

RESOURCE_DEF: Dict[str, Any] = {
    "uri": APP_URI,
    "name": "Compact Guard Settings",
    "description": "Visual settings panel for Compact Guard v1.8.0",
    "mimeType": APP_MIME,
    "_meta": {"ui": {"prefersBorder": False}},
}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "open_settings",
        "title": "Compact Guard Settings",
        "description": (
            f"Open the Compact Guard v{VERSION} visual settings panel to configure notice styles, "
            "desktop toasts, thresholds, account-switch, model-switch, and idle cold-read guards, "
            "per-model overrides, and live diagnostics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory path for reading workspace-level overrides.",
                }
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {"resourceUri": APP_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {
                        "type": "aux_pane",
                        "title": "Compact Guard Settings",
                        "tabKey": "resourceUri",
                        "hideFloatingComposer": True,
                    },
                    {"type": "global", "title": "Compact Guard Settings"},
                ]
            },
        },
    },
    {
        "name": "get_settings",
        "title": "Get Compact Guard Settings",
        "description": "Return the fresh effective config, defaults, diagnostics, and notice previews.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory path for reading workspace-level overrides.",
                },
                "includeDoctor": {
                    "type": "boolean",
                    "description": "Set false to skip rescanning recent conversations and history for a fast settings refresh; defaults to true.",
                },
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "save_settings",
        "title": "Save Compact Guard Settings",
        "description": "Validate and atomically persist user-level Compact Guard overrides.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "updates": {
                    "type": "object",
                    "description": "Top-level config keys to write into the user override file.",
                },
                "thresholdsByModel": {
                    "type": "object",
                    "description": "Per-model pattern map of allowed threshold override keys.",
                },
                "removeKeys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Top-level keys to remove from the user override file.",
                },
                "includeDoctor": {
                    "type": "boolean",
                    "description": "Set false to skip rescanning recent conversations and history; returns updated config, previews, and health warnings only.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory path for reading workspace-level overrides.",
                },
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "reset_settings",
        "title": "Reset Compact Guard Settings",
        "description": "Delete the user persistent override file so defaults and workspace layers apply.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory path for reading workspace-level overrides.",
                }
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "test_toast",
        "title": "Test Desktop Toast",
        "description": "Send a live preview desktop notification using the current language setting.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "enum": ["auto", "client", "zh", "en"]},
                "locale": {"type": "string"},
                "cwd": {
                    "type": "string",
                    "description": "Optional workspace directory path for reading workspace-level overrides.",
                },
            },
            "additionalProperties": False,
        },
        "_meta": {"ui": {"visibility": ["app"]}},
    },
]


class ToolValidationError(ValueError):
    """Raised when a tool argument fails strict validation."""


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _validate_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ToolValidationError(f"'{key}' must be a boolean (true or false).")
    return value


def _coerce_integer(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    return None


def _validate_int(key: str, value: Any, minimum: int = 0) -> int:
    coerced = _coerce_integer(value)
    if coerced is None:
        raise ToolValidationError(f"'{key}' must be an integer.")
    if coerced < minimum:
        raise ToolValidationError(f"'{key}' must be >= {minimum}.")
    return coerced


def _validate_idle_minutes(key: str, value: Any) -> int:
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("off", "none", "null", "false"):
            return 0
        raise ToolValidationError(f"'{key}' must be an integer between 0 and 1440 (or 'off').")
    coerced = _coerce_integer(value)
    if coerced is None:
        raise ToolValidationError(f"'{key}' must be an integer between 0 and 1440 (or 'off').")
    if coerced < 0 or coerced > 1440:
        raise ToolValidationError(f"'{key}' must be between 0 and 1440.")
    return coerced


def _validate_idle_mode(key: str, value: Any) -> str:
    if not isinstance(value, str) or value.strip().lower() not in cg.VALID_IDLE_COLD_READ_MODES:
        raise ToolValidationError(
            f"Invalid {key} {value!r}. Must be one of: "
            f"{', '.join(cg.VALID_IDLE_COLD_READ_MODES)}."
        )
    return value.strip().lower()


def _validate_hit_pct(key: str, value: Any) -> Any:
    if not _is_number(value):
        raise ToolValidationError(f"'{key}' must be a finite number between 0 and 100.")
    if value < 0 or value > 100:
        raise ToolValidationError(f"'{key}' must be between 0 and 100.")
    return int(value) if float(value).is_integer() else round(float(value), 2)


def _validate_threshold(key: str, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ToolValidationError(f"'{key}' must be a percentage, token count, or 'off'.")
    if isinstance(value, (int, float)):
        if not _is_number(value):
            raise ToolValidationError(f"'{key}' must be a finite number or 'off'.")
        if value < 0:
            raise ToolValidationError(f"'{key}' must be non-negative.")
        if value == 0:
            return "off"
        if cg.parse_threshold(value, cg.DEFAULT_CTX_CAP) is None:
            raise ToolValidationError(f"Invalid threshold for '{key}': {value!r}")
        return int(value) if float(value).is_integer() else value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ToolValidationError(f"'{key}' cannot be empty; use 'off' to disable.")
        low = text.lower()
        if low in ("off", "none", "null", "false", "0"):
            return "off"
        match = cg._THRESH_RE.match(text)
        if not match:
            raise ToolValidationError(
                f"Invalid threshold for '{key}': {value!r}. Use e.g. '48%', '260K', '0.3M', or 'off'."
            )
        num = float(match.group(1))
        unit = (match.group(2) or "").lower()
        if not math.isfinite(num) or num <= 0:
            raise ToolValidationError(f"'{key}' must be greater than zero (or 'off').")
        if unit == "%" and num > 100:
            raise ToolValidationError(f"'{key}' percentage must be between 0 and 100.")
        if cg.parse_threshold(text, cg.DEFAULT_CTX_CAP) is None:
            raise ToolValidationError(f"Invalid threshold for '{key}': {value!r}")
        return text
    raise ToolValidationError(f"'{key}' has an unsupported value type.")


def _validate_update_value(key: str, value: Any) -> Any:
    key = cg._LEGACY_KEY_MAP.get(key, key)
    if key == "noticeStyle":
        if not isinstance(value, str) or value.strip().lower() not in cg.VALID_NOTICE_STYLES:
            raise ToolValidationError(
                f"Invalid noticeStyle {value!r}. Must be one of: {', '.join(cg.VALID_NOTICE_STYLES)}."
            )
        return value.strip().lower()
    if key == "accountSwitchGuard":
        if (
            not isinstance(value, str)
            or value.strip().lower() not in cg.VALID_ACCOUNT_SWITCH_MODES
        ):
            raise ToolValidationError(
                f"Invalid accountSwitchGuard {value!r}. Must be one of: "
                f"{', '.join(cg.VALID_ACCOUNT_SWITCH_MODES)}."
            )
        return value.strip().lower()
    if key == "modelSwitchGuard":
        if (
            not isinstance(value, str)
            or value.strip().lower() not in cg.VALID_MODEL_SWITCH_MODES
        ):
            raise ToolValidationError(
                f"Invalid modelSwitchGuard {value!r}. Must be one of: "
                f"{', '.join(cg.VALID_MODEL_SWITCH_MODES)}."
            )
        return value.strip().lower()
    if key == "idleColdReadMode":
        return _validate_idle_mode(key, value)
    if key == "idleColdReadMinutes":
        return _validate_idle_minutes(key, value)
    if key == "language":
        if not isinstance(value, str) or value.strip().lower() not in VALID_LANGUAGES:
            raise ToolValidationError(
                f"Invalid language {value!r}. Must be one of: {', '.join(VALID_LANGUAGES)}."
            )
        return value.strip().lower()
    if key in _BOOL_KEYS:
        return _validate_bool(key, value)
    if key == "maxCompactionsBeforeHandoff":
        return _validate_int(key, value, minimum=0)
    if key == "coldMissMaxHitPct":
        return _validate_hit_pct(key, value)
    if key in _THRESHOLD_KEYS:
        return _validate_threshold(key, value)
    if key == "thresholdsByModel":
        return _validate_thresholds_by_model(value)
    raise ToolValidationError(
        f"Unknown config key '{key}'. Valid keys: {', '.join(cg.DEFAULT_CONFIG.keys())}."
    )


def _validate_updates(updates: Any) -> Dict[str, Any]:
    if updates is None:
        updates = {}
    if not isinstance(updates, dict):
        raise ToolValidationError("'updates' must be an object of config keys.")
    validated: Dict[str, Any] = {}
    for raw_key, value in updates.items():
        if not isinstance(raw_key, str):
            raise ToolValidationError(f"Unknown config key {raw_key!r}.")
        key = cg._LEGACY_KEY_MAP.get(raw_key.strip(), raw_key.strip())
        if key not in cg.DEFAULT_CONFIG:
            raise ToolValidationError(
                f"Unknown config key '{raw_key}'. Valid keys: {', '.join(cg.DEFAULT_CONFIG.keys())}."
            )
        validated[key] = _validate_update_value(key, value)
    return validated


def _validate_remove_keys(remove_keys: Any) -> List[str]:
    if remove_keys is None:
        remove_keys = []
    if not isinstance(remove_keys, list):
        raise ToolValidationError("'removeKeys' must be a list of config keys.")
    cleaned: List[str] = []
    for key in remove_keys:
        if not isinstance(key, str):
            raise ToolValidationError(f"Unknown key in removeKeys: {key!r}")
        canonical = cg._LEGACY_KEY_MAP.get(key.strip(), key.strip())
        if canonical not in cg.DEFAULT_CONFIG:
            raise ToolValidationError(f"Unknown key in removeKeys: {key!r}")
        if canonical not in cleaned:
            cleaned.append(canonical)
    return cleaned


def _validate_model_overrides(pattern: str, overrides: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ToolValidationError("Model pattern keys must be non-empty strings.")
    if overrides is None:
        return None
    if not isinstance(overrides, dict):
        raise ToolValidationError(f"Overrides for model pattern '{pattern}' must be an object.")
    cleaned: Dict[str, Any] = {}
    for raw_key, value in overrides.items():
        if not isinstance(raw_key, str):
            raise ToolValidationError(
                f"Unknown model override key {raw_key!r} for '{pattern}'. "
                f"Allowed keys: {', '.join(cg._MODEL_OVERRIDE_KEYS)}."
            )
        key = cg._LEGACY_KEY_MAP.get(raw_key.strip(), raw_key.strip())
        if key not in cg._MODEL_OVERRIDE_KEYS:
            raise ToolValidationError(
                f"Unknown model override key {raw_key!r} for '{pattern}'. "
                f"Allowed keys: {', '.join(cg._MODEL_OVERRIDE_KEYS)}."
            )
        if key in _THRESHOLD_KEYS:
            cleaned[key] = _validate_threshold(key, value)
        elif key == "modelSwitchGuard":
            if (
                not isinstance(value, str)
                or value.strip().lower() not in cg.VALID_MODEL_SWITCH_MODES
            ):
                raise ToolValidationError(
                    f"Invalid modelSwitchGuard {value!r}. Must be one of: "
                    f"{', '.join(cg.VALID_MODEL_SWITCH_MODES)}."
                )
            cleaned[key] = value.strip().lower()
        elif key == "idleColdReadMinutes":
            cleaned[key] = _validate_idle_minutes(key, value)
        elif key == "idleColdReadMode":
            cleaned[key] = _validate_idle_mode(key, value)
        elif key == "coldMissMaxHitPct":
            cleaned[key] = _validate_hit_pct(key, value)
        elif key == "maxCompactionsBeforeHandoff":
            cleaned[key] = _validate_int(key, value, minimum=0)
    return cleaned


def _validate_thresholds_by_model(mapping: Any) -> Dict[str, Optional[Dict[str, Any]]]:
    if not isinstance(mapping, dict):
        raise ToolValidationError("'thresholdsByModel' must be an object mapping model patterns to overrides.")
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    seen_lower: Dict[str, str] = {}
    for pattern, overrides in mapping.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ToolValidationError("Model pattern keys in thresholdsByModel must be non-empty strings.")
        norm = pattern.strip()
        low = norm.lower()
        if low in seen_lower:
            raise ToolValidationError(
                f"Duplicate model pattern '{norm}' conflicts with '{seen_lower[low]}' (matching is case-insensitive)."
            )
        seen_lower[low] = norm
        out[norm] = _validate_model_overrides(norm, overrides)
    return out


# ---------------------------------------------------------------------------
# User config persistence
# ---------------------------------------------------------------------------

def _read_user_config(path: Path, strict: bool = False) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        if strict:
            raise ToolValidationError(f"User config file '{path}' must contain a JSON object; fix or reset it first.")
        return {}
    except ToolValidationError:
        raise
    except Exception as exc:
        if strict:
            raise ToolValidationError(
                f"User config file '{path}' contains invalid JSON ({exc}); fix or reset it before saving."
            ) from exc
        return {}


def _workspace_from_args(args: Dict[str, Any]) -> Optional[Path]:
    cwd = args.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return Path(cwd.strip()).expanduser()
    return None


def _load_ui_html() -> Optional[str]:
    override = os.environ.get("COMPACT_GUARD_UI_HTML")
    if override and Path(override).is_file():
        try:
            return Path(override).read_text(encoding="utf-8")
        except Exception:
            return None
    candidates: List[Path] = []
    env_root = os.environ.get("PLUGIN_ROOT")
    if env_root:
        candidates.append(Path(env_root) / "assets" / "settings-ui.html")
    candidates.append(Path(__file__).resolve().parent.parent / "assets" / "settings-ui.html")
    for candidate in candidates:
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8")
            except Exception:
                continue
    return None


# ---------------------------------------------------------------------------
# State snapshot + notice previews
# ---------------------------------------------------------------------------

_PREVIEW_TIERS = (
    "sweet_spot",
    "hard_ceiling",
    "cold_miss",
    "handoff",
    "account_switch",
    "model_switch",
    "idle_cold_read",
)


def _preview_resolved(cfg: Dict[str, Any]) -> Dict[str, Optional[int]]:
    return {
        key: cg.parse_threshold(cfg.get(key), cg.DEFAULT_CTX_CAP)
        for key in cg._PREVIEW_THRESHOLD_KEYS
    }


def _build_resolved_structured(cfg: Dict[str, Any], ctx_cap: int) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key in cg._PREVIEW_THRESHOLD_KEYS:
        raw = cfg.get(key)
        tokens = cg.parse_threshold(raw, ctx_cap)
        label = cg.format_threshold_label(raw, tokens, ctx_cap)
        pct = round((tokens / float(ctx_cap)) * 100.0, 1) if tokens is not None else None
        out[key] = {
            "raw": raw,
            "tokens": tokens,
            "label": label,
            "pct": pct,
        }
    return out


def _preview_metrics_for_tier(tier: str) -> Tuple[Dict[str, Any], float]:
    spec = _PREVIEW_TIER_METRICS.get(tier) or _PREVIEW_TIER_METRICS["sweet_spot"]
    metrics = {
        "totalInput": spec["totalInput"],
        "ctxCap": spec["ctxCap"],
        "cacheHitPct": spec["cacheHitPct"],
        "compactionCount": spec["compactionCount"],
    }
    if "idleMinutes" in spec:
        metrics["idleMinutes"] = spec["idleMinutes"]
    if "fromModel" in spec:
        metrics["fromModel"] = spec["fromModel"]
    if "toModel" in spec:
        metrics["toModel"] = spec["toModel"]
    return metrics, float(spec["pct"])


def _build_preview_entry(
    style: str,
    lang: str,
    cfg: Dict[str, Any],
    resolved: Dict[str, Optional[int]],
    tier: str = "sweet_spot",
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    style_cfg = dict(cfg)
    style_cfg["noticeStyle"] = style
    if mode in ("guard", "advise"):
        if tier == "account_switch":
            style_cfg["accountSwitchGuard"] = mode
        elif tier == "model_switch":
            style_cfg["modelSwitchGuard"] = mode
        elif tier == "idle_cold_read":
            style_cfg["idleColdReadMode"] = mode
    metrics, pct = _preview_metrics_for_tier(tier)
    if tier == "idle_cold_read":
        idle_minutes = metrics.get("idleMinutes", 25)
        markdown = cg.build_idle_cold_read_notice(
            tier,
            metrics,
            pct,
            lang,
            style_cfg,
            resolved,
            idle_minutes=idle_minutes,
            mode=mode if mode in ("guard", "advise") else None,
        )
    elif tier == "model_switch":
        markdown = cg.build_model_switch_notice(
            "high",
            metrics,
            pct,
            lang,
            style_cfg,
            from_model=metrics.get("fromModel", "Gemini Neon (High)"),
            to_model=metrics.get("toModel", "Claude Sonnet 5.5 (Medium)"),
            mode=mode if mode in ("guard", "advise") else None,
        )
    else:
        markdown = cg.build_notice_markdown(
            tier, metrics, pct, lang, style_cfg, resolved
        )
    bar = cg.render_progress_bar(pct, 10)
    pct_i = int(round(pct))
    used_k = cg._fmt_k(metrics["totalInput"])
    cap_k = f"{metrics['ctxCap'] // 1000}k"
    hit = f"{metrics['cacheHitPct']:.1f}%"
    compactions = int(metrics["compactionCount"])
    sweet_lbl = cg.format_threshold_label(
        cfg.get("sweetSpot"), resolved.get("sweetSpot"), cg.DEFAULT_CTX_CAP
    )
    hard_lbl = cg.format_threshold_label(
        cfg.get("hardCeiling"), resolved.get("hardCeiling"), cg.DEFAULT_CTX_CAP
    )
    label_key_by_tier = {
        "sweet_spot": "sweetSpot",
        "hard_ceiling": "hardCeiling",
        "cold_miss": "coldMissMinTokens",
        "handoff": "hardCeiling",
        "account_switch": "accountSwitchThreshold",
        "model_switch": "modelSwitchThreshold",
        "idle_cold_read": "idleColdReadThreshold",
    }
    label_key = label_key_by_tier.get(tier, "sweetSpot")
    threshold_lbl = (
        sweet_lbl
        if tier == "sweet_spot"
        else cg.format_threshold_label(
            cfg.get(label_key), resolved.get(label_key), cg.DEFAULT_CTX_CAP
        )
    )
    entry: Dict[str, Any] = {
        "style": style,
        "lang": lang,
        "tier": tier,
        "markdown": markdown,
        "progressBar": bar,
        "pct": pct,
        "pctRounded": pct_i,
        "usedTokens": metrics["totalInput"],
        "ctxCap": metrics["ctxCap"],
        "cacheHitPct": metrics["cacheHitPct"],
        "compactions": compactions,
        "thresholdLabel": threshold_lbl,
        "hardCeilingLabel": hard_lbl,
    }
    if metrics.get("idleMinutes") is not None:
        entry["idleMinutes"] = metrics["idleMinutes"]
    if style == "card":
        if tier == "sweet_spot":
            entry["alertType"] = "tip"
            if lang == "zh":
                entry["headline"] = "Compact Guard · 甜品区"
                entry["metaLine"] = f"{bar}  {pct_i}%  ({used_k} / {cap_k}) · 命中 {hit} · 已压 {compactions} 次"
                entry["body"] = "建议节点完成后 /compact <下一步>（长停顿或换号前最省额度 · 0 Token 注入）"
                entry["pillText"] = ""
            else:
                entry["headline"] = "Compact Guard · Sweet Spot"
                entry["metaLine"] = f"{bar}  {pct_i}%  ({used_k} / {cap_k}) · hit {hit} · compactions {compactions}"
                entry["body"] = (
                    "Run /compact <next-step> at your next milestone "
                    "(saves most before pauses/switches · 0 tokens injected)"
                )
                entry["pillText"] = ""
        else:
            alert_map = {
                "hard_ceiling": "warning",
                "cold_miss": "note",
                "handoff": "important",
                "account_switch": "warning",
                "model_switch": "important",
                "idle_cold_read": "warning",
            }
            entry["alertType"] = alert_map.get(tier, "tip")
            lines = markdown.splitlines()
            plain = [ln[2:] if ln.startswith("> ") else ln for ln in lines]
            header = plain[1] if len(plain) > 1 else ""
            body = plain[2] if len(plain) > 2 else ""
            close_bold = header.find("**", 2)
            if close_bold >= 0:
                head_part = header[: close_bold + 2]
                meta_part = header[close_bold + 2 :]
            else:
                head_part, meta_part = header, ""
            head_text = head_part.strip()
            if head_text.startswith("**") and head_text.endswith("**") and len(head_text) >= 4:
                head_text = head_text[2:-2]
            entry["headline"] = head_text.strip()
            meta_text = meta_part.strip()
            if meta_text.startswith("·"):
                meta_text = meta_text[1:].strip()
            entry["metaLine"] = " ".join(meta_text.split())
            entry["body"] = body.strip()
            entry["pillText"] = ""
    elif style == "compact":
        entry["alertType"] = "compact"
        pill = markdown[2:] if markdown.startswith("> ") else markdown
        entry["headline"] = pill
        entry["metaLine"] = ""
        entry["body"] = ""
        entry["pillText"] = pill
    elif style == "detailed":
        entry["alertType"] = "detailed"
        lines = markdown.splitlines()
        entry["headline"] = lines[0] if lines else ""
        entry["body"] = "\n".join(lines[1:])
        entry["metaLine"] = ""
        entry["pillText"] = ""
    else:
        entry["alertType"] = "off"
        if lang == "zh":
            entry["headline"] = "已关闭聊天内提醒"
            entry["body"] = "仍会更新状态，并可照常触发系统桌面 Toast 通知。"
        else:
            entry["headline"] = "Inline chat notices are off"
            entry["body"] = "State still updates and optional desktop toasts still fire."
        entry["metaLine"] = ""
        entry["pillText"] = ""
    return entry


def build_notice_previews(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    resolved = _preview_resolved(cfg)
    previews: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for style in cg.VALID_NOTICE_STYLES:
        previews[style] = {
            lang: _build_preview_entry(style, lang, cfg, resolved) for lang in ("zh", "en")
        }
    return previews


def build_notice_previews_by_tier(
    cfg: Dict[str, Any],
) -> Dict[str, Dict[str, Dict[str, Dict[str, Any]]]]:
    resolved = _preview_resolved(cfg)
    previews: Dict[str, Dict[str, Dict[str, Dict[str, Any]]]] = {}
    for tier in _PREVIEW_TIERS:
        previews[tier] = {}
        for style in cg.VALID_NOTICE_STYLES:
            previews[tier][style] = {
                lang: _build_preview_entry(style, lang, cfg, resolved, tier=tier)
                for lang in ("zh", "en")
            }
    return previews


def build_notice_previews_by_mode(
    cfg: Dict[str, Any],
) -> Dict[str, Dict[str, Dict[str, Dict[str, Dict[str, Any]]]]]:
    resolved = _preview_resolved(cfg)
    previews: Dict[str, Dict[str, Dict[str, Dict[str, Dict[str, Any]]]]] = {}
    for tier in ("account_switch", "model_switch", "idle_cold_read"):
        previews[tier] = {}
        for mode in ("guard", "advise"):
            previews[tier][mode] = {}
            for style in cg.VALID_NOTICE_STYLES:
                previews[tier][mode][style] = {
                    lang: _build_preview_entry(
                        style, lang, cfg, resolved, tier=tier, mode=mode
                    )
                    for lang in ("zh", "en")
                }
    return previews


def _model_switch_status(cfg: Dict[str, Any]) -> Dict[str, Any]:
    threshold = cfg.get("modelSwitchThreshold", "35%")
    return {
        "mode": cg._coerce_model_switch_mode(cfg.get("modelSwitchGuard", "guard"), "guard"),
        "threshold": threshold,
        "resolvedOn512k": cg.parse_threshold(threshold, 512_000),
        "resolvedOn200k": cg.parse_threshold(threshold, 200_000),
    }


def _idle_cold_read_status(cfg: Dict[str, Any]) -> Dict[str, Any]:
    threshold = cfg.get("idleColdReadThreshold", "35%")
    return {
        "mode": cg._coerce_idle_cold_read_mode(cfg.get("idleColdReadMode", "advise"), "advise"),
        "minutes": cg._coerce_idle_cold_read_minutes(cfg.get("idleColdReadMinutes", 0), 0),
        "threshold": threshold,
        "resolvedOn512k": cg.parse_threshold(threshold, 512_000),
        "resolvedOn200k": cg.parse_threshold(threshold, 200_000),
    }


def build_state_snapshot(
    cwd: Optional[str] = None,
    include_doctor: bool = True,
) -> Dict[str, Any]:
    workspace_dir = Path(cwd).expanduser() if isinstance(cwd, str) and cwd.strip() else None
    ufile = cg.user_config_path()
    cfg, sources = cg._load_config_with_sources(
        plugin_root=None,
        workspace_dir=workspace_dir,
        user_cfg_file=ufile,
    )
    sources_out = dict(sources)
    sources_out["envOverrides"] = sorted(sources.get("env") or [])
    if include_doctor:
        doctor = dict(
            cg.build_doctor_report(
                plugin_root=None,
                workspace_dir=workspace_dir,
                user_cfg_file=ufile,
                _preloaded=(cfg, sources),
            )
        )
    else:
        sw_mode = cg._coerce_account_switch_mode(
            cfg.get("accountSwitchGuard", "guard"), "guard"
        )
        sw_threshold = cfg.get("accountSwitchThreshold", "40%")
        doctor = {
            "version": cg.VERSION,
            "configSources": sources,
            "effectiveConfig": cfg,
            "accountSwitchGuard": sw_mode,
            "accountSwitchStatus": {
                "guardMode": sw_mode,
                "threshold": sw_threshold,
                "resolvedOn512k": cg.parse_threshold(sw_threshold, 512_000),
                "resolvedOn200k": cg.parse_threshold(sw_threshold, 200_000),
            },
            "modelSwitchGuard": cg._coerce_model_switch_mode(
                cfg.get("modelSwitchGuard", "guard"), "guard"
            ),
            "modelSwitchStatus": _model_switch_status(cfg),
            "idleColdReadStatus": _idle_cold_read_status(cfg),
            "healthWarnings": cg.compute_health_warnings(cfg),
            "recentHistory": [],
            "historySummary": cg.summarize_history([]),
            "recentConversations": [],
            "siblingAutoCompactDetected": False,
        }
    doctor.setdefault("modelSwitchStatus", _model_switch_status(cfg))
    doctor.setdefault("idleColdReadStatus", _idle_cold_read_status(cfg))
    doctor.setdefault("recentHistory", [])
    doctor.setdefault(
        "historySummary",
        cg.summarize_history(doctor.get("recentHistory") or []),
    )
    doctor.setdefault("healthWarnings", cg.compute_health_warnings(cfg))
    defaults = dict(cg.DEFAULT_CONFIG)
    defaults["thresholdsByModel"] = {}
    lower_layer_model_keys = cg.collect_lower_layer_model_keys(cwd=workspace_dir)
    return {
        "version": APP_VERSION,
        "cwd": str(workspace_dir) if workspace_dir is not None else None,
        "effectiveConfig": cfg,
        "defaults": defaults,
        "userConfig": _read_user_config(ufile),
        "userConfigPath": str(ufile),
        "sources": sources_out,
        "resolvedAt512k": _build_resolved_structured(cfg, cg.DEFAULT_CTX_CAP),
        "resolvedAt200k": _build_resolved_structured(cfg, 200_000),
        "resolvedAt1M": _build_resolved_structured(cfg, 1_000_000),
        "validNoticeStyles": list(cg.VALID_NOTICE_STYLES),
        "validLanguages": list(VALID_LANGUAGES),
        "detectedClientLanguage": cg.detect_antigravity_locale(),
        "validAccountSwitchModes": list(cg.VALID_ACCOUNT_SWITCH_MODES),
        "validModelSwitchModes": list(cg.VALID_MODEL_SWITCH_MODES),
        "validIdleColdReadModes": list(cg.VALID_IDLE_COLD_READ_MODES),
        "modelOverrideKeys": list(cg._MODEL_OVERRIDE_KEYS),
        "lowerLayerModelKeys": lower_layer_model_keys,
        "doctor": doctor,
        "doctorDeferred": not include_doctor,
        "modelSwitchStatus": doctor.get("modelSwitchStatus"),
        "idleColdReadStatus": doctor.get("idleColdReadStatus"),
        "recentHistory": doctor.get("recentHistory", []),
        "historySummary": doctor.get("historySummary"),
        "healthWarnings": doctor.get("healthWarnings", []),
        "tokenSavingsSummary": doctor.get("tokenSavingsSummary") if include_doctor else None,
        "cacheMissAttribution": doctor.get("cacheMissAttribution") if include_doctor else None,
        "noticePreviews": build_notice_previews(cfg),
        "noticePreviewsByTier": build_notice_previews_by_tier(cfg),
        "noticePreviewsByMode": build_notice_previews_by_mode(cfg),
    }


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def _format_compact_tokens(value: Any) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "--"
    if not math.isfinite(num):
        return "--"
    abs_num = abs(num)
    if abs_num >= 1_000_000_000:
        return f"{num / 1_000_000_000:.1f}B"
    if abs_num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M"
    if abs_num >= 1_000:
        return f"{num / 1_000:.1f}K"
    return str(int(round(num)))


def _snapshot_text(snapshot: Dict[str, Any], prefix: str) -> str:
    eff = snapshot["effectiveConfig"]
    res = snapshot["resolvedAt512k"]

    def _label(key: str) -> str:
        entry = res.get(key)
        if isinstance(entry, dict):
            return str(entry.get("label", "off"))
        return str(entry)

    toast_state = "on" if eff.get("desktopToast") else "off"
    idle_status = snapshot.get("idleColdReadStatus") or {}
    idle_mode = idle_status.get("mode", eff.get("idleColdReadMode", "advise"))
    idle_minutes = idle_status.get("minutes", eff.get("idleColdReadMinutes", 0))
    savings = snapshot.get("tokenSavingsSummary")
    roi_line = ""
    if isinstance(savings, dict):
        lifetime = savings.get("lifetime") if isinstance(savings.get("lifetime"), dict) else {}
        attribution = snapshot.get("cacheMissAttribution")
        guarded = (
            attribution.get("guardedEvents")
            if isinstance(attribution, dict)
            and isinstance(attribution.get("guardedEvents"), dict)
            else {}
        )
        roi_line = (
            f"\nROI (lifetime): compactions={int(lifetime.get('compactions', 0))} | "
            f"positiveRoi={float(lifetime.get('positiveRoiPct', 0.0)):.1f}% | "
            f"estNetSaved={_format_compact_tokens(lifetime.get('netUncachedEquivSaved', 0))} "
            f"(uncached-equiv) | "
            f"grossAvoided={_format_compact_tokens(lifetime.get('grossInputAvoided', 0))} | "
            f"coldReadsGuarded={int(guarded.get('totalColdReadsGuarded', 0))}"
        )
    return (
        f"{prefix}\n"
        f"Notice style: {eff.get('noticeStyle', 'card')} | Desktop toast: {toast_state} | "
        f"Language: {eff.get('language', 'auto')}\n"
        f"Sweet spot: {_label('sweetSpot')} | Hard ceiling: {_label('hardCeiling')} | "
        f"Reset below: {_label('resetBelow')}\n"
        f"Account switch guard: {eff.get('accountSwitchGuard', 'guard')} | "
        f"Threshold: {_label('accountSwitchThreshold')}\n"
        f"Model switch guard: {eff.get('modelSwitchGuard', 'guard')} | "
        f"Threshold: {_label('modelSwitchThreshold')}\n"
        f"Idle cold-read: {idle_mode} | Minutes: {idle_minutes} | "
        f"Threshold: {_label('idleColdReadThreshold')}\n"
        f"User config: {snapshot['userConfigPath']}{roi_line}"
    )


def _tool_open_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    snapshot = build_state_snapshot(cwd=args.get("cwd"))
    text = _snapshot_text(
        snapshot,
        f"Compact Guard Settings v{VERSION} opened. Use the Plugins sidebar or side panel + menu to configure it visually.",
    )
    return text, snapshot


def _parse_include_doctor(args: Dict[str, Any]) -> bool:
    include_doctor = args.get("includeDoctor", True)
    if include_doctor is None:
        include_doctor = True
    if not isinstance(include_doctor, bool):
        raise ToolValidationError("'includeDoctor' must be a boolean (true or false).")
    return include_doctor


def _tool_get_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    include_doctor = _parse_include_doctor(args)
    snapshot = build_state_snapshot(
        cwd=args.get("cwd"),
        include_doctor=include_doctor,
    )
    return _snapshot_text(snapshot, f"Compact Guard settings loaded (v{VERSION})."), snapshot


def _tool_save_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    validated = _validate_updates(args.get("updates", {}))

    if "thresholdsByModel" in args and args.get("thresholdsByModel") is not None:
        validated["thresholdsByModel"] = _validate_thresholds_by_model(args["thresholdsByModel"])

    cleaned_remove = _validate_remove_keys(args.get("removeKeys", []))
    include_doctor = _parse_include_doctor(args)

    ufile = cg.user_config_path()
    with cg._locked_file(ufile):
        existing = _read_user_config(ufile, strict=True)
        for key in cleaned_remove:
            existing.pop(key, None)
        existing.update(validated)
        for legacy_key, canonical_key in cg._LEGACY_KEY_MAP.items():
            if canonical_key in validated or canonical_key in cleaned_remove:
                existing.pop(legacy_key, None)
        cg._atomic_write_json_file(ufile, existing, trailing_newline=True)

    snapshot = build_state_snapshot(cwd=args.get("cwd"), include_doctor=include_doctor)
    structured = dict(snapshot)
    structured["ok"] = True
    structured["saved"] = True
    structured["savedKeys"] = sorted(validated.keys())
    structured["removedKeys"] = cleaned_remove
    saved_text = ", ".join(sorted(validated.keys())) or "none"
    removed_text = ", ".join(cleaned_remove) or "none"
    text = _snapshot_text(
        snapshot,
        f"Compact Guard settings saved. Updated: {saved_text}. Removed: {removed_text}.",
    )
    return text, structured


def _tool_reset_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    ufile = cg.user_config_path()
    removed = False
    with cg._locked_file(ufile):
        if ufile.is_file():
            try:
                for attempt in range(5):
                    try:
                        ufile.unlink(missing_ok=True)
                        removed = True
                        break
                    except PermissionError:
                        if attempt >= 4:
                            raise
                        time.sleep(0.02 * (attempt + 1))
            except OSError as exc:
                raise ToolValidationError(f"Could not remove user config at {ufile}: {exc}")
    snapshot = build_state_snapshot(cwd=args.get("cwd"))
    structured = dict(snapshot)
    structured["ok"] = True
    structured["reset"] = removed
    text = _snapshot_text(
        snapshot,
        "Compact Guard user overrides reset to defaults." if removed else "No user override file existed; defaults are active.",
    )
    return text, structured


def _tool_test_toast(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    workspace_dir = _workspace_from_args(args)
    cfg = cg.load_config(plugin_root=None, workspace_dir=workspace_dir)

    if "language" in args and args.get("language") is not None:
        raw_arg_lang = args.get("language")
        if (
            not isinstance(raw_arg_lang, str)
            or raw_arg_lang.strip().lower() not in VALID_LANGUAGES
        ):
            raise ToolValidationError(
                f"Invalid language {raw_arg_lang!r}. Must be one of: {', '.join(VALID_LANGUAGES)}."
            )
        raw_lang = raw_arg_lang.strip().lower()
    else:
        raw_lang = str(cfg.get("language", "auto")).strip().lower()
        if raw_lang not in VALID_LANGUAGES:
            raw_lang = "auto"

    if raw_lang == "client":
        resolved_lang = (
            cg.detect_antigravity_locale()
            or cg._normalize_client_locale(args.get("locale"))
            or cg._detect_os_locale()
            or "en"
        )
        lang = "zh" if resolved_lang == "zh" else "en"
    elif raw_lang == "auto":
        resolved_lang = (
            cg._normalize_client_locale(args.get("locale"))
            or cg.detect_antigravity_locale()
            or cg._detect_os_locale()
            or "en"
        )
        lang = "zh" if resolved_lang == "zh" else "en"
    elif raw_lang == "zh":
        lang = "zh"
    else:
        lang = "en"

    if lang == "zh":
        title = "Compact Guard · 测试通知"
        body = "桌面通知已开启，上下文提醒将以此方式弹出。"
    else:
        title = "Compact Guard · Test Notification"
        body = "Desktop toasts are working. Compact Guard alerts will appear like this."

    try:
        sent = bool(cg.send_desktop_toast(title, body))
    except Exception:
        sent = False

    status = "sent" if sent else "could not be sent"
    text = f"Desktop toast preview {status}: {title} — {body}"
    structured = {
        "ok": True,
        "sent": sent,
        "title": title,
        "body": body,
        "language": lang,
    }
    return text, structured


_TOOL_HANDLERS: Dict[str, Callable[[Dict[str, Any]], Tuple[str, Dict[str, Any]]]] = {
    "open_settings": _tool_open_settings,
    "get_settings": _tool_get_settings,
    "save_settings": _tool_save_settings,
    "reset_settings": _tool_reset_settings,
    "test_toast": _tool_test_toast,
}


# ---------------------------------------------------------------------------
# JSON-RPC handling
# ---------------------------------------------------------------------------

def _success(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_request(msg: Any) -> Optional[Dict[str, Any]]:
    req_id = msg.get("id") if isinstance(msg, dict) else None
    try:
        return _dispatch_request(msg)
    except Exception as exc:
        return _error(req_id, -32603, f"Internal error: {type(exc).__name__}: {exc}")


def _dispatch_request(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid Request")
    if "id" not in msg or msg.get("id") is None:
        return None

    req_id = msg.get("id")
    method = msg.get("method")
    if not isinstance(method, str) or not method:
        return _error(req_id, -32600, "Invalid Request")

    params = msg.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return _error(req_id, -32602, "Invalid params")

    if method == "initialize":
        pv = params.get("protocolVersion")
        if not isinstance(pv, str) or not pv.strip():
            negotiated = DEFAULT_PROTOCOL_VERSION
        else:
            requested = pv.strip()
            negotiated = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else SUPPORTED_PROTOCOL_VERSIONS[-1]
            )
        return _success(
            req_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": SERVER_NAME, "version": APP_VERSION},
            },
        )

    if method == "ping":
        return _success(req_id, {})

    if method == "tools/list":
        return _success(req_id, {"tools": TOOLS})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _error(req_id, -32602, "Tool arguments must be an object")
        handler = _TOOL_HANDLERS.get(name)
        if handler is None:
            return _error(req_id, -32602, f"Unknown tool: {name}")
        try:
            text, structured = handler(args)
        except ToolValidationError as exc:
            message = str(exc)
            return _success(
                req_id,
                {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error: {message}"}],
                    "structuredContent": {"ok": False, "error": message},
                },
            )
        except Exception as exc:  # pragma: no cover - defensive fail-safe
            message = f"{type(exc).__name__}: {exc}"
            return _success(
                req_id,
                {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error: {message}"}],
                    "structuredContent": {"ok": False, "error": message},
                },
            )
        return _success(
            req_id,
            {
                "content": [{"type": "text", "text": text}],
                "structuredContent": structured,
            },
        )

    if method == "resources/list":
        return _success(req_id, {"resources": [RESOURCE_DEF]})

    if method == "resources/templates/list":
        return _success(req_id, {"resourceTemplates": []})

    if method == "resources/read":
        uri = params.get("uri")
        if uri != APP_URI:
            return _error(req_id, -32002, f"Resource not found: {uri}")
        html = _load_ui_html()
        if html is None:
            return _error(req_id, -32002, f"Resource content not found: {uri}")
        return _success(
            req_id,
            {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME,
                        "text": html,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ],
                "_meta": {"ui": {"prefersBorder": False}},
            },
        )

    return _error(req_id, -32601, f"Method not found: {method}")


def _write_response(response: Dict[str, Any]) -> None:
    payload = (json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(payload)
        buf.flush()
    else:
        sys.stdout.write(payload.decode("utf-8"))
        sys.stdout.flush()


def _process_line(line: str) -> None:
    text = line.strip()
    if not text:
        return
    try:
        msg = json.loads(text)
    except Exception as exc:
        _write_response(_error(None, -32700, f"Parse error: {exc}"))
        return
    response = handle_request(msg)
    if response is not None:
        _write_response(response)


def main() -> int:
    stdin = getattr(sys.stdin, "buffer", None)
    if stdin is not None:
        for raw in stdin:
            _process_line(raw.decode("utf-8", errors="replace"))
    else:
        for line in sys.stdin:
            _process_line(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
