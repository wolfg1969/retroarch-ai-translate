"""settings.json persistence tests for config loading and Decky env sync."""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECKY_MAIN = os.path.join(REPO_ROOT, "decky-plugin", "main.py")


class ConfigSettingsFileTests(unittest.TestCase):
    """config.py must apply the settings keys the web UI actually writes."""

    def _load_config_in_subprocess(self, settings: dict) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "settings.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(settings, f)
            env = dict(os.environ)
            env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
            env["SERVICE_SETTINGS_PATH"] = path
            # Keep file-based values unambiguous regardless of ambient env.
            for key in ("VISION_BASE_URL", "VISION_OCR_MODEL"):
                env.pop(key, None)
            out = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    "from src import config;"
                    "print(config.VISION_BASE_URL, config.VISION_OCR_MODEL)",
                ],
                env=env,
                text=True,
            )
            return out.strip()

    def test_lowercase_keys_are_applied(self):
        # The web UI / Decky plugin persist lowercase names.
        out = self._load_config_in_subprocess(
            {
                "vision_base_url": "https://lowercase.example/v1",
                "vision_ocr_model": "lower/model",
            }
        )
        self.assertEqual(out, "https://lowercase.example/v1 lower/model")

    def test_uppercase_keys_remain_supported(self):
        out = self._load_config_in_subprocess(
            {
                "VISION_BASE_URL": "https://uppercase.example/v1",
                "VISION_OCR_MODEL": "UPPER/MODEL",
            }
        )
        self.assertEqual(out, "https://uppercase.example/v1 UPPER/MODEL")


def _load_decky_main():
    spec = importlib.util.spec_from_file_location("decky_main_under_test", DECKY_MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DeckySettingsSyncTests(unittest.TestCase):
    """Loader process mirrors settings saved by the service web subprocess."""

    ENV_KEYS = (
        "VISION_API_KEY",
        "VISION_BASE_URL",
        "VISION_OCR_MODEL",
        "TRANSLATE_API_KEY",
        "TRANSLATE_BASE_URL",
        "TRANSLATE_MODEL",
    )

    def setUp(self) -> None:
        self.module = _load_decky_main()
        self._saved_env = {k: os.environ.pop(k, None) for k in self.ENV_KEYS}
        self.tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False
        )
        self.tmp.close()
        self.module.SETTINGS_FILE = self.tmp.name
        self.module._settings_mtime_ns = None

    def tearDown(self) -> None:
        os.unlink(self.tmp.name)
        for key, value in self._saved_env.items():
            if value is not None:
                os.environ[key] = value
            else:
                os.environ.pop(key, None)

    def _write(self, data: dict) -> None:
        with open(self.tmp.name, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_web_saved_settings_reach_environment(self) -> None:
        self._write(
            {
                "listen_port": 4404,  # decky-only key, must be ignored
                "vision_api_key": "sk-testkey1234567890",
                "vision_base_url": "https://example.test/v1",
                "vision_ocr_model": "test/ocr",
                "translate_model": "test/mt",
            }
        )
        self.module._sync_env_from_settings()
        self.assertEqual(os.environ["VISION_API_KEY"], "sk-testkey1234567890")
        self.assertEqual(os.environ["VISION_BASE_URL"], "https://example.test/v1")
        self.assertEqual(os.environ["VISION_OCR_MODEL"], "test/ocr")
        self.assertEqual(os.environ["TRANSLATE_MODEL"], "test/mt")
        self.assertNotIn("TRANSLATE_API_KEY", os.environ)

    def test_unchanged_file_is_not_reread(self) -> None:
        self._write({"vision_ocr_model": "model/a"})
        self.module._sync_env_from_settings()
        self.assertEqual(os.environ["VISION_OCR_MODEL"], "model/a")
        os.environ["VISION_OCR_MODEL"] = "model/env"
        # Same mtime → no sync, ambient environment left alone.
        self.module._sync_env_from_settings()
        self.assertEqual(os.environ["VISION_OCR_MODEL"], "model/env")

    def test_missing_or_broken_file_is_ignored(self) -> None:
        os.unlink(self.tmp.name)
        self.module._sync_env_from_settings()  # must not raise
        with open(self.tmp.name, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.module._sync_env_from_settings()  # must not raise


if __name__ == "__main__":
    unittest.main()
