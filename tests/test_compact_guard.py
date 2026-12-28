"""Unit tests for Compact Guard v1.2.0 PreInvocation hook and CLI."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Optional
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


class CompactGuardTests(unittest.TestCase):
    def test_flexible_threshold_parser(self) -> None:
        self.assertEqual(cg.parse_threshold("48%", 512_000), 245_760)
        self.assertEqual(cg.parse_threshold(50, 512_000), 256_000)
        self.assertEqual(cg.parse_threshold("280K", 512_000), 280_000)
        self.assertEqual(cg.parse_threshold("0.3M", 512_000), 300_000)
        self.assertEqual(cg.parse_threshold(260_000, 512_000), 260_000)
        self.assertIsNone(cg.parse_threshold(None, 512_000))
        self.assertIsNone(cg.parse_threshold("off", 512_000))
        self.assertIsNone(cg.parse_threshold(0, 512_000))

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
            self.assertIn(
                "硬上限阈值", res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            )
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
            self.assertIn("350k", md)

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
            # Isolate from any real user config
            env["COMPACT_GUARD_CONFIG"] = str(tmp / "nonexistent-user-cfg.json")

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
            self.assertIn("甜品区", md)
            self.assertIn("250.0k / 512k", md)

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
            self.assertIn("Session aging", md2)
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
            self.assertIn("冷缓存未命中", md1)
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
                "冷缓存未命中", res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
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
                self.assertIn("44%", md)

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
            self.assertIn("35%", md)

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
            self.assertEqual(report["version"], "1.2.0")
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

            # Subprocess smoke test for --doctor
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "compact_guard.py"), "--doctor", "--cwd", str(ws_dir)],
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
            sub_report = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(sub_report["version"], "1.2.0")


if __name__ == "__main__":
    unittest.main()
