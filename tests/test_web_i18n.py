"""Tests for the web UI i18n machinery (translation table + page wiring)."""

import re
import unittest

from src import game_config, http_server
from unittest.mock import patch


def _pages() -> dict[str, str]:
    with (
        patch.object(game_config, "load_all", return_value=[]),
        patch.object(game_config, "get_game_for_ip", return_value=""),
    ):
        return {
            "home": http_server._web_ui("", "192.0.2.10"),
            "settings": http_server._settings_ui(),
            "files": http_server._files_ui(),
        }


# data-i18n / data-i18n-ph / data-i18n-title values (data-i18n-arg-* excluded:
# after "data-i18n" the next char is "-", not "=" or one of the two suffixes).
_ATTR_RE = re.compile(r'data-i18n(?:-ph|-title)?="([a-z0-9_.]+)"')
# Literal t("key" / t('key' calls in page JavaScript (tErr is not matched).
_CALL_RE = re.compile(r"(?<![\w.])t\(\s*[\"']([a-z0-9_.]+)[\"']")


class TranslationTableTests(unittest.TestCase):
    def test_locale_key_parity_and_nonempty(self):
        zh = http_server._UI_STRINGS["zh_CN"]
        en = http_server._UI_STRINGS["en"]
        self.assertEqual(set(zh), set(en))
        empty_zh = [k for k, v in zh.items() if not str(v).strip()]
        empty_en = [k for k, v in en.items() if not str(v).strip()]
        self.assertEqual(empty_zh, [])
        self.assertEqual(empty_en, [])

    def test_default_locale_is_chinese(self):
        self.assertIn("zh_CN", http_server._UI_STRINGS)

    def test_error_codes_match_error_strings(self):
        zh = http_server._UI_STRINGS["zh_CN"]
        string_codes = {
            k[len("errors."):] for k in zh if k.startswith("errors.")
        }
        self.assertEqual(set(http_server._ERROR_CODES), string_codes)

    def test_ui_error_renders_zh_template_with_vars(self):
        err = http_server.UiError("file_too_large", max="1MB")
        self.assertEqual(str(err), "文件过大（上限 1MB）")
        payload = http_server._error_payload(err, success=True)
        self.assertIs(payload["success"], False)
        self.assertEqual(payload["error_code"], "file_too_large")
        self.assertEqual(payload["max"], "1MB")

    def test_unknown_error_code_is_rejected(self):
        with self.assertRaises(ValueError):
            http_server.UiError("not_a_real_code")


class PageWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pages = _pages()

    def test_every_page_has_bootstrap_and_lang_slot(self):
        for name, page in self.pages.items():
            with self.subTest(page=name):
                self.assertIn("window.t", page)
                self.assertIn("window.tErr", page)
                self.assertIn("data-lang-slot", page)

    def test_every_page_sets_html_lang(self):
        # Bootstrap maps zh_CN -> zh-CN / en -> en on <html>.
        for name, page in self.pages.items():
            with self.subTest(page=name):
                self.assertIn('document.documentElement.lang', page)

    def test_all_data_i18n_keys_exist_in_both_locales(self):
        for name, page in self.pages.items():
            keys = _ATTR_RE.findall(page)
            self.assertTrue(keys, name)
            for locale in ("zh_CN", "en"):
                with self.subTest(page=name, locale=locale):
                    missing = [
                        k for k in keys if k not in http_server._UI_STRINGS[locale]
                    ]
                    self.assertEqual(missing, [])

    def test_all_dynamic_t_calls_have_known_keys(self):
        for name, page in self.pages.items():
            # Keys ending in "." are dynamic concatenations (e.g. "lang."+code).
            # The home page has no page-specific JS, so it may have zero calls.
            keys = {k for k in _CALL_RE.findall(page) if not k.endswith(".")}
            for locale in ("zh_CN", "en"):
                with self.subTest(page=name, locale=locale):
                    missing = [
                        k for k in keys if k not in http_server._UI_STRINGS[locale]
                    ]
                    self.assertEqual(missing, [])

    def test_no_untranslated_chinese_in_english_values(self):
        # Guard against forgetting to translate a newly added zh string.
        cjk = re.compile(r"[一-鿿]")
        en = http_server._UI_STRINGS["en"]
        offenders = {
            k: v for k, v in en.items()
            if not k.startswith("lang.") and cjk.search(v)
        }
        self.assertEqual(offenders, {})


if __name__ == "__main__":
    unittest.main()
