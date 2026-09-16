# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Run standalone
python -m src.retroarch_translate

# Docker
docker compose up -d

# Decky plugin frontend
cd decky-plugin && pnpm install && pnpm run build

# Sync Python modules into Decky plugin (after changing src/*.py)
cd decky-plugin && bash sync-py-modules.sh

# Package Decky plugin for distribution
cd decky-plugin && pnpm run package

# Smoke test the endpoint (1×1 transparent PNG)
PNG_B64="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
curl -sS -X POST "http://localhost:4404/?output=text" \
  -H "Content-Type: application/json" \
  -d "{\"image\":\"$PNG_B64\",\"label\":\"snes__test\",\"state\":{\"paused\":1}}"

# Offline regression tests (no real API calls)
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v
```

A small standard-library `unittest` regression suite covers OCR hints, game config parsing/fingerprints, cache isolation, HTTP config propagation, log buffer core/snapshot/redaction, and HTML escaping. No linter or type checker is configured.

## Architecture

Real-time translation overlay for RetroArch. Python 3.10+, zero external deps at runtime (urllib + Pillow wheel).

### Translation Pipeline (per request, `http_server.py:277-290`)

```
PNG base64 → LRU cache check → Vision LLM OCR → MT translate → JSON response + PNG overlay
```

- **Cache** (`cache.py`): Hashes the dialog area (5% top / 10% bottom cropped, downscaled to 32×24 grayscale) together with a stable full-game-config fingerprint, so animated cursors/status bars don't break cache hits while OCR or translation config changes invalidate old results. LRU, ~128 entries by default.
- **OCR** (`ocr.py`): Sends base64 PNG to a Vision LLM (`PaddleOCR-VL-1.5` on SiliconFlow by default) asking it to extract Japanese text, with optional bounded UI/context hints from the selected game's `ocr` mapping.
- **Translate** (`translate.py`): Builds a game-aware system prompt (glossary → signature phrases → character tones → format rules) and sends OCR text to an MT model. Falls back to free `Hunyuan-MT-7B` if `TRANSLATE_API_KEY` is unset. Disables DeepSeek thinking tokens.
- **Overlay** (`overlay.py`): Parses speaker name vs dialogue from translated text, renders semi-transparent background bar + CJK text with Pillow. Font path from `CJK_FONT_PATH` env var (falls back to `/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc`).

### Key source files

| File | Role |
|---|---|
| `src/retroarch_translate.py` | Entry point — loads configs, starts server |
| `src/config.py` | All env-var-based config constants |
| `src/game_config.py` | YAML loader, per-IP game tracking, game resolution |
| `src/http_server.py` | HTTP endpoints: `/`, `/settings`, `/settings/backup` (GET download), `/settings/restore` (POST JSON upload), `/files` (game-config manager UI) + `/files/{list,get,download,save,delete,upload}` JSON API, `/set-game`, AI translate |
| `src/ocr.py` | Vision LLM OCR (SiliconFlow-compatible API) |
| `src/translate.py` | MT (paid model or free Hunyuan-MT-7B fallback) |
| `src/overlay.py` | Pillow-based text overlay with speaker detection |
| `src/cache.py` | LRU cache keyed on downsampled screenshot crops |
| `src/server_manager.py` | `ThreadingHTTPServer` in a daemon thread (standalone / non-frozen hosts), delegates log capture to `log_buffer` |
| `src/decky_service.py` | Decky subprocess entry point (`python3 -m retroarch_ai.decky_service`), maps SIGTERM to clean shutdown |
| `src/log_buffer.py` | Thread-safe bounded log buffer (1000 lines), API key redaction, stdout/stderr tee, `snapshot_logs()` and `get_recent_logs()` |
| `decky-plugin/main.py` | Decky backend: RPC methods, env bootstrap, system-Python subprocess lifecycle (`_ServiceProcess`) |
| `decky-plugin/src/` | Decky frontend: StatusPanel, GameSelector, ApiKeySettings, LogViewer |
| `templates/game_config.yaml` | Built-in game configs (glossary, phrases, tones) |

### RetroArch Protocol Contract (critical)

- **Always return HTTP 200.** RetroArch ignores HTTP status codes; errors go in the `"error"` JSON field.
- Request: `{"image": "<base64 PNG>", "label": "system__content", "state": {...}, "viewport": [w, h]}`
- Response: `{"text": "...", "image": "<base64 PNG overlay>", "text_position": 1}`
- The `output` query param controls which fields RetroArch expects. If RetroArch is set to Speech/Narrator mode instead of **Image (mode 0)**, the service logs a warning and the overlay won't display.

## Two deployment modes

Controlled by `SINGLE_DEVICE_MODE` env var (truthy: `"1"`, `"true"`, `"yes"`, read in `config.py`):

- **Decky plugin** — `SINGLE_DEVICE_MODE=1`. All game selection goes through `_default` key. Set in `decky-plugin/main.py:_inject_env()`.
- **Docker / standalone** — flag unset (default). Per-IP game tracking in `.device_games.json`. Each RetroArch client gets independent game selection.

Mode logic is encapsulated in `game_config.py` — `get_game_for_ip()` and `set_game_for_ip()` transparently remap IPs→`_default` when single-device. Zero changes needed in `http_server.py`.

## Game config resolution (3-tier, per AI request)

1. Per-IP override (`get_game_for_ip(client_ip)`)
2. Auto-detect from RetroArch `label` field (`resolve(None, label)`)
3. `_default` fallback in `.device_games.json`

In single-device mode, tiers 1 and 3 are identical → collapses to `_default || label_autodetect`.

## Web game-config file manager

`/files` manages YAML configs in `CONFIG_DIR` plus the single `GAME_CONFIG_PATH`
file ("main", editable but not deletable). Security is strict because the
service binds 0.0.0.0 without auth in Decky mode: filenames must match
`^[A-Za-z0-9][A-Za-z0-9._-]{0,126}\.ya?ml$`, every resolved path must stay
inside the config dir (`Path.resolve()` parent check), only `*.yaml/*.yml`
are listed (`.device_games.json` stays hidden), content is UTF-8 capped at
1 MiB, and PyYAML (when present) validates syntax before atomic
tmp-file-and-replace writes. `load_all()` keys its cache on file mtimes, so
saved/uploads take effect immediately without restarting the service.

## Web UI i18n

The three browser pages (`_web_ui`, `_settings_ui`, `_files_ui` in
`http_server.py`) support `zh_CN` (default) and `en` entirely client-side,
zero dependencies:

- `_UI_STRINGS` is the single source of translations; both locale dicts must
  have identical key sets (enforced by `tests/test_web_i18n.py`, which also
  checks every `data-i18n*` attribute and every literal `t("…")` call resolves
  in both locales, and that English values contain no untranslated CJK).
- Static markup: `data-i18n="key"` (textContent), `data-i18n-ph` (placeholder),
  `data-i18n-title` (title); interpolation via `data-i18n-arg-x="…"`
  attributes (set via JS textContent, so no HTML-escaping needed).
- Page JS uses `t("key", {name})` for dynamic strings and `tErr(data)` for
  server errors; pages re-render dynamic areas on the `langchange` event.
- Server errors raise `UiError(code, **vars)` (a `ValueError` subclass); the
  Chinese message is rendered from the `errors.<code>` zh_CN template, and
  routes attach `error_code` + template vars to the JSON via
  `_error_payload(exc, success=True/False)`. `errors.*` keys == `_ERROR_CODES`.
- Language resolution: `localStorage["ui_lang"]` → `navigator.language`
  prefix (zh*/en*) → zh_CN. The shared head snippet comes from
  `_i18n_snippet()` (injected via f-string on normal pages, placeholder
  replacement in the raw-string files page); the switcher `<select>` is
  injected into each page's `[data-lang-slot]`.

## Vendored py_modules rule

The canonical Python source is `src/`. The decky plugin vendors a copy at `decky-plugin/py_modules/retroarch_ai/`. **Always edit `src/` first**, then sync into the plugin:

```bash
cd decky-plugin && bash sync-py-modules.sh
```

This copies all `.py` files from `src/` into the vendored directory, skipping `__init__.py` (the decky plugin has its own).

## Decky plugin conventions

**Runtime split (Decky v3+):** Decky Loader v3 is a onefile PyInstaller binary and
runs plugins in-process (`sandboxed_plugin.py` execs `main.py`). Its bundled
stdlib only contains modules the loader itself uses — `http.server`,
`urllib.request`, etc. are missing, so importing `server_manager`/`http_server`
in the loader process fails with `ModuleNotFoundError`. `main.py` therefore
spawns the actual service as a subprocess under the **system Python**
(`/usr/bin/python3` on SteamOS; `sys.executable` in local non-frozen testing),
invoking `retroarch_ai.decky_service` with the plugin's `py_modules` on
`PYTHONPATH`; the loader side only imports stdlib-safe modules (`config`,
`game_config`, `log_buffer`) and pumps subprocess stdout into `log_buffer`.
Never import the HTTP/OCR/translate/overlay modules directly from `main.py`.

**Per-ABI Pillow:** SteamOS releases ship different `/usr/bin/python3`
versions (3.11 on 3.7, newer on later releases), and Pillow's `_imaging.so`
is CPython-ABI-specific (wrong ABI → `cannot import name '_imaging' from PIL`).
`package.sh` vendors one manylinux wheel per supported ABI under
`decky-plugin/py_modules/pillow/cp{311,312,313}/`; `_select_interpreter()` in
`main.py` probes each candidate interpreter (`python3` on PATH, then versioned
paths), matches the ABI tag to a vendored dir, and preflights `import PIL.Image`
before spawning the service. Frozen-mode subprocess env is scrubbed of
`PYTHONHOME`/`PYTHONPATH`/`LD_LIBRARY_PATH`/`_PYI*` inherited from the loader.

- Settings persisted to `decky.DECKY_PLUGIN_SETTINGS_DIR/settings.json`
- `_inject_env()` sets env vars BEFORE first `retroarch_ai` import
- `_apply_env_from_settings()` handles API keys + listen_port only (NOT game_id)
- `save_settings()` handles `game_id` separately via `set_current_game()`
- Server restart via `_stop_server()` → `_start_server()` to pick up new env vars

## API settings flow

The shared `settings.json` (`SERVICE_SETTINGS_PATH`; in Decky mode identical to
the plugin's `SETTINGS_FILE`) uses **lowercase** key names; `config.py`
accepts lowercase or uppercase at import time. The web UI POST to `/settings`
(subprocess) applies keys live to its own env/config; the Decky loader process
can't see another process' environment, so `_sync_env_from_settings()` in
`decky-plugin/main.py` watches the file's mtime and mirrors the six service
keys into its `os.environ` before `get_status` (3s frontend poll) and before
spawning/restarting the subprocess. Decky `save_settings` writes the same
file directly. Standalone/Docker settings take effect live in-process; restarts
re-apply them from the file via `config.py`.

SSL is unverified via custom context (SteamOS may have incomplete CA certs).
