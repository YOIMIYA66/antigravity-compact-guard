"""Unit tests for Compact Guard v1.5.0 PreInvocation hook, account-switch guard and CLI."""

from __future__ import annotations

import io
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import compact_guard as cg  # noqa: E402


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(payload)) + payload


def build_fake_gen_metadata(
    uncached: int,
    cached: int,
    ctx_cap: int = 512_000,
    model_name: str = "Gemini Neon (High)",
) -> bytes:
    f4 = _pb_varint(2, uncached) + _pb_varint(5, cached)
    f10 = _pb_varint(4, ctx_cap)
    f9 = _pb_bytes(10, f10)
    f1 = (
        _pb_bytes(4, f4)
        + _pb_bytes(9, f9)
        + _pb_bytes(21, model_name.encode("utf-8"))
    )
    return _pb_bytes(1, f1)


def create_mock_env(
    tmpdir: Path,
    cid: str,
    uncached: int,
    cached: int,
    compactions: int = 0,
    ctx_cap: int = 512_000,
    nesting_depth: int = 0,
    model_name: str = "Gemini Neon (High)",
    prev_usage: Optional[tuple[int, int]] = None,
) -> tuple[Path, Path]:
    app_dir = tmpdir / "antigravity"
    conv_dir = app_dir / "conversations"
    art_dir = app_dir / "brain" / cid
    conv_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)

    sdb = app_dir / "conversation_summaries.db"
    scon = sqlite3.connect(sdb)
    scon.execute(
        "CREATE TABLE IF NOT EXISTS conversation_summaries "
        "(conversation_id TEXT PRIMARY KEY, nesting_depth INTEGER)"
    )
    scon.execute(
        "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?)",
        (cid, nesting_depth),
    )
    scon.commit()
    scon.close()

    cdb = conv_dir / f"{cid}.db"
    con = sqlite3.connect(cdb)
    con.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
    con.execute("DELETE FROM gen_metadata")
    con.execute("DELETE FROM steps")
    idx = 0
    if prev_usage is not None:
        prev_blob = build_fake_gen_metadata(
            prev_usage[0], prev_usage[1], ctx_cap=ctx_cap, model_name=model_name
        )
        con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (idx, prev_blob))
        idx += 1
    blob = build_fake_gen_metadata(uncached, cached, ctx_cap=ctx_cap, model_name=model_name)
    con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (idx, blob))
    for i in range(compactions):
        con.execute("INSERT INTO steps VALUES (?, ?)", (i, cg.COMPACTION_STEP_TYPE))
    con.commit()
    con.close()

    return app_dir, art_dir


def build_fake_timestamp(seconds: int, nanos: int = 0) -> bytes:
    out = _pb_varint(1, seconds)
    if nanos:
        out += _pb_varint(2, nanos)
    return out


def build_fake_step_metadata(
    ts_seconds: int,
    uncached: int = 1_000,
    cached: int = 2_000,
    ts_field: int = 7,
    nanos: int = 0,
    wrap_f1: bool = False,
) -> bytes:
    ts_msg = build_fake_timestamp(ts_seconds, nanos)
    usage = _pb_varint(2, uncached) + _pb_varint(5, cached)
    if wrap_f1:
        f1 = _pb_bytes(4, usage) + _pb_bytes(ts_field, ts_msg)
        return _pb_bytes(1, f1)
    return _pb_bytes(ts_field, ts_msg) + _pb_bytes(4, usage)


def build_real_step_metadata(
    ts_seconds: int,
    uncached: int = 1_000,
    cached: int = 2_000,
    ts_field: int = 7,
    nanos: int = 0,
) -> bytes:
    ts_msg = build_fake_timestamp(ts_seconds, nanos)
    usage = _pb_bytes(9, _pb_varint(2, uncached) + _pb_varint(5, cached))
    return _pb_bytes(ts_field, ts_msg) + usage


def insert_step_row(
    app_data_dir: Path,
    cid: str,
    idx: int,
    step_type: int,
    metadata: Optional[bytes],
) -> None:
    db = app_data_dir / "conversations" / f"{cid}.db"
    con = sqlite3.connect(db)
    cols = [row[1] for row in con.execute("PRAGMA table_info(steps)").fetchall()]
    if "metadata" not in cols:
        con.execute("ALTER TABLE steps ADD COLUMN metadata BLOB")
    con.execute(
        "INSERT OR REPLACE INTO steps (idx, step_type, metadata) VALUES (?, ?, ?)",
        (idx, step_type, metadata),
    )
    con.commit()
    con.close()


def format_glog_auth_line(ts: float, attempt: int = 1, frac: Optional[str] = None) -> str:
    dt = datetime.fromtimestamp(ts)
    frac_part = f".{frac}" if frac is not None else ""
    return (
        f"I{dt.month:02d}{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}{frac_part} "
        f"fake.go:42] [auth-login] attempt={attempt} done\n"
    )


class CompactGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        p1 = mock.patch.object(cg, "detect_antigravity_locale", return_value=None)
        p2 = mock.patch.object(cg, "_detect_os_locale", return_value=None)
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def test_flexible_threshold_parser(self) -> None:
        self.assertEqual(cg.parse_threshold("48%", 512_000), 245_760)
        self.assertEqual(cg.parse_threshold(50, 512_000), 256_000)
        self.assertEqual(cg.parse_threshold("280K", 512_000), 280_000)
        self.assertEqual(cg.parse_threshold("0.3M", 512_000), 300_000)
        self.assertEqual(cg.parse_threshold(260_000, 512_000), 260_000)
        self.assertIsNone(cg.parse_threshold(None, 512_000))
        self.assertIsNone(cg.parse_threshold("off", 512_000))
        self.assertIsNone(cg.parse_threshold(0, 512_000))
        self.assertIsNone(cg.parse_threshold(float("inf"), 512_000))
        self.assertIsNone(cg.parse_threshold(float("nan"), 512_000))
        self.assertIsNone(cg.parse_threshold(True, 512_000))
        self.assertIsNone(cg.parse_threshold(False, 512_000))

    def test_protobuf_decoder_extracts_usage_and_cap(self) -> None:
        blob = build_fake_gen_metadata(
            10_000, 240_000, ctx_cap=512_000, model_name="Gemini Neon (High)"
        )
        parsed = cg.parse_gen_metadata(blob)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["totalInput"], 250_000)
        self.assertEqual(parsed["ctxCap"], 512_000)
        self.assertEqual(parsed["modelName"], "Gemini Neon (High)")

    def test_zero_injection_sweet_spot_and_anti_nag_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "11111111-1111-1111-1111-111111111111"
            cfg = dict(cg.DEFAULT_CONFIG)
            # Below 48% (~245.8k) -> silent
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 210_000, compactions=0)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "帮我检查这个模块",
            }
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # Cross 48% (250k / 512k = 48.8%) -> emits Chinese zero-injection card once
            create_mock_env(tmp, cid, 10_000, 240_000, compactions=1)
            res = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertIn("甜品区", md)
            self.assertIn("250.0k / 512k", md)

            # Verify lastNotifiedAt and lastNotifiedTier are recorded in state
            state = json.loads((art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state[cid]["lastNotifiedTier"], "sweet_spot")
            self.assertIsInstance(state[cid]["lastNotifiedAt"], int)
            self.assertGreater(state[cid]["lastNotifiedAt"], 0)

            # Next turn in same bucket -> silent
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # Mid-turn tool call (invocationNum > 0) -> silent even past hardCeiling
            create_mock_env(tmp, cid, 10_000, 320_000, compactions=1)
            self.assertEqual(
                cg.evaluate_hook(dict(payload, invocationNum=2), cfg=cfg, app_data_dir=app_dir), {}
            )

            # New turn past 62% (330k / 512k = 64.5%) -> hard ceiling once
            res2 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("> [!WARNING]", md2)
            self.assertIn("硬上限", md2)
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # After /compact drops context to 45k -> resets
            create_mock_env(tmp, cid, 5_000, 40_000, compactions=2)
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # Growing back past 48% -> fires sweet spot once again
            create_mock_env(tmp, cid, 10_000, 240_000, compactions=2)
            res3 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertIn("甜品区", res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

    def test_custom_token_thresholds_and_disabled_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "55555555-5555-5555-5555-555555555555"
            cfg = dict(
                cg.DEFAULT_CONFIG,
                sweetSpot="350K",
                hardCeiling=None,
                maxCompactionsBeforeHandoff=0,
            )
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 290_000, compactions=6)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue coding",
            }
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            create_mock_env(tmp, cid, 10_000, 350_000, compactions=6)
            res = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Sweet Spot", md)
            self.assertIn("360.0k / 512k", md)

    def test_user_override_config_and_cli_set_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ufile = Path(td) / "compact-guard.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        "sweetSpot=270K",
                        "--set",
                        "hardCeiling=340K",
                        "--set",
                        'thresholdsByModel={"claude":{"sweetSpot":"42%"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=Path(td),
                )
            self.assertEqual(rc, 0)
            loaded = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
            self.assertEqual(loaded["sweetSpot"], "270K")
            self.assertEqual(loaded["hardCeiling"], "340K")
            self.assertEqual(loaded["thresholdsByModel"], {"claude": {"sweetSpot": "42%"}})

            # Legacy key compatibility
            ufile.write_text(json.dumps({"sweetSpotPct": 52}), encoding="utf-8")
            loaded_legacy = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
            self.assertEqual(loaded_legacy["sweetSpot"], 52)

            # Reset restores defaults
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    cg.run_cli_config(["--reset"], user_cfg_file=ufile, workspace_dir=Path(td)), 0
                )
            self.assertFalse(ufile.exists())

    def test_skips_subagents_and_compact_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "33333333-3333-3333-3333-333333333333"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 320_000, nesting_depth=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Analyze logs",
            }
            self.assertEqual(cg.evaluate_hook(payload, cfg=dict(cg.DEFAULT_CONFIG), app_data_dir=app_dir), {})

            create_mock_env(tmp, cid, 10_000, 320_000, nesting_depth=0)
            self.assertEqual(
                cg.evaluate_hook(
                    dict(payload, lastUserInput="  /compact keep findings"),
                    cfg=dict(cg.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    ls_log_path=tmp / "missing.log",
                ),
                {},
            )

    def test_optional_hard_brake_fires_once_then_allows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "44444444-4444-4444-4444-444444444444"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 360_000)
            cfg = dict(cg.DEFAULT_CONFIG, hardBrake=True, hardBrakeAt="70%")
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue",
            }
            res1 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertEqual(res1.get("terminationBehavior"), "terminate")
            res2 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertNotIn("terminationBehavior", res2)
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

    def test_cli_subprocess_fail_open_on_bad_stdin(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "compact_guard.py")],
            input=b"not valid json {{{",
            capture_output=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8").strip()), {})

    def test_windows_cp936_subprocess_utf8_ascii_safe_hook_output(self) -> None:
        """Regression test for Windows GBK/cp936 protojson UTF-8 crash."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "77777777-7777-7777-7777-777777777777"
            _app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000, compactions=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "帮我检查一下当前上下文是否该压缩，支持中文和 emoji 🚀",
            }
            raw_stdin = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "cp936"
            env.pop("PYTHONUTF8", None)
            # Isolate from any real user config, client storage, or locale env
            env["COMPACT_GUARD_CONFIG"] = str(tmp / "nonexistent-user-cfg.json")
            env["APPDATA"] = str(tmp / "no-appdata")
            env["XDG_CONFIG_HOME"] = str(tmp / "no-xdg")
            env["HOME"] = str(tmp / "no-home")
            env["USERPROFILE"] = str(tmp / "no-home")
            for loc_key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
                env.pop(loc_key, None)

            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "compact_guard.py")],
                input=raw_stdin,
                capture_output=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
            # Must be strictly valid ASCII (ensure_ascii=True) AND valid UTF-8
            ascii_text = proc.stdout.decode("ascii")
            utf8_text = proc.stdout.decode("utf-8")
            self.assertEqual(ascii_text, utf8_text)
            parsed = json.loads(utf8_text)
            sm = parsed["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertIn("> [!TIP]", md)
            self.assertIn("甜品区", md)
            self.assertIn("250.0k / 512k", md)
            self.assertIn("▰", md)
            self.assertIn("▱", md)

            # CLI --show under cp936 must also emit valid UTF-8 without crashing
            show_proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "compact_guard.py"), "--show", "--cwd", str(tmp)],
                capture_output=True,
                env=env,
                timeout=10,
                check=False,
            )
            self.assertEqual(show_proc.returncode, 0, msg=f"stderr={show_proc.stderr!r}")
            show_json = json.loads(show_proc.stdout.decode("utf-8"))
            self.assertEqual(show_json["version"], cg.VERSION)
            self.assertEqual(show_json["noticeStyle"], "card")
            self.assertFalse(show_json["desktopToast"])

    def test_dual_plugin_handoff_deduplication_with_auto_compact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "88888888-8888-8888-8888-888888888888"
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 115_000, compactions=4)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            # Sibling Auto Compact already emitted handoff at compactionCount == 4
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps({cid: {"handoffNotified": True, "compactionCount": 4}}),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue working",
            }
            cfg = dict(cg.DEFAULT_CONFIG, deduplicateWithAutoCompact=True)
            res = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertEqual(res, {})

            # State silently records "handoff" in notified without lastNotifiedTier
            state = json.loads((scratch / ".compact_guard_state.json").read_text(encoding="utf-8"))
            self.assertIn("handoff", state[cid]["notified"])
            self.assertNotIn("lastNotifiedTier", state[cid])

            # With deduplicateWithAutoCompact=False on a fresh conversation, handoff IS emitted
            cid2 = "88888888-8888-8888-8888-888888888889"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 5_000, 115_000, compactions=4)
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps({cid2: {"handoffNotified": True, "compactionCount": 4}}),
                encoding="utf-8",
            )
            payload2 = {
                "conversationId": cid2,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir2),
                "lastUserInput": "Continue working",
            }
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG, deduplicateWithAutoCompact=False),
                app_data_dir=app_dir2,
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("> [!IMPORTANT]", md2)
            self.assertIn("Handoff Recommended", md2)
            state2 = json.loads((scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state2[cid2]["lastNotifiedTier"], "handoff")

    def test_cold_cache_miss_diagnostic_and_post_compaction_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = dict(cg.DEFAULT_CONFIG)

            # Case 1: Post-compaction drop (320K -> 190K <= 320K * 0.65) with 5% hit -> MUST NOT fire
            cid_drop = "99999999-1111-1111-1111-111111111111"
            app_dir, art_dir_drop = create_mock_env(
                tmp,
                cid_drop,
                uncached=180_500,
                cached=9_500,  # 190k total, 5% hit
                compactions=1,
                prev_usage=(10_000, 310_000),  # 320k previous
            )
            payload_drop = {
                "conversationId": cid_drop,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir_drop),
                "lastUserInput": "Keep going",
            }
            self.assertEqual(cg.evaluate_hook(payload_drop, cfg=cfg, app_data_dir=app_dir), {})

            # Case 2: Genuine cold cache miss (>= 180K, < 20% hit, no drop) -> fires once
            cid = "99999999-2222-2222-2222-222222222222"
            app_dir, art_dir = create_mock_env(
                tmp,
                cid,
                uncached=190_000,
                cached=10_000,  # 200k total, 5% hit
                compactions=0,
                prev_usage=(10_000, 180_000),  # 190k previous (growing, not dropping)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续排查问题",
            }
            res1 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            md1 = res1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("> [!NOTE]", md1)
            self.assertIn("冷缓存提醒", md1)
            self.assertEqual(res1["injectSteps"][0]["systemMessage"]["systemMessage"], "")

            # Second turn -> anti-nag silent
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # Compaction increments (0 -> 1) even while context >= 180K -> excluded & resets cold_miss
            create_mock_env(
                tmp,
                cid,
                uncached=185_000,
                cached=5_000,  # 190k, 2.6% hit
                compactions=1,
                prev_usage=(10_000, 190_000),
            )
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

            # Next turn in new compaction cycle (compactions still 1, growing to 205k, 5% hit) -> fires again
            create_mock_env(
                tmp,
                cid,
                uncached=194_750,
                cached=10_250,  # 205k, 5% hit
                compactions=1,
                prev_usage=(185_000, 5_000),
            )
            res2 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertIn(
                "冷缓存提醒", res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            )

    def test_four_layer_config_precedence_bundled_workspace_user_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plugin_dir = tmp / "plugin"
            plugin_dir.mkdir()
            ws_dir = tmp / "workspace"
            (ws_dir / ".agents").mkdir(parents=True)
            ufile = tmp / "user-compact-guard.json"

            # Layer 1: bundled
            (plugin_dir / "config.json").write_text(
                json.dumps(
                    {
                        "sweetSpot": "48%",
                        "hardCeiling": "62%",
                        "resetBelow": "25%",
                        "coldMissMinTokens": "180K",
                        "coldMissMaxHitPct": 20,
                    }
                ),
                encoding="utf-8",
            )
            # Layer 2: workspace overrides sweetSpot & hardCeiling & coldMissMinTokens
            (ws_dir / ".agents" / "compact-guard.json").write_text(
                json.dumps(
                    {
                        "sweetSpot": "44%",
                        "hardCeiling": "58%",
                        "coldMissMinTokens": "160K",
                    }
                ),
                encoding="utf-8",
            )
            # Layer 3: user overrides sweetSpot & coldMissMaxHitPct
            ufile.write_text(
                json.dumps(
                    {
                        "sweetSpot": "40%",
                        "coldMissMaxHitPct": 15,
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_SWEET_SPOT": "210K",
                    "COMPACT_GUARD_COLD_MISS_ENABLED": "false",
                },
                clear=False,
            ):
                # Without env, check bundled < workspace < user first by removing env in nested check
                cfg_all = cg.load_config(
                    plugin_root=plugin_dir, workspace_dir=ws_dir, user_cfg_file=ufile
                )
                self.assertEqual(cfg_all["sweetSpot"], "210K")  # env wins over user
                self.assertEqual(cfg_all["coldMissEnabled"], False)  # env wins
                self.assertEqual(cfg_all["coldMissMaxHitPct"], 15)  # user wins over bundled
                self.assertEqual(cfg_all["hardCeiling"], "58%")  # workspace wins over bundled
                self.assertEqual(cfg_all["coldMissMinTokens"], "160K")  # workspace wins over bundled
                self.assertEqual(cfg_all["resetBelow"], "25%")  # bundled default

            # Without env vars: user overrides workspace
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("COMPACT_GUARD_SWEET_SPOT", None)
                os.environ.pop("COMPACT_GUARD_COLD_MISS_ENABLED", None)
                cfg_no_env = cg.load_config(
                    plugin_root=plugin_dir, workspace_dir=ws_dir, user_cfg_file=ufile
                )
                self.assertEqual(cfg_no_env["sweetSpot"], "40%")  # user wins over workspace
                self.assertEqual(cfg_no_env["hardCeiling"], "58%")  # workspace wins over bundled

            # End-to-end evaluate_hook discovers workspace via payload["workspacePaths"]
            cid = "aaaaaaaa-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 220_000)  # 230k = 44.9%
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "workspacePaths": [str(ws_dir)],
                "lastUserInput": "Check workspace config",
            }
            with mock.patch.dict(
                os.environ,
                {"COMPACT_GUARD_CONFIG": str(tmp / "missing-user.json")},
                clear=False,
            ):
                res = cg.evaluate_hook(payload, app_data_dir=app_dir)
                md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("Sweet Spot", md)
                self.assertIn("230.0k / 512k", md)

    def test_thresholds_by_model_longest_substring_and_payload_fallback(self) -> None:
        base_cfg = dict(
            cg.DEFAULT_CONFIG,
            thresholdsByModel={
                "claude": {"sweetSpot": "45%", "hardCeiling": "60%"},
                "claude-opus": {"sweetSpot": "35%", "hardCeiling": "50%", "coldMissMaxHitPct": 25},
                "gemini": {"sweetSpot": "52%", "hardCeiling": "68%"},
            },
        )
        # Longest match wins ("claude-opus" > "claude")
        opus_cfg = cg.resolve_effective_config_for_model(base_cfg, "Claude-Opus-4.6 (Thinking)")
        self.assertEqual(opus_cfg["sweetSpot"], "35%")
        self.assertEqual(opus_cfg["hardCeiling"], "50%")
        self.assertEqual(opus_cfg["coldMissMaxHitPct"], 25)

        sonnet_cfg = cg.resolve_effective_config_for_model(base_cfg, "Claude-Sonnet-4.6")
        self.assertEqual(sonnet_cfg["sweetSpot"], "45%")
        self.assertEqual(sonnet_cfg["hardCeiling"], "60%")

        gemini_cfg = cg.resolve_effective_config_for_model(base_cfg, "Gemini Neon (High)")
        self.assertEqual(gemini_cfg["sweetSpot"], "52%")

        # End-to-end: DB modelName is empty, falls back to payload["modelName"]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "bbbbbbbb-1111-1111-1111-111111111111"
            # 190k / 512k = 37.1%: above claude-opus 35% (~179k), below default 48%
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 185_000, model_name="")
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "modelName": "claude-opus-4",
                "lastUserInput": "Continue refactoring",
            }
            res = cg.evaluate_hook(payload, cfg=base_cfg, app_data_dir=app_dir)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Sweet Spot", md)
            self.assertIn("190.0k / 512k", md)

    def test_doctor_cli_report_structure_and_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws_dir = tmp / "ws"
            (ws_dir / ".agents").mkdir(parents=True)
            (ws_dir / ".agents" / "compact-guard.json").write_text(
                json.dumps({"sweetSpot": "45%"}), encoding="utf-8"
            )
            ufile = tmp / "user.json"

            # Create sibling auto-compact plugin.json beside fake plugin_root
            fake_plugins = tmp / "plugins"
            fake_cg_root = fake_plugins / "compact-guard"
            fake_ac_root = fake_plugins / "auto-compact"
            fake_cg_root.mkdir(parents=True)
            fake_ac_root.mkdir(parents=True)
            (fake_cg_root / "config.json").write_text(
                (ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (fake_ac_root / "plugin.json").write_text('{"name":"auto-compact"}', encoding="utf-8")

            # Seed a recent conversation state + live SQLite metrics
            cid = "cccccccc-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 10_000, 240_000, compactions=2, model_name="Gemini Neon (High)"
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".compact_guard_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "compactionCount": 2,
                            "notified": ["sweet_spot"],
                            "lastNotifiedTier": "sweet_spot",
                            "lastNotifiedAt": 1_700_000_000,
                            "updatedAt": 1_700_000_000,
                        }
                    }
                ),
                encoding="utf-8",
            )

            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc = cg.run_cli_config(
                    ["--doctor", "--cwd", str(ws_dir)],
                    user_cfg_file=ufile,
                    plugin_root=fake_cg_root,
                    app_data_dir=app_dir,
                )
            self.assertEqual(rc, 0)
            report = json.loads(out_buf.getvalue())
            self.assertEqual(report["version"], "1.8.0")
            self.assertEqual(report["noticeStyle"], "card")
            self.assertFalse(report["desktopToast"])
            self.assertIn("pythonVersion", report)
            self.assertIn("stdoutEncoding", report)
            self.assertIn("platform", report)
            self.assertTrue(report["configSources"]["bundled"]["loaded"])
            self.assertTrue(report["configSources"]["workspace"]["loaded"])
            self.assertEqual(report["effectiveConfig"]["sweetSpot"], "45%")
            self.assertIn("sweetSpot", report["resolvedOn512k"])
            self.assertIn("sweetSpot", report["resolvedOn200k"])
            self.assertTrue(report["siblingAutoCompactDetected"])
            self.assertEqual(len(report["recentConversations"]), 1)
            rec = report["recentConversations"][0]
            self.assertEqual(rec["conversationIdPrefix"], "cccccccc")
            self.assertEqual(rec["totalInput"], 250_000)
            self.assertEqual(rec["ctxCap"], 512_000)
            self.assertEqual(rec["compactionCount"], 2)
            self.assertEqual(rec["modelName"], "Gemini Neon (High)")
            # Legacy 2-column mock DB without title column fails open cleanly
            self.assertEqual(rec["title"], "")

            # Subprocess smoke test for --doctor
            doc_env = dict(os.environ)
            doc_env["COMPACT_GUARD_CONFIG"] = str(tmp / "nonexistent-user-cfg.json")
            doc_env["APPDATA"] = str(tmp / "no-appdata")
            doc_env["XDG_CONFIG_HOME"] = str(tmp / "no-xdg")
            doc_env["HOME"] = str(tmp / "no-home")
            doc_env["USERPROFILE"] = str(tmp / "no-home")
            for loc_key in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
                doc_env.pop(loc_key, None)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "compact_guard.py"), "--doctor", "--cwd", str(ws_dir)],
                capture_output=True,
                env=doc_env,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
            sub_report = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(sub_report["version"], "1.8.0")

    def test_collect_recent_conversations_resolves_titles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid_en = "11112222-3333-4444-5555-666666666666"
            cid_zh = "aaaa2222-3333-4444-5555-666666666666"
            app_dir, art_en = create_mock_env(tmp, cid_en, 10_000, 190_000, compactions=1)
            _, art_zh = create_mock_env(tmp, cid_zh, 20_000, 230_000, compactions=3)

            # Upgrade summary table to match live Antigravity schema (includes title column)
            sdb = app_dir / "conversation_summaries.db"
            scon = sqlite3.connect(sdb)
            scon.execute("DROP TABLE conversation_summaries")
            scon.execute(
                "CREATE TABLE conversation_summaries "
                "(conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER)"
            )
            scon.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, 0)",
                (cid_en, "Antigravity MCP Settings UI Handoff"),
            )
            scon.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, 0)",
                (cid_zh, "GridJev 交接文档处理与归档"),
            )
            scon.commit()
            scon.close()

            for cid, art, ts in ((cid_en, art_en, 1_700_000_200), (cid_zh, art_zh, 1_700_000_100)):
                scratch = art / "scratch"
                scratch.mkdir(parents=True, exist_ok=True)
                (scratch / ".compact_guard_state.json").write_text(
                    json.dumps({cid: {"compactionCount": 1, "notified": [], "updatedAt": ts}}),
                    encoding="utf-8",
                )

            recent = cg.collect_recent_conversations(app_dir, limit=8)
            self.assertEqual(len(recent), 2)
            self.assertEqual(recent[0]["conversationIdPrefix"], cid_en[:8])
            self.assertEqual(recent[0]["title"], "Antigravity MCP Settings UI Handoff")
            self.assertEqual(recent[1]["conversationIdPrefix"], cid_zh[:8])
            self.assertEqual(recent[1]["title"], "GridJev 交接文档处理与归档")

    def test_render_progress_bar_edge_cases(self) -> None:
        self.assertEqual(cg.render_progress_bar(0), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(cg.render_progress_bar(-15), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(cg.render_progress_bar(48), "▰▰▰▰▰▱▱▱▱▱")
        self.assertEqual(cg.render_progress_bar(62), "▰▰▰▰▰▰▱▱▱▱")
        self.assertEqual(cg.render_progress_bar(100), "▰▰▰▰▰▰▰▰▰▰")
        self.assertEqual(cg.render_progress_bar(145), "▰▰▰▰▰▰▰▰▰▰")
        self.assertEqual(cg.render_progress_bar(float("nan")), "▱▱▱▱▱▱▱▱▱▱")
        self.assertEqual(cg.render_progress_bar(50, width=0), "")

    def test_all_four_notice_styles_zh_and_en(self) -> None:
        metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 88.5,
            "compactionCount": 2,
        }
        resolved = {
            "sweetSpot": 245_760,
            "hardCeiling": 317_440,
            "resetBelow": 128_000,
            "hardBrakeAt": 358_400,
            "coldMissMinTokens": 180_000,
        }
        expected_alert_tags = {
            "sweet_spot": "> [!TIP]\n",
            "hard_ceiling": "> [!WARNING]\n",
            "handoff": "> [!IMPORTANT]\n",
            "cold_miss": "> [!NOTE]\n",
        }
        expected_compact_badges = {
            "sweet_spot": "> 🟢 ",
            "hard_ceiling": "> 🟠 ",
            "handoff": "> 🟣 ",
            "cold_miss": "> 🔵 ",
        }

        for lang in ("zh", "en"):
            for tier, alert_tag in expected_alert_tags.items():
                # 1. card style (default): GFM alert callout + hard line break + progress bar
                card_cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="card")
                card_md = cg.build_notice_markdown(tier, metrics, 48.8, lang, card_cfg, resolved)
                self.assertTrue(card_md.startswith(alert_tag), msg=f"card {lang}/{tier}: {card_md!r}")
                self.assertIn("  \n> ", card_md)
                self.assertIn("▰▰▰▰▰▱▱▱▱▱", card_md)
                self.assertIn("250.0k / 512k", card_md)

                # 2. compact style: strictly 1-line blockquote pill with badge + progress bar
                compact_cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="compact")
                compact_md = cg.build_notice_markdown(tier, metrics, 48.8, lang, compact_cfg, resolved)
                self.assertNotIn("\n", compact_md)
                self.assertTrue(
                    compact_md.startswith(expected_compact_badges[tier]),
                    msg=f"compact {lang}/{tier}: {compact_md!r}",
                )
                self.assertNotIn("[!", compact_md)
                self.assertIn("▰▰▰▰▰▱▱▱▱▱", compact_md)
                self.assertIn("250.0k/512k", compact_md)

                # 3. detailed style: classic multi-line explanatory format
                detailed_cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="detailed")
                detailed_md = cg.build_notice_markdown(tier, metrics, 48.8, lang, detailed_cfg, resolved)
                self.assertIn("**[Compact Guard]", detailed_md)
                self.assertGreaterEqual(len(detailed_md.splitlines()), 3)

                # 4. off style: empty string
                off_cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="off")
                off_md = cg.build_notice_markdown(tier, metrics, 48.8, lang, off_cfg, resolved)
                self.assertEqual(off_md, "")

        # Invalid noticeStyle in direct dict safely coerces to "card"
        bad_cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="neon-rainbow")
        fallback_md = cg.build_notice_markdown("sweet_spot", metrics, 48.8, "en", bad_cfg, resolved)
        self.assertTrue(fallback_md.startswith("> [!TIP]\n"))

    def _isolate_auto_compact_layers(self, tmp: Path) -> None:
        fake_home = tmp / "isolated-auto-compact-home"
        fake_home.mkdir(parents=True, exist_ok=True)
        home_patcher = mock.patch.object(Path, "home", return_value=fake_home)
        home_patcher.start()
        self.addCleanup(home_patcher.stop)
        env_patcher = mock.patch.dict(
            os.environ,
            {
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_AUTO_HANDOFF_MODE": "",
                "AUTO_COMPACT_MAX_COMPACTIONS": "",
                "AUTO_COMPACT_TRIGGER": "",
                "AUTO_COMPACT_PLUGIN_DATA": "",
            },
            clear=False,
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_notice_style_off_with_desktop_toast_suppresses_noncritical_toast_and_updates_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "dddddddd-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000, compactions=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "检查一下上下文",
            }
            sent: list[tuple[str, str]] = []

            def fake_toast(title: str, body: str) -> bool:
                sent.append((title, body))
                return True

            cfg = dict(cg.DEFAULT_CONFIG, noticeStyle="off", desktopToast=True)
            res = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir, toast_sender=fake_toast)
            # Zero injected steps when noticeStyle == "off"
            self.assertEqual(res, {})
            # sweet_spot is non-critical: desktopToast must not fire for it
            self.assertEqual(sent, [])

            # State was still persisted to keep anti-nag semantics on next turn
            state = json.loads((art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state[cid]["lastNotifiedTier"], "sweet_spot")
            self.assertIn("sweet_spot", state[cid]["notified"])

            res_again = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir, toast_sender=fake_toast)
            self.assertEqual(res_again, {})
            self.assertEqual(sent, [])

            # With desktopToast=False (default), toast_sender is never called
            cid2 = "dddddddd-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000, compactions=1)
            payload2 = {
                "conversationId": cid2,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir2),
                "lastUserInput": "Check context",
            }
            sent2: list[tuple[str, str]] = []
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG, noticeStyle="card", desktopToast=False),
                app_data_dir=app_dir2,
                toast_sender=lambda t, b: sent2.append((t, b)),
            )
            self.assertIn("injectSteps", res2)
            self.assertEqual(sent2, [])

    def test_notice_style_and_desktop_toast_cli_env_and_coercion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ufile = Path(td) / "compact-guard.json"

            # Valid CLI --set noticeStyle=off and desktopToast=true
            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    ["--set", "noticeStyle=off", "--set", "desktopToast=true"],
                    user_cfg_file=ufile,
                    workspace_dir=Path(td),
                )
            self.assertEqual(rc, 0)
            loaded = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
            self.assertEqual(loaded["noticeStyle"], "off")
            self.assertTrue(loaded["desktopToast"])

            # Invalid noticeStyle rejected cleanly by CLI --set
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_bad_style = cg.run_cli_config(
                    ["--set", "noticeStyle=invalid_style"],
                    user_cfg_file=ufile,
                    workspace_dir=Path(td),
                )
            self.assertEqual(rc_bad_style, 2)
            self.assertIn("noticeStyle", err_buf.getvalue())

            # Invalid desktopToast rejected cleanly by CLI --set
            err_buf2 = io.StringIO()
            with redirect_stderr(err_buf2):
                rc_bad_toast = cg.run_cli_config(
                    ["--set", "desktopToast=maybe"],
                    user_cfg_file=ufile,
                    workspace_dir=Path(td),
                )
            self.assertEqual(rc_bad_toast, 2)
            self.assertIn("desktopToast", err_buf2.getvalue())

            # Invalid noticeStyle inside config file coerces safely to "card"
            ufile.write_text(json.dumps({"noticeStyle": "bogus"}), encoding="utf-8")
            coerced = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
            self.assertEqual(coerced["noticeStyle"], "card")

            # Env var overrides for COMPACT_GUARD_NOTICE_STYLE and COMPACT_GUARD_DESKTOP_TOAST
            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_NOTICE_STYLE": "COMPACT",
                    "COMPACT_GUARD_DESKTOP_TOAST": "true",
                },
                clear=False,
            ):
                env_cfg = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
                self.assertEqual(env_cfg["noticeStyle"], "compact")
                self.assertTrue(env_cfg["desktopToast"])

            with mock.patch.dict(
                os.environ,
                {"COMPACT_GUARD_NOTICE_STYLE": "not-a-style"},
                clear=False,
            ):
                env_bad = cg.load_config(plugin_root=ROOT, workspace_dir=Path(td), user_cfg_file=ufile)
                self.assertEqual(env_bad["noticeStyle"], "card")

    def test_toast_escaping_and_mocked_cross_platform_dispatch(self) -> None:
        # Windows command builder passes title/body via env vars, never interpolated
        win_cmd = cg._build_windows_toast_command("Secret <50%>", "Hit '10%' & \"ok\"")
        self.assertEqual(
            win_cmd[:5],
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden"],
        )
        self.assertEqual(win_cmd[5], "-Command")
        self.assertIn("Windows.UI.Notifications.ToastNotificationManager", win_cmd[6])
        self.assertIn("$env:CG_TOAST_TITLE", win_cmd[6])
        self.assertIn("$env:CG_TOAST_BODY", win_cmd[6])
        self.assertNotIn("Secret <50%>", win_cmd[6])
        self.assertNotIn("Hit '10%'", win_cmd[6])

        # macOS command builder uses argv (no AppleScript string interpolation)
        mac_cmd = cg._build_macos_toast_command('Title "A"', 'Body \\ "B"')
        self.assertEqual(
            mac_cmd,
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e",
                "end run",
                "--",
                'Title "A"',
                'Body \\ "B"',
            ],
        )

        # Mocked dispatch never spawns real processes
        with mock.patch.object(cg.sys, "platform", "win32"), mock.patch.object(
            cg.shutil, "which", return_value="powershell.exe"
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            self.assertTrue(cg.send_desktop_toast("T & <1>", "B '2'"))
            mock_popen.assert_called_once()
            args, kwargs = mock_popen.call_args
            self.assertEqual(args[0][0], "powershell.exe")
            self.assertEqual(kwargs["env"]["CG_TOAST_TITLE"], "T & <1>")
            self.assertEqual(kwargs["env"]["CG_TOAST_BODY"], "B '2'")
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertTrue(kwargs["close_fds"])
            flags = kwargs["creationflags"]
            self.assertTrue(flags & getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            self.assertTrue(flags & getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
            self.assertTrue(flags & getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))

        with mock.patch.object(cg.sys, "platform", "darwin"), mock.patch.object(
            cg.shutil, "which", return_value="/usr/bin/osascript"
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            self.assertTrue(cg.send_desktop_toast("T", "B"))
            mock_popen.assert_called_once()
            argv = mock_popen.call_args[0][0]
            self.assertEqual(argv[0], "osascript")
            self.assertEqual(argv[-2:], ["T", "B"])
            self.assertIn("on run argv", argv)

        with mock.patch.object(cg.sys, "platform", "linux"), mock.patch.object(
            cg.shutil, "which", return_value="/usr/bin/notify-send"
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            self.assertTrue(cg.send_desktop_toast("T", "B"))
            mock_popen.assert_called_once()
            self.assertEqual(mock_popen.call_args[0][0], ["/usr/bin/notify-send", "--", "T", "B"])

        with mock.patch.object(cg.sys, "platform", "linux"), mock.patch.object(
            cg.shutil, "which", return_value=None
        ):
            self.assertFalse(cg.send_desktop_toast("T", "B"))


    def test_version_and_account_switch_config_defaults(self) -> None:
        self.assertEqual(cg.VERSION, "1.8.0")
        self.assertEqual(cg.VALID_ACCOUNT_SWITCH_MODES, ("guard", "advise", "off"))
        self.assertEqual(cg.DEFAULT_CONFIG["accountSwitchGuard"], "guard")
        self.assertEqual(cg.DEFAULT_CONFIG["accountSwitchThreshold"], "40%")
        self.assertIn("accountSwitchThreshold", cg._MODEL_OVERRIDE_KEYS)
        self.assertIn("accountSwitchThreshold", cg._PREVIEW_THRESHOLD_KEYS)
        self.assertIn("accountSwitchThreshold", cg._THRESHOLD_KEYS)

        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["version"], "1.8.0")
        self.assertIn("account-switch", plugin["description"].lower())
        bundled = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(bundled["accountSwitchGuard"], "guard")
        self.assertEqual(bundled["accountSwitchThreshold"], "40%")

    def test_account_switch_config_env_and_per_model_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ufile = tmp / "user.json"
            cfg = cg.load_config(plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile)
            self.assertEqual(cfg["accountSwitchGuard"], "guard")
            self.assertEqual(cfg["accountSwitchThreshold"], "40%")

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_ACCOUNT_SWITCH_GUARD": "ADVISE",
                    "COMPACT_GUARD_ACCOUNT_SWITCH_THRESHOLD": "55%",
                },
                clear=False,
            ):
                env_cfg, sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
                self.assertEqual(env_cfg["accountSwitchGuard"], "advise")
                self.assertEqual(env_cfg["accountSwitchThreshold"], "55%")
                self.assertIn("COMPACT_GUARD_ACCOUNT_SWITCH_GUARD", sources["env"])
                self.assertIn("COMPACT_GUARD_ACCOUNT_SWITCH_THRESHOLD", sources["env"])

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_ACCOUNT_SWITCH_GUARD": "   ",
                    "COMPACT_GUARD_HARD_BRAKE": "",
                },
                clear=False,
            ):
                blank_cfg, blank_sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
                self.assertEqual(blank_cfg["accountSwitchGuard"], "guard")
                self.assertNotIn("COMPACT_GUARD_ACCOUNT_SWITCH_GUARD", blank_sources["env"])
                self.assertNotIn("COMPACT_GUARD_HARD_BRAKE", blank_sources["env"])

            ufile.write_text(json.dumps({"accountSwitchGuard": "bogus"}), encoding="utf-8")
            coerced = cg.load_config(plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile)
            self.assertEqual(coerced["accountSwitchGuard"], "guard")

            base = dict(
                cg.DEFAULT_CONFIG,
                thresholdsByModel={"claude": {"accountSwitchThreshold": "30%"}},
            )
            eff = cg.resolve_effective_config_for_model(base, "Claude-Opus-4.6")
            self.assertEqual(eff["accountSwitchThreshold"], "30%")

            # Per-model accountSwitchThreshold drives the guard tier in evaluate_hook
            cid = "efefefef-1111-1111-1111-111111111111"
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "per-model-ls.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 1), encoding="utf-8")
            app_dir, art_dir = create_mock_env(tmp, cid, 6_000, 154_000, model_name="")
            # 160k / 512k = 31.25%: above 30% override, below default 40%
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 6_000, 154_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "modelName": "claude-opus-4",
                "lastUserInput": "继续执行",
            }
            blocked = cg.evaluate_hook(
                payload, cfg=base, app_data_dir=app_dir, ls_log_path=log_path, now=now
            )
            self.assertEqual(blocked.get("terminationBehavior"), "terminate")
            self.assertIn(
                "换号冷读保护",
                blocked["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

    def test_proto_timestamp_and_usage_helpers(self) -> None:
        sec = 1_700_000_123
        direct = build_fake_timestamp(sec, 250_000_000)
        self.assertAlmostEqual(cg._parse_proto_timestamp(direct), sec + 0.25, places=6)
        for field in (7, 8, 6, 32, 1):
            blob = _pb_bytes(field, direct)
            self.assertAlmostEqual(
                cg._parse_proto_timestamp(blob), sec + 0.25, places=6, msg=f"field {field}"
            )
        self.assertAlmostEqual(cg._parse_proto_timestamp(_pb_varint(7, sec)), float(sec), places=6)
        self.assertAlmostEqual(
            cg._parse_proto_timestamp(_pb_varint(8, sec * 1000)), float(sec), places=6
        )
        nested_blob = build_fake_step_metadata(sec, 10_000, 240_000, ts_field=7, wrap_f1=True)
        self.assertEqual(cg._parse_proto_timestamp(nested_blob), float(sec))
        top_blob = build_fake_step_metadata(sec, 10_000, 240_000, ts_field=7, wrap_f1=False)
        self.assertEqual(cg._parse_proto_timestamp(top_blob), float(sec))
        self.assertIsNone(cg._parse_proto_timestamp(b""))
        self.assertIsNone(cg._parse_proto_timestamp(b"\x00\x01"))
        self.assertIsNone(cg._parse_proto_timestamp(_pb_bytes(21, b"model-only")))
        self.assertTrue(cg._step_blob_has_positive_usage(nested_blob))
        self.assertTrue(cg._step_blob_has_positive_usage(top_blob))
        zero_usage = build_fake_step_metadata(sec, 0, 0, ts_field=7, wrap_f1=False)
        self.assertFalse(cg._step_blob_has_positive_usage(zero_usage))

    def test_parse_gen_metadata_top_level_21_fallback(self) -> None:
        blob = build_fake_gen_metadata(10_000, 240_000, model_name="")
        top_blob = blob + _pb_bytes(21, b"Claude-Opus-4.6")
        parsed = cg.parse_gen_metadata(top_blob)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["modelName"], "Claude-Opus-4.6")
        blob2 = build_fake_gen_metadata(
            10_000, 240_000, model_name="Gemini Neon"
        ) + _pb_bytes(21, b"Other")
        parsed2 = cg.parse_gen_metadata(blob2)
        self.assertIsNotNone(parsed2)
        assert parsed2 is not None
        self.assertEqual(parsed2["modelName"], "Gemini Neon")

    def test_read_conversation_metrics_last_llm_call_ts_skips_non_llm_steps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "12121212-1111-1111-1111-111111111111"
            app_dir, _art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            # Newer step has a timestamp but zero usage -> must be skipped.
            insert_step_row(
                app_dir, cid, 12, 1, build_fake_step_metadata(1_700_000_500, 0, 0, ts_field=7)
            )
            # Older real LLM step (wrapped f1 layout, field 8 timestamp).
            insert_step_row(
                app_dir,
                cid,
                11,
                1,
                build_fake_step_metadata(1_700_000_100, 10_000, 240_000, ts_field=8, wrap_f1=True),
            )
            metrics = cg.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics["lastLlmCallTs"], float(1_700_000_100))

    def test_language_server_log_path_platforms_and_env_override(self) -> None:
        with mock.patch.dict(
            os.environ, {"COMPACT_GUARD_LS_LOG_PATH": "/custom/ls.log"}, clear=False
        ):
            self.assertEqual(cg.language_server_log_path(), Path("/custom/ls.log"))
        original = os.environ.pop("COMPACT_GUARD_LS_LOG_PATH", None)
        try:
            with mock.patch.object(cg.sys, "platform", "win32"), mock.patch.dict(
                os.environ, {"APPDATA": r"C:\Users\Test\AppData\Roaming"}, clear=False
            ):
                self.assertEqual(
                    cg.language_server_log_path(),
                    Path(r"C:\Users\Test\AppData\Roaming")
                    / "Antigravity"
                    / "logs"
                    / "language_server.log",
                )
            with mock.patch.object(cg.sys, "platform", "darwin"), mock.patch.object(
                Path, "home", return_value=Path("/Users/test")
            ):
                self.assertEqual(
                    cg.language_server_log_path(),
                    Path("/Users/test/Library/Application Support/Antigravity/logs/language_server.log"),
                )
            with mock.patch.object(cg.sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"XDG_CONFIG_HOME": "/xdg"}, clear=False
            ):
                self.assertEqual(
                    cg.language_server_log_path(),
                    Path("/xdg/Antigravity/logs/language_server.log"),
                )
        finally:
            if original is not None:
                os.environ["COMPACT_GUARD_LS_LOG_PATH"] = original

    def test_detect_latest_account_switch_tail_rollover_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            dt_now = datetime(2026, 1, 2, 12, 0, 0)
            now = dt_now.timestamp()
            sw_ts = datetime(2026, 1, 2, 11, 55, 0).timestamp()
            log_path = tmp / "language_server.log"
            log_path.write_text(
                format_glog_auth_line(sw_ts - 120, 1)
                + format_glog_auth_line(sw_ts, 2)
                + "ordinary log line\n",
                encoding="utf-8",
            )
            res = cg.detect_latest_account_switch(log_path, now=now)
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["attempt"], 2)
            self.assertAlmostEqual(res["timestamp"], sw_ts, places=3)
            self.assertNotIn("fromCache", res)

            # Fractional seconds parsing
            log_frac = tmp / "frac.log"
            log_frac.write_text(format_glog_auth_line(sw_ts, 4, frac="250"), encoding="utf-8")
            res_frac = cg.detect_latest_account_switch(log_frac, now=now)
            self.assertIsNotNone(res_frac)
            assert res_frac is not None
            self.assertAlmostEqual(res_frac["timestamp"], sw_ts + 0.25, places=3)

            # Year rollover: Jan 1 log line from Dec 31 of the previous year
            dt_new_year = datetime(2026, 1, 1, 0, 10, 0)
            now_new_year = dt_new_year.timestamp()
            sw_prev_year = datetime(2025, 12, 31, 23, 58, 0)
            log_roll = tmp / "rollover.log"
            log_roll.write_text(format_glog_auth_line(sw_prev_year.timestamp(), 9), encoding="utf-8")
            res_roll = cg.detect_latest_account_switch(log_roll, now=now_new_year)
            self.assertIsNotNone(res_roll)
            assert res_roll is not None
            self.assertAlmostEqual(res_roll["timestamp"], sw_prev_year.timestamp(), places=3)

            # Tail window escalation: auth line outside last 64KB but within 256KB
            log_big = tmp / "big.log"
            log_big.write_text(
                format_glog_auth_line(sw_ts, 5) + ("noise line\n" * 9000), encoding="utf-8"
            )
            self.assertGreater(log_big.stat().st_size, 65_536)
            res_big = cg.detect_latest_account_switch(log_big, now=now)
            self.assertIsNotNone(res_big)
            assert res_big is not None
            self.assertEqual(res_big["attempt"], 5)

            # Explicit cache write + fallback on missing/truncated log
            cache_file = tmp / "cache.json"
            res_cached = cg.detect_latest_account_switch(log_path, now=now, cache_path=cache_file)
            self.assertIsNotNone(res_cached)
            self.assertTrue(cache_file.is_file())
            cache_data = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(cache_data["attempt"], 2)
            self.assertAlmostEqual(cache_data["timestamp"], sw_ts, places=3)
            self.assertEqual(cache_data["logPath"], str(log_path))
            self.assertEqual(cache_data["recordedAt"], int(now))

            # Matching (timestamp, attempt) must skip rewriting the cache file
            with mock.patch.object(cg, "_atomic_write_json_file") as mock_write:
                res_same = cg.detect_latest_account_switch(
                    log_path, now=now, cache_path=cache_file
                )
            self.assertIsNotNone(res_same)
            self.assertFalse(mock_write.called)

            log_path.write_text("rotated noise only\n", encoding="utf-8")
            res_fb = cg.detect_latest_account_switch(log_path, now=now, cache_path=cache_file)
            self.assertIsNotNone(res_fb)
            assert res_fb is not None
            self.assertTrue(res_fb.get("fromCache"))
            self.assertEqual(res_fb["attempt"], 2)
            log_path.unlink()
            res_missing = cg.detect_latest_account_switch(log_path, now=now, cache_path=cache_file)
            self.assertIsNotNone(res_missing)
            assert res_missing is not None
            self.assertTrue(res_missing.get("fromCache"))

            # Expired cache (>72h) ignored
            cache_file.write_text(
                json.dumps(
                    {
                        "timestamp": now - 259_201,
                        "attempt": 2,
                        "logPath": str(log_path),
                        "recordedAt": int(now - 259_201),
                    }
                ),
                encoding="utf-8",
            )
            self.assertIsNone(
                cg.detect_latest_account_switch(log_path, now=now, cache_path=cache_file)
            )

            # Custom log_path without cache_path must not touch default cache
            fake_home = tmp / "home_isolation"
            fake_home.mkdir()
            match_log = tmp / "isolated.log"
            match_log.write_text(format_glog_auth_line(sw_ts, 11), encoding="utf-8")
            default_cache = fake_home / ".gemini" / "antigravity" / ".agy_last_account_switch.json"
            with mock.patch.object(Path, "home", return_value=fake_home):
                res_iso = cg.detect_latest_account_switch(match_log, now=now)
                self.assertIsNotNone(res_iso)
                self.assertFalse(default_cache.exists())

            # Default cache used only when both log_path and cache_path are None
            fake_home2 = tmp / "home_default_cache"
            fake_home2.mkdir()
            with mock.patch.object(Path, "home", return_value=fake_home2), mock.patch.dict(
                os.environ, {"COMPACT_GUARD_LS_LOG_PATH": str(match_log)}, clear=False
            ):
                res_default = cg.detect_latest_account_switch(now=now)
                self.assertIsNotNone(res_default)
                default_cache2 = (
                    fake_home2 / ".gemini" / "antigravity" / ".agy_last_account_switch.json"
                )
                self.assertTrue(default_cache2.is_file())
                match_log.unlink()
                res_default_fb = cg.detect_latest_account_switch(now=now)
                self.assertIsNotNone(res_default_fb)
                assert res_default_fb is not None
                self.assertTrue(res_default_fb.get("fromCache"))


    def test_account_switch_guard_tiers_state_and_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 7), encoding="utf-8")

            cid = "abababab-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 100, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续排查问题",
            }
            cfg = dict(cg.DEFAULT_CONFIG)
            res = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=log_path, now=now
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!WARNING]"))
            self.assertIn("换号冷读保护", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            self.assertEqual(conv["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(conv["accountSwitchLastTier"], "high")
            self.assertEqual(conv["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(conv["lastNotifiedTier"], "account_switch_high")
            self.assertEqual(conv["lastNotifiedAt"], int(now))
            self.assertEqual(conv["updatedAt"], int(now))
            self.assertEqual(conv["compactionCount"], 0)
            self.assertEqual(conv["lastPct"], 48.8)
            self.assertFalse(conv["hardBrakeUsed"])
            self.assertEqual(conv["notified"], [])
            claim = (
                art_dir
                / "scratch"
                / f".agy_account_switch_{cg._safe_conversation_id(cid)}_{int(switch_ts)}.claim"
            )
            self.assertTrue(claim.is_file())

            # Next turn: handled switch never fires again; normal sweet_spot applies
            res2 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=log_path, now=now + 60
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)
            state2 = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid]["accountSwitchHandledTs"], switch_ts)

            # Advise mode high tier: notice emitted without termination
            cid2 = "abababab-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 100, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res_adv = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchGuard="advise"),
                app_data_dir=app_dir2,
                ls_log_path=log_path,
                now=now,
            )
            self.assertNotIn("terminationBehavior", res_adv)
            md_adv = res_adv["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("换号冷读提醒", md_adv)
            state_adv = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_adv[cid2]["accountSwitchLastTier"], "high")
            self.assertEqual(state_adv[cid2]["accountSwitchLastAction"], "advised")
            self.assertEqual(state_adv[cid2]["lastNotifiedTier"], "account_switch_high")

            # Low tier: advisory only
            cid3 = "abababab-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 5_000, 145_000)
            insert_step_row(
                app_dir3, cid3, 100, 1, build_fake_step_metadata(last_llm, 5_000, 145_000)
            )
            payload3 = dict(payload, conversationId=cid3, artifactDirectoryPath=str(art_dir3))
            res_low = cg.evaluate_hook(
                payload3, cfg=dict(cg.DEFAULT_CONFIG), app_data_dir=app_dir3, ls_log_path=log_path, now=now
            )
            self.assertNotIn("terminationBehavior", res_low)
            md_low = res_low["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md_low.startswith("> [!NOTE]"))
            self.assertIn("换号冷读提醒", md_low)
            state_low = json.loads(
                (art_dir3 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_low[cid3]["accountSwitchLastTier"], "low")
            self.assertEqual(state_low[cid3]["accountSwitchLastAction"], "advised")
            self.assertEqual(state_low[cid3]["lastNotifiedTier"], "account_switch_low")

            # Handoff tier at compaction limit (above guard threshold) blocks in guard mode
            cid4 = "abababab-4444-4444-4444-444444444444"
            app_dir4, art_dir4 = create_mock_env(tmp, cid4, 10_000, 240_000, compactions=4)
            insert_step_row(
                app_dir4, cid4, 100, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload4 = dict(payload, conversationId=cid4, artifactDirectoryPath=str(art_dir4))
            res_handoff = cg.evaluate_hook(
                payload4, cfg=dict(cg.DEFAULT_CONFIG), app_data_dir=app_dir4, ls_log_path=log_path, now=now
            )
            self.assertEqual(res_handoff.get("terminationBehavior"), "terminate")
            md_handoff = res_handoff["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("建议交接", md_handoff)
            state_handoff = json.loads(
                (art_dir4 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_handoff[cid4]["accountSwitchLastTier"], "handoff")
            self.assertEqual(state_handoff[cid4]["lastNotifiedTier"], "account_switch_handoff")

    def test_account_switch_notice_off_block_and_silent_advise_no_toast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 2), encoding="utf-8")

            cid = "acacacac-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续排查问题",
            }
            sent: list[tuple[str, str]] = []
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, noticeStyle="off", desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            step = res["injectSteps"][0]
            self.assertIn("errorMessage", step)
            self.assertNotIn("systemMessage", step)
            self.assertIn("换号冷读保护", step["errorMessage"]["userMessage"])
            # Account-switch toasts are non-critical and must not fire, even when blocking
            self.assertEqual(sent, [])

            # advise + noticeStyle off + low tier: silent_skipped even with toast=on
            cid2 = "acacacac-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 5_000, 145_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_fake_step_metadata(last_llm, 5_000, 145_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            sent2: list[tuple[str, str]] = []
            history_before = cg.load_history(app_dir2)
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    accountSwitchGuard="advise",
                    noticeStyle="off",
                    desktopToast=True,
                    sweetSpot="20%",
                ),
                app_data_dir=app_dir2,
                toast_sender=lambda t, b: sent2.append((t, b)),
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res2, {})
            self.assertEqual(sent2, [])
            state2 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["accountSwitchLastTier"], "low")
            self.assertEqual(state2[cid2]["accountSwitchLastAction"], "silent_skipped")
            self.assertEqual(state2[cid2]["accountSwitchHandledTs"], switch_ts)
            self.assertNotIn("lastNotifiedTier", state2[cid2])
            self.assertNotIn("lastNotifiedAt", state2[cid2])
            self.assertNotIn("sweet_spot", state2[cid2]["notified"])
            self.assertEqual(cg.load_history(app_dir2), history_before)
            self.assertEqual(list((art_dir2 / "scratch").glob(".agy_*claim")), [])

    def test_account_switch_manual_compact_marks_handled_and_creates_claim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 6), encoding="utf-8")

            cid = "adadadad-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "  /compact keep notes",
            }
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".compact_guard_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "accountSwitchLastTier": "high",
                            "accountSwitchLastAction": "guard_blocked",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res, {})
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state[cid]["accountSwitchLastAction"], "manual_compact")
            self.assertNotIn("accountSwitchLastTier", state[cid])
            claim = (
                art_dir
                / "scratch"
                / f".agy_account_switch_{cg._safe_conversation_id(cid)}_{int(switch_ts)}.claim"
            )
            self.assertTrue(claim.is_file())

            res2 = cg.evaluate_hook(
                dict(payload, lastUserInput="继续执行"),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now + 10,
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)

            # accountSwitchGuard=off leaves manual compact untouched
            cid2 = "adadadad-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res_off = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchGuard="off"),
                app_data_dir=app_dir2,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res_off, {})
            self.assertFalse((art_dir2 / "scratch" / ".compact_guard_state.json").exists())

    def test_account_switch_dual_plugin_dedup_claim_and_cold_miss_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 3), encoding="utf-8")
            missing_log = tmp / "no-such.log"

            # Sibling state already handled this switch -> silent dedup, no hardBrake burn
            cid = "aeaeaeae-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps({cid: {"accountSwitchHandledTs": switch_ts, "handoffNotified": False}}),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            sent: list[tuple[str, str]] = []
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, hardBrake=True, hardBrakeAt="40%", desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res, {})
            self.assertEqual(sent, [])
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state[cid]["accountSwitchLastAction"], "deduped_by_sibling")
            self.assertFalse(state[cid].get("hardBrakeUsed"))

            # Existing claim file blocks the race -> dedup
            cid2 = "aeaeaeae-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            claim_conflict = (
                scratch2
                / f".agy_account_switch_{cg._safe_conversation_id(cid2)}_{int(switch_ts)}.claim"
            )
            claim_conflict.write_text("sibling-busy", encoding="utf-8")
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir2,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res2, {})
            state2 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state2[cid2]["accountSwitchLastAction"], "deduped_by_sibling")

            # Claim helper prunes claims older than 86400s and keeps fresh ones
            old_claim = scratch2 / ".agy_account_switch_old_101.claim"
            old_claim.write_text("old", encoding="utf-8")
            os.utime(old_claim, (time.time() - 90_000, time.time() - 90_000))
            fresh_claim = scratch2 / ".agy_account_switch_fresh_202.claim"
            fresh_claim.write_text("fresh", encoding="utf-8")
            self.assertTrue(
                cg._try_claim_account_switch(
                    scratch2 / ".compact_guard_state.json", "other-cid", switch_ts + 999
                )
            )
            self.assertFalse(old_claim.exists())
            self.assertTrue(fresh_claim.exists())

            # Cold-miss suppression: first cold_miss after handled switch is skipped once
            cid3 = "aeaeaeae-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(
                tmp, cid3, uncached=190_000, cached=10_000, compactions=0
            )
            insert_step_row(
                app_dir3,
                cid3,
                10,
                1,
                build_fake_step_metadata(switch_ts + 10, 190_000, 10_000),
            )
            scratch3 = art_dir3 / "scratch"
            scratch3.mkdir(parents=True, exist_ok=True)
            (scratch3 / ".compact_guard_state.json").write_text(
                json.dumps(
                    {
                        cid3: {
                            "accountSwitchHandledTs": switch_ts,
                            "compactionCount": 0,
                            "notified": [],
                            "hardBrakeUsed": False,
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload3 = dict(payload, conversationId=cid3, artifactDirectoryPath=str(art_dir3))
            res3 = cg.evaluate_hook(
                payload3,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res3, {})
            state3 = json.loads(
                (scratch3 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state3[cid3]["accountSwitchColdMissSuppressedTs"], switch_ts)
            self.assertNotIn("cold_miss", state3[cid3]["notified"])

            res3b = cg.evaluate_hook(
                payload3,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=now + 30,
            )
            md3b = res3b["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("冷缓存提醒", md3b)
            state3b = json.loads(
                (scratch3 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("cold_miss", state3b[cid3]["notified"])

            # Sibling accountSwitchHandledTs also suppresses first cold_miss
            cid4 = "aeaeaeae-4444-4444-4444-444444444444"
            app_dir4, art_dir4 = create_mock_env(
                tmp, cid4, uncached=190_000, cached=10_000, compactions=0
            )
            scratch4 = art_dir4 / "scratch"
            scratch4.mkdir(parents=True, exist_ok=True)
            (scratch4 / ".auto_compact_state.json").write_text(
                json.dumps({cid4: {"accountSwitchHandledTs": switch_ts}}), encoding="utf-8"
            )
            payload4 = dict(payload, conversationId=cid4, artifactDirectoryPath=str(art_dir4))
            res4 = cg.evaluate_hook(
                payload4,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir4,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res4, {})
            state4 = json.loads(
                (scratch4 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state4[cid4]["accountSwitchColdMissSuppressedTs"], switch_ts)

    def test_hard_brake_state_toast_and_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "afafafaf-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 360_000)  # 370k = 72.3%
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续执行",
            }
            sent: list[tuple[str, str]] = []
            now = 1_700_000_999.0
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, hardBrake=True, hardBrakeAt="70%", desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            self.assertEqual(conv["lastNotifiedTier"], "hard_brake")
            self.assertEqual(conv["lastNotifiedAt"], int(now))
            self.assertTrue(conv["hardBrakeUsed"])
            self.assertEqual(len(sent), 1)
            self.assertIn("硬刹车", sent[0][0])
            self.assertIn("370.0k", sent[0][1])


    def test_save_state_pid_temp_retry_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / ".compact_guard_state.json"
            real_replace = os.replace
            seen: list[str] = []

            def spy_replace(src, dst):
                seen.append(Path(src).name)
                return real_replace(src, dst)

            with mock.patch.object(cg.os, "replace", side_effect=spy_replace):
                cg._save_state(path, {"a": 1})
            self.assertEqual(len(seen), 1)
            self.assertRegex(
                seen[0], rf"^{re.escape(path.name)}\.{os.getpid()}\.\d+\.tmp$"
            )
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 1})
            self.assertEqual([p.name for p in Path(td).iterdir() if p.name.endswith(".tmp")], [])

            calls = {"n": 0}

            def flaky_replace(src, dst):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("locked")
                return real_replace(src, dst)

            with mock.patch.object(cg.os, "replace", side_effect=flaky_replace), mock.patch.object(
                cg.time, "sleep"
            ):
                cg._save_state(path, {"a": 2})
            self.assertEqual(calls["n"], 3)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 2})

            with mock.patch.object(
                cg.os, "replace", side_effect=PermissionError("locked")
            ), mock.patch.object(cg.time, "sleep"):
                cg._save_state(path, {"a": 3})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 2})
            self.assertEqual([p.name for p in Path(td).iterdir() if p.name.endswith(".tmp")], [])

    def test_prune_fallback_state_files_and_fallback_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            now = time.time()
            old_ts = now - 31 * 86_400
            for i in range(200):
                (directory / f".compact_guard_state_{i}.json").write_text("{}", encoding="utf-8")
            os.utime(directory / ".compact_guard_state_0.json", (old_ts, old_ts))
            self.assertEqual(cg._prune_fallback_state_files(directory, now=now), 0)
            self.assertTrue((directory / ".compact_guard_state_0.json").exists())

            extra = directory / ".compact_guard_state_extra.json"
            extra.write_text("{}", encoding="utf-8")
            os.utime(extra, (old_ts, old_ts))
            removed = cg._prune_fallback_state_files(directory, now=now)
            self.assertEqual(removed, 2)
            self.assertFalse((directory / ".compact_guard_state_0.json").exists())
            self.assertFalse(extra.exists())
            self.assertTrue((directory / ".compact_guard_state_1.json").exists())

            for p in directory.iterdir():
                p.unlink()
            for i in range(201):
                f = directory / f".compact_guard_state_{i}.json"
                f.write_text("{}", encoding="utf-8")
                if i < 3:
                    os.utime(f, (old_ts, old_ts))
            payload = {"conversationId": "12345678-aaaa-bbbb-cccc-dddddddddddd"}
            state_path = cg._state_file_path(payload, directory)
            self.assertEqual(state_path.parent, directory)
            self.assertTrue(state_path.name.startswith(".compact_guard_state_"))
            self.assertTrue(state_path.name.endswith(".json"))
            # Hot-path path resolution must not glob/prune 200+ fallback files.
            remaining = list(directory.glob(".compact_guard_state_*.json"))
            self.assertEqual(len(remaining), 201)
            self.assertTrue((directory / ".compact_guard_state_0.json").exists())
            # Pruning happens on save instead.
            self.assertTrue(
                cg._save_state(state_path, {payload["conversationId"]: {"updatedAt": 1}})
            )
            self.assertFalse((directory / ".compact_guard_state_0.json").exists())
            self.assertFalse((directory / ".compact_guard_state_1.json").exists())
            self.assertFalse((directory / ".compact_guard_state_2.json").exists())
            remaining_after = list(directory.glob(".compact_guard_state_*.json"))
            self.assertEqual(len(remaining_after), 199)

    def test_cli_set_threshold_off_validation_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ufile = td_path / "compact-guard.json"
            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        "hardCeiling=off",
                        "--set",
                        "sweetSpot=none",
                        "--set",
                        "resetBelow=null",
                        "--set",
                        "hardBrake=off",
                        "--set",
                        "accountSwitchGuard=advise",
                        "--set",
                        "accountSwitchThreshold=35%",
                        "--set",
                        "language=en",
                        "--set",
                        "sweetSpotPct=50",
                        "--set",
                        'thresholdsByModel={"claude":{"sweetSpotPct":"42%","accountSwitchThreshold":"30%"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["hardCeiling"], "off")
            self.assertEqual(persisted["sweetSpot"], 50)
            self.assertEqual(persisted["resetBelow"], "off")
            self.assertIs(persisted["hardBrake"], False)
            self.assertNotIn("sweetSpotPct", persisted)
            self.assertEqual(persisted["accountSwitchGuard"], "advise")
            self.assertEqual(persisted["accountSwitchThreshold"], "35%")
            self.assertEqual(persisted["language"], "en")
            self.assertEqual(
                persisted["thresholdsByModel"],
                {"claude": {"sweetSpot": "42%", "accountSwitchThreshold": "30%"}},
            )
            self.assertEqual([p.name for p in td_path.iterdir() if p.name.endswith(".tmp")], [])

            before = ufile.read_text(encoding="utf-8")
            invalid_pairs = [
                ("sweetSpot", "garbage"),
                ("sweetSpot", "250%"),
                ("sweetSpot", "0%"),
                ("accountSwitchThreshold", "101%"),
                ("language", "fr"),
                ("language", "off"),
                ("accountSwitchGuard", "on"),
                ("maxCompactionsBeforeHandoff", "inf"),
                ("maxCompactionsBeforeHandoff", "nan"),
                ("coldMissMaxHitPct", "nan"),
                ("coldMissMaxHitPct", "inf"),
                ("thresholdsByModel", '{"claude":{"sweetSpot":"garbage"}}'),
                ("thresholdsByModel", '{"claude":{"bogus":"1"}}'),
            ]
            for key, value in invalid_pairs:
                with self.subTest(key=key, value=value):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc_bad = cg.run_cli_config(
                            ["--set", f"{key}={value}"],
                            user_cfg_file=ufile,
                            workspace_dir=td_path,
                        )
                    self.assertEqual(rc_bad, 2)
                    self.assertIn(key, err.getvalue())
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            err = io.StringIO()
            with redirect_stderr(err):
                rc_trailing = cg.run_cli_config(
                    ["--set", "sweetSpot=45%", "--set"],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc_trailing, 2)
            self.assertTrue(err.getvalue())
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            seen: list[str] = []
            real_replace = os.replace

            def spy_replace(src, dst):
                seen.append(Path(src).name)
                return real_replace(src, dst)

            with mock.patch.object(cg.os, "replace", side_effect=spy_replace), redirect_stdout(
                io.StringIO()
            ):
                rc_spy = cg.run_cli_config(
                    ["--set", "desktopToast=true"],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc_spy, 0)
            self.assertTrue(any(
                re.match(
                    rf"^{re.escape(ufile.name)}\.{os.getpid()}\.\d+\.tmp$", name
                )
                for name in seen
            ))
            loaded = cg.load_config(plugin_root=ROOT, workspace_dir=td_path, user_cfg_file=ufile)
            self.assertEqual(loaded["hardCeiling"], "off")
            self.assertEqual(loaded["accountSwitchThreshold"], "35%")

    def test_doctor_account_switch_status_and_recent_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            ws.mkdir()
            ufile = tmp / "user.json"
            cid = "dededede-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".compact_guard_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "compactionCount": 1,
                            "notified": ["sweet_spot"],
                            "lastNotifiedTier": "account_switch_high",
                            "accountSwitchLastAction": "guard_blocked",
                            "accountSwitchLastTier": "high",
                            "updatedAt": 1_700_000_000,
                        }
                    }
                ),
                encoding="utf-8",
            )
            switch_ts = 1_700_000_300
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 5), encoding="utf-8")
            now = 1_700_000_400.0
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=ws,
                user_cfg_file=ufile,
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(report["version"], "1.8.0")
            self.assertEqual(report["accountSwitchGuard"], "guard")
            status = report["accountSwitchStatus"]
            self.assertEqual(status["guardMode"], "guard")
            self.assertEqual(status["threshold"], "40%")
            self.assertEqual(status["resolvedOn512k"], 204_800)
            self.assertEqual(status["resolvedOn200k"], 80_000)
            self.assertEqual(status["logPath"], str(log_path))
            self.assertTrue(status["logFound"])
            self.assertEqual(status["lastSwitchTimestamp"], switch_ts)
            self.assertEqual(status["lastSwitchAttempt"], 5)
            self.assertIn("accountSwitchThreshold", report["resolvedOn512k"])
            rec = report["recentConversations"][0]
            self.assertEqual(rec["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(rec["accountSwitchLastTier"], "high")

    def test_detect_sibling_auto_compact_variants_disabled_and_brain_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            plugins = tmp / "config" / "plugins"
            plugins.mkdir(parents=True)
            fake_cg = plugins / "compact-guard"
            fake_cg.mkdir()
            app_dir = tmp / "app"
            brain_scratch = app_dir / "brain" / "cid1" / "scratch"
            brain_scratch.mkdir(parents=True)
            (brain_scratch / ".auto_compact_state.json").write_text("{}", encoding="utf-8")

            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, {"PLUGIN_ROOT": ""}, clear=False
            ):
                # brain fallback alone
                self.assertTrue(
                    cg.detect_sibling_auto_compact(plugin_root=fake_cg, app_data_dir=app_dir)
                )
                # alternate sibling folder name
                alt = plugins / "antigravity-auto-compact"
                alt.mkdir()
                (alt / "plugin.json").write_text(
                    json.dumps({"name": "antigravity-auto-compact"}), encoding="utf-8"
                )
                self.assertTrue(cg.detect_sibling_auto_compact(plugin_root=fake_cg))
                # explicitly disabled in host config.json -> not active
                (tmp / "config" / "config.json").write_text(
                    json.dumps(
                        {"plugins": {"antigravity-auto-compact": {"enabled": False}}}
                    ),
                    encoding="utf-8",
                )
                self.assertFalse(
                    cg.detect_sibling_auto_compact(plugin_root=fake_cg, app_data_dir=app_dir)
                )
                # disable both sibling folder names even when auto-compact exists
                ac = plugins / "auto-compact"
                ac.mkdir()
                (ac / "plugin.json").write_text('{"name":"auto-compact"}', encoding="utf-8")
                (tmp / "config" / "config.json").write_text(
                    json.dumps(
                        {
                            "plugins": {
                                "auto-compact": {"enabled": False},
                                "antigravity-auto-compact": {"enabled": False},
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                self.assertFalse(
                    cg.detect_sibling_auto_compact(plugin_root=fake_cg, app_data_dir=app_dir)
                )
                # enabled true is still detected
                (tmp / "config" / "config.json").write_text(
                    json.dumps({"plugins": {"auto-compact": {"enabled": True}}}),
                    encoding="utf-8",
                )
                self.assertTrue(
                    cg.detect_sibling_auto_compact(plugin_root=fake_cg, app_data_dir=app_dir)
                )
                # no sibling plugins and no brain state -> false
                fake_cg2 = tmp / "other" / "compact-guard"
                fake_cg2.mkdir(parents=True)
                empty_app = tmp / "empty_app"
                self.assertFalse(
                    cg.detect_sibling_auto_compact(plugin_root=fake_cg2, app_data_dir=empty_app)
                )

    def test_account_switch_notice_styles_and_toast_messages_zh_en(self) -> None:
        metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 88.5,
            "compactionCount": 2,
        }
        resolved = {
            "sweetSpot": 245_760,
            "hardCeiling": 317_440,
            "resetBelow": 128_000,
            "hardBrakeAt": 358_400,
            "coldMissMinTokens": 180_000,
            "accountSwitchThreshold": 204_800,
        }
        tiers = ("account_switch", "account_switch_low", "account_switch_high", "account_switch_handoff")
        for lang in ("zh", "en"):
            for tier in tiers:
                card_md = cg.build_notice_markdown(
                    tier,
                    metrics,
                    48.8,
                    lang,
                    dict(cg.DEFAULT_CONFIG, noticeStyle="card"),
                    resolved,
                )
                self.assertTrue(card_md.startswith("> [!"), msg=f"{lang}/{tier}: {card_md!r}")
                self.assertIn("  \n> ", card_md)
                self.assertIn("250.0k / 512k", card_md)

                compact_md = cg.build_notice_markdown(
                    tier,
                    metrics,
                    48.8,
                    lang,
                    dict(cg.DEFAULT_CONFIG, noticeStyle="compact"),
                    resolved,
                )
                self.assertNotIn("\n", compact_md)
                self.assertIn("250.0k/512k", compact_md)

                detailed_md = cg.build_notice_markdown(
                    tier,
                    metrics,
                    48.8,
                    lang,
                    dict(cg.DEFAULT_CONFIG, noticeStyle="detailed"),
                    resolved,
                )
                self.assertIn("**[Compact Guard]", detailed_md)
                self.assertGreaterEqual(len(detailed_md.splitlines()), 3)

                off_md = cg.build_notice_markdown(
                    tier,
                    metrics,
                    48.8,
                    lang,
                    dict(cg.DEFAULT_CONFIG, noticeStyle="off"),
                    resolved,
                )
                self.assertEqual(off_md, "")

                title, body = cg.build_toast_content(
                    tier, metrics, 48.8, lang, dict(cg.DEFAULT_CONFIG)
                )
                self.assertIn("Compact Guard", title)
                self.assertTrue(body)
        zh_title, _ = cg.build_toast_content(
            "account_switch_high", metrics, 48.8, "zh", dict(cg.DEFAULT_CONFIG)
        )
        self.assertIn("换号冷读保护", zh_title)
        en_title, _ = cg.build_toast_content(
            "account_switch_high", metrics, 48.8, "en", dict(cg.DEFAULT_CONFIG)
        )
        self.assertIn("Account Switch", en_title)
        hb_zh = cg.build_toast_content("hard_brake", metrics, 72.3, "zh", dict(cg.DEFAULT_CONFIG))
        self.assertIn("硬刹车", hb_zh[0])
        hb_en = cg.build_toast_content("hard_brake", metrics, 72.3, "en", dict(cg.DEFAULT_CONFIG))
        self.assertIn("Hard Brake", hb_en[0])

    def test_post_switch_user_input_nanos_timestamp_does_not_suppress_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 1), encoding="utf-8")

            cid = "10101010-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            user_input_blob = _pb_bytes(
                7, build_fake_timestamp(switch_ts + 50, 123456789)
            )
            insert_step_row(app_dir, cid, 11, 1, user_input_blob)

            self.assertFalse(cg._step_blob_has_positive_usage(user_input_blob))
            self.assertAlmostEqual(
                cg._parse_proto_timestamp(user_input_blob),
                switch_ts + 50 + 0.123456789,
                places=6,
            )
            metrics = cg.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics["lastLlmCallTs"], float(last_llm))

            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续执行",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("换号冷读保护", md)

    def test_doctor_rotated_log_falls_back_to_app_cache_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            ws.mkdir()
            ufile = tmp / "user.json"
            cid = "20202020-1111-1111-1111-111111111111"
            app_dir, _art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            rotated_log = tmp / "rotated.log"
            rotated_log.write_text("rotated noise only\n", encoding="utf-8")
            cache_path = app_dir / ".agy_last_account_switch.json"
            cache_content = json.dumps(
                {
                    "timestamp": switch_ts,
                    "attempt": 4,
                    "logPath": str(rotated_log),
                    "recordedAt": int(now) - 60,
                }
            )
            cache_path.write_text(cache_content, encoding="utf-8")

            with mock.patch.object(
                cg, "language_server_log_path", return_value=rotated_log
            ), mock.patch.dict(
                os.environ, {"COMPACT_GUARD_LS_LOG_PATH": ""}, clear=False
            ), mock.patch.object(cg, "_atomic_write_json_file") as mock_write:
                report = cg.build_doctor_report(
                    plugin_root=ROOT,
                    workspace_dir=ws,
                    user_cfg_file=ufile,
                    app_data_dir=app_dir,
                    now=now,
                )
            status = report["accountSwitchStatus"]
            self.assertTrue(status["logFound"])
            self.assertEqual(status["lastSwitchTimestamp"], switch_ts)
            self.assertEqual(status["lastSwitchAttempt"], 4)
            self.assertEqual(cache_path.read_text(encoding="utf-8"), cache_content)
            written_paths = [
                Path(call.args[0]) for call in mock_write.call_args_list if call.args
            ]
            self.assertNotIn(cache_path, written_paths)
            self.assertIn(app_dir / cg.TOKEN_SAVINGS_CACHE_FILENAME, written_paths)

    def test_account_switch_low_context_never_blocks_at_compaction_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 3), encoding="utf-8")
            cid = "30303030-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 6_000, 50_000, compactions=4)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 6_000, 50_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!NOTE]"))
            self.assertIn("换号冷读提醒", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchLastTier"], "low")
            self.assertEqual(state[cid]["accountSwitchLastAction"], "advised")

    def test_account_switch_handoff_copy_advise_and_hard_ceiling_reason(self) -> None:
        resolved = {
            "sweetSpot": 245_760,
            "hardCeiling": 317_440,
            "resetBelow": 128_000,
            "hardBrakeAt": 358_400,
            "coldMissMinTokens": 180_000,
            "accountSwitchThreshold": 204_800,
        }
        advise_metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 88.5,
            "compactionCount": 4,
        }
        advise_cfg = dict(cg.DEFAULT_CONFIG, accountSwitchGuard="advise")
        for lang in ("zh", "en"):
            for style in ("card", "compact", "detailed"):
                md = cg.build_notice_markdown(
                    "account_switch_handoff",
                    advise_metrics,
                    48.8,
                    lang,
                    dict(advise_cfg, noticeStyle=style),
                    resolved,
                )
                self.assertNotIn("本轮已暂停", md)
                self.assertNotIn("paused", md.lower())
            title, body = cg.build_toast_content(
                "account_switch_handoff", advise_metrics, 48.8, lang, advise_cfg
            )
            self.assertNotIn("本轮已暂停", title + body)
            self.assertNotIn("paused", (title + body).lower())
            block = cg.build_account_switch_block_message(
                "account_switch_handoff", advise_metrics, 48.8, lang, advise_cfg
            )
            self.assertNotIn("本轮已暂停", block)
            self.assertNotIn("paused", block.lower())

        hard_metrics = {
            "totalInput": 330_000,
            "ctxCap": 512_000,
            "cacheHitPct": 88.5,
            "compactionCount": 0,
        }
        guard_cfg = dict(cg.DEFAULT_CONFIG)
        for lang, forbidden in (("zh", "已达压缩上限"), ("en", "compaction limit")):
            for style in ("card", "compact", "detailed"):
                md = cg.build_notice_markdown(
                    "account_switch_handoff",
                    hard_metrics,
                    64.5,
                    lang,
                    dict(guard_cfg, noticeStyle=style),
                    resolved,
                )
                haystack = md.lower() if lang == "en" else md
                self.assertNotIn(forbidden, haystack)
            title, body = cg.build_toast_content(
                "account_switch_handoff", hard_metrics, 64.5, lang, guard_cfg
            )
            haystack = (title + " " + body).lower() if lang == "en" else title + " " + body
            self.assertNotIn(forbidden, haystack)
            block = cg.build_account_switch_block_message(
                "account_switch_handoff", hard_metrics, 64.5, lang, guard_cfg
            )
            haystack = block.lower() if lang == "en" else block
            self.assertNotIn(forbidden, haystack)

    def test_account_switch_threshold_off_never_renders_below_off(self) -> None:
        metrics = {
            "totalInput": 150_000,
            "ctxCap": 512_000,
            "cacheHitPct": 90.0,
            "compactionCount": 0,
        }
        resolved = {
            "sweetSpot": 245_760,
            "hardCeiling": 317_440,
            "resetBelow": 128_000,
            "hardBrakeAt": 358_400,
            "coldMissMinTokens": 180_000,
            "accountSwitchThreshold": None,
        }
        cfg = dict(cg.DEFAULT_CONFIG, accountSwitchThreshold="off")
        for lang in ("zh", "en"):
            for style in ("card", "compact", "detailed"):
                md = cg.build_notice_markdown(
                    "account_switch_low",
                    metrics,
                    29.3,
                    lang,
                    dict(cfg, noticeStyle=style),
                    resolved,
                )
                self.assertNotIn("低于 off", md)
                self.assertNotIn("below off", md.lower())

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 5), encoding="utf-8")
            cid = "50505050-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 140_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 140_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchThreshold="off"),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("低于 off", md)
            self.assertNotIn("below off", md.lower())

            # With the guard threshold off, hard ceiling still escalates to handoff
            cid2 = "50505050-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 320_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 320_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchThreshold="off"),
                app_data_dir=app_dir2,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res2.get("terminationBehavior"), "terminate")
            state2 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["accountSwitchLastTier"], "handoff")

    def test_hard_ceiling_at_compaction_limit_dedups_next_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "70707070-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 320_000, compactions=4)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg = dict(cg.DEFAULT_CONFIG)
            res = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("hard_ceiling", state[cid]["notified"])
            self.assertIn("handoff", state[cid]["notified"])
            self.assertEqual(state[cid]["lastNotifiedTier"], "hard_ceiling")
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

    def test_claim_fail_open_metadata_and_state_save_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_path = tmp / "scratch" / ".compact_guard_state.json"
            with mock.patch.object(cg.os, "open", side_effect=OSError("denied")):
                self.assertTrue(
                    cg._try_claim_account_switch(
                        state_path, "cid", 1_700_000_300, now=1_700_000_400
                    )
                )
            self.assertTrue(
                cg._try_claim_account_switch(
                    state_path, "cid", 1_700_000_300, now=1_700_000_400
                )
            )
            claim = (
                state_path.parent
                / f".agy_account_switch_{cg._safe_conversation_id('cid')}_{1_700_000_300}.claim"
            )
            self.assertTrue(claim.is_file())
            claim_data = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(claim_data["plugin"], "compact-guard")
            self.assertEqual(float(claim_data["ts"]), 1_700_000_400.0)
            self.assertFalse(
                cg._try_claim_account_switch(
                    state_path, "cid", 1_700_000_300, now=1_700_000_400
                )
            )

            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 2), encoding="utf-8")
            cid = "80808080-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            with mock.patch.object(cg, "_save_state", side_effect=OSError("disk full")):
                res = cg.evaluate_hook(
                    payload,
                    cfg=dict(cg.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    ls_log_path=log_path,
                    now=now,
                )
            self.assertEqual(res, {})
            with mock.patch.object(cg, "_save_state", return_value=False):
                res_false = cg.evaluate_hook(
                    payload,
                    cfg=dict(cg.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    ls_log_path=log_path,
                    now=now,
                )
            self.assertEqual(res_false, {})

    def test_cli_set_zero_false_booleans_and_model_tombstones(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ufile = td_path / "compact-guard.json"
            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        "sweetSpot=0",
                        "--set",
                        "hardCeiling=false",
                        "--set",
                        "accountSwitchThreshold=0",
                        "--set",
                        "skipSubagents=true",
                        "--set",
                        "hardBrake=false",
                        "--set",
                        "deduplicateWithAutoCompact=false",
                        "--set",
                        "coldMissEnabled=on",
                        "--set",
                        'thresholdsByModel={"Claude":null,"Gemini":{"sweetSpot":"45%"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["sweetSpot"], "off")
            self.assertEqual(persisted["hardCeiling"], "off")
            self.assertEqual(persisted["accountSwitchThreshold"], "off")
            self.assertIs(persisted["skipSubagents"], True)
            self.assertIs(persisted["hardBrake"], False)
            self.assertIs(persisted["deduplicateWithAutoCompact"], False)
            self.assertIs(persisted["coldMissEnabled"], True)
            self.assertEqual(
                persisted["thresholdsByModel"],
                {"Claude": None, "Gemini": {"sweetSpot": "45%"}},
            )
            loaded = cg.load_config(
                plugin_root=ROOT, workspace_dir=td_path, user_cfg_file=ufile
            )
            self.assertNotIn("Claude", loaded["thresholdsByModel"])
            self.assertEqual(loaded["thresholdsByModel"]["Gemini"], {"sweetSpot": "45%"})

            for key in (
                "skipSubagents",
                "hardBrake",
                "deduplicateWithAutoCompact",
                "coldMissEnabled",
                "desktopToast",
            ):
                with self.subTest(key=key):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc_bad = cg.run_cli_config(
                            ["--set", f"{key}=tru"],
                            user_cfg_file=ufile,
                            workspace_dir=td_path,
                        )
                    self.assertEqual(rc_bad, 2)
                    self.assertIn(key, err.getvalue())

            err_dup = io.StringIO()
            with redirect_stderr(err_dup):
                rc_dup = cg.run_cli_config(
                    [
                        "--set",
                        'thresholdsByModel={"Claude":{"sweetSpot":"40%"},"claude":{"hardCeiling":"60%"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc_dup, 2)
            self.assertIn("thresholdsByModel", err_dup.getvalue())

    def test_detect_latest_account_switch_scans_small_no_match_log_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "small.log"
            log_path.write_text("ordinary log line\nno auth here\n", encoding="utf-8")
            now = 1_700_000_400.0
            calls = {"n": 0}
            real_iter = cg._iter_auth_login_matches

            def spy_iter(text, ref_ts, max_ts=None):
                calls["n"] += 1
                yield from real_iter(text, ref_ts, max_ts)

            with mock.patch.object(cg, "_iter_auth_login_matches", side_effect=spy_iter):
                res = cg.detect_latest_account_switch(
                    log_path, now=now, cache_path=tmp / "none.json"
                )
            self.assertIsNone(res)
            self.assertEqual(calls["n"], 1)

    def test_detect_latest_account_switch_caches_no_match_scan_by_size_and_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            log_path.write_text("ordinary log line\nno auth here\n", encoding="utf-8")
            cache_path = tmp / "cache.json"
            now = 1_700_000_400.0
            real_iter = cg._iter_auth_login_matches
            calls = {"n": 0}

            def spy_iter(text, ref_ts, max_ts=None):
                calls["n"] += 1
                yield from real_iter(text, ref_ts, max_ts)

            with mock.patch.object(cg, "_iter_auth_login_matches", side_effect=spy_iter):
                self.assertIsNone(
                    cg.detect_latest_account_switch(
                        log_path, now=now, cache_path=cache_path
                    )
                )
                self.assertEqual(calls["n"], 1)
                st = log_path.stat()
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertIsNone(cached["timestamp"])
                self.assertEqual(cached["logPath"], str(log_path))
                self.assertEqual(cached["logSize"], st.st_size)
                self.assertEqual(cached["logMtimeNs"], int(st.st_mtime_ns))
                self.assertEqual(cached["lastScannedAt"], int(now))

                # Unchanged (size, mtime_ns) short-circuits with zero log I/O.
                self.assertIsNone(
                    cg.detect_latest_account_switch(
                        log_path, now=now + 10, cache_path=cache_path
                    )
                )
                self.assertEqual(calls["n"], 1)

                # A grown log is rescanned exactly once.
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write("more ordinary output\n")
                self.assertIsNone(
                    cg.detect_latest_account_switch(
                        log_path, now=now + 20, cache_path=cache_path
                    )
                )
                self.assertEqual(calls["n"], 2)
                grown = log_path.stat()
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                self.assertEqual(cached["logSize"], grown.st_size)
                self.assertEqual(cached["logMtimeNs"], int(grown.st_mtime_ns))

    def test_detect_latest_account_switch_no_match_scan_preserves_recent_cached_switch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            cache_path = tmp / "cache.json"
            switch_ts = 1_700_000_000.0
            now = switch_ts + 3600.0
            st = log_path.stat()
            cache_path.write_text(
                json.dumps(
                    {
                        "timestamp": switch_ts,
                        "attempt": 4,
                        "recordedAt": int(now) - 100,
                        "logPath": str(log_path),
                        "logSize": 1,
                        "logMtimeNs": 1,
                    }
                ),
                encoding="utf-8",
            )
            res = cg.detect_latest_account_switch(
                log_path, now=now, cache_path=cache_path
            )
            assert res is not None
            self.assertTrue(res.get("fromCache"))
            self.assertEqual(float(res["timestamp"]), switch_ts)
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(float(cached["timestamp"]), switch_ts)
            self.assertEqual(int(cached["attempt"]), 4)
            self.assertEqual(cached["logSize"], st.st_size)
            self.assertEqual(cached["logMtimeNs"], int(st.st_mtime_ns))

            # Unchanged log now short-circuits to the preserved timestamp.
            with mock.patch.object(
                cg,
                "_iter_auth_login_matches",
                side_effect=AssertionError("cache fast path must skip scanning"),
            ):
                res_fast = cg.detect_latest_account_switch(
                    log_path, now=now + 5, cache_path=cache_path
                )
            assert res_fast is not None
            self.assertTrue(res_fast.get("fromCache"))
            self.assertEqual(float(res_fast["timestamp"]), switch_ts)

    def test_detect_latest_account_switch_no_match_scan_honors_write_cache_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            cache_path = tmp / "cache.json"
            self.assertIsNone(
                cg.detect_latest_account_switch(
                    log_path, now=1_700_000_400.0, cache_path=cache_path, write_cache=False
                )
            )
            self.assertFalse(cache_path.exists())

    def test_cold_miss_ignores_sibling_when_dedup_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "90909090-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(
                tmp,
                cid,
                uncached=190_000,
                cached=10_000,
                compactions=0,
                prev_usage=(10_000, 180_000),
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps({cid: {"accountSwitchHandledTs": 1_700_000_300}}),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, deduplicateWithAutoCompact=False),
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=1_700_000_400.0,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("冷缓存提醒", md)

    def test_detect_sibling_auto_compact_ignores_stale_brain_when_host_config_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            config_dir = fake_home / ".gemini" / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "config.json").write_text(
                json.dumps({"plugins": {}}), encoding="utf-8"
            )
            root = tmp / "elsewhere" / "plugins" / "compact-guard"
            root.mkdir(parents=True)
            app_dir = tmp / "app"
            scratch = app_dir / "brain" / "cid1" / "scratch"
            scratch.mkdir(parents=True)
            (scratch / ".auto_compact_state.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, {"PLUGIN_ROOT": ""}, clear=False
            ):
                self.assertFalse(
                    cg.detect_sibling_auto_compact(
                        plugin_root=root, app_data_dir=app_dir
                    )
                )

    def test_advise_silent_mode_does_not_claim_sibling_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = 1_700_000_300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 6), encoding="utf-8")
            cid = "91919191-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    accountSwitchGuard="advise",
                    noticeStyle="off",
                    desktopToast=False,
                ),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res, {})
            claim = (
                art_dir
                / "scratch"
                / f".agy_account_switch_{cg._safe_conversation_id(cid)}_{int(switch_ts)}.claim"
            )
            self.assertFalse(claim.exists())

    def test_parse_gen_metadata_picks_first_non_empty_model_field(self) -> None:
        f4 = _pb_varint(2, 1_000) + _pb_varint(5, 2_000)
        f9 = _pb_bytes(10, _pb_varint(4, 512_000))
        f1 = (
            _pb_bytes(4, f4)
            + _pb_bytes(9, f9)
            + _pb_bytes(21, b"")
            + _pb_bytes(21, b"   ")
            + _pb_bytes(21, b" Gemini Y ")
        )
        parsed = cg.parse_gen_metadata(_pb_bytes(1, f1))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["modelName"], "Gemini Y")

    def test_send_desktop_toast_which_guards_and_length_caps(self) -> None:
        with mock.patch.object(cg.sys, "platform", "win32"), mock.patch.object(
            cg.shutil, "which", return_value=None
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            self.assertFalse(cg.send_desktop_toast("T", "B"))
            self.assertFalse(mock_popen.called)
        with mock.patch.object(cg.sys, "platform", "darwin"), mock.patch.object(
            cg.shutil, "which", return_value=None
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            self.assertFalse(cg.send_desktop_toast("T", "B"))
            self.assertFalse(mock_popen.called)
        with mock.patch.object(cg.sys, "platform", "win32"), mock.patch.object(
            cg.shutil, "which", return_value="powershell.exe"
        ), mock.patch.object(cg.subprocess, "Popen") as mock_popen:
            long_title = "T" * 300
            long_body = "B" * 800
            self.assertTrue(cg.send_desktop_toast(long_title, long_body))
            kwargs = mock_popen.call_args[1]
            self.assertLessEqual(len(kwargs["env"]["CG_TOAST_TITLE"]), 120)
            self.assertLessEqual(len(kwargs["env"]["CG_TOAST_BODY"]), 400)
            self.assertTrue(kwargs["close_fds"])

    def test_idle_cold_read_config_defaults_env_cli_and_model_overrides(self) -> None:
        self.assertEqual(cg.DEFAULT_CONFIG["idleColdReadMinutes"], 0)
        self.assertEqual(cg.DEFAULT_CONFIG["idleColdReadMode"], "advise")
        self.assertEqual(cg.DEFAULT_CONFIG["idleColdReadThreshold"], "35%")
        self.assertEqual(cg.VALID_IDLE_COLD_READ_MODES, ("advise", "guard", "off"))
        self.assertIn("idleColdReadThreshold", cg._MODEL_OVERRIDE_KEYS)
        self.assertIn("idleColdReadMinutes", cg._MODEL_OVERRIDE_KEYS)
        self.assertIn("idleColdReadThreshold", cg._PREVIEW_THRESHOLD_KEYS)
        self.assertIn("idleColdReadThreshold", cg._THRESHOLD_KEYS)
        bundled = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(bundled["idleColdReadMinutes"], 0)
        self.assertEqual(bundled["idleColdReadMode"], "advise")
        self.assertEqual(bundled["idleColdReadThreshold"], "35%")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ufile = tmp / "user.json"
            cfg = cg.load_config(plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile)
            self.assertEqual(cfg["idleColdReadMinutes"], 0)
            self.assertEqual(cfg["idleColdReadMode"], "advise")
            self.assertEqual(cfg["idleColdReadThreshold"], "35%")

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "25",
                    "COMPACT_GUARD_IDLE_COLD_READ_MODE": "GUARD",
                    "COMPACT_GUARD_IDLE_COLD_READ_THRESHOLD": "40%",
                },
                clear=False,
            ):
                env_cfg, sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
                self.assertEqual(env_cfg["idleColdReadMinutes"], 25)
                self.assertEqual(env_cfg["idleColdReadMode"], "guard")
                self.assertEqual(env_cfg["idleColdReadThreshold"], "40%")
                for key in (
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES",
                    "COMPACT_GUARD_IDLE_COLD_READ_MODE",
                    "COMPACT_GUARD_IDLE_COLD_READ_THRESHOLD",
                ):
                    self.assertIn(key, sources["env"])

            with mock.patch.dict(
                os.environ,
                {"COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "off"},
                clear=False,
            ):
                off_cfg, off_sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
                self.assertEqual(off_cfg["idleColdReadMinutes"], 0)
                self.assertIn("COMPACT_GUARD_IDLE_COLD_READ_MINUTES", off_sources["env"])

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "   ",
                    "COMPACT_GUARD_IDLE_COLD_READ_MODE": "",
                },
                clear=False,
            ):
                blank_cfg, blank_sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
                self.assertEqual(blank_cfg["idleColdReadMinutes"], 0)
                self.assertEqual(blank_cfg["idleColdReadMode"], "advise")
                self.assertNotIn("COMPACT_GUARD_IDLE_COLD_READ_MINUTES", blank_sources["env"])
                self.assertNotIn("COMPACT_GUARD_IDLE_COLD_READ_MODE", blank_sources["env"])

            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        "idleColdReadMinutes=20",
                        "--set",
                        "idleColdReadMode=guard",
                        "--set",
                        "idleColdReadThreshold=30%",
                        "--set",
                        'thresholdsByModel={"claude":{"idleColdReadThreshold":"25%","idleColdReadMinutes":10}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["idleColdReadMinutes"], 20)
            self.assertEqual(persisted["idleColdReadMode"], "guard")
            self.assertEqual(persisted["idleColdReadThreshold"], "30%")
            self.assertEqual(
                persisted["thresholdsByModel"],
                {"claude": {"idleColdReadThreshold": "25%", "idleColdReadMinutes": 10}},
            )

            before = ufile.read_text(encoding="utf-8")
            invalid_pairs = [
                ("idleColdReadMinutes", "-5"),
                ("idleColdReadMinutes", "1441"),
                ("idleColdReadMinutes", "abc"),
                ("idleColdReadMinutes", "1.5"),
                ("idleColdReadMode", "bogus"),
                ("thresholdsByModel", '{"claude":{"idleColdReadMinutes":2000}}'),
                ("thresholdsByModel", '{"claude":{"idleColdReadThreshold":"garbage"}}'),
            ]
            for key, value in invalid_pairs:
                with self.subTest(key=key, value=value):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc_bad = cg.run_cli_config(
                            ["--set", f"{key}={value}"],
                            user_cfg_file=ufile,
                            workspace_dir=tmp,
                        )
                    self.assertEqual(rc_bad, 2)
                    self.assertIn(key, err.getvalue())
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            with redirect_stdout(io.StringIO()):
                rc_off = cg.run_cli_config(
                    ["--set", "idleColdReadMinutes=off"],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc_off, 0)
            self.assertEqual(json.loads(ufile.read_text(encoding="utf-8"))["idleColdReadMinutes"], 0)
            with redirect_stdout(io.StringIO()):
                rc_zero = cg.run_cli_config(
                    ["--set", "idleColdReadMinutes=0"],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc_zero, 0)
            self.assertEqual(json.loads(ufile.read_text(encoding="utf-8"))["idleColdReadMinutes"], 0)
            with redirect_stdout(io.StringIO()):
                rc_max = cg.run_cli_config(
                    ["--set", "idleColdReadMinutes=1440"],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc_max, 0)
            self.assertEqual(
                json.loads(ufile.read_text(encoding="utf-8"))["idleColdReadMinutes"], 1440
            )

            base = dict(
                cg.DEFAULT_CONFIG,
                thresholdsByModel={
                    "claude-opus": {"idleColdReadMinutes": 30, "idleColdReadThreshold": "25%"}
                },
            )
            eff = cg.resolve_effective_config_for_model(base, "Claude-Opus-4.6")
            self.assertEqual(eff["idleColdReadMinutes"], 30)
            self.assertEqual(eff["idleColdReadThreshold"], "25%")
            other = cg.resolve_effective_config_for_model(base, "Gemini Neon")
            self.assertEqual(other["idleColdReadMinutes"], 0)
            self.assertEqual(other["idleColdReadThreshold"], "35%")

            # Per-model idle threshold and minutes drive evaluate_hook end-to-end
            last_llm = 1_700_000_000
            now = last_llm + 40 * 60.0
            cid = "1d1d1d1d-aaaa-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 20_000, 130_000, model_name="")
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 20_000, 130_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "modelName": "claude-opus-4",
                "lastUserInput": "继续执行",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    idleColdReadMinutes=15,
                    idleColdReadMode="advise",
                    thresholdsByModel={
                        "claude-opus": {
                            "idleColdReadMinutes": 30,
                            "idleColdReadThreshold": "25%",
                        }
                    },
                ),
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("闲置冷读提醒", md)
            self.assertIn("已闲置 40 分钟", md)

            # Doctor + --show expose idle status and preview thresholds
            ufile2 = tmp / "doctor-idle.json"
            ufile2.write_text(
                json.dumps(
                    {
                        "idleColdReadMinutes": 20,
                        "idleColdReadMode": "guard",
                        "idleColdReadThreshold": "40%",
                    }
                ),
                encoding="utf-8",
            )
            empty_app = tmp / "doctor-idle-app"
            empty_app.mkdir()
            log_path = tmp / "doctor-idle-ls.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            self._isolate_auto_compact_layers(tmp)
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=tmp,
                user_cfg_file=ufile2,
                app_data_dir=empty_app,
                ls_log_path=log_path,
                now=1_700_000_100.0,
            )
            status = report["idleColdReadStatus"]
            self.assertEqual(status["mode"], "guard")
            self.assertEqual(status["minutes"], 20)
            self.assertEqual(status["threshold"], "40%")
            self.assertEqual(status["resolvedOn512k"], 204_800)
            self.assertEqual(status["resolvedOn200k"], 80_000)
            self.assertIn("idleColdReadThreshold", report["resolvedOn512k"])
            self.assertIn("idleColdReadThreshold", report["resolvedOn200k"])
            self.assertIn("40%", report["resolvedOn512k"]["idleColdReadThreshold"])
            self.assertEqual(report["healthWarnings"], [])

            out_buf = io.StringIO()
            with redirect_stdout(out_buf):
                rc_show = cg.run_cli_config(
                    ["--show"],
                    user_cfg_file=ufile2,
                    plugin_root=ROOT,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc_show, 0)
            show = json.loads(out_buf.getvalue())
            self.assertIn("idleColdReadThreshold", show["resolvedOn512k"])
            self.assertIn("idleColdReadThreshold", show["resolvedOn200k"])
            self.assertEqual(show["effective"]["idleColdReadMode"], "guard")

    def test_idle_cold_read_advise_and_guard_one_shot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            missing_log = tmp / "missing.log"
            cid = "1d1d1d1d-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续排查问题",
            }
            cfg_adv = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload, cfg=cfg_adv, app_data_dir=app_dir, ls_log_path=missing_log, now=now
            )
            self.assertNotIn("terminationBehavior", res)
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!WARNING]"))
            self.assertIn("闲置冷读提醒", md)
            self.assertIn("已闲置 25 分钟", md)
            self.assertIn("advise", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            self.assertEqual(conv["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(conv["idleColdReadLastAction"], "idle_advised")
            self.assertEqual(conv["idleColdReadLastMinutes"], 25.0)
            self.assertEqual(conv["lastNotifiedTier"], "idle_high")
            claim = (
                art_dir
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            )
            self.assertTrue(claim.is_file())
            claim_data = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(claim_data["owner"], "compact-guard")
            self.assertEqual(float(claim_data["ts"]), float(last_llm))
            events = cg.load_history(app_dir)
            self.assertEqual(events[0]["action"], "idle_advised")
            self.assertEqual(events[0]["cidPrefix"], cid[:12])
            self.assertEqual(events[0]["idleMinutes"], 25.0)

            # Same stale last_llm on next turn: idle guard is deduped; normal sweet spot applies
            res2 = cg.evaluate_hook(
                payload, cfg=cfg_adv, app_data_dir=app_dir, ls_log_path=missing_log, now=now + 30
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("闲置冷读", md2)
            self.assertIn("甜品区", md2)

            # Guard mode: one-shot terminate, resending immediately proceeds
            cid_g = "1d1d1d1d-2222-2222-2222-222222222222"
            app_dir_g, art_dir_g = create_mock_env(tmp, cid_g, 10_000, 240_000)
            insert_step_row(
                app_dir_g, cid_g, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_g = dict(payload, conversationId=cid_g, artifactDirectoryPath=str(art_dir_g))
            cfg_guard = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            res_g = cg.evaluate_hook(
                payload_g, cfg=cfg_guard, app_data_dir=app_dir_g, ls_log_path=missing_log, now=now
            )
            self.assertEqual(res_g.get("terminationBehavior"), "terminate")
            md_g = res_g["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("闲置冷读保护", md_g)
            self.assertIn("已闲置 25 分钟", md_g)
            state_g = json.loads(
                (art_dir_g / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv_g = state_g[cid_g]
            self.assertEqual(conv_g["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(conv_g["idleColdReadLastAction"], "idle_blocked")
            self.assertEqual(conv_g["idleColdReadLastMinutes"], 25.0)
            self.assertEqual(conv_g["lastNotifiedTier"], "idle_high")
            events_g = cg.load_history(app_dir_g)
            self.assertEqual(events_g[0]["action"], "idle_blocked")
            self.assertEqual(events_g[0]["tier"], "high")

            res_g2 = cg.evaluate_hook(
                payload_g,
                cfg=cfg_guard,
                app_data_dir=app_dir_g,
                ls_log_path=missing_log,
                now=now + 5,
            )
            self.assertNotIn("terminationBehavior", res_g2)
            md_g2 = res_g2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("闲置冷读", md_g2)

    def test_idle_cold_read_skips_below_time_and_threshold_and_compact_exemption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            missing_log = tmp / "missing.log"

            # Idle duration below configured minutes -> no idle notice
            cid = "1d1d1d1d-3333-3333-3333-333333333333"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res_short = cg.evaluate_hook(
                payload,
                cfg=cfg_idle,
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=last_llm + 10 * 60.0,
            )
            md_short = res_short["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("闲置冷读", md_short)
            self.assertIn("甜品区", md_short)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("idleColdReadHandledLastCallTs", state[cid])
            claim = (
                art_dir
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            )
            self.assertFalse(claim.exists())

            # Context below idle threshold -> no idle notice
            cid2 = "1d1d1d1d-4444-4444-4444-444444444444"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res_thr = cg.evaluate_hook(
                payload2,
                cfg=dict(cfg_idle, idleColdReadThreshold="60%"),
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            md_thr = res_thr["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("闲置冷读", md_thr)
            state2 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("idleColdReadHandledLastCallTs", state2[cid2])

            # /compact is always exempt, marks handled ts, and creates idle claim
            cid3 = "1d1d1d1d-5555-5555-5555-555555555555"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 10_000, 240_000)
            insert_step_row(
                app_dir3, cid3, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload3 = dict(
                payload,
                conversationId=cid3,
                artifactDirectoryPath=str(art_dir3),
                lastUserInput="  /compact 保留关键结论",
            )
            res_compact = cg.evaluate_hook(
                payload3,
                cfg=dict(cfg_idle, idleColdReadMode="guard"),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res_compact, {})
            state3 = json.loads(
                (art_dir3 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state3[cid3]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(state3[cid3]["idleColdReadLastAction"], "manual_compact")
            claim3 = (
                art_dir3
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid3)}_{int(last_llm)}.claim"
            )
            self.assertTrue(claim3.is_file())
            res_after = cg.evaluate_hook(
                dict(payload3, lastUserInput="继续"),
                cfg=dict(cfg_idle, idleColdReadMode="guard"),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0 + 10,
            )
            self.assertNotIn("terminationBehavior", res_after)
            md_after = res_after["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("闲置冷读", md_after)

    def test_idle_cold_read_account_switch_priority_and_state_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = last_llm + 25 * 60.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 1), encoding="utf-8")

            cid = "1d1d1d1d-6666-6666-6666-666666666666"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    idleColdReadMinutes=15,
                    idleColdReadMode="guard",
                    idleColdReadThreshold="35%",
                ),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("换号冷读保护", md)
            self.assertNotIn("闲置冷读", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state[cid]["accountSwitchLastAction"], "guard_blocked")
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(state[cid]["idleColdReadLastAction"], "suppressed_by_switch")
            idle_claim = (
                art_dir
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            )
            self.assertTrue(idle_claim.exists())
            events = cg.load_history(app_dir)
            self.assertEqual(events[0]["action"], "switch_blocked")
            self.assertEqual(events[0]["tier"], "high")

            # State save failure in guard mode fails open (never terminates)
            missing_log = tmp / "missing.log"
            cfg_guard = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            cid_f = "1d1d1d1d-7777-7777-7777-777777777777"
            app_dir_f, art_dir_f = create_mock_env(tmp, cid_f, 10_000, 240_000)
            insert_step_row(
                app_dir_f, cid_f, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_f = dict(payload, conversationId=cid_f, artifactDirectoryPath=str(art_dir_f))
            with mock.patch.object(cg, "_persist_state", return_value=False):
                res_f = cg.evaluate_hook(
                    payload_f,
                    cfg=cfg_guard,
                    app_data_dir=app_dir_f,
                    ls_log_path=missing_log,
                    now=now,
                )
            self.assertEqual(res_f, {})

            cid_f2 = "1d1d1d1d-8888-8888-8888-888888888888"
            app_dir_f2, art_dir_f2 = create_mock_env(tmp, cid_f2, 10_000, 240_000)
            insert_step_row(
                app_dir_f2, cid_f2, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_f2 = dict(payload, conversationId=cid_f2, artifactDirectoryPath=str(art_dir_f2))
            with mock.patch.object(cg, "_save_state", side_effect=OSError("disk full")):
                res_f2 = cg.evaluate_hook(
                    payload_f2,
                    cfg=cfg_guard,
                    app_data_dir=app_dir_f2,
                    ls_log_path=missing_log,
                    now=now,
                )
            self.assertEqual(res_f2, {})

    def test_idle_cold_read_claim_lock_coordination_and_silent_advise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_path = tmp / "scratch" / ".compact_guard_state.json"
            with mock.patch.object(cg.os, "open", side_effect=OSError("denied")):
                self.assertTrue(
                    cg._try_claim_idle_cold(
                        state_path, "cid", 1_700_000_123, now=1_700_000_400
                    )
                )
            self.assertTrue(
                cg._try_claim_idle_cold(state_path, "cid", 1_700_000_123, now=1_700_000_400)
            )
            claim = (
                state_path.parent
                / f".agy_idle_cold_{cg._account_switch_claim_prefix('cid')}_{1_700_000_123}.claim"
            )
            self.assertEqual(
                claim.name,
                f".agy_idle_cold_{cg._safe_conversation_id('cid')}_{1_700_000_123}.claim",
            )
            self.assertTrue(claim.is_file())
            claim_data = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(claim_data["owner"], "compact-guard")
            self.assertEqual(float(claim_data["ts"]), 1_700_000_123.0)
            self.assertFalse(
                cg._try_claim_idle_cold(state_path, "cid", 1_700_000_123, now=1_700_000_400)
            )

            old_claim = state_path.parent / ".agy_idle_cold_old_101.claim"
            old_claim.write_text("old", encoding="utf-8")
            os.utime(old_claim, (time.time() - 90_000, time.time() - 90_000))
            fresh_claim = state_path.parent / ".agy_idle_cold_fresh_202.claim"
            fresh_claim.write_text("fresh", encoding="utf-8")
            self.assertTrue(
                cg._try_claim_idle_cold(state_path, "other-cid", 1_700_000_999)
            )
            self.assertFalse(old_claim.exists())
            self.assertTrue(fresh_claim.exists())

            # Existing sibling claim prevents duplicate idle notice
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            cid = "1d1d1d1d-9999-9999-9999-999999999999"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            sibling_claim = scratch / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            sibling_claim.write_text("sibling-busy", encoding="utf-8")
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload,
                cfg=cfg_idle,
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            self.assertEqual(res, {})
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(state[cid]["idleColdReadLastAction"], "deduped_by_sibling")
            self.assertEqual(sibling_claim.read_text(encoding="utf-8"), "sibling-busy")
            self.assertEqual(cg.load_history(app_dir), [])

            # Silent advise (noticeStyle off, no toast) does not claim the sibling lock
            cid_s = "1d1d1d1d-0000-0000-0000-000000000000"
            app_dir_s, art_dir_s = create_mock_env(tmp, cid_s, 10_000, 240_000)
            insert_step_row(
                app_dir_s, cid_s, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_s = dict(payload, conversationId=cid_s, artifactDirectoryPath=str(art_dir_s))
            res_s = cg.evaluate_hook(
                payload_s,
                cfg=dict(cfg_idle, noticeStyle="off", desktopToast=False),
                app_data_dir=app_dir_s,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            self.assertEqual(res_s, {})
            silent_claim = (
                art_dir_s
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid_s)}_{int(last_llm)}.claim"
            )
            self.assertFalse(silent_claim.exists())
            state_s = json.loads(
                (art_dir_s / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_s[cid_s]["idleColdReadLastAction"], "silent_skipped")
            self.assertEqual(cg.load_history(app_dir_s), [])

    def test_idle_cold_read_notice_styles_and_toast_bilingual(self) -> None:
        metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 88.0,
            "compactionCount": 0,
        }
        base_cfg = dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=25)
        resolved = {"idleColdReadThreshold": cg.parse_threshold("35%", 512_000)}
        for mode in ("advise", "guard"):
            for at_handoff in (False, True):
                for lang in ("zh", "en"):
                    for style in ("card", "compact", "detailed", "off"):
                        cfg = dict(base_cfg, noticeStyle=style, idleColdReadMode=mode)
                        md = cg.build_idle_cold_read_notice(
                            "idle_handoff" if at_handoff else "idle_high",
                            metrics,
                            48.8,
                            lang,
                            cfg,
                            resolved,
                            idle_minutes=25,
                            mode=mode,
                            at_handoff=at_handoff,
                        )
                        if style == "off":
                            self.assertEqual(md, "")
                            continue
                        self.assertTrue(md)
                        self.assertIn("250.0k", md)
                        self.assertIn("512k", md)
                        if lang == "zh":
                            self.assertIn("已闲置 25 分钟", md)
                        else:
                            self.assertIn("idle 25m", md)
                        if at_handoff:
                            self.assertIn("handoff", md)
                        else:
                            self.assertIn("/compact", md)
                        if mode == "guard":
                            self.assertTrue(
                                "已暂停" in md or "已拦截" in md or "paused" in md.lower()
                            )
                        else:
                            self.assertNotIn("已暂停", md)
                            self.assertNotIn("已拦截", md)
                            self.assertNotIn("paused", md.lower())
        for lang in ("zh", "en"):
            title, body = cg.build_toast_content(
                "idle_high",
                metrics,
                48.8,
                lang,
                dict(base_cfg, idleColdReadMode="guard"),
                idle_minutes=25,
                mode="guard",
            )
            self.assertIn("Compact Guard", title)
            self.assertIn("25", title + body)
            self.assertIn("冷读保护" if lang == "zh" else "Idle Cold-Read Guard", title)
            self.assertIn("/compact", body)

    def test_history_ring_buffer_caps_sensitive_fields_summary_and_doctor_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            app_dir.mkdir(parents=True)
            actions = [
                "sweet_spot",
                "hard_ceiling",
                "cold_miss",
                "handoff",
                "hard_brake",
                "switch_blocked",
                "switch_advised",
                "idle_blocked",
                "idle_advised",
            ]
            for i in range(25):
                cg._record_history_event(
                    app_dir,
                    {
                        "ts": 1_700_000_000 + i,
                        "cidPrefix": "abcdef1234567890extra",
                        "action": actions[i % len(actions)],
                        "tier": "high",
                        "pct": 48.84,
                        "totalInput": 250_000,
                        "ctxCap": 512_000,
                        "cacheHitPct": 88.26,
                        "prompt": "SECRET PROMPT TEXT",
                        "title": "Private Conversation Title",
                        "path": "C:/private/secret.txt",
                    },
                )
            events = cg.load_history(app_dir)
            self.assertEqual(len(events), 20)
            self.assertEqual(events[0]["ts"], 1_700_000_024.0)
            self.assertEqual(events[-1]["ts"], 1_700_000_005.0)
            self.assertEqual(events[0]["cidPrefix"], "abcdef123456")
            allowed_keys = {
                "ts",
                "cidPrefix",
                "action",
                "tier",
                "pct",
                "totalInput",
                "ctxCap",
                "cacheHitPct",
            }
            for event in events:
                self.assertEqual(set(event.keys()), allowed_keys)
            self.assertEqual(events[0]["pct"], 48.8)
            self.assertEqual(events[0]["cacheHitPct"], 88.3)
            raw_text = (app_dir / ".compact_guard_history.json").read_text(encoding="utf-8")
            for leak in (
                "SECRET PROMPT TEXT",
                "Private Conversation Title",
                "private/secret",
                "prompt",
                "title",
                "path",
            ):
                self.assertNotIn(leak, raw_text)

            sample = [
                {"action": action}
                for action in (
                    "sweet_spot",
                    "hard_ceiling",
                    "hard_brake",
                    "handoff",
                    "cold_miss",
                    "switch_blocked",
                    "switch_advised",
                    "idle_blocked",
                    "idle_advised",
                    "unknown",
                )
            ]
            self.assertEqual(
                cg.summarize_history(sample),
                {
                    "totalEvents": 10,
                    "advisories": 3,
                    "coldReadsGuarded": 5,
                    "handoffs": 1,
                },
            )

            before = (app_dir / ".compact_guard_history.json").read_text(encoding="utf-8")
            log_path = tmp / "language_server.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            user_file = tmp / "missing-user.json"
            with mock.patch.object(cg, "detect_sibling_auto_compact", return_value=False):
                report = cg.build_doctor_report(
                    plugin_root=ROOT,
                    workspace_dir=tmp,
                    user_cfg_file=user_file,
                    app_data_dir=app_dir,
                    ls_log_path=log_path,
                    now=1_700_000_100.0,
                )
                self.assertEqual(len(report["recentHistory"]), 20)
                self.assertEqual(report["recentHistory"], events)
                self.assertEqual(report["historySummary"]["totalEvents"], 20)
                self.assertEqual(
                    (app_dir / ".compact_guard_history.json").read_text(encoding="utf-8"), before
                )
                self.assertIn("healthWarnings", report)
                self.assertEqual(report["healthWarnings"], [])

                empty_app = tmp / "empty-app"
                empty_app.mkdir()
                report2 = cg.build_doctor_report(
                    plugin_root=ROOT,
                    workspace_dir=tmp,
                    user_cfg_file=user_file,
                    app_data_dir=empty_app,
                    ls_log_path=log_path,
                    now=1_700_000_100.0,
                )
                self.assertEqual(report2["recentHistory"], [])
                self.assertEqual(
                    report2["historySummary"],
                    {"totalEvents": 0, "advisories": 0, "coldReadsGuarded": 0, "handoffs": 0},
                )
                self.assertFalse((empty_app / ".compact_guard_history.json").exists())

    def test_compute_health_warnings_detects_misconfigs(self) -> None:
        self.assertEqual(cg.compute_health_warnings(dict(cg.DEFAULT_CONFIG)), [])
        self.assertEqual(
            cg.compute_health_warnings(
                dict(cg.DEFAULT_CONFIG, accountSwitchGuard="off"), ls_log_found=False
            ),
            [],
        )

        def codes(cfg: dict, **kwargs: object) -> set[str]:
            warnings = cg.compute_health_warnings(cfg, **kwargs)
            for warning in warnings:
                self.assertEqual(set(warning.keys()), {"code", "severity", "en", "zh"})
                self.assertIn(warning["severity"], ("warn", "info"))
                self.assertTrue(warning["en"])
                self.assertTrue(warning["zh"])
            return {warning["code"] for warning in warnings}

        self.assertEqual(
            codes(dict(cg.DEFAULT_CONFIG, resetBelow="50%")), {"reset_above_sweet"}
        )
        self.assertEqual(
            codes(dict(cg.DEFAULT_CONFIG, sweetSpot="65%")), {"sweet_above_hard"}
        )
        self.assertEqual(
            codes(dict(cg.DEFAULT_CONFIG, accountSwitchThreshold="70%")),
            {"switch_above_hard"},
        )
        self.assertEqual(
            codes(dict(cg.DEFAULT_CONFIG), ls_log_found=False), {"ls_log_missing"}
        )
        self.assertEqual(
            codes(dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=15, idleColdReadMode="off")),
            {"idle_mode_off_with_minutes"},
        )
        self.assertEqual(
            codes(
                dict(
                    cg.DEFAULT_CONFIG,
                    idleColdReadMinutes=15,
                    idleColdReadMode="advise",
                    idleColdReadThreshold="off",
                )
            ),
            {"idle_threshold_off_with_minutes"},
        )
        self.assertEqual(
            codes(
                dict(
                    cg.DEFAULT_CONFIG,
                    idleColdReadMinutes=15,
                    idleColdReadMode="off",
                    idleColdReadThreshold="off",
                )
            ),
            {"idle_mode_off_with_minutes"},
        )
        self.assertEqual(
            codes(
                dict(cg.DEFAULT_CONFIG, sweetSpot="70%", hardCeiling="60%"),
                ctx_cap=200_000,
            ),
            {"sweet_above_hard"},
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_user = tmp / "bad-user.json"
            bad_user.write_text(json.dumps({"resetBelow": "60%"}), encoding="utf-8")
            log_path = tmp / "language_server.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            app_dir = tmp / "app"
            app_dir.mkdir()
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=tmp,
                user_cfg_file=bad_user,
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=1_700_000_100.0,
            )
            self.assertIn(
                "reset_above_sweet",
                {warning["code"] for warning in report["healthWarnings"]},
            )


    def test_resend_after_account_switch_block_skips_idle_and_hard_brake(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = last_llm + 25 * 60.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 4), encoding="utf-8")
            cid = "aa111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续排查问题",
            }
            cfg = dict(
                cg.DEFAULT_CONFIG,
                hardBrake=True,
                hardBrakeAt="40%",
                idleColdReadMinutes=15,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            res1 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=log_path, now=now
            )
            self.assertEqual(res1.get("terminationBehavior"), "terminate")
            md1 = res1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("换号冷读保护", md1)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            self.assertTrue(conv["hardBrakeUsed"])
            self.assertEqual(conv["idleColdReadHandledLastCallTs"], last_llm)
            idle_claim = (
                art_dir
                / "scratch"
                / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            )
            self.assertTrue(idle_claim.is_file())

            res2 = cg.evaluate_hook(
                payload,
                cfg=cfg,
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=log_path,
                now=now + 10,
            )
            self.assertNotIn("terminationBehavior", res2)
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)
            self.assertNotIn("硬刹车", md2)
            self.assertNotIn("闲置冷读", md2)
            self.assertNotIn("换号冷读", md2)

            # Idle cold-read guard block at >= hardBrakeAt also marks hardBrakeUsed.
            cid2 = "aa111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            missing_log = tmp / "missing-ls.log"
            res_i1 = cg.evaluate_hook(
                payload2, cfg=cfg, app_data_dir=app_dir2, ls_log_path=missing_log, now=now
            )
            self.assertEqual(res_i1.get("terminationBehavior"), "terminate")
            md_i1 = res_i1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("闲置冷读保护", md_i1)
            state_i1 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertTrue(state_i1[cid2]["hardBrakeUsed"])
            res_i2 = cg.evaluate_hook(
                payload2, cfg=cfg, app_data_dir=app_dir2, ls_log_path=missing_log, now=now + 5
            )
            self.assertNotIn("terminationBehavior", res_i2)
            md_i2 = res_i2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md_i2)
            self.assertNotIn("硬刹车", md_i2)
            self.assertNotIn("闲置冷读", md_i2)

    def test_hard_brake_fails_open_when_persist_state_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "bb111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 360_000)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续执行",
            }
            sent: list[tuple[str, str]] = []
            cfg = dict(cg.DEFAULT_CONFIG, hardBrake=True, hardBrakeAt="70%", desktopToast=True)
            with mock.patch.object(cg, "_persist_state", return_value=False):
                res = cg.evaluate_hook(
                    payload,
                    cfg=cfg,
                    app_data_dir=app_dir,
                    toast_sender=lambda t, b: sent.append((t, b)),
                    ls_log_path=tmp / "missing.log",
                    now=1_700_000_999.0,
                )
            self.assertEqual(res, {})
            self.assertEqual(sent, [])
            self.assertEqual(cg.load_history(app_dir), [])
            with mock.patch.object(cg, "_save_state", side_effect=OSError("disk full")):
                res2 = cg.evaluate_hook(
                    payload,
                    cfg=cfg,
                    app_data_dir=app_dir,
                    toast_sender=lambda t, b: sent.append((t, b)),
                    ls_log_path=tmp / "missing.log",
                    now=1_700_001_000.0,
                )
            self.assertEqual(res2, {})
            self.assertEqual(sent, [])
            self.assertEqual(cg.load_history(app_dir), [])

    def test_idle_cold_read_respects_deduplicate_with_auto_compact_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            missing_log = tmp / "missing.log"
            cid = "cc111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            existing_claim = (
                scratch
                / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
            )
            existing_claim.write_text("sibling-busy", encoding="utf-8")
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "idle_advised",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cfg_idle, deduplicateWithAutoCompact=False),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("闲置冷读提醒", md)
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["idleColdReadLastAction"], "idle_advised")
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(existing_claim.read_text(encoding="utf-8"), "sibling-busy")

    def test_advise_guard_does_not_bypass_hard_brake_on_turn_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 6), encoding="utf-8")
            cid = "ad111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            sent: list[tuple[str, str]] = []
            cfg = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="advise",
                hardBrake=True,
                hardBrakeAt="40%",
                desktopToast=True,
            )
            res = cg.evaluate_hook(
                payload,
                cfg=cfg,
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            step = res["injectSteps"][0]
            self.assertIn("errorMessage", step)
            self.assertIn("硬刹车", step["errorMessage"]["userMessage"])
            self.assertEqual(len(sent), 1)
            self.assertIn("硬刹车", sent[0][0])
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchLastAction"], "advised")
            self.assertEqual(state[cid]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertTrue(state[cid]["hardBrakeUsed"])
            res2 = cg.evaluate_hook(
                payload,
                cfg=cfg,
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=log_path,
                now=now + 10,
            )
            self.assertNotIn("terminationBehavior", res2)
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)
            self.assertNotIn("换号冷读", md2)
            self.assertNotIn("硬刹车", md2)

            # Idle advise mode also defers to hardBrake on turn 1.
            cid2 = "ad111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
                hardBrake=True,
                hardBrakeAt="40%",
            )
            res_i1 = cg.evaluate_hook(
                payload2,
                cfg=cfg_idle,
                app_data_dir=app_dir2,
                ls_log_path=tmp / "missing.log",
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res_i1.get("terminationBehavior"), "terminate")
            self.assertIn(
                "硬刹车",
                res_i1["injectSteps"][0]["errorMessage"]["userMessage"],
            )
            state2 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["idleColdReadLastAction"], "idle_advised")
            self.assertEqual(state2[cid2]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertTrue(state2[cid2]["hardBrakeUsed"])
            res_i2 = cg.evaluate_hook(
                payload2,
                cfg=cfg_idle,
                app_data_dir=app_dir2,
                ls_log_path=tmp / "missing.log",
                now=last_llm + 25 * 60.0 + 5,
            )
            self.assertNotIn("terminationBehavior", res_i2)
            md_i2 = res_i2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertNotIn("硬刹车", md_i2)
            self.assertNotIn("闲置冷读", md_i2)

    def test_account_switch_tier_floor_below_account_switch_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 8), encoding="utf-8")
            cid = "af111111-1111-1111-1111-111111111111"
            # 330k = 64.5%: above hardCeiling 62% (~317k) but below accountSwitchThreshold 70% (~358k)
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 320_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 320_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchThreshold="70%",
                hardCeiling="62%",
            )
            res = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=log_path, now=now
            )
            self.assertNotIn("terminationBehavior", res)
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!NOTE]"))
            self.assertIn("换号冷读提醒", md)
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchLastTier"], "low")
            self.assertEqual(state[cid]["accountSwitchLastAction"], "advised")


    def test_silent_advise_records_silent_skipped_and_does_not_poison_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 4), encoding="utf-8")
            payload_base = {
                "invocationNum": 0,
                "lastUserInput": "继续",
            }
            cfg_silent = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="advise",
                noticeStyle="off",
                desktopToast=False,
                idleColdReadMinutes=0,
            )

            cid = "ba111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = dict(
                payload_base, conversationId=cid, artifactDirectoryPath=str(art_dir)
            )
            res = cg.evaluate_hook(
                payload, cfg=cfg_silent, app_data_dir=app_dir, ls_log_path=log_path, now=now
            )
            self.assertEqual(res, {})
            scratch = art_dir / "scratch"
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            self.assertEqual(conv["accountSwitchLastAction"], "silent_skipped")
            self.assertEqual(conv["accountSwitchHandledTs"], switch_ts)
            self.assertNotIn("lastNotifiedAt", conv)
            self.assertNotIn("lastNotifiedTier", conv)
            self.assertNotIn("idleColdReadHandledLastCallTs", conv)
            self.assertEqual(list(scratch.glob(".agy_*claim")), [])
            self.assertEqual(cg.load_history(app_dir), [])

            # Sibling silent_skipped action must not count as handled.
            cid2 = "ba111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "accountSwitchHandledTs": switch_ts,
                            "accountSwitchLastAction": "silent_skipped",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload2 = dict(
                payload_base, conversationId=cid2, artifactDirectoryPath=str(art_dir2)
            )
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cfg_silent, noticeStyle="card"),
                app_data_dir=app_dir2,
                ls_log_path=log_path,
                now=now,
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("换号冷读提醒", md2)
            state2 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["accountSwitchLastAction"], "advised")

            # Sibling advised action does count as handled and dedups.
            cid3 = "ba111111-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 10_000, 240_000)
            insert_step_row(
                app_dir3, cid3, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch3 = art_dir3 / "scratch"
            scratch3.mkdir(parents=True, exist_ok=True)
            (scratch3 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid3: {
                            "accountSwitchHandledTs": switch_ts,
                            "accountSwitchLastAction": "advised",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload3 = dict(
                payload_base, conversationId=cid3, artifactDirectoryPath=str(art_dir3)
            )
            res3 = cg.evaluate_hook(
                payload3,
                cfg=dict(cfg_silent, noticeStyle="card"),
                app_data_dir=app_dir3,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res3, {})
            state3 = json.loads(
                (scratch3 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state3[cid3]["accountSwitchLastAction"], "deduped_by_sibling")

        with tempfile.TemporaryDirectory() as td_idle:
            tmp = Path(td_idle)
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            cid4 = "ba111111-4444-4444-4444-444444444444"
            app_dir4, art_dir4 = create_mock_env(tmp, cid4, 10_000, 240_000)
            insert_step_row(
                app_dir4, cid4, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload4 = {
                "conversationId": cid4,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir4),
                "lastUserInput": "继续",
            }
            cfg_idle_silent = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                noticeStyle="off",
                desktopToast=False,
            )
            res4 = cg.evaluate_hook(
                payload4,
                cfg=cfg_idle_silent,
                app_data_dir=app_dir4,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            self.assertEqual(res4, {})
            scratch4 = art_dir4 / "scratch"
            state4 = json.loads(
                (scratch4 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state4[cid4]["idleColdReadLastAction"], "silent_skipped")
            self.assertEqual(state4[cid4]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertNotIn("lastNotifiedAt", state4[cid4])
            self.assertEqual(list(scratch4.glob(".agy_*claim")), [])
            self.assertEqual(cg.load_history(app_dir4), [])

    def test_claim_rollback_on_persist_failure_and_shared_claim_dir_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_data = tmp / "app"
            brain_cid = tmp / "brain" / "cid" / "scratch"
            brain_cid.mkdir(parents=True)
            scratch_state = brain_cid / ".compact_guard_state.json"
            self.assertEqual(
                cg._shared_claim_dir(scratch_state, app_data, "cid"), brain_cid
            )
            fallback_state = app_data / ".compact_guard_state_cid.json"
            self.assertEqual(
                cg._shared_claim_dir(fallback_state, app_data, "cid"),
                app_data / ".agy_claims",
            )
            plugin_state = app_data / "compact_guard_state.json"
            self.assertEqual(
                cg._shared_claim_dir(plugin_state, app_data, "cid"),
                app_data / ".agy_claims",
            )

            # No artifactDirectoryPath -> claims go to app_data_dir/.agy_claims
            last_llm = 1_700_000_000
            cid = "ca111111-1111-1111-1111-111111111111"
            app_dir, _ = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload,
                cfg=cfg_idle,
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=last_llm + 25 * 60.0,
            )
            self.assertIn(
                "闲置冷读提醒",
                res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            shared_claims = app_dir / ".agy_claims"
            self.assertTrue(
                (
                    shared_claims
                    / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
                ).is_file()
            )
            self.assertTrue(
                (app_dir / f".compact_guard_state_{cg._safe_conversation_id(cid)}.json").is_file()
            )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 4), encoding="utf-8")
            cid = "ca111111-2222-2222-2222-222222222222"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_ac = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="advise",
                idleColdReadMinutes=0,
                idleColdReadMode="off",
            )
            scratch = art_dir / "scratch"
            with mock.patch.object(cg, "_persist_state", return_value=False):
                res_ac = cg.evaluate_hook(
                    payload, cfg=cfg_ac, app_data_dir=app_dir, ls_log_path=log_path, now=now
                )
            self.assertEqual(res_ac, {})
            self.assertEqual(list(scratch.glob(".agy_*claim")), [])
            self.assertFalse((scratch / ".compact_guard_state.json").exists())
            self.assertFalse((app_dir / ".agy_claims").exists())

            cid2 = "ca111111-3333-3333-3333-333333333333"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            scratch2 = art_dir2 / "scratch"
            with mock.patch.object(cg, "_persist_state", return_value=False):
                res_idle = cg.evaluate_hook(
                    payload2,
                    cfg=cfg_idle,
                    app_data_dir=app_dir2,
                    ls_log_path=tmp / "missing.log",
                    now=last_llm + 25 * 60.0,
                )
            self.assertEqual(res_idle, {})
            self.assertEqual(list(scratch2.glob(".agy_*claim")), [])
            self.assertFalse((scratch2 / ".compact_guard_state.json").exists())

    def test_idle_sibling_dedup_beyond_24h_and_dual_path_sibling_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            now = last_llm + 30 * 3600.0
            cid = "da111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "idle_advised",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload,
                cfg=cfg_idle,
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            self.assertEqual(res, {})
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["idleColdReadLastAction"], "deduped_by_sibling")
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(list(scratch.glob(".agy_*claim")), [])
            self.assertEqual(cg.load_history(app_dir), [])

            # No artifactDirectoryPath: sibling state found at app_data_dir/auto_compact_state.json
            cid2 = "da111111-2222-2222-2222-222222222222"
            app_dir2, _ = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            (app_dir2 / "auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "idle_advised",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload2 = {
                "conversationId": cid2,
                "invocationNum": 0,
                "lastUserInput": "继续",
            }
            res2 = cg.evaluate_hook(
                payload2,
                cfg=cfg_idle,
                app_data_dir=app_dir2,
                ls_log_path=tmp / "missing.log",
                now=now,
            )
            self.assertEqual(res2, {})
            state2_path = app_dir2 / f".compact_guard_state_{cg._safe_conversation_id(cid2)}.json"
            state2 = json.loads(state2_path.read_text(encoding="utf-8"))
            self.assertEqual(state2[cid2]["idleColdReadLastAction"], "deduped_by_sibling")

            # Direct dual-path probe order and dot-prefixed fallback
            probe_root = tmp / "probe"
            probe_scratch = probe_root / "scratch"
            probe_scratch.mkdir(parents=True)
            state_path = probe_scratch / ".compact_guard_state.json"
            probe_app = probe_root / "app"
            probe_app.mkdir()
            (probe_app / "auto_compact_state.json").write_text(
                json.dumps({"cid": {"idleColdReadHandledLastCallTs": 111}}),
                encoding="utf-8",
            )
            entry = cg._load_sibling_auto_compact_conv(
                state_path, "cid", app_data_dir=probe_app
            )
            self.assertEqual(entry["idleColdReadHandledLastCallTs"], 111)
            (probe_app / "auto_compact_state.json").unlink()
            (probe_app / ".auto_compact_state.json").write_text(
                json.dumps({"cid": {"idleColdReadHandledLastCallTs": 222}}),
                encoding="utf-8",
            )
            entry2 = cg._load_sibling_auto_compact_conv(
                state_path, "cid", app_data_dir=probe_app
            )
            self.assertEqual(entry2["idleColdReadHandledLastCallTs"], 222)
            (probe_scratch / ".auto_compact_state.json").write_text(
                json.dumps({"cid": {"idleColdReadHandledLastCallTs": 333}}),
                encoding="utf-8",
            )
            entry3 = cg._load_sibling_auto_compact_conv(
                state_path, "cid", app_data_dir=probe_app
            )
            self.assertEqual(entry3["idleColdReadHandledLastCallTs"], 333)

    def test_file_lock_and_history_concurrency_non_finite_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            lock_target = tmp / "target.json"
            with cg._FileLock(lock_target, timeout=0.5, stale_after=10.0) as lk:
                self.assertTrue(lk._acquired)
                self.assertTrue(lk.lock_path.is_file())
                second = cg._FileLock(lock_target, timeout=0.05, stale_after=10.0)
                self.assertFalse(second.acquire())
                second.release()
            self.assertFalse(lock_target.with_name("target.json.lock").exists())

            stale_lock = tmp / "stale.lock"
            stale_lock.write_text("old", encoding="utf-8")
            old_ts = time.time() - 60.0
            os.utime(stale_lock, (old_ts, old_ts))
            takeover = cg._FileLock(lock_target, timeout=0.3, stale_after=1.0)
            self.assertTrue(takeover.acquire())
            takeover.release()
            self.assertFalse(lock_target.with_name("target.json.lock").exists())

            hist_root = tmp / "history"
            hist_root.mkdir()
            before = time.time()
            cg._record_history_event(
                hist_root,
                {
                    "ts": float("nan"),
                    "pct": float("inf"),
                    "cacheHitPct": float("-inf"),
                    "totalInput": float("nan"),
                    "ctxCap": float("inf"),
                    "idleMinutes": float("inf"),
                    "action": "sweet_spot",
                    "tier": "sweet_spot",
                    "cidPrefix": "badfinite",
                },
            )
            hist_file = hist_root / ".compact_guard_history.json"
            raw = hist_file.read_text(encoding="utf-8")
            self.assertNotIn("NaN", raw)
            self.assertNotIn("Infinity", raw)
            events = cg.load_history(hist_root)
            self.assertEqual(len(events), 1)
            ev = events[0]
            self.assertGreaterEqual(ev["ts"], before - 1.0)
            self.assertLessEqual(ev["ts"], time.time() + 1.0)
            self.assertEqual(ev["pct"], 0.0)
            self.assertIsNone(ev["cacheHitPct"])
            self.assertEqual(ev["totalInput"], 0)
            self.assertEqual(ev["ctxCap"], cg.DEFAULT_CTX_CAP)
            self.assertEqual(ev["idleMinutes"], 0.0)
            self.assertTrue(math.isfinite(ev["ts"]))

            conc_root = tmp / "concurrent"
            conc_root.mkdir()
            errors: list[BaseException] = []

            def worker(tid: int) -> None:
                try:
                    for j in range(4):
                        cg._record_history_event(
                            conc_root,
                            {
                                "ts": 1_700_000_000 + tid * 10 + j,
                                "action": "sweet_spot",
                                "tier": "sweet_spot",
                                "pct": 50.0,
                                "totalInput": 250_000,
                                "ctxCap": 512_000,
                                "cacheHitPct": 80.0,
                                "cidPrefix": f"t{tid}-{j}",
                            },
                            max_entries=100,
                        )
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
            self.assertEqual(errors, [])
            conc_hist = conc_root / ".compact_guard_history.json"
            stored = json.loads(conc_hist.read_text(encoding="utf-8"))
            self.assertEqual(len(stored), 21)
            stored_ts = {e["ts"] for e in stored}
            self.assertEqual(len(stored_ts), 21)
            self.assertEqual(len(cg.load_history(conc_root)), 20)
            self.assertNotIn("NaN", conc_hist.read_text(encoding="utf-8"))
            self.assertEqual(list(conc_root.glob("*.lock")), [])

    def test_cold_miss_suppressed_once_after_idle_cold_read_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            missing_log = tmp / "missing.log"
            cid = "ea111111-1111-1111-1111-111111111111"
            # 190k / 512k = 37.1%: above idle 35% and coldMissMinTokens 180k, below sweetSpot 48%
            app_dir, art_dir = create_mock_env(tmp, cid, 180_000, 10_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 180_000, 10_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res1 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=missing_log, now=now
            )
            md1 = res1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("闲置冷读提醒", md1)
            scratch = art_dir / "scratch"
            state1 = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state1[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertNotIn("idleColdReadColdMissSuppressedTs", state1[cid])

            res2 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=missing_log, now=now + 5
            )
            self.assertEqual(res2, {})
            state2 = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid]["idleColdReadColdMissSuppressedTs"], last_llm)

            res3 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=missing_log, now=now + 10
            )
            md3 = res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("冷缓存提醒", md3)
            state3 = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("cold_miss", state3[cid]["notified"])

            # Sibling idle handled timestamp also suppresses first cold_miss once
            cid2 = "ea111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 180_000, 10_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 180_000, 10_000)
            )
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "idle_advised",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            cfg_no_idle = dict(cfg, idleColdReadMinutes=0, idleColdReadMode="off")
            res_s1 = cg.evaluate_hook(
                payload2,
                cfg=cfg_no_idle,
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res_s1, {})
            state_s1 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_s1[cid2]["idleColdReadColdMissSuppressedTs"], last_llm)
            res_s2 = cg.evaluate_hook(
                payload2,
                cfg=cfg_no_idle,
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now + 5,
            )
            md_s2 = res_s2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("冷缓存提醒", md_s2)


    def test_detect_latest_account_switch_canonical_cache_and_future_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_ts = 1_700_000_000
            log_path = tmp / "language_server.log"
            log_path.write_text(
                format_glog_auth_line(base_ts, 9, frac="123456789"), encoding="utf-8"
            )
            cache_path = tmp / "cache.json"
            now = base_ts + 60.0
            expected = round(base_ts + 0.123456789, 6)
            res = cg.detect_latest_account_switch(
                log_path=log_path, now=now, cache_path=cache_path
            )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res["attempt"], 9)
            self.assertAlmostEqual(float(res["timestamp"]), expected, places=6)
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            st = log_path.stat()
            self.assertEqual(cached["logPath"], str(log_path))
            self.assertEqual(cached["logSize"], st.st_size)
            self.assertEqual(cached["logMtimeNs"], int(st.st_mtime_ns))
            self.assertEqual(cached["lastScannedAt"], int(now))
            self.assertEqual(cached["timestamp"], res["timestamp"])

            with mock.patch.object(
                cg,
                "_iter_auth_login_matches",
                side_effect=AssertionError("cache fast path must skip scanning"),
            ):
                res_fast = cg.detect_latest_account_switch(
                    log_path=log_path, now=now + 10, cache_path=cache_path
                )
            self.assertIsNotNone(res_fast)
            assert res_fast is not None
            self.assertTrue(res_fast.get("fromCache"))
            self.assertEqual(res_fast["timestamp"], res["timestamp"])

            # mtime bound: a line far newer than file mtime must not be accepted
            leap_ts = datetime(2024, 2, 29, 12, 0, 0).timestamp()
            bound_log = tmp / "bound.log"
            bound_log.write_text(format_glog_auth_line(leap_ts, 2), encoding="utf-8")
            old_mtime = leap_ts - 1000.0
            os.utime(bound_log, (old_mtime, old_mtime))
            self.assertIsNone(
                cg.detect_latest_account_switch(
                    log_path=bound_log, now=leap_ts, write_cache=False
                )
            )

            # +300s tolerance accepts near-future lines; +400s resolves to previous year
            tol_ts = 1_700_000_000
            c_tol = list(
                cg._iter_auth_login_matches(
                    format_glog_auth_line(tol_ts + 250, 1), tol_ts
                )
            )
            self.assertEqual(len(c_tol), 1)
            self.assertEqual(c_tol[0][0], round(tol_ts + 250, 6))
            c_far = list(
                cg._iter_auth_login_matches(
                    format_glog_auth_line(tol_ts + 400, 1), tol_ts
                )
            )
            self.assertEqual(len(c_far), 1)
            self.assertEqual(
                datetime.fromtimestamp(c_far[0][0]).year,
                datetime.fromtimestamp(tol_ts).year - 1,
            )

            # +22h same-day future line resolves to previous year, not tomorrow
            line_ts = datetime(2024, 6, 15, 12, 0, 0).timestamp()
            text_line = format_glog_auth_line(line_ts, 3)
            far_cands = list(cg._iter_auth_login_matches(text_line, line_ts - 22 * 3600))
            self.assertEqual(len(far_cands), 1)
            far_dt = datetime.fromtimestamp(far_cands[0][0])
            self.assertEqual(far_dt.year, 2023)
            self.assertEqual(
                (far_dt.month, far_dt.day, far_dt.hour, far_dt.minute, far_dt.second),
                (6, 15, 12, 0, 0),
            )

            # DST fold: both fold interpretations are attempted and the later one wins
            real_dt = datetime

            class FoldDateTime(real_dt):
                @classmethod
                def fromtimestamp(cls, ts):
                    return real_dt.fromtimestamp(ts)

                def timestamp(self):
                    base = real_dt(
                        self.year, self.month, self.day, self.hour, self.minute, self.second
                    ).timestamp()
                    return base + (3600.0 if self.fold == 1 else 0.0)

            fold_base = real_dt(2024, 11, 3, 1, 30, 0).timestamp()
            fold_line = (
                "I1103 01:30:00 fake.go:42] [auth-login] attempt=5 done\n"
            )
            with mock.patch("datetime.datetime", FoldDateTime):
                folds = list(cg._iter_auth_login_matches(fold_line, fold_base + 3600))
            self.assertEqual(len(folds), 1)
            self.assertEqual(folds[0][0], round(fold_base + 3600, 6))
            self.assertEqual(folds[0][1], 5)

            # Cache fallback is disabled whenever an explicit log override is present
            cid = "fc111111-1111-1111-1111-111111111111"
            last_llm = 1_700_000_000
            app_dir, art_dir = create_mock_env(tmp / "override_env", cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            override_log = tmp / "override.log"
            override_log.write_text("ordinary\n", encoding="utf-8")
            seen_calls: list[tuple[Any, Any, Any]] = []

            def fake_detect(log_path_arg=None, *, now=None, cache_path=None, write_cache=True):
                seen_calls.append((log_path_arg, cache_path, write_cache))
                return None

            with mock.patch.object(cg, "detect_latest_account_switch", side_effect=fake_detect):
                with mock.patch.dict(
                    os.environ, {"COMPACT_GUARD_LS_LOG_PATH": ""}, clear=False
                ):
                    cg.evaluate_hook(
                        payload,
                        cfg=dict(cg.DEFAULT_CONFIG),
                        app_data_dir=app_dir,
                        ls_log_path=override_log,
                        now=last_llm + 400,
                    )
                self.assertIsNone(seen_calls[-1][1])
                with mock.patch.dict(
                    os.environ,
                    {"COMPACT_GUARD_LS_LOG_PATH": str(override_log)},
                    clear=False,
                ):
                    cg.evaluate_hook(
                        payload,
                        cfg=dict(cg.DEFAULT_CONFIG),
                        app_data_dir=app_dir,
                        now=last_llm + 400,
                    )
                self.assertIsNone(seen_calls[-1][1])
                self.assertEqual(Path(seen_calls[-1][0]), override_log)
                with mock.patch.dict(
                    os.environ, {"COMPACT_GUARD_LS_LOG_PATH": ""}, clear=False
                ):
                    cg.evaluate_hook(
                        payload,
                        cfg=dict(cg.DEFAULT_CONFIG),
                        app_data_dir=app_dir,
                        now=last_llm + 400,
                    )
                self.assertEqual(
                    seen_calls[-1][1], app_dir / ".agy_last_account_switch.json"
                )
                with mock.patch.dict(
                    os.environ, {"COMPACT_GUARD_LS_LOG_PATH": ""}, clear=False
                ):
                    cg.build_doctor_report(
                        plugin_root=ROOT,
                        workspace_dir=tmp,
                        user_cfg_file=tmp / "none.json",
                        app_data_dir=app_dir,
                        ls_log_path=override_log,
                        now=last_llm + 400,
                    )
                self.assertIsNone(seen_calls[-1][1])
                self.assertIs(seen_calls[-1][2], False)

    def test_detect_sibling_auto_compact_own_enabled_and_global_host_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            (fake_home / ".gemini" / "config" / "plugins").mkdir(parents=True)
            ws = tmp / "ws"
            ws.mkdir()
            base = tmp / "plugins"
            cg_dir = base / "compact-guard"
            cg_dir.mkdir(parents=True)
            sib = base / "auto-compact"
            sib.mkdir(parents=True)
            (sib / "plugin.json").write_text(
                json.dumps({"name": "auto-compact"}), encoding="utf-8"
            )
            with mock.patch.object(Path, "home", return_value=fake_home):
                with mock.patch.dict(
                    os.environ,
                    {"AUTO_COMPACT_ENABLED": "", "PLUGIN_ROOT": ""},
                    clear=False,
                ):
                    self.assertTrue(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )
                    with mock.patch.dict(
                        os.environ, {"AUTO_COMPACT_ENABLED": "false"}, clear=False
                    ):
                        self.assertFalse(
                            cg.detect_sibling_auto_compact(
                                plugin_root=cg_dir, workspace_dir=ws
                            )
                        )
                    with mock.patch.dict(
                        os.environ, {"AUTO_COMPACT_ENABLED": "true"}, clear=False
                    ):
                        self.assertTrue(
                            cg.detect_sibling_auto_compact(
                                plugin_root=cg_dir, workspace_dir=ws
                            )
                        )

                    # sibling own config.json enabled=false
                    (sib / "config.json").write_text(
                        json.dumps({"enabled": False}), encoding="utf-8"
                    )
                    self.assertFalse(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )
                    (sib / "config.json").write_text(
                        json.dumps({"enabled": True}), encoding="utf-8"
                    )
                    self.assertTrue(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )

                    # workspace layer auto-compact.json overrides sibling own config
                    ws_agents = ws / ".agents"
                    ws_agents.mkdir()
                    (ws_agents / "auto-compact.json").write_text(
                        json.dumps({"enabled": False}), encoding="utf-8"
                    )
                    self.assertFalse(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )
                    (ws_agents / "auto-compact.json").write_text(
                        json.dumps({"enabled": True}), encoding="utf-8"
                    )
                    self.assertTrue(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )

                    # global user layer auto-compact.json overrides workspace
                    home_cfg_dir = fake_home / ".gemini" / "config"
                    (home_cfg_dir / "auto-compact.json").write_text(
                        json.dumps({"enabled": False}), encoding="utf-8"
                    )
                    self.assertFalse(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )
                    (home_cfg_dir / "auto-compact.json").write_text(
                        json.dumps({"enabled": True}), encoding="utf-8"
                    )
                    self.assertTrue(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )

                    # global host config disables auto-compact while local folder exists
                    host_cfg = home_cfg_dir / "config.json"
                    host_cfg.write_text(
                        json.dumps(
                            {"plugins": {"auto-compact": {"enabled": False}}}
                        ),
                        encoding="utf-8",
                    )
                    self.assertFalse(
                        cg.detect_sibling_auto_compact(
                            plugin_root=cg_dir, workspace_dir=ws
                        )
                    )

    def test_thresholds_by_model_case_insensitive_merge_and_lower_layer_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "compact-guard.json").write_text(
                json.dumps(
                    {
                        "thresholdsByModel": {
                            "Claude": {"sweetSpot": "50%", "hardCeiling": "65%"}
                        }
                    }
                ),
                encoding="utf-8",
            )
            ufile = tmp / "user.json"
            ufile.write_text(
                json.dumps(
                    {
                        "thresholdsByModel": {
                            "claude": {"hardCeiling": "60%"},
                            "Gemini": {"sweetSpot": "45%"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            loaded = cg.load_config(
                plugin_root=ROOT, workspace_dir=ws, user_cfg_file=ufile
            )
            by_model = loaded["thresholdsByModel"]
            claude_keys = [k for k in by_model if k.lower() == "claude"]
            self.assertEqual(len(claude_keys), 1)
            self.assertEqual(
                by_model[claude_keys[0]],
                {"sweetSpot": "50%", "hardCeiling": "60%"},
            )
            self.assertEqual(by_model["Gemini"], {"sweetSpot": "45%"})

            cfg_merge: Dict[str, Any] = {
                "thresholdsByModel": {"Claude": {"sweetSpot": "50%"}}
            }
            cg._merge_dict_with_legacy(
                cfg_merge, {"thresholdsByModel": {"claude": None}}
            )
            self.assertEqual(cfg_merge["thresholdsByModel"], {})

            plugin_dir = tmp / "plugin"
            plugin_dir.mkdir()
            (plugin_dir / "config.json").write_text(
                json.dumps(
                    {"thresholdsByModel": {"Gemini": {"sweetSpot": "52%"}}}
                ),
                encoding="utf-8",
            )
            keys = cg.collect_lower_layer_model_keys(cwd=ws, plugin_root=plugin_dir)
            lowered = [k.lower() for k in keys]
            self.assertIn("gemini", lowered)
            self.assertIn("claude", lowered)
            self.assertEqual(len(lowered), len(set(lowered)))
            # User-layer key present in ufile must not be collected
            (ws / ".agents" / "compact-guard.json").write_text(
                json.dumps({"thresholdsByModel": {"claude": {"sweetSpot": "50%"}}}),
                encoding="utf-8",
            )
            keys2 = cg.collect_lower_layer_model_keys(cwd=ws, plugin_root=plugin_dir)
            self.assertEqual([k.lower() for k in keys2], ["gemini", "claude"])

            # ensure user-layer-only model key is not included
            user_only_dir = tmp / "useronly"
            user_only_dir.mkdir()
            ufile2 = user_only_dir / "user.json"
            ufile2.write_text(
                json.dumps(
                    {"thresholdsByModel": {"secret-model": {"sweetSpot": "40%"}}}
                ),
                encoding="utf-8",
            )
            # collect_lower_layer_model_keys intentionally does not take user_cfg_file
            keys3 = cg.collect_lower_layer_model_keys(
                cwd=user_only_dir, plugin_root=plugin_dir
            )
            self.assertEqual(keys3, ["Gemini"])

    def test_env_and_config_coercion_hardening(self) -> None:
        self.assertIsNone(cg._coerce_integer_value(True))
        self.assertIsNone(cg._coerce_integer_value(False))
        self.assertIsNone(cg._coerce_integer_value(None))
        self.assertIsNone(cg._coerce_integer_value(float("nan")))
        self.assertIsNone(cg._coerce_integer_value(float("inf")))
        self.assertIsNone(cg._coerce_integer_value(5.5))
        self.assertIsNone(cg._coerce_integer_value("5.5"))
        self.assertIsNone(cg._coerce_integer_value("nan"))
        self.assertEqual(cg._coerce_integer_value(5), 5)
        self.assertEqual(cg._coerce_integer_value(5.0), 5)
        self.assertEqual(cg._coerce_integer_value("5.0"), 5)

        self.assertEqual(cg._coerce_idle_cold_read_minutes(25), 25)
        self.assertEqual(cg._coerce_idle_cold_read_minutes("25.0"), 25)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(14.6), 15)
        self.assertEqual(cg._coerce_idle_cold_read_minutes("off"), 0)
        self.assertEqual(cg._coerce_idle_cold_read_minutes("off", 10), 0)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(True, 7), 7)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(None, 7), 7)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(float("nan"), 7), 7)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(-5, 7), 0)
        self.assertEqual(cg._coerce_idle_cold_read_minutes(9999, 7), 1440)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ufile = tmp / "user.json"
            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT": "nan",
                    "COMPACT_GUARD_MAX_COMPACTIONS": "5.0",
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "12.6",
                },
                clear=False,
            ):
                cfg, sources = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
            self.assertEqual(cfg["coldMissMaxHitPct"], 20)
            self.assertNotIn("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT", sources["env"])
            self.assertEqual(cfg["maxCompactionsBeforeHandoff"], 5)
            self.assertIn("COMPACT_GUARD_MAX_COMPACTIONS", sources["env"])
            self.assertEqual(cfg["idleColdReadMinutes"], 13)
            self.assertIn("COMPACT_GUARD_IDLE_COLD_READ_MINUTES", sources["env"])

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT": "inf",
                    "COMPACT_GUARD_MAX_COMPACTIONS": "true",
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "nan",
                },
                clear=False,
            ):
                cfg2, sources2 = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
            self.assertEqual(cfg2["coldMissMaxHitPct"], 20)
            self.assertNotIn("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT", sources2["env"])
            self.assertEqual(cfg2["maxCompactionsBeforeHandoff"], 4)
            self.assertNotIn("COMPACT_GUARD_MAX_COMPACTIONS", sources2["env"])
            self.assertEqual(cfg2["idleColdReadMinutes"], 0)
            self.assertNotIn("COMPACT_GUARD_IDLE_COLD_READ_MINUTES", sources2["env"])

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT": "25",
                    "COMPACT_GUARD_IDLE_COLD_READ_MINUTES": "off",
                },
                clear=False,
            ):
                cfg3, sources3 = cg._load_config_with_sources(
                    plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
                )
            self.assertEqual(cfg3["coldMissMaxHitPct"], 25)
            self.assertIn("COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT", sources3["env"])
            self.assertEqual(cfg3["idleColdReadMinutes"], 0)
            self.assertIn("COMPACT_GUARD_IDLE_COLD_READ_MINUTES", sources3["env"])

            # JSON config with non-finite/boolean garbage recovers finite defaults
            bad_ufile = tmp / "bad_user.json"
            bad_ufile.write_text(
                '{"coldMissMaxHitPct": NaN, "maxCompactionsBeforeHandoff": true}',
                encoding="utf-8",
            )
            bad_cfg = cg.load_config(
                plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=bad_ufile
            )
            self.assertEqual(bad_cfg["coldMissMaxHitPct"], 20)
            self.assertEqual(bad_cfg["maxCompactionsBeforeHandoff"], 4)

            base = dict(
                cg.DEFAULT_CONFIG,
                thresholdsByModel={
                    "Claude": {
                        "maxCompactionsBeforeHandoff": True,
                        "coldMissMaxHitPct": float("inf"),
                        "idleColdReadMinutes": "off",
                        "idleColdReadMode": "bogus",
                    },
                    "Gemini": {
                        "maxCompactionsBeforeHandoff": "3.0",
                        "coldMissMaxHitPct": "25%",
                        "idleColdReadMinutes": "25.0",
                        "idleColdReadMode": "GUARD",
                    },
                },
            )
            eff_claude = cg.resolve_effective_config_for_model(base, "claude-opus")
            self.assertEqual(eff_claude["maxCompactionsBeforeHandoff"], 4)
            self.assertEqual(eff_claude["coldMissMaxHitPct"], 20)
            self.assertEqual(eff_claude["idleColdReadMinutes"], 0)
            self.assertEqual(eff_claude["idleColdReadMode"], "advise")
            eff_gemini = cg.resolve_effective_config_for_model(base, "Gemini Neon")
            self.assertEqual(eff_gemini["maxCompactionsBeforeHandoff"], 3)
            self.assertEqual(eff_gemini["coldMissMaxHitPct"], 25)
            self.assertEqual(eff_gemini["idleColdReadMinutes"], 25)
            self.assertEqual(eff_gemini["idleColdReadMode"], "guard")

            self.assertEqual(
                cg._coerce_cli_value(
                    "thresholdsByModel",
                    '{"claude":{"idleColdReadMinutes":"15.0","idleColdReadMode":"GUARD"}}',
                ),
                {"claude": {"idleColdReadMinutes": 15, "idleColdReadMode": "guard"}},
            )
            self.assertEqual(
                cg._coerce_cli_value(
                    "thresholdsByModel", '{"claude":{"idleColdReadMinutes":"off"}}'
                ),
                {"claude": {"idleColdReadMinutes": 0}},
            )
            self.assertEqual(
                cg._coerce_cli_value(
                    "thresholdsByModel",
                    '{"claude":{"maxCompactionsBeforeHandoff":"5.0"}}',
                ),
                {"claude": {"maxCompactionsBeforeHandoff": 5}},
            )
            with self.assertRaises(ValueError):
                cg._coerce_cli_value("hardBrake", "ture")
            with self.assertRaises(ValueError):
                cg._coerce_cli_value(
                    "thresholdsByModel",
                    '{"claude":{"idleColdReadMode":"bogus"}}',
                )
            with self.assertRaises(ValueError):
                cg._coerce_cli_value(
                    "thresholdsByModel",
                    '{"claude":{"idleColdReadMinutes":true}}',
                )
            with self.assertRaises(ValueError):
                cg._coerce_cli_value(
                    "thresholdsByModel",
                    '{"claude":{"maxCompactionsBeforeHandoff":"abc"}}',
                )

            # Corrupted user config recovers on CLI --set; --cwd skips its value
            ufile.write_text("{corrupt", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        'thresholdsByModel={"claude":{"idleColdReadMode":"guard","idleColdReadMinutes":"15.0"}}',
                        "--cwd",
                        str(tmp),
                        "--set",
                        "desktopToast=true",
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertTrue(persisted["desktopToast"])
            self.assertEqual(
                persisted["thresholdsByModel"],
                {"claude": {"idleColdReadMode": "guard", "idleColdReadMinutes": 15}},
            )
            err = io.StringIO()
            with redirect_stderr(err):
                rc_bad = cg.run_cli_config(
                    [
                        "--set",
                        'thresholdsByModel={"claude":{"idleColdReadMode":"bogus"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc_bad, 2)
            self.assertIn("idleColdReadMode", err.getvalue())


    def test_sanitize_toast_advise_copy_and_compact_boundary(self) -> None:
        self.assertEqual(
            cg._sanitize_single_line("hello\x00world\nnext\tindent\x7fend"),
            "hello world next indent end",
        )
        metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 5.0,
            "compactionCount": 25,
        }
        cfg_adv = dict(
            cg.DEFAULT_CONFIG,
            idleColdReadMinutes=15,
            idleColdReadMode="advise",
            accountSwitchGuard="advise",
            maxCompactionsBeforeHandoff=4,
        )
        title_zh, body_zh = cg.build_toast_content(
            "idle_handoff", metrics, 48.8, "zh", cfg_adv, idle_minutes=25.0, mode="advise", at_handoff=True
        )
        self.assertIn("闲置冷读提醒", title_zh)
        self.assertIn("建议 handoff 或先执行 /compact", body_zh)
        self.assertNotIn("后重发", body_zh)
        title_en, body_en = cg.build_toast_content(
            "idle_handoff", metrics, 48.8, "en", cfg_adv, idle_minutes=25.0, mode="advise", at_handoff=True
        )
        self.assertIn("Idle Cold-Read Alert", title_en)
        self.assertIn("prefer handoff or run /compact", body_en)
        self.assertNotIn("then resend", body_en)
        ac_title_zh, ac_body_zh = cg.build_toast_content(
            "account_switch_handoff", metrics, 48.8, "zh", cfg_adv
        )
        self.assertIn("换号冷读提醒", ac_title_zh)
        self.assertIn("建议 handoff 或先执行 /compact", ac_body_zh)
        self.assertNotIn("后重发", ac_body_zh)
        ac_title_en, ac_body_en = cg.build_toast_content(
            "account_switch_handoff", metrics, 48.8, "en", cfg_adv
        )
        self.assertIn("Account Switch Cold-Read Alert", ac_title_en)
        self.assertIn("prefer handoff or run /compact", ac_body_en)
        self.assertNotIn("then resend", ac_body_en)
        cfg_guard = dict(cfg_adv, idleColdReadMode="guard", accountSwitchGuard="guard")
        _, guard_body_zh = cg.build_toast_content(
            "idle_handoff", metrics, 48.8, "zh", cfg_guard, idle_minutes=25.0, mode="guard", at_handoff=True
        )
        self.assertIn("后重发", guard_body_zh)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            for idx, (cid, user_input, expect_notice) in enumerate(
                [
                    ("fa111111-1111-1111-1111-111111111111", "/compaction please", True),
                    ("fa111111-2222-2222-2222-222222222222", "/compact", False),
                    ("fa111111-3333-3333-3333-333333333333", "/compactx", True),
                    ("fa111111-4444-4444-4444-444444444444", "/compact\nnext step", False),
                ]
            ):
                with self.subTest(user_input=user_input):
                    app_dir, art_dir = create_mock_env(tmp / f"case{idx}", cid, 10_000, 320_000)
                    payload = {
                        "conversationId": cid,
                        "invocationNum": 0,
                        "artifactDirectoryPath": str(art_dir),
                        "lastUserInput": user_input,
                    }
                    res = cg.evaluate_hook(
                        payload,
                        cfg=dict(cg.DEFAULT_CONFIG, language="zh"),
                        app_data_dir=app_dir,
                        ls_log_path=missing_log,
                        now=1_700_000_400.0,
                    )
                    if expect_notice:
                        md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                        self.assertIn("硬上限", md)
                    else:
                        self.assertEqual(res, {})

    def test_evaluate_hook_skips_steps_scan_when_guards_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            cid = "fb111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_off = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                modelSwitchGuard="off",
                idleColdReadMinutes=0,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
                thresholdsByModel={},
            )
            extractor = mock.Mock(return_value=None)
            with mock.patch.object(cg, "_extract_last_llm_call_ts", extractor):
                res = cg.evaluate_hook(
                    payload,
                    cfg=cfg_off,
                    app_data_dir=app_dir,
                    ls_log_path=missing_log,
                    now=1_700_000_400.0,
                )
            self.assertIn(
                "甜品区",
                res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertEqual(extractor.call_count, 0)

            extractor_default = mock.Mock(return_value=None)
            cid2 = "fb111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            with mock.patch.object(cg, "_extract_last_llm_call_ts", extractor_default):
                cg.evaluate_hook(
                    payload2,
                    cfg=dict(cg.DEFAULT_CONFIG),
                    app_data_dir=app_dir2,
                    ls_log_path=missing_log,
                    now=1_700_000_400.0,
                )
            self.assertEqual(extractor_default.call_count, 1)

            # /compact skips SQLite when idle guard is disabled
            compact_cid = "fb111111-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, compact_cid, 10_000, 240_000)
            reader = mock.Mock(side_effect=AssertionError("/compact must skip SQLite"))
            with mock.patch.object(cg, "read_conversation_metrics", reader):
                res_compact = cg.evaluate_hook(
                    {
                        "conversationId": compact_cid,
                        "invocationNum": 0,
                        "artifactDirectoryPath": str(art_dir3),
                        "lastUserInput": "/compact next",
                    },
                    cfg=cfg_off,
                    app_data_dir=app_dir3,
                    ls_log_path=missing_log,
                    now=1_700_000_400.0,
                )
            self.assertEqual(res_compact, {})
            self.assertEqual(reader.call_count, 0)

    def test_sqlite_uri_escaping_corrupt_recovery_and_sticky_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "ac111111-1111-1111-1111-111111111111"
            special_root = tmp / "dir #100%"
            app_dir, art_dir = create_mock_env(special_root, cid, 10_000, 240_000)
            metrics = cg.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics["totalInput"], 250_000)
            self.assertAlmostEqual(metrics["cacheHitPct"], 96.0, places=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchGuard="off"),
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=1_700_000_400.0,
            )
            self.assertIn(
                "甜品区",
                res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            cid = "ac111111-2222-2222-2222-222222222222"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            state_file = scratch / ".compact_guard_state.json"
            state_file.write_text("{corrupt state", encoding="utf-8")
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertIn(
                "甜品区",
                res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            recovered = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(recovered[cid]["lastNotifiedTier"], "sweet_spot")

            hist_file = app_dir / ".compact_guard_history.json"
            hist_file.write_text("{corrupt history", encoding="utf-8")
            cg._record_history_event(
                app_dir,
                {
                    "ts": 1_700_000_000,
                    "action": "sweet_spot",
                    "tier": "sweet_spot",
                    "pct": 48.8,
                    "totalInput": 250_000,
                    "ctxCap": 512_000,
                    "cacheHitPct": 88.0,
                },
            )
            hist = cg.load_history(app_dir)
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["action"], "sweet_spot")

            cid_bad = "ac111111-3333-3333-3333-333333333333"
            app_dir_bad, art_dir_bad = create_mock_env(tmp / "bad_db", cid_bad, 10_000, 240_000)
            db_file = app_dir_bad / "conversations" / f"{cid_bad}.db"
            db_file.write_bytes(b"this is not a sqlite database")
            self.assertIsNone(cg.read_conversation_metrics(app_dir_bad, cid_bad))
            res_bad = cg.evaluate_hook(
                {
                    "conversationId": cid_bad,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_dir_bad),
                    "lastUserInput": "继续",
                },
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir_bad,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res_bad, {})

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            cid = "ac111111-4444-4444-4444-444444444444"
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 145_000, compactions=1)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            state_file = scratch / ".compact_guard_state.json"
            state_file.write_text(
                json.dumps(
                    {
                        cid: {
                            "compactionCount": 1,
                            "notified": ["sweet_spot", "handoff"],
                            "updatedAt": 1,
                            "lastNotifiedTier": "handoff",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res_sticky = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=tmp / "missing.log",
                now=1_700_000_400.0,
            )
            self.assertEqual(res_sticky, {})
            cleaned = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(cleaned[cid]["notified"], ["sweet_spot"])

            app_dir4, art_dir4 = create_mock_env(tmp, cid, 5_000, 145_000, compactions=4)
            payload4 = dict(payload, artifactDirectoryPath=str(art_dir4))
            res_handoff = cg.evaluate_hook(
                payload4,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir4,
                ls_log_path=tmp / "missing.log",
                now=1_700_000_500.0,
            )
            md_handoff = res_handoff["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("建议交接", md_handoff)

    def test_collect_recent_conversations_idle_fields_and_mtime_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "dd111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            old_state = scratch / ".compact_guard_state.json"
            old_state.write_text(
                json.dumps(
                    {
                        cid: {
                            "updatedAt": 1000,
                            "lastNotifiedTier": "sweet_spot",
                            "notified": ["sweet_spot"],
                        }
                    }
                ),
                encoding="utf-8",
            )
            old_time = time.time() - 100.0
            os.utime(old_state, (old_time, old_time))

            other_scratch = app_dir / "brain" / "other-conv-dir" / "scratch"
            other_scratch.mkdir(parents=True, exist_ok=True)
            new_state = other_scratch / ".compact_guard_state.json"
            new_state.write_text(
                json.dumps(
                    {
                        cid: {
                            "updatedAt": 1000,
                            "lastNotifiedTier": "idle_high",
                            "notified": [],
                            "idleColdReadLastAction": "idle_advised",
                            "idleColdReadLastTier": "high",
                            "idleColdReadLastMinutes": 25.0,
                        }
                    }
                ),
                encoding="utf-8",
            )
            extractor = mock.Mock(return_value=1_700_000_000)
            with mock.patch.object(cg, "_extract_last_llm_call_ts", extractor):
                recent = cg.collect_recent_conversations(app_dir)
            self.assertEqual(extractor.call_count, 0)
            self.assertEqual(len(recent), 1)
            item = recent[0]
            self.assertEqual(item["conversationIdPrefix"], cid[:8])
            self.assertEqual(item["lastNotifiedTier"], "idle_high")
            self.assertEqual(item["idleColdReadLastAction"], "idle_advised")
            self.assertEqual(item["idleColdReadLastTier"], "high")
            self.assertEqual(item["idleColdReadLastMinutes"], 25.0)
            self.assertEqual(item["totalInput"], 250_000)
            self.assertEqual(item["pct"], 48.8)

    def test_health_warnings_per_model_idle_and_doctor_labels(self) -> None:
        base = dict(cg.DEFAULT_CONFIG)
        w_mode_off = cg.compute_health_warnings(
            dict(
                base,
                idleColdReadMinutes=0,
                idleColdReadMode="off",
                thresholdsByModel={"Claude": {"idleColdReadMinutes": 15}},
            )
        )
        codes_mode_off = {w["code"] for w in w_mode_off}
        self.assertIn("idle_mode_off_with_minutes", codes_mode_off)
        self.assertTrue(
            any("Claude" in w["en"] for w in w_mode_off if w["code"] == "idle_mode_off_with_minutes")
        )
        w_thr_off = cg.compute_health_warnings(
            dict(
                base,
                idleColdReadMinutes=0,
                idleColdReadMode="advise",
                idleColdReadThreshold="off",
                thresholdsByModel={"Claude": {"idleColdReadMinutes": 15}},
            )
        )
        self.assertIn(
            "idle_threshold_off_with_minutes", {w["code"] for w in w_thr_off}
        )
        mixed = dict(base, sweetSpot="260K", hardCeiling="62%")
        self.assertEqual(
            {w["code"] for w in cg.compute_health_warnings(mixed)},
            {"sweet_above_hard"},
        )
        self.assertEqual(cg.compute_health_warnings(dict(base)), [])

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            ws.mkdir()
            app = tmp / "app"
            app.mkdir()
            log = tmp / "ls.log"
            log.write_text("ordinary\n", encoding="utf-8")
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=ws,
                user_cfg_file=tmp / "u.json",
                app_data_dir=app,
                ls_log_path=log,
                now=1_700_000_100.0,
            )
            status = report["accountSwitchStatus"]
            self.assertEqual(status["resolvedOn512k"], 204_800)
            self.assertEqual(status["resolvedOn200k"], 80_000)
            self.assertIn("40%", status["resolvedLabelOn512k"])
            self.assertIn("40%", status["resolvedLabelOn200k"])
            idle_status = report["idleColdReadStatus"]
            self.assertEqual(idle_status["resolvedOn512k"], 179_200)
            self.assertEqual(idle_status["resolvedOn200k"], 70_000)
            self.assertIn("35%", idle_status["resolvedLabelOn512k"])
            self.assertIn("35%", idle_status["resolvedLabelOn200k"])

    def test_build_notice_markdown_idle_compaction_limit_label(self) -> None:
        metrics = {
            "totalInput": 250_000,
            "ctxCap": 512_000,
            "cacheHitPct": 0.0,
            "compactionCount": 4,
        }
        resolved = {
            "idleColdReadThreshold": cg.parse_threshold("35%", 512_000),
            "sweetSpot": cg.parse_threshold("48%", 512_000),
            "hardCeiling": cg.parse_threshold("62%", 512_000),
        }
        cfg = dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=25, maxCompactionsBeforeHandoff=4)
        md_en = cg.build_notice_markdown(
            "idle_cold_read", metrics, 48.8, "en", cfg, resolved
        )
        self.assertIn("compaction limit", md_en)
        md_zh = cg.build_notice_markdown(
            "idle_cold_read", metrics, 48.8, "zh", cfg, resolved
        )
        self.assertIn("已达压缩上限", md_zh)
        not_at_limit = dict(metrics, compactionCount=1)
        md_high = cg.build_notice_markdown(
            "idle_cold_read", not_at_limit, 48.8, "en", cfg, resolved
        )
        self.assertNotIn("compaction limit", md_high)

    def test_proto_timestamp_hardening_and_row_limit_fallback(self) -> None:
        sec = 1_700_000_000
        nested_false_positive = _pb_bytes(4, _pb_varint(1, sec))
        self.assertIsNone(cg._parse_proto_timestamp(nested_false_positive))
        bad_nanos = _pb_bytes(
            7, _pb_varint(1, sec) + _pb_varint(2, 1_234_567_890)
        )
        self.assertIsNone(cg._parse_proto_timestamp(bad_nanos))
        good = _pb_bytes(7, build_fake_timestamp(sec, 123_456_789))
        self.assertEqual(
            cg._parse_proto_timestamp(good), round(sec + 0.123456789, 6)
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "ab121212-1111-1111-1111-111111111111"
            app_dir, _ = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(sec + 100, 10_000, 240_000)
            )
            for offset in range(1, 56):
                insert_step_row(
                    app_dir,
                    cid,
                    10 + offset,
                    1,
                    build_fake_step_metadata(
                        sec + 500 + offset, 0, 0, ts_field=7
                    ),
                )
            metrics = cg.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(metrics)
            assert metrics is not None
            self.assertEqual(metrics["lastLlmCallTs"], float(sec + 100))

            db = app_dir / "conversations" / f"{cid}.db"
            con = sqlite3.connect(db)
            con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (50, b""))
            con.commit()
            con.close()
            metrics_fallback = cg.read_conversation_metrics(app_dir, cid)
            self.assertIsNotNone(metrics_fallback)
            assert metrics_fallback is not None
            self.assertEqual(metrics_fallback["totalInput"], 250_000)
            self.assertIsNone(cg.read_conversation_metrics(app_dir, cid, row_limit=1))

    def test_state_pruning_500_entries_and_oldest_fallback_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_path = tmp / ".compact_guard_state.json"
            big_state = {f"cid{i:04d}": {"updatedAt": i} for i in range(600)}
            self.assertTrue(cg._save_state(state_path, big_state))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 500)
            self.assertIn("cid0599", saved)
            self.assertIn("cid0100", saved)
            self.assertNotIn("cid0099", saved)

            fb = tmp / "fb"
            fb.mkdir()
            now_ts = time.time()
            for i in range(10):
                f = fb / f".compact_guard_state_{i}.json"
                f.write_text("{}", encoding="utf-8")
                mt = now_ts - (100 - i)
                os.utime(f, (mt, mt))
            removed = cg._prune_fallback_state_files(
                fb, now=now_ts, max_files=5, max_age_s=10**9
            )
            self.assertEqual(removed, 5)
            for i in range(5):
                self.assertFalse((fb / f".compact_guard_state_{i}.json").exists())
            for i in range(5, 10):
                self.assertTrue((fb / f".compact_guard_state_{i}.json").exists())

    def test_file_lock_closes_fd_timeout_without_busy_loop_and_token_release(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            target = tmp / "locked.json"
            lock = cg._FileLock(target, timeout=0.5, stale_after=10.0)
            self.assertTrue(lock.acquire())
            self.assertIsNone(lock._fd)
            payload = json.loads(lock.lock_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["pid"], os.getpid())
            self.assertEqual(payload["token"], lock._token)
            self.assertIsInstance(payload["startedAt"], (int, float))

            # Another holder replaced the lock file: release must not unlink it.
            lock.lock_path.write_text(
                json.dumps({"token": "someone-else"}), encoding="utf-8"
            )
            lock.release()
            self.assertTrue(lock.lock_path.exists())
            lock.lock_path.unlink()

            lock2 = cg._FileLock(target, timeout=0.5, stale_after=10.0)
            self.assertTrue(lock2.acquire())
            lock2.release()
            self.assertFalse(lock2.lock_path.exists())

            stale = target.with_name(f"{target.name}.lock")
            stale.write_text("stale", encoding="utf-8")
            old_ts = time.time() - 60.0
            os.utime(stale, (old_ts, old_ts))
            attempts = {"n": 0}
            real_unlink = Path.unlink

            def deny_stale_unlink(self_path, *args, **kwargs):
                if self_path == stale:
                    attempts["n"] += 1
                    raise PermissionError("locked")
                return real_unlink(self_path, *args, **kwargs)

            start = time.monotonic()
            with mock.patch.object(Path, "unlink", deny_stale_unlink):
                blocker = cg._FileLock(
                    target, timeout=0.15, stale_after=1.0, poll_interval=0.02
                )
                self.assertFalse(blocker.acquire())
            elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 0.12)
            self.assertLess(elapsed, 1.0)
            self.assertLess(attempts["n"], 20)
            real_unlink(stale)

    def test_idle_badge_ui_matches_idle_actions_and_skips_suppressed_by_switch(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('idleAction === "idle_blocked"', html)
        self.assertIn('idleAction === "idle_advised"', html)
        self.assertIn('idleAction !== "suppressed_by_switch"', html)
        self.assertNotIn('idleAction === "guard_blocked"', html)
        self.assertNotIn('idleAction === "advised"', html)

    def test_open_readonly_sqlite_probes_sqlite_master_and_falls_back_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "conversation.db"
            real_connect = sqlite3.connect
            seed = real_connect(db_path)
            seed.execute("CREATE TABLE t (x INTEGER)")
            seed.commit()
            seed.close()
            seen_queries: list[str] = []
            uris: list[str] = []

            class ProbeFailConn:
                def __init__(self) -> None:
                    self.closed = False

                def execute(self, sql, *args):
                    seen_queries.append(sql)
                    raise sqlite3.OperationalError("database is locked")

                def close(self) -> None:
                    self.closed = True

            def fake_connect(database, *args, **kwargs):
                uris.append(database)
                if "immutable=1" not in database:
                    return ProbeFailConn()
                return real_connect(database, *args, **kwargs)

            with mock.patch.object(sqlite3, "connect", side_effect=fake_connect):
                conn = cg._open_readonly_sqlite(db_path)
            self.assertIsNotNone(conn)
            assert conn is not None
            try:
                row = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                self.assertIsNotNone(row)
                self.assertGreaterEqual(int(row[0]), 1)
            finally:
                conn.close()
            self.assertEqual(len(uris), 2)
            self.assertIn("mode=ro", uris[0])
            self.assertNotIn("immutable=1", uris[0])
            self.assertIn("immutable=1", uris[1])
            self.assertTrue(seen_queries)
            self.assertTrue(all("sqlite_master" in q for q in seen_queries))

            with mock.patch.object(
                sqlite3, "connect", side_effect=sqlite3.OperationalError("nope")
            ):
                self.assertIsNone(cg._open_readonly_sqlite(db_path))

    def test_account_switch_cache_ttl_and_recreated_log_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_path = tmp / "language_server.log"
            log_path.write_text(
                "ordinary log line one\nordinary log line two\n", encoding="utf-8"
            )
            cache_path = tmp / "cache.json"
            switch_ts = 1_700_000_000.0
            st = log_path.stat()
            header_hash = hashlib.sha256(log_path.read_bytes()[:256]).hexdigest()
            cache_path.write_text(
                json.dumps(
                    {
                        "timestamp": switch_ts,
                        "attempt": 5,
                        "logPath": str(log_path),
                        "recordedAt": int(switch_ts),
                        "logSize": st.st_size,
                        "logMtimeNs": int(st.st_mtime_ns),
                        "logHeaderHash": header_hash,
                        "lastScannedAt": int(switch_ts),
                    }
                ),
                encoding="utf-8",
            )
            res_fast = cg.detect_latest_account_switch(
                log_path, now=switch_ts + 3600.0, cache_path=cache_path
            )
            self.assertIsNotNone(res_fast)
            assert res_fast is not None
            self.assertTrue(res_fast.get("fromCache"))

            calls = {"n": 0}
            real_iter = cg._iter_auth_login_matches

            def spy_iter(text, ref_ts, max_ts=None):
                calls["n"] += 1
                yield from real_iter(text, ref_ts, max_ts)

            with mock.patch.object(cg, "_iter_auth_login_matches", side_effect=spy_iter):
                res_expired = cg.detect_latest_account_switch(
                    log_path, now=switch_ts + 259_201.0, cache_path=cache_path
                )
            self.assertIsNone(res_expired)
            self.assertEqual(calls["n"], 0)

            # Incremental append within the 1 MiB cap detects a newly appended auth line.
            log_append = tmp / "append.log"
            log_append.write_text(
                "header line\n" + ("noise line for stable prefix\n" * 20),
                encoding="utf-8",
            )
            append_cache = tmp / "append-cache.json"
            self.assertIsNone(
                cg.detect_latest_account_switch(
                    log_append, now=switch_ts + 10, cache_path=append_cache
                )
            )
            cached_append = json.loads(append_cache.read_text(encoding="utf-8"))
            self.assertEqual(
                cached_append["logHeaderHash"],
                hashlib.sha256(log_append.read_bytes()[:256]).hexdigest(),
            )
            appended_ts = switch_ts + 120
            with log_append.open("a", encoding="utf-8") as fh:
                fh.write(format_glog_auth_line(appended_ts, 3))
            res_inc = cg.detect_latest_account_switch(
                log_append, now=appended_ts + 60, cache_path=append_cache
            )
            self.assertIsNotNone(res_inc)
            assert res_inc is not None
            self.assertEqual(res_inc["attempt"], 3)
            self.assertAlmostEqual(float(res_inc["timestamp"]), appended_ts, places=3)

            # Recreated log with a different header growing past cached logSize scans fully.
            log_recreated = tmp / "recreated.log"
            log_recreated.write_text("old-prefix alpha\n" * 4, encoding="utf-8")
            recreated_cache = tmp / "recreated-cache.json"
            self.assertIsNone(
                cg.detect_latest_account_switch(
                    log_recreated, now=switch_ts + 10, cache_path=recreated_cache
                )
            )
            cached_old = json.loads(recreated_cache.read_text(encoding="utf-8"))
            old_size = int(cached_old["logSize"])
            old_hash = cached_old["logHeaderHash"]
            new_switch_ts = switch_ts + 300
            new_content = (
                "completely different recreated header\n"
                + ("filler content line\n" * ((old_size // 20) + 100))
                + format_glog_auth_line(new_switch_ts, 7)
            )
            self.assertGreater(len(new_content.encode("utf-8")), old_size)
            log_recreated.write_text(new_content, encoding="utf-8")
            self.assertNotEqual(
                hashlib.sha256(log_recreated.read_bytes()[:256]).hexdigest(), old_hash
            )
            res_recreated = cg.detect_latest_account_switch(
                log_recreated, now=new_switch_ts + 60, cache_path=recreated_cache
            )
            self.assertIsNotNone(res_recreated)
            assert res_recreated is not None
            self.assertEqual(res_recreated["attempt"], 7)
            self.assertAlmostEqual(
                float(res_recreated["timestamp"]), new_switch_ts, places=3
            )
            self.assertNotIn("fromCache", res_recreated)

    def test_handoff_claim_and_hard_ceiling_dedup_with_auto_compact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"

            cid = "e1111111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 145_000, compactions=4)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("建议交接", md)
            claim = (
                art_dir
                / "scratch"
                / f".agy_handoff_{cg._safe_conversation_id(cid)}_4.claim"
            )
            self.assertTrue(claim.is_file())
            claim_data = json.loads(claim.read_text(encoding="utf-8"))
            self.assertEqual(claim_data["plugin"], "compact-guard")
            self.assertEqual(int(claim_data["compactions"]), 4)

            # Existing shared claim blocks a duplicate handoff notice.
            cid2 = "e1111111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 5_000, 145_000, compactions=4)
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            claim2 = (
                scratch2 / f".agy_handoff_{cg._safe_conversation_id(cid2)}_4.claim"
            )
            claim2.write_text("sibling-busy", encoding="utf-8")
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            res2 = cg.evaluate_hook(
                payload2,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res2, {})
            state2 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state2[cid2]["notified"])

            # Sibling autoHandoffTriggered also dedups the handoff branch.
            cid3 = "e1111111-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 5_000, 145_000, compactions=4)
            scratch3 = art_dir3 / "scratch"
            scratch3.mkdir(parents=True, exist_ok=True)
            (scratch3 / ".auto_compact_state.json").write_text(
                json.dumps({cid3: {"autoHandoffTriggered": True, "compactionCount": 4}}),
                encoding="utf-8",
            )
            payload3 = dict(payload, conversationId=cid3, artifactDirectoryPath=str(art_dir3))
            res3 = cg.evaluate_hook(
                payload3,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res3, {})

            # hard_ceiling + over_max_comp claims handoff so auto-compact won't double-notify.
            cid4 = "e1111111-4444-4444-4444-444444444444"
            app_dir4, art_dir4 = create_mock_env(tmp, cid4, 10_000, 320_000, compactions=4)
            payload4 = dict(payload, conversationId=cid4, artifactDirectoryPath=str(art_dir4))
            res4 = cg.evaluate_hook(
                payload4,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir4,
                ls_log_path=missing_log,
                now=now,
            )
            md4 = res4["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限", md4)
            claim4 = (
                art_dir4
                / "scratch"
                / f".agy_handoff_{cg._safe_conversation_id(cid4)}_4.claim"
            )
            self.assertTrue(claim4.is_file())
            state4 = json.loads(
                (art_dir4 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state4[cid4]["notified"])

            # hard_ceiling + over_max_comp dedups against sibling autoHandoffTriggered.
            cid5 = "e1111111-5555-5555-5555-555555555555"
            app_dir5, art_dir5 = create_mock_env(tmp, cid5, 10_000, 320_000, compactions=4)
            scratch5 = art_dir5 / "scratch"
            scratch5.mkdir(parents=True, exist_ok=True)
            (scratch5 / ".auto_compact_state.json").write_text(
                json.dumps({cid5: {"autoHandoffTriggered": True, "compactionCount": 4}}),
                encoding="utf-8",
            )
            payload5 = dict(payload, conversationId=cid5, artifactDirectoryPath=str(art_dir5))
            res5 = cg.evaluate_hook(
                payload5,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir5,
                ls_log_path=missing_log,
                now=now,
            )
            md5 = res5["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限", md5)
            claim5 = (
                scratch5 / f".agy_handoff_{cg._safe_conversation_id(cid5)}_4.claim"
            )
            self.assertFalse(claim5.exists())
            state5 = json.loads(
                (scratch5 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state5[cid5]["notified"])

    def test_shared_toast_dedup_handoff_message_cooldown_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "app"
            app_dir.mkdir()
            t0 = 1_700_000_000.0
            self.assertFalse(
                cg._check_toast_dedup(app_dir, "cid1", "handoff", "T", "B", now=t0)
            )
            dedup_path = app_dir / ".agy_toast_dedup.json"
            self.assertTrue(dedup_path.is_file())
            data = json.loads(dedup_path.read_text(encoding="utf-8"))
            self.assertIn("handoff", data)
            self.assertIn("messages", data)
            self.assertIn("cid1", data["handoff"])
            self.assertTrue(
                cg._check_toast_dedup(
                    app_dir, "cid1", "handoff", "T", "B", now=t0 + 599
                )
            )
            self.assertFalse(
                cg._check_toast_dedup(
                    app_dir, "cid1", "handoff", "T", "B", now=t0 + 601
                )
            )

            app2 = tmp / "app2"
            app2.mkdir()
            self.assertFalse(
                cg._check_toast_dedup(app2, "a", "sweet_spot", "Same", "Body", now=t0)
            )
            self.assertTrue(
                cg._check_toast_dedup(
                    app2, "b", "sweet_spot", "Same", "Body", now=t0 + 30
                )
            )
            self.assertFalse(
                cg._check_toast_dedup(
                    app2, "b", "sweet_spot", "Same", "Body", now=t0 + 130
                )
            )

            app3 = tmp / "app3"
            app3.mkdir()
            self.assertFalse(
                cg._check_toast_dedup(
                    app3, "c", "handoff", "T", "B", now=t0, dry_run=True
                )
            )
            self.assertFalse(
                cg._check_toast_dedup(
                    app3, "c", "handoff", "T", "B", now=t0, dry_run=True
                )
            )
            self.assertFalse((app3 / ".agy_toast_dedup.json").exists())

            cid = "e2222222-1111-1111-1111-111111111111"
            eval_app, eval_art = create_mock_env(
                tmp / "toast_eval", cid, 5_000, 145_000, compactions=4
            )
            sent: list[tuple[str, str]] = []
            self._isolate_auto_compact_layers(tmp)
            cg.evaluate_hook(
                {
                    "conversationId": cid,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(eval_art),
                    "lastUserInput": "继续",
                },
                cfg=dict(cg.DEFAULT_CONFIG, noticeStyle="off", desktopToast=True),
                app_data_dir=eval_app,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=tmp / "missing.log",
                now=t0,
            )
            # Handoff is a critical tier: toast fires even with noticeStyle off
            self.assertEqual(len(sent), 1)
            self.assertTrue((eval_app / ".agy_toast_dedup.json").is_file())

    def test_bidirectional_sibling_notify_dedup_and_sibling_state_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"
            payload_base = {
                "invocationNum": 0,
                "lastUserInput": "继续",
            }

            cid = "e3333333-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "lastNotifiedAt": int(now) - 2,
                            "lastNotifiedTier": "sweet_spot",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res = cg.evaluate_hook(
                dict(payload_base, conversationId=cid, artifactDirectoryPath=str(art_dir)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res, {})
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("sweet_spot", state[cid]["notified"])
            self.assertEqual(cg.load_history(app_dir), [])
            # After the 5s sibling window lapses, the unconsumed tier fires.
            res_retry = cg.evaluate_hook(
                dict(payload_base, conversationId=cid, artifactDirectoryPath=str(art_dir)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now + 10,
            )
            md_retry = res_retry["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md_retry)
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("sweet_spot", state[cid]["notified"])

            # Sibling silent_skipped notifications do not suppress our card.
            cid2 = "e3333333-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "lastNotifiedAt": int(now) - 2,
                            "lastNotifiedAction": "silent_skipped",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res2 = cg.evaluate_hook(
                dict(payload_base, conversationId=cid2, artifactDirectoryPath=str(art_dir2)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now,
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)

            # Non-dot sibling state beside the state file is honored as fallback.
            cid3 = "e3333333-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 10_000, 240_000)
            scratch3 = art_dir3 / "scratch"
            scratch3.mkdir(parents=True, exist_ok=True)
            (scratch3 / "auto_compact_state.json").write_text(
                json.dumps({cid3: {"lastNotifiedAt": int(now) - 1}}),
                encoding="utf-8",
            )
            res3 = cg.evaluate_hook(
                dict(payload_base, conversationId=cid3, artifactDirectoryPath=str(art_dir3)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res3, {})
            state3 = json.loads(
                (scratch3 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("sweet_spot", state3[cid3]["notified"])

    def test_commit_conversation_state_merges_concurrent_updates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / ".compact_guard_state.json"
            self.assertTrue(cg._save_state(state_path, {}))
            self.assertTrue(cg._commit_conversation_state(state_path, "cid-a", {"a": 1}))
            self.assertTrue(cg._commit_conversation_state(state_path, "cid-b", {"b": 2}))
            self.assertTrue(
                cg._commit_conversation_state(
                    state_path, "cid-a", {"a2": 3}, remove_keys=("gone",)
                )
            )
            data = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(data["cid-a"], {"a": 1, "a2": 3})
            self.assertEqual(data["cid-b"], {"b": 2})

            errors: list[BaseException] = []

            def worker(tid: int) -> None:
                try:
                    for j in range(4):
                        cg._commit_conversation_state(
                            state_path, f"thread-{tid}", {"step": j}
                        )
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10.0)
            self.assertEqual(errors, [])
            final = json.loads(state_path.read_text(encoding="utf-8"))
            for tid in range(5):
                self.assertEqual(final[f"thread-{tid}"]["step"], 3)
            self.assertEqual(final["cid-a"], {"a": 1, "a2": 3})
            self.assertEqual(final["cid-b"], {"b": 2})

    def test_plugin_data_per_model_keys_and_dual_plugin_conflict_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ws = tmp / "ws"
            ws.mkdir()
            pd = tmp / "plugin-data"
            pd.mkdir()
            (pd / "config.json").write_text(
                json.dumps({"thresholdsByModel": {"claude": {"sweetSpot": "45%"}}}),
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ, {"PLUGIN_DATA": str(pd)}, clear=False
            ):
                keys = cg.collect_lower_layer_model_keys(cwd=ws, plugin_root=ROOT)
            self.assertIn("claude", [k.lower() for k in keys])

            fake_home = tmp / "home"
            fake_home.mkdir()
            plugins = tmp / "plugins"
            cg_root = plugins / "compact-guard"
            ac_root = plugins / "auto-compact"
            cg_root.mkdir(parents=True)
            ac_root.mkdir(parents=True)
            (cg_root / "config.json").write_text(
                (ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (ac_root / "plugin.json").write_text(
                '{"name":"auto-compact"}', encoding="utf-8"
            )
            (ac_root / "config.json").write_text(
                json.dumps({"accountSwitchGuard": "off"}), encoding="utf-8"
            )
            app = tmp / "app"
            app.mkdir()
            log = tmp / "ls.log"
            log.write_text("ordinary\n", encoding="utf-8")
            env_patch = {
                "PLUGIN_DATA": "",
                "PLUGIN_ROOT": "",
                "COMPACT_GUARD_LS_LOG_PATH": "",
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_ACCOUNT_SWITCH_GUARD": "",
            }
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ):
                report = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=tmp / "user.json",
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                codes = {w["code"] for w in report["healthWarnings"]}
                self.assertIn("dual_plugin_account_switch_conflict", codes)
                warning = next(
                    w
                    for w in report["healthWarnings"]
                    if w["code"] == "dual_plugin_account_switch_conflict"
                )
                self.assertIn("auto-compact", warning["en"])
                self.assertIn("auto-compact", warning["zh"])
                self.assertIn("accountSwitchGuard", warning["en"])

                # Both guard -> no conflict warning.
                (ac_root / "config.json").write_text(
                    json.dumps({"accountSwitchGuard": "guard"}), encoding="utf-8"
                )
                report_same = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=tmp / "user.json",
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                self.assertNotIn(
                    "dual_plugin_account_switch_conflict",
                    {w["code"] for w in report_same["healthWarnings"]},
                )

                # Vice versa: compact-guard off vs auto-compact guard -> warning.
                user_off = tmp / "user-off.json"
                user_off.write_text(
                    json.dumps({"accountSwitchGuard": "off"}), encoding="utf-8"
                )
                report_vice = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=user_off,
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                self.assertIn(
                    "dual_plugin_account_switch_conflict",
                    {w["code"] for w in report_vice["healthWarnings"]},
                )


    def test_sibling_dedup_severity_never_suppresses_higher_tier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"
            payload_base = {
                "invocationNum": 0,
                "lastUserInput": "继续",
            }

            # Sibling sweet_spot must not suppress our hard_ceiling.
            cid = "5e11e111-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 320_000)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "lastNotifiedAt": int(now) - 2,
                            "lastNotifiedTier": "sweet_spot",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res = cg.evaluate_hook(
                dict(payload_base, conversationId=cid, artifactDirectoryPath=str(art_dir)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限", md)
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("hard_ceiling", state[cid]["notified"])
            self.assertEqual(state[cid]["lastNotifiedTier"], "hard_ceiling")

            # Sibling low tier must not suppress our handoff.
            cid2 = "5e11e111-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 5_000, 145_000, compactions=4)
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "lastNotifiedAt": int(now) - 1,
                            "lastNotifiedTier": "low",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res2 = cg.evaluate_hook(
                dict(payload_base, conversationId=cid2, artifactDirectoryPath=str(art_dir2)),
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now,
            )
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("建议交接", md2)
            state2 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state2[cid2]["notified"])
            self.assertEqual(state2[cid2]["lastNotifiedTier"], "handoff")

            # Equal-or-higher sibling tier still suppresses (account_switch handoff).
            cid3 = "5e11e111-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 10_000, 320_000)
            scratch3 = art_dir3 / "scratch"
            scratch3.mkdir(parents=True, exist_ok=True)
            (scratch3 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid3: {
                            "lastNotifiedAt": int(now) - 1,
                            "lastNotifiedTier": "handoff",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res3 = cg.evaluate_hook(
                dict(payload_base, conversationId=cid3, artifactDirectoryPath=str(art_dir3)),
                cfg=dict(cg.DEFAULT_CONFIG, accountSwitchGuard="off"),
                app_data_dir=app_dir3,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res3, {})
            state3 = json.loads(
                (scratch3 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("hard_ceiling", state3[cid3]["notified"])

    def test_handoff_command_exemption_and_non_command_prefixes(self) -> None:
        self.assertIsNotNone(cg._COMPACT_COMMAND_RE.match("/handoff"))
        self.assertIsNotNone(cg._COMPACT_COMMAND_RE.match("  /handoff now"))
        self.assertIsNotNone(cg._COMPACT_COMMAND_RE.match("/HANDOFF"))
        self.assertIsNotNone(cg._COMPACT_COMMAND_RE.match("/compact keep notes"))
        self.assertIsNone(cg._COMPACT_COMMAND_RE.match("/compaction"))
        self.assertIsNone(cg._COMPACT_COMMAND_RE.match("/handoff-status"))
        self.assertIsNone(cg._COMPACT_COMMAND_RE.match("/handoff-test"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            now = last_llm + 400.0
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 7), encoding="utf-8")
            missing_log = tmp / "missing.log"

            # Account-switch: /handoff now exempt and marks switch handled.
            cid = "4a4a4a4a-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "/handoff now",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res, {})
            state = json.loads(
                (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["accountSwitchHandledTs"], switch_ts)
            self.assertEqual(state[cid]["accountSwitchLastAction"], "manual_compact")
            claim = (
                art_dir
                / "scratch"
                / f".agy_account_switch_{cg._safe_conversation_id(cid)}_{int(switch_ts)}.claim"
            )
            self.assertTrue(claim.is_file())

            # Idle guard: /handoff exempt and marks idle handled.
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="guard",
                idleColdReadThreshold="35%",
            )
            cid2 = "4a4a4a4a-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload2 = {
                "conversationId": cid2,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir2),
                "lastUserInput": "  /handoff",
            }
            res2 = cg.evaluate_hook(
                payload2,
                cfg=cfg_idle,
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res2, {})
            state2 = json.loads(
                (art_dir2 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["idleColdReadHandledLastCallTs"], last_llm)

            # /handoff-status is NOT exempt for account-switch guard.
            cid3 = "4a4a4a4a-3333-3333-3333-333333333333"
            app_dir3, art_dir3 = create_mock_env(tmp, cid3, 10_000, 240_000)
            insert_step_row(
                app_dir3, cid3, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload3 = {
                "conversationId": cid3,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir3),
                "lastUserInput": "/handoff-status",
            }
            res3 = cg.evaluate_hook(
                payload3,
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir3,
                ls_log_path=log_path,
                now=now,
            )
            self.assertEqual(res3.get("terminationBehavior"), "terminate")

            # /handoff-status is NOT exempt for idle guard either.
            cid4 = "4a4a4a4a-4444-4444-4444-444444444444"
            app_dir4, art_dir4 = create_mock_env(tmp, cid4, 10_000, 240_000)
            insert_step_row(
                app_dir4, cid4, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload4 = dict(payload3, conversationId=cid4, artifactDirectoryPath=str(art_dir4))
            res4 = cg.evaluate_hook(
                payload4,
                cfg=cfg_idle,
                app_data_dir=app_dir4,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res4.get("terminationBehavior"), "terminate")
            state4 = json.loads(
                (art_dir4 / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state4[cid4]["idleColdReadLastAction"], "idle_blocked")

    def test_dual_plugin_idle_cold_read_conflict_warning_and_resolver(self) -> None:
        base = dict(cg.DEFAULT_CONFIG)

        def codes(cfg: dict, **kwargs: object) -> set[str]:
            warnings = cg.compute_health_warnings(cfg, **kwargs)
            for warning in warnings:
                self.assertEqual(set(warning.keys()), {"code", "severity", "en", "zh"})
                self.assertEqual(warning["severity"], "warn")
                self.assertTrue(warning["en"])
                self.assertTrue(warning["zh"])
            return {warning["code"] for warning in warnings}

        sibling_guard = dict(
            sibling_auto_compact_detected=True,
            sibling_idle_cold_read_mode="guard",
            sibling_idle_cold_read_minutes=15,
        )
        w_advise = cg.compute_health_warnings(
            dict(base, idleColdReadMode="advise", idleColdReadMinutes=0), **sibling_guard
        )
        conflict = next(
            w for w in w_advise if w["code"] == "dual_plugin_idle_cold_read_conflict"
        )
        self.assertIn("auto-compact", conflict["en"])
        self.assertIn("auto-compact", conflict["zh"])
        self.assertIn("idleColdReadMode", conflict["en"])
        self.assertEqual(
            codes(dict(base, idleColdReadMode="off", idleColdReadMinutes=0), **sibling_guard),
            {"dual_plugin_idle_cold_read_conflict"},
        )
        self.assertEqual(
            codes(dict(base, idleColdReadMode="advise", idleColdReadMinutes=15), **sibling_guard),
            {"dual_plugin_idle_cold_read_conflict"},
        )
        self.assertEqual(
            codes(dict(base, idleColdReadMode="guard", idleColdReadMinutes=0), **sibling_guard),
            {"dual_plugin_idle_cold_read_conflict"},
        )
        self.assertEqual(
            codes(dict(base, idleColdReadMode="guard", idleColdReadMinutes=15), **sibling_guard),
            set(),
        )
        self.assertEqual(
            codes(
                dict(base, idleColdReadMode="advise", idleColdReadMinutes=0),
                sibling_auto_compact_detected=True,
                sibling_idle_cold_read_mode="advise",
                sibling_idle_cold_read_minutes=15,
            ),
            set(),
        )
        self.assertEqual(
            codes(
                dict(base, idleColdReadMode="advise", idleColdReadMinutes=0),
                sibling_auto_compact_detected=True,
                sibling_idle_cold_read_mode="guard",
                sibling_idle_cold_read_minutes=0,
            ),
            set(),
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            ws = tmp / "ws"
            ws.mkdir()
            plugins = tmp / "plugins"
            cg_root = plugins / "compact-guard"
            ac_root = plugins / "auto-compact"
            cg_root.mkdir(parents=True)
            ac_root.mkdir(parents=True)
            (cg_root / "config.json").write_text(
                (ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (ac_root / "plugin.json").write_text(
                '{"name":"auto-compact"}', encoding="utf-8"
            )
            (ac_root / "config.json").write_text(
                json.dumps({"idleColdReadMode": "guard", "idleColdReadMinutes": 15}),
                encoding="utf-8",
            )
            app = tmp / "app"
            app.mkdir()
            log = tmp / "ls.log"
            log.write_text("ordinary\n", encoding="utf-8")
            env_patch = {
                "PLUGIN_DATA": "",
                "PLUGIN_ROOT": "",
                "COMPACT_GUARD_LS_LOG_PATH": "",
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_ACCOUNT_SWITCH_GUARD": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MODE": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "",
            }
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ):
                resolved = cg._resolve_auto_compact_idle_cold_read(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertEqual(resolved["idleColdReadMode"], "guard")
                self.assertEqual(resolved["idleColdReadMinutes"], 15)

                # workspace overrides bundled
                (ws / ".agents").mkdir()
                (ws / ".agents" / "auto-compact.json").write_text(
                    json.dumps({"idleColdReadMode": "advise", "idleColdReadMinutes": 5}),
                    encoding="utf-8",
                )
                resolved = cg._resolve_auto_compact_idle_cold_read(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertEqual(resolved["idleColdReadMode"], "advise")
                self.assertEqual(resolved["idleColdReadMinutes"], 5)

                # pluginData overrides workspace
                pd = tmp / "plugin-data"
                pd.mkdir()
                (pd / "config.json").write_text(
                    json.dumps({"idleColdReadMode": "guard", "idleColdReadMinutes": 20}),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"PLUGIN_DATA": str(pd)}, clear=False):
                    resolved = cg._resolve_auto_compact_idle_cold_read(
                        app, workspace_dir=ws, plugin_root=cg_root
                    )
                self.assertEqual(resolved["idleColdReadMode"], "guard")
                self.assertEqual(resolved["idleColdReadMinutes"], 20)

                # userGlobal overrides pluginData
                home_cfg_dir = fake_home / ".gemini" / "config"
                home_cfg_dir.mkdir(parents=True)
                (home_cfg_dir / "auto-compact.json").write_text(
                    json.dumps({"idleColdReadMode": "guard", "idleColdReadMinutes": 30}),
                    encoding="utf-8",
                )
                resolved = cg._resolve_auto_compact_idle_cold_read(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertEqual(resolved["idleColdReadMinutes"], 30)

                # env overrides all file layers
                with mock.patch.dict(
                    os.environ,
                    {
                        "AUTO_COMPACT_IDLE_COLD_READ_MODE": "off",
                        "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "0",
                    },
                    clear=False,
                ):
                    resolved = cg._resolve_auto_compact_idle_cold_read(
                        app, workspace_dir=ws, plugin_root=cg_root
                    )
                self.assertEqual(resolved["idleColdReadMode"], "off")
                self.assertEqual(resolved["idleColdReadMinutes"], 0)

                # Doctor end-to-end: bundled sibling guard/15 vs compact-guard advise/0.
                report = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=tmp / "user.json",
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                self.assertIn(
                    "dual_plugin_idle_cold_read_conflict",
                    {w["code"] for w in report["healthWarnings"]},
                )

                # Aligned compact-guard guard/15 removes the warning.
                user_aligned = tmp / "user-aligned.json"
                user_aligned.write_text(
                    json.dumps({"idleColdReadMode": "guard", "idleColdReadMinutes": 15}),
                    encoding="utf-8",
                )
                report_aligned = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=user_aligned,
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                self.assertNotIn(
                    "dual_plugin_idle_cold_read_conflict",
                    {w["code"] for w in report_aligned["healthWarnings"]},
                )

    def test_single_sibling_state_load_per_evaluate_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"

            # Main tier path: hard_ceiling + over_max_comp + 5s dedup.
            cid = "6b6b6b6b-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 320_000, compactions=4)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "lastNotifiedAt": int(now) - 30,
                            "lastNotifiedTier": "sweet_spot",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            with mock.patch.object(
                cg, "_load_sibling_auto_compact_conv", wraps=cg._load_sibling_auto_compact_conv
            ) as loader:
                res = cg.evaluate_hook(
                    payload,
                    cfg=dict(cg.DEFAULT_CONFIG),
                    app_data_dir=app_dir,
                    ls_log_path=missing_log,
                    now=now,
                )
            self.assertIn("硬上限", res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])
            self.assertEqual(loader.call_count, 1)

            # Account-switch advise path: sibling handled check + 5s dedup.
            last_llm = 1_700_000_000
            switch_ts = last_llm + 300
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 8), encoding="utf-8")
            cid2 = "6b6b6b6b-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 10_000, 240_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps({cid2: {"lastNotifiedAt": int(now) - 60}}),
                encoding="utf-8",
            )
            payload2 = {
                "conversationId": cid2,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir2),
                "lastUserInput": "继续",
            }
            with mock.patch.object(
                cg, "_load_sibling_auto_compact_conv", wraps=cg._load_sibling_auto_compact_conv
            ) as loader2:
                cg.evaluate_hook(
                    payload2,
                    cfg=dict(cg.DEFAULT_CONFIG, accountSwitchGuard="advise"),
                    app_data_dir=app_dir2,
                    ls_log_path=log_path,
                    now=now,
                )
            self.assertEqual(loader2.call_count, 1)

    def test_doctor_prunes_stale_claims_and_last_call_ts_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            ws = tmp / "ws"
            ws.mkdir()
            plugins = tmp / "plugins"
            cg_root = plugins / "compact-guard"
            cg_root.mkdir(parents=True)
            (cg_root / "config.json").write_text(
                (ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            log = tmp / "ls.log"
            log.write_text("ordinary\n", encoding="utf-8")
            user_file = tmp / "user.json"
            env_patch = {
                "PLUGIN_DATA": "",
                "PLUGIN_ROOT": "",
                "COMPACT_GUARD_LS_LOG_PATH": "",
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_ACCOUNT_SWITCH_GUARD": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MODE": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "",
            }

            cid = "7c7c7c7c-1111-1111-1111-111111111111"
            last_llm = 1_700_000_000
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_real_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            stale_ts = 1_700_000_400.0 - cg._ACCOUNT_SWITCH_CLAIM_MAX_AGE_S - 3600
            prefix = cg._safe_conversation_id(cid)
            stale_account = scratch / f".agy_account_switch_{prefix}_1700000001.claim"
            stale_idle = scratch / f".agy_idle_cold_{prefix}_1700000002.claim"
            stale_handoff = scratch / f".agy_handoff_{prefix}_4.claim"
            fresh_claim = scratch / f".agy_account_switch_{prefix}_1700000003.claim"
            keep_txt = scratch / ".agy_keep.txt"
            for path in (stale_account, stale_idle, stale_handoff, keep_txt):
                path.write_text("old", encoding="utf-8")
                os.utime(path, (stale_ts, stale_ts))
            fresh_claim.write_text("fresh", encoding="utf-8")
            shared = app_dir / ".agy_claims"
            shared.mkdir()
            shared_stale = shared / ".agy_handoff_x_1700000004.claim"
            shared_stale.write_text("old", encoding="utf-8")
            os.utime(shared_stale, (stale_ts, stale_ts))

            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ), mock.patch.object(
                cg, "read_conversation_metrics", wraps=cg.read_conversation_metrics
            ) as metrics_mock:
                report = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=user_file,
                    app_data_dir=app_dir,
                    ls_log_path=log,
                    now=1_700_000_400.0,
                )
            self.assertFalse(stale_account.exists())
            self.assertFalse(stale_idle.exists())
            self.assertFalse(stale_handoff.exists())
            self.assertFalse(shared_stale.exists())
            self.assertTrue(fresh_claim.exists())
            self.assertTrue(keep_txt.exists())
            probe = report["lastCallTsProbe"]
            self.assertEqual(set(probe.keys()), {"checked", "ok", "cidPrefix"})
            self.assertTrue(probe["checked"])
            self.assertTrue(probe["ok"])
            self.assertEqual(probe["cidPrefix"], cid[:12])
            true_probe_calls = [
                call
                for call in metrics_mock.call_args_list
                if call.kwargs.get("include_last_call_ts") is True
            ]
            self.assertEqual(len(true_probe_calls), 1)

            # Conversation DB with no parseable step metadata -> checked but not ok.
            cid_no_steps = "7c7c7c7c-2222-2222-2222-222222222222"
            app_no_steps, _ = create_mock_env(tmp, cid_no_steps, 10_000, 240_000)
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ):
                report_no_steps = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=user_file,
                    app_data_dir=app_no_steps,
                    ls_log_path=log,
                    now=1_700_000_400.0,
                )
            probe_no_steps = report_no_steps["lastCallTsProbe"]
            self.assertTrue(probe_no_steps["checked"])
            self.assertFalse(probe_no_steps["ok"])
            self.assertEqual(probe_no_steps["cidPrefix"], cid_no_steps[:12])

            # No conversations at all -> unchecked probe.
            empty_app = tmp / "empty-app"
            empty_app.mkdir()
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ):
                report_empty = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=user_file,
                    app_data_dir=empty_app,
                    ls_log_path=log,
                    now=1_700_000_400.0,
                )
            self.assertEqual(
                report_empty["lastCallTsProbe"],
                {"checked": False, "ok": False, "cidPrefix": ""},
            )

            # Opportunistic _save_state sweep removes stale claims, keeps fresh.
            state_dir = tmp / "state-sweep"
            state_dir.mkdir()
            state_path = state_dir / ".compact_guard_state.json"
            stale_ts = time.time() - cg._ACCOUNT_SWITCH_CLAIM_MAX_AGE_S - 3600
            save_stale = state_dir / ".agy_account_switch_old_1.claim"
            save_fresh = state_dir / ".agy_idle_cold_fresh_2.claim"
            nested = state_dir / ".agy_claims"
            nested.mkdir()
            nested_stale = nested / ".agy_handoff_old_3.claim"
            for path in (save_stale, nested_stale):
                path.write_text("old", encoding="utf-8")
                os.utime(path, (stale_ts, stale_ts))
            save_fresh.write_text("fresh", encoding="utf-8")
            self.assertTrue(cg._save_state(state_path, {}))
            self.assertFalse(save_stale.exists())
            self.assertFalse(nested_stale.exists())
            self.assertTrue(save_fresh.exists())


    def _run_sibling_handoff_case(
        self,
        tmp: Path,
        *,
        cid: str,
        sibling_cfg: Dict[str, Any],
        sibling_state: Optional[Dict[str, Any]] = None,
        usage: tuple[int, int] = (5_000, 145_000),
        compactions: int = 4,
        now: float = 1_700_000_400.0,
        plugin_present: bool = True,
    ) -> tuple:
        fake_home = tmp / "case-home"
        fake_home.mkdir(parents=True, exist_ok=True)
        ws = tmp / "ws"
        (ws / ".agents").mkdir(parents=True, exist_ok=True)
        (ws / ".agents" / "auto-compact.json").write_text(
            json.dumps(sibling_cfg), encoding="utf-8"
        )
        plugins = tmp / "plugins"
        cg_root = plugins / "compact-guard"
        cg_root.mkdir(parents=True, exist_ok=True)
        (tmp / "config.json").write_text(json.dumps({"plugins": {}}), encoding="utf-8")
        if plugin_present:
            ac_root = plugins / "auto-compact"
            ac_root.mkdir(parents=True, exist_ok=True)
            (ac_root / "plugin.json").write_text(
                '{"name":"auto-compact"}', encoding="utf-8"
            )
        app_dir, art_dir = create_mock_env(
            tmp, cid, usage[0], usage[1], compactions=compactions
        )
        scratch = art_dir / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        if sibling_state is not None:
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps({cid: sibling_state}), encoding="utf-8"
            )
        payload = {
            "conversationId": cid,
            "invocationNum": 0,
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(ws)],
            "lastUserInput": "继续工作",
        }
        sent: list[tuple[str, str]] = []
        cfg = dict(cg.DEFAULT_CONFIG, desktopToast=True, language="zh")
        env_patch = {
            "PLUGIN_DATA": "",
            "PLUGIN_ROOT": "",
            "AUTO_COMPACT_PLUGIN_DATA": "",
            "AUTO_COMPACT_ENABLED": "",
            "AUTO_COMPACT_AUTO_HANDOFF_MODE": "",
            "AUTO_COMPACT_MAX_COMPACTIONS": "",
            "AUTO_COMPACT_TRIGGER": "",
        }
        with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
            os.environ, env_patch, clear=False
        ):
            res = cg.evaluate_hook(
                payload,
                cfg=cfg,
                app_data_dir=app_dir,
                toast_sender=lambda t, b: sent.append((t, b)),
                ls_log_path=tmp / "missing.log",
                now=now,
                plugin_root=cg_root,
            )
        return app_dir, art_dir, res, sent

    def test_sibling_auto_handoff_armed_suppresses_manual_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            base_sibling_cfg = {
                "enabled": True,
                "autoHandoffMode": "auto",
                "maxAutoCompactions": 4,
                "trigger": "50%",
            }
            sibling_state = {"compactionCount": 4, "handoffNotified": False}

            # 1. Armed (mode=auto): calm informational note only, no manual handoff,
            # no toast, no guard claim; state + history record the armed tier.
            cid = "a1000000-1111-1111-1111-111111111111"
            app_dir, art_dir, res, sent = self._run_sibling_handoff_case(
                tmp / "auto",
                cid=cid,
                sibling_cfg=base_sibling_cfg,
                sibling_state=sibling_state,
            )
            md = res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!NOTE]\n"))
            self.assertIn("自动交接已就绪", md)
            self.assertIn("50%", md)
            self.assertIn("256k", md)
            self.assertNotIn("建议交接", md)
            self.assertNotIn("Handoff Recommended", md)
            self.assertEqual(sent, [])
            scratch = art_dir / "scratch"
            self.assertEqual(list(scratch.glob(".agy_handoff_*.claim")), [])
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state[cid]["notified"])
            self.assertEqual(state[cid]["lastNotifiedTier"], "armed")
            self.assertEqual(state[cid]["lastNotifiedAt"], 1_700_000_400)
            history = cg.load_history(app_dir)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["action"], "handoff")
            self.assertEqual(history[0]["tier"], "armed")

            # Second turn is silent once handoff is recorded.
            _, _, res_again, sent_again = self._run_sibling_handoff_case(
                tmp / "auto",
                cid=cid,
                sibling_cfg=base_sibling_cfg,
                sibling_state=sibling_state,
            )
            self.assertEqual(res_again, {})
            self.assertEqual(sent_again, [])

            # 2. Armed (mode=ask): calm handoff-draft note, no manual notice/toast/claim.
            cid_ask = "a1000000-2222-2222-2222-222222222222"
            app_ask, art_ask, res_ask, sent_ask = self._run_sibling_handoff_case(
                tmp / "ask",
                cid=cid_ask,
                sibling_cfg=dict(base_sibling_cfg, autoHandoffMode="ask"),
                sibling_state=sibling_state,
            )
            md_ask = res_ask["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md_ask.startswith("> [!NOTE]\n"))
            self.assertIn("交接草案已就绪", md_ask)
            self.assertNotIn("建议交接", md_ask)
            self.assertEqual(sent_ask, [])
            self.assertEqual(list((art_ask / "scratch").glob(".agy_handoff_*.claim")), [])
            state_ask = json.loads(
                (art_ask / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_ask[cid_ask]["lastNotifiedTier"], "armed")
            self.assertEqual(cg.load_history(app_ask)[0]["tier"], "armed")

            # 3. Mode off keeps existing manual handoff notice + critical toast + claim.
            cid_off = "a1000000-3333-3333-3333-333333333333"
            app_off, art_off, res_off, sent_off = self._run_sibling_handoff_case(
                tmp / "off",
                cid=cid_off,
                sibling_cfg=dict(base_sibling_cfg, autoHandoffMode="off"),
                sibling_state=sibling_state,
            )
            md_off = res_off["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md_off.startswith("> [!IMPORTANT]\n"))
            self.assertIn("建议交接", md_off)
            self.assertEqual(len(sent_off), 1)
            self.assertIn("建议交接", sent_off[0][0])
            self.assertTrue(
                (
                    art_off
                    / "scratch"
                    / f".agy_handoff_{cg._safe_conversation_id(cid_off)}_4.claim"
                ).is_file()
            )
            state_off = json.loads(
                (art_off / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_off[cid_off]["lastNotifiedTier"], "handoff")
            self.assertEqual(cg.load_history(app_off)[0]["tier"], "handoff")

            # 4. Budget-blocked armed sibling falls back to manual handoff behavior.
            cid_budget = "a1000000-4444-4444-4444-444444444444"
            _, art_budget, res_budget, sent_budget = self._run_sibling_handoff_case(
                tmp / "budget",
                cid=cid_budget,
                sibling_cfg=base_sibling_cfg,
                sibling_state={
                    "compactionCount": 4,
                    "handoffNotified": False,
                    "autoHandoffBudgetBlockReason": "min_interval",
                },
            )
            md_budget = res_budget["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md_budget.startswith("> [!IMPORTANT]\n"))
            self.assertIn("建议交接", md_budget)
            self.assertEqual(len(sent_budget), 1)
            self.assertTrue(
                (
                    art_budget
                    / "scratch"
                    / f".agy_handoff_{cg._safe_conversation_id(cid_budget)}_4.claim"
                ).is_file()
            )

            # 5. Unresolvable trigger (off), maxAutoCompactions=0, or disabled sibling
            #    keep today's manual handoff notice/claim/toast.
            fallback_cases = (
                ("trigger-off", {"trigger": "off"}),
                ("max-zero", {"maxAutoCompactions": 0}),
                ("disabled", {"enabled": False}),
            )
            for idx, (label, overrides) in enumerate(fallback_cases):
                with self.subTest(case=label):
                    cid_fb = f"a1000000-5555-5555-5555-{idx + 1:012d}"
                    app_fb, art_fb, res_fb, sent_fb = self._run_sibling_handoff_case(
                        tmp / f"fallback-{label}",
                        cid=cid_fb,
                        sibling_cfg=dict(base_sibling_cfg, **overrides),
                        sibling_state=sibling_state,
                    )
                    md_fb = res_fb["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                    self.assertIn("建议交接", md_fb)
                    self.assertEqual(len(sent_fb), 1)
                    self.assertTrue(
                        (
                            art_fb
                            / "scratch"
                            / f".agy_handoff_{cg._safe_conversation_id(cid_fb)}_4.claim"
                        ).is_file()
                    )
                    state_fb = json.loads(
                        (art_fb / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(state_fb[cid_fb]["lastNotifiedTier"], "handoff")
                    self.assertEqual(cg.load_history(app_fb)[0]["tier"], "handoff")

            # 6. Sibling already triggered auto-handoff -> existing silent dedup path.
            cid_trig = "a1000000-6666-6666-6666-666666666666"
            _, art_trig, res_trig, sent_trig = self._run_sibling_handoff_case(
                tmp / "already-triggered",
                cid=cid_trig,
                sibling_cfg=base_sibling_cfg,
                sibling_state={
                    "compactionCount": 4,
                    "autoHandoffTriggered": True,
                    "autoHandoffModeUsed": "auto",
                },
            )
            self.assertEqual(res_trig, {})
            self.assertEqual(sent_trig, [])
            self.assertEqual(list((art_trig / "scratch").glob(".agy_handoff_*.claim")), [])

            # 7. Hard ceiling at compaction limit must not claim the handoff claim
            #    while the sibling auto-handoff is armed.
            cid_hc = "a1000000-7777-7777-7777-777777777777"
            _, art_hc, res_hc, sent_hc = self._run_sibling_handoff_case(
                tmp / "hard-ceiling",
                cid=cid_hc,
                sibling_cfg=base_sibling_cfg,
                sibling_state=sibling_state,
                usage=(10_000, 310_000),
            )
            md_hc = res_hc["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限", md_hc)
            self.assertEqual(sent_hc, [])
            self.assertEqual(list((art_hc / "scratch").glob(".agy_handoff_*.claim")), [])
            state_hc = json.loads(
                (art_hc / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertIn("handoff", state_hc[cid_hc]["notified"])
            self.assertEqual(state_hc[cid_hc]["lastNotifiedTier"], "hard_ceiling")

            # 8. Plugin absent (leftover auto-compact.json with mode=auto/ask) must
            #    NOT suppress the manual handoff notice, toast, or claim.
            for idx, ho_mode in enumerate(("auto", "ask")):
                with self.subTest(case=f"plugin-absent-{ho_mode}"):
                    cid_absent = f"a1000000-8888-8888-8888-{idx + 1:012d}"
                    app_absent, art_absent, res_absent, sent_absent = (
                        self._run_sibling_handoff_case(
                            tmp / f"plugin-absent-{ho_mode}",
                            cid=cid_absent,
                            sibling_cfg=dict(base_sibling_cfg, autoHandoffMode=ho_mode),
                            sibling_state=sibling_state,
                            plugin_present=False,
                        )
                    )
                    md_absent = res_absent["injectSteps"][0]["systemMessage"]["metadata"][
                        "user_markdown"
                    ]
                    self.assertTrue(md_absent.startswith("> [!IMPORTANT]\n"))
                    self.assertIn("建议交接", md_absent)
                    self.assertNotIn("自动交接已就绪", md_absent)
                    self.assertNotIn("交接草案已就绪", md_absent)
                    self.assertEqual(len(sent_absent), 1)
                    self.assertIn("建议交接", sent_absent[0][0])
                    self.assertTrue(
                        (
                            art_absent
                            / "scratch"
                            / f".agy_handoff_{cg._safe_conversation_id(cid_absent)}_4.claim"
                        ).is_file()
                    )
                    state_absent = json.loads(
                        (art_absent / "scratch" / ".compact_guard_state.json").read_text(
                            encoding="utf-8"
                        )
                    )
                    self.assertEqual(
                        state_absent[cid_absent]["lastNotifiedTier"], "handoff"
                    )
                    self.assertEqual(cg.load_history(app_absent)[0]["tier"], "handoff")

    def test_armed_handoff_notice_styles_bilingual_and_off(self) -> None:
        metrics = {
            "totalInput": 150_000,
            "ctxCap": 512_000,
            "cacheHitPct": 96.0,
            "compactionCount": 4,
        }
        for lang in ("zh", "en"):
            for style in ("card", "compact", "detailed"):
                cfg = dict(cg.DEFAULT_CONFIG, noticeStyle=style)
                md_auto = cg.build_armed_handoff_notice(
                    metrics,
                    29.3,
                    lang,
                    cfg,
                    mode="auto",
                    trigger_tokens=256_000,
                    trigger_pct=50.0,
                )
                self.assertTrue(md_auto)
                self.assertIn("50%", md_auto)
                self.assertIn("256k", md_auto)
                self.assertNotIn("建议交接", md_auto)
                self.assertNotIn("Handoff Recommended", md_auto)
                md_ask = cg.build_armed_handoff_notice(
                    metrics,
                    29.3,
                    lang,
                    cfg,
                    mode="ask",
                    trigger_tokens=256_000,
                    trigger_pct=50.0,
                )
                self.assertTrue(md_ask)
                self.assertNotEqual(md_auto, md_ask)
                if lang == "en":
                    self.assertIn("auto-handoff armed", md_auto.lower())
                    self.assertIn("handoff draft armed", md_ask.lower())
                else:
                    self.assertIn("自动交接已就绪", md_auto)
                    self.assertIn("交接草案已就绪", md_ask)
            self.assertEqual(
                cg.build_armed_handoff_notice(
                    metrics,
                    29.3,
                    lang,
                    dict(cg.DEFAULT_CONFIG, noticeStyle="off"),
                    mode="auto",
                ),
                "",
            )

    def test_sibling_auto_handoff_resolver_layers_and_env(self) -> None:
        self.assertEqual(cg.VALID_AUTO_HANDOFF_MODES, ("off", "ask", "auto"))
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            ws = tmp / "ws"
            ws.mkdir()
            plugins = tmp / "plugins"
            cg_root = plugins / "compact-guard"
            ac_root = plugins / "auto-compact"
            cg_root.mkdir(parents=True)
            ac_root.mkdir(parents=True)
            (ac_root / "config.json").write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "autoHandoffMode": "auto",
                        "maxAutoCompactions": 4,
                        "trigger": "50%",
                    }
                ),
                encoding="utf-8",
            )
            app = tmp / "app"
            app.mkdir()
            env_blank = {
                "PLUGIN_ROOT": "",
                "PLUGIN_DATA": "",
                "AUTO_COMPACT_PLUGIN_DATA": "",
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_AUTO_HANDOFF_MODE": "",
                "AUTO_COMPACT_MAX_COMPACTIONS": "",
                "AUTO_COMPACT_TRIGGER": "",
            }
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_blank, clear=False
            ):
                resolved = cg._resolve_auto_compact_auto_handoff(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertTrue(resolved["enabled"])
                self.assertEqual(resolved["autoHandoffMode"], "auto")
                self.assertEqual(resolved["maxAutoCompactions"], 4)
                self.assertEqual(resolved["trigger"], "50%")

                # workspace overrides bundled sibling config
                (ws / ".agents").mkdir()
                (ws / ".agents" / "auto-compact.json").write_text(
                    json.dumps({"autoHandoffMode": "ask", "trigger": "45%"}),
                    encoding="utf-8",
                )
                resolved = cg._resolve_auto_compact_auto_handoff(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertEqual(resolved["autoHandoffMode"], "ask")
                self.assertEqual(resolved["trigger"], "45%")

                # pluginData overrides workspace
                pd = tmp / "plugin-data"
                pd.mkdir()
                (pd / "config.json").write_text(
                    json.dumps(
                        {
                            "autoHandoffMode": "off",
                            "maxAutoCompactions": 2,
                            "trigger": "60%",
                        }
                    ),
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, {"PLUGIN_DATA": str(pd)}, clear=False):
                    resolved = cg._resolve_auto_compact_auto_handoff(
                        app, workspace_dir=ws, plugin_root=cg_root
                    )
                self.assertEqual(resolved["autoHandoffMode"], "off")
                self.assertEqual(resolved["maxAutoCompactions"], 2)
                self.assertEqual(resolved["trigger"], "60%")

                # user global overrides pluginData
                home_cfg_dir = fake_home / ".gemini" / "config"
                home_cfg_dir.mkdir(parents=True)
                (home_cfg_dir / "auto-compact.json").write_text(
                    json.dumps(
                        {
                            "enabled": False,
                            "autoHandoffMode": "ask",
                            "maxAutoCompactions": 5,
                            "trigger": "40%",
                        }
                    ),
                    encoding="utf-8",
                )
                resolved = cg._resolve_auto_compact_auto_handoff(
                    app, workspace_dir=ws, plugin_root=cg_root
                )
                self.assertFalse(resolved["enabled"])
                self.assertEqual(resolved["autoHandoffMode"], "ask")
                self.assertEqual(resolved["maxAutoCompactions"], 5)
                self.assertEqual(resolved["trigger"], "40%")

                # env overrides all file layers; invalid env mode is ignored
                with mock.patch.dict(
                    os.environ,
                    {
                        "AUTO_COMPACT_AUTO_HANDOFF_MODE": "AUTO",
                        "AUTO_COMPACT_MAX_COMPACTIONS": "7",
                        "AUTO_COMPACT_TRIGGER": "55%",
                        "AUTO_COMPACT_ENABLED": "true",
                    },
                    clear=False,
                ):
                    resolved = cg._resolve_auto_compact_auto_handoff(
                        app, workspace_dir=ws, plugin_root=cg_root
                    )
                self.assertTrue(resolved["enabled"])
                self.assertEqual(resolved["autoHandoffMode"], "auto")
                self.assertEqual(resolved["maxAutoCompactions"], 7)
                self.assertEqual(resolved["trigger"], "55%")

                with mock.patch.dict(
                    os.environ,
                    {"AUTO_COMPACT_AUTO_HANDOFF_MODE": "bogus"},
                    clear=False,
                ):
                    resolved_bad = cg._resolve_auto_compact_auto_handoff(
                        app, workspace_dir=ws, plugin_root=cg_root
                    )
                self.assertEqual(resolved_bad["autoHandoffMode"], "ask")

    def test_suppressed_by_switch_counts_as_visible_sibling_action(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            last_llm = 1_700_000_000
            now = last_llm + 25 * 60.0
            self._isolate_auto_compact_layers(tmp)

            # Sibling suppressed_by_switch idle handling dedups guard idle advice
            cid = "d4000000-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000)
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "suppressed_by_switch",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            cfg_idle = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=15,
                idleColdReadMode="advise",
                idleColdReadThreshold="35%",
            )
            res = cg.evaluate_hook(
                payload, cfg=cfg_idle, app_data_dir=app_dir, ls_log_path=missing_log, now=now
            )
            self.assertEqual(res, {})
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state[cid]["idleColdReadLastAction"], "deduped_by_sibling")
            self.assertEqual(state[cid]["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(list(scratch.glob(".agy_idle_cold_*.claim")), [])
            self.assertEqual(cg.load_history(app_dir), [])

            # Sibling suppressed_by_switch also gates the first cold_miss
            cid2 = "d4000000-2222-2222-2222-222222222222"
            app_dir2, art_dir2 = create_mock_env(tmp, cid2, 180_000, 10_000)
            insert_step_row(
                app_dir2, cid2, 10, 1, build_real_step_metadata(last_llm, 180_000, 10_000)
            )
            scratch2 = art_dir2 / "scratch"
            scratch2.mkdir(parents=True, exist_ok=True)
            (scratch2 / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid2: {
                            "idleColdReadHandledLastCallTs": last_llm,
                            "idleColdReadLastAction": "suppressed_by_switch",
                        }
                    }
                ),
                encoding="utf-8",
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art_dir2))
            cfg_cold = dict(
                cg.DEFAULT_CONFIG,
                accountSwitchGuard="off",
                idleColdReadMinutes=0,
                idleColdReadMode="off",
            )
            res2 = cg.evaluate_hook(
                payload2, cfg=cfg_cold, app_data_dir=app_dir2, ls_log_path=missing_log, now=now
            )
            self.assertEqual(res2, {})
            state2 = json.loads(
                (scratch2 / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state2[cid2]["idleColdReadColdMissSuppressedTs"], last_llm)
            self.assertNotIn("cold_miss", state2[cid2]["notified"])
            res2b = cg.evaluate_hook(
                payload2,
                cfg=cfg_cold,
                app_data_dir=app_dir2,
                ls_log_path=missing_log,
                now=now + 5,
            )
            self.assertIn(
                "冷缓存提醒",
                res2b["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )

    def test_desktop_toast_critical_only_and_style_off_toast_on_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            self._isolate_auto_compact_layers(tmp)
            sent: list[tuple[str, str]] = []
            sender = lambda t, b: sent.append((t, b)) or True

            # sweet_spot (non-critical) never toasts even with desktopToast=True
            cid = "c3000000-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 240_000, compactions=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cg.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_dir,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertIn(
                "甜品区",
                res["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertEqual(sent, [])

            # hard_ceiling (non-critical) never toasts
            cid_hc = "c3000000-2222-2222-2222-222222222222"
            app_hc, art_hc = create_mock_env(tmp, cid_hc, 10_000, 310_000, compactions=1)
            payload_hc = dict(payload, conversationId=cid_hc, artifactDirectoryPath=str(art_hc))
            res_hc = cg.evaluate_hook(
                payload_hc,
                cfg=dict(cg.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_hc,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertIn(
                "硬上限",
                res_hc["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertEqual(sent, [])

            # cold_miss (non-critical) never toasts
            cid_cm = "c3000000-3333-3333-3333-333333333333"
            app_cm, art_cm = create_mock_env(tmp, cid_cm, 190_000, 10_000, compactions=0)
            payload_cm = dict(payload, conversationId=cid_cm, artifactDirectoryPath=str(art_cm))
            res_cm = cg.evaluate_hook(
                payload_cm,
                cfg=dict(cg.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_cm,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertIn(
                "冷缓存提醒",
                res_cm["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertEqual(sent, [])

            # idle cold-read guard notice never toasts even when blocking
            last_llm = 1_700_000_000
            cid_idle = "c3000000-4444-4444-4444-444444444444"
            app_idle, art_idle = create_mock_env(tmp, cid_idle, 10_000, 240_000)
            insert_step_row(
                app_idle, cid_idle, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_idle = dict(
                payload, conversationId=cid_idle, artifactDirectoryPath=str(art_idle)
            )
            res_idle = cg.evaluate_hook(
                payload_idle,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    desktopToast=True,
                    idleColdReadMinutes=15,
                    idleColdReadMode="guard",
                    idleColdReadThreshold="35%",
                ),
                app_data_dir=app_idle,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res_idle.get("terminationBehavior"), "terminate")
            self.assertEqual(sent, [])

            # account-switch guard notice never toasts even when blocking
            switch_ts = last_llm + 300
            log_path = tmp / "language_server.log"
            log_path.write_text(format_glog_auth_line(switch_ts, 4), encoding="utf-8")
            cid_sw = "c3000000-5555-5555-5555-555555555555"
            app_sw, art_sw = create_mock_env(tmp, cid_sw, 10_000, 240_000)
            insert_step_row(
                app_sw, cid_sw, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_sw = dict(payload, conversationId=cid_sw, artifactDirectoryPath=str(art_sw))
            res_sw = cg.evaluate_hook(
                payload_sw,
                cfg=dict(cg.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_sw,
                toast_sender=sender,
                ls_log_path=log_path,
                now=1_700_000_400.0,
            )
            self.assertEqual(res_sw.get("terminationBehavior"), "terminate")
            self.assertEqual(sent, [])

            # hard_brake (guard blocking action) still toasts
            cid_hb = "c3000000-6666-6666-6666-666666666666"
            app_hb, art_hb = create_mock_env(tmp, cid_hb, 10_000, 360_000)
            payload_hb = dict(payload, conversationId=cid_hb, artifactDirectoryPath=str(art_hb))
            res_hb = cg.evaluate_hook(
                payload_hb,
                cfg=dict(
                    cg.DEFAULT_CONFIG, hardBrake=True, hardBrakeAt="70%", desktopToast=True
                ),
                app_data_dir=app_hb,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res_hb.get("terminationBehavior"), "terminate")
            self.assertEqual(len(sent), 1)
            self.assertIn("硬刹车", sent[0][0])

            # handoff tier (critical) still toasts
            sent.clear()
            cid_ho = "c3000000-7777-7777-7777-777777777777"
            app_ho, art_ho = create_mock_env(tmp, cid_ho, 5_000, 145_000, compactions=4)
            payload_ho = dict(payload, conversationId=cid_ho, artifactDirectoryPath=str(art_ho))
            res_ho = cg.evaluate_hook(
                payload_ho,
                cfg=dict(cg.DEFAULT_CONFIG, desktopToast=True),
                app_data_dir=app_ho,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertIn(
                "建议交接",
                res_ho["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"],
            )
            self.assertEqual(len(sent), 1)
            self.assertIn("建议交接", sent[0][0])

            # idle advise + noticeStyle off + toast=on: silent_skipped, no history/toast
            sent.clear()
            cid_is = "c3000000-8888-8888-8888-888888888888"
            app_is, art_is = create_mock_env(tmp, cid_is, 10_000, 240_000)
            insert_step_row(
                app_is, cid_is, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload_is = dict(payload, conversationId=cid_is, artifactDirectoryPath=str(art_is))
            history_before = cg.load_history(app_is)
            res_is = cg.evaluate_hook(
                payload_is,
                cfg=dict(
                    cg.DEFAULT_CONFIG,
                    idleColdReadMinutes=15,
                    idleColdReadMode="advise",
                    idleColdReadThreshold="35%",
                    noticeStyle="off",
                    desktopToast=True,
                ),
                app_data_dir=app_is,
                toast_sender=sender,
                ls_log_path=missing_log,
                now=last_llm + 25 * 60.0,
            )
            self.assertEqual(res_is, {})
            self.assertEqual(sent, [])
            state_is = json.loads(
                (art_is / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state_is[cid_is]["idleColdReadLastAction"], "silent_skipped")
            self.assertNotIn("lastNotifiedAt", state_is[cid_is])
            self.assertEqual(list((art_is / "scratch").glob(".agy_idle_cold_*.claim")), [])
            self.assertEqual(cg.load_history(app_is), history_before)

    def test_account_switch_stale_exact_cache_short_circuits_72h_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            now_ts = 1_700_000_400.0
            log_path = tmp / "language_server.log"
            cache = tmp / "cache.json"
            old_switch_ts = now_ts - cg._ACCOUNT_SWITCH_CACHE_TTL_S - 120.0
            # Log holds an auth line older than the 72h TTL; exact-stat cache holds its ts.
            log_path.write_text(
                format_glog_auth_line(old_switch_ts, 3) + "ordinary noise line\n" * 5,
                encoding="utf-8",
            )
            st = log_path.stat()
            stale_payload = {
                "timestamp": old_switch_ts,
                "attempt": 3,
                "logPath": str(log_path),
                "logSize": st.st_size,
                "logMtimeNs": int(st.st_mtime_ns),
                "logHeaderHash": hashlib.sha256(log_path.read_bytes()[:256]).hexdigest(),
            }
            cache.write_text(json.dumps(stale_payload), encoding="utf-8")
            calls = {"n": 0}
            real_iter = cg._iter_auth_login_matches

            def spy_iter(text, ref_ts, max_ts=None):
                calls["n"] += 1
                yield from real_iter(text, ref_ts, max_ts)

            with mock.patch.object(cg, "_iter_auth_login_matches", side_effect=spy_iter):
                # Stale cached ts + unchanged log stat -> None, no tail rescan
                self.assertIsNone(
                    cg.detect_latest_account_switch(log_path, now=now_ts, cache_path=cache)
                )
            self.assertEqual(calls["n"], 0)

            # Fresh cached ts within TTL still returns fromCache via exact stat match
            cache.write_text(
                json.dumps(dict(stale_payload, timestamp=now_ts - 60.0)), encoding="utf-8"
            )
            fresh = cg.detect_latest_account_switch(log_path, now=now_ts, cache_path=cache)
            self.assertIsNotNone(fresh)
            assert fresh is not None
            self.assertTrue(fresh.get("fromCache"))
            self.assertEqual(fresh["attempt"], 3)

            # Append-no-match fallback enforces the same TTL
            log2 = tmp / "no_auth.log"
            cache2 = tmp / "no_auth_cache.json"
            noise = "ordinary log line\n"
            log2.write_text(noise * 20, encoding="utf-8")
            st2 = log2.stat()
            old_ts2 = now_ts - cg._ACCOUNT_SWITCH_CACHE_TTL_S - 90.0
            cache2.write_text(
                json.dumps(
                    {
                        "timestamp": old_ts2,
                        "attempt": 2,
                        "logPath": str(log2),
                        "logSize": st2.st_size,
                        "logMtimeNs": int(st2.st_mtime_ns),
                        "logHeaderHash": hashlib.sha256(log2.read_bytes()[:256]).hexdigest(),
                    }
                ),
                encoding="utf-8",
            )
            with log2.open("a", encoding="utf-8") as fh:
                fh.write(noise)
            self.assertIsNone(
                cg.detect_latest_account_switch(log2, now=now_ts, cache_path=cache2)
            )

    def test_account_switch_append_overlap_and_inode_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            ts = 1_700_000_000.0
            # 1. Auth line straddling the previous EOF is found via the 256-byte overlap
            straddle_log = tmp / "straddle.log"
            straddle_cache = tmp / "straddle-cache.json"
            line = format_glog_auth_line(ts, 3)
            split_at = line.index("attempt=")
            noise = "".join(
                f"noise line {i:03d} stable prefix padding padding padding\n"
                for i in range(12)
            )
            self.assertGreater(len(noise.encode("utf-8")), 256)
            straddle_log.write_text(noise + line[:split_at], encoding="utf-8")
            self.assertIsNone(
                cg.detect_latest_account_switch(
                    straddle_log, now=ts + 10, cache_path=straddle_cache
                )
            )
            cached_first = json.loads(straddle_cache.read_text(encoding="utf-8"))
            st_ino = int(getattr(straddle_log.stat(), "st_ino", 0) or 0)
            if st_ino:
                self.assertEqual(cached_first.get("logIno"), st_ino)
            with straddle_log.open("a", encoding="utf-8") as fh:
                fh.write(line[split_at:])
            res_straddle = cg.detect_latest_account_switch(
                straddle_log, now=ts + 60, cache_path=straddle_cache
            )
            self.assertIsNotNone(res_straddle)
            assert res_straddle is not None
            self.assertEqual(res_straddle["attempt"], 3)
            self.assertAlmostEqual(float(res_straddle["timestamp"]), ts, places=3)

            # 2. Rotated log (inode mismatch) forces a full scan even with matching header
            ino_log = tmp / "ino.log"
            ino_cache = tmp / "ino-cache.json"
            auth_line = format_glog_auth_line(ts, 4)
            filler = "".join(
                f"filler line {i:04d} stable content padding padding padding\n"
                for i in range(30)
            )
            ino_log.write_text(auth_line + filler, encoding="utf-8")
            st = ino_log.stat()
            actual_ino = int(getattr(st, "st_ino", 0) or 0)
            header_hash = hashlib.sha256(ino_log.read_bytes()[:256]).hexdigest()
            c_size = len(auth_line.encode("utf-8")) + 256 + 40
            self.assertLess(c_size, st.st_size)
            base_raw = {
                "timestamp": None,
                "attempt": 0,
                "logPath": str(ino_log),
                "logSize": c_size,
                "logMtimeNs": int(st.st_mtime_ns),
                "logHeaderHash": header_hash,
            }
            # Matching inode -> incremental scan from c_size-256 misses the prefix auth line
            ino_cache.write_text(
                json.dumps(dict(base_raw, logIno=actual_ino)), encoding="utf-8"
            )
            self.assertIsNone(
                cg.detect_latest_account_switch(ino_log, now=ts + 60, cache_path=ino_cache)
            )
            # Different inode -> incremental scan rejected, full tail scan finds attempt=4
            ino_cache.write_text(
                json.dumps(dict(base_raw, logIno=actual_ino + 31)), encoding="utf-8"
            )
            res_ino = cg.detect_latest_account_switch(
                ino_log, now=ts + 60, cache_path=ino_cache
            )
            self.assertIsNotNone(res_ino)
            assert res_ino is not None
            self.assertEqual(res_ino["attempt"], 4)
            self.assertAlmostEqual(float(res_ino["timestamp"]), ts, places=3)
            self.assertNotIn("fromCache", res_ino)

    def test_reset_retries_transient_unlink_permission_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ufile = td_path / "compact-guard.json"
            ufile.write_text(json.dumps({"sweetSpot": "45%"}), encoding="utf-8")
            calls = {"n": 0}
            real_unlink = Path.unlink

            def flaky_unlink(self_path, *args, **kwargs):
                if self_path == ufile:
                    calls["n"] += 1
                    if calls["n"] <= 2:
                        raise PermissionError("sharing violation")
                return real_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", flaky_unlink), mock.patch.object(
                cg.time, "sleep"
            ), redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    ["--reset"], user_cfg_file=ufile, workspace_dir=td_path
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls["n"], 3)
            self.assertFalse(ufile.exists())

            # Missing file reset is a no-op.
            with redirect_stdout(io.StringIO()):
                rc_missing = cg.run_cli_config(
                    ["--reset"], user_cfg_file=ufile, workspace_dir=td_path
                )
            self.assertEqual(rc_missing, 0)

            # Exhausted retries surface PermissionError after 6 attempts.
            blocked = td_path / "blocked.json"
            blocked.write_text("{}", encoding="utf-8")
            attempts = {"n": 0}

            def always_deny(self_path, *args, **kwargs):
                if self_path == blocked:
                    attempts["n"] += 1
                    raise PermissionError("locked")
                return real_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", always_deny), mock.patch.object(
                cg.time, "sleep"
            ):
                with self.assertRaises(PermissionError):
                    cg._unlink_with_retry(blocked)
            self.assertEqual(attempts["n"], 6)

    def test_armed_tier_severity_dedups_guard_handoff(self) -> None:
        self.assertEqual(cg._tier_severity("armed"), cg._tier_severity("handoff"))
        self.assertGreaterEqual(
            cg._tier_severity("armed") or 0, cg._tier_severity("handoff") or 0
        )
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"
            cid = "e7000000-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 145_000, compactions=4)
            scratch = art_dir / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            (scratch / ".auto_compact_state.json").write_text(
                json.dumps(
                    {
                        cid: {
                            "lastNotifiedAt": int(now) - 2,
                            "lastNotifiedTier": "armed",
                        }
                    }
                ),
                encoding="utf-8",
            )
            res = cg.evaluate_hook(
                {
                    "conversationId": cid,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "继续",
                },
                cfg=dict(cg.DEFAULT_CONFIG),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res, {})
            self.assertEqual(list(scratch.glob(".agy_handoff_*.claim")), [])
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("handoff", state[cid]["notified"])
            self.assertEqual(cg.load_history(app_dir), [])

    def test_doctor_sibling_auto_handoff_status_and_warning(self) -> None:
        base = dict(cg.DEFAULT_CONFIG)
        suppress_kwargs = dict(
            sibling_auto_compact_detected=True,
            sibling_auto_handoff_mode="auto",
            sibling_auto_handoff_suppresses_manual=True,
        )
        warnings = cg.compute_health_warnings(base, **suppress_kwargs)
        for warning in warnings:
            self.assertEqual(set(warning.keys()), {"code", "severity", "en", "zh"})
            self.assertTrue(warning["en"])
            self.assertTrue(warning["zh"])
        codes = {w["code"] for w in warnings}
        self.assertIn("dual_plugin_auto_handoff_suppression", codes)
        warning = next(
            w for w in warnings if w["code"] == "dual_plugin_auto_handoff_suppression"
        )
        self.assertIn("auto-compact", warning["en"])
        self.assertIn("autoHandoffMode", warning["en"])
        self.assertIn("auto-compact", warning["zh"])
        self.assertEqual(
            {
                w["code"]
                for w in cg.compute_health_warnings(
                    base,
                    sibling_auto_compact_detected=False,
                    sibling_auto_handoff_mode="auto",
                    sibling_auto_handoff_suppresses_manual=True,
                )
            },
            set(),
        )
        self.assertEqual(
            {
                w["code"]
                for w in cg.compute_health_warnings(
                    base,
                    sibling_auto_compact_detected=True,
                    sibling_auto_handoff_mode="off",
                    sibling_auto_handoff_suppresses_manual=True,
                )
            },
            set(),
        )
        self.assertIn(
            "dual_plugin_auto_handoff_suppression",
            {
                w["code"]
                for w in cg.compute_health_warnings(
                    base,
                    sibling_auto_compact_detected=True,
                    sibling_auto_handoff_mode="ask",
                    sibling_auto_handoff_suppresses_manual=True,
                )
            },
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            fake_home.mkdir()
            ws = tmp / "ws"
            ws.mkdir()
            plugins = tmp / "plugins"
            cg_root = plugins / "compact-guard"
            ac_root = plugins / "auto-compact"
            cg_root.mkdir(parents=True)
            ac_root.mkdir(parents=True)
            (cg_root / "config.json").write_text(
                (ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8"
            )
            (ac_root / "plugin.json").write_text('{"name":"auto-compact"}', encoding="utf-8")
            (ac_root / "config.json").write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "autoHandoffMode": "auto",
                        "trigger": "50%",
                        "maxAutoCompactions": 4,
                    }
                ),
                encoding="utf-8",
            )
            app = tmp / "app"
            app.mkdir()
            log = tmp / "ls.log"
            log.write_text("ordinary\n", encoding="utf-8")
            env_patch = {
                "PLUGIN_DATA": "",
                "PLUGIN_ROOT": "",
                "COMPACT_GUARD_LS_LOG_PATH": "",
                "AUTO_COMPACT_ENABLED": "",
                "AUTO_COMPACT_ACCOUNT_SWITCH_GUARD": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MODE": "",
                "AUTO_COMPACT_IDLE_COLD_READ_MINUTES": "",
                "AUTO_COMPACT_AUTO_HANDOFF_MODE": "",
                "AUTO_COMPACT_MAX_COMPACTIONS": "",
                "AUTO_COMPACT_TRIGGER": "",
                "AUTO_COMPACT_PLUGIN_DATA": "",
            }
            with mock.patch.object(Path, "home", return_value=fake_home), mock.patch.dict(
                os.environ, env_patch, clear=False
            ):
                report = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=tmp / "user.json",
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                ho = report["siblingAutoHandoff"]
                self.assertTrue(ho["enabled"])
                self.assertEqual(ho["mode"], "auto")
                self.assertEqual(ho["maxAutoCompactions"], 4)
                self.assertEqual(ho["trigger"], "50%")
                self.assertEqual(ho["triggerResolvedOn512k"], 256_000)
                self.assertEqual(ho["triggerResolvedOn200k"], 100_000)
                self.assertTrue(ho["suppressesManualHandoff"])
                self.assertIn(
                    "dual_plugin_auto_handoff_suppression",
                    {w["code"] for w in report["healthWarnings"]},
                )

                # Once the sibling turns auto-handoff off, suppression and warning vanish.
                (ac_root / "config.json").write_text(
                    json.dumps({"enabled": True, "autoHandoffMode": "off"}),
                    encoding="utf-8",
                )
                report_off = cg.build_doctor_report(
                    plugin_root=cg_root,
                    workspace_dir=ws,
                    user_cfg_file=tmp / "user.json",
                    app_data_dir=app,
                    ls_log_path=log,
                    now=1_700_000_100.0,
                )
                self.assertEqual(report_off["siblingAutoHandoff"]["mode"], "off")
                self.assertFalse(report_off["siblingAutoHandoff"]["suppressesManualHandoff"])
                self.assertNotIn(
                    "dual_plugin_auto_handoff_suppression",
                    {w["code"] for w in report_off["healthWarnings"]},
                )


    def test_model_switch_canonical_keys_and_display_formatting(self) -> None:
        self.assertEqual(
            cg.canonical_model_key("Gemini Neon (High)"),
            cg.canonical_model_key("gemini-4-neon-high"),
        )
        self.assertEqual(cg.canonical_model_key("gemini-4-neon-high"), "gemini-neon-high")
        self.assertEqual(
            cg.canonical_model_key("Claude Sonnet 5.5 (Medium)"),
            cg.canonical_model_key("claude-sonnet-5-5-medium"),
        )
        self.assertEqual(
            cg.canonical_model_key("Claude Sonnet 5.5 (Medium)"),
            "claude-sonnet-5-5-medium",
        )
        self.assertNotEqual(
            cg.canonical_model_key("gemini-4-neon-high"),
            cg.canonical_model_key("gemini-4-neon-low"),
        )
        self.assertNotEqual(
            cg.canonical_model_key("gemini-4-neon-high"),
            cg.canonical_model_key("claude-sonnet-5-5-medium"),
        )
        for sentinel in ("", "   ", None, "auto", "default", "unknown"):
            self.assertEqual(cg.canonical_model_key(sentinel), "")
        self.assertEqual(
            cg.format_model_display("gemini-4-neon-high"), "Gemini Neon (High)"
        )
        self.assertEqual(
            cg.format_model_display("claude-sonnet-5-5-medium"),
            "Claude Sonnet 5.5 (Medium)",
        )
        self.assertEqual(
            cg.format_model_display("Claude Sonnet 5.5 (Medium)"),
            "Claude Sonnet 5.5 (Medium)",
        )
        self.assertEqual(cg.format_model_display(""), "unknown")
        self.assertEqual(cg.format_model_display(None), "unknown")

    def test_model_switch_guard_soft_block_state_history_and_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            last_llm = 1_700_000_000
            now = 1_700_000_400.0
            missing_log = tmp / "missing.log"
            cid = "e1000000-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 10_000, 240_000, model_name="Gemini Neon (High)"
            )
            insert_step_row(
                app_dir, cid, 10, 1, build_fake_step_metadata(last_llm, 10_000, 240_000)
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "modelName": "claude-sonnet-5-5-medium",
                "lastUserInput": "继续排查问题",
            }
            cfg = dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=0, idleColdReadMode="off")
            res = cg.evaluate_hook(
                payload,
                cfg=cfg,
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertTrue(md.startswith("> [!IMPORTANT]"))
            self.assertIn("Compact Guard", md)
            self.assertIn("换模型冷读保护", md)
            self.assertIn("Gemini Neon (High) → Claude Sonnet 5.5 (Medium)", md)
            self.assertIn("0%", md)
            self.assertIn("handoff", md)
            self.assertIn("/compact", md)
            self.assertIn("250.0k / 512k", md)
            self.assertIn("▰", md)
            self.assertNotIn("Auto-Compact", md)

            scratch = art_dir / "scratch"
            state = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            conv = state[cid]
            ms_key = "0:gemini-neon-high->claude-sonnet-5-5-medium"
            self.assertEqual(conv["modelSwitchHandledKey"], ms_key)
            self.assertEqual(conv["modelSwitchLastAction"], "guard_blocked")
            self.assertEqual(conv["modelSwitchLastTier"], "high")
            self.assertEqual(conv["modelSwitchLastFrom"], "gemini-neon-high")
            self.assertEqual(conv["modelSwitchLastTo"], "claude-sonnet-5-5-medium")
            self.assertEqual(conv["modelSwitchLastPct"], 48.8)
            self.assertEqual(conv["lastNotifiedTier"], "model_switch_high")
            self.assertEqual(conv["idleColdReadHandledLastCallTs"], last_llm)
            self.assertEqual(conv["idleColdReadLastAction"], "suppressed_by_model_switch")
            self.assertEqual(conv["updatedAt"], int(now))
            self.assertTrue(list(scratch.glob(".agy_model_switch_*.claim")))
            self.assertTrue(
                (
                    scratch
                    / f".agy_idle_cold_{cg._safe_conversation_id(cid)}_{int(last_llm)}.claim"
                ).is_file()
            )
            events = cg.load_history(app_dir)
            self.assertEqual(events[0]["action"], "model_switch_blocked")
            self.assertEqual(events[0]["tier"], "high")
            self.assertEqual(events[0]["cidPrefix"], cid[:12])
            summary = cg.summarize_history(events)
            self.assertGreaterEqual(summary["coldReadsGuarded"], 1)

            # Resend once proceeds; normal sweet-spot notice applies.
            res2 = cg.evaluate_hook(
                payload, cfg=cfg, app_data_dir=app_dir, ls_log_path=missing_log, now=now + 5
            )
            self.assertNotIn("terminationBehavior", res2)
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("甜品区", md2)
            self.assertNotIn("Model-Switch", md2)

            # Switching to a third model before the LLM ran still guards.
            res3 = cg.evaluate_hook(
                dict(payload, modelName="gemini-4-neon-low"),
                cfg=cfg,
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=now + 10,
            )
            self.assertEqual(res3.get("terminationBehavior"), "terminate")
            md3 = res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Gemini Neon (High) → Gemini Neon (Low)", md3)
            state3 = json.loads(
                (scratch / ".compact_guard_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                state3[cid]["modelSwitchHandledKey"],
                "0:gemini-neon-high->gemini-neon-low",
            )

    def test_model_switch_target_override_modes_off_advise_and_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            missing_log = tmp / "missing.log"
            base_cfg = dict(
                cg.DEFAULT_CONFIG, idleColdReadMinutes=0, idleColdReadMode="off"
            )

            def _state(art_dir: Path, cid: str) -> Dict[str, Any]:
                path = art_dir / "scratch" / ".compact_guard_state.json"
                if not path.is_file():
                    return {}
                return json.loads(path.read_text(encoding="utf-8")).get(cid, {}) or {}

            override_cfg = dict(
                base_cfg,
                thresholdsByModel={
                    "claude": {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%"}
                },
            )
            # 22.5% of 512k = 115,200. Switching into another Gemini uses global 35%: no trigger.
            cid1 = "e2000000-1111-1111-1111-111111111111"
            app1, art1 = create_mock_env(
                tmp, cid1, 5_000, 110_200, model_name="claude-sonnet-5-5-medium"
            )
            payload1 = {
                "conversationId": cid1,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art1),
                "modelName": "gemini-4-neon-high",
                "lastUserInput": "继续",
            }
            res1 = cg.evaluate_hook(
                payload1,
                cfg=override_cfg,
                app_data_dir=app1,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res1, {})
            conv1 = _state(art1, cid1)
            self.assertNotIn("modelSwitchHandledKey", conv1)
            self.assertNotIn("modelSwitchLastAction", conv1)

            # Switching INTO Claude at 22.5% uses the target-model override 20% -> blocks.
            cid2 = "e2000000-2222-2222-2222-222222222222"
            app2, art2 = create_mock_env(
                tmp, cid2, 5_000, 110_200, model_name="gemini-4-neon-high"
            )
            payload2 = dict(
                payload1,
                conversationId=cid2,
                artifactDirectoryPath=str(art2),
                modelName="claude-sonnet-5-5-medium",
            )
            res2 = cg.evaluate_hook(
                payload2,
                cfg=override_cfg,
                app_data_dir=app2,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res2.get("terminationBehavior"), "terminate")
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Claude Sonnet 5.5 (Medium)", md2)
            self.assertIn("20% (~102k)", md2)
            conv2 = _state(art2, cid2)
            self.assertEqual(conv2["modelSwitchLastAction"], "guard_blocked")
            self.assertEqual(conv2["modelSwitchLastTier"], "high")

            # Per-model off: switching into Claude is off; switching into Gemini uses global guard.
            off_model_cfg = dict(
                base_cfg, thresholdsByModel={"claude": {"modelSwitchGuard": "off"}}
            )
            cid3 = "e2000000-3333-3333-3333-333333333333"
            app3, art3 = create_mock_env(
                tmp, cid3, 10_000, 170_000, model_name="gemini-4-neon-high"
            )
            payload3 = {
                "conversationId": cid3,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art3),
                "modelName": "claude-sonnet-5-5-medium",
                "lastUserInput": "继续",
            }
            res3 = cg.evaluate_hook(
                payload3,
                cfg=off_model_cfg,
                app_data_dir=app3,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res3, {})
            self.assertNotIn("modelSwitchHandledKey", _state(art3, cid3))

            cid4 = "e2000000-4444-4444-4444-444444444444"
            app4, art4 = create_mock_env(
                tmp, cid4, 10_000, 170_000, model_name="claude-sonnet-5-5-medium"
            )
            payload4 = dict(
                payload3,
                conversationId=cid4,
                artifactDirectoryPath=str(art4),
                modelName="gemini-4-neon-high",
            )
            res4 = cg.evaluate_hook(
                payload4,
                cfg=off_model_cfg,
                app_data_dir=app4,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res4.get("terminationBehavior"), "terminate")
            md4 = res4["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("Gemini Neon (High)", md4)

            # Global off: no model-switch notice or state.
            cid5 = "e2000000-5555-5555-5555-555555555555"
            app5, art5 = create_mock_env(
                tmp, cid5, 10_000, 170_000, model_name="gemini-4-neon-high"
            )
            payload5 = dict(
                payload3,
                conversationId=cid5,
                artifactDirectoryPath=str(art5),
            )
            res5 = cg.evaluate_hook(
                payload5,
                cfg=dict(base_cfg, modelSwitchGuard="off"),
                app_data_dir=app5,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res5, {})
            self.assertNotIn("modelSwitchHandledKey", _state(art5, cid5))

            # Advise mode: non-blocking notice + history action model_switch_advised.
            cid6 = "e2000000-6666-6666-6666-666666666666"
            app6, art6 = create_mock_env(
                tmp, cid6, 10_000, 170_000, model_name="gemini-4-neon-high"
            )
            payload6 = {
                "conversationId": cid6,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art6),
                "modelName": "claude-sonnet-5-5-medium",
                "lastUserInput": "continue",
            }
            res6 = cg.evaluate_hook(
                payload6,
                cfg=dict(base_cfg, modelSwitchGuard="advise"),
                app_data_dir=app6,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertNotIn("terminationBehavior", res6)
            md6 = res6["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md6.startswith("> [!IMPORTANT]"))
            self.assertIn("Model-Switch Cold-Read Alert", md6)
            self.assertIn("advise mode: not blocking", md6)
            conv6 = _state(art6, cid6)
            self.assertEqual(conv6["modelSwitchLastAction"], "advised")
            self.assertEqual(conv6["modelSwitchLastTier"], "high")
            events6 = cg.load_history(app6)
            self.assertEqual(events6[0]["action"], "model_switch_advised")
            self.assertGreaterEqual(cg.summarize_history(events6)["coldReadsGuarded"], 1)

            # Advise + noticeStyle off -> silent_skipped (no notice, no history, no claim).
            cid7 = "e2000000-7777-7777-7777-777777777777"
            app7, art7 = create_mock_env(
                tmp, cid7, 10_000, 240_000, model_name="gemini-4-neon-high"
            )
            payload7 = {
                "conversationId": cid7,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art7),
                "modelName": "claude-sonnet-5-5-medium",
                "lastUserInput": "继续",
            }
            res7 = cg.evaluate_hook(
                payload7,
                cfg=dict(base_cfg, modelSwitchGuard="advise", noticeStyle="off"),
                app_data_dir=app7,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res7, {})
            conv7 = _state(art7, cid7)
            self.assertEqual(conv7["modelSwitchLastAction"], "silent_skipped")
            self.assertEqual(conv7["modelSwitchLastTier"], "high")
            self.assertNotIn("lastNotifiedTier", conv7)
            self.assertNotIn("sweet_spot", conv7.get("notified", []))
            self.assertFalse(
                any(
                    ev.get("cidPrefix") == cid7[:12]
                    for ev in cg.load_history(app7)
                )
            )
            self.assertEqual(
                list((art7 / "scratch").glob(".agy_model_switch_*.claim")), []
            )


    def test_model_switch_notice_off_handoff_tiers_compact_exempt_and_subagent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            missing_log = tmp / "missing.log"
            cfg = dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=0, idleColdReadMode="off")

            def _state(art_dir: Path, cid: str) -> Dict[str, Any]:
                path = art_dir / "scratch" / ".compact_guard_state.json"
                if not path.is_file():
                    return {}
                return json.loads(path.read_text(encoding="utf-8")).get(cid, {}) or {}

            # noticeStyle=off in guard mode falls back to plain errorMessage.
            cid = "e3000000-1111-1111-1111-111111111111"
            app_dir, art_dir = create_mock_env(
                tmp, cid, 10_000, 240_000, model_name="Gemini Neon (High)"
            )
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "modelName": "claude-sonnet-5-5-medium",
                "lastUserInput": "继续",
            }
            res = cg.evaluate_hook(
                payload,
                cfg=dict(cfg, noticeStyle="off"),
                app_data_dir=app_dir,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res.get("terminationBehavior"), "terminate")
            step = res["injectSteps"][0]
            self.assertIn("errorMessage", step)
            self.assertNotIn("systemMessage", step)
            msg = step["errorMessage"]["userMessage"]
            self.assertIn("Compact Guard", msg)
            self.assertIn("Gemini Neon (High) → Claude Sonnet 5.5 (Medium)", msg)
            self.assertIn("0%", msg)

            # Handoff tier at maxCompactionsBeforeHandoff (4) uses [!WARNING] card.
            cid2 = "e3000000-2222-2222-2222-222222222222"
            app2, art2 = create_mock_env(
                tmp,
                cid2,
                10_000,
                240_000,
                compactions=4,
                model_name="Gemini Neon (High)",
            )
            payload2 = dict(payload, conversationId=cid2, artifactDirectoryPath=str(art2))
            res2 = cg.evaluate_hook(
                payload2,
                cfg=cfg,
                app_data_dir=app2,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res2.get("terminationBehavior"), "terminate")
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md2.startswith("> [!WARNING]"))
            self.assertIn("建议交接", md2)
            self.assertIn("已压 `4` 次", md2)
            conv2 = _state(art2, cid2)
            self.assertEqual(conv2["modelSwitchLastTier"], "handoff")
            self.assertEqual(conv2["lastNotifiedTier"], "model_switch_handoff")

            # Handoff tier at hardCeiling (>= 62%) even without compactions.
            cid3 = "e3000000-3333-3333-3333-333333333333"
            app3, art3 = create_mock_env(
                tmp, cid3, 32_800, 300_000, model_name="Gemini Neon (High)"
            )
            payload3 = dict(payload, conversationId=cid3, artifactDirectoryPath=str(art3))
            res3 = cg.evaluate_hook(
                payload3,
                cfg=cfg,
                app_data_dir=app3,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res3.get("terminationBehavior"), "terminate")
            md3 = res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertTrue(md3.startswith("> [!WARNING]"))
            self.assertIn("硬上限", md3)
            conv3 = _state(art3, cid3)
            self.assertEqual(conv3["modelSwitchLastTier"], "handoff")

            # /compact and /handoff are always exempt and mark manual_compact.
            for idx, cmd in enumerate((" /compact keep notes", "/handoff"), start=4):
                cid_x = f"e3000000-{idx}{idx}{idx}{idx}-{idx}{idx}{idx}{idx}-{idx}{idx}{idx}{idx}-{idx}{idx}{idx}{idx}{idx}{idx}{idx}{idx}{idx}{idx}{idx}{idx}"
                app_x, art_x = create_mock_env(
                    tmp, cid_x, 10_000, 240_000, model_name="Gemini Neon (High)"
                )
                payload_x = {
                    "conversationId": cid_x,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_x),
                    "modelName": "claude-sonnet-5-5-medium",
                    "lastUserInput": cmd,
                }
                res_x = cg.evaluate_hook(
                    payload_x,
                    cfg=cfg,
                    app_data_dir=app_x,
                    ls_log_path=missing_log,
                    now=1_700_000_400.0,
                )
                self.assertEqual(res_x, {})
                conv_x = _state(art_x, cid_x)
                self.assertEqual(
                    conv_x["modelSwitchHandledKey"],
                    "0:gemini-neon-high->claude-sonnet-5-5-medium",
                )
                self.assertEqual(conv_x["modelSwitchLastAction"], "manual_compact")
                self.assertEqual(conv_x["modelSwitchLastFrom"], "gemini-neon-high")
                self.assertEqual(conv_x["modelSwitchLastTo"], "claude-sonnet-5-5-medium")
                self.assertNotIn("modelSwitchLastTier", conv_x)
                res_after = cg.evaluate_hook(
                    dict(payload_x, lastUserInput="继续"),
                    cfg=cfg,
                    app_data_dir=app_x,
                    ls_log_path=missing_log,
                    now=1_700_000_405.0,
                )
                self.assertNotIn("terminationBehavior", res_after)
                md_after = res_after["injectSteps"][0]["systemMessage"]["metadata"][
                    "user_markdown"
                ]
                self.assertIn("甜品区", md_after)

            # Subagent conversations are skipped entirely.
            cid_s = "e3000000-9999-9999-9999-999999999999"
            app_s, art_s = create_mock_env(
                tmp,
                cid_s,
                10_000,
                240_000,
                nesting_depth=1,
                model_name="Gemini Neon (High)",
            )
            payload_s = dict(
                payload, conversationId=cid_s, artifactDirectoryPath=str(art_s)
            )
            res_s = cg.evaluate_hook(
                payload_s,
                cfg=cfg,
                app_data_dir=app_s,
                ls_log_path=missing_log,
                now=1_700_000_400.0,
            )
            self.assertEqual(res_s, {})
            self.assertFalse(
                (art_s / "scratch" / ".compact_guard_state.json").exists()
            )

    def test_model_switch_sibling_dedup_and_claim_coordination(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            missing_log = tmp / "missing.log"
            cfg = dict(cg.DEFAULT_CONFIG, idleColdReadMinutes=0, idleColdReadMode="off")
            ms_key = "0:gemini-neon-high->claude-sonnet-5-5-medium"

            def _run(cid: str, sibling_state: Optional[Dict[str, Any]] = None, preclaim: bool = False):
                app_dir, art_dir = create_mock_env(
                    tmp, cid, 10_000, 240_000, model_name="Gemini Neon (High)"
                )
                scratch = art_dir / "scratch"
                scratch.mkdir(parents=True, exist_ok=True)
                if sibling_state is not None:
                    (scratch / ".auto_compact_state.json").write_text(
                        json.dumps({cid: sibling_state}), encoding="utf-8"
                    )
                if preclaim:
                    (scratch / cg._model_switch_claim_name(cid, ms_key)).write_text(
                        "{}", encoding="utf-8"
                    )
                payload = {
                    "conversationId": cid,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_dir),
                    "modelName": "claude-sonnet-5-5-medium",
                    "lastUserInput": "继续",
                }
                res = cg.evaluate_hook(
                    payload,
                    cfg=cfg,
                    app_data_dir=app_dir,
                    ls_log_path=missing_log,
                    now=1_700_000_400.0,
                )
                state_path = scratch / ".compact_guard_state.json"
                conv = (
                    json.loads(state_path.read_text(encoding="utf-8")).get(cid, {})
                    if state_path.is_file()
                    else {}
                )
                return app_dir, scratch, res, conv

            cid = "e4000000-1111-1111-1111-111111111111"
            app_dir, scratch, res, conv = _run(
                cid,
                {
                    "modelSwitchHandledKey": ms_key,
                    "modelSwitchLastAction": "guard_blocked",
                },
            )
            self.assertEqual(res, {})
            self.assertEqual(conv["modelSwitchHandledKey"], ms_key)
            self.assertEqual(conv["modelSwitchLastAction"], "deduped_by_sibling")
            self.assertEqual(conv["modelSwitchLastFrom"], "gemini-neon-high")
            self.assertEqual(conv["modelSwitchLastTo"], "claude-sonnet-5-5-medium")
            self.assertEqual(list(scratch.glob(".agy_model_switch_*.claim")), [])
            self.assertEqual(cg.load_history(app_dir), [])

            # History-style sibling action names are accepted too.
            cid2 = "e4000000-2222-2222-2222-222222222222"
            _, scratch2, res2, conv2 = _run(
                cid2,
                {
                    "modelSwitchHandledKey": ms_key,
                    "modelSwitchLastAction": "model_switch_blocked",
                },
            )
            self.assertEqual(res2, {})
            self.assertEqual(conv2["modelSwitchLastAction"], "deduped_by_sibling")
            self.assertEqual(list(scratch2.glob(".agy_model_switch_*.claim")), [])

            # silent_skipped sibling action is not a real handled action -> still guards.
            cid3 = "e4000000-3333-3333-3333-333333333333"
            _, _, res3, conv3 = _run(
                cid3,
                {
                    "modelSwitchHandledKey": ms_key,
                    "modelSwitchLastAction": "silent_skipped",
                },
            )
            self.assertEqual(res3.get("terminationBehavior"), "terminate")
            self.assertEqual(conv3["modelSwitchLastAction"], "guard_blocked")

            # Pre-existing atomic claim (other plugin won the race) -> deduped_by_sibling.
            cid4 = "e4000000-4444-4444-4444-444444444444"
            _, scratch4, res4, conv4 = _run(cid4, None, preclaim=True)
            self.assertEqual(res4, {})
            self.assertEqual(conv4["modelSwitchLastAction"], "deduped_by_sibling")
            self.assertEqual(conv4["modelSwitchHandledKey"], ms_key)
            self.assertEqual(len(list(scratch4.glob(".agy_model_switch_*.claim"))), 1)

    def test_model_switch_guard_config_cli_env_doctor_and_health_warnings(self) -> None:
        self.assertEqual(cg.DEFAULT_CONFIG["modelSwitchGuard"], "guard")
        self.assertEqual(cg.DEFAULT_CONFIG["modelSwitchThreshold"], "35%")
        self.assertEqual(cg.VALID_MODEL_SWITCH_MODES, ("guard", "advise", "off"))
        self.assertIn("modelSwitchGuard", cg._MODEL_OVERRIDE_KEYS)
        self.assertIn("modelSwitchThreshold", cg._MODEL_OVERRIDE_KEYS)
        self.assertIn("modelSwitchThreshold", cg._THRESHOLD_KEYS)
        self.assertIn("modelSwitchThreshold", cg._PREVIEW_THRESHOLD_KEYS)
        self.assertEqual(cg._coerce_model_switch_mode("ADVISE", "guard"), "advise")
        self.assertEqual(cg._coerce_model_switch_mode("bogus", "guard"), "guard")
        bundled = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(bundled["modelSwitchGuard"], "guard")
        self.assertEqual(bundled["modelSwitchThreshold"], "35%")

        base = dict(
            cg.DEFAULT_CONFIG,
            thresholdsByModel={
                "claude": {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%"}
            },
        )
        self.assertEqual(
            cg.resolve_effective_config_for_model(base, "claude-sonnet-5-5-medium")[
                "modelSwitchThreshold"
            ],
            "20%",
        )
        self.assertEqual(
            cg.resolve_effective_config_for_model(base, "gemini-4-neon-high")[
                "modelSwitchThreshold"
            ],
            "35%",
        )

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            self._isolate_auto_compact_layers(tmp)
            ufile = tmp / "user.json"
            loaded = cg.load_config(plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile)
            self.assertEqual(loaded["modelSwitchGuard"], "guard")
            self.assertEqual(loaded["modelSwitchThreshold"], "35%")

            with mock.patch.dict(
                os.environ,
                {
                    "COMPACT_GUARD_MODEL_SWITCH_GUARD": "ADVISE",
                    "COMPACT_GUARD_MODEL_SWITCH_THRESHOLD": "40%",
                },
                clear=False,
            ):
                env_cfg, sources = cg._load_config_with_sources(
                    plugin_root=ROOT,
                    workspace_dir=tmp,
                    user_cfg_file=tmp / "nouser.json",
                )
                self.assertEqual(env_cfg["modelSwitchGuard"], "advise")
                self.assertEqual(env_cfg["modelSwitchThreshold"], "40%")
                self.assertIn("COMPACT_GUARD_MODEL_SWITCH_GUARD", sources["env"])
                self.assertIn("COMPACT_GUARD_MODEL_SWITCH_THRESHOLD", sources["env"])

            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    [
                        "--set",
                        "modelSwitchGuard=advise",
                        "--set",
                        "modelSwitchThreshold=45%",
                        "--set",
                        'thresholdsByModel={"claude":{"modelSwitchGuard":"guard","modelSwitchThreshold":"20%"}}',
                    ],
                    user_cfg_file=ufile,
                    workspace_dir=tmp,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["modelSwitchGuard"], "advise")
            self.assertEqual(persisted["modelSwitchThreshold"], "45%")
            self.assertEqual(
                persisted["thresholdsByModel"],
                {
                    "claude": {
                        "modelSwitchGuard": "guard",
                        "modelSwitchThreshold": "20%",
                    }
                },
            )
            reloaded = cg.load_config(
                plugin_root=ROOT, workspace_dir=tmp, user_cfg_file=ufile
            )
            self.assertEqual(reloaded["modelSwitchGuard"], "advise")
            self.assertEqual(reloaded["modelSwitchThreshold"], "45%")

            before = ufile.read_text(encoding="utf-8")
            invalid_pairs = (
                ("modelSwitchGuard", "bogus"),
                ("modelSwitchThreshold", "garbage"),
                ("thresholdsByModel", '{"claude":{"modelSwitchGuard":"bogus"}}'),
                ("thresholdsByModel", '{"claude":{"modelSwitchThreshold":"garbage"}}'),
            )
            for key, value in invalid_pairs:
                with self.subTest(key=key, value=value):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc_bad = cg.run_cli_config(
                            ["--set", f"{key}={value}"],
                            user_cfg_file=ufile,
                            workspace_dir=tmp,
                        )
                    self.assertEqual(rc_bad, 2)
                    self.assertIn(key, err.getvalue())
            self.assertEqual(ufile.read_text(encoding="utf-8"), before)

            # Doctor report model-switch status + recent conversation fields.
            doctor_user = tmp / "doctor-user.json"
            doctor_user.write_text(
                json.dumps(
                    {
                        "modelSwitchGuard": "advise",
                        "modelSwitchThreshold": "40%",
                    }
                ),
                encoding="utf-8",
            )
            app_dir = tmp / "model-switch-doctor-app"
            app_dir.mkdir()
            cid_rc = "e5000000-1111-1111-1111-111111111111"
            rc_scratch = app_dir / "brain" / cid_rc / "scratch"
            rc_scratch.mkdir(parents=True)
            (rc_scratch / ".compact_guard_state.json").write_text(
                json.dumps(
                    {
                        cid_rc: {
                            "updatedAt": 1_700_000_000,
                            "modelSwitchLastAction": "guard_blocked",
                            "modelSwitchLastTier": "high",
                            "modelSwitchLastFrom": "gemini-neon-high",
                            "modelSwitchLastTo": "claude-sonnet-5-5-medium",
                        }
                    }
                ),
                encoding="utf-8",
            )
            log_path = tmp / "doctor-ls.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=tmp,
                user_cfg_file=doctor_user,
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=1_700_000_100.0,
            )
            self.assertEqual(report["modelSwitchGuard"], "advise")
            status = report["modelSwitchStatus"]
            self.assertEqual(status["mode"], "advise")
            self.assertEqual(status["threshold"], "40%")
            self.assertEqual(status["resolvedOn512k"], 204_800)
            self.assertEqual(status["resolvedOn200k"], 80_000)
            self.assertEqual(status["resolvedLabelOn512k"], "40% (~205k)")
            self.assertEqual(status["resolvedLabelOn200k"], "40% (~80k)")
            self.assertIn("modelSwitchThreshold", report["resolvedOn512k"])
            self.assertIn("modelSwitchThreshold", report["resolvedOn200k"])
            self.assertEqual(report["healthWarnings"], [])
            rec = report["recentConversations"][0]
            self.assertEqual(rec["modelSwitchLastAction"], "guard_blocked")
            self.assertEqual(rec["modelSwitchLastTier"], "high")
            self.assertEqual(rec["modelSwitchLastFrom"], "gemini-neon-high")
            self.assertEqual(rec["modelSwitchLastTo"], "claude-sonnet-5-5-medium")
            recent = cg.collect_recent_conversations(app_dir)
            self.assertEqual(recent[0]["modelSwitchLastAction"], "guard_blocked")
            self.assertEqual(recent[0]["modelSwitchLastFrom"], "gemini-neon-high")
            self.assertEqual(recent[0]["modelSwitchLastTo"], "claude-sonnet-5-5-medium")

            # Health warning model_switch_above_hard.
            warn_cfg = dict(cg.DEFAULT_CONFIG, modelSwitchThreshold="70%")
            warnings = cg.compute_health_warnings(warn_cfg)
            self.assertIn("model_switch_above_hard", {w["code"] for w in warnings})
            ms_warn = next(
                w for w in warnings if w["code"] == "model_switch_above_hard"
            )
            self.assertEqual(set(ms_warn.keys()), {"code", "severity", "en", "zh"})
            self.assertIn("modelSwitchThreshold", ms_warn["en"])
            self.assertIn("modelSwitchThreshold", ms_warn["zh"])
            self.assertNotIn(
                "model_switch_above_hard",
                {
                    w["code"]
                    for w in cg.compute_health_warnings(
                        dict(cg.DEFAULT_CONFIG, modelSwitchThreshold="70%", modelSwitchGuard="off")
                    )
                },
            )
            self.assertNotIn(
                "model_switch_above_hard",
                {w["code"] for w in cg.compute_health_warnings(dict(cg.DEFAULT_CONFIG))},
            )


class TokenSavingsAnalyticsTests(unittest.TestCase):
    @staticmethod
    def _write_db(
        app_dir: Path,
        name: str,
        rows: list[tuple[int, int, int, str]],
        *,
        compactions: int = 0,
        gen_table: bool = True,
        steps_table: bool = True,
    ) -> Path:
        conv_dir = app_dir / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        db_path = conv_dir / f"{name}.db"
        con = sqlite3.connect(db_path)
        try:
            if gen_table:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)"
                )
                con.execute("DELETE FROM gen_metadata")
                for idx, (uncached, cached, ctx_cap, model) in enumerate(rows):
                    blob = build_fake_gen_metadata(
                        uncached, cached, ctx_cap=ctx_cap, model_name=model
                    )
                    con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (idx, blob))
            if steps_table:
                con.execute(
                    "CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER)"
                )
                con.execute("DELETE FROM steps")
                for idx in range(compactions):
                    con.execute(
                        "INSERT INTO steps VALUES (?, ?)", (idx, cg.COMPACTION_STEP_TYPE)
                    )
            con.commit()
        finally:
            con.close()
        return db_path

    def test_token_savings_roi_attribution_and_windows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            now_ts = 1_700_000_000.0
            gem = "Gemini Neon (High)"
            claude = "Claude Sonnet 5.5 (Medium)"
            rows_a = [
                (10_000, 200_000, 512_000, gem),
                (5_000, 250_000, 512_000, gem),
                (5_000, 25_000, 512_000, gem),
                (5_000, 40_000, 512_000, gem),
                (10_000, 180_000, 512_000, gem),
                (5_000, 190_000, 512_000, gem),
            ]
            rows_b = [
                (10_000, 0, 512_000, gem),
                (60_000, 0, 512_000, gem),
                (5_000, 180_000, 512_000, gem),
                (140_000, 0, 512_000, claude),
            ]
            db_a = self._write_db(app_dir, "convA", rows_a, compactions=1)
            db_b = self._write_db(app_dir, "convB", rows_b, compactions=0)
            mtime_a = now_ts - 2 * 86_400
            mtime_b = now_ts - 20 * 86_400
            os.utime(db_a, (mtime_a, mtime_a))
            os.utime(db_b, (mtime_b, mtime_b))
            history = [
                {"action": "switch_advised", "cacheHitPct": 0.0, "totalInput": 200_000},
                {"action": "switch_advised", "cacheHitPct": 80.0, "totalInput": 100_000},
                {"action": "switch_blocked", "totalInput": 220_000},
                {"action": "model_switch_advised", "totalInput": 150_000},
                {"action": "model_switch_blocked", "totalInput": 180_000},
                {"action": "idle_advised", "totalInput": 90_000},
                {"action": "idle_blocked", "totalInput": 120_000},
                {"action": "sweet_spot", "totalInput": 50_000},
            ]
            result = cg.compute_token_savings_and_attribution(
                app_dir, history_events=history, now=now_ts
            )
            self.assertEqual(result["schemaVersion"], 1)
            self.assertEqual(
                result["cacheStats"],
                {"scannedDbs": 2, "cachedDbs": 0, "totalDbs": 2},
            )
            summary = result["tokenSavingsSummary"]
            self.assertEqual(summary["methodology"], "dual_metric_uncached_equiv")
            life = summary["lifetime"]
            self.assertEqual(life["conversations"], 2)
            self.assertEqual(life["compactedConversations"], 1)
            self.assertEqual(life["compactions"], 1)
            self.assertEqual(life["matchedDrops"], 1)
            self.assertEqual(life["positiveRoiDrops"], 1)
            self.assertEqual(life["positiveRoiPct"], 100.0)
            self.assertEqual(life["llmCalls"], 10)
            self.assertEqual(life["totalInput"], 1_320_000)
            self.assertEqual(life["cachedInput"], 1_065_000)
            self.assertEqual(life["uncachedInput"], 255_000)
            self.assertEqual(life["cacheHitPct"], 80.7)
            self.assertEqual(life["grossInputAvoided"], 900_000)
            self.assertEqual(life["netUncachedEquivSaved"], 25_000)
            self.assertEqual(summary["last7d"]["conversations"], 1)
            self.assertEqual(summary["last7d"]["grossInputAvoided"], 900_000)
            self.assertEqual(summary["last7d"]["netUncachedEquivSaved"], 25_000)
            self.assertEqual(summary["last30d"]["conversations"], 2)
            self.assertEqual(summary["last30d"]["totalInput"], 1_320_000)

            attribution = result["cacheMissAttribution"]
            self.assertEqual(attribution["totalUncached"], 455_000)
            buckets = attribution["buckets"]
            self.assertEqual(
                set(buckets.keys()),
                {
                    "newContent",
                    "compactionRebuild",
                    "modelSwitch",
                    "accountSwitch",
                    "idleTtlOrCold",
                },
            )
            self.assertEqual(buckets["newContent"]["calls"], 7)
            self.assertEqual(buckets["newContent"]["uncached"], 50_000)
            self.assertEqual(buckets["newContent"]["sharePct"], 11.0)
            self.assertEqual(buckets["compactionRebuild"]["calls"], 1)
            self.assertEqual(buckets["compactionRebuild"]["uncached"], 5_000)
            self.assertEqual(buckets["compactionRebuild"]["sharePct"], 1.1)
            self.assertEqual(buckets["modelSwitch"]["calls"], 1)
            self.assertEqual(buckets["modelSwitch"]["uncached"], 140_000)
            self.assertEqual(buckets["modelSwitch"]["sharePct"], 30.8)
            self.assertEqual(buckets["accountSwitch"]["calls"], 1)
            self.assertEqual(buckets["accountSwitch"]["uncached"], 200_000)
            self.assertEqual(buckets["accountSwitch"]["sharePct"], 44.0)
            self.assertEqual(buckets["idleTtlOrCold"]["calls"], 1)
            self.assertEqual(buckets["idleTtlOrCold"]["uncached"], 60_000)
            self.assertEqual(buckets["idleTtlOrCold"]["sharePct"], 13.2)
            guarded = attribution["guardedEvents"]
            self.assertEqual(guarded["accountSwitchBlocked"], 1)
            self.assertEqual(guarded["accountSwitchAdvised"], 2)
            self.assertEqual(guarded["modelSwitchBlocked"], 1)
            self.assertEqual(guarded["modelSwitchAdvised"], 1)
            self.assertEqual(guarded["idleBlocked"], 1)
            self.assertEqual(guarded["idleAdvised"], 1)
            self.assertEqual(guarded["totalColdReadsGuarded"], 7)
            self.assertEqual(guarded["estimatedColdReadTokensGuarded"], 520_000)

            cache_path = app_dir / cg.TOKEN_SAVINGS_CACHE_FILENAME
            self.assertTrue(cache_path.is_file())
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(cache_data["schemaVersion"], 1)
            self.assertEqual(set(cache_data["dbs"].keys()), {"convA", "convB"})
            self.assertEqual(cache_data["dbs"]["convA"]["grossInputAvoided"], 900_000)
            self.assertEqual(cache_data["dbs"]["convA"]["netUncachedEquivSaved"], 25_000)
            self.assertEqual(cache_data["dbs"]["convA"]["positiveRoiDrops"], 1)

    def test_token_savings_cache_hit_invalidation_pruning_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            gem = "Gemini Neon (High)"
            self._write_db(
                app_dir,
                "convA",
                [
                    (10_000, 200_000, 512_000, gem),
                    (5_000, 250_000, 512_000, gem),
                ],
                compactions=1,
            )
            db_b = self._write_db(
                app_dir, "convB", [(10_000, 0, 512_000, gem)], compactions=0
            )
            cache_path = app_dir / cg.TOKEN_SAVINGS_CACHE_FILENAME

            with mock.patch.object(cg, "_locked_file", wraps=cg._locked_file) as spy_lock:
                first = cg.compute_token_savings_and_attribution(
                    app_dir, history_events=[], now=1_700_000_000.0
                )
            self.assertEqual(
                first["cacheStats"],
                {"scannedDbs": 2, "cachedDbs": 0, "totalDbs": 2},
            )
            self.assertTrue(
                any(
                    call.args and Path(call.args[0]) == cache_path
                    for call in spy_lock.call_args_list
                )
            )
            self.assertTrue(cache_path.is_file())

            second = cg.compute_token_savings_and_attribution(
                app_dir, history_events=[], now=1_700_000_000.0
            )
            self.assertEqual(
                second["cacheStats"],
                {"scannedDbs": 0, "cachedDbs": 2, "totalDbs": 2},
            )
            self.assertEqual(
                second["tokenSavingsSummary"]["lifetime"],
                first["tokenSavingsSummary"]["lifetime"],
            )

            con = sqlite3.connect(db_b)
            try:
                blob = build_fake_gen_metadata(
                    20_000, 30_000, ctx_cap=512_000, model_name=gem
                )
                con.execute("INSERT INTO gen_metadata VALUES (?, ?)", (1, blob))
                con.commit()
            finally:
                con.close()
            modified = cg.compute_token_savings_and_attribution(
                app_dir, history_events=[], now=1_700_000_000.0
            )
            self.assertEqual(
                modified["cacheStats"],
                {"scannedDbs": 1, "cachedDbs": 1, "totalDbs": 2},
            )

            db_b.unlink()
            pruned = cg.compute_token_savings_and_attribution(
                app_dir, history_events=[], now=1_700_000_000.0
            )
            self.assertEqual(
                pruned["cacheStats"],
                {"scannedDbs": 0, "cachedDbs": 1, "totalDbs": 1},
            )
            self.assertEqual(
                pruned["tokenSavingsSummary"]["lifetime"]["conversations"], 1
            )
            cache_data = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(set(cache_data["dbs"].keys()), {"convA"})

            missing = cg.compute_token_savings_and_attribution(
                tmp / "does-not-exist",
                history_events=[{"action": "switch_blocked", "totalInput": 1000}],
                now=1_700_000_000.0,
            )
            self.assertEqual(
                missing["cacheStats"],
                {"scannedDbs": 0, "cachedDbs": 0, "totalDbs": 0},
            )
            self.assertEqual(
                missing["tokenSavingsSummary"]["lifetime"]["conversations"], 0
            )
            self.assertEqual(missing["cacheMissAttribution"]["totalUncached"], 0)
            self.assertEqual(
                set(missing["cacheMissAttribution"]["buckets"].keys()),
                {
                    "newContent",
                    "compactionRebuild",
                    "modelSwitch",
                    "accountSwitch",
                    "idleTtlOrCold",
                },
            )
            self.assertEqual(
                missing["cacheMissAttribution"]["guardedEvents"]["totalColdReadsGuarded"],
                1,
            )
            self.assertEqual(
                missing["cacheMissAttribution"]["guardedEvents"][
                    "estimatedColdReadTokensGuarded"
                ],
                1000,
            )

            bad_dir = tmp / "bad"
            (bad_dir / "conversations").mkdir(parents=True)
            (bad_dir / "conversations" / "corrupt.db").write_bytes(
                b"not a sqlite database"
            )
            corrupt = cg.compute_token_savings_and_attribution(
                bad_dir, history_events=[], now=1_700_000_000.0
            )
            self.assertEqual(
                corrupt["cacheStats"],
                {"scannedDbs": 1, "cachedDbs": 0, "totalDbs": 1},
            )
            self.assertEqual(corrupt["tokenSavingsSummary"]["lifetime"]["llmCalls"], 0)
            self.assertEqual(
                corrupt["tokenSavingsSummary"]["lifetime"]["conversations"], 1
            )

            no_meta_dir = tmp / "nometa"
            self._write_db(
                no_meta_dir, "noMeta", [], compactions=1, gen_table=False
            )
            no_meta = cg.compute_token_savings_and_attribution(
                no_meta_dir, history_events=[], now=1_700_000_000.0
            )
            self.assertEqual(
                no_meta["tokenSavingsSummary"]["lifetime"]["compactions"], 0
            )

            with mock.patch.object(
                cg, "_atomic_write_json_file", side_effect=OSError("disk full")
            ):
                unwritable = cg.compute_token_savings_and_attribution(
                    app_dir, history_events=[], now=1_700_000_000.0
                )
            self.assertEqual(
                unwritable["tokenSavingsSummary"]["lifetime"]["conversations"], 1
            )

    def test_doctor_report_includes_token_savings_and_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            app_dir = tmp / "antigravity"
            now_ts = 1_700_000_000.0
            gem = "Gemini Neon (High)"
            db_path = self._write_db(
                app_dir,
                "convDoctor",
                [
                    (10_000, 200_000, 512_000, gem),
                    (5_000, 250_000, 512_000, gem),
                    (5_000, 25_000, 512_000, gem),
                    (5_000, 40_000, 512_000, gem),
                    (10_000, 180_000, 512_000, gem),
                    (5_000, 190_000, 512_000, gem),
                ],
                compactions=1,
            )
            os.utime(db_path, (now_ts - 3600, now_ts - 3600))
            (app_dir / cg._HISTORY_FILENAME).write_text(
                json.dumps(
                    [
                        {
                            "ts": now_ts,
                            "action": "switch_blocked",
                            "totalInput": 120_000,
                            "cacheHitPct": 0.0,
                        },
                        {
                            "ts": now_ts,
                            "action": "switch_advised",
                            "totalInput": 80_000,
                            "cacheHitPct": 5.0,
                        },
                    ]
                ),
                encoding="utf-8",
            )
            log_path = tmp / "doctor-ls.log"
            log_path.write_text("ordinary log line\n", encoding="utf-8")
            ufile = tmp / "doctor-user.json"
            report = cg.build_doctor_report(
                plugin_root=ROOT,
                workspace_dir=tmp,
                user_cfg_file=ufile,
                app_data_dir=app_dir,
                ls_log_path=log_path,
                now=now_ts,
            )
            self.assertEqual(
                report["tokenSavingsSummary"]["methodology"],
                "dual_metric_uncached_equiv",
            )
            life = report["tokenSavingsSummary"]["lifetime"]
            self.assertEqual(life["compactions"], 1)
            self.assertEqual(life["grossInputAvoided"], 900_000)
            self.assertEqual(life["netUncachedEquivSaved"], 25_000)
            self.assertEqual(
                report["tokenSavingsCacheStats"],
                {"scannedDbs": 1, "cachedDbs": 0, "totalDbs": 1},
            )
            attr = report["cacheMissAttribution"]
            self.assertEqual(
                set(attr["buckets"].keys()),
                {
                    "newContent",
                    "compactionRebuild",
                    "modelSwitch",
                    "accountSwitch",
                    "idleTtlOrCold",
                },
            )
            self.assertEqual(attr["buckets"]["compactionRebuild"]["uncached"], 5_000)
            self.assertEqual(attr["buckets"]["accountSwitch"]["calls"], 1)
            self.assertEqual(attr["buckets"]["accountSwitch"]["uncached"], 80_000)
            self.assertEqual(attr["guardedEvents"]["totalColdReadsGuarded"], 2)
            self.assertEqual(
                attr["guardedEvents"]["estimatedColdReadTokensGuarded"], 120_000
            )
            self.assertTrue((app_dir / cg.TOKEN_SAVINGS_CACHE_FILENAME).is_file())

            with mock.patch.object(
                cg,
                "compute_token_savings_and_attribution",
                side_effect=RuntimeError("boom"),
            ):
                failed = cg.build_doctor_report(
                    plugin_root=ROOT,
                    workspace_dir=tmp,
                    user_cfg_file=ufile,
                    app_data_dir=app_dir,
                    ls_log_path=log_path,
                    now=now_ts,
                )
            self.assertIsNone(failed["tokenSavingsSummary"])
            self.assertIsNone(failed["cacheMissAttribution"])
            self.assertIsNone(failed["tokenSavingsCacheStats"])


class ClientLocaleAndLanguageSyncTests(unittest.TestCase):
    def test_antigravity_app_storage_and_argv_paths(self) -> None:
        win_env = {"APPDATA": "/fake/roaming"}
        self.assertEqual(
            cg.antigravity_app_storage_path(
                platform_name="win32", env=win_env, home=Path("/fake/home")
            ),
            Path("/fake/roaming") / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            cg.antigravity_app_storage_path(
                platform_name="win32", env={}, home=Path("/fake/home")
            ),
            Path("/fake/home") / "AppData" / "Roaming" / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            cg.antigravity_app_storage_path(
                platform_name="darwin", env={}, home=Path("/Users/demo")
            ),
            Path("/Users/demo")
            / "Library"
            / "Application Support"
            / "Antigravity"
            / "app_storage.json",
        )
        self.assertEqual(
            cg.antigravity_app_storage_path(
                platform_name="linux",
                env={"XDG_CONFIG_HOME": "/xdg/cfg"},
                home=Path("/home/demo"),
            ),
            Path("/xdg/cfg") / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            cg.antigravity_app_storage_path(
                platform_name="linux", env={}, home=Path("/home/demo")
            ),
            Path("/home/demo") / ".config" / "Antigravity" / "app_storage.json",
        )
        self.assertEqual(
            cg.antigravity_argv_path(home=Path("/home/demo")),
            Path("/home/demo") / ".antigravity" / "argv.json",
        )

    def test_strip_jsonc_comments_and_trailing_commas(self) -> None:
        raw = (
            "{\n"
            "  // leading line comment\n"
            '  "url": "http://example.com/*keep*/?a=1,]", /* inline block */\n'
            '  "escaped": "quote \\" // still inside string \\\\", // trailing comment\n'
            '  "list": [1, 2, /* comment */ ],\n'
            '  "locale": "zh-cn", // trailing comma\n'
            "}\n"
        )
        parsed = json.loads(cg._strip_jsonc_comments(raw))
        self.assertEqual(parsed["url"], "http://example.com/*keep*/?a=1,]")
        self.assertEqual(parsed["escaped"], 'quote " // still inside string \\')
        self.assertEqual(parsed["list"], [1, 2])
        self.assertEqual(parsed["locale"], "zh-cn")

    def test_normalize_client_locale_variants(self) -> None:
        for val in (
            "zh",
            "zh-CN",
            "zh_TW.UTF-8",
            '"zh-cn"',
            "'zh-Hans-CN'",
            "Chinese (Simplified)_China.936",
            "  ZH_cn@euro  ",
        ):
            with self.subTest(zh=val):
                self.assertEqual(cg._normalize_client_locale(val), "zh")

        for val in (
            "en",
            "en-US",
            "en_GB.UTF-8",
            '"en-us"',
            "'en'",
            "English_United States.1252",
            "ja",
            "ja-JP",
            "ko",
            "fr",
            "de",
            "pt-br",
        ):
            with self.subTest(en=val):
                self.assertEqual(cg._normalize_client_locale(val), "en")

        for val in (
            "",
            "   ",
            "auto",
            "system",
            "default",
            "C",
            "POSIX",
            "C.UTF-8",
            "not a valid locale!",
            None,
            123,
            [],
        ):
            with self.subTest(none=val):
                self.assertIsNone(cg._normalize_client_locale(val))

    def test_detect_antigravity_locale_precedence_guards_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            storage = tmp / "app_storage.json"
            argv = tmp / "argv.json"

            # Missing files -> None
            self.assertIsNone(cg.detect_antigravity_locale(storage, argv))

            # app_storage.json wins over argv.json
            storage.write_text(json.dumps({"agy.locale": "zh-cn"}), encoding="utf-8")
            argv.write_text(
                '// argv comment\n{"locale": "en",}\n', encoding="utf-8"
            )
            self.assertEqual(cg.detect_antigravity_locale(storage, argv), "zh")

            # Quoted value in app_storage.json wins
            storage.write_text(json.dumps({"agy.locale": '"en-us"'}), encoding="utf-8")
            argv.write_text('{"locale": "zh-cn"}', encoding="utf-8")
            self.assertEqual(cg.detect_antigravity_locale(storage, argv), "en")

            # Non-zh/en BCP-47 tag (ja / fr) maps to "en" without falling through to stale argv.json
            for tag in ("ja", "fr", "de-DE"):
                storage.write_text(json.dumps({"agy.locale": tag}), encoding="utf-8")
                argv.write_text('{"locale": "zh-cn"}', encoding="utf-8")
                self.assertEqual(cg.detect_antigravity_locale(storage, argv), "en")

            # Empty / "auto" in app_storage.json falls through to JSONC argv.json
            for unset in ("", "auto", "system"):
                storage.write_text(json.dumps({"agy.locale": unset}), encoding="utf-8")
                argv.write_text(
                    '{\n  // url inside string\n  "homepage": "http://example.com",\n  "locale": "zh-cn",\n}\n',
                    encoding="utf-8",
                )
                self.assertEqual(cg.detect_antigravity_locale(storage, argv), "zh")

            # >2 MB guard skips oversized app_storage.json and falls through to argv.json
            oversized = tmp / "big_storage.json"
            oversized.write_bytes(b" " * (cg._APP_STORAGE_MAX_BYTES + 16))
            self.assertEqual(cg.detect_antigravity_locale(oversized, argv), "zh")

            # >2 MB guard skips oversized argv.json -> None
            oversized_argv = tmp / "big_argv.json"
            oversized_argv.write_bytes(b" " * (cg._APP_STORAGE_MAX_BYTES + 16))
            self.assertIsNone(cg.detect_antigravity_locale(oversized, oversized_argv))

            # Corrupt JSON in both fails open -> None
            storage.write_text("{corrupt json", encoding="utf-8")
            argv.write_text("{{{not jsonc", encoding="utf-8")
            self.assertIsNone(cg.detect_antigravity_locale(storage, argv))

    def test_detect_os_locale_env_vars(self) -> None:
        clean_env = {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "", "LANGUAGE": ""}
        with mock.patch.dict(os.environ, {**clean_env, "LC_ALL": "zh_CN.UTF-8"}, clear=False):
            self.assertEqual(cg._detect_os_locale(), "zh")
        with mock.patch.dict(os.environ, {**clean_env, "LANG": "en_US.UTF-8"}, clear=False):
            self.assertEqual(cg._detect_os_locale(), "en")
        with mock.patch.dict(
            os.environ, {**clean_env, "LANGUAGE": ":zh_TW:en_US"}, clear=False
        ):
            self.assertEqual(cg._detect_os_locale(), "zh")
        with mock.patch.dict(
            os.environ, {**clean_env, "LANGUAGE": "fr_FR:zh_CN"}, clear=False
        ):
            self.assertEqual(cg._detect_os_locale(), "en")

    def test_detect_language_four_modes_and_neutral_inputs(self) -> None:
        # Explicit zh / en modes
        self.assertEqual(cg.detect_language("zh", "Hello world"), "zh")
        self.assertEqual(cg.detect_language("zh-CN", "Hello world"), "zh")
        self.assertEqual(cg.detect_language("en", "请帮我排查问题"), "en")
        self.assertEqual(cg.detect_language("en-US", "请帮我排查问题"), "en")

        # Client mode: client_locale > os_locale > "en", ignores user input
        self.assertEqual(
            cg.detect_language("client", "Please explain this code", client_locale="zh-cn", os_locale="en"),
            "zh",
        )
        self.assertEqual(
            cg.detect_language("client", "帮我检查这段代码", client_locale="en-US", os_locale="zh"),
            "en",
        )
        self.assertEqual(
            cg.detect_language("client", "Hello world", client_locale=None, os_locale="zh_CN.UTF-8"),
            "zh",
        )
        self.assertEqual(
            cg.detect_language("client", "帮我检查", client_locale=None, os_locale=None),
            "en",
        )

        # Auto mode: neutral input classification & fallback chain
        neutral_inputs = [
            "",
            "   ",
            "/compact",
            "/handoff next step",
            "<SYSTEM_MESSAGE>Background task completed</SYSTEM_MESSAGE>",
            "Note:\n<context_summary>Summary text here</context_summary>",
            "<subagent_result>Done</subagent_result>",
            "<background_task>ok</background_task>",
            "[System] notification arrived",
            "1",
            "ok",
            "go",
            "yes",
            "continue",
        ]
        for text in neutral_inputs:
            with self.subTest(neutral=text):
                self.assertTrue(cg._is_neutral_language_input(text))
                self.assertIsNone(cg.infer_input_language(text))
                # session_lang wins over title & client
                self.assertEqual(
                    cg.detect_language(
                        "auto", text, session_lang="zh", title="English Title", client_locale="en"
                    ),
                    "zh",
                )
                self.assertEqual(
                    cg.detect_language(
                        "auto", text, session_lang="en", title="中文会话标题", client_locale="zh"
                    ),
                    "en",
                )
                # title CJK fallback when no session_lang
                self.assertEqual(
                    cg.detect_language(
                        "auto", text, session_lang=None, title="排查缓存冷读问题", client_locale="en"
                    ),
                    "zh",
                )
                # client_locale fallback when no session_lang and no CJK title
                self.assertEqual(
                    cg.detect_language(
                        "auto", text, session_lang=None, title="Cache audit", client_locale="zh-cn"
                    ),
                    "zh",
                )
                # default "en" when nothing matches
                self.assertEqual(
                    cg.detect_language(
                        "auto", text, session_lang=None, title="", client_locale=None
                    ),
                    "en",
                )

        # Direct CJK and multi-word English prose override session/client in auto mode
        self.assertEqual(cg.infer_input_language("帮我重构这个模块"), "zh")
        self.assertEqual(cg.infer_input_language("Please refactor this module"), "en")
        self.assertEqual(
            cg.detect_language(
                "auto", "Please refactor this module", session_lang="zh", client_locale="zh"
            ),
            "en",
        )
        self.assertEqual(
            cg.detect_language(
                "auto", "帮我重构这个模块", session_lang="en", client_locale="en"
            ),
            "zh",
        )

    def test_evaluate_hook_session_sticky_title_and_client_mode_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing_log = tmp / "missing.log"
            storage = tmp / "app_storage.json"
            argv = tmp / "argv.json"
            storage.write_text(json.dumps({"agy.locale": "en"}), encoding="utf-8")

            with mock.patch.object(
                cg, "antigravity_app_storage_path", return_value=storage
            ), mock.patch.object(
                cg, "antigravity_argv_path", return_value=argv
            ), mock.patch.object(
                cg, "_detect_os_locale", return_value=None
            ):
                # 1) Turn 1 Chinese (below sweetSpot) -> Turn 2 English <SYSTEM_MESSAGE> (past sweetSpot) stays Chinese
                cid = "f1111111-1111-1111-1111-111111111111"
                app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 100_000, compactions=0)
                cfg_auto = dict(cg.DEFAULT_CONFIG, language="auto", accountSwitchGuard="off")
                turn1 = {
                    "conversationId": cid,
                    "invocationNum": 0,
                    "artifactDirectoryPath": str(art_dir),
                    "lastUserInput": "帮我分析一下这个仓库的架构",
                }
                self.assertEqual(
                    cg.evaluate_hook(turn1, cfg=cfg_auto, app_data_dir=app_dir, ls_log_path=missing_log),
                    {},
                )
                state1 = json.loads(
                    (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state1[cid]["detectedLang"], "zh")

                # Cross sweetSpot on Turn 2 with English <SYSTEM_MESSAGE>
                create_mock_env(tmp, cid, 10_000, 240_000, compactions=0)
                turn2 = dict(
                    turn1,
                    lastUserInput="<SYSTEM_MESSAGE>Background task finished cleanly</SYSTEM_MESSAGE>",
                )
                res2 = cg.evaluate_hook(
                    turn2, cfg=cfg_auto, app_data_dir=app_dir, ls_log_path=missing_log
                )
                md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("甜品区", md2)
                state2 = json.loads(
                    (art_dir / "scratch" / ".compact_guard_state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state2[cid]["detectedLang"], "zh")

                # 2) Fresh conversation with CJK title in DB + neutral input "ok" -> Chinese
                cid_title = "f2222222-2222-2222-2222-222222222222"
                app_dir_t, art_dir_t = create_mock_env(
                    tmp / "case_title", cid_title, 10_000, 240_000, compactions=0
                )
                sdb = app_dir_t / "conversation_summaries.db"
                scon = sqlite3.connect(sdb)
                scon.execute("DROP TABLE conversation_summaries")
                scon.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER)"
                )
                scon.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, 0)",
                    (cid_title, "语言同步与客户端设置"),
                )
                scon.commit()
                scon.close()
                res_title = cg.evaluate_hook(
                    {
                        "conversationId": cid_title,
                        "invocationNum": 0,
                        "artifactDirectoryPath": str(art_dir_t),
                        "lastUserInput": "ok",
                    },
                    cfg=cfg_auto,
                    app_data_dir=app_dir_t,
                    ls_log_path=missing_log,
                )
                md_title = res_title["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("甜品区", md_title)

                # 3) "client" mode follows app_storage.json agy.locale even with opposite-language user input
                storage.write_text(json.dumps({"agy.locale": "zh-cn"}), encoding="utf-8")
                cid_cli_zh = "f3333333-3333-3333-3333-333333333333"
                app_dir_c1, art_dir_c1 = create_mock_env(
                    tmp / "case_client_zh", cid_cli_zh, 10_000, 240_000, compactions=0
                )
                cfg_client = dict(cg.DEFAULT_CONFIG, language="client", accountSwitchGuard="off")
                res_c1 = cg.evaluate_hook(
                    {
                        "conversationId": cid_cli_zh,
                        "invocationNum": 0,
                        "artifactDirectoryPath": str(art_dir_c1),
                        "lastUserInput": "Please explain the entire build pipeline in detail",
                    },
                    cfg=cfg_client,
                    app_data_dir=app_dir_c1,
                    ls_log_path=missing_log,
                )
                md_c1 = res_c1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("甜品区", md_c1)

                storage.write_text(json.dumps({"agy.locale": "en-US"}), encoding="utf-8")
                cid_cli_en = "f4444444-4444-4444-4444-444444444444"
                app_dir_c2, art_dir_c2 = create_mock_env(
                    tmp / "case_client_en", cid_cli_en, 10_000, 240_000, compactions=0
                )
                res_c2 = cg.evaluate_hook(
                    {
                        "conversationId": cid_cli_en,
                        "invocationNum": 0,
                        "artifactDirectoryPath": str(art_dir_c2),
                        "lastUserInput": "请帮我详细解释一下这段代码逻辑",
                    },
                    cfg=cfg_client,
                    app_data_dir=app_dir_c2,
                    ls_log_path=missing_log,
                )
                md_c2 = res_c2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
                self.assertIn("Sweet Spot", md_c2)

    def test_cli_set_language_client_and_zero_config_bloat(self) -> None:
        self.assertEqual(cg.VALID_LANGUAGES, ("auto", "client", "zh", "en"))
        self.assertEqual(cg.DEFAULT_CONFIG["language"], "auto")
        bundled = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(set(cg.DEFAULT_CONFIG.keys()), set(bundled.keys()))
        self.assertEqual(len(cg.DEFAULT_CONFIG), 22)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ufile = td_path / "compact-guard.json"
            with redirect_stdout(io.StringIO()):
                rc = cg.run_cli_config(
                    ["--set", "language=client"],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc, 0)
            persisted = json.loads(ufile.read_text(encoding="utf-8"))
            self.assertEqual(persisted["language"], "client")
            loaded = cg.load_config(plugin_root=ROOT, workspace_dir=td_path, user_cfg_file=ufile)
            self.assertEqual(loaded["language"], "client")

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_bad = cg.run_cli_config(
                    ["--set", "language=fr"],
                    user_cfg_file=ufile,
                    workspace_dir=td_path,
                )
            self.assertEqual(rc_bad, 2)
            self.assertIn("client", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
