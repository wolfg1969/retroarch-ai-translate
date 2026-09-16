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


def _parse_restore_payload(raw: bytes) -> tuple[dict[str, str] | None, str | None]:
    """Validate an uploaded backup; returns (updates, error_message)."""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "文件不是有效的 JSON"
    if not isinstance(obj, dict):
        return None, "备份内容必须是 JSON 对象"
    # Accept both the wrapped backup format and a flat settings object.
    candidate = obj.get("settings") if isinstance(obj.get("settings"), dict) else obj
    updates: dict[str, str] = {}
    for key in SETTINGS_DEFAULTS:
        if key not in candidate:
            continue
        value = candidate[key]
        if not isinstance(value, str):
            return None, f"设置项 {key} 必须是字符串"
        updates[key] = value.strip()
    if not updates:
        return None, "备份中没有可恢复的设置项"
    return updates, None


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
        raise ValueError("文件名不合法（仅允许字母数字、.、_、-，以 .yaml/.yml 结尾）")
    root = _config_root()
    target = (root / name).resolve()
    # Defence in depth against traversal/symlink escapes.
    if target == root or root not in target.parents:
        raise ValueError("非法的文件路径")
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
        raise FileNotFoundError("文件不存在")
    data = path.read_bytes()
    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError("文件过大（上限 1MB）")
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
        raise ValueError(
            "YAML 语法错误：" + (detail[0] if detail else "无法解析")
        ) from exc


def _write_config_file(name: str | None, content: str, main: bool) -> None:
    if not isinstance(content, str):
        raise ValueError("内容必须是文本")
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_CONFIG_BYTES:
        raise ValueError("文件过大（上限 1MB）")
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
        raise FileNotFoundError("文件不存在")
    path.unlink()
    print(f"[Config] {name} deleted", flush=True)


def _settings_ui(saved: bool = False) -> str:
    settings = _load_service_settings()
    msg = (
        '<p class="saved">✅ 设置已保存，服务已自动应用</p>'
        if saved else ""
    )

    def row(label: str, key: str, pw: bool = False) -> str:
        configured = bool(settings.get(key))
        input_type = "password" if pw else "text"
        value = "" if pw else html.escape(str(settings.get(key, "")), quote=True)
        placeholder = "已配置，留空保持不变" if pw and configured else ""
        return f"""<label>{html.escape(label, quote=True)}</label>
        <input type="{input_type}" name="{html.escape(key, quote=True)}"
          value="{value}" placeholder="{html.escape(placeholder, quote=True)}">"""

    return f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Settings — RetroArch AI Translate</title>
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
<h1>⚙️ API 设置</h1>
<p class="muted">密码字段留空会保留现有密钥。日志可能包含游戏文字与客户端 IP。</p>
{msg}
<form method="post" action="/settings">
  {row("Vision API Key", "vision_api_key", pw=True)}
  {row("Vision API URL", "vision_base_url")}
  {row("Vision OCR Model", "vision_ocr_model")}
  {row("Translate API Key（可选）", "translate_api_key", pw=True)}
  {row("Translate API URL", "translate_base_url")}
  {row("Translate Model", "translate_model")}
  <button class="primary" type="submit">💾 保存设置</button>
</form>

<h2>💾 备份与恢复</h2>
<p class="muted">
  备份只包含上述 6 项 API 设置（含密钥，为<b>明文 JSON</b>，请妥善保管），不包含游戏选择与自定义游戏配置。
  恢复会立即覆盖对应设置并生效（Decky 面板约 3 秒内同步）。
</p>
<div class="backup-bar">
  <a class="button" href="/settings/backup" download>⬇️ 下载当前设置备份</a>
  <input id="backup-file" type="file" accept="application/json,.json">
  <button id="backup-restore" type="button">⬆️ 恢复设置</button>
</div>
<div id="backup-status" class="muted"></div>

<h2>📋 服务日志</h2>
<p class="muted">最多保留最近 1000 行；页面默认实时增量刷新。</p>
<div class="log-toolbar">
  <button id="log-pause" type="button">暂停</button>
  <button id="log-refresh" type="button">立即刷新</button>
  <button id="log-scroll" type="button">自动滚动：开</button>
  <button id="log-copy" type="button">复制</button>
  <button id="log-download" type="button">下载</button>
  <input id="log-filter" class="log-filter" type="search" placeholder="筛选日志…">
</div>
<div id="log-status" class="muted">正在连接日志…</div>
<div id="log-view" role="log" aria-live="polite"></div>

<p class="footer"><a href="/files">🗂️ 游戏配置文件管理</a> &nbsp;·&nbsp; <a href="/">← 返回首页</a></p>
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
    status.textContent = message || `${{shown}} 行显示 / ${{records.length}} 行保留${{paused ? " · 已暂停" : ""}}`;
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
      render(data.error ? "日志读取失败：" + data.error : (data.truncated ? "较早日志已淘汰，已重新同步" : ""));
    }} catch (error) {{
      render("日志连接失败：" + String(error));
    }} finally {{
      loading = false;
    }}
  }}

  pauseButton.addEventListener("click", () => {{
    paused = !paused;
    pauseButton.textContent = paused ? "继续" : "暂停";
    render();
    if (!paused) loadLogs(false);
  }});
  document.getElementById("log-refresh").addEventListener("click", () => loadLogs(true));
  scrollButton.addEventListener("click", () => {{
    autoScroll = !autoScroll;
    scrollButton.textContent = "自动滚动：" + (autoScroll ? "开" : "关");
    render();
  }});
  view.addEventListener("scroll", () => {{
    const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 30;
    if (!atBottom && autoScroll) {{
      autoScroll = false;
      scrollButton.textContent = "自动滚动：关";
    }}
  }});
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
        if (!copied) throw new Error("浏览器不支持自动复制");
      }}
      render("日志已复制");
    }} catch (error) {{
      render("复制失败：" + String(error));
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
      statusEl.textContent = "请先选择备份文件（.json）";
      return;
    }}
    if (file.size > 256 * 1024) {{
      statusEl.style.color = "#f44336";
      statusEl.textContent = "备份文件过大（上限 256KB）";
      return;
    }}
    if (!window.confirm("恢复将立即覆盖当前 API 设置并生效，确定继续？")) return;
    statusEl.style.color = "";
    statusEl.textContent = "正在恢复…";
    try {{
      const response = await fetch("/settings/restore", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: await file.text(),
      }});
      const data = await response.json();
      if (data.success) {{
        statusEl.style.color = "#4caf50";
        statusEl.textContent = "✅ 恢复成功，设置已生效";
        setTimeout(() => location.reload(), 1000);
      }} else {{
        statusEl.style.color = "#f44336";
        statusEl.textContent = "❌ " + (data.error || "恢复失败");
      }}
    }} catch (error) {{
      statusEl.style.color = "#f44336";
      statusEl.textContent = "❌ 恢复失败：" + String(error);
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
    # Raw string: JS regex backslashes are passed through verbatim.
    return r"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Game Configs — RetroArch AI Translate</title>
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
<h1>🗂️ 游戏配置文件管理</h1>
<p class="muted">
  管理用户配置目录中的 YAML 游戏配置（<span id="root-path">…</span>）。
  保存后<b>立即生效</b>，无需重启服务。文件名仅允许字母数字、<code>.</code>、<code>_</code>、<code>-</code>，
  扩展名 <code>.yaml/.yml</code>，单个文件上限 1MB。
</p>
<div id="status"></div>

<h2>主配置</h2>
<table><thead><tr><th>文件</th><th>大小</th><th>修改时间</th><th></th></tr></thead>
<tbody id="main-row"><tr><td colspan="4" class="muted">加载中…</td></tr></tbody></table>

<h2>用户配置文件</h2>
<table><thead><tr><th>文件</th><th>大小</th><th>修改时间</th><th></th></tr></thead>
<tbody id="file-rows"><tr><td colspan="4" class="muted">加载中…</td></tr></tbody></table>

<div class="toolbar">
  <input id="new-name" type="text" placeholder="新文件名，例如 gba__mygame.yaml">
  <button class="btn-edit" id="btn-new" type="button">＋ 新建</button>
</div>
<div class="toolbar">
  <input id="upload-file" type="file" accept=".yaml,.yml,application/yaml,text/yaml">
  <button class="btn-save" id="btn-upload" type="button">⬆️ 上传</button>
</div>

<div id="editor" hidden>
  <div><span id="editor-name"></span><span id="editor-tag" class="tag" hidden>主配置</span></div>
  <div class="editor-shell">
    <pre id="hl" aria-hidden="true"></pre>
    <textarea id="editor-content" spellcheck="false" wrap="soft"
      autocapitalize="off" autocomplete="off" autocorrect="off"></textarea>
  </div>
  <div class="editor-actions">
    <button class="btn-save" id="btn-save" type="button">💾 保存</button>
    <button class="btn-del" id="btn-delete" type="button" hidden>🗑 删除</button>
    <button id="btn-cancel" type="button">取消</button>
  </div>
</div>

<p style="text-align:center;margin-top:1.5em">
  <a href="/settings">← 返回设置</a> · <a href="/">返回首页</a>
</p>
<script>
(() => {
  const $ = id => document.getElementById(id);
  const statusEl = $("status");
  let editing = null;  // {name, main}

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
      <td>${esc(rec.name)}${rec.main ? '<span class="tag">主配置</span>' : ""}</td>
      <td class="size">${fmtSize(rec.size)}</td>
      <td class="size">${esc(rec.mtime)}</td>
      <td class="actions">
        <button class="btn-edit" data-action="edit" data-name="${esc(rec.name)}" ${rec.main ? 'data-main="1"' : ""}>编辑</button>
        <a class="btn-dl" href="${dl}" download>下载</a>
        ${rec.deletable ? `<button class="btn-del" data-action="delete" data-name="${esc(rec.name)}">删除</button>` : ""}
      </td></tr>`;
  }

  async function refresh() {
    try {
      const data = await api("/files/list");
      if (data.error) { status(data.error, false); return; }
      $("root-path").textContent = data.root;
      $("main-row").innerHTML = data.main ? rowHtml(data.main)
        : '<tr><td colspan="4" class="muted">主配置文件不存在</td></tr>';
      $("file-rows").innerHTML = data.files.length
        ? data.files.map(rowHtml).join("")
        : '<tr><td colspan="4" class="muted">暂无用户配置文件</td></tr>';
    } catch (e) { status("列表加载失败：" + e, false); }
  }

  async function openEditor(name, main) {
    try {
      const qs = main ? "?main=1" : `?name=${encodeURIComponent(name)}`;
      const data = await api("/files/get" + qs);
      if (data.error) { status(data.error, false); return; }
      editing = { name: data.name, main: !!main };
      $("editor-name").textContent = data.name;
      $("editor-tag").hidden = !main;
      $("btn-delete").hidden = main;
      $("editor-content").value = data.content;
      renderHighlight();
      $("editor").hidden = false;
      $("editor").scrollIntoView({ behavior: "smooth" });
    } catch (e) { status("文件读取失败：" + e, false); }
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
    if (new Blob([content]).size > 1024 * 1024) { status("文件过大（上限 1MB）", false); return; }
    const payload = { content, main: editing.main };
    if (!editing.main) payload.name = editing.name;
    $("btn-save").disabled = true;
    try {
      const data = await api("/files/save", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (data.success) { status("✅ 已保存并生效"); closeEditor(); refresh(); }
      else status(data.error || "保存失败", false);
    } catch (e) { status("保存失败：" + e, false); }
    finally { $("btn-save").disabled = false; }
  }

  async function deleteFile(name) {
    if (!window.confirm(`确定删除 ${name}？此操作不可恢复。`)) return;
    const data = await api("/files/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (data.success) { status("✅ 已删除 " + name); if (editing && editing.name === name) closeEditor(); refresh(); }
    else status(data.error || "删除失败", false);
  }

  async function upload() {
    const input = $("upload-file");
    const file = input.files && input.files[0];
    if (!file) { status("请先选择 .yaml 文件", false); return; }
    if (file.size > 1024 * 1024) { status("文件过大（上限 1MB）", false); return; }
    const name = file.name.split(/[\\/]/).pop();
    let exists = false;
    try {
      const list = await api("/files/list");
      exists = (list.files || []).some(rec => rec.name === name);
    } catch (e) { /* proceed without overwrite check */ }
    if (exists && !window.confirm(`${name} 已存在，确定覆盖？`)) return;
    try {
      const resp = await fetch(
        `/files/upload?name=${encodeURIComponent(name)}&overwrite=${exists ? 1 : 0}`,
        { method: "POST", headers: { "Content-Type": "text/plain;charset=utf-8" }, body: await file.text() }
      );
      const data = await resp.json();
      if (data.success) { status("✅ 已上传 " + name); input.value = ""; refresh(); }
      else status(data.error || "上传失败", false);
    } catch (e) { status("上传失败：" + e, false); }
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
      status("文件名不合法（字母数字开头，.yaml/.yml 结尾）", false); return;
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
  refresh();
})();
</script>
</body>
</html>"""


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

    ip_info = f"设备 IP：{html.escape(client_ip, quote=True)}" if client_ip else ""
    escaped_current = html.escape(
        current_id or "未设置（自动检测或使用术语表）", quote=True
    )

    return f"""<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RetroArch AI Translate</title>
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
  当前游戏：<strong>{escaped_current}</strong>
</div>
<form method="post" action="/set-game">
  <select name="game_id">
    <option value="">-- 自动检测 --</option>
    {''.join(options)}
  </select>
  <button type="submit">切换游戏</button>
</form>
<p style="color:#888;font-size:0.9em;">
  服务已加载 {len(configs)} 个游戏配置。选择"自动检测"将根据 RetroArch 发送的游戏标识自动匹配配置。
</p>
	<p style="text-align:center;margin-top:1em">
	  <a href="/settings" style="color:#888">⚙️ API 设置</a>
	  &nbsp;·&nbsp;
	  <a href="/files" style="color:#888">🗂️ 配置文件</a>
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
                json_response(
                    self, {"error": f"配置列表读取失败：{exc}"}, log_payload=False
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
                    {
                        "logs": [],
                        "cursor": 0,
                        "truncated": False,
                        "capacity": 1000,
                        "error": "日志暂时不可用",
                    },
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
                    self, {"success": False, "error": "请求内容缺失或过大"},
                    log_payload=False,
                )
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("请求必须是 JSON 对象")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                json_response(
                    self, {"success": False, "error": f"无效的请求：{exc}"},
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
                        raise ValueError("缺少文件名")
                    _delete_config_file(name)
                json_response(self, {"success": True}, log_payload=False)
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
                    self, {"success": False, "error": "缺少文件内容"},
                    log_payload=False,
                )
                return
            if length > MAX_CONFIG_BYTES:
                json_response(
                    self, {"success": False, "error": "文件过大（上限 1MB）"},
                    log_payload=False,
                )
                return
            try:
                target = _safe_config_path(name)
                if target.exists() and not overwrite:
                    raise ValueError("文件已存在（需要覆盖确认）")
                content = self.rfile.read(length).decode("utf-8")
                _write_config_file(name, content, False)
                json_response(self, {"success": True}, log_payload=False)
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
                    {"success": False, "error": "缺少备份文件内容"},
                    log_payload=False,
                )
                return
            if length > MAX_RESTORE_BYTES:
                json_response(
                    self,
                    {"success": False, "error": "备份文件过大（上限 256KB）"},
                    log_payload=False,
                )
                return
            updates, error = _parse_restore_payload(self.rfile.read(length))
            if error is not None:
                json_response(
                    self, {"success": False, "error": error}, log_payload=False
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
