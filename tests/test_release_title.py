import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release_title.py"
EM_DASH = "\u2014"


def load_script():
    spec = importlib.util.spec_from_file_location("check_release_title", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class ReleaseTitleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_script()

    def test_valid_titles(self) -> None:
        self.assertIsNone(
            self.mod.check_title(
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme & Hardening"
            )
        )
        self.assertIsNone(
            self.mod.check_title(
                f"Compact Guard v10.20.30 {EM_DASH} Multi Word Theme"
            )
        )

    def test_wrong_plugin_name_rejected(self) -> None:
        self.assertIsNotNone(
            self.mod.check_title(
                f"CompactGuard v1.6.4 {EM_DASH} Example Theme"
            )
        )

    def test_hyphen_instead_of_em_dash_rejected(self) -> None:
        self.assertIsNotNone(
            self.mod.check_title(
                "Compact Guard v1.6.4 - Example Theme"
            )
        )

    def test_missing_theme_rejected(self) -> None:
        self.assertIsNotNone(
            self.mod.check_title(f"Compact Guard v1.6.4 {EM_DASH}")
        )
        self.assertIsNotNone(
            self.mod.check_title(f"Compact Guard v1.6.4 {EM_DASH} ")
        )

    def test_trailing_period_rejected(self) -> None:
        self.assertIsNotNone(
            self.mod.check_title(
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme."
            )
        )

    def test_tag_must_match_title_version(self) -> None:
        self.assertIsNone(
            self.mod.check_title(
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme",
                tag="v1.6.4",
            )
        )
        self.assertIsNone(
            self.mod.check_title(
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme",
                tag="1.6.4",
            )
        )
        self.assertIsNotNone(
            self.mod.check_title(
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme",
                tag="v1.6.5",
            )
        )

    def test_plugin_json_must_match_title_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plugin.json"
            path.write_text(json.dumps({"version": "1.6.5"}), encoding="utf-8")
            self.assertIsNotNone(
                self.mod.check_title(
                    f"Compact Guard v1.6.4 {EM_DASH} Example Theme",
                    plugin_json=str(path),
                )
            )
            path.write_text(json.dumps({"version": "1.6.4"}), encoding="utf-8")
            self.assertIsNone(
                self.mod.check_title(
                    f"Compact Guard v1.6.4 {EM_DASH} Example Theme",
                    plugin_json=str(path),
                )
            )

    def test_repo_plugin_json_version_is_validated_dynamically(self) -> None:
        plugin_path = ROOT / "plugin.json"
        version = json.loads(plugin_path.read_text(encoding="utf-8"))["version"]
        title = f"Compact Guard v{version} {EM_DASH} Release Parity Check"
        self.assertIsNone(
            self.mod.check_title(
                title, tag=f"v{version}", plugin_json=str(plugin_path)
            )
        )

    def test_cli_exit_codes_and_one_line_stderr(self) -> None:
        valid = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--title",
                f"Compact Guard v1.6.4 {EM_DASH} Example Theme & Hardening",
            ],
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(valid.returncode, 0, valid.stderr)

        invalid = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--title",
                f"Compact Guard v1.6.4 - Example Theme.",
            ],
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(invalid.returncode, 1)
        lines = invalid.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, invalid.stderr)
        self.assertTrue(lines[0])


if __name__ == "__main__":
    unittest.main()
