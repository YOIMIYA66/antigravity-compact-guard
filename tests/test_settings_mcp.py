"""Unit tests for Compact Guard v1.4.0 Settings MCP App server."""

from __future__ import annotations

import json
import os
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
            if key.startswith("COMPACT_GUARD_") or key in ("PLUGIN_DATA", "PLUGIN_ROOT"):
                os.environ.pop(key, None)
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self._restore_env)
        self.tmp = Path(self._td.name)
        self.ufile = self.tmp / "user-compact-guard.json"
        os.environ["COMPACT_GUARD_CONFIG"] = str(self.ufile)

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
        self.assertEqual(result["serverInfo"], {"name": "compact-guard-settings", "version": "1.4.0"})

        default_init = self.rpc("initialize", {})
        self.assertEqual(default_init["result"]["protocolVersion"], "2025-03-26")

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
        self.assertEqual(snap["version"], "1.4.0")
        self.assertEqual(snap["effectiveConfig"]["noticeStyle"], "card")
        self.assertEqual(snap["defaults"]["sweetSpot"], "48%")
        self.assertEqual(snap["userConfig"], {})
        self.assertEqual(snap["userConfigPath"], str(self.ufile))
        self.assertIsInstance(snap["sources"]["envOverrides"], list)
        for key in ("sweetSpot", "hardCeiling", "resetBelow", "hardBrakeAt", "coldMissMinTokens"):
            self.assertIn(key, snap["resolvedAt512k"])
        self.assertEqual(snap["validNoticeStyles"], list(cg.VALID_NOTICE_STYLES))
        self.assertEqual(snap["modelOverrideKeys"], list(cg._MODEL_OVERRIDE_KEYS))
        doctor = snap["doctor"]
        self.assertIn("siblingAutoCompactDetected", doctor)
        self.assertIn("recentConversations", doctor)
        self.assertIn("configSources", doctor)
        self.assertIn("resolvedOn512k", doctor)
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

        loaded = self.call_tool("get_settings")
        self.assertEqual(loaded["result"]["structuredContent"]["version"], "1.4.0")
        self.assertIn("Compact Guard", loaded["result"]["content"][0]["text"])

        with mock.patch.dict(os.environ, {"COMPACT_GUARD_SWEET_SPOT": "200K"}, clear=False):
            snap_env = self.call_tool("get_settings")["result"]["structuredContent"]
            self.assertIn("COMPACT_GUARD_SWEET_SPOT", snap_env["sources"]["envOverrides"])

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
        self.assertIsNone(persisted["hardCeiling"])
        self.assertEqual(persisted["thresholdsByModel"]["claude"]["sweetSpot"], "45%")

        effective = cg.load_config(user_cfg_file=self.ufile, workspace_dir=self.tmp)
        self.assertEqual(effective["noticeStyle"], "compact")
        self.assertTrue(effective["desktopToast"])
        self.assertEqual(effective["sweetSpot"], "260K")
        self.assertIsNone(effective["hardCeiling"])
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
        self.assertIsNone(zero_res["effectiveConfig"]["sweetSpot"])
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
            {"removeKeys": ["notAKey"]},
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

        # Corrupted existing user config must not be silently overwritten
        self.ufile.write_text("{corrupt-json", encoding="utf-8")
        bad_file_res = self.call_tool("save_settings", {"updates": {"desktopToast": True}})["result"]
        self.assertTrue(bad_file_res.get("isError") is True)
        self.assertEqual(self.ufile.read_text(encoding="utf-8"), "{corrupt-json")
        self.assertEqual(sc["effectiveConfig"]["noticeStyle"], "card")
        self.assertFalse(sc["effectiveConfig"]["desktopToast"])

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
        for key in ("PLUGIN_DATA", "PLUGIN_ROOT"):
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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "1.4.0")
        tool_names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertIn("open_settings", tool_names)
        self.assertEqual(responses[2]["result"]["contents"][0]["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(responses[3]["result"]["structuredContent"]["version"], "1.4.0")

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


if __name__ == "__main__":
    unittest.main()
