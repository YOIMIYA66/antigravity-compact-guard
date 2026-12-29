#!/usr/bin/env python3
"""Compact Guard Settings MCP App server (v1.4.0).

Pure Python 3 standard library stdio MCP server implementing:
- MCP 2025-03-26 JSON-RPC over newline-delimited UTF-8 stdin/stdout
- MCP Apps SEP-1865 (2026-01-26) UI resource + host bridge metadata
- Antigravity UI entrypoints (`aux_pane` + `global`) on `open_settings`

All threshold parsing and config loading is delegated to `compact_guard.py`;
this server never prints anything except JSON-RPC responses to stdout.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import compact_guard as cg  # noqa: E402

APP_VERSION = "1.4.0"
SERVER_NAME = "compact-guard-settings"
APP_URI = "ui://compact-guard/settings.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

VALID_LANGUAGES = ("auto", "zh", "en")
_THRESHOLD_KEYS = ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt", "coldMissMinTokens")
_BOOL_KEYS = (
    "skipSubagents",
    "desktopToast",
    "hardBrake",
    "deduplicateWithAutoCompact",
    "coldMissEnabled",
)
_ENV_EXCLUDE = ("COMPACT_GUARD_CONFIG", "COMPACT_GUARD_UI_HTML", "COMPACT_GUARD_PYTHON")

_PREVIEW_METRICS = {
    "totalInput": 250_000,
    "ctxCap": 512_000,
    "cacheHitPct": 88.5,
    "compactionCount": 2,
}
_PREVIEW_PCT = 48.8

RESOURCE_DEF: Dict[str, Any] = {
    "uri": APP_URI,
    "name": "Compact Guard Settings",
    "description": "Visual settings panel for Compact Guard v1.4.0",
    "mimeType": APP_MIME,
    "_meta": {"ui": {"prefersBorder": False}},
}

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "open_settings",
        "title": "Compact Guard Settings",
        "description": (
            "Open the Compact Guard visual settings panel to configure notice styles, "
            "desktop toasts, thresholds, per-model overrides, and live diagnostics."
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
                }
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
                "language": {"type": "string", "enum": ["zh", "en"]},
                "locale": {"type": "string"},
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

def _validate_bool(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ToolValidationError(f"'{key}' must be a boolean (true or false).")
    return value


def _validate_int(key: str, value: Any, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolValidationError(f"'{key}' must be an integer.")
    if value < minimum:
        raise ToolValidationError(f"'{key}' must be >= {minimum}.")
    return value


def _validate_hit_pct(key: str, value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolValidationError(f"'{key}' must be a number between 0 and 100.")
    if value != value or value < 0 or value > 100:
        raise ToolValidationError(f"'{key}' must be between 0 and 100.")
    return int(value) if float(value).is_integer() else round(float(value), 2)


def _validate_threshold(key: str, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ToolValidationError(f"'{key}' must be a percentage, token count, or 'off'.")
    if isinstance(value, (int, float)):
        if value != value or value < 0:
            raise ToolValidationError(f"'{key}' must be non-negative.")
        if value == 0:
            return None
        if cg.parse_threshold(value, cg.DEFAULT_CTX_CAP) is None:
            raise ToolValidationError(f"Invalid threshold for '{key}': {value!r}")
        return int(value) if float(value).is_integer() else value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ToolValidationError(f"'{key}' cannot be empty; use 'off' to disable.")
        low = text.lower()
        if low in ("off", "none", "null", "false", "0"):
            return None
        match = cg._THRESH_RE.match(text)
        if not match:
            raise ToolValidationError(
                f"Invalid threshold for '{key}': {value!r}. Use e.g. '48%', '260K', '0.3M', or 'off'."
            )
        num = float(match.group(1))
        unit = (match.group(2) or "").lower()
        if num <= 0:
            raise ToolValidationError(f"'{key}' must be greater than zero (or 'off').")
        if unit == "%" and num > 100:
            raise ToolValidationError(f"'{key}' percentage must be between 0 and 100.")
        if cg.parse_threshold(text, cg.DEFAULT_CTX_CAP) is None:
            raise ToolValidationError(f"Invalid threshold for '{key}': {value!r}")
        return text
    raise ToolValidationError(f"'{key}' has an unsupported value type.")


def _validate_update_value(key: str, value: Any) -> Any:
    if key == "noticeStyle":
        if not isinstance(value, str) or value.strip().lower() not in cg.VALID_NOTICE_STYLES:
            raise ToolValidationError(
                f"Invalid noticeStyle {value!r}. Must be one of: {', '.join(cg.VALID_NOTICE_STYLES)}."
            )
        return value.strip().lower()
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


def _validate_model_overrides(pattern: str, overrides: Any) -> Dict[str, Any]:
    if not isinstance(pattern, str) or not pattern.strip():
        raise ToolValidationError("Model pattern keys must be non-empty strings.")
    if not isinstance(overrides, dict):
        raise ToolValidationError(f"Overrides for model pattern '{pattern}' must be an object.")
    cleaned: Dict[str, Any] = {}
    for key, value in overrides.items():
        if not isinstance(key, str) or key not in cg._MODEL_OVERRIDE_KEYS:
            raise ToolValidationError(
                f"Unknown model override key {key!r} for '{pattern}'. "
                f"Allowed keys: {', '.join(cg._MODEL_OVERRIDE_KEYS)}."
            )
        if key in ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt", "coldMissMinTokens"):
            cleaned[key] = _validate_threshold(key, value)
        elif key == "coldMissMaxHitPct":
            cleaned[key] = _validate_hit_pct(key, value)
        elif key == "maxCompactionsBeforeHandoff":
            cleaned[key] = _validate_int(key, value, minimum=0)
    return cleaned


def _validate_thresholds_by_model(mapping: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(mapping, dict):
        raise ToolValidationError("'thresholdsByModel' must be an object mapping model patterns to overrides.")
    out: Dict[str, Dict[str, Any]] = {}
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


def _atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _collect_env_overrides() -> List[str]:
    names: List[str] = []
    for key, value in os.environ.items():
        if not key.startswith("COMPACT_GUARD_"):
            continue
        if key in _ENV_EXCLUDE:
            continue
        if value is not None and str(value).strip() != "":
            names.append(key)
    return sorted(names)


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

def _build_preview_entry(style: str, lang: str, cfg: Dict[str, Any], resolved: Dict[str, Optional[int]]) -> Dict[str, Any]:
    style_cfg = dict(cfg)
    style_cfg["noticeStyle"] = style
    markdown = cg.build_notice_markdown(
        "sweet_spot", _PREVIEW_METRICS, _PREVIEW_PCT, lang, style_cfg, resolved
    )
    bar = cg.render_progress_bar(_PREVIEW_PCT, 10)
    pct_i = int(round(_PREVIEW_PCT))
    sweet_lbl = cg.format_threshold_label(cfg.get("sweetSpot"), resolved["sweetSpot"], cg.DEFAULT_CTX_CAP)
    hard_lbl = cg.format_threshold_label(cfg.get("hardCeiling"), resolved["hardCeiling"], cg.DEFAULT_CTX_CAP)
    entry: Dict[str, Any] = {
        "style": style,
        "lang": lang,
        "tier": "sweet_spot",
        "markdown": markdown,
        "progressBar": bar,
        "pct": _PREVIEW_PCT,
        "pctRounded": pct_i,
        "usedTokens": _PREVIEW_METRICS["totalInput"],
        "ctxCap": _PREVIEW_METRICS["ctxCap"],
        "cacheHitPct": _PREVIEW_METRICS["cacheHitPct"],
        "compactions": _PREVIEW_METRICS["compactionCount"],
        "thresholdLabel": sweet_lbl,
        "hardCeilingLabel": hard_lbl,
    }
    if style == "card":
        entry["alertType"] = "tip"
        if lang == "zh":
            entry["headline"] = "Compact Guard · 甜品区"
            entry["metaLine"] = f"{bar}  {pct_i}%  (250.0k / 512k) · 命中 88.5% · 已压 2 次"
            entry["body"] = "建议节点完成后 /compact <下一步>（长停顿或换号前最省额度 · 0 Token 注入）"
            entry["pillText"] = ""
        else:
            entry["headline"] = "Compact Guard · Sweet Spot"
            entry["metaLine"] = f"{bar}  {pct_i}%  (250.0k / 512k) · hit 88.5% · compactions 2"
            entry["body"] = (
                "Run /compact <next-step> at your next milestone "
                "(saves most before pauses/switches · 0 tokens injected)"
            )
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
    resolved = {
        "sweetSpot": cg.parse_threshold(cfg.get("sweetSpot"), cg.DEFAULT_CTX_CAP),
        "hardCeiling": cg.parse_threshold(cfg.get("hardCeiling"), cg.DEFAULT_CTX_CAP),
        "resetBelow": cg.parse_threshold(cfg.get("resetBelow"), cg.DEFAULT_CTX_CAP),
        "hardBrakeAt": cg.parse_threshold(cfg.get("hardBrakeAt"), cg.DEFAULT_CTX_CAP),
        "coldMissMinTokens": cg.parse_threshold(cfg.get("coldMissMinTokens"), cg.DEFAULT_CTX_CAP),
    }
    previews: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for style in cg.VALID_NOTICE_STYLES:
        previews[style] = {
            lang: _build_preview_entry(style, lang, cfg, resolved) for lang in ("zh", "en")
        }
    return previews


def build_state_snapshot(cwd: Optional[str] = None) -> Dict[str, Any]:
    workspace_dir = Path(cwd).expanduser() if isinstance(cwd, str) and cwd.strip() else None
    ufile = cg.user_config_path()
    cfg, sources = cg._load_config_with_sources(
        plugin_root=None,
        workspace_dir=workspace_dir,
        user_cfg_file=ufile,
    )
    sources_out = dict(sources)
    sources_out["envOverrides"] = _collect_env_overrides()
    doctor = cg.build_doctor_report(
        plugin_root=None,
        workspace_dir=workspace_dir,
        user_cfg_file=ufile,
    )
    defaults = dict(cg.DEFAULT_CONFIG)
    defaults["thresholdsByModel"] = {}
    return {
        "version": APP_VERSION,
        "cwd": str(workspace_dir) if workspace_dir is not None else None,
        "effectiveConfig": cfg,
        "defaults": defaults,
        "userConfig": _read_user_config(ufile),
        "userConfigPath": str(ufile),
        "sources": sources_out,
        "resolvedAt512k": cg._resolve_preview_map(cfg, cg.DEFAULT_CTX_CAP),
        "validNoticeStyles": list(cg.VALID_NOTICE_STYLES),
        "modelOverrideKeys": list(cg._MODEL_OVERRIDE_KEYS),
        "doctor": doctor,
        "noticePreviews": build_notice_previews(cfg),
    }


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def _snapshot_text(snapshot: Dict[str, Any], prefix: str) -> str:
    eff = snapshot["effectiveConfig"]
    res = snapshot["resolvedAt512k"]
    toast_state = "on" if eff.get("desktopToast") else "off"
    return (
        f"{prefix}\n"
        f"Notice style: {eff.get('noticeStyle', 'card')} | Desktop toast: {toast_state} | "
        f"Language: {eff.get('language', 'auto')}\n"
        f"Sweet spot: {res.get('sweetSpot')} | Hard ceiling: {res.get('hardCeiling')} | "
        f"Reset below: {res.get('resetBelow')}\n"
        f"User config: {snapshot['userConfigPath']}"
    )


def _tool_open_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    snapshot = build_state_snapshot(cwd=args.get("cwd"))
    text = _snapshot_text(
        snapshot,
        "Compact Guard Settings v1.4.0 opened. Use the Plugins sidebar or side panel + menu to configure it visually.",
    )
    return text, snapshot


def _tool_get_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    snapshot = build_state_snapshot(cwd=args.get("cwd"))
    return _snapshot_text(snapshot, "Compact Guard settings loaded (v1.4.0)."), snapshot


def _tool_save_settings(args: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    updates_in = args.get("updates", {})
    if updates_in is None:
        updates_in = {}
    if not isinstance(updates_in, dict):
        raise ToolValidationError("'updates' must be an object of config keys.")
    validated: Dict[str, Any] = {}
    for key, value in updates_in.items():
        if not isinstance(key, str) or key not in cg.DEFAULT_CONFIG:
            raise ToolValidationError(
                f"Unknown config key '{key}'. Valid keys: {', '.join(cg.DEFAULT_CONFIG.keys())}."
            )
        validated[key] = _validate_update_value(key, value)

    if "thresholdsByModel" in args and args.get("thresholdsByModel") is not None:
        validated["thresholdsByModel"] = _validate_thresholds_by_model(args["thresholdsByModel"])

    remove_keys = args.get("removeKeys", [])
    if remove_keys is None:
        remove_keys = []
    if not isinstance(remove_keys, list):
        raise ToolValidationError("'removeKeys' must be a list of config keys.")
    cleaned_remove: List[str] = []
    for key in remove_keys:
        if not isinstance(key, str) or key not in cg.DEFAULT_CONFIG:
            raise ToolValidationError(f"Unknown key in removeKeys: {key!r}")
        cleaned_remove.append(key)

    ufile = cg.user_config_path()
    existing = _read_user_config(ufile, strict=True)
    existing.update(validated)
    for key in cleaned_remove:
        existing.pop(key, None)
    _atomic_write_json(ufile, existing)

    snapshot = build_state_snapshot(cwd=args.get("cwd"))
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
    if ufile.is_file():
        try:
            ufile.unlink()
            removed = True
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
    cfg = cg.load_config(plugin_root=None)
    raw_lang = args.get("language") or cfg.get("language", "auto")
    raw_lang = str(raw_lang).strip().lower()
    if raw_lang in ("zh", "zh-cn", "cn"):
        lang = "zh"
    elif raw_lang in ("en", "en-us"):
        lang = "en"
    else:
        locale = str(args.get("locale") or "").strip().lower()
        lang = "zh" if locale.startswith("zh") else "en"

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
            pv = DEFAULT_PROTOCOL_VERSION
        return _success(
            req_id,
            {
                "protocolVersion": pv,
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
