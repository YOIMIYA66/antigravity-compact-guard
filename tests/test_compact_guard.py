"""Unit tests for Compact Guard PreInvocation hook."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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
) -> tuple[Path, Path]:
    app_dir = tmpdir / "antigravity"
    conv_dir = app_dir / "conversations"
    art_dir = app_dir / "brain" / cid
    conv_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)

    # conversation_summaries.db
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

    # conversations/<cid>.db
    cdb = conv_dir / f"{cid}.db"
    con = sqlite3.connect(cdb)
    con.execute("CREATE TABLE IF NOT EXISTS gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
    con.execute("CREATE TABLE IF NOT EXISTS steps (idx INTEGER PRIMARY KEY, step_type INTEGER)")
    con.execute("DELETE FROM gen_metadata")
    con.execute("DELETE FROM steps")
    blob = build_fake_gen_metadata(uncached, cached, ctx_cap=ctx_cap)
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (blob,))
    for i in range(compactions):
        con.execute("INSERT INTO steps VALUES (?, ?)", (i, cg.COMPACTION_STEP_TYPE))
    con.commit()
    con.close()

    return app_dir, art_dir


class CompactGuardTests(unittest.TestCase):
    def test_protobuf_decoder_extracts_usage_and_cap(self) -> None:
        blob = build_fake_gen_metadata(10_000, 230_000, ctx_cap=512_000, model_name="Gemini Neon (High)")
        parsed = cg.parse_gen_metadata(blob)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["uncached"], 10_000)
        self.assertEqual(parsed["cached"], 230_000)
        self.assertEqual(parsed["totalInput"], 240_000)
        self.assertEqual(parsed["ctxCap"], 512_000)
        self.assertEqual(parsed["modelName"], "Gemini Neon (High)")
        self.assertAlmostEqual(parsed["cacheHitPct"], 230_000 / 240_000 * 100, places=2)

    def test_zero_injection_sweet_spot_and_anti_nag_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "11111111-1111-1111-1111-111111111111"
            # Below threshold (150k / 512k = 29.3%) -> silent
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 145_000, compactions=0)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "帮我检查这个模块",
            }
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

            # Cross sweet spot (240k / 512k = 46.9%) -> emits Chinese zero-injection card once
            create_mock_env(tmp, cid, 10_000, 230_000, compactions=1)
            res = cg.evaluate_hook(payload, app_data_dir=app_dir)
            self.assertIn("injectSteps", res)
            sm = res["injectSteps"][0]["systemMessage"]
            # CRITICAL: zero token injection into model prompt
            self.assertEqual(sm["systemMessage"], "")
            md = sm["metadata"]["user_markdown"]
            self.assertIn("甜品区间", md)
            self.assertIn("240.0k / 512k", md)

            # Next turn in same bucket -> MUST NOT nag again
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

            # Mid-turn tool call (invocationNum > 0) -> MUST NOT fire even at hard ceiling
            create_mock_env(tmp, cid, 10_000, 310_000, compactions=1)
            mid_payload = dict(payload, invocationNum=2)
            self.assertEqual(cg.evaluate_hook(mid_payload, app_data_dir=app_dir), {})

            # New turn at hard ceiling (320k / 512k = 62.5%) -> emits hard ceiling once
            res2 = cg.evaluate_hook(payload, app_data_dir=app_dir)
            md2 = res2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
            self.assertIn("硬上限红线", md2)
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

            # After /compact drops context to 45k (compactions=2) -> silent & state resets
            create_mock_env(tmp, cid, 5_000, 40_000, compactions=2)
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

            # Growing back to 240k in new cycle -> fires sweet spot once again
            create_mock_env(tmp, cid, 10_000, 230_000, compactions=2)
            res3 = cg.evaluate_hook(payload, app_data_dir=app_dir)
            self.assertIn("甜品区间", res3["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

    def test_handoff_aging_and_english_auto_detect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "22222222-2222-2222-2222-222222222222"
            app_dir, art_dir = create_mock_env(tmp, cid, 5_000, 50_000, compactions=4)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Let's continue refactoring the parser",
            }
            res = cg.evaluate_hook(payload, app_data_dir=app_dir)
            sm = res["injectSteps"][0]["systemMessage"]
            self.assertEqual(sm["systemMessage"], "")
            self.assertIn("Session aging", sm["metadata"]["user_markdown"])
            # Second turn does not repeat handoff notice
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

    def test_skips_subagents_and_compact_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "33333333-3333-3333-3333-333333333333"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 300_000, nesting_depth=1)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Analyze logs",
            }
            self.assertEqual(cg.evaluate_hook(payload, app_data_dir=app_dir), {})

            # Top-level conversation running /compact -> silent
            create_mock_env(tmp, cid, 10_000, 300_000, nesting_depth=0)
            compact_payload = dict(payload, lastUserInput="  /compact keep findings")
            self.assertEqual(cg.evaluate_hook(compact_payload, app_data_dir=app_dir), {})

    def test_optional_hard_brake_fires_once_then_allows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cid = "44444444-4444-4444-4444-444444444444"
            app_dir, art_dir = create_mock_env(tmp, cid, 10_000, 340_000)
            cfg = dict(cg.DEFAULT_CONFIG, hardBrake=True, hardBrakePct=65)
            payload = {
                "conversationId": cid,
                "invocationNum": 0,
                "artifactDirectoryPath": str(art_dir),
                "lastUserInput": "Continue",
            }
            res1 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertEqual(res1.get("terminationBehavior"), "terminate")
            self.assertIn("errorMessage", res1["injectSteps"][0])

            # Second attempt is NOT terminated (falls through to advisory card, then silent)
            res2 = cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir)
            self.assertNotIn("terminationBehavior", res2)
            self.assertEqual(cg.evaluate_hook(payload, cfg=cfg, app_data_dir=app_dir), {})

    def test_cli_subprocess_fail_open_on_bad_stdin(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "compact_guard.py")],
            input="not valid json {{{",
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.strip()), {})


if __name__ == "__main__":
    unittest.main()
