"""Unit tests for Compact Guard v1.8.0 Settings MCP App server."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import compact_guard as cg  # noqa: E402
import settings_mcp as sm  # noqa: E402


class SettingsMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        for key in list(os.environ):
            if (
                key.startswith("COMPACT_GUARD_")
                or key in ("PLUGIN_DATA", "PLUGIN_ROOT", "LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE")
            ):
                os.environ.pop(key, None)
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self._restore_env)
        self.tmp = Path(self._td.name)
        self.ufile = self.tmp / "user-compact-guard.json"
        os.environ["COMPACT_GUARD_CONFIG"] = str(self.ufile)
        p_storage = mock.patch.object(
            cg, "antigravity_app_storage_path", return_value=self.tmp / "missing-app-storage.json"
        )
        p_argv = mock.patch.object(
            cg, "antigravity_argv_path", return_value=self.tmp / "missing-argv.json"
        )
        p_storage.start()
        p_argv.start()
        self.addCleanup(p_storage.stop)
        self.addCleanup(p_argv.stop)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def rpc(self, method: str, params=None, req_id=1):
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        return sm.handle_request(msg)

    def call_tool(self, name: str, arguments=None, req_id=1):
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, req_id=req_id)

    def test_initialize_ping_and_notifications(self) -> None:
        res = self.rpc("initialize", {"protocolVersion": "2025-11-25"})
        result = res["result"]
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        self.assertEqual(result["capabilities"], {"tools": {}, "resources": {}})
        self.assertEqual(result["serverInfo"], {"name": "compact-guard-settings", "version": "1.8.0"})

        default_init = self.rpc("initialize", {})
        self.assertEqual(default_init["result"]["protocolVersion"], "2025-03-26")

        unknown_init = self.rpc("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(
            unknown_init["result"]["protocolVersion"],
            sm.SUPPORTED_PROTOCOL_VERSIONS[-1],
        )

        self.assertEqual(self.rpc("ping")["result"], {})

        self.assertIsNone(
            sm.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        self.assertIsNone(
            sm.handle_request({"jsonrpc": "2.0", "method": "notifications/whatever", "params": {}})
        )

        unknown = self.rpc("does/not/exist")
        self.assertEqual(unknown["error"]["code"], -32601)

    def test_tools_list_metadata_and_entrypoints(self) -> None:
        result = self.rpc("tools/list")["result"]
        tools = result["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(
            names,
            ["open_settings", "get_settings", "save_settings", "reset_settings", "test_toast"],
        )

        by_name = {tool["name"]: tool for tool in tools}
        open_tool = by_name["open_settings"]
        self.assertEqual(open_tool["title"], "Compact Guard Settings")
        self.assertEqual(open_tool["inputSchema"]["properties"]["cwd"]["type"], "string")
        self.assertFalse(open_tool["inputSchema"]["additionalProperties"])
        self.assertEqual(open_tool["_meta"]["ui"]["resourceUri"], sm.APP_URI)
        entrypoints = open_tool["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        entry_types = {entry["type"] for entry in entrypoints}
        self.assertEqual(entry_types, {"aux_pane", "global"})
        aux = next(entry for entry in entrypoints if entry["type"] == "aux_pane")
        self.assertEqual(aux["title"], "Compact Guard Settings")
        self.assertEqual(aux["tabKey"], "resourceUri")
        self.assertTrue(aux["hideFloatingComposer"])

        for name in ("get_settings", "save_settings", "reset_settings", "test_toast"):
            self.assertEqual(by_name[name]["_meta"], {"ui": {"visibility": ["app"]}})

    def test_resources_list_templates_and_read(self) -> None:
        listed = self.rpc("resources/list")["result"]["resources"]
        self.assertEqual(len(listed), 1)
        resource = listed[0]
        self.assertEqual(resource["uri"], sm.APP_URI)
        self.assertEqual(resource["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(resource["_meta"], {"ui": {"prefersBorder": False}})
        self.assertIn("name", resource)
        self.assertIn("description", resource)

        templates = self.rpc("resources/templates/list")["result"]
        self.assertEqual(templates, {"resourceTemplates": []})

        read = self.rpc("resources/read", {"uri": sm.APP_URI})["result"]
        self.assertEqual(len(read["contents"]), 1)
        content = read["contents"][0]
        self.assertEqual(content["uri"], sm.APP_URI)
        self.assertEqual(content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(content["_meta"], {"ui": {"prefersBorder": False}})
        self.assertEqual(read["_meta"], {"ui": {"prefersBorder": False}})
        self.assertIn("ui/initialize", content["text"])
        self.assertIn("<style>", content["text"])

        missing = self.rpc("resources/read", {"uri": "ui://compact-guard/missing.html"})
        self.assertEqual(missing["error"]["code"], -32002)

        unknown_tool = self.call_tool("not_a_tool")
        self.assertEqual(unknown_tool["error"]["code"], -32602)

    def test_open_and_get_settings_snapshot(self) -> None:
        opened = self.call_tool("open_settings")
        result = opened["result"]
        self.assertNotIn("isError", result)
        self.assertTrue(result["content"][0]["text"])
        snap = result["structuredContent"]
        self.assertEqual(snap["version"], "1.8.0")
        self.assertEqual(snap["effectiveConfig"]["noticeStyle"], "card")
        self.assertEqual(snap["defaults"]["sweetSpot"], "48%")
        self.assertEqual(snap["defaults"]["accountSwitchGuard"], "guard")
        self.assertEqual(snap["defaults"]["accountSwitchThreshold"], "40%")
        self.assertEqual(snap["defaults"]["modelSwitchGuard"], "guard")
        self.assertEqual(snap["defaults"]["modelSwitchThreshold"], "35%")
        self.assertEqual(snap["userConfig"], {})
        self.assertEqual(snap["userConfigPath"], str(self.ufile))
        self.assertIsInstance(snap["sources"]["envOverrides"], list)
        for key in ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt", "coldMissMinTokens", "accountSwitchThreshold", "modelSwitchThreshold"):
            self.assertIn(key, snap["resolvedAt512k"])
            entry = snap["resolvedAt512k"][key]
            self.assertEqual(set(entry.keys()), {"raw", "tokens", "label", "pct"})
        sweet = snap["resolvedAt512k"]["sweetSpot"]
        self.assertEqual(sweet["raw"], "48%")
        self.assertEqual(sweet["tokens"], 245_760)
        self.assertIn("48%", sweet["label"])
        self.assertAlmostEqual(sweet["pct"], 48.0, places=1)
        for key in ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt", "coldMissMinTokens", "accountSwitchThreshold", "modelSwitchThreshold"):
            self.assertIn(key, snap["resolvedAt200k"])
        self.assertEqual(snap["resolvedAt200k"]["accountSwitchThreshold"], {"raw": "40%", "tokens": 80_000, "label": "40% (~80k)", "pct": 40.0})
        self.assertEqual(snap["validNoticeStyles"], list(cg.VALID_NOTICE_STYLES))
        self.assertEqual(snap["validAccountSwitchModes"], list(cg.VALID_ACCOUNT_SWITCH_MODES))
        self.assertEqual(snap["validModelSwitchModes"], list(cg.VALID_MODEL_SWITCH_MODES))
        self.assertEqual(snap["modelOverrideKeys"], list(cg._MODEL_OVERRIDE_KEYS))
        self.assertIn("modelSwitchGuard", snap["modelOverrideKeys"])
        self.assertIn("modelSwitchThreshold", snap["modelOverrideKeys"])
        doctor = snap["doctor"]
        self.assertIn("siblingAutoCompactDetected", doctor)
        self.assertIn("recentConversations", doctor)
        self.assertIn("configSources", doctor)
        self.assertIn("resolvedOn512k", doctor)
        self.assertIn("accountSwitchGuard", doctor)
        self.assertIn("accountSwitchStatus", doctor)
        self.assertIn("modelSwitchGuard", doctor)
        self.assertIn("modelSwitchStatus", doctor)
        previews = snap["noticePreviews"]
        for style in ("card", "compact", "detailed", "off"):
            self.assertIn(style, previews)
            for lang in ("zh", "en"):
                entry = previews[style][lang]
                self.assertEqual(entry["style"], style)
                self.assertEqual(entry["lang"], lang)
                self.assertIn("markdown", entry)
                self.assertIn("headline", entry)
        self.assertEqual(previews["off"]["zh"]["markdown"], "")

        by_tier = snap["noticePreviewsByTier"]
        for tier in ("sweet_spot", "hard_ceiling", "cold_miss", "handoff", "account_switch", "model_switch"):
            self.assertIn(tier, by_tier)
            for style in ("card", "compact", "detailed", "off"):
                self.assertIn(style, by_tier[tier])
                for lang in ("zh", "en"):
                    entry = by_tier[tier][style][lang]
                    self.assertEqual(entry["tier"], tier)
                    self.assertEqual(entry["style"], style)
                    self.assertEqual(entry["lang"], lang)
                    if style == "off":
                        self.assertEqual(entry["markdown"], "")
                    else:
                        self.assertTrue(entry["markdown"])
        self.assertIn("Account Switch", by_tier["account_switch"]["card"]["en"]["markdown"])
        self.assertIn("换号冷读", by_tier["account_switch"]["card"]["zh"]["markdown"])
        self.assertIn("Model-Switch", by_tier["model_switch"]["card"]["en"]["markdown"])
        self.assertIn("换模型冷读", by_tier["model_switch"]["card"]["zh"]["markdown"])
        self.assertIn("\u2192", by_tier["model_switch"]["card"]["en"]["markdown"])
        self.assertIn("\u2192", by_tier["model_switch"]["card"]["zh"]["markdown"])

        loaded = self.call_tool("get_settings")
        self.assertEqual(loaded["result"]["structuredContent"]["version"], "1.8.0")
        self.assertIn("Compact Guard", loaded["result"]["content"][0]["text"])

        with mock.patch.dict(os.environ, {"COMPACT_GUARD_SWEET_SPOT": "200K"}, clear=False):
            snap_env = self.call_tool("get_settings")["result"]["structuredContent"]
            self.assertIn("COMPACT_GUARD_SWEET_SPOT", snap_env["sources"]["envOverrides"])

        with mock.patch.dict(
            os.environ,
            {"COMPACT_GUARD_SWEET_SPOT": "200K", "COMPACT_GUARD_EMPTY": "   "},
            clear=False,
        ):
            snap_env2 = self.call_tool("get_settings")["result"]["structuredContent"]
            self.assertIn("COMPACT_GUARD_SWEET_SPOT", snap_env2["sources"]["envOverrides"])
            self.assertNotIn("COMPACT_GUARD_EMPTY", snap_env2["sources"]["envOverrides"])

        ws = self.tmp / "ws-cwd"
        (ws / ".agents").mkdir(parents=True)
        (ws / ".agents" / "compact-guard.json").write_text(json.dumps({"sweetSpot": "42%"}), encoding="utf-8")
        snap_ws = self.call_tool("open_settings", {"cwd": str(ws)})["result"]["structuredContent"]
        self.assertEqual(snap_ws["cwd"], str(ws))
        self.assertEqual(snap_ws["effectiveConfig"]["sweetSpot"], "42%")

    def test_save_settings_atomic_persistence_thresholds_and_remove_keys(self) -> None:
        save = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "noticeStyle": "compact",
                    "desktopToast": True,
                    "language": "en",
                    "sweetSpot": "260K",
                    "hardCeiling": "off",
                    "maxCompactionsBeforeHandoff": 5,
                    "coldMissMaxHitPct": 15,
                },
                "thresholdsByModel": {
                    "claude": {
                        "sweetSpot": "45%",
                        "hardCeiling": "60%",
                        "coldMissMaxHitPct": 25,
                        "maxCompactionsBeforeHandoff": 5,
                    }
                },
            },
        )
        result = save["result"]
        self.assertNotIn("isError", result)
        sc = result["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertTrue(sc["saved"])
        self.assertEqual(
            sc["savedKeys"],
            sorted(
                [
                    "noticeStyle",
                    "desktopToast",
                    "language",
                    "sweetSpot",
                    "hardCeiling",
                    "maxCompactionsBeforeHandoff",
                    "coldMissMaxHitPct",
                    "thresholdsByModel",
                ]
            ),
        )
        self.assertTrue(self.ufile.is_file())
        leftovers = [p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted["noticeStyle"], "compact")
        self.assertTrue(persisted["desktopToast"])
        self.assertEqual(persisted["sweetSpot"], "260K")
        self.assertEqual(persisted["hardCeiling"], "off")
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["sweetSpot"], "45%")

        effective = cg.load_config(user_cfg_file=self.ufile, workspace_dir=self.tmp)
        self.assertEqual(effective["noticeStyle"], "compact")
        self.assertTrue(effective["desktopToast"])
        self.assertEqual(effective["sweetSpot"], "260K")
        self.assertEqual(effective["hardCeiling"], "off")
        self.assertEqual(effective["thresholdsByModel"]["claude"]["coldMissMaxHitPct"], 25)

        remove = self.call_tool(
            "save_settings",
            {
                "updates": {"skipSubagents": False},
                "removeKeys": ["desktopToast", "language"],
            },
        )["result"]["structuredContent"]
        self.assertEqual(remove["removedKeys"], ["desktopToast", "language"])
        persisted2 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertNotIn("desktopToast", persisted2)
        self.assertNotIn("language", persisted2)
        self.assertFalse(persisted2["skipSubagents"])
        self.assertEqual(remove["effectiveConfig"]["language"], "auto")
        self.assertFalse(remove["effectiveConfig"]["desktopToast"])

        # "0" threshold disables tier; empty thresholdsByModel deletes all model rules
        zero_res = self.call_tool(
            "save_settings",
            {"updates": {"sweetSpot": "0"}, "thresholdsByModel": {}},
        )["result"]["structuredContent"]
        self.assertTrue(zero_res["ok"])
        self.assertEqual(zero_res["effectiveConfig"]["sweetSpot"], "off")
        self.assertEqual(zero_res["effectiveConfig"]["thresholdsByModel"], {})

    def test_save_settings_validation_rejections(self) -> None:
        invalid_cases = [
            {"updates": {"noticeStyle": "neon-rainbow"}},
            {"updates": {"language": "fr"}},
            {"updates": {"bogusKey": 1}},
            {"updates": {"sweetSpot": "banana"}},
            {"updates": {"sweetSpot": "150%"}},
            {"updates": {"hardCeiling": ""}},
            {"updates": {"coldMissMaxHitPct": 150}},
            {"updates": {"coldMissMaxHitPct": -1}},
            {"updates": {"desktopToast": "yes"}},
            {"updates": {"maxCompactionsBeforeHandoff": -1}},
            {"updates": {"maxCompactionsBeforeHandoff": 1.5}},
            {"thresholdsByModel": {"claude": {"badKey": "x"}}},
            {"thresholdsByModel": {"": {"sweetSpot": "40%"}}},
            {"thresholdsByModel": {"claude": {"sweetSpot": "40%"}, "Claude": {"sweetSpot": "45%"}}},
            {"thresholdsByModel": {"claude": "not-an-object"}},
            {"updates": {"resetBelow": "garbage"}},
            {"updates": {"hardBrakeAt": "150%"}},
            {"updates": {"coldMissMinTokens": "not-a-token"}},
            {"updates": {"hardBrake": "true"}},
            {"updates": {"skipSubagents": 1}},
            {"updates": {"deduplicateWithAutoCompact": "yes"}},
            {"updates": {"coldMissEnabled": 0}},
            {"updates": {"accountSwitchThreshold": "150%"}},
            {"updates": {"maxCompactionsBeforeHandoff": 5.5}},
            {"updates": {"idleColdReadMinutes": 5.5}},
            {"removeKeys": ["notAKey"]},
            {"removeKeys": "desktopToast"},
            {"removeKeys": [123]},
            {"removeKeys": [None]},
            {"updates": ["not", "an", "object"]},
        ]
        for args in invalid_cases:
            with self.subTest(args=args):
                res = self.call_tool("save_settings", args)["result"]
                self.assertTrue(res.get("isError") is True)
                self.assertFalse(res["structuredContent"]["ok"])
                self.assertTrue(res["structuredContent"]["error"])
        self.assertFalse(self.ufile.exists())

        # Corrupted existing user config must not be silently overwritten
        self.ufile.write_text("{corrupt-json", encoding="utf-8")
        bad_file_res = self.call_tool("save_settings", {"updates": {"desktopToast": True}})["result"]
        self.assertTrue(bad_file_res.get("isError") is True)
        self.assertEqual(self.ufile.read_text(encoding="utf-8"), "{corrupt-json")

    def test_reset_settings_removes_user_config_file(self) -> None:
        self.call_tool("save_settings", {"updates": {"noticeStyle": "off", "desktopToast": True}})
        self.assertTrue(self.ufile.is_file())
        reset = self.call_tool("reset_settings")["result"]
        self.assertNotIn("isError", reset)
        sc = reset["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertTrue(sc["reset"])
        self.assertFalse(self.ufile.exists())

        reset_again = self.call_tool("reset_settings")["result"]
        self.assertNotIn("isError", reset_again)
        sc_again = reset_again["structuredContent"]
        self.assertTrue(sc_again["ok"])
        self.assertFalse(sc_again["reset"])
        self.assertIn("No user override file existed", reset_again["content"][0]["text"])

    def test_test_toast_respects_language_and_mocks_os_dispatch(self) -> None:
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True) as mocked:
            zh = self.call_tool("test_toast", {"language": "zh"})["result"]
            self.assertNotIn("isError", zh)
            sc_zh = zh["structuredContent"]
            self.assertTrue(sc_zh["ok"])
            self.assertTrue(sc_zh["sent"])
            self.assertIn("\u6d4b\u8bd5\u901a\u77e5", sc_zh["title"])
            self.assertIn("\u684c\u9762\u901a\u77e5", sc_zh["body"])
            mocked.assert_called_once_with(sc_zh["title"], sc_zh["body"])

            en = self.call_tool("test_toast", {"language": "en"})["result"]["structuredContent"]
            self.assertTrue(en["sent"])
            self.assertIn("Test Notification", en["title"])

        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=False):
            failed = self.call_tool("test_toast", {"language": "en"})["result"]["structuredContent"]
            self.assertTrue(failed["ok"])
            self.assertFalse(failed["sent"])

        self.call_tool("save_settings", {"updates": {"language": "zh"}})
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True) as mocked2:
            by_cfg = self.call_tool("test_toast")["result"]["structuredContent"]
            self.assertEqual(by_cfg["language"], "zh")
            self.assertIn("\u6d4b\u8bd5\u901a\u77e5", by_cfg["title"])
            mocked2.assert_called_once()

    def test_stdio_subprocess_jsonrpc_roundtrip(self) -> None:
        env = os.environ.copy()
        env["COMPACT_GUARD_CONFIG"] = str(self.ufile)
        env["APPDATA"] = str(self.tmp / "no-appdata")
        env["XDG_CONFIG_HOME"] = str(self.tmp / "no-xdg")
        env["HOME"] = str(self.tmp / "no-home")
        env["USERPROFILE"] = str(self.tmp / "no-home")
        for key in ("PLUGIN_DATA", "PLUGIN_ROOT", "LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
            env.pop(key, None)
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": sm.APP_URI},
                }
            ),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "get_settings", "arguments": {}},
                }
            ),
        ]
        proc = subprocess.run(
            [sys.executable, "-u", str(ROOT / "scripts" / "settings_mcp.py")],
            input=("\n".join(lines) + "\n").encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([resp["id"] for resp in responses], [1, 2, 3, 4])
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.8.0")
        tool_names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertIn("open_settings", tool_names)
        self.assertEqual(responses[2]["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(responses[3]["result"]["structuredContent"]["version"], "1.8.0")

    def test_node_launcher_when_node_available(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        env = os.environ.copy()
        env["COMPACT_GUARD_CONFIG"] = str(self.ufile)
        env["COMPACT_GUARD_PYTHON"] = sys.executable
        for key in ("PLUGIN_DATA", "PLUGIN_ROOT"):
            env.pop(key, None)
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": sm.APP_URI},
                }
            ),
        ]
        proc = subprocess.run(
            [node, str(ROOT / "scripts" / "mcp_launcher.mjs")],
            input=("\n".join(lines) + "\n").encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr!r}")
        responses = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([resp["id"] for resp in responses], [1, 2, 3])
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "compact-guard-settings")
        self.assertIn("open_settings", [tool["name"] for tool in responses[1]["result"]["tools"]])
        self.assertIn("ui/initialize", responses[2]["result"]["contents"][0]["text"])

    def test_html_self_contained_and_bridge_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("<script src", html)
        self.assertNotIn("<link", html)
        for marker in (
            "ui/initialize",
            "ui/notifications/initialized",
            "ui/notifications/host-context-changed",
            "ui/notifications/tool-result",
            "ui/notifications/size-changed",
            "tools/call",
            "callServerTool",
            "thresholdsByModel",
            "test_toast",
            "reset_settings",
            "save_settings",
            "get_settings",
            "session-title",
            "session-sub",
        ):
            self.assertIn(marker, html)

        manifest = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["mcpServers"]["settings"],
            {"command": "node", "args": ["${PLUGIN_ROOT}/scripts/mcp_launcher.mjs"]},
        )

    def test_snapshot_recent_conversations_include_titles(self) -> None:
        import sqlite3

        fake_home = self.tmp / "fake_home"
        app_dir = fake_home / ".gemini" / "antigravity"
        cid = "5910489e-3ece-4a14-8eb7-07e04787f75a"
        scratch = app_dir / "brain" / cid / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / ".compact_guard_state.json").write_text(
            json.dumps({cid: {"compactionCount": 2, "notified": ["sweet_spot"], "updatedAt": 1_700_000_500}}),
            encoding="utf-8",
        )
        scon = sqlite3.connect(app_dir / "conversation_summaries.db")
        scon.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER)"
        )
        scon.execute("INSERT INTO conversation_summaries VALUES (?, ?, 0)", (cid, "MCP Settings UI Handoff"))
        scon.commit()
        scon.close()

        with mock.patch.object(Path, "home", return_value=fake_home):
            snap = self.call_tool("get_settings")["result"]["structuredContent"]
        recent = snap["doctor"]["recentConversations"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["conversationIdPrefix"], cid[:8])
        self.assertEqual(recent[0]["title"], "MCP Settings UI Handoff")


    def test_save_settings_account_switch_legacy_keys_and_off_overrides(self) -> None:
        self.assertEqual(sm._validate_updates({"sweetSpotPct": "45%"}), {"sweetSpot": "45%"})
        self.assertEqual(
            sm._validate_model_overrides(
                "claude", {"sweetSpotPct": "42%", "hardCeilingPct": "off"}
            ),
            {"sweetSpot": "42%", "hardCeiling": "off"},
        )
        self.assertEqual(sm._validate_remove_keys(["sweetSpotPct"]), ["sweetSpot"])

        for raw_value in ("off", "none", "null", "false", "0"):
            self.assertEqual(sm._validate_threshold("sweetSpot", raw_value), "off")
        self.assertEqual(sm._validate_threshold("sweetSpot", 0), "off")

        res = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "accountSwitchGuard": "advise",
                    "accountSwitchThreshold": "35%",
                    "hardCeiling": "off",
                    "hardBrakePct": "75%",
                },
                "thresholdsByModel": {
                    "gemini": {
                        "accountSwitchThreshold": "28%",
                        "sweetSpotPct": "40%",
                        "hardCeiling": "none",
                    }
                },
            },
        )["result"]
        self.assertNotIn("isError", res)
        sc = res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["accountSwitchGuard"], "advise")
        self.assertEqual(sc["effectiveConfig"]["accountSwitchThreshold"], "35%")
        self.assertEqual(sc["effectiveConfig"]["hardBrakeAt"], "75%")
        self.assertEqual(sc["effectiveConfig"]["hardCeiling"], "off")
        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted["accountSwitchGuard"], "advise")
        self.assertEqual(persisted["accountSwitchThreshold"], "35%")
        self.assertEqual(persisted["hardCeiling"], "off")
        self.assertEqual(persisted["hardBrakeAt"], "75%")
        self.assertNotIn("hardBrakePct", persisted)
        gemini = persisted["thresholdsByModel"]["gemini"]
        self.assertEqual(gemini["accountSwitchThreshold"], "28%")
        self.assertEqual(gemini["sweetSpot"], "40%")
        self.assertEqual(gemini["hardCeiling"], "off")
        self.assertNotIn("sweetSpotPct", gemini)

        self.ufile.write_text(
            json.dumps({"sweetSpotPct": "47%", "desktopToast": True}), encoding="utf-8"
        )
        save_canonical = self.call_tool("save_settings", {"updates": {"sweetSpot": "44%"}})[
            "result"
        ]["structuredContent"]
        self.assertTrue(save_canonical["ok"])
        persisted2 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted2["sweetSpot"], "44%")
        self.assertNotIn("sweetSpotPct", persisted2)

        self.ufile.write_text(
            json.dumps({"sweetSpotPct": "47%", "desktopToast": True}), encoding="utf-8"
        )
        removed = self.call_tool("save_settings", {"removeKeys": ["sweetSpotPct"]})["result"][
            "structuredContent"
        ]
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["removedKeys"], ["sweetSpot"])
        persisted3 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertNotIn("sweetSpotPct", persisted3)
        self.assertNotIn("sweetSpot", persisted3)

    def test_validation_rejects_non_finite_numbers_and_invalid_guard(self) -> None:
        self.assertFalse(sm._is_number(float("inf")))
        self.assertFalse(sm._is_number(float("nan")))
        self.assertTrue(sm._is_number(3.5))
        with self.assertRaises(ValueError):
            sm._validate_threshold("sweetSpot", float("inf"))
        with self.assertRaises(ValueError):
            sm._validate_threshold("sweetSpot", float("nan"))
        with self.assertRaises(ValueError):
            sm._validate_hit_pct("coldMissMaxHitPct", float("inf"))
        with self.assertRaises(ValueError):
            sm._validate_hit_pct("coldMissMaxHitPct", float("nan"))
        self.assertEqual(sm._validate_threshold("accountSwitchThreshold", 0), "off")

        invalid_cases = [
            {"updates": {"accountSwitchGuard": "automatic"}},
            {"updates": {"accountSwitchThreshold": "garbage"}},
            {"updates": {"accountSwitchThreshold": "101%"}},
            {"updates": {"coldMissMaxHitPct": float("inf")}},
            {"updates": {"coldMissMaxHitPct": float("nan")}},
            {"updates": {"sweetSpot": float("inf")}},
            {"updates": {"sweetSpot": float("nan")}},
            {"thresholdsByModel": {"claude": {"accountSwitchThreshold": "garbage"}}},
            {"thresholdsByModel": {"claude": {"coldMissMaxHitPct": float("inf")}}},
        ]
        for args in invalid_cases:
            with self.subTest(args=str(args)):
                res = self.call_tool("save_settings", args)["result"]
                self.assertTrue(res.get("isError") is True)
                self.assertFalse(res["structuredContent"]["ok"])
        self.assertFalse(self.ufile.exists())

    def test_handle_test_toast_cwd_language_validation_and_errors(self) -> None:
        ws = self.tmp / "ws-lang"
        (ws / ".agents").mkdir(parents=True)
        (ws / ".agents" / "compact-guard.json").write_text(
            json.dumps({"language": "zh"}), encoding="utf-8"
        )
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True) as mocked:
            res = self.call_tool("test_toast", {"cwd": str(ws)})["result"]["structuredContent"]
            self.assertEqual(res["language"], "zh")
            self.assertIn("测试通知", res["title"])
            mocked.assert_called_once()

        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True):
            auto_zh = self.call_tool("test_toast", {"language": "auto", "locale": "zh-CN"})[
                "result"
            ]["structuredContent"]
            self.assertEqual(auto_zh["language"], "zh")
            auto_en = self.call_tool("test_toast", {"language": "auto", "locale": "en-US"})[
                "result"
            ]["structuredContent"]
            self.assertEqual(auto_en["language"], "en")

        with mock.patch.dict(
            os.environ,
            {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "zh_CN.UTF-8"},
            clear=False,
        ):
            with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True) as mocked_env:
                env_zh = self.call_tool("test_toast", {"language": "auto"})[
                    "result"
                ]["structuredContent"]
                self.assertEqual(env_zh["language"], "zh")
                self.assertIn("测试通知", env_zh["title"])
                mocked_env.assert_called_once()

        for bad in ("fr", "zh-cn", "garbage"):
            with self.subTest(language=bad):
                err_res = self.call_tool("test_toast", {"language": bad})["result"]
                self.assertTrue(err_res.get("isError") is True)
                self.assertFalse(err_res["structuredContent"]["ok"])
                self.assertIn("language", err_res["structuredContent"]["error"].lower())

        with self.assertRaises(sm.ToolValidationError):
            sm._tool_test_toast({"language": "fr"})

    def test_snapshot_loads_config_once_and_handles_internal_errors(self) -> None:
        real_loader = cg._load_config_with_sources
        with mock.patch.object(sm.cg, "_load_config_with_sources", wraps=real_loader) as loader:
            snap = sm.build_state_snapshot(cwd=str(self.tmp))
        self.assertEqual(loader.call_count, 1)
        self.assertEqual(snap["version"], "1.8.0")

        with mock.patch.object(sm, "_load_ui_html", side_effect=RuntimeError("boom")):
            resp = sm.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "resources/read",
                    "params": {"uri": sm.APP_URI},
                }
            )
        self.assertEqual(resp["id"], 99)
        self.assertEqual(resp["error"]["code"], -32603)
        self.assertIn("Internal error", resp["error"]["message"])
        self.assertIn("boom", resp["error"]["message"])


    def test_settings_ui_v150_polish_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('APP_VERSION = "1.8.0"', html)
        self.assertNotIn('APP_VERSION = "1.5.0"', html)
        self.assertNotIn('APP_VERSION = "1.4.0"', html)

        for marker in (
            "extractStructuredContent",
            "accountSwitchGuard",
            "accountSwitchThreshold",
            "noticePreviewsByTier",
            "pick-preview-tier",
            "set-sw-mode",
            "sw-preset",
            "mAccountSwitch",
            "probe-grid",
            "inlineMd",
            "aria-controls=\"panel-",
            "ruler-pin.stagger",
            ".ruler-pins.staggered",
            "pinList.sort",
            "hasStagger",
            "第 {n} 次登录",
            "accountSwitchLastAction",
            "badgeGuardBlocked",
            "badgeAdvised",
            "badgeSiblingDeduped",
            "badgeManualCompact",
            "sectionAccountSwitch",
            "切号冷读智能保护",
            "Account-Switch Cold-Read Guard",
            "tierSweetSpot",
            "甜品区",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("甜点区", html)

        self.assertIn('sendRequest("ui/initialize"', html)
        self.assertRegex(html, r'sendRequest\("ui/initialize"[\s\S]{0,300}?5000\)')
        self.assertIn("< 11", html)
        self.assertNotIn("第 #{n}", html)
        self.assertNotIn('w >= 62 ? "danger" : (w >= 48', html)
        self.assertNotIn("comp >= 4", html)
        self.assertIn('w >= hardPct ? "danger" : (w >= sweetPct ? "warn" : "")', html)
        self.assertIn("pctOf(state.draft.sweetSpot, sessionCap)", html)
        self.assertIn("pctOf(state.draft.hardCeiling, sessionCap)", html)
        self.assertIn("Number(c.ctxCap)", html)
        self.assertIn("Number(state.draft.maxCompactionsBeforeHandoff)", html)
        self.assertIn("@container (max-width: 520px)", html)
        self.assertIn("@media (max-width: 520px)", html)
        self.assertIn(".tab-panels, main { padding-bottom: 96px; }", html)
        self.assertIn("scroll-behavior: smooth", html)

    def test_settings_ui_inline_js_syntax(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        proc = subprocess.run(
            [
                node,
                "-e",
                "const fs=require('fs');const src=fs.readFileSync(0,'utf8');"
                "new Function(src);console.log('JS_OK');",
            ],
            input=script.encode("utf-8"),
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
        self.assertIn("JS_OK", proc.stdout.decode("utf-8", "replace"))

    def test_inline_script_blocks_parse_with_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        blocks = re.findall(r"<script>([\s\S]*?)</script>", html)
        self.assertTrue(blocks)
        for idx, script in enumerate(blocks):
            script_path = self.tmp / f"inline-settings-ui-{idx}.js"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=proc.stderr.decode("utf-8", "replace"),
            )

    def test_card_preview_headline_and_meta_split_on_closing_bold(self) -> None:
        snap = sm.build_state_snapshot()
        by_tier = snap["noticePreviewsByTier"]
        expected = {
            "hard_ceiling": (
                "Compact Guard · 硬上限",
                "Compact Guard · Hard Ceiling",
            ),
            "cold_miss": (
                "Compact Guard · 冷缓存提醒",
                "Compact Guard · Cold Cache Miss",
            ),
            "handoff": (
                "Compact Guard · 建议交接",
                "Compact Guard · Handoff Recommended",
            ),
            "account_switch": (
                "Compact Guard · 换号冷读保护",
                "Compact Guard · Account Switch Cold-Read Guard",
            ),
            "model_switch": (
                "Compact Guard · 换模型冷读保护",
                "Compact Guard · Model-Switch Cold-Read Guard",
            ),
        }
        for tier, (zh_head, en_head) in expected.items():
            with self.subTest(tier=tier):
                zh_entry = by_tier[tier]["card"]["zh"]
                en_entry = by_tier[tier]["card"]["en"]
                self.assertEqual(zh_entry["headline"], zh_head)
                self.assertEqual(en_entry["headline"], en_head)
                for entry in (zh_entry, en_entry):
                    self.assertNotIn("**", entry["headline"])
                    self.assertNotIn("`", entry["headline"])
                    self.assertNotIn("Compact Guard", entry["metaLine"])
                    self.assertNotIn("**Compact Guard", entry["metaLine"])
                    self.assertFalse(entry["metaLine"].startswith("·"))
                    self.assertTrue(entry["metaLine"].strip())
                    self.assertIn("▰", entry["metaLine"])

    def test_env_overrides_ignore_non_config_and_unknown_env_vars(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "COMPACT_GUARD_LS_LOG_PATH": "C:/tmp/language_server.log",
                "COMPACT_GUARD_UNKNOWN_SETTING": "1",
                "COMPACT_GUARD_SWEET_SPOT": "46%",
            },
            clear=False,
        ):
            snap = sm.build_state_snapshot()
        overrides = snap["sources"]["envOverrides"]
        self.assertEqual(overrides, ["COMPACT_GUARD_SWEET_SPOT"])
        self.assertNotIn("COMPACT_GUARD_LS_LOG_PATH", overrides)
        self.assertNotIn("COMPACT_GUARD_UNKNOWN_SETTING", overrides)

    def test_tier_preview_metrics_are_realistic_per_tier(self) -> None:
        by_tier = sm.build_state_snapshot()["noticePreviewsByTier"]
        cold = by_tier["cold_miss"]["card"]["en"]
        self.assertLess(cold["cacheHitPct"], 20)
        self.assertEqual(cold["usedTokens"], 200_000)
        self.assertEqual(cold["pctRounded"], 39)
        self.assertIn("8.0%", cold["metaLine"])
        self.assertIn("200.0k", cold["markdown"])

        hard = by_tier["hard_ceiling"]["card"]["en"]
        self.assertGreater(hard["pctRounded"], 62)
        self.assertEqual(hard["pctRounded"], 65)
        self.assertIn("65%", hard["metaLine"])

        handoff = by_tier["handoff"]["card"]["en"]
        self.assertGreaterEqual(handoff["compactions"], 4)
        self.assertEqual(handoff["compactions"], 4)
        self.assertIn("compactions `4`", handoff["markdown"])

        account = by_tier["account_switch"]["card"]["en"]
        self.assertEqual(account["cacheHitPct"], 0)
        self.assertEqual(account["compactions"], 1)
        self.assertEqual(by_tier["sweet_spot"]["card"]["en"]["compactions"], 1)

    def test_save_model_override_null_tombstone_suppresses_inherited_workspace_rule(self) -> None:
        ws = self.tmp / "ws-tombstone"
        (ws / ".agents").mkdir(parents=True)
        (ws / ".agents" / "compact-guard.json").write_text(
            json.dumps({"thresholdsByModel": {"claude": {"sweetSpot": "45%"}}}),
            encoding="utf-8",
        )
        snap = self.call_tool("get_settings", {"cwd": str(ws)})["result"]["structuredContent"]
        self.assertIn("claude", snap["effectiveConfig"]["thresholdsByModel"])
        self.assertNotIn("claude", snap["userConfig"].get("thresholdsByModel", {}))

        self.assertEqual(sm._validate_thresholds_by_model({"claude": None}), {"claude": None})

        save = self.call_tool(
            "save_settings",
            {"thresholdsByModel": {"claude": None}, "cwd": str(ws)},
        )["result"]
        self.assertNotIn("isError", save)
        sc = save["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertNotIn("claude", sc["effectiveConfig"]["thresholdsByModel"])

        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertIn("claude", persisted["thresholdsByModel"])
        self.assertIsNone(persisted["thresholdsByModel"]["claude"])
        reloaded = cg.load_config(user_cfg_file=self.ufile, workspace_dir=ws)
        self.assertNotIn("claude", reloaded["thresholdsByModel"])

    def test_save_settings_idle_cold_read_keys_and_model_overrides(self) -> None:
        self.assertEqual(sm._validate_update_value("idleColdReadMinutes", "off"), 0)
        self.assertEqual(sm._validate_update_value("idleColdReadMinutes", 25), 25)
        self.assertEqual(sm._validate_update_value("idleColdReadMode", "guard"), "guard")
        self.assertEqual(
            sm._validate_model_overrides(
                "claude",
                {"idleColdReadThreshold": "30%", "idleColdReadMinutes": 45},
            ),
            {"idleColdReadThreshold": "30%", "idleColdReadMinutes": 45},
        )
        self.assertEqual(
            sm._validate_model_overrides("claude", {"idleColdReadMinutes": "off"}),
            {"idleColdReadMinutes": 0},
        )

        invalid_cases = [
            {"updates": {"idleColdReadMinutes": -1}},
            {"updates": {"idleColdReadMinutes": 1441}},
            {"updates": {"idleColdReadMinutes": 9999}},
            {"updates": {"idleColdReadMinutes": 1.5}},
            {"updates": {"idleColdReadMinutes": "soon"}},
            {"updates": {"idleColdReadMode": "automatic"}},
            {"updates": {"idleColdReadThreshold": "garbage"}},
            {"thresholdsByModel": {"claude": {"idleColdReadMinutes": -1}}},
            {"thresholdsByModel": {"claude": {"idleColdReadMinutes": 9999}}},
            {"thresholdsByModel": {"claude": {"idleColdReadThreshold": "garbage"}}},
        ]
        for args in invalid_cases:
            with self.subTest(args=str(args)):
                res = self.call_tool("save_settings", args)["result"]
                self.assertTrue(res.get("isError") is True)
                self.assertFalse(res["structuredContent"]["ok"])
                self.assertTrue(res["structuredContent"]["error"])
        self.assertFalse(self.ufile.exists())

        saved = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "idleColdReadMinutes": 30,
                    "idleColdReadMode": "guard",
                    "idleColdReadThreshold": "40%",
                },
                "thresholdsByModel": {
                    "claude": {
                        "idleColdReadThreshold": "30%",
                        "idleColdReadMinutes": 15,
                    }
                },
            },
        )["result"]
        self.assertNotIn("isError", saved)
        sc = saved["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["idleColdReadMinutes"], 30)
        self.assertEqual(sc["effectiveConfig"]["idleColdReadMode"], "guard")
        self.assertEqual(sc["effectiveConfig"]["idleColdReadThreshold"], "40%")
        self.assertEqual(sc["effectiveConfig"]["thresholdsByModel"]["claude"]["idleColdReadMinutes"], 15)
        self.assertEqual(sc["effectiveConfig"]["thresholdsByModel"]["claude"]["idleColdReadThreshold"], "30%")
        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted["idleColdReadMinutes"], 30)
        self.assertEqual(persisted["idleColdReadMode"], "guard")
        self.assertEqual(persisted["idleColdReadThreshold"], "40%")
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["idleColdReadMinutes"], 15)
        reloaded = cg.load_config(user_cfg_file=self.ufile, workspace_dir=self.tmp)
        self.assertEqual(reloaded["idleColdReadMinutes"], 30)
        self.assertEqual(reloaded["idleColdReadMode"], "guard")
        self.assertEqual(reloaded["idleColdReadThreshold"], "40%")

        removed = self.call_tool(
            "save_settings",
            {
                "removeKeys": [
                    "idleColdReadMinutes",
                    "idleColdReadMode",
                    "idleColdReadThreshold",
                ],
                "updates": {"idleColdReadMinutes": "off"},
            },
        )["result"]["structuredContent"]
        self.assertTrue(removed["ok"])
        self.assertIn("idleColdReadMinutes", removed["removedKeys"])
        self.assertEqual(removed["effectiveConfig"]["idleColdReadMode"], "advise")
        self.assertEqual(removed["effectiveConfig"]["idleColdReadThreshold"], "35%")
        self.assertEqual(removed["effectiveConfig"]["idleColdReadMinutes"], 0)
        persisted2 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertIn("idleColdReadMinutes", persisted2)
        self.assertEqual(persisted2["idleColdReadMinutes"], 0)
        for key in ("idleColdReadMode", "idleColdReadThreshold"):
            self.assertNotIn(key, persisted2)

    def test_snapshot_v160_idle_preview_diagnostics_and_fast_save(self) -> None:
        snap = self.call_tool("get_settings")["result"]["structuredContent"]
        for key in (
            "idleColdReadStatus",
            "recentHistory",
            "historySummary",
            "healthWarnings",
        ):
            self.assertIn(key, snap)
            self.assertIn(key, snap["doctor"])
        idle_status = snap["doctor"]["idleColdReadStatus"]
        self.assertEqual(idle_status["mode"], "advise")
        self.assertEqual(idle_status["minutes"], 0)
        self.assertEqual(idle_status["threshold"], "35%")
        self.assertEqual(idle_status["resolvedOn512k"], 179_200)
        self.assertEqual(idle_status["resolvedOn200k"], 70_000)
        self.assertEqual(
            set(snap["doctor"]["historySummary"].keys()),
            {"totalEvents", "advisories", "coldReadsGuarded", "handoffs"},
        )
        for key in ("idleColdReadThreshold",):
            self.assertIn(key, snap["resolvedAt512k"])
            self.assertIn(key, snap["resolvedAt200k"])

        by_tier = snap["noticePreviewsByTier"]
        self.assertIn("idle_cold_read", by_tier)
        for style in ("card", "compact", "detailed", "off"):
            self.assertIn(style, by_tier["idle_cold_read"])
            for lang in ("zh", "en"):
                entry = by_tier["idle_cold_read"][style][lang]
                self.assertEqual(entry["tier"], "idle_cold_read")
                self.assertEqual(entry["style"], style)
                if style == "off":
                    self.assertEqual(entry["markdown"], "")
                else:
                    self.assertTrue(entry["markdown"])
        idle_card_en = by_tier["idle_cold_read"]["card"]["en"]
        self.assertEqual(idle_card_en["usedTokens"], 200_000)
        self.assertEqual(idle_card_en["ctxCap"], 512_000)
        self.assertEqual(idle_card_en["cacheHitPct"], 0)
        self.assertEqual(idle_card_en["compactions"], 1)
        self.assertEqual(idle_card_en["pctRounded"], 39)
        self.assertIn("Idle Cold-Read", idle_card_en["headline"])
        self.assertIn("idle 25m", idle_card_en["markdown"])
        self.assertEqual(
            by_tier["idle_cold_read"]["card"]["zh"]["headline"],
            "Compact Guard · 闲置冷读提醒",
        )

        with mock.patch.object(
            sm.cg,
            "build_doctor_report",
            side_effect=AssertionError("includeDoctor=false must not rescan doctor"),
        ):
            fast = self.call_tool(
                "save_settings",
                {
                    "updates": {
                        "idleColdReadMinutes": 15,
                        "idleColdReadMode": "guard",
                    },
                    "includeDoctor": False,
                },
            )["result"]
        self.assertNotIn("isError", fast)
        sc = fast["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["idleColdReadMinutes"], 15)
        self.assertEqual(sc["effectiveConfig"]["idleColdReadMode"], "guard")
        self.assertIsInstance(sc["healthWarnings"], list)
        self.assertEqual(sc["doctor"]["healthWarnings"], sc["healthWarnings"])
        self.assertEqual(sc["doctor"]["idleColdReadStatus"]["minutes"], 15)
        self.assertEqual(sc["doctor"]["recentConversations"], [])
        self.assertEqual(sc["recentHistory"], [])
        self.assertIn("idle_cold_read", sc["noticePreviewsByTier"])

        warn_save = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "idleColdReadMinutes": 15,
                    "idleColdReadMode": "off",
                },
                "includeDoctor": False,
            },
        )["result"]["structuredContent"]
        codes = [w.get("code") for w in warn_save["healthWarnings"]]
        self.assertIn("idle_mode_off_with_minutes", codes)

        bad_flag = self.call_tool(
            "save_settings",
            {"updates": {"idleColdReadMinutes": 10}, "includeDoctor": "no"},
        )["result"]
        self.assertTrue(bad_flag.get("isError") is True)

    def test_settings_ui_v160_markers_and_node_check(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        for marker in (
            "200K",
            "512K",
            "1M",
            "RULER_SCALES",
            "set-ruler-scale",
            "idleColdReadMinutes",
            "idleColdReadMode",
            "idleColdReadThreshold",
            "sectionIdleColdRead",
            "set-idle-mode",
            "idle-minutes-preset",
            "idle-threshold-preset",
            "healthWarnings",
            "historySummary",
            "recentHistory",
            "Copy Diagnostics",
            "copy-diagnostics",
            "toggle-aux-pane",
            "tab-dot-dirty",
            "data-tab-dot",
            "syncTabDots",
            "tabDirtyMap",
            "has-overflow",
            "previewSample",
            "draftPreviewEntry",
            "tierIdleColdRead",
            "Idle Cold-Read",
            "idle_cold_read",
            "sw-flow",
            "sw-exempt",
            "/compact always exempt",
            "focusFooterStatusIfSaveDisabled",
            "cacheWarm",
            "cacheCold",
        ):
            self.assertIn(marker, html)

        self.assertNotIn("①", html)
        self.assertNotIn("1\ufe0f\u20e3", html)
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = html.split("<script>", 1)[1].split("</script>", 1)[0]
        script_path = self.tmp / "inline-settings-ui-v160.js"
        script_path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))


    def test_save_settings_numeric_floats_precedence_and_idle_model_mode(self) -> None:
        self.assertEqual(sm._validate_int("maxCompactionsBeforeHandoff", 5.0), 5)
        self.assertEqual(sm._validate_idle_minutes("idleColdReadMinutes", 5.0), 5)
        with self.assertRaises(sm.ToolValidationError):
            sm._validate_int("maxCompactionsBeforeHandoff", 5.5)
        with self.assertRaises(sm.ToolValidationError):
            sm._validate_idle_minutes("idleColdReadMinutes", 5.5)
        with self.assertRaises(sm.ToolValidationError):
            sm._validate_int("maxCompactionsBeforeHandoff", True)
        with self.assertRaises(sm.ToolValidationError):
            sm._validate_idle_minutes("idleColdReadMinutes", float("nan"))
        with self.assertRaises(sm.ToolValidationError):
            sm._validate_idle_minutes("idleColdReadMinutes", float("inf"))

        saved = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "maxCompactionsBeforeHandoff": 5.0,
                    "idleColdReadMinutes": 15.0,
                    "desktopToast": True,
                },
                "thresholdsByModel": {
                    "claude": {
                        "idleColdReadMode": "guard",
                        "idleColdReadMinutes": 10.0,
                    }
                },
            },
        )["result"]
        self.assertNotIn("isError", saved)
        sc = saved["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["maxCompactionsBeforeHandoff"], 5)
        self.assertEqual(sc["effectiveConfig"]["idleColdReadMinutes"], 15)
        self.assertEqual(
            sc["effectiveConfig"]["thresholdsByModel"]["claude"]["idleColdReadMode"],
            "guard",
        )
        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertIs(type(persisted["maxCompactionsBeforeHandoff"]), int)
        self.assertIs(type(persisted["idleColdReadMinutes"]), int)
        self.assertIs(type(persisted["thresholdsByModel"]["claude"]["idleColdReadMinutes"]), int)
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["idleColdReadMode"], "guard")

        res = self.call_tool(
            "save_settings",
            {
                "removeKeys": ["desktopToast", "idleColdReadMode"],
                "updates": {"desktopToast": False, "idleColdReadMode": "advise"},
            },
        )["result"]["structuredContent"]
        self.assertTrue(res["ok"])
        self.assertEqual(res["removedKeys"], ["desktopToast", "idleColdReadMode"])
        self.assertFalse(res["effectiveConfig"]["desktopToast"])
        self.assertEqual(res["effectiveConfig"]["idleColdReadMode"], "advise")
        persisted2 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertIn("desktopToast", persisted2)
        self.assertFalse(persisted2["desktopToast"])
        self.assertEqual(persisted2["idleColdReadMode"], "advise")

        removed = self.call_tool(
            "save_settings", {"removeKeys": ["desktopToast"]}
        )["result"]["structuredContent"]
        self.assertTrue(removed["ok"])
        persisted3 = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertNotIn("desktopToast", persisted3)

        bad_model_mode = self.call_tool(
            "save_settings",
            {"thresholdsByModel": {"claude": {"idleColdReadMode": "automatic"}}},
        )["result"]
        self.assertTrue(bad_model_mode.get("isError") is True)

    def test_snapshot_v161_contract_fields_and_mode_previews(self) -> None:
        ws = self.tmp / "ws-contract"
        (ws / ".agents").mkdir(parents=True)
        (ws / ".agents" / "compact-guard.json").write_text(
            json.dumps({"thresholdsByModel": {"Claude": {"sweetSpot": "45%"}}}),
            encoding="utf-8",
        )
        self.call_tool(
            "save_settings",
            {
                "updates": {"thresholdsByModel": {"claude": {"sweetSpot": "40%"}}},
                "cwd": str(ws),
            },
        )
        loaded = self.call_tool("get_settings", {"cwd": str(ws)})["result"]
        snap = loaded["structuredContent"]
        self.assertEqual(snap["version"], "1.8.0")
        self.assertIn("Idle cold-read", loaded["content"][0]["text"])
        self.assertIn("resolvedAt1M", snap)
        for key in (
            "sweetSpot",
            "hardCeiling",
            "resetBelow",
            "hardBrakeAt",
            "coldMissMinTokens",
            "accountSwitchThreshold",
            "idleColdReadThreshold",
        ):
            self.assertIn(key, snap["resolvedAt1M"])
        self.assertEqual(snap["resolvedAt1M"]["sweetSpot"]["tokens"], 480_000)
        self.assertEqual(snap["validIdleColdReadModes"], ["advise", "guard", "off"])
        lower_layer = [k.lower() for k in snap["lowerLayerModelKeys"]]
        self.assertIn("claude", lower_layer)
        self.assertIn("claude", snap["userConfig"]["thresholdsByModel"])

        by_mode = snap["noticePreviewsByMode"]
        for tier in ("account_switch", "idle_cold_read"):
            self.assertIn(tier, by_mode)
            for mode in ("guard", "advise"):
                self.assertIn(mode, by_mode[tier])
                for style in ("card", "compact", "detailed", "off"):
                    self.assertIn(style, by_mode[tier][mode])
                    for lang in ("zh", "en"):
                        self.assertIn(lang, by_mode[tier][mode][style])

        guard_card = by_mode["account_switch"]["guard"]["card"]["en"]
        advise_card = by_mode["account_switch"]["advise"]["card"]["en"]
        self.assertNotEqual(guard_card["markdown"], advise_card["markdown"])
        self.assertIn("Guard", guard_card["headline"])
        self.assertIn("Alert", advise_card["headline"])
        self.assertIn("advise", advise_card["markdown"].lower())
        idle_guard = by_mode["idle_cold_read"]["guard"]["card"]["en"]
        idle_advise = by_mode["idle_cold_read"]["advise"]["card"]["en"]
        self.assertNotEqual(idle_guard["markdown"], idle_advise["markdown"])
        self.assertIn("Guard", idle_guard["headline"])
        self.assertIn("Alert", idle_advise["headline"])
        self.assertNotIn("advise", idle_guard["markdown"].lower())

    def test_mcp_launcher_hardening(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        launcher = str(ROOT / "scripts" / "mcp_launcher.mjs")
        check = subprocess.run(
            [node, "--check", launcher],
            capture_output=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(check.returncode, 0, msg=check.stderr.decode("utf-8", "replace"))

        env = os.environ.copy()
        env["COMPACT_GUARD_CONFIG"] = str(self.ufile)
        env["COMPACT_GUARD_PYTHON"] = '"' + sys.executable + '"'
        for key in ("PLUGIN_DATA", "PLUGIN_ROOT"):
            env.pop(key, None)
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        ]
        quoted = subprocess.run(
            [node, launcher],
            input=("\n".join(lines) + "\n").encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(quoted.returncode, 0, msg=f"stderr={quoted.stderr!r}")
        resp = json.loads(quoted.stdout.decode("utf-8").splitlines()[0])
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["serverInfo"]["name"], "compact-guard-settings")

        if sys.platform == "darwin" and any(
            Path(p).exists() for p in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3")
        ):
            self.skipTest("absolute darwin Python fallbacks exist on this host")
        empty_path = self.tmp / "empty-bin"
        empty_path.mkdir()
        fail_env = env.copy()
        fail_env["PATH"] = str(empty_path)
        fail_env["COMPACT_GUARD_PYTHON"] = str(self.tmp / "missing-python")
        missing = subprocess.run(
            [node, launcher],
            input=b"",
            capture_output=True,
            env=fail_env,
            timeout=30,
            check=False,
        )
        self.assertNotEqual(missing.returncode, 0)
        stderr_text = missing.stderr.decode("utf-8", "replace")
        self.assertIn("Python >= 3.9 was not found", stderr_text)
        self.assertIn("Tried:", stderr_text)

    def test_settings_ui_behavioral_helpers_in_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.env.CG_HTML_PATH, "utf8");
const scriptStart = html.indexOf("<script>");
const scriptEnd = html.indexOf("</script>", scriptStart);
const script = html.slice(scriptStart + "<script>".length, scriptEnd);
function assert(cond, msg) { if (!cond) { console.error("ASSERT: " + msg); process.exit(1); } }
const verMatch = /var APP_VERSION = "([^"]+)";/.exec(script);
assert(verMatch && verMatch[1] === "1.8.0", "APP_VERSION must be 1.8.0");
const i18nStart = script.indexOf("var I18N = ");
const i18nEnd = script.indexOf("var state = {", i18nStart);
assert(i18nStart !== -1 && i18nEnd !== -1, "I18N block not found");
const i18nCtx = {};
vm.runInNewContext(script.slice(i18nStart, i18nEnd) + "\nglobalThis.__I18N = I18N;", i18nCtx);
const enKeys = Object.keys(i18nCtx.__I18N.en).sort();
const zhKeys = Object.keys(i18nCtx.__I18N.zh).sort();
assert(JSON.stringify(enKeys) === JSON.stringify(zhKeys), "I18N en/zh key parity mismatch");
function extractFunction(name) {
  const idx = script.indexOf("function " + name + "(");
  assert(idx !== -1, "missing function " + name);
  const brace = script.indexOf("{", idx);
  let depth = 0;
  for (let i = brace; i < script.length; i++) {
    const ch = script[i];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return script.slice(idx, i + 1);
    }
  }
  assert(false, "unterminated function " + name);
}
const sampleCtx = {
  state: { draft: { idleColdReadMinutes: 0 }, baseline: { idleColdReadMinutes: 0 }, snapshot: null, uiLang: "en" },
  previewLang: function () { return "en"; },
  previewSampleMetrics: function () {
    return { usedTokens: 250000, ctxCap: 512000, cacheHitPct: 88.0, compactions: 1, pct: 48.8, idleMinutes: 25 };
  }
};
vm.runInNewContext(extractFunction("previewSampleText") + "\nglobalThis.__previewSampleText = previewSampleText;", sampleCtx);
const enSample = sampleCtx.__previewSampleText("sweet_spot", "en");
const zhSample = sampleCtx.__previewSampleText("sweet_spot", "zh");
assert(enSample.indexOf("%%") === -1 && enSample.indexOf("(49%)") !== -1, "EN sample percent issue: " + enSample);
assert(zhSample.indexOf("%%") === -1 && zhSample.indexOf("(49%)") !== -1, "ZH sample percent issue: " + zhSample);
const uriCtx = {};
vm.runInNewContext(extractFunction("pathToFileUri") + "\nglobalThis.__pathToFileUri = pathToFileUri;", uriCtx);
const pathToFileUri = uriCtx.__pathToFileUri;
assert(pathToFileUri("C:\\Users\\Me\\My File.json") === "file:///C:/Users/Me/My%20File.json", "drive: " + pathToFileUri("C:\\Users\\Me\\My File.json"));
assert(pathToFileUri("\\\\server\\share\\dir\\a b #?.json") === "file://server/share/dir/a%20b%20%23%3F.json", "UNC: " + pathToFileUri("\\\\server\\share\\dir\\a b #?.json"));
assert(pathToFileUri("~/.gemini/config/compact-guard.json") === "", "tilde must be rejected");
assert(pathToFileUri("/home/u/100% config.json") === "file:///home/u/100%25%20config.json", "percent: " + pathToFileUri("/home/u/100% config.json"));
console.log("UI_BEHAVIOR_OK");
"""
        env = os.environ.copy()
        env["CG_HTML_PATH"] = str(ROOT / "assets" / "settings-ui.html")
        proc = subprocess.run(
            [node, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
        self.assertIn("UI_BEHAVIOR_OK", proc.stdout.decode("utf-8", "replace"))

    def test_settings_ui_hardening_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        for marker in (
            "noticePreviewsByMode",
            "lowerLayerModelKeys",
            "data-tab-warn",
            "tab-dot-warn",
            "diagWarnNote",
            "data-badge=\"idleColdReadMinutes\"",
            "copyFallback",
            "copyFallbackInput",
            "parseColorLuminance",
            "resolvedAt1M",
            "idleColdReadMode",
            "copyDiagnosticsExecCommand",
            "openConfigOpened",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("background: #dc2626", html)
        self.assertIn(".btn-danger-ghost.armed { background: var(--danger)", html)
        self.assertIn("var(--font-mono", html)
        self.assertIn("Number(c.ctxCap)", html)
        self.assertIn("idleColdReadLastAction", html)
        self.assertIn("idleColdReadLastMinutes", html)

    def test_settings_ui_idle_badge_and_danger_contrast_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn('idleAction === "idle_blocked"', html)
        self.assertIn('idleAction === "idle_advised"', html)
        self.assertIn('idleAction !== "suppressed_by_switch"', html)
        self.assertNotIn('idleAction === "guard_blocked"', html)
        self.assertNotIn('idleAction === "advised"', html)
        self.assertIn("--danger-fg: #ffffff;", html)
        self.assertIn("--danger-fg: #0f1318;", html)
        self.assertIn(
            ".btn-danger-ghost.armed { background: var(--danger); color: var(--danger-fg);",
            html,
        )
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("plugin_version", ci)
        self.assertNotIn("serverInfo']['version'] == '1.8.0'", ci)

    def test_save_and_reset_settings_use_locked_file_and_reset_retries(self) -> None:
        lock_paths: list[Path] = []
        real_locked = cg._locked_file

        def spy_locked(path: Path):
            lock_paths.append(Path(path))
            return real_locked(path)

        with mock.patch.object(cg, "_locked_file", side_effect=spy_locked):
            save = self.call_tool(
                "save_settings", {"updates": {"noticeStyle": "compact"}}
            )["result"]
            self.assertNotIn("isError", save)
            self.assertEqual(save["structuredContent"]["effectiveConfig"]["noticeStyle"], "compact")
            self.assertIn(self.ufile, lock_paths)
            save2 = self.call_tool(
                "save_settings", {"updates": {"desktopToast": True}}
            )["result"]
            self.assertNotIn("isError", save2)
            self.assertEqual(
                json.loads(self.ufile.read_text(encoding="utf-8"))["desktopToast"], True
            )
            lock_paths.clear()

            real_unlink = Path.unlink
            attempts = {"n": 0}

            def flaky_unlink(self_path, *args, **kwargs):
                if self_path == self.ufile:
                    attempts["n"] += 1
                    if attempts["n"] < 3:
                        raise PermissionError("locked")
                return real_unlink(self_path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", flaky_unlink), mock.patch.object(
                sm.time, "sleep"
            ):
                reset = self.call_tool("reset_settings")["result"]
            self.assertNotIn("isError", reset)
            self.assertTrue(reset["structuredContent"]["reset"])
            self.assertEqual(attempts["n"], 3)
            self.assertFalse(self.ufile.exists())
            self.assertIn(self.ufile, lock_paths)

    def test_plugin_data_model_keys_emit_null_tombstone(self) -> None:
        ws = self.tmp / "ws-plugin-data"
        ws.mkdir()
        pd = self.tmp / "plugin-data"
        pd.mkdir()
        (pd / "config.json").write_text(
            json.dumps({"thresholdsByModel": {"claude": {"sweetSpot": "45%"}}}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"PLUGIN_DATA": str(pd)}, clear=False):
            snap = self.call_tool("get_settings", {"cwd": str(ws)})["result"][
                "structuredContent"
            ]
            self.assertIn("claude", [k.lower() for k in snap["lowerLayerModelKeys"]])
            self.assertIn(
                "claude",
                [k.lower() for k in snap["effectiveConfig"]["thresholdsByModel"]],
            )
            save = self.call_tool(
                "save_settings",
                {"thresholdsByModel": {"claude": None}, "cwd": str(ws)},
            )["result"]
            self.assertNotIn("isError", save)
            sc = save["structuredContent"]
            self.assertTrue(sc["ok"])
            self.assertNotIn(
                "claude",
                [k.lower() for k in sc["effectiveConfig"]["thresholdsByModel"]],
            )
            persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
            self.assertIn("claude", persisted["thresholdsByModel"])
            self.assertIsNone(persisted["thresholdsByModel"]["claude"])

    def test_hidden_tab_panels_do_not_intercept_pointer_events(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertIn(
            ".tab-panels { display: grid; grid-template-columns: minmax(0, 1fr); align-items: start; }",
            html,
        )
        self.assertIn(
            ".tab-panel[hidden] { pointer-events: none; z-index: -1; }",
            html,
        )


    def test_get_settings_include_doctor_fast_path_and_schema(self) -> None:
        tools = self.rpc("tools/list")["result"]["tools"]
        get_tool = next(tool for tool in tools if tool["name"] == "get_settings")
        props = get_tool["inputSchema"]["properties"]
        self.assertIn("includeDoctor", props)
        self.assertEqual(props["includeDoctor"]["type"], "boolean")
        self.assertFalse(get_tool["inputSchema"]["additionalProperties"])

        with mock.patch.object(
            sm.cg,
            "build_doctor_report",
            side_effect=AssertionError("includeDoctor=false must skip doctor"),
        ):
            fast = self.call_tool("get_settings", {"includeDoctor": False})["result"]
        self.assertNotIn("isError", fast)
        sc = fast["structuredContent"]
        self.assertTrue(sc["doctorDeferred"])
        self.assertEqual(sc["doctor"]["recentConversations"], [])
        self.assertEqual(sc["doctor"]["recentHistory"], [])
        self.assertIsInstance(sc["healthWarnings"], list)
        self.assertEqual(sc["doctor"]["healthWarnings"], sc["healthWarnings"])
        self.assertEqual(sc["version"], "1.8.0")

        with mock.patch.object(
            sm.cg, "build_doctor_report", wraps=sm.cg.build_doctor_report
        ) as spy:
            full = self.call_tool("get_settings")["result"]["structuredContent"]
        self.assertGreaterEqual(spy.call_count, 1)
        self.assertFalse(full["doctorDeferred"])
        self.assertIn("lastCallTsProbe", full["doctor"])

        bad = self.call_tool("get_settings", {"includeDoctor": "no"})["result"]
        self.assertTrue(bad.get("isError") is True)

    def test_version_1_8_0_parity_across_allowed_artifacts(self) -> None:
        plugin = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        self.assertEqual(plugin["version"], "1.8.0")
        self.assertEqual(cg.VERSION, "1.8.0")
        self.assertEqual(sm.VERSION, "1.8.0")
        self.assertIn('APP_VERSION = "1.8.0"', html)
        for rel in ("README.md", "README_zh.md", "skills/compact-guard/SKILL.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("1.8.0", text, rel)
            self.assertNotIn("1.6.2 visual", text, rel)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Auto-Compact v1.7.2", readme)
        self.assertIn("## What's New in v1.8.0", readme)
        self.assertIn("#visual-settings-panel-mcp-app-v180", readme)
        self.assertIn("Visual Settings Panel (MCP App, v1.8.0)", readme)
        readme_zh = (ROOT / "README_zh.md").read_text(encoding="utf-8")
        self.assertIn("## v1.8.0 重点升级", readme_zh)
        self.assertIn("#可视化设置面板mcp-app-v180", readme_zh)
        self.assertIn("可视化设置面板（MCP App v1.8.0）", readme_zh)

    def test_token_savings_exposure_fast_path_and_snapshot_text(self) -> None:
        fake_summary = {
            "last7d": {
                "conversations": 1,
                "compactedConversations": 1,
                "compactions": 1,
                "matchedDrops": 1,
                "positiveRoiDrops": 1,
                "positiveRoiPct": 100.0,
                "llmCalls": 6,
                "totalInput": 925_000,
                "cachedInput": 885_000,
                "uncachedInput": 40_000,
                "cacheHitPct": 95.7,
                "grossInputAvoided": 900_000,
                "netUncachedEquivSaved": 25_000,
            },
            "last30d": {
                "conversations": 3,
                "compactedConversations": 2,
                "compactions": 5,
                "matchedDrops": 4,
                "positiveRoiDrops": 3,
                "positiveRoiPct": 75.0,
                "llmCalls": 40,
                "totalInput": 1_000_000,
                "cachedInput": 800_000,
                "uncachedInput": 200_000,
                "cacheHitPct": 80.0,
                "grossInputAvoided": 12_400_000,
                "netUncachedEquivSaved": 450_000,
            },
            "lifetime": {
                "conversations": 3,
                "compactedConversations": 2,
                "compactions": 5,
                "matchedDrops": 4,
                "positiveRoiDrops": 3,
                "positiveRoiPct": 75.0,
                "llmCalls": 40,
                "totalInput": 1_000_000,
                "cachedInput": 800_000,
                "uncachedInput": 200_000,
                "cacheHitPct": 80.0,
                "grossInputAvoided": 12_400_000,
                "netUncachedEquivSaved": 450_000,
            },
            "methodology": "dual_metric_uncached_equiv",
        }
        bucket_names = (
            "newContent",
            "compactionRebuild",
            "modelSwitch",
            "accountSwitch",
            "idleTtlOrCold",
        )
        fake_attribution = {
            "totalUncached": 200_000,
            "buckets": {
                name: {"calls": 1, "uncached": 40_000, "sharePct": 20.0}
                for name in bucket_names
            },
            "guardedEvents": {
                "accountSwitchBlocked": 1,
                "accountSwitchAdvised": 1,
                "modelSwitchBlocked": 0,
                "modelSwitchAdvised": 0,
                "idleBlocked": 0,
                "idleAdvised": 0,
                "totalColdReadsGuarded": 3,
                "estimatedColdReadTokensGuarded": 320_000,
            },
        }
        fake_doctor = {
            "version": cg.VERSION,
            "tokenSavingsSummary": fake_summary,
            "cacheMissAttribution": fake_attribution,
            "tokenSavingsCacheStats": {
                "scannedDbs": 0,
                "cachedDbs": 3,
                "totalDbs": 3,
            },
        }

        with mock.patch.object(
            sm.cg, "build_doctor_report", return_value=dict(fake_doctor)
        ):
            snap = sm.build_state_snapshot(cwd=str(self.tmp), include_doctor=True)
        self.assertEqual(snap["tokenSavingsSummary"], fake_summary)
        self.assertEqual(snap["cacheMissAttribution"], fake_attribution)
        self.assertEqual(snap["doctor"]["tokenSavingsSummary"], fake_summary)
        self.assertEqual(snap["doctor"]["cacheMissAttribution"], fake_attribution)
        text = sm._snapshot_text(snap, "loaded")
        self.assertIn("ROI (lifetime):", text)
        self.assertIn("compactions=5", text)
        self.assertIn("positiveRoi=75.0%", text)
        self.assertIn("estNetSaved=450.0K", text)
        self.assertIn("grossAvoided=12.4M", text)
        self.assertIn("coldReadsGuarded=3", text)

        with mock.patch.object(
            sm.cg,
            "build_doctor_report",
            side_effect=AssertionError("includeDoctor=false must skip doctor"),
        ):
            fast = sm.build_state_snapshot(cwd=str(self.tmp), include_doctor=False)
        self.assertIsNone(fast["tokenSavingsSummary"])
        self.assertIsNone(fast["cacheMissAttribution"])
        self.assertNotIn("ROI (lifetime):", sm._snapshot_text(fast, "loaded"))

    def test_token_savings_ui_markers_i18n_and_node_harness(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        for marker in (
            'data-action="savings-window"',
            'data-window="last7d"',
            'data-window="last30d"',
            'data-window="lifetime"',
            "savings-window",
            "tokenSavingsSummary",
            "cacheMissAttribution",
            "cacheMissAttribution:",
            "netUncachedEquivSaved",
            "grossInputAvoided",
            "positiveRoiPct",
            "positiveRoiDrops",
            "totalColdReadsGuarded",
            "estimatedColdReadTokensGuarded",
            "newContent",
            "compactionRebuild",
            "modelSwitch",
            "accountSwitch",
            "idleTtlOrCold",
            "formatCompactTokens",
            "savingsTitle",
            "attrTitle",
        ):
            self.assertIn(marker, html, marker)

        lines = html.splitlines()

        def i18n_keys(lang: str) -> set[str]:
            start = next(i for i, line in enumerate(lines) if line.strip() == lang + ": {")
            keys: set[str] = set()
            for line in lines[start + 1 :]:
                if line.strip() in ("},", "}"):
                    break
                match = re.match(r"^\s{6}([A-Za-z0-9_]+)\s*:", line)
                if match:
                    keys.add(match.group(1))
            return keys

        en_keys = i18n_keys("en")
        zh_keys = i18n_keys("zh")
        self.assertEqual(en_keys, zh_keys)
        for key in (
            "savingsTitle",
            "savingsWindow7d",
            "savingsWindow30d",
            "savingsWindowAll",
            "savingsNetSaved",
            "savingsGrossAvoided",
            "savingsColdGuarded",
            "attrTitle",
            "attrNewContent",
            "attrCompactionRebuild",
            "attrModelSwitch",
            "attrAccountSwitch",
            "attrIdleTtlOrCold",
        ):
            self.assertIn(key, en_keys)
            self.assertIn(key, zh_keys)

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.env.CG_HTML_PATH, "utf8");
const scriptStart = html.indexOf("<script>");
const scriptEnd = html.indexOf("</script>", scriptStart);
const script = html.slice(scriptStart + "<script>".length, scriptEnd);
function assert(cond, msg) { if (!cond) { console.error("ASSERT: " + msg); process.exit(1); } }
function extractFunction(name) {
  const idx = script.indexOf("function " + name + "(");
  assert(idx !== -1, "missing function " + name);
  const brace = script.indexOf("{", idx);
  let depth = 0;
  for (let i = brace; i < script.length; i++) {
    const ch = script[i];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return script.slice(idx, i + 1);
    }
  }
  assert(false, "unterminated function " + name);
}
const fmtCtx = {};
vm.runInNewContext(extractFunction("formatCompactTokens") + "\nglobalThis.__fmt = formatCompactTokens;", fmtCtx);
const fmt = fmtCtx.__fmt;
assert(fmt(639600000) === "639.6M", "639.6M got " + fmt(639600000));
assert(fmt(12400000) === "12.4M", "12.4M got " + fmt(12400000));
assert(fmt(450000) === "450K", "450K got " + fmt(450000));
assert(fmt(1500) === "1.5K", "1.5K got " + fmt(1500));
assert(fmt(999) === "999", "999 got " + fmt(999));
assert(fmt("bad") === "--", "bad got " + fmt("bad"));

const savings = {
  last7d: { compactions: 1, positiveRoiPct: 100.0, netUncachedEquivSaved: 120000, grossInputAvoided: 900000 },
  last30d: { compactions: 1, positiveRoiPct: 100.0, netUncachedEquivSaved: 120000, grossInputAvoided: 900000 },
  lifetime: { compactions: 2, positiveRoiPct: 50.0, netUncachedEquivSaved: 450000, grossInputAvoided: 12400000 },
  methodology: "dual_metric_uncached_equiv"
};
const attribution = {
  totalUncached: 200000,
  buckets: {
    newContent: { calls: 3, uncached: 50000, sharePct: 25.0 },
    compactionRebuild: { calls: 1, uncached: 50000, sharePct: 25.0 },
    modelSwitch: { calls: 1, uncached: 50000, sharePct: 25.0 },
    accountSwitch: { calls: 1, uncached: 25000, sharePct: 12.5 },
    idleTtlOrCold: { calls: 1, uncached: 25000, sharePct: 12.5 }
  },
  guardedEvents: { totalColdReadsGuarded: 5, estimatedColdReadTokensGuarded: 300000 }
};
const ctx = {
  state: {
    snapshot: { doctor: { tokenSavingsSummary: savings, cacheMissAttribution: attribution } },
    draft: { sweetSpot: "48%", hardCeiling: "62%", maxCompactionsBeforeHandoff: 4 },
    savingsWindow: "lifetime",
    uiLang: "en",
    copyFallbackText: "",
    standalone: true
  },
  SAMPLE_CAP: 512000,
  t: function (key) { return key; },
  esc: function (v) { return String(v == null ? "" : v); },
  parseThresholdLocal: function () { return null; },
  thresholdLabel: function () { return ""; },
  tierLabel: function (x) { return String(x); },
  pctOf: function () { return null; },
  formatCompactTokens: fmt
};
vm.runInNewContext(extractFunction("renderDiagnosticsPanel") + "\nglobalThis.__render = renderDiagnosticsPanel;", ctx);
const outLife = ctx.__render();
assert(outLife.indexOf('data-action="savings-window"') !== -1, "missing savings-window action");
assert(outLife.indexOf('data-window="last7d"') !== -1, "missing 7d window button");
assert(outLife.indexOf('data-window="last30d"') !== -1, "missing 30d window button");
assert(outLife.indexOf('data-window="lifetime"') !== -1, "missing lifetime window button");
assert(outLife.indexOf('data-bucket="newContent"') !== -1, "missing newContent bucket");
assert(outLife.indexOf('data-bucket="compactionRebuild"') !== -1, "missing compactionRebuild bucket");
assert(outLife.indexOf('data-bucket="modelSwitch"') !== -1, "missing modelSwitch bucket");
assert(outLife.indexOf('data-bucket="accountSwitch"') !== -1, "missing accountSwitch bucket");
assert(outLife.indexOf('data-bucket="idleTtlOrCold"') !== -1, "missing idleTtlOrCold bucket");
assert(outLife.indexOf("12.4M") !== -1, "lifetime gross should format as 12.4M: " + outLife.slice(0, 200));
assert(outLife.indexOf("450K") !== -1, "lifetime net should format as 450K");
assert(outLife.indexOf("50.0%") !== -1, "positive ROI pct missing");
assert(outLife.indexOf("5") !== -1, "guarded count missing");
ctx.state.savingsWindow = "last7d";
const out7 = ctx.__render();
assert(out7.indexOf("120K") !== -1, "7d net should format as 120K");
assert(out7.indexOf("900K") !== -1, "7d gross should format as 900K");
assert(out7.indexOf('data-window="last7d" aria-pressed="true"') !== -1, "7d button should be active");
console.log("ROI_UI_OK");
"""
        env = os.environ.copy()
        env["CG_HTML_PATH"] = str(ROOT / "assets" / "settings-ui.html")
        proc = subprocess.run(
            [node, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=20,
            check=False,
        )
        self.assertEqual(
            proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace")
        )
        self.assertIn("ROI_UI_OK", proc.stdout.decode("utf-8", "replace"))

    def test_save_settings_model_switch_keys_status_and_previews(self) -> None:
        self.assertEqual(sm._validate_update_value("modelSwitchGuard", "Advise"), "advise")
        self.assertEqual(sm._validate_update_value("modelSwitchThreshold", "20%"), "20%")
        self.assertEqual(sm._validate_update_value("modelSwitchThreshold", "off"), "off")
        self.assertEqual(
            sm._validate_model_overrides(
                "claude", {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%"}
            ),
            {"modelSwitchGuard": "guard", "modelSwitchThreshold": "20%"},
        )
        self.assertEqual(
            sm._validate_model_overrides("claude", {"modelSwitchThreshold": 0}),
            {"modelSwitchThreshold": "off"},
        )

        invalid_cases = [
            {"updates": {"modelSwitchGuard": "automatic"}},
            {"updates": {"modelSwitchThreshold": "garbage"}},
            {"updates": {"modelSwitchThreshold": "150%"}},
            {"thresholdsByModel": {"claude": {"modelSwitchGuard": "automatic"}}},
            {"thresholdsByModel": {"claude": {"modelSwitchThreshold": "garbage"}}},
        ]
        for args in invalid_cases:
            with self.subTest(args=str(args)):
                res = self.call_tool("save_settings", args)["result"]
                self.assertTrue(res.get("isError") is True)
                self.assertFalse(res["structuredContent"]["ok"])
        self.assertFalse(self.ufile.exists())

        saved = self.call_tool(
            "save_settings",
            {
                "updates": {
                    "modelSwitchGuard": "advise",
                    "modelSwitchThreshold": "40%",
                },
                "thresholdsByModel": {
                    "claude": {
                        "modelSwitchGuard": "guard",
                        "modelSwitchThreshold": "20%",
                    }
                },
            },
        )["result"]
        self.assertNotIn("isError", saved)
        sc = saved["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["modelSwitchGuard"], "advise")
        self.assertEqual(sc["effectiveConfig"]["modelSwitchThreshold"], "40%")
        self.assertEqual(
            sc["effectiveConfig"]["thresholdsByModel"]["claude"]["modelSwitchGuard"], "guard"
        )
        self.assertEqual(
            sc["effectiveConfig"]["thresholdsByModel"]["claude"]["modelSwitchThreshold"], "20%"
        )
        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted["modelSwitchGuard"], "advise")
        self.assertEqual(persisted["modelSwitchThreshold"], "40%")
        self.assertEqual(
            persisted["thresholdsByModel"]["claude"]["modelSwitchGuard"], "guard"
        )
        self.assertEqual(
            persisted["thresholdsByModel"]["claude"]["modelSwitchThreshold"], "20%"
        )
        reloaded = cg.load_config(user_cfg_file=self.ufile, workspace_dir=self.tmp)
        self.assertEqual(reloaded["modelSwitchGuard"], "advise")
        self.assertEqual(reloaded["modelSwitchThreshold"], "40%")

        snap = self.call_tool("get_settings")["result"]["structuredContent"]
        for status in (snap["modelSwitchStatus"], snap["doctor"]["modelSwitchStatus"]):
            self.assertEqual(status["mode"], "advise")
            self.assertEqual(status["threshold"], "40%")
            self.assertEqual(status["resolvedOn512k"], 204_800)
            self.assertEqual(status["resolvedOn200k"], 80_000)
            self.assertEqual(status["resolvedLabelOn512k"], "40% (~205k)")
            self.assertEqual(status["resolvedLabelOn200k"], "40% (~80k)")
        self.assertEqual(snap["doctor"]["modelSwitchGuard"], "advise")

        by_mode = snap["noticePreviewsByMode"]
        self.assertIn("model_switch", by_mode)
        ms_guard = by_mode["model_switch"]["guard"]["card"]["en"]
        ms_advise = by_mode["model_switch"]["advise"]["card"]["en"]
        self.assertNotEqual(ms_guard["markdown"], ms_advise["markdown"])
        self.assertIn("Guard", ms_guard["headline"])
        self.assertIn("Alert", ms_advise["headline"])
        self.assertIn("advise", ms_advise["markdown"].lower())
        self.assertIn("Compact Guard", ms_guard["markdown"])
        self.assertIn("\u2192", ms_guard["markdown"])
        self.assertIn("0%", ms_guard["markdown"])

        fast = self.call_tool(
            "save_settings",
            {
                "updates": {"modelSwitchGuard": "guard", "modelSwitchThreshold": "25%"},
                "includeDoctor": False,
            },
        )["result"]["structuredContent"]
        self.assertTrue(fast["ok"])
        self.assertEqual(fast["doctor"]["modelSwitchStatus"]["mode"], "guard")
        self.assertEqual(fast["doctor"]["modelSwitchStatus"]["threshold"], "25%")
        self.assertEqual(fast["doctor"]["modelSwitchStatus"]["resolvedOn512k"], 128_000)
        self.assertEqual(fast["doctor"]["modelSwitchStatus"]["resolvedOn200k"], 50_000)

    def test_settings_ui_i18n_parity_and_model_switch_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        lines = html.splitlines()

        def i18n_keys(lang: str) -> set[str]:
            start = next(i for i, line in enumerate(lines) if line.strip() == lang + ": {")
            keys: set[str] = set()
            for line in lines[start + 1 :]:
                if line.strip() in ("},", "}"):
                    break
                match = re.match(r"^\s{6}([A-Za-z0-9_]+)\s*:", line)
                if match:
                    keys.add(match.group(1))
            return keys

        en_keys = i18n_keys("en")
        zh_keys = i18n_keys("zh")
        self.assertTrue(en_keys)
        self.assertEqual(en_keys, zh_keys)

        for marker in (
            'APP_VERSION = "1.8.0"',
            "modelSwitchGuard",
            "modelSwitchThreshold",
            "model_switch",
            "sectionModelSwitch",
            "set-ms-mode",
            "model-switch-threshold-preset",
            "probeModelSwitch",
            "probeIdleColdRead",
            "badgeModelGuardBlocked",
            "badgeModelAdvised",
            "badgeSilentSkipped",
            "suppressed_by_model_switch",
            "histModelSwitchBlocked",
            "histModelSwitchAdvised",
            "modelSwitchLastAction",
            "modelSwitchLastTier",
            "modelSwitchLastFrom",
            "modelSwitchLastTo",
            "modelSwitchStatus",
            "tierModelSwitch",
        ):
            self.assertIn(marker, html, marker)
        self.assertNotIn("1.6.4", html)

    def test_settings_ui_wave2_markers(self) -> None:
        html = (ROOT / "assets" / "settings-ui.html").read_text(encoding="utf-8")
        for marker in (
            "args.includeDoctor = false;",
            "doctorDeferred",
            "mergeFastDoctor",
            "doctorNeedsRefresh",
            "refreshDoctorIfStale",
            "loadSettings({ includeDoctor: true, preserveDraft: true, doctorOnly: true })",
            "loadSettings({ notify: true, includeDoctor: true })",
            "if (tabId === \"diagnostics\") refreshDoctorIfStale();",
            "ruleExists",
            "Rule already exists",
            "该模型规则已存在",
            "modelInherit",
            "Inherit global",
            "继承全局",
            "select class=\"select mono\"",
            "draftTierSamplePct",
            "Math.min(95, thresholdPct + 5)",
            "isBehaviorEnvOverride",
            "COMPACT_GUARD_LANG",
            "COMPACT_GUARD_NOTICE_STYLE",
            "COMPACT_GUARD_DESKTOP_TOAST",
            "dual_plugin_idle_cold_read_conflict",
            "warnDualIdleConflict",
            "probeLastCall",
            "probeLastCallOk",
            "probeLastCallUnchecked",
            "lastCallTsProbe",
        ):
            self.assertIn(marker, html, marker)
        self.assertNotIn('row.pattern + "-2"', html)
        self.assertNotIn("claude-2", html)

    def test_settings_ui_wave2_behavior_in_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.env.CG_HTML_PATH, "utf8");
const scriptStart = html.indexOf("<script>");
const scriptEnd = html.indexOf("</script>", scriptStart);
const script = html.slice(scriptStart + "<script>".length, scriptEnd);
function assert(cond, msg) { if (!cond) { console.error("ASSERT: " + msg); process.exit(1); } }
function extractFunction(name) {
  const idx = script.indexOf("function " + name + "(");
  assert(idx !== -1, "missing function " + name);
  const brace = script.indexOf("{", idx);
  let depth = 0;
  for (let i = brace; i < script.length; i++) {
    const ch = script[i];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return script.slice(idx, i + 1);
    }
  }
  assert(false, "unterminated function " + name);
}
function extractConst(name) {
  const re = new RegExp("var " + name + " = ([\\s\\S]*?);\\n");
  const m = re.exec(script);
  assert(m, "missing const " + name);
  return "var " + name + " = " + m[1] + ";\n";
}

// 1) Duplicate + Claude preset focuses existing row and never appends -2
{
  let lastSel = "";
  let focused = false;
  const toasts = [];
  const ctx = {
    state: { draft: { modelRows: [{ pattern: "CLAUDE", sweetSpot: "45%" }] } },
    MODEL_FIELDS: [],
    t: function (k) { return k; },
    showToast: function (msg, kind) { toasts.push([msg, kind]); },
    renderAll: function () {},
    document: {
      querySelector: function (sel) { lastSel = sel; return { scrollIntoView: function () {}, focus: function () { focused = true; } }; },
      querySelectorAll: function () { return []; }
    }
  };
  vm.runInNewContext(extractFunction("addModelPreset") + "\nglobalThis.__add = addModelPreset;", ctx);
  ctx.__add("claude");
  assert(ctx.state.draft.modelRows.length === 1, "duplicate claude row must not append");
  assert(toasts.length === 1 && toasts[0][0] === "ruleExists", "toast must use ruleExists: " + JSON.stringify(toasts));
  assert(lastSel.indexOf('data-model-index="0"') !== -1, "must focus existing row: " + lastSel);
  assert(focused, "existing input must be focused");
  assert(JSON.stringify(ctx.state.draft.modelRows).indexOf("-2") === -1, "must never create -2 pattern");

  // New preset still appends normally
  const ctx2 = {
    state: { draft: { modelRows: [] } },
    MODEL_FIELDS: [],
    t: function (k) { return k; },
    showToast: function () {},
    renderAll: function () {},
    document: { querySelector: function () { return null; }, querySelectorAll: function () { return []; } }
  };
  vm.runInNewContext(extractFunction("addModelPreset") + "\nglobalThis.__add = addModelPreset;", ctx2);
  ctx2.__add("gemini");
  assert(ctx2.state.draft.modelRows.length === 1 && ctx2.state.draft.modelRows[0].pattern === "gemini", "new gemini preset must append");
}

// 2) Per-model idleColdReadMode renders as a select with inherit/advise/guard/off
{
  const ctx = {
    esc: function (s) { return String(s == null ? "" : s); },
    t: function (k) { return k; },
    MODEL_FIELDS: [{ key: "idleColdReadMode", labelKey: "mIdleColdReadMode", type: "select" }],
    state: { draft: { modelRows: [{ pattern: "claude", idleColdReadMode: "guard" }] }, inheritedPatterns: {} }
  };
  vm.runInNewContext(extractFunction("renderModelsPanel") + "\nglobalThis.__renderModels = renderModelsPanel;", ctx);
  const out = ctx.__renderModels();
  assert(out.indexOf('<select class="select mono"') !== -1, "idle mode must render as select");
  assert(out.indexOf('data-model-field="idleColdReadMode"') !== -1, "select must keep data binding");
  assert(out.indexOf('<option value=""') !== -1, "missing inherit option");
  assert(out.indexOf('<option value="advise"') !== -1, "missing advise option");
  assert(out.indexOf('<option value="guard" selected>') !== -1, "guard option must be selected");
  assert(out.indexOf('<option value="off"') !== -1, "missing off option");
  assert(out.indexOf("modelInherit") !== -1, "missing localized inherit label");
  assert(out.indexOf('type="text" data-model-index="0" data-model-field="idleColdReadMode"') === -1, "idle mode must not be free text");
}

// 3) Dynamic preview sample pct tracks draft threshold for switch / idle tiers
{
  const ctx = {
    state: {
      draft: { accountSwitchThreshold: "60%", idleColdReadThreshold: "60%", idleColdReadMinutes: 0, accountSwitchGuard: "guard", idleColdReadMode: "guard" },
      baseline: { idleColdReadMinutes: 0 },
      snapshot: { effectiveConfig: { accountSwitchThreshold: "40%", idleColdReadThreshold: "35%", sweetSpot: "48%", hardCeiling: "62%", coldMissMinTokens: "180K", maxCompactionsBeforeHandoff: 4 } }
    },
    SAMPLE_CAP: 512000,
    DEFAULT_CFG: { sweetSpot: "48%", hardCeiling: "62%", coldMissMinTokens: "180K", accountSwitchThreshold: "40%", idleColdReadThreshold: "35%", maxCompactionsBeforeHandoff: 4 },
    PREVIEW_SAMPLE_METRICS: {
      sweet_spot: { usedTokens: 250000, ctxCap: 512000, cacheHitPct: 88.0, compactions: 1, pct: 48.8 },
      account_switch: { usedTokens: 230400, ctxCap: 512000, cacheHitPct: 0.0, compactions: 1, pct: 45.0 },
      idle_cold_read: { usedTokens: 200000, ctxCap: 512000, cacheHitPct: 0.0, compactions: 1, pct: 39.1, idleMinutes: 25 }
    }
  };
  vm.runInNewContext(
    extractFunction("isOffToken") + "\n" +
    extractFunction("parseThresholdLocal") + "\n" +
    extractFunction("pctOf") + "\n" +
    extractFunction("progressBar") + "\n" +
    extractFunction("replaceAllText") + "\n" +
    extractFunction("serverThresholdLabel") + "\n" +
    extractFunction("draftTierSamplePct") + "\n" +
    "function tierPreviewEntry(tier, style, lang, mode) {\n" +
    "  if (tier === 'account_switch') {\n" +
    "    const bar = progressBar(45);\n" +
    "    return { tier: tier, style: style, lang: lang, markdown: '> [!WARNING]\\n> **Compact Guard · Guard** · `' + bar + '` **45%** (`230.4k / 512k`) · compactions `1`  \\n> high context (`>= ' + serverThresholdLabel('40%', 512000) + '`)', progressBar: bar, pct: 45.0, pctRounded: 45, usedTokens: 230400, ctxCap: 512000, cacheHitPct: 0, compactions: 1, headline: 'Compact Guard · Guard', metaLine: '`' + bar + '` **45%** (`230.4k / 512k`)', body: 'high context (`>= ' + serverThresholdLabel('40%', 512000) + '`)', pillText: '' };\n" +
    "  }\n" +
    "  if (tier === 'idle_cold_read') {\n" +
    "    const bar = progressBar(39.1);\n" +
    "    return { tier: tier, style: style, lang: lang, markdown: '> [!WARNING]\\n> **Compact Guard · Guard** · `' + bar + '` **39%** (`200.0k / 512k`) · idle 25m  \\n> high context (`>= ' + serverThresholdLabel('35%', 512000) + '`)', progressBar: bar, pct: 39.1, pctRounded: 39, usedTokens: 200000, ctxCap: 512000, cacheHitPct: 0, compactions: 1, idleMinutes: 25, headline: 'Compact Guard · Guard', metaLine: '`' + bar + '` **39%** (`200.0k / 512k`) · idle 25m', body: 'high context (`>= ' + serverThresholdLabel('35%', 512000) + '`)', pillText: '' };\n" +
    "  }\n" +
    "  return null;\n" +
    "}\n" +
    extractFunction("draftPreviewEntry") + "\n" +
    extractFunction("previewSampleMetrics") + "\n" +
    extractFunction("previewSampleText") + "\n" +
    "globalThis.__api = { draftPreviewEntry: draftPreviewEntry, previewSampleMetrics: previewSampleMetrics, previewSampleText: previewSampleText, draftTierSamplePct: draftTierSamplePct };",
    ctx
  );
  const api = ctx.__api;
  assert(api.draftTierSamplePct("account_switch") === 65, "account switch sample pct should be threshold+5");
  const acc = api.draftPreviewEntry("account_switch", "card", "en");
  assert(acc.markdown.indexOf("**65%**") !== -1, "account markdown pct mismatch: " + acc.markdown);
  assert(acc.markdown.indexOf("**45%**") === -1, "account markdown kept hardcoded 45%: " + acc.markdown);
  assert(acc.markdown.indexOf("332.8k") !== -1, "account used tokens should derive from pct: " + acc.markdown);
  assert(acc.pct === 65 && acc.usedTokens === 332800, "account entry fields not updated");
  const idle = api.draftPreviewEntry("idle_cold_read", "card", "en");
  assert(idle.markdown.indexOf("**65%**") !== -1, "idle markdown pct mismatch: " + idle.markdown);
  assert(idle.markdown.indexOf("**39%**") === -1, "idle markdown kept hardcoded pct: " + idle.markdown);
  assert(api.previewSampleMetrics("account_switch").pct === 65, "sample metrics pct mismatch");
  assert(api.previewSampleMetrics("idle_cold_read").usedTokens === 332800, "sample metrics tokens mismatch");
  assert(api.previewSampleText("account_switch", "en").indexOf("(65%)") !== -1, "sample text pct mismatch");
  const high = { draft: { accountSwitchThreshold: "96%" }, baseline: {}, snapshot: { effectiveConfig: {} } };
  ctx.state.draft.accountSwitchThreshold = "96%";
  assert(api.draftTierSamplePct("account_switch") === 95, "sample pct must cap at 95");
}

// 4) Cosmetic env overrides do not light the Diagnostics warning dot
{
  function runDiag(envOverrides, doctor) {
    const ctx = {
      state: {
        draft: { maxCompactionsBeforeHandoff: 4 },
        snapshot: { sources: { envOverrides: envOverrides }, doctor: doctor || { healthWarnings: [], recentConversations: [] } },
        doctor: null
      }
    };
    vm.runInNewContext(
      extractFunction("isBehaviorEnvOverride") + "\n" +
      extractFunction("diagnosticsHasWarn") + "\nglobalThis.__diag = diagnosticsHasWarn;",
      ctx
    );
    return ctx.__diag();
  }
  assert(runDiag(["COMPACT_GUARD_LANG"]) === false, "COMPACT_GUARD_LANG must not warn");
  assert(runDiag(["COMPACT_GUARD_NOTICE_STYLE", "COMPACT_GUARD_DESKTOP_TOAST"]) === false, "cosmetic env overrides must not warn");
  assert(runDiag(["COMPACT_GUARD_SWEET_SPOT"]) === true, "threshold env override must warn");
  assert(runDiag(["COMPACT_GUARD_IDLE_COLD_READ_MODE"]) === true, "guard env override must warn");
  assert(runDiag([], { healthWarnings: [{ code: "dual_plugin_idle_cold_read_conflict" }], recentConversations: [] }) === true, "healthWarnings must warn");
  assert(runDiag([], { healthWarnings: [], recentConversations: [] }) === false, "clean state must not warn");
}

// 5) Fast-path doctor merge preserves memory and lazy refresh requests full doctor
{
  const ctx = {};
  vm.runInNewContext(
    extractFunction("mergeFastDoctor") + "\nglobalThis.__merge = mergeFastDoctor;",
    ctx
  );
  const prev = { recentConversations: [{ conversationIdPrefix: "abc" }], recentHistory: [{ ts: 1 }], siblingAutoCompactDetected: true, healthWarnings: [{ code: "old" }], lastCallTsProbe: { checked: true, ok: true, cidPrefix: "abc" }, accountSwitchStatus: { guardMode: "guard", lastSwitchTimestamp: 1700000000 } };
  const incoming = { recentConversations: [], recentHistory: [], siblingAutoCompactDetected: false, healthWarnings: [{ code: "new" }], accountSwitchStatus: { guardMode: "advise", threshold: "50%" } };
  const merged = ctx.__merge(incoming, prev);
  assert(merged.recentConversations.length === 1 && merged.recentConversations[0].conversationIdPrefix === "abc", "conversations must be preserved");
  assert(merged.recentHistory.length === 1, "history must be preserved");
  assert(merged.siblingAutoCompactDetected === true, "sibling detection must be preserved");
  assert(merged.lastCallTsProbe && merged.lastCallTsProbe.ok === true, "probe must be preserved");
  assert(merged.healthWarnings.length === 1 && merged.healthWarnings[0].code === "new", "healthWarnings must refresh");
  assert(merged.accountSwitchStatus.guardMode === "advise" && merged.accountSwitchStatus.lastSwitchTimestamp === 1700000000, "accountSwitchStatus should merge fresh over preserved");

  let loadArgs = null;
  const ctx2 = {
    state: { standalone: false, busy: "", doctorLoading: false, doctorStale: true, doctor: prev, snapshot: { doctor: prev } },
    loadSettings: function (opts) { loadArgs = opts; return Promise.resolve(); }
  };
  vm.runInNewContext(
    extractFunction("doctorNeedsRefresh") + "\n" +
    extractFunction("refreshDoctorIfStale") + "\nglobalThis.__refresh = refreshDoctorIfStale;",
    ctx2
  );
  ctx2.__refresh();
  assert(loadArgs && loadArgs.includeDoctor === true && loadArgs.preserveDraft === true && loadArgs.doctorOnly === true, "lazy refresh args mismatch: " + JSON.stringify(loadArgs));
  loadArgs = null;
  ctx2.state.doctorStale = false;
  ctx2.__refresh();
  assert(loadArgs === null, "fresh doctor must not trigger refresh");
}

// 6) Diagnostics tab renders dual_plugin_idle_cold_read_conflict and lastCallTsProbe with localized copy
{
  function renderDoc(uiLang) {
    const snapshot = {
      sources: {},
      doctor: {
        siblingAutoCompactDetected: true,
        accountSwitchStatus: {},
        idleColdReadStatus: { mode: "advise", minutes: 0, threshold: "35%" },
        healthWarnings: [{ code: "dual_plugin_idle_cold_read_conflict", en: "EN idle conflict warning", zh: "中文闲置冲突警告" }],
        lastCallTsProbe: { checked: true, ok: true, cidPrefix: "abc123" },
        historySummary: { totalEvents: 0, advisories: 0, coldReadsGuarded: 0, handoffs: 0 },
        recentHistory: [],
        recentConversations: [],
        configSources: {}
      }
    };
    const ctx = {
      state: { draft: { maxCompactionsBeforeHandoff: 4, accountSwitchThreshold: "40%", accountSwitchGuard: "guard" }, uiLang: uiLang, standalone: true, copyFallbackText: "" },
      t: function (k) { return k; },
      esc: function (s) { return String(s == null ? "" : s); },
      parseThresholdLocal: function () { return 100000; },
      thresholdLabel: function () { return "40%"; },
      tierLabel: function (x) { return x; },
      SAMPLE_CAP: 512000
    };
    ctx.state.snapshot = snapshot;
    ctx.state.doctor = snapshot.doctor;
    vm.runInNewContext(extractFunction("renderDiagnosticsPanel") + "\nglobalThis.__render = renderDiagnosticsPanel;", ctx);
    return ctx.__render();
  }
  const enOut = renderDoc("en");
  assert(enOut.indexOf("dual_plugin_idle_cold_read_conflict") !== -1, "warning code missing from diagnostics render");
  assert(enOut.indexOf("warnDualIdleConflict") !== -1, "localized warning label key missing");
  assert(enOut.indexOf("EN idle conflict warning") !== -1, "EN warning copy missing");
  assert(enOut.indexOf("probeLastCall") !== -1, "lastCall probe label missing");
  assert(enOut.indexOf("probeLastCallOk") !== -1, "lastCall probe ok status missing");
  assert(enOut.indexOf("abc123") !== -1, "lastCall probe cid prefix missing");
  const zhOut = renderDoc("zh");
  assert(zhOut.indexOf("中文闲置冲突警告") !== -1, "ZH warning copy missing");

  const summaryCtx = {
    state: {
      snapshot: {
        version: "1.8.0",
        effectiveConfig: { idleColdReadMode: "advise" },
        doctor: { healthWarnings: [], lastCallTsProbe: { checked: true, ok: true, cidPrefix: "abc123" }, historySummary: {}, recentConversations: [] }
      },
      uiLang: "en"
    },
    APP_VERSION: "1.8.0"
  };
  vm.runInNewContext(extractFunction("buildDiagnosticsSummary") + "\nglobalThis.__summary = buildDiagnosticsSummary;", summaryCtx);
  assert(summaryCtx.__summary().indexOf("lastCallTsProbe=ok cid=abc123") !== -1, "diagnostics summary missing lastCall probe");
}

console.log("WAVE2_UI_OK");
"""
        env = os.environ.copy()
        env["CG_HTML_PATH"] = str(ROOT / "assets" / "settings-ui.html")
        proc = subprocess.run(
            [node, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
        self.assertIn("WAVE2_UI_OK", proc.stdout.decode("utf-8", "replace"))

    def test_language_client_sync_snapshot_save_toast_and_ui_smoke(self) -> None:
        # 1) Tool schema enum includes "client"
        tools = self.rpc("tools/list")["result"]["tools"]
        toast_tool = next(t for t in tools if t["name"] == "test_toast")
        self.assertEqual(
            toast_tool["inputSchema"]["properties"]["language"]["enum"],
            ["auto", "client", "zh", "en"],
        )

        # 2) save_settings accepts "client" and rejects "fr"
        saved = self.call_tool("save_settings", {"updates": {"language": "client"}})["result"]
        self.assertNotIn("isError", saved)
        sc = saved["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertEqual(sc["effectiveConfig"]["language"], "client")
        self.assertEqual(sc["validLanguages"], ["auto", "client", "zh", "en"])
        self.assertIsNone(sc["detectedClientLanguage"])
        persisted = json.loads(self.ufile.read_text(encoding="utf-8"))
        self.assertEqual(persisted["language"], "client")

        rejected = self.call_tool("save_settings", {"updates": {"language": "fr"}})["result"]
        self.assertTrue(rejected.get("isError") is True)
        self.assertFalse(rejected["structuredContent"]["ok"])

        # 3) build_state_snapshot exposes detectedClientLanguage from app_storage.json
        storage = self.tmp / "missing-app-storage.json"
        storage.write_text(json.dumps({"agy.locale": "zh-cn"}), encoding="utf-8")
        snap_zh = sm.build_state_snapshot(cwd=str(self.tmp), include_doctor=False)
        self.assertEqual(snap_zh["validLanguages"], ["auto", "client", "zh", "en"])
        self.assertEqual(snap_zh["detectedClientLanguage"], "zh")

        # 4) test_toast with language="client" resolves via detect_antigravity_locale()
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True) as mocked:
            toast_zh = self.call_tool(
                "test_toast", {"language": "client", "locale": "en-US"}
            )["result"]["structuredContent"]
            self.assertEqual(toast_zh["language"], "zh")
            self.assertIn("测试通知", toast_zh["title"])
            mocked.assert_called_once()

        storage.write_text(json.dumps({"agy.locale": "en-US"}), encoding="utf-8")
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True):
            toast_en = self.call_tool(
                "test_toast", {"language": "client", "locale": "zh-CN"}
            )["result"]["structuredContent"]
            self.assertEqual(toast_en["language"], "en")
            self.assertIn("Test Notification", toast_en["title"])

        storage.unlink()
        with mock.patch.object(sm.cg, "send_desktop_toast", return_value=True):
            toast_fallback = self.call_tool(
                "test_toast", {"language": "client", "locale": "zh-CN"}
            )["result"]["structuredContent"]
            self.assertEqual(toast_fallback["language"], "zh")

        # 5) UI JS smoke test: 4 language dropdown options, EN/ZH parity, previewLang("client")
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const html = fs.readFileSync(process.env.CG_HTML_PATH, "utf8");
const scriptStart = html.indexOf("<script>");
const scriptEnd = html.indexOf("</script>", scriptStart);
const script = html.slice(scriptStart + "<script>".length, scriptEnd);
function assert(cond, msg) { if (!cond) { console.error("ASSERT: " + msg); process.exit(1); } }
function extractFunction(name) {
  const idx = script.indexOf("function " + name + "(");
  assert(idx !== -1, "missing function " + name);
  const brace = script.indexOf("{", idx);
  let depth = 0;
  for (let i = brace; i < script.length; i++) {
    const ch = script[i];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return script.slice(idx, i + 1);
    }
  }
  assert(false, "unterminated function " + name);
}

// Verify I18N parity and required keys
const i18nStart = script.indexOf("var I18N = {");
assert(i18nStart !== -1, "missing I18N");
const i18nBrace = script.indexOf("{", i18nStart);
let depth = 0, i18nEnd = -1;
for (let i = i18nBrace; i < script.length; i++) {
  if (script[i] === "{") depth++;
  else if (script[i] === "}") { depth--; if (depth === 0) { i18nEnd = i + 1; break; } }
}
const i18nCtx = {};
vm.runInNewContext("var I18N = " + script.slice(i18nBrace, i18nEnd) + "; globalThis.__I18N = I18N;", i18nCtx);
const enKeys = Object.keys(i18nCtx.__I18N.en).sort();
const zhKeys = Object.keys(i18nCtx.__I18N.zh).sort();
assert(JSON.stringify(enKeys) === JSON.stringify(zhKeys), "EN/ZH i18n keys diverged");
assert(i18nCtx.__I18N.en.langClient === "Follow Antigravity client", "en langClient mismatch");
assert(i18nCtx.__I18N.zh.langClient === "跟随 Antigravity 客户端", "zh langClient mismatch");
assert(i18nCtx.__I18N.en.langAuto === "Auto (match conversation)", "en langAuto mismatch");
assert(i18nCtx.__I18N.zh.langAuto === "自动（智能跟随对话）", "zh langAuto mismatch");

// Verify previewLang() behavior for all 4 modes
const prevCtx = {
  state: {
    draft: { language: "client" },
    uiLang: "en",
    hostLocale: "en-US",
    snapshot: { detectedClientLanguage: "zh" }
  },
  navigator: { language: "en-US" }
};
vm.runInNewContext(extractFunction("previewLang") + "\nglobalThis.__previewLang = previewLang;", prevCtx);
assert(prevCtx.__previewLang() === "zh", "client mode should prefer snapshot.detectedClientLanguage=zh");
prevCtx.state.snapshot.detectedClientLanguage = "en";
prevCtx.state.hostLocale = "zh-CN";
assert(prevCtx.__previewLang() === "en", "client mode should prefer snapshot.detectedClientLanguage=en");
prevCtx.state.snapshot.detectedClientLanguage = null;
prevCtx.state.hostLocale = "zh-CN";
assert(prevCtx.__previewLang() === "zh", "client mode should fallback to hostLocale zh-CN");
prevCtx.state.hostLocale = "";
prevCtx.navigator = { language: "en-US" };
assert(prevCtx.__previewLang() === "en", "client mode should fallback to navigator.language en-US");
prevCtx.state.draft.language = "auto";
prevCtx.state.uiLang = "zh";
assert(prevCtx.__previewLang() === "zh", "auto mode should follow uiLang");
prevCtx.state.draft.language = "en";
assert(prevCtx.__previewLang() === "en", "explicit en mode");
prevCtx.state.draft.language = "zh";
assert(prevCtx.__previewLang() === "zh", "explicit zh mode");

// Verify all 4 options exist in renderOverviewPanel
assert(script.indexOf('["auto", t("langAuto")], ["client", t("langClient")], ["zh", t("langZh")], ["en", t("langEn")]') !== -1, "langOptions must contain all 4 options");

console.log("LANG_CLIENT_UI_OK");
"""
        env = os.environ.copy()
        env["CG_HTML_PATH"] = str(ROOT / "assets" / "settings-ui.html")
        proc = subprocess.run(
            [node, "-"],
            input=harness.encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr.decode("utf-8", "replace"))
        self.assertIn("LANG_CLIENT_UI_OK", proc.stdout.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main()
