"""HTTP server — RetroArch AI Service protocol handler + web UI."""

import base64
import html
import json
import os
import re
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import config, cache, ocr, translate, overlay, game_config


def parse_output_modes(raw_output: str | None) -> set[str]:
    if not raw_output:
        return {"sound", "wav"}
    parts = {part.strip().lower() for part in raw_output.split(",") if part.strip()}
    modes: set[str] = set()
    if "text" in parts:
        modes.add("text")
    if "sound" in parts or "wav" in parts:
        modes.add("sound")
    if "image" in parts or "png" in parts or "png-a" in parts:
        modes.add("image")
    return modes or {"text"}


def json_response(
    handler: BaseHTTPRequestHandler,
    data: dict[str, Any],
    *,
    log_payload: bool = True,
) -> None:
    if log_payload:
        print(f"[Response] {json.dumps(data, ensure_ascii=False)}", flush=True)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def html_response(handler: BaseHTTPRequestHandler, html: str) -> None:
    body = html.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def attachment_response(
    handler: BaseHTTPRequestHandler,
    filename: str,
    body: bytes,
    content_type: str = "application/octet-stream",
) -> None:
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Disposition", f'attachment; filename="{filename}"')
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


SETTINGS_DEFAULTS = {
    "vision_api_key": "",
    "vision_base_url": "https://api.siliconflow.cn/v1",
    "vision_ocr_model": "PaddlePaddle/PaddleOCR-VL-1.5",
    "translate_api_key": "",
    "translate_base_url": "https://api.siliconflow.cn/v1",
    "translate_model": "deepseek-ai/DeepSeek-V4-Flash",
}


def _load_service_settings() -> dict[str, Any]:
    """Load saved settings, falling back to current config module values."""
    base = {
        "vision_api_key": config.VISION_API_KEY,
        "vision_base_url": config.VISION_BASE_URL,
        "vision_ocr_model": config.VISION_OCR_MODEL,
        "translate_api_key": config.TRANSLATE_API_KEY,
        "translate_base_url": config.TRANSLATE_BASE_URL,
        "translate_model": config.TRANSLATE_MODEL,
    }
    try:
        path = config.SERVICE_SETTINGS_PATH
        if path.exists():
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return {**base, **data}
    except Exception:
        pass
    return base


def _save_service_settings(data: dict[str, Any]) -> None:
    path = config.SERVICE_SETTINGS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic replace: both the service subprocess and the Decky loader
    # process persist this same file.
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp_path.replace(path)


def _apply_service_settings(data: dict[str, Any]) -> None:
    """Push persisted settings into the live env/config of this process."""
    for key in SETTINGS_DEFAULTS:
        val = data.get(key, "")
        if val:
            os.environ[key.upper()] = val
            setattr(config, key.upper(), val)


# ── Web UI i18n ──────────────────────────────────────────────────────
# Single source of UI strings. Static markup uses data-i18n attributes,
# page JS uses t("key", vars); server errors carry error_code and the
# client translates them via tErr(data). zh_CN is the default locale.
_UI_STRINGS: dict[str, dict[str, str]] = {
    "zh_CN": {
        "lang.zh_CN": "简体中文",
        "lang.en": "English",
        "common.back_home": "← 返回首页",
        "settings.title": "⚙️ API 设置",
        "settings.secret_note": "密码字段留空会保留现有密钥。日志可能包含游戏文字与客户端 IP。",
        "settings.saved": "✅ 设置已保存，服务已自动应用",
        "settings.fld_vision_key": "Vision API Key",
        "settings.fld_vision_url": "Vision API URL",
        "settings.fld_vision_model": "Vision OCR Model",
        "settings.fld_translate_key": "Translate API Key（可选）",
        "settings.fld_translate_url": "Translate API URL",
        "settings.fld_translate_model": "Translate Model",
        "settings.key_configured": "已配置，留空保持不变",
        "settings.save": "💾 保存设置",
        "settings.backup_title": "💾 备份与恢复",
        "settings.backup_note_a": "备份只包含上述 6 项 API 设置（含密钥，为",
        "settings.backup_plain": "明文 JSON",
        "settings.backup_note_b": "，请妥善保管），不包含游戏选择与自定义游戏配置。",
        "settings.backup_note_c": "恢复会立即覆盖对应设置并生效（Decky 面板约 3 秒内同步）。",
        "settings.backup_download": "⬇️ 下载当前设置备份",
        "settings.restore": "⬆️ 恢复设置",
        "settings.logs_title": "📋 服务日志",
        "settings.logs_note": "最多保留最近 1000 行；页面默认实时增量刷新。",
        "settings.pause": "暂停",
        "settings.resume": "继续",
        "settings.refresh": "立即刷新",
        "settings.autoscroll_on": "自动滚动：开",
        "settings.autoscroll_off": "自动滚动：关",
        "settings.copy": "复制",
        "settings.download": "下载",
        "settings.filter_ph": "筛选日志…",
        "settings.log_connecting": "正在连接日志…",
        "settings.log_lines": "{shown} 行显示 / {total} 行保留",
        "settings.log_paused": "已暂停",
        "settings.log_read_fail": "日志读取失败：{detail}",
        "settings.log_resynced": "较早日志已淘汰，已重新同步",
        "settings.log_connect_fail": "日志连接失败：{detail}",
        "settings.log_copied": "日志已复制",
        "settings.copy_fail": "复制失败：{detail}",
        "settings.copy_unsupported": "浏览器不支持自动复制",
        "settings.backup_select": "请先选择备份文件（.json）",
        "settings.restore_confirm": "恢复将立即覆盖当前 API 设置并生效，确定继续？",
        "settings.restoring": "正在恢复…",
        "settings.restore_ok": "✅ 恢复成功，设置已生效",
        "settings.restore_failed": "恢复失败",
        "settings.restore_fail_net": "❌ 恢复失败：{detail}",
        "settings.files_link": "🗂️ 游戏配置文件管理",
        "files.title": "🗂️ 游戏配置文件管理",
        "files.intro_a": "管理用户配置目录中的 YAML 游戏配置（",
        "files.intro_b": "）。保存后",
        "files.intro_effect": "立即生效",
        "files.intro_c": "，无需重启服务。文件名仅允许字母数字、",
        "files.intro_d": "，扩展名",
        "files.intro_e": "，单个文件上限 1MB。",
        "files.main_title": "主配置",
        "files.user_title": "用户配置文件",
        "files.col_file": "文件",
        "files.col_size": "大小",
        "files.col_mtime": "修改时间",
        "files.loading": "加载中…",
        "files.new_ph": "新文件名，例如 gba__mygame.yaml",
        "files.create": "＋ 新建",
        "files.upload": "⬆️ 上传",
        "files.main_tag": "主配置",
        "files.save": "💾 保存",
        "files.delete": "🗑 删除",
        "files.cancel": "取消",
        "files.back_settings": "← 返回设置",
        "files.edit": "编辑",
        "files.download": "下载",
        "files.delete_btn": "删除",
        "files.main_missing": "主配置文件不存在",
        "files.no_user": "暂无用户配置文件",
        "files.list_fail": "列表加载失败：{detail}",
        "files.read_fail": "文件读取失败：{detail}",
        "files.saved": "✅ 已保存并生效",
        "files.save_failed": "保存失败",
        "files.save_fail_net": "保存失败：{detail}",
        "files.confirm_delete": "确定删除 {name}？此操作不可恢复。",
        "files.deleted": "✅ 已删除 {name}",
        "files.delete_failed": "删除失败",
        "files.select_yaml": "请先选择 .yaml 文件",
        "files.confirm_overwrite": "{name} 已存在，确定覆盖？",
        "files.uploaded": "✅ 已上传 {name}",
        "files.upload_failed": "上传失败",
        "files.upload_fail_net": "上传失败：{detail}",
        "home.current_label": "当前游戏：",
        "home.current_none": "未设置（自动检测或使用术语表）",
        "home.device_ip": "设备 IP：{ip}",
        "home.autodetect": "-- 自动检测 --",
        "home.switch": "切换游戏",
        "home.loaded_count": "服务已加载 {count} 个游戏配置。选择“自动检测”将根据 RetroArch 发送的游戏标识自动匹配配置。",
        "home.settings_link": "⚙️ API 设置",
        "home.files_link": "🗂️ 配置文件",
        "errors.invalid_json": "文件不是有效的 JSON",
        "errors.backup_not_object": "备份内容必须是 JSON 对象",
        "errors.setting_not_string": "设置项 {key} 必须是字符串",
        "errors.backup_empty": "备份中没有可恢复的设置项",
        "errors.missing_backup": "缺少备份文件内容",
        "errors.backup_too_large": "备份文件过大（上限 {max}）",
        "errors.bad_name": "文件名不合法（仅允许字母数字、.、_、-，以 .yaml/.yml 结尾）",
        "errors.bad_path": "非法的文件路径",
        "errors.file_not_found": "文件不存在",
        "errors.file_too_large": "文件过大（上限 {max}）",
        "errors.content_not_text": "内容必须是文本",
        "errors.invalid_yaml": "YAML 语法错误：{detail}",
        "errors.missing_name": "缺少文件名",
        "errors.missing_content": "缺少文件内容",
        "errors.file_exists_confirm": "文件已存在（需要覆盖确认）",
        "errors.list_failed": "配置列表读取失败：{detail}",
        "errors.body_missing": "请求内容缺失或过大",
        "errors.body_not_object": "请求必须是 JSON 对象",
        "errors.invalid_request": "无效的请求：{detail}",
        "errors.logs_unavailable": "日志暂时不可用",
    },
    "en": {
        "lang.zh_CN": "简体中文",
        "lang.en": "English",
        "common.back_home": "← Back home",
        "settings.title": "⚙️ API Settings",
        "settings.secret_note": "Leave password fields blank to keep existing keys. Logs may contain game text and client IPs.",
        "settings.saved": "✅ Settings saved and applied automatically",
        "settings.fld_vision_key": "Vision API Key",
        "settings.fld_vision_url": "Vision API URL",
        "settings.fld_vision_model": "Vision OCR Model",
        "settings.fld_translate_key": "Translate API Key (optional)",
        "settings.fld_translate_url": "Translate API URL",
        "settings.fld_translate_model": "Translate Model",
        "settings.key_configured": "Configured; leave blank to keep unchanged",
        "settings.save": "💾 Save settings",
        "settings.backup_title": "💾 Backup & restore",
        "settings.backup_note_a": "The backup contains only the six API settings above (keys included, stored as ",
        "settings.backup_plain": "plaintext JSON",
        "settings.backup_note_b": "; keep it somewhere safe). It does not include the selected game or custom game configs.",
        "settings.backup_note_c": "Restoring immediately overwrites and applies those settings (the Decky panel syncs within about 3 seconds).",
        "settings.backup_download": "⬇️ Download settings backup",
        "settings.restore": "⬆️ Restore settings",
        "settings.logs_title": "📋 Service logs",
        "settings.logs_note": "The latest 1000 lines are retained; the page polls incrementally by default.",
        "settings.pause": "Pause",
        "settings.resume": "Resume",
        "settings.refresh": "Refresh now",
        "settings.autoscroll_on": "Auto-scroll: On",
        "settings.autoscroll_off": "Auto-scroll: Off",
        "settings.copy": "Copy",
        "settings.download": "Download",
        "settings.filter_ph": "Filter logs…",
        "settings.log_connecting": "Connecting to log stream…",
        "settings.log_lines": "{shown} shown / {total} retained",
        "settings.log_paused": "paused",
        "settings.log_read_fail": "Failed to read logs: {detail}",
        "settings.log_resynced": "Older logs were dropped; resynced.",
        "settings.log_connect_fail": "Log connection failed: {detail}",
        "settings.log_copied": "Logs copied",
        "settings.copy_fail": "Copy failed: {detail}",
        "settings.copy_unsupported": "Automatic copy is not supported in this browser",
        "settings.backup_select": "Please choose a backup file (.json) first",
        "settings.restore_confirm": "Restoring will immediately overwrite the current API settings. Continue?",
        "settings.restoring": "Restoring…",
        "settings.restore_ok": "✅ Restore complete; settings applied",
        "settings.restore_failed": "Restore failed",
        "settings.restore_fail_net": "❌ Restore failed: {detail}",
        "settings.files_link": "🗂️ Game config file manager",
        "files.title": "🗂️ Game config files",
        "files.intro_a": "Manage YAML game configs in the user config directory (",
        "files.intro_b": "). Edits take ",
        "files.intro_effect": "effect immediately",
        "files.intro_c": " with no service restart. Filenames may contain only letters, digits, ",
        "files.intro_d": ", and must end in ",
        "files.intro_e": "; each file is capped at 1MB.",
        "files.main_title": "Main config",
        "files.user_title": "User config files",
        "files.col_file": "File",
        "files.col_size": "Size",
        "files.col_mtime": "Modified",
        "files.loading": "Loading…",
        "files.new_ph": "New filename, e.g. gba__mygame.yaml",
        "files.create": "＋ New",
        "files.upload": "⬆️ Upload",
        "files.main_tag": "Main",
        "files.save": "💾 Save",
        "files.delete": "🗑 Delete",
        "files.cancel": "Cancel",
        "files.back_settings": "← Back to settings",
        "files.edit": "Edit",
        "files.download": "Download",
        "files.delete_btn": "Delete",
        "files.main_missing": "Main config file does not exist",
        "files.no_user": "No user config files yet",
        "files.list_fail": "Failed to load list: {detail}",
        "files.read_fail": "Failed to read file: {detail}",
        "files.saved": "✅ Saved and applied",
        "files.save_failed": "Save failed",
        "files.save_fail_net": "Save failed: {detail}",
        "files.confirm_delete": "Delete {name}? This cannot be undone.",
        "files.deleted": "✅ Deleted {name}",
        "files.delete_failed": "Delete failed",
        "files.select_yaml": "Please choose a .yaml file first",
        "files.confirm_overwrite": "{name} already exists. Overwrite?",
        "files.uploaded": "✅ Uploaded {name}",
        "files.upload_failed": "Upload failed",
        "files.upload_fail_net": "Upload failed: {detail}",
        "home.current_label": "Current game: ",
        "home.current_none": "Not set (auto-detect, or the glossary is used)",
        "home.device_ip": "Device IP: {ip}",
        "home.autodetect": "-- Auto-detect --",
        "home.switch": "Switch game",
        "home.loaded_count": "The service has loaded {count} game config(s). Pick “Auto-detect” to match a config from the game id RetroArch sends.",
        "home.settings_link": "⚙️ API settings",
        "home.files_link": "🗂️ Config files",
        "errors.invalid_json": "The file is not valid JSON",
        "errors.backup_not_object": "Backup content must be a JSON object",
        "errors.setting_not_string": "Setting {key} must be a string",
        "errors.backup_empty": "The backup contains no restorable settings",
        "errors.missing_backup": "Missing backup file content",
        "errors.backup_too_large": "Backup file is too large (limit {max})",
        "errors.bad_name": "Invalid filename (letters, digits, ., _, - only, ending in .yaml/.yml)",
        "errors.bad_path": "Illegal file path",
        "errors.file_not_found": "File not found",
        "errors.file_too_large": "File too large (limit {max})",
        "errors.content_not_text": "Content must be text",
        "errors.invalid_yaml": "YAML syntax error: {detail}",
        "errors.missing_name": "Missing file name",
        "errors.missing_content": "Missing file content",
        "errors.file_exists_confirm": "File already exists (overwrite confirmation required)",
        "errors.list_failed": "Failed to read config list: {detail}",
        "errors.body_missing": "Request body missing or too large",
        "errors.body_not_object": "Request body must be a JSON object",
        "errors.invalid_request": "Invalid request: {detail}",
        "errors.logs_unavailable": "Logs are temporarily unavailable",
    },
}

# Every errors.* key is a valid error_code value.
_ERROR_CODES = frozenset(
    key.split(".", 1)[1]
    for key in _UI_STRINGS["zh_CN"]
    if key.startswith("errors.")
)


class UiError(ValueError):
    """User-facing error carrying an i18n error_code and template vars.

    The Chinese message (kept for logs, RetroArch clients and the no-code
    fallback) is rendered from the zh_CN errors.* template so server text
    stays in sync with the translation table.
    """

    def __init__(self, code: str, **vars: Any) -> None:
        if code not in _ERROR_CODES:
            raise ValueError(f"unknown error_code: {code}")
        self.code = code
        self.vars = vars
        message = _UI_STRINGS["zh_CN"]["errors." + code]
        for name, value in vars.items():
            message = message.replace("{" + name + "}", str(value))
        super().__init__(message)


def _error_payload(exc: UiError, *, success: bool = False) -> dict[str, Any]:
    """JSON error body: Chinese message + machine code + template vars."""
    data: dict[str, Any] = {"success": False} if success else {}
    data["error"] = str(exc)
    data["error_code"] = exc.code
    data.update(exc.vars)
    return data


def _i18n_snippet() -> str:
    """Shared <style>+<script> injected into every web page's <head>."""
    # JSON is embedded verbatim; escape "<" so a value can't close <script>.
    strings_json = json.dumps(_UI_STRINGS, ensure_ascii=False).replace("<", "\\u003c")
    return """<style>.lang-select{font-size:.8em;padding:.2em .4em;margin-left:.6em;vertical-align:middle;border-radius:5px;}</style>
<script>
(function(){
  var I18N = /*__I18N_DATA__*/;
  var DEFAULT_LANG = "zh_CN";
  var SUPPORTED = ["zh_CN", "en"];
  var lang = DEFAULT_LANG;
  try {
    var saved = localStorage.getItem("ui_lang");
    if (saved && I18N[saved]) {
      lang = saved;
    } else {
      var langs = (navigator.languages && navigator.languages.length)
        ? navigator.languages : [navigator.language || ""];
      for (var i = 0; i < langs.length; i++) {
        var l = String(langs[i]).toLowerCase();
        if (l.indexOf("zh") === 0) { lang = "zh_CN"; break; }
        if (l.indexOf("en") === 0) { lang = "en"; break; }
      }
    }
  } catch (e) {}

  function t(key, vars) {
    var s = (I18N[lang] && I18N[lang][key])
      || (I18N[DEFAULT_LANG] && I18N[DEFAULT_LANG][key]) || key;
    if (vars) Object.keys(vars).forEach(function(k) {
      s = String(s).split("{" + k + "}").join(vars[k] == null ? "" : String(vars[k]));
    });
    return s;
  }
  function tErr(data) {
    if (!data) return "";
    var code = "errors." + data.error_code;
    if (data.error_code && I18N[lang] && I18N[lang][code]) {
      var vars = {};
      Object.keys(data).forEach(function(k) {
        if (k !== "success" && k !== "error" && k !== "error_code") vars[k] = data[k];
      });
      return t(code, vars);
    }
    return data.error || "";
  }
  function buildSwitcher(slot) {
    if (slot.dataset.langReady) return;
    slot.dataset.langReady = "1";
    var sel = document.createElement("select");
    sel.className = "lang-select";
    SUPPORTED.forEach(function(code) {
      var o = document.createElement("option");
      o.value = code;
      o.textContent = t("lang." + code);
      if (code === lang) o.selected = true;
      sel.appendChild(o);
    });
    sel.addEventListener("change", function() {
      lang = sel.value;
      try { localStorage.setItem("ui_lang", lang); } catch (e) {}
      applyI18n();
      window.dispatchEvent(new Event("langchange"));
    });
    slot.appendChild(sel);
  }
  function applyI18n() {
    document.querySelectorAll("[data-i18n]").forEach(function(el) {
      var vars = {};
      for (var i = 0; i < el.attributes.length; i++) {
        var a = el.attributes[i];
        if (a.name.indexOf("data-i18n-arg-") === 0) vars[a.name.slice(14)] = a.value;
      }
      el.textContent = t(el.getAttribute("data-i18n"), vars);
    });
    document.querySelectorAll("[data-i18n-ph]").forEach(function(el) {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-ph")));
    });
    document.querySelectorAll("[data-i18n-title]").forEach(function(el) {
      el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
    });
    document.documentElement.lang = (lang === "zh_CN") ? "zh-CN" : lang;
    document.querySelectorAll("[data-lang-slot]").forEach(buildSwitcher);
  }
  window.t = t;
  window.tErr = tErr;
  window.uiLang = function() { return lang; };
  function init() { applyI18n(); window.dispatchEvent(new Event("langchange")); }
  if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", init);
  else init();
})();
</script>""".replace("/*__I18N_DATA__*/", strings_json)


# ── Settings backup / restore ────────────────────────────────────────

SETTINGS_BACKUP_KIND = "retroarch-ai-translate-settings"
SETTINGS_BACKUP_VERSION = 1
MAX_RESTORE_BYTES = 256 * 1024


def _build_settings_backup() -> dict[str, Any]:
    """Snapshot the effective service settings for download."""
    from datetime import datetime, timezone

    settings = _load_service_settings()
    return {
        "_kind": SETTINGS_BACKUP_KIND,
        "version": SETTINGS_BACKUP_VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "settings": {
            key: str(settings.get(key, "")) for key in SETTINGS_DEFAULTS
        },
    }


def _parse_restore_payload(raw: bytes) -> dict[str, str]:
    """Validate an uploaded backup; returns the settings updates.

    Raises UiError (with error_code) on any validation failure.
    """
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UiError("invalid_json")
    if not isinstance(obj, dict):
        raise UiError("backup_not_object")
    # Accept both the wrapped backup format and a flat settings object.
    candidate = obj.get("settings") if isinstance(obj.get("settings"), dict) else obj
    updates: dict[str, str] = {}
    for key in SETTINGS_DEFAULTS:
        if key not in candidate:
            continue
        value = candidate[key]
        if not isinstance(value, str):
            raise UiError("setting_not_string", key=key)
        updates[key] = value.strip()
    if not updates:
        raise UiError("backup_empty")
    return updates


# ── Game config file manager ─────────────────────────────────────────

MAX_CONFIG_BYTES = 1024 * 1024  # 1 MiB per YAML file
# Conservative whitelist: no path separators, no leading dot, lowercase
# yaml/yml suffix (load_all() globs lowercase).
_CONFIG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,126}\.ya?ml$")


def _config_root() -> Path:
    """Return the resolved user game-config directory, creating it."""
    root = config.CONFIG_DIR
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _safe_config_path(name: str) -> Path:
    """Resolve *name* inside CONFIG_DIR or raise ValueError."""
    if not isinstance(name, str) or not _CONFIG_NAME_RE.fullmatch(name):
        raise UiError("bad_name")
    root = _config_root()
    target = (root / name).resolve()
    # Defence in depth against traversal/symlink escapes.
    if target == root or root not in target.parents:
        raise UiError("bad_path")
    return target


def _file_record(path: Path, *, main: bool = False) -> dict[str, Any] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return {
        "name": path.name,
        "size": stat.st_size,
        "mtime": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "main": main,
        "editable": True,
        "deletable": not main,
    }


def _list_config_files() -> dict[str, Any]:
    main = _file_record(config.GAME_CONFIG_PATH, main=True)
    root = _config_root()
    files = []
    for ext in ("*.yaml", "*.yml"):
        files.extend(root.glob(ext))
    records = [
        rec
        for path in sorted(set(files), key=lambda p: p.name.lower())
        if path.is_file() and (rec := _file_record(path)) is not None
    ]
    return {"root": str(root), "main": main, "files": records}


def _read_config_file(name: str | None, main: bool) -> str:
    path = config.GAME_CONFIG_PATH if main else _safe_config_path(name or "")
    if not path.is_file():
        raise UiError("file_not_found")
    data = path.read_bytes()
    if len(data) > MAX_CONFIG_BYTES:
        raise UiError("file_too_large", max="1MB")
    return data.decode("utf-8")


def _validate_yaml_text(content: str) -> None:
    """Best-effort syntax check (zero-dep fallback parser never raises)."""
    try:
        import yaml  # type: ignore
    except ModuleNotFoundError:
        return
    try:
        list(yaml.safe_load_all(content))
    except yaml.YAMLError as exc:
        detail = str(exc).strip().splitlines()
        raise UiError(
            "invalid_yaml", detail=(detail[0] if detail else "")
        ) from exc


def _write_config_file(name: str | None, content: str, main: bool) -> None:
    if not isinstance(content, str):
        raise UiError("content_not_text")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_CONFIG_BYTES:
        raise UiError("file_too_large", max="1MB")
    _validate_yaml_text(content)
    path = config.GAME_CONFIG_PATH if main else _safe_config_path(name or "")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_bytes(encoded)
    tmp_path.replace(path)
    print(f"[Config] {'main config' if main else path.name} saved", flush=True)


def _delete_config_file(name: str) -> None:
    path = _safe_config_path(name)
    if not path.is_file():
        raise UiError("file_not_found")
    path.unlink()
    print(f"[Config] {name} deleted", flush=True)


def _settings_ui(saved: bool = False) -> str:
    settings = _load_service_settings()
    msg = (
        '<p class="saved" data-i18n="settings.saved"></p>'
        if saved else ""
    )

    def row(label_key: str, key: str, pw: bool = False) -> str:
        configured = bool(settings.get(key))
        input_type = "password" if pw else "text"
        value = "" if pw else html.escape(str(settings.get(key, "")), quote=True)
        # English fallback text keeps the form readable without JS.
        fallback = _UI_STRINGS["en"][label_key]
        ph_attr = (
            ' data-i18n-ph="settings.key_configured"' if pw and configured else ""
        )
        return f"""<label data-i18n="{label_key}">{html.escape(fallback, quote=True)}</label>
        <input type="{input_type}" name="{html.escape(key, quote=True)}"
          value="{value}"{ph_attr}>"""

    return f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Settings — RetroArch AI Translate</title>
{_i18n_snippet()}
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: system-ui, sans-serif; max-width: 880px; margin: 2em auto; padding: 0 1em; }}
  h1 {{ font-size: 1.35em; }}
  h2 {{ margin: 1.8em 0 0.5em; font-size: 1.15em; }}
  label {{ display:block; margin-top:0.8em; font-weight:600; }}
  input {{ width:100%; padding:0.55em; font-size:1em; box-sizing:border-box; }}
  button {{ padding:0.55em 0.8em; border:0; border-radius:6px; cursor:pointer; }}
  .primary {{ width:100%; margin-top:1.2em; font-size:1.05em; background:#388e3c; color:#fff; }}
  .saved {{ color:#4caf50; text-align:center; }}
  .muted {{ color:#888; font-size:0.85em; }}
  .backup-bar {{ display:flex; flex-wrap:wrap; gap:0.6em; align-items:center; margin:0.7em 0; }}
  .backup-bar .button {{ display:inline-block; padding:0.55em 0.8em; border-radius:6px;
    background:#555; color:#fff; text-decoration:none; font-size:0.95em; }}
  .backup-bar input[type=file] {{ flex:1 1 200px; min-width:0; font-size:0.9em; }}
  .backup-bar button {{ background:#1565c0; color:#fff; }}
  #backup-status {{ min-height:1.3em; }}
  .log-toolbar {{ display:flex; flex-wrap:wrap; gap:0.5em; align-items:center; margin:0.7em 0; }}
  .log-toolbar button {{ background:#555; color:#fff; }}
  .log-filter {{ flex:1 1 220px; min-width:0; }}
  #log-view {{ height:420px; overflow:auto; background:#111; color:#ddd; padding:10px;
    font:12px/1.45 ui-monospace, SFMono-Regular, Consolas, monospace; white-space:pre-wrap;
    word-break:break-word; border-radius:6px; border:1px solid #444; }}
  #log-status {{ min-height:1.3em; }}
  .footer {{ text-align:center; margin:1.5em 0; }}
  a {{ color:#888; }}
  @media (max-width:600px) {{ body {{ margin-top:1em; }} #log-view {{ height:55vh; }} }}
</style>
</head>
<body>
<h1 data-i18n="settings.title">⚙️ API Settings</h1>
<p class="muted" data-i18n="settings.secret_note"></p>
{msg}
<form method="post" action="/settings">
  {row("settings.fld_vision_key", "vision_api_key", pw=True)}
  {row("settings.fld_vision_url", "vision_base_url")}
  {row("settings.fld_vision_model", "vision_ocr_model")}
  {row("settings.fld_translate_key", "translate_api_key", pw=True)}
  {row("settings.fld_translate_url", "translate_base_url")}
  {row("settings.fld_translate_model", "translate_model")}
  <button class="primary" type="submit" data-i18n="settings.save">💾 Save settings</button>
</form>

<h2 data-i18n="settings.backup_title">💾 Backup &amp; restore</h2>
<p class="muted">
  <span data-i18n="settings.backup_note_a"></span><b data-i18n="settings.backup_plain"></b><span data-i18n="settings.backup_note_b"></span>
  <span data-i18n="settings.backup_note_c"></span>
</p>
<div class="backup-bar">
  <a class="button" href="/settings/backup" download data-i18n="settings.backup_download">⬇️ Download settings backup</a>
  <input id="backup-file" type="file" accept="application/json,.json">
  <button id="backup-restore" type="button" data-i18n="settings.restore">⬆️ Restore settings</button>
</div>
<div id="backup-status" class="muted"></div>

<h2 data-i18n="settings.logs_title">📋 Service logs</h2>
<p class="muted" data-i18n="settings.logs_note"></p>
<div class="log-toolbar">
  <button id="log-pause" type="button" data-i18n="settings.pause">Pause</button>
  <button id="log-refresh" type="button" data-i18n="settings.refresh">Refresh now</button>
  <button id="log-scroll" type="button" data-i18n="settings.autoscroll_on">Auto-scroll: On</button>
  <button id="log-copy" type="button" data-i18n="settings.copy">Copy</button>
  <button id="log-download" type="button" data-i18n="settings.download">Download</button>
  <input id="log-filter" class="log-filter" type="search" data-i18n-ph="settings.filter_ph">
</div>
<div id="log-status" class="muted" data-i18n="settings.log_connecting"></div>
<div id="log-view" role="log" aria-live="polite"></div>

<p class="footer">
  <a href="/files" data-i18n="settings.files_link">🗂️ Game config file manager</a>
  &nbsp;·&nbsp; <a href="/" data-i18n="common.back_home">← Back home</a>
  &nbsp;·&nbsp; <span data-lang-slot></span>
</p>
<script>
(() => {{
  const capacity = 1000;
  const view = document.getElementById("log-view");
  const status = document.getElementById("log-status");
  const filter = document.getElementById("log-filter");
  const pauseButton = document.getElementById("log-pause");
  const scrollButton = document.getElementById("log-scroll");
  let records = [];
  let cursor = null;
  let paused = false;
  let autoScroll = true;
  let loading = false;

  function visibleText() {{
    const term = filter.value.toLowerCase();
    return records
      .filter(item => !term || item.text.toLowerCase().includes(term))
      .map(item => item.text)
      .join("\\n");
  }}

  function render(message = "") {{
    const text = visibleText();
    view.textContent = text;
    if (autoScroll) view.scrollTop = view.scrollHeight;
    const shown = text ? text.split("\\n").length : 0;
    if (!message) {{
      message = t("settings.log_lines", {{ shown: shown, total: records.length }})
        + (paused ? " · " + t("settings.log_paused") : "");
    }}
    status.textContent = message;
  }}

  async function loadLogs(reset = false) {{
    if (loading || (paused && !reset) || document.hidden) return;
    loading = true;
    try {{
      const query = reset || cursor === null
        ? "?lines=500"
        : `?lines=1000&after=${{encodeURIComponent(cursor)}}`;
      const response = await fetch("/logs" + query, {{ cache: "no-store" }});
      const data = await response.json();
      if (reset || cursor === null || data.truncated) records = [];
      if (Array.isArray(data.logs)) records.push(...data.logs);
      records = records.slice(-capacity);
      cursor = Number.isInteger(data.cursor) ? data.cursor : cursor;
      render(data.error
        ? t("settings.log_read_fail", {{ detail: tErr(data) }})
        : (data.truncated ? t("settings.log_resynced") : ""));
    }} catch (error) {{
      render(t("settings.log_connect_fail", {{ detail: String(error) }}));
    }} finally {{
      loading = false;
    }}
  }}

  function syncButtonLabels() {{
    pauseButton.textContent = t(paused ? "settings.resume" : "settings.pause");
    scrollButton.textContent = t(autoScroll
      ? "settings.autoscroll_on" : "settings.autoscroll_off");
  }}
  pauseButton.addEventListener("click", () => {{
    paused = !paused;
    syncButtonLabels();
    render();
    if (!paused) loadLogs(false);
  }});
  document.getElementById("log-refresh").addEventListener("click", () => loadLogs(true));
  scrollButton.addEventListener("click", () => {{
    autoScroll = !autoScroll;
    syncButtonLabels();
    render();
  }});
  view.addEventListener("scroll", () => {{
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 30;
    if (!atBottom && autoScroll) {{
      autoScroll = false;
      syncButtonLabels();
    }}
  }});
  window.addEventListener("langchange", () => {{ syncButtonLabels(); render(); }});
  filter.addEventListener("input", () => render());
  document.getElementById("log-copy").addEventListener("click", async () => {{
    try {{
      const text = visibleText();
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {{
        await navigator.clipboard.writeText(text);
      }} else {{
        const textarea = document.createElement("textarea");
        textarea.value = text;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        const copied = document.execCommand("copy");
        textarea.remove();
        if (!copied) throw new Error(t("settings.copy_unsupported"));
      }}
      render(t("settings.log_copied"));
    }} catch (error) {{
      render(t("settings.copy_fail", {{ detail: String(error) }}));
    }}
  }});
  document.getElementById("log-download").addEventListener("click", () => {{
    const url = URL.createObjectURL(new Blob([visibleText() + "\\n"], {{ type:"text/plain;charset=utf-8" }}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "retroarch-ai-translate.log";
    link.click();
    URL.revokeObjectURL(url);
  }});
  document.getElementById("backup-restore").addEventListener("click", async () => {{
    const input = document.getElementById("backup-file");
    const statusEl = document.getElementById("backup-status");
    const file = input.files && input.files[0];
    if (!file) {{
      statusEl.style.color = "#f44336";
      statusEl.textContent = t("settings.backup_select");
      return;
    }}
    if (file.size > 256 * 1024) {{
      statusEl.style.color = "#f44336";
      statusEl.textContent = t("errors.backup_too_large", {{ max: "256KB" }});
      return;
    }}
    if (!window.confirm(t("settings.restore_confirm"))) return;
    statusEl.style.color = "";
    statusEl.textContent = t("settings.restoring");
    try {{
      const response = await fetch("/settings/restore", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: await file.text(),
      }});
      const data = await response.json();
      if (data.success) {{
        statusEl.style.color = "#4caf50";
        statusEl.textContent = t("settings.restore_ok");
        setTimeout(() => location.reload(), 1000);
      }} else {{
        statusEl.style.color = "#f44336";
        statusEl.textContent = "❌ " + (tErr(data) || t("settings.restore_failed"));
      }}
    }} catch (error) {{
      statusEl.style.color = "#f44336";
      statusEl.textContent = t("settings.restore_fail_net", {{ detail: String(error) }});
    }}
  }});
  document.addEventListener("visibilitychange", () => {{ if (!document.hidden) loadLogs(false); }});
  loadLogs(true);
  setInterval(() => loadLogs(false), 2000);
}})();
</script>
</body>
</html>"""


def _files_ui() -> str:
    # Raw string: JS regex backslashes are passed through verbatim. The
    # shared i18n snippet is injected via a placeholder (it is built by a
    # normal function and contains JSON, not raw-string-safe content).
    return r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Game Configs — RetroArch AI Translate</title>
<!--I18N_SNIPPET-->
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, sans-serif; max-width: 960px; margin: 1.5em auto; padding: 0 1em; }
  h1 { font-size: 1.3em; }
  h2 { margin: 1.4em 0 0.5em; font-size: 1.1em; }
  button { padding:0.45em 0.7em; border:0; border-radius:6px; cursor:pointer; font-size:0.92em; }
  .muted { color:#888; font-size:0.85em; }
  table { width:100%; border-collapse:collapse; font-size:0.92em; margin-top:0.5em; }
  th, td { text-align:left; padding:0.45em 0.5em; border-bottom:1px solid #5553; }
  th { font-weight:600; color:#888; }
  td.size { white-space:nowrap; color:#888; font-variant-numeric:tabular-nums; }
  td.actions { text-align:right; white-space:nowrap; }
  td.actions button { margin-left:0.35em; }
  .btn-edit { background:#1565c0; color:#fff; }
  a.btn-dl { background:#555; color:#fff; text-decoration:none; display:inline-block;
    padding:0.45em 0.7em; border-radius:6px; font-size:0.92em; margin-left:0.35em; }
  .btn-del { background:#c62828; color:#fff; }
  .toolbar { display:flex; flex-wrap:wrap; gap:0.5em; align-items:center; margin:0.8em 0; }
  .toolbar input[type=text] { flex:1 1 220px; min-width:0; padding:0.5em; font-size:0.95em; }
  .toolbar input[type=file] { flex:1 1 220px; min-width:0; font-size:0.9em; }
  #editor { margin-top:1em; border:1px solid #5555; border-radius:8px; padding:0.9em; }
  #editor-name { font-weight:600; }
  .editor-shell { position:relative; margin-top:0.6em; }
  .editor-shell pre, .editor-shell textarea {
    margin:0; box-sizing:border-box; width:100%; min-height:46vh;
    font:13px/1.55 ui-monospace, SFMono-Regular, Consolas, monospace;
    padding:0.6em; white-space:pre-wrap; word-break:break-word; tab-size:2;
    border-radius:6px;
  }
  .editor-shell pre {
    position:absolute; inset:0; overflow:hidden; pointer-events:none;
    border:1px solid transparent; z-index:0;
  }
  .editor-shell textarea {
    position:relative; z-index:1; color:transparent; background:transparent;
    caret-color:var(--y-key); border:1px solid #5555; resize:vertical;
  }
  .editor-shell textarea::selection { background:#1565c033; }
  :root {
    --y-key:#1565c0; --y-string:#2e7d32; --y-number:#b26a00; --y-bool:#6a1b9a;
    --y-comment:#8a8a8a; --y-doc:#c62828; --y-punct:#8a8a8a; --y-anchor:#00838f;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --y-key:#82b1ff; --y-string:#b9f6ca; --y-number:#ffd54f; --y-bool:#ea80fc;
      --y-comment:#7d7d7d; --y-doc:#ef9a9a; --y-punct:#888; --y-anchor:#80deea;
    }
  }
  .y-key { color:var(--y-key); }
  .y-string { color:var(--y-string); }
  .y-number { color:var(--y-number); }
  .y-bool { color:var(--y-bool); }
  .y-comment { color:var(--y-comment); font-style:italic; }
  .y-doc { color:var(--y-doc); font-weight:600; }
  .y-punct { color:var(--y-punct); }
  .y-anchor { color:var(--y-anchor); }
  .editor-actions { display:flex; gap:0.5em; flex-wrap:wrap; margin-top:0.6em; }
  .btn-save { background:#2e7d32; color:#fff; }
  #status { min-height:1.3em; font-size:0.9em; }
  .ok { color:#4caf50; } .err { color:#f44336; }
  .tag { font-size:0.75em; padding:0.1em 0.45em; border-radius:10px; background:#1565c033;
    color:#1565c0; margin-left:0.4em; }
  a { color:#888; }
</style>
</head>
<body>
<h1 data-i18n="files.title">🗂️ Game config files</h1>
<p class="muted">
  <span data-i18n="files.intro_a"></span><code id="root-path">…</code><span data-i18n="files.intro_b"></span><b data-i18n="files.intro_effect"></b><span data-i18n="files.intro_c"></span><code>.</code><code>_</code><code>-</code><span data-i18n="files.intro_d"></span> <code>.yaml/.yml</code><span data-i18n="files.intro_e"></span>
</p>
<div id="status"></div>

<h2 data-i18n="files.main_title">Main config</h2>
<table><thead><tr><th data-i18n="files.col_file">File</th><th data-i18n="files.col_size">Size</th><th data-i18n="files.col_mtime">Modified</th><th></th></tr></thead>
<tbody id="main-row"><tr><td colspan="4" class="muted" data-i18n="files.loading">Loading…</td></tr></tbody></table>

<h2 data-i18n="files.user_title">User config files</h2>
<table><thead><tr><th data-i18n="files.col_file">File</th><th data-i18n="files.col_size">Size</th><th data-i18n="files.col_mtime">Modified</th><th></th></tr></thead>
<tbody id="file-rows"><tr><td colspan="4" class="muted" data-i18n="files.loading">Loading…</td></tr></tbody></table>

<div class="toolbar">
  <input id="new-name" type="text" data-i18n-ph="files.new_ph">
  <button class="btn-edit" id="btn-new" type="button" data-i18n="files.create">＋ New</button>
</div>
<div class="toolbar">
  <input id="upload-file" type="file" accept=".yaml,.yml,application/yaml,text/yaml">
  <button class="btn-save" id="btn-upload" type="button" data-i18n="files.upload">⬆️ Upload</button>
</div>

<div id="editor" hidden>
  <div><span id="editor-name"></span><span id="editor-tag" class="tag" hidden data-i18n="files.main_tag">Main</span></div>
  <div class="editor-shell">
    <pre id="hl" aria-hidden="true"></pre>
    <textarea id="editor-content" spellcheck="false" wrap="soft"
      autocapitalize="off" autocomplete="off" autocorrect="off"></textarea>
  </div>
  <div class="editor-actions">
    <button class="btn-save" id="btn-save" type="button" data-i18n="files.save">💾 Save</button>
    <button class="btn-del" id="btn-delete" type="button" hidden data-i18n="files.delete">🗑 Delete</button>
    <button id="btn-cancel" type="button" data-i18n="files.cancel">Cancel</button>
  </div>
</div>

<p style="text-align:center;margin-top:1.5em">
  <a href="/settings" data-i18n="files.back_settings">← Back to settings</a> · <a href="/" data-i18n="common.back_home">← Back home</a>
  &nbsp;·&nbsp; <span data-lang-slot></span>
</p>
<script>
(() => {
  const $ = id => document.getElementById(id);
  const statusEl = $("status");
  let editing = null;  // {name, main}
  let lastList = null;  // cached for langchange re-render

  function status(msg, ok = true) {
    statusEl.textContent = msg;
    statusEl.className = ok ? "ok" : "err";
  }
  function fmtSize(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(2) + " MB";
  }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, c =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // <yaml-highlighter>
  // Minimal single-line YAML tokenizer rendered on a <pre> overlay under
  // the transparent textarea (no external dependencies, works offline).
  function hlScalar(token) {
    if (token === "-") return `<span class="y-punct">${esc(token)}</span>`;
    if (/^(true|false|yes|no|on|off|null|~)$/i.test(token))
      return `<span class="y-bool">${esc(token)}</span>`;
    if (/^[-+]?(\.inf|\.nan|\d[\d_]*(\.[\d_]*)?([eE][-+]?\d+)?)$/.test(token))
      return `<span class="y-number">${esc(token)}</span>`;
    if (/^[|>][+-]?$/.test(token))
      return `<span class="y-punct">${esc(token)}</span>`;
    return esc(token);
  }

  function hlValue(v) {
    let out = "", i = 0;
    const span = (cls, t) => out += `<span class="${cls}">${esc(t)}</span>`;
    while (i < v.length) {
      const c = v[i];
      if (c === "#" && (i === 0 || /\s/.test(v[i - 1]))) {
        span("y-comment", v.slice(i));
        return out;
      }
      if (/\s/.test(c)) { out += esc(c); i++; continue; }
      if (c === '"' || c === "'") {
        let j = i + 1;
        if (c === '"') {
          while (j < v.length) {
            if (v[j] === "\\") { j += 2; continue; }
            if (v[j] === '"') { j++; break; }
            j++;
          }
        } else {
          j = v.indexOf("'", i + 1);
          j = j === -1 ? v.length : j + 1;
        }
        span("y-string", v.slice(i, j));
        i = j;
        continue;
      }
      if ("[]{},".includes(c)) { span("y-punct", c); i++; continue; }
      if (c === "&" || c === "*") {
        let j = i + 1;
        while (j < v.length && /[^\s,#\[\]{}]/.test(v[j])) j++;
        span("y-anchor", v.slice(i, j));
        i = j;
        continue;
      }
      let j = i;
      while (j < v.length && !/\s/.test(v[j]) && v[j] !== "#" && !"[]{},".includes(v[j])) j++;
      out += hlScalar(v.slice(i, j));
      i = j;
    }
    return out;
  }

  function hlLine(raw) {
    const indent = /^ */.exec(raw)[0];
    let out = esc(indent);
    let rest = raw.slice(indent.length);
    if (rest.startsWith("#"))
      return out + `<span class="y-comment">${esc(rest)}</span>`;
    const doc = /^(---|\.\.\.)\s*$/.exec(rest);
    if (doc) return out + `<span class="y-doc">${esc(doc[1])}</span>`;
    if (rest === "-") return out + `<span class="y-punct">-</span>`;
    if (rest.startsWith("- ")) {
      out += `<span class="y-punct">-</span> `;
      rest = rest.slice(2);
    }
    // Find the mapping colon at this level, honoring quoted keys.
    let colon = -1, inS = false, inD = false;
    for (let j = 0; j < rest.length; j++) {
      const ch = rest[j];
      if (ch === '"' && !inS) inD = !inD;
      else if (ch === "'" && !inD) inS = !inS;
      else if (ch === ":" && !inS && !inD &&
               (j + 1 === rest.length || /\s/.test(rest[j + 1]))) {
        colon = j;
        break;
      }
    }
    if (colon === -1) return out + hlValue(rest);
    const keyRaw = rest.slice(0, colon);
    const keyTrim = keyRaw.trimEnd();
    const keyCls = /^(".*"|'.*')$/.test(keyTrim) ? "y-string" : "y-key";
    out += `<span class="${keyCls}">${esc(keyTrim)}</span>`;
    out += esc(keyRaw.slice(keyTrim.length));
    out += `<span class="y-punct">:</span>`;
    out += hlValue(rest.slice(colon + 1));
    return out;
  }

  function renderHighlight() {
    const ta = $("editor-content");
    const hl = $("hl");
    const text = ta.value.endsWith("\n") ? ta.value : ta.value + "\n";
    hl.innerHTML = text.split("\n").map(hlLine).join("\n");
    hl.scrollTop = ta.scrollTop;
    hl.scrollLeft = ta.scrollLeft;
  }
  // </yaml-highlighter>

  async function api(path, options) {
    const resp = await fetch(path, Object.assign({ cache: "no-store" }, options));
    return resp.json();
  }

  function rowHtml(rec) {
    const dl = rec.main
      ? `/files/download?main=1`
      : `/files/download?name=${encodeURIComponent(rec.name)}`;
    return `<tr>
      <td>${esc(rec.name)}${rec.main ? `<span class="tag">${esc(t("files.main_tag"))}</span>` : ""}</td>
      <td class="size">${fmtSize(rec.size)}</td>
      <td class="size">${esc(rec.mtime)}</td>
      <td class="actions">
        <button class="btn-edit" data-action="edit" data-name="${esc(rec.name)}" ${rec.main ? 'data-main="1"' : ""}>${esc(t("files.edit"))}</button>
        <a class="btn-dl" href="${dl}" download>${esc(t("files.download"))}</a>
        ${rec.deletable ? `<button class="btn-del" data-action="delete" data-name="${esc(rec.name)}">${esc(t("files.delete_btn"))}</button>` : ""}
      </td></tr>`;
  }

  function renderList(data) {
    lastList = data;
    $("root-path").textContent = data.root;
    $("main-row").innerHTML = data.main ? rowHtml(data.main)
      : `<tr><td colspan="4" class="muted">${esc(t("files.main_missing"))}</td></tr>`;
    $("file-rows").innerHTML = data.files.length
      ? data.files.map(rowHtml).join("")
      : `<tr><td colspan="4" class="muted">${esc(t("files.no_user"))}</td></tr>`;
  }

  async function refresh() {
    try {
      const data = await api("/files/list");
      if (data.error) { status(tErr(data), false); return; }
      renderList(data);
    } catch (e) { status(t("files.list_fail", { detail: String(e) }), false); }
  }

  async function openEditor(name, main) {
    try {
      const qs = main ? "?main=1" : `?name=${encodeURIComponent(name)}`;
      const data = await api("/files/get" + qs);
      if (data.error) { status(tErr(data), false); return; }
      editing = { name: data.name, main: !!main };
      $("editor-name").textContent = data.name;
      $("editor-tag").hidden = !main;
      $("btn-delete").hidden = main;
      $("editor-content").value = data.content;
      renderHighlight();
      $("editor").hidden = false;
      $("editor").scrollIntoView({ behavior: "smooth" });
    } catch (e) { status(t("files.read_fail", { detail: String(e) }), false); }
  }

  function closeEditor() {
    editing = null;
    $("editor").hidden = true;
    $("editor-content").value = "";
    $("hl").innerHTML = "";
  }

  async function saveEditor() {
    if (!editing) return;
    const content = $("editor-content").value;
    if (new Blob([content]).size > 1024 * 1024) { status(t("errors.file_too_large", { max: "1MB" }), false); return; }
    const payload = { content, main: editing.main };
    if (!editing.main) payload.name = editing.name;
    $("btn-save").disabled = true;
    try {
      const data = await api("/files/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (data.success) { status(t("files.saved")); closeEditor(); refresh(); }
      else status(tErr(data) || t("files.save_failed"), false);
    } catch (e) { status(t("files.save_fail_net", { detail: String(e) }), false); }
    finally { $("btn-save").disabled = false; }
  }

  async function deleteFile(name) {
    if (!window.confirm(t("files.confirm_delete", { name }))) return;
    const data = await api("/files/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (data.success) {
      status(t("files.deleted", { name }));
      if (editing && editing.name === name) closeEditor();
      refresh();
    }
    else status(tErr(data) || t("files.delete_failed"), false);
  }

  async function upload() {
    const input = $("upload-file");
    const file = input.files && input.files[0];
    if (!file) { status(t("files.select_yaml"), false); return; }
    if (file.size > 1024 * 1024) { status(t("errors.file_too_large", { max: "1MB" }), false); return; }
    const name = file.name.split(/[\\/]/).pop();
    let exists = false;
    try {
      const list = await api("/files/list");
      exists = (list.files || []).some(rec => rec.name === name);
    } catch (e) { /* proceed without overwrite check */ }
    if (exists && !window.confirm(t("files.confirm_overwrite", { name }))) return;
    try {
      const resp = await fetch(
        `/files/upload?name=${encodeURIComponent(name)}&overwrite=${exists ? 1 : 0}`,
        { method: "POST", headers: { "Content-Type": "text/plain;charset=utf-8" }, body: await file.text() }
      );
      const data = await resp.json();
      if (data.success) { status(t("files.uploaded", { name })); input.value = ""; refresh(); }
      else status(tErr(data) || t("files.upload_failed"), false);
    } catch (e) { status(t("files.upload_fail_net", { detail: String(e) }), false); }
  }

  document.addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-action]");
    if (!btn) return;
    const name = btn.dataset.name || "";
    if (btn.dataset.action === "edit") openEditor(name, btn.dataset.main === "1");
    if (btn.dataset.action === "delete") deleteFile(name);
  });
  $("btn-new").addEventListener("click", () => {
    const name = $("new-name").value.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,126}\.ya?ml$/.test(name)) {
      status(t("errors.bad_name"), false); return;
    }
    editing = { name, main: false };
    $("editor-name").textContent = name;
    $("editor-tag").hidden = true;
    $("btn-delete").hidden = true;
    $("editor-content").value = "";
    renderHighlight();
    $("editor").hidden = false;
    $("editor").scrollIntoView({ behavior: "smooth" });
    $("editor-content").focus();
  });
  $("btn-upload").addEventListener("click", upload);
  $("btn-save").addEventListener("click", saveEditor);
  $("btn-cancel").addEventListener("click", closeEditor);
  $("btn-delete").addEventListener("click", () => { if (editing) deleteFile(editing.name); });

  const editorTA = $("editor-content");
  editorTA.addEventListener("input", renderHighlight);
  editorTA.addEventListener("scroll", () => {
    $("hl").scrollTop = editorTA.scrollTop;
    $("hl").scrollLeft = editorTA.scrollLeft;
  });
  editorTA.addEventListener("keydown", (ev) => {
    if (ev.key === "Tab") {
      ev.preventDefault();
      const start = editorTA.selectionStart, end = editorTA.selectionEnd;
      editorTA.value = editorTA.value.slice(0, start) + "  " + editorTA.value.slice(end);
      editorTA.selectionStart = editorTA.selectionEnd = start + 2;
      renderHighlight();
    }
  });
  window.addEventListener("langchange", () => { if (lastList) renderList(lastList); });
  refresh();
})();
</script>
</body>
</html>""".replace("<!--I18N_SNIPPET-->", _i18n_snippet())


def _web_ui(current_id: str, client_ip: str = "") -> str:
    configs = game_config.load_all()
    options = []
    for gc in configs:
        gid = str(gc.get("game_id", ""))
        name = str(gc.get("display_name", gid))
        sel = " selected" if gid == current_id else ""
        escaped_gid = html.escape(gid, quote=True)
        escaped_name = html.escape(name, quote=True)
        options.append(
            f'<option value="{escaped_gid}"{sel}>{escaped_name} ({escaped_gid})</option>'
        )

    if client_ip:
        ip_info = (
            '<span data-i18n="home.device_ip"'
            f' data-i18n-arg-ip="{html.escape(client_ip, quote=True)}"></span>'
        )
    else:
        ip_info = ""
    if current_id:
        current_html = f"<strong>{html.escape(current_id, quote=True)}</strong>"
    else:
        current_html = '<strong data-i18n="home.current_none"></strong>'
    count_arg = html.escape(str(len(configs)), quote=True)

    return f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RetroArch AI Translate</title>
{_i18n_snippet()}
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 480px; margin: 2em auto; padding: 0 1em; }}
  select, button {{ font-size: 1.1em; padding: 0.5em; width: 100%; margin: 0.5em 0; }}
  .status {{ padding: 1em; border-radius: 8px; margin: 1em 0; }}
  .active {{ background: #d4edda; }}
  .none {{ background: #fff3cd; }}
  .ip-info {{ color: #888; font-size: 0.85em; margin-bottom: 0.5em; }}
</style>
</head>
<body>
<h1>RetroArch AI Translate</h1>
<p class="ip-info">{ip_info}</p>
<div class="status {'active' if current_id else 'none'}">
  <span data-i18n="home.current_label">Current game: </span>{current_html}
</div>
<form method="post" action="/set-game">
  <select name="game_id">
    <option value="" data-i18n="home.autodetect">-- Auto-detect --</option>
    {''.join(options)}
  </select>
  <button type="submit" data-i18n="home.switch">Switch game</button>
</form>
<p style="color:#888;font-size:0.9em;">
  <span data-i18n="home.loaded_count" data-i18n-arg-count="{count_arg}"></span>
</p>
	<p style="text-align:center;margin-top:1em">
	  <a href="/settings" style="color:#888" data-i18n="home.settings_link">⚙️ API settings</a>
	  &nbsp;·&nbsp;
	  <a href="/files" style="color:#888" data-i18n="home.files_link">🗂️ Config files</a>
	  &nbsp;·&nbsp; <span data-lang-slot></span>
	</p>
</body>
</html>"""


def _pipeline_cache_context(game_cfg: dict[str, Any] | None) -> str:
    """Fingerprint game config and effective output-affecting AI settings."""
    translate_key = os.environ.get("TRANSLATE_API_KEY", config.TRANSLATE_API_KEY)
    if translate_key:
        translate_model = os.environ.get("TRANSLATE_MODEL", config.TRANSLATE_MODEL)
        translate_base_url = os.environ.get(
            "TRANSLATE_BASE_URL", config.TRANSLATE_BASE_URL
        )
        translate_mode = "configured"
    else:
        translate_model = os.environ.get(
            "TRANSLATE_MT_FREE_MODEL", config.TRANSLATE_MT_FREE_MODEL
        )
        translate_base_url = os.environ.get("VISION_BASE_URL", config.VISION_BASE_URL)
        translate_mode = "free"

    return game_config.config_fingerprint({
        "game": game_cfg,
        "vision": {
            "model": os.environ.get("VISION_OCR_MODEL", config.VISION_OCR_MODEL),
            "base_url": os.environ.get("VISION_BASE_URL", config.VISION_BASE_URL),
        },
        "translation": {
            "prompt_version": translate.TRANSLATION_PROMPT_VERSION,
            "mode": translate_mode,
            "model": translate_model,
            "base_url": translate_base_url,
        },
    })


class TranslationHandler(BaseHTTPRequestHandler):
    server_version = "RetroArchAI/3.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        client_ip = self.client_address[0]
        if parsed.path == "/" or parsed.path == "/index.html":
            current_id = game_config.get_game_for_ip(client_ip)
            if not current_id:
                current_id = game_config.get_game_for_ip("_default")
            html_response(self, _web_ui(current_id, client_ip))
        elif parsed.path == "/settings":
            html_response(self, _settings_ui())
        elif parsed.path == "/settings/backup":
            from datetime import datetime

            backup = _build_settings_backup()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            body = json.dumps(backup, ensure_ascii=False, indent=2).encode("utf-8")
            attachment_response(
                self,
                f"retroarch-ai-settings-{stamp}.json",
                body,
                "application/json; charset=utf-8",
            )
        elif parsed.path == "/files":
            html_response(self, _files_ui())
        elif parsed.path == "/files/list":
            try:
                json_response(self, _list_config_files(), log_payload=False)
            except Exception as exc:
                err = UiError("list_failed", detail=str(exc))
                json_response(
                    self, _error_payload(err), log_payload=False
                )
        elif parsed.path == "/files/get":
            params = parse_qs(parsed.query)
            main = params.get("main", [""])[0] in ("1", "true", "yes")
            name = params.get("name", [""])[0]
            try:
                content = _read_config_file(name, main)
                json_response(
                    self,
                    {"name": config.GAME_CONFIG_PATH.name if main else name,
                     "content": content},
                    log_payload=False,
                )
            except UiError as exc:
                json_response(self, _error_payload(exc), log_payload=False)
            except (OSError, ValueError) as exc:
                json_response(self, {"error": str(exc)}, log_payload=False)
        elif parsed.path == "/files/download":
            params = parse_qs(parsed.query)
            main = params.get("main", [""])[0] in ("1", "true", "yes")
            name = params.get("name", [""])[0]
            try:
                content = _read_config_file(name, main).encode("utf-8")
                filename = config.GAME_CONFIG_PATH.name if main else name
                attachment_response(
                    self, filename, content, "application/yaml; charset=utf-8"
                )
            except UiError as exc:
                json_response(self, _error_payload(exc), log_payload=False)
            except (OSError, ValueError) as exc:
                json_response(self, {"error": str(exc)}, log_payload=False)
        elif parsed.path == "/logs":
            try:
                from .log_buffer import LOG_CAPACITY, snapshot_logs

                params = parse_qs(parsed.query)
                try:
                    lines = int(params.get("lines", ["500"])[0])
                except (TypeError, ValueError):
                    lines = 500
                lines = max(1, min(lines, LOG_CAPACITY))
                after_raw = params.get("after", [None])[0]
                try:
                    after = int(after_raw) if after_raw is not None else None
                except (TypeError, ValueError):
                    after = None
                json_response(
                    self,
                    snapshot_logs(lines=lines, after=after),
                    log_payload=False,
                )
            except Exception:
                json_response(
                    self,
                    _error_payload(UiError("logs_unavailable"), success=False)
                    | {"logs": [], "cursor": 0, "truncated": False, "capacity": 1000},
                    log_payload=False,
                )
        else:
            mt_model = config.TRANSLATE_MODEL if config.TRANSLATE_API_KEY else config.TRANSLATE_MT_FREE_MODEL
            json_response(self, {
                "status": "ok",
                "service": "retroarch-ai-translate",
                "current_game": game_config.current_game_id or None,
                "pipeline": f"{config.VISION_OCR_MODEL} → {mt_model}",
                "config_path": str(config.GAME_CONFIG_PATH),
                "config_dir": str(config.CONFIG_DIR),
            })

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        # ── Game config file manager ──
        if parsed.path in ("/files/save", "/files/delete"):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                length = 0
            if length <= 0 or length > MAX_CONFIG_BYTES + 64 * 1024:
                json_response(
                    self, _error_payload(UiError("body_missing"), success=True),
                    log_payload=False,
                )
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                json_response(
                    self,
                    _error_payload(
                        UiError("invalid_request", detail=str(exc)), success=True
                    ),
                    log_payload=False,
                )
                return
            if not isinstance(payload, dict):
                json_response(
                    self,
                    _error_payload(UiError("body_not_object"), success=True),
                    log_payload=False,
                )
                return

            try:
                if parsed.path == "/files/save":
                    main = bool(payload.get("main"))
                    _write_config_file(
                        payload.get("name"), str(payload.get("content", "")), main
                    )
                else:
                    name = payload.get("name")
                    if not isinstance(name, str):
                        raise UiError("missing_name")
                    _delete_config_file(name)
                json_response(self, {"success": True}, log_payload=False)
            except UiError as exc:
                json_response(
                    self, _error_payload(exc, success=True), log_payload=False
                )
            except (OSError, ValueError) as exc:
                json_response(
                    self, {"success": False, "error": str(exc)}, log_payload=False
                )
            return

        if parsed.path == "/files/upload":
            params = parse_qs(parsed.query)
            name = params.get("name", [""])[0]
            overwrite = params.get("overwrite", [""])[0] in ("1", "true", "yes")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                length = 0
            if length <= 0:
                json_response(
                    self, _error_payload(UiError("missing_content"), success=True),
                    log_payload=False,
                )
                return
            if length > MAX_CONFIG_BYTES:
                json_response(
                    self,
                    _error_payload(
                        UiError("file_too_large", max="1MB"), success=True
                    ),
                    log_payload=False,
                )
                return
            try:
                target = _safe_config_path(name)
                if target.exists() and not overwrite:
                    raise UiError("file_exists_confirm")
                content = self.rfile.read(length).decode("utf-8")
                _write_config_file(name, content, False)
                json_response(self, {"success": True}, log_payload=False)
            except UiError as exc:
                json_response(
                    self, _error_payload(exc, success=True), log_payload=False
                )
            except (OSError, ValueError) as exc:
                json_response(
                    self, {"success": False, "error": str(exc)}, log_payload=False
                )
            return

        # ── /settings — save API settings ──
        if parsed.path == "/settings":
            length = int(self.headers.get("Content-Length", "0"))
            body = parse_qs(self.rfile.read(length).decode("utf-8"))
            data = _load_service_settings()
            for key in SETTINGS_DEFAULTS:
                val = body.get(key, [""])[0].strip()
                if val:
                    data[key] = val
            _save_service_settings(data)
            # Apply to both os.environ and config globals so the running
            # service picks up changes immediately (config vars are read
            # once at import time, not re-read from os.environ per request).
            _apply_service_settings(data)
            html_response(self, _settings_ui(saved=True))
            return

        # ── /settings/restore — upload a backup JSON file ──
        if parsed.path == "/settings/restore":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                length = 0
            if length <= 0:
                json_response(
                    self,
                    _error_payload(UiError("missing_backup"), success=True),
                    log_payload=False,
                )
                return
            if length > MAX_RESTORE_BYTES:
                json_response(
                    self,
                    _error_payload(
                        UiError("backup_too_large", max="256KB"), success=True
                    ),
                    log_payload=False,
                )
                return
            try:
                updates = _parse_restore_payload(self.rfile.read(length))
            except UiError as exc:
                json_response(
                    self, _error_payload(exc, success=True), log_payload=False
                )
                return
            data = _load_service_settings()
            data.update(updates)
            _save_service_settings(data)
            _apply_service_settings(data)
            print(
                "[Settings] Restored settings from backup: "
                + ", ".join(sorted(updates)),
                flush=True,
            )
            json_response(self, {"success": True}, log_payload=False)
            return

        # ── /set-game — switch current game for this device ──
        if parsed.path == "/set-game":
            client_ip = self.client_address[0]
            length = int(self.headers.get("Content-Length", "0"))
            body = parse_qs(self.rfile.read(length).decode("utf-8"))
            game_id = body.get("game_id", [""])[0].strip()
            game_config.set_game_for_ip(client_ip, game_id)
            if not game_id:
                game_id = game_config.get_game_for_ip("_default")
            print(f"[Game] IP {client_ip} set to '{game_id or 'auto-detect'}'", flush=True)
            html_response(self, _web_ui(game_id or "", client_ip) + "<script>location.href='/'</script>")
            return

        # ── AI Service endpoint ──
        png_bytes = None
        try:
            params = parse_qs(parsed.query)
            all_output_vals = params.get("output", [])
            combined_raw = ",".join(v for v in all_output_vals if v)
            output_modes = parse_output_modes(combined_raw if combined_raw else None)

            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                json_response(self, {"error": "Missing JSON request body"})
                return

            request_body = self.rfile.read(length)
            body = json.loads(request_body)
            if not isinstance(body, dict):
                json_response(self, {"error": "JSON request body must be an object"})
                return

            png_b64 = body.get("image")
            if not isinstance(png_b64, str) or not png_b64.strip():
                json_response(self, {"error": "Missing required image field"})
                return

            try:
                png_bytes = base64.b64decode(png_b64, validate=True)
            except Exception:
                json_response(self, {"error": "image must be base64-encoded PNG bytes"})
                return

            # Resolve game: IP override > label auto-detect > default
            client_ip = self.client_address[0]
            label = body.get("label")
            game_id = (
                game_config.get_game_for_ip(client_ip)
                or game_config.resolve(None, label)
                or game_config.get_game_for_ip("_default")
            )
            if game_id:
                print(f"[Game] resolved '{game_id}' (IP={client_ip}, label={label!r})", flush=True)
            gc = game_config.load(game_id)
            cache_context = _pipeline_cache_context(gc)

            cached = cache.get(png_bytes, cache_context)
            if cached is not None:
                translated = cached
                print("[Cache] hit", flush=True)
            else:
                ocr_text = ocr.extract_text(png_b64, gc)
                if not ocr_text.strip():
                    translated = "[未检测到文字]"
                else:
                    translated = translate.translate(ocr_text, gc)
                    if not translated.strip():
                        translated = "[翻译失败]"
                    else:
                        cache.put(png_bytes, translated, cache_context)

            response: dict[str, Any] = {
                "text": translated,
                "text_position": config.TEXT_POSITION_BOTTOM,
            }

            if "image" in output_modes:
                vp = body.get("viewport")
                viewport = (int(vp[0]), int(vp[1])) if vp and len(vp) >= 2 else None
                try:
                    overlay_bytes = overlay.render(
                        text=translated,
                        source_png_bytes=png_bytes,
                        viewport=viewport,
                        text_position=config.TEXT_POSITION_BOTTOM,
                        game_cfg=gc,
                    )
                    response["image"] = base64.b64encode(overlay_bytes).decode("ascii")
                except Exception as exc:
                    print(f"[Image render failed] {exc}", flush=True)

            if "text" not in output_modes and "image" not in output_modes:
                actual_modes = ", ".join(sorted(output_modes)) if output_modes else "default"
                print(
                    f"[MODE WARNING] RetroArch output mode is '{actual_modes}', "
                    f"but this service returns text + image only. "
                    f"Fix: Settings → AI Service → AI Service Mode → Image (mode 0).",
                    flush=True,
                )

            json_response(self, response)

        except json.JSONDecodeError:
            json_response(self, {"error": "Invalid JSON request body"})
        except Exception as exc:
            err_text = f"[服务错误] {exc!s}"[:500]
            print(f"[ERROR] {exc}", flush=True)
            resp: dict[str, Any] = {"error": err_text}
            try:
                if png_bytes:
                    ov = overlay.render(err_text, png_bytes)
                    resp["image"] = base64.b64encode(ov).decode("ascii")
            except Exception:
                pass
            json_response(self, resp)

    def log_message(self, fmt: str, *args: Any) -> None:
        if urlparse(self.path).path == "/logs":
            return
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.client_address[0], self.log_date_time_string(), fmt % args)
        )
