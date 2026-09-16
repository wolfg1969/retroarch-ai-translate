"""Tests for the web game-config file manager."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src import config, http_server

try:  # YAML syntax validation only runs when PyYAML is present
    import yaml  # noqa: F401

    HAS_YAML = True
except ModuleNotFoundError:
    HAS_YAML = False


class _Headers:
    def __init__(self, length: int | None = 0):
        self.length = length

    def get(self, name: str, default: str = "") -> str:
        if name == "Content-Length" and self.length is not None:
            return str(self.length)
        return default


class ConfigFilesTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.games = self.root / "games"
        self.games.mkdir()
        self.main_path = self.root / "game_config.yaml"
        self.main_path.write_text(
            "game_id: builtin\ndisplay_name: Built-in\n", encoding="utf-8"
        )
        # Hidden/non-YAML files must never be exposed.
        (self.games / ".device_games.json").write_text("{}", encoding="utf-8")
        (self.games / "notes.txt").write_text("ignore me", encoding="utf-8")
        self._patches = [
            patch.object(config, "CONFIG_DIR", self.games),
            patch.object(config, "GAME_CONFIG_PATH", self.main_path),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def get_handler(self, path: str):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = path
        handler.headers = _Headers(0)
        handler.rfile = io.BytesIO(b"")
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def post_handler(self, path: str, body: bytes):
        handler = object.__new__(http_server.TranslationHandler)
        handler.path = path
        handler.headers = _Headers(len(body))
        handler.rfile = io.BytesIO(body)
        handler.client_address = ("192.0.2.10", 12345)
        return handler

    def json_result(self):
        """Capture the dict passed to the mocked json_response."""
        return http_server.json_response.call_args.args[1]


class SafePathTests(ConfigFilesTestBase):
    def test_valid_names(self):
        for name in ("gba__game.yaml", "my-game_2.yml", "a.yaml"):
            self.assertEqual(
                http_server._safe_config_path(name), (self.games / name).resolve()
            )

    def test_rejects_traversal_and_illegal_names(self):
        for name in (
            "../escape.yaml",
            "..",
            ".hidden.yaml",
            "foo/bar.yaml",
            "foo.txt",
            "yaml.exe",
            "",
            "a" * 200 + ".yaml",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    http_server._safe_config_path(name)


class CrudHelperTests(ConfigFilesTestBase):
    def test_full_lifecycle(self):
        content = "game_id: newgame\ndisplay_name: New Game\n"
        http_server._write_config_file("newgame.yaml", content, main=False)
        self.assertEqual(
            http_server._read_config_file("newgame.yaml", False), content
        )

        listing = http_server._list_config_files()
        names = [f["name"] for f in listing["files"]]
        self.assertEqual(names, ["newgame.yaml"])
        # main + one user file; hidden/non-yaml files excluded
        self.assertEqual(listing["main"]["name"], "game_config.yaml")
        self.assertTrue(listing["main"]["deletable"] is False)
        self.assertTrue(listing["files"][0]["deletable"] is True)

        http_server._delete_config_file("newgame.yaml")
        self.assertEqual(http_server._list_config_files()["files"], [])

    def test_main_config_is_readable_and_writable_but_not_listed_as_user_file(self):
        text = http_server._read_config_file(None, main=True)
        self.assertIn("game_id: builtin", text)
        http_server._write_config_file(None, "game_id: edited\n", main=True)
        self.assertIn("game_id: edited", self.main_path.read_text(encoding="utf-8"))

    def test_oversize_content_rejected(self):
        with self.assertRaises(ValueError):
            http_server._write_config_file(
                "big.yaml", "x" * (http_server.MAX_CONFIG_BYTES + 1), main=False
            )

    @unittest.skipUnless(HAS_YAML, "PyYAML not installed in this environment")
    def test_invalid_yaml_rejected(self):
        with self.assertRaises(ValueError):
            http_server._write_config_file(
                "bad.yaml", "foo: [unclosed\n  bar: : :\n", main=False
            )
        self.assertFalse((self.games / "bad.yaml").exists())


class RouteTests(ConfigFilesTestBase):
    def setUp(self) -> None:
        super().setUp()
        http_server.json_response = MagicMock()
        http_server.attachment_response = MagicMock()
        http_server.html_response = MagicMock()

    def test_list_and_get_routes(self):
        (self.games / "x.yaml").write_text("game_id: x\n", encoding="utf-8")
        self.get_handler("/files/list").do_GET()
        data = self.json_result()
        self.assertIn("main", data)
        self.assertEqual([f["name"] for f in data["files"]], ["x.yaml"])

        self.get_handler("/files/get?name=x.yaml").do_GET()
        data = self.json_result()
        self.assertEqual(data["content"], "game_id: x\n")
        self.assertEqual(data["name"], "x.yaml")

    def test_get_unknown_file_is_error(self):
        self.get_handler("/files/get?name=nope.yaml").do_GET()
        data = self.json_result()
        self.assertIn("error", data)

    def test_traversal_blocked_on_route(self):
        self.get_handler("/files/get?name=..%2F..%2Fetc%2Fpasswd").do_GET()
        data = self.json_result()
        self.assertIn("error", data)

    def test_download_routes_to_attachment(self):
        self.get_handler("/files/download?main=1").do_GET()
        args = http_server.attachment_response.call_args.args
        self.assertEqual(args[1], "game_config.yaml")
        self.assertIn(b"game_id: builtin", args[2])

    def test_save_and_delete_routes(self):
        body = json.dumps({"name": "web.yaml", "content": "game_id: web\n"}).encode()
        self.post_handler("/files/save", body).do_POST()
        self.assertTrue(self.json_result()["success"])
        self.assertTrue((self.games / "web.yaml").is_file())

        self.post_handler(
            "/files/delete", json.dumps({"name": "web.yaml"}).encode()
        ).do_POST()
        self.assertTrue(self.json_result()["success"])
        self.assertFalse((self.games / "web.yaml").exists())

    @unittest.skipUnless(HAS_YAML, "PyYAML not installed in this environment")
    def test_route_reports_invalid_yaml_as_error(self):
        body = json.dumps(
            {"name": "bad.yaml", "content": "foo: [unclosed\n"}
        ).encode()
        self.post_handler("/files/save", body).do_POST()
        result = self.json_result()
        self.assertFalse(result["success"])
        self.assertEqual(result["error_code"], "invalid_yaml")
        self.assertIn("YAML", result["error"])
        self.assertFalse((self.games / "bad.yaml").exists())

    def test_save_rejects_bad_name_and_traversal(self):
        for name in ("../x.yaml", "x.txt"):
            body = json.dumps({"name": name, "content": "x: 1\n"}).encode()
            self.post_handler("/files/save", body).do_POST()
            result = self.json_result()
            self.assertFalse(result["success"], name)
            self.assertEqual(result["error_code"], "bad_name")
            self.assertIn("文件名", result["error"])

    def test_save_main_ignores_name(self):
        body = json.dumps(
            {"name": "ignored.yaml", "content": "game_id: m\n", "main": True}
        ).encode()
        self.post_handler("/files/save", body).do_POST()
        self.assertTrue(self.json_result()["success"])
        self.assertIn("game_id: m", self.main_path.read_text(encoding="utf-8"))
        self.assertFalse((self.games / "ignored.yaml").exists())

    def test_upload_requires_overwrite_confirmation(self):
        (self.games / "up.yaml").write_text("old\n", encoding="utf-8")
        handler = self.post_handler("/files/upload?name=up.yaml", b"game_id: up\n")
        handler.do_POST()
        result = self.json_result()
        self.assertFalse(result["success"])
        self.assertEqual((self.games / "up.yaml").read_text(encoding="utf-8"), "old\n")

        handler = self.post_handler(
            "/files/upload?name=up.yaml&overwrite=1", b"game_id: up\n"
        )
        handler.do_POST()
        self.assertTrue(self.json_result()["success"])
        self.assertEqual((self.games / "up.yaml").read_text(encoding="utf-8"),
                         "game_id: up\n")

    def test_upload_validates_filename(self):
        self.post_handler("/files/upload?name=..%2Fevil.txt", b"x").do_POST()
        self.assertFalse(self.json_result()["success"])

    def test_files_page_is_served_and_linked(self):
        self.get_handler("/files").do_GET()
        http_server.html_response.assert_called_once()
        page = http_server.html_response.call_args.args[1]
        for marker in ('id="file-rows"', 'id="editor"', 'id="btn-upload"',
                       'id="hl"', "hlLine", "renderHighlight",
                       "/files/list", "/files/save"):
            self.assertIn(marker, page)
        self.assertIn("/files", http_server._web_ui("", ""))


if __name__ == "__main__":
    unittest.main()
