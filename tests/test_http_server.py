import base64
import io
import json
import unittest
from unittest.mock import patch

from src import http_server


class _Headers:
    def __init__(self, length: int):
        self.length = length

    def get(self, name: str, default: str = "") -> str:
        if name == "Content-Length":
            return str(self.length)
        return default


class HttpConfigPropagationTests(unittest.TestCase):
    def _handler(self, body: bytes):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = "/?output=text"
        handler.headers = _Headers(len(body))
        handler.rfile = io.BytesIO(body)
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def test_ip_label_and_default_resolution_pass_same_config_to_ocr(self):
        png_b64 = base64.b64encode(b"not-decoded-by-mocked-cache").decode("ascii")
        body = json.dumps({"image": png_b64, "label": "gba__label-game"}).encode("utf-8")
        cases = (
            ("IP override", "ip-game", "label-game", "default-game", "ip-game"),
            ("label auto-detect", "", "label-game", "default-game", "label-game"),
            ("default fallback", "", None, "default-game", "default-game"),
        )

        for name, ip_game, label_game, default_game, expected_game in cases:
            with self.subTest(name=name):
                game_cfg = {"game_id": expected_game, "ocr": {"ui_style": name}}

                def selected_game(ip: str) -> str:
                    return ip_game if ip == "192.0.2.10" else default_game

                with (
                    patch("src.http_server.game_config.get_game_for_ip", side_effect=selected_game),
                    patch("src.http_server.game_config.resolve", return_value=label_game),
                    patch("src.http_server.game_config.load", return_value=game_cfg) as load,
                    patch(
                        "src.http_server._pipeline_cache_context",
                        return_value="pipeline-context",
                    ),
                    patch("src.http_server.cache.get", return_value=None) as cache_get,
                    patch("src.http_server.cache.put") as cache_put,
                    patch("src.http_server.ocr.extract_text", return_value="テスト") as extract_text,
                    patch("src.http_server.translate.translate", return_value="测试") as translate,
                    patch("src.http_server.json_response") as respond,
                ):
                    self._handler(body).do_POST()

                context = "pipeline-context"
                load.assert_called_once_with(expected_game)
                cache_get.assert_called_once_with(b"not-decoded-by-mocked-cache", context)
                extract_text.assert_called_once_with(png_b64, game_cfg)
                translate.assert_called_once_with("テスト", game_cfg)
                cache_put.assert_called_once_with(
                    b"not-decoded-by-mocked-cache", "测试", context
                )
                respond.assert_called_once()
                self.assertEqual(respond.call_args.args[1]["text"], "测试")


class PipelineCacheContextTests(unittest.TestCase):
    def test_model_and_translation_mode_changes_update_context(self):
        game_cfg = {"game_id": "test"}
        with patch.dict("src.http_server.os.environ", {}, clear=True):
            baseline = http_server._pipeline_cache_context(game_cfg)

        with patch.dict(
            "src.http_server.os.environ",
            {"VISION_OCR_MODEL": "other-vision-model"},
            clear=True,
        ):
            changed_vision = http_server._pipeline_cache_context(game_cfg)

        with patch.dict(
            "src.http_server.os.environ",
            {
                "TRANSLATE_API_KEY": "secret-a",
                "TRANSLATE_MODEL": "paid-model",
            },
            clear=True,
        ):
            paid_a = http_server._pipeline_cache_context(game_cfg)

        with patch.dict(
            "src.http_server.os.environ",
            {
                "TRANSLATE_API_KEY": "secret-b",
                "TRANSLATE_MODEL": "paid-model",
            },
            clear=True,
        ):
            paid_b = http_server._pipeline_cache_context(game_cfg)

        self.assertNotEqual(baseline, changed_vision)
        self.assertNotEqual(baseline, paid_a)
        self.assertEqual(paid_a, paid_b)
    def test_prompt_version_changes_context(self):
        game_cfg = {"game_id": "test"}
        with patch.dict("src.http_server.os.environ", {}, clear=True):
            with patch.object(http_server.translate, "TRANSLATION_PROMPT_VERSION", 1):
                first = http_server._pipeline_cache_context(game_cfg)
            with patch.object(http_server.translate, "TRANSLATION_PROMPT_VERSION", 2):
                second = http_server._pipeline_cache_context(game_cfg)
        self.assertNotEqual(first, second)


class HttpLogsEndpointTests(unittest.TestCase):
    def _handler(self, path: str):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = path
        handler.headers = _Headers(0)
        handler.rfile = io.BytesIO(b"")
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def test_logs_endpoint_returns_200_and_json(self):
        from unittest.mock import MagicMock
        from src.log_buffer import clear_logs
        clear_logs()
        handler = self._handler("/logs")
        http_server.json_response = MagicMock()
        handler.do_GET()
        http_server.json_response.assert_called_once()
        args, kwargs = http_server.json_response.call_args
        self.assertEqual(args[0], handler)
        data = args[1]
        self.assertIn("logs", data)
        self.assertIn("cursor", data)
        self.assertIn("truncated", data)
        self.assertIn("capacity", data)
        self.assertEqual(data["capacity"], 1000)
        self.assertFalse(data["truncated"])

    def test_logs_params_are_bounded(self):
        from unittest.mock import MagicMock
        from src.log_buffer import clear_logs, append_log
        clear_logs()
        for i in range(50):
            append_log(f"line {i}")
        http_server.json_response = MagicMock()
        handler = self._handler("/logs?lines=5&after=invalid")
        handler.do_GET()
        args, kwargs = http_server.json_response.call_args
        data = args[1]
        self.assertLessEqual(len(data["logs"]), 5)

    def test_logs_default_lines(self):
        from unittest.mock import MagicMock
        from src.log_buffer import clear_logs, append_log
        clear_logs()
        for i in range(100):
            append_log(f"line {i}")
        http_server.json_response = MagicMock()
        handler = self._handler("/logs?lines=9999999999")
        handler.do_GET()
        args, kwargs = http_server.json_response.call_args
        data = args[1]
        self.assertLessEqual(len(data["logs"]), 1000)

    def test_logs_negative_defaults(self):
        from unittest.mock import MagicMock
        from src.log_buffer import clear_logs, append_log
        clear_logs()
        append_log("test")
        http_server.json_response = MagicMock()
        handler = self._handler("/logs?lines=-5")
        handler.do_GET()
        args, kwargs = http_server.json_response.call_args
        data = args[1]
        self.assertEqual(len(data["logs"]), 1)


class HttpHtmlEscapingTests(unittest.TestCase):
    def test_settings_escapes_html_in_values(self):
        import src.http_server
        with patch.object(src.http_server, '_load_service_settings', return_value={
            "vision_api_key": "",
            "vision_base_url": '<script>alert(1)</script>',
            "vision_ocr_model": "test",
            "translate_api_key": "",
            "translate_base_url": "",
            "translate_model": "",
        }):
            html = src.http_server._settings_ui()
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)

    def test_settings_does_not_include_api_key_in_value(self):
        import src.http_server
        with patch.object(src.http_server, '_load_service_settings', return_value={
            "vision_api_key": "sk-test-secret-key",
            "vision_base_url": "https://example.com",
            "vision_ocr_model": "test",
            "translate_api_key": "sk-another-secret",
            "translate_base_url": "",
            "translate_model": "",
        }):
            html = src.http_server._settings_ui()
            self.assertNotIn("sk-test-secret-key", html)
            self.assertNotIn("sk-another-secret", html)
            self.assertIn('data-i18n-ph="settings.key_configured"', html)

    def test_web_ui_escapes_game_names(self):
        import src.http_server
        from src import game_config as gc
        malicious = [{"game_id": "test", "display_name": '<script>alert("xss")</script>'}]
        with patch.object(gc, 'load_all', return_value=malicious),              patch.object(gc, 'get_game_for_ip', return_value='test'):
            # Strip the trusted i18n bootstrap so only user data is checked.
            html = src.http_server._web_ui("test", "192.0.2.10")
            html = html.replace(src.http_server._i18n_snippet(), "")
            self.assertIn('&lt;script&gt;', html)
            self.assertIn('&gt;', html)
            self.assertNotIn('<script>', html)

    def test_web_ui_escapes_client_ip(self):
        import src.http_server
        from src import game_config as gc
        with patch.object(gc, 'load_all', return_value=[{"game_id": "test"}]),              patch.object(gc, 'get_game_for_ip', return_value=''):
            html = src.http_server._web_ui("", '<script>alert("xss")</script>')
            html = html.replace(src.http_server._i18n_snippet(), "")
            self.assertNotIn('<script>', html)
            self.assertIn('&lt;', html)

    def test_settings_copy_has_insecure_context_fallback(self):
        import src.http_server
        with patch.object(src.http_server, '_load_service_settings', return_value={}):
            page = src.http_server._settings_ui()
        self.assertIn("navigator.clipboard &&", page)
        self.assertIn('document.execCommand("copy")', page)
        self.assertIn('document.createElement("textarea")', page)


class SettingsBackupRestoreTests(unittest.TestCase):
    def _get_handler(self, path: str):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = path
        handler.headers = _Headers(0)
        handler.rfile = io.BytesIO(b"")
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def _post_handler(self, body: bytes, path: str = "/settings/restore"):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = path
        handler.headers = _Headers(len(body))
        handler.rfile = io.BytesIO(body)
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def _sample_settings(self) -> dict:
        return {key: f"val-{key}" for key in http_server.SETTINGS_DEFAULTS}

    def test_build_backup_payload(self):
        with patch.object(
            http_server, "_load_service_settings", return_value=self._sample_settings()
        ):
            backup = http_server._build_settings_backup()
        self.assertEqual(backup["_kind"], http_server.SETTINGS_BACKUP_KIND)
        self.assertEqual(backup["version"], http_server.SETTINGS_BACKUP_VERSION)
        self.assertIn("exported_at", backup)
        self.assertEqual(set(backup["settings"]), set(http_server.SETTINGS_DEFAULTS))
        self.assertEqual(
            backup["settings"]["vision_ocr_model"], "val-vision_ocr_model"
        )

    def test_backup_route_sends_json_attachment(self):
        with (
            patch.object(
                http_server, "_load_service_settings", return_value=self._sample_settings()
            ),
            patch.object(http_server, "attachment_response") as respond,
        ):
            self._get_handler("/settings/backup").do_GET()
        respond.assert_called_once()
        args = respond.call_args.args
        self.assertRegex(args[1], r"retroarch-ai-settings-\d{8}-\d{6}\.json")
        payload = json.loads(args[2])
        self.assertEqual(payload["_kind"], http_server.SETTINGS_BACKUP_KIND)
        self.assertIn("application/json", args[3])

    def test_settings_page_contains_backup_controls(self):
        with patch.object(http_server, "_load_service_settings", return_value={}):
            page = http_server._settings_ui()
        self.assertIn("/settings/backup", page)
        self.assertIn('id="backup-restore"', page)
        self.assertIn('id="backup-file"', page)

    def test_parse_accepts_wrapped_and_flat_backups(self):
        wrapped = json.dumps(
            {
                "_kind": http_server.SETTINGS_BACKUP_KIND,
                "version": 1,
                "settings": {"vision_ocr_model": "  m/new  "},
            }
        ).encode("utf-8")
        updates = http_server._parse_restore_payload(wrapped)
        self.assertEqual(updates, {"vision_ocr_model": "m/new"})

        flat = json.dumps(
            {"translate_model": "t/x", "unrelated": "ignored"}
        ).encode("utf-8")
        updates = http_server._parse_restore_payload(flat)
        self.assertEqual(updates, {"translate_model": "t/x"})

    def test_parse_rejects_invalid_backups(self):
        cases = (
            (b"{not json", "invalid_json"),
            (b"[1,2,3]", "backup_not_object"),
            (json.dumps({"settings": "nope"}).encode(), "backup_empty"),
            (json.dumps({"vision_ocr_model": 123}).encode(), "setting_not_string"),
            (json.dumps({"unknown_key": "x"}).encode(), "backup_empty"),
        )
        for raw, code in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(http_server.UiError) as ctx:
                    http_server._parse_restore_payload(raw)
                self.assertEqual(ctx.exception.code, code)

    def test_restore_route_merges_applies_and_replies_success(self):
        current = {key: "" for key in http_server.SETTINGS_DEFAULTS}
        payload = json.dumps(
            {
                "_kind": http_server.SETTINGS_BACKUP_KIND,
                "settings": {
                    "vision_api_key": "sk-restored-123456",
                    "vision_ocr_model": "m/new",
                    "unknown_key": "must-be-ignored",
                },
            }
        ).encode("utf-8")
        with (
            patch.object(
                http_server, "_load_service_settings", return_value=current
            ) as load,
            patch.object(http_server, "_save_service_settings") as save,
            patch.object(http_server, "_apply_service_settings") as apply,
            patch.object(http_server, "json_response") as respond,
        ):
            self._post_handler(payload).do_POST()
        load.assert_called_once()
        saved = save.call_args.args[0]
        self.assertEqual(saved["vision_api_key"], "sk-restored-123456")
        self.assertEqual(saved["vision_ocr_model"], "m/new")
        self.assertNotIn("unknown_key", saved)
        apply.assert_called_once_with(saved)
        self.assertTrue(respond.call_args.args[1]["success"])

    def test_restore_route_rejects_empty_and_oversized_bodies(self):
        with patch.object(http_server, "json_response") as respond:
            self._post_handler(b"").do_POST()
            self.assertFalse(respond.call_args.args[1]["success"])

        big = b"x" * (http_server.MAX_RESTORE_BYTES + 1)
        with (
            patch.object(http_server, "json_response") as respond,
            patch.object(http_server, "_save_service_settings") as save,
        ):
            self._post_handler(big).do_POST()
            self.assertFalse(respond.call_args.args[1]["success"])
            save.assert_not_called()

    def test_restore_route_rejects_bad_json(self):
        with (
            patch.object(http_server, "json_response") as respond,
            patch.object(http_server, "_save_service_settings") as save,
        ):
            self._post_handler(b"{not json").do_POST()
            data = respond.call_args.args[1]
            self.assertFalse(data["success"])
            self.assertIn("JSON", data["error"])
            save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
