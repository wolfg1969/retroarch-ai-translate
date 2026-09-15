"""Decky Loader plugin backend — manages the RetroArch AI Translate service.

The Decky plugin runtime injects the ``decky`` module and looks for a class
named ``Plugin``.  All public methods are exposed as RPC endpoints to the
frontend React app.
"""

import atexit
import json
import os
import shutil
import subprocess
import sys
import threading
from typing import Any

# The decky module is injected by Decky Loader at runtime — it is NOT
# installable via pip.  The ``decky.pyi`` file provides type hints for IDE
# support but is never imported at runtime.
try:
    import decky  # type: ignore[import-not-found]
except ModuleNotFoundError:
    # Running outside Decky — provide a minimal mock for local testing
    class _MockDecky:
        DECKY_HOME = os.path.expanduser("~/.local/share/decky-mock")
        DECKY_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
        DECKY_PLUGIN_SETTINGS_DIR = os.path.join(DECKY_HOME, "settings")
        DECKY_PLUGIN_RUNTIME_DIR = os.path.join(DECKY_HOME, "runtime")
        DECKY_PLUGIN_LOG = os.path.join(DECKY_HOME, "plugin.log")

        class logger:
            @staticmethod
            def info(msg: str) -> None:
                print(f"[decky] {msg}")

            @staticmethod
            def error(msg: str) -> None:
                print(f"[decky ERROR] {msg}", file=sys.stderr)

    decky = _MockDecky()  # type: ignore[assignment]

# Inject vendored py_modules so we can import retroarch_ai as a top-level package.
_PY_MODULES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "py_modules")
if _PY_MODULES not in sys.path:
    sys.path.insert(0, _PY_MODULES)


# ── Service subprocess ─────────────────────────────────────────────────
#
# Decky Loader v3+ executes plugins inside a PyInstaller-frozen Python
# binary that only bundles the stdlib modules the loader itself needs.
# `http.server` and `urllib` are NOT in that bundle, so the translation
# service cannot run in the loader process.  Instead spawn it under the
# system Python (full stdlib; the Pillow wheel is vendored in py_modules).
# One Pillow wheel per supported CPython ABI, vendored by package.sh:
#   py_modules/pillow/cp311/{PIL,Pillow.libs,...}
# SteamOS releases ship different /usr/bin/python3 versions (3.11 on 3.7,
# newer on later releases), and a cp311 _imaging.so cannot load on 3.13.
_PILLOW_VENDOR_ROOT = os.path.join(_PY_MODULES, "pillow")
_SYSTEM_PYTHON_CANDIDATES = (
    "/usr/bin/python3.13",
    "/usr/bin/python3.12",
    "/usr/bin/python3.11",
    "/usr/bin/python3.14",
    "/usr/bin/python3.10",
    "/usr/local/bin/python3",
    "/usr/bin/python3",
)


def _scrubbed_env(env: dict[str, str]) -> dict[str, str]:
    """Env without PyInstaller bootloader leakage (for frozen mode)."""
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env["LD_LIBRARY_PATH"] = ""
    for key in [k for k in env if k.startswith("_PYI")]:
        env.pop(key, None)
    return env


def _probe_python(exe: str, env: dict[str, str] | None) -> str | None:
    """Return the interpreter's ABI tag suffix, e.g. 'cp313' (None on failure)."""
    try:
        out = subprocess.check_output(
            [
                exe,
                "-c",
                "import sys;print('cp%d%d' % sys.version_info[:2])",
            ],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        return out.decode().strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _select_interpreter() -> tuple[str, str | None, str | None]:
    """Pick a full-stdlib Python and a matching vendored Pillow tree.

    Returns (interpreter, abi_tag, pillow_dir); pillow_dir is None when no
    vendored ABI matches (the interpreter may still provide a system Pillow).
    """
    frozen = getattr(sys, "frozen", False)
    scrubbed = _scrubbed_env(os.environ.copy()) if frozen else None

    if not frozen:
        # Running outside Decky (local testing) — reuse this interpreter.
        exe = sys.executable or shutil.which("python3") or "python3"
        abi = _probe_python(exe, None)
        pillow = _vendored_pillow_dir(abi)
        return exe, abi, pillow

    candidates: list[str] = []
    default = shutil.which("python3")
    if default:
        candidates.append(default)
    for candidate in _SYSTEM_PYTHON_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            candidates.append(candidate)
    # Deduplicate while preserving order.
    candidates = list(dict.fromkeys(candidates))
    if not candidates:
        raise RuntimeError(
            "System Python 3 not found; the translation service needs a full "
            "Python install (install the system 'python3' package)."
        )

    fallback = candidates[0]
    for exe in candidates:
        abi = _probe_python(exe, scrubbed)
        if abi is None:
            continue
        pillow = _vendored_pillow_dir(abi)
        if pillow is not None:
            return exe, abi, pillow
    return fallback, _probe_python(fallback, scrubbed), None


def _vendored_pillow_dir(abi: str | None) -> str | None:
    if abi:
        path = os.path.join(_PILLOW_VENDOR_ROOT, abi)
        if os.path.isdir(os.path.join(path, "PIL")):
            return path
    return None


class _ServiceProcess:
    """Runs the translation service in a system-Python subprocess."""

    def __init__(self) -> None:
        self._proc: "subprocess.Popen[str] | None" = None
        self._reader: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        if self.running:
            return

        from retroarch_ai.log_buffer import append_log

        # Pick up keys saved from the web UI before copying the environment.
        _sync_env_from_settings()
        python_exe, abi_tag, pillow_dir = _select_interpreter()
        env = os.environ.copy()
        pythonpath_parts: list[str] = []
        if pillow_dir:
            pythonpath_parts.append(pillow_dir)
        pythonpath_parts.append(_PY_MODULES)
        if getattr(sys, "frozen", False):
            # Don't let the subprocess inherit the frozen loader's bundled
            # library path, PyInstaller variables or PYTHONHOME (which would
            # point at the loader's temporary bundle and break system Python).
            _scrubbed_env(env)
        else:
            inherited = env.get("PYTHONPATH", "")
            if inherited:
                pythonpath_parts.append(inherited)
        env["PYTHONPATH"] = os.pathsep.join(pythonpath_parts)
        env["PYTHONUNBUFFERED"] = "1"

        # Fail fast with a clear message if Pillow's C extension cannot load
        # under this interpreter (wrong ABI / missing system Pillow).
        probe = subprocess.run(
            [python_exe, "-c", "import PIL.Image"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=8,
        )
        if probe.returncode != 0:
            detail = probe.stderr.decode(errors="replace").strip().splitlines()
            tail = detail[-1] if detail else "unknown error"
            raise RuntimeError(
                f"Pillow is not importable with {python_exe} "
                f"({abi_tag or 'unknown ABI'}, vendored: "
                f"{pillow_dir or 'no'}): {tail}"
            )

        append_log(
            f"Service subprocess starting: {python_exe} "
            f"({abi_tag or 'unknown ABI'}), Pillow from "
            f"{pillow_dir or 'system'}"
        )

        self._proc = subprocess.Popen(
            [python_exe, "-m", "retroarch_ai.decky_service"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            text=True,
            bufsize=1,
        )
        self._reader = threading.Thread(
            target=self._pump_output, args=(self._proc,), daemon=True
        )
        self._reader.start()
        append_log(f"Service subprocess started (pid {self._proc.pid})")

        # Catch fast failures (bad interpreter, missing module, port in use)
        # so start_service can surface an error instead of a dead process.
        try:
            rc = self._proc.wait(timeout=0.75)
        except subprocess.TimeoutExpired:
            return
        append_log(f"Service subprocess exited immediately (code {rc})")
        self._proc = None
        raise RuntimeError(f"Service exited immediately after start (code {rc})")

    @staticmethod
    def _pump_output(proc: "subprocess.Popen[str]") -> None:
        """Forward subprocess stdout/stderr into the in-loader log buffer."""
        from retroarch_ai.log_buffer import append_log

        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                append_log(line)
        except Exception as exc:  # the reader thread must never kill the plugin
            append_log(f"Service log reader error: {exc}")
        code = proc.wait()
        if code == 0:
            append_log("Service subprocess exited")
        else:
            append_log(f"Service subprocess exited with code {code}")

    def stop(self, timeout: float = 5.0) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        if self._reader is not None:
            self._reader.join(timeout=1.0)
        self._reader = None


# ── Settings ─────────────────────────────────────────────────────────

SETTINGS_FILE = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")

DEFAULT_SETTINGS: dict[str, Any] = {
    "vision_api_key": "",
    "vision_base_url": "https://api.siliconflow.cn/v1",
    "vision_ocr_model": "PaddlePaddle/PaddleOCR-VL-1.5",
    "translate_api_key": "",
    "translate_base_url": "https://api.siliconflow.cn/v1",
    "translate_model": "deepseek-ai/DeepSeek-V4-Flash",
    "listen_port": 4404,
    "auto_start": True,
    "cjk_font_path": "",
}


def _load_settings() -> dict[str, Any]:
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                # Merge with defaults (in case new keys were added)
                merged = {**DEFAULT_SETTINGS, **saved}
                return merged
    except (json.JSONDecodeError, OSError) as exc:
        decky.logger.error(f"Failed to load settings: {exc}")
    return dict(DEFAULT_SETTINGS)


# Maps the shared settings.json keys (written by both the Decky UI and the
# service subprocess' web UI) to the subprocess' environment-variable names.
_SERVICE_SETTINGS_KEYS: tuple[tuple[str, str], ...] = (
    ("vision_api_key", "VISION_API_KEY"),
    ("vision_base_url", "VISION_BASE_URL"),
    ("vision_ocr_model", "VISION_OCR_MODEL"),
    ("translate_api_key", "TRANSLATE_API_KEY"),
    ("translate_base_url", "TRANSLATE_BASE_URL"),
    ("translate_model", "TRANSLATE_MODEL"),
)

_settings_mtime_ns: float | None = None


def _sync_env_from_settings() -> None:
    """Mirror settings saved by the service web UI into this process.

    The web UI runs inside the service subprocess and can only change that
    process' environment, but it persists to the same settings.json we use.
    Watch the file's mtime so ``get_status`` stays fresh and a subprocess
    (re)started afterwards inherits the new values.
    """
    global _settings_mtime_ns
    try:
        mtime = os.stat(SETTINGS_FILE).st_mtime_ns
    except OSError:
        return
    if mtime == _settings_mtime_ns:
        return
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(saved, dict):
        return
    _settings_mtime_ns = mtime
    for file_key, env_key in _SERVICE_SETTINGS_KEYS:
        value = saved.get(file_key)
        if isinstance(value, str) and value:
            os.environ[env_key] = value


def _save_settings(settings: dict[str, Any]) -> bool:
    try:
        os.makedirs(decky.DECKY_PLUGIN_SETTINGS_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
        return True
    except OSError as exc:
        decky.logger.error(f"Failed to save settings: {exc}")
        return False


# ── Path / env bootstrapping ─────────────────────────────────────────

def _inject_env(settings: dict[str, Any]) -> None:
    """Set environment variables before the retroarch_ai package is imported.

    The vendored ``config.py`` reads all paths from env vars with fallbacks,
    so we just need to set the right overrides before the first import.
    """
    settings_dir = decky.DECKY_PLUGIN_SETTINGS_DIR
    runtime_dir = decky.DECKY_PLUGIN_RUNTIME_DIR

    os.environ.setdefault(
        "GAME_CONFIG_PATH",
        os.path.join(settings_dir, "game_config.yaml"),
    )
    os.environ.setdefault(
        "GAME_CONFIG_DIR",
        os.path.join(settings_dir, "games"),
    )
    os.environ.setdefault(
        "SERVICE_SETTINGS_PATH",
        os.path.join(settings_dir, "settings.json"),
    )
    os.environ.setdefault("LISTEN_HOST", "0.0.0.0")
    os.environ.setdefault("LISTEN_PORT", str(settings.get("listen_port", 4404)))

    # Decky plugin = single-device mode (no per-IP game tracking)
    os.environ["SINGLE_DEVICE_MODE"] = "1"

    # API keys from settings → env vars
    if settings.get("vision_api_key"):
        os.environ["VISION_API_KEY"] = settings["vision_api_key"]
    if settings.get("vision_base_url"):
        os.environ["VISION_BASE_URL"] = settings["vision_base_url"]
    if settings.get("vision_ocr_model"):
        os.environ["VISION_OCR_MODEL"] = settings["vision_ocr_model"]
    if settings.get("translate_api_key"):
        os.environ["TRANSLATE_API_KEY"] = settings["translate_api_key"]
    if settings.get("translate_base_url"):
        os.environ["TRANSLATE_BASE_URL"] = settings["translate_base_url"]
    if settings.get("translate_model"):
        os.environ["TRANSLATE_MODEL"] = settings["translate_model"]


def _ensure_font(settings: dict[str, Any]) -> None:
    """Make a CJK font available for the overlay renderer.

    1. Honour an explicit ``cjk_font_path`` in settings.
    2. Check the system Debian/Ubuntu path.
    3. Check common SteamOS / Arch paths.
    4. Fall back to the bundled font in ``assets/``.
    """
    # Explicit user setting wins
    user_path = settings.get("cjk_font_path", "")
    if user_path and os.path.exists(user_path):
        os.environ["CJK_FONT_PATH"] = user_path
        decky.logger.info(f"CJK font (user): {user_path}")
        return

    # System paths
    candidates = [
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",      # Debian/Ubuntu
        "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",  # Arch/SteamOS
        "/usr/share/fonts/noto/NotoSansCJK-Regular.ttc",      # Alternative Arch
        "/usr/share/fonts/TTF/NotoSansCJK-Regular.ttc",       # Arch TTF dir
    ]
    for path in candidates:
        if os.path.exists(path):
            os.environ["CJK_FONT_PATH"] = path
            decky.logger.info(f"CJK font (system): {path}")
            return

    # Bundled fallback
    bundled = os.path.join(decky.DECKY_PLUGIN_DIR, "assets", "wqy-zenhei.ttc")
    if os.path.exists(bundled):
        runtime_font = os.path.join(
            decky.DECKY_PLUGIN_RUNTIME_DIR, "wqy-zenhei.ttc"
        )
        try:
            os.makedirs(decky.DECKY_PLUGIN_RUNTIME_DIR, exist_ok=True)
            if not os.path.exists(runtime_font):
                shutil.copy2(bundled, runtime_font)
            os.environ["CJK_FONT_PATH"] = runtime_font
            decky.logger.info(f"CJK font (bundled): {runtime_font}")
            return
        except OSError as exc:
            decky.logger.error(f"Failed to copy bundled font: {exc}")

    decky.logger.error("No CJK font found — overlay text rendering may fail")


def _ensure_default_config() -> None:
    """Copy the default game_config.yaml to settings dir on first run."""
    target = os.environ.get("GAME_CONFIG_PATH", "")
    if not target or os.path.exists(target):
        return

    src = os.path.join(decky.DECKY_PLUGIN_DIR, "defaults", "game_config.yaml")
    if os.path.exists(src):
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(src, target)
            decky.logger.info(f"Seeded default game config → {target}")
        except OSError as exc:
            decky.logger.error(f"Failed to seed default config: {exc}")


# ── Plugin class ─────────────────────────────────────────────────────


class Plugin:
    """Decky Loader plugin backend for RetroArch AI Translate."""

    _manager: Any = None  # ServerManager, set after import

    # ═══════════════════════════════════════════════════════════════
    # Lifecycle hooks
    # ═══════════════════════════════════════════════════════════════

    async def _main(self) -> None:
        """Called when the plugin is loaded."""
        settings = _load_settings()
        _inject_env(settings)
        _ensure_font(settings)
        _ensure_default_config()
        atexit.register(self._stop_server)
        if settings.get("auto_start", True):
            self._start_server()
            decky.logger.info(
                f"Service started on port {os.environ.get('LISTEN_PORT', 4404)}"
            )
        else:
            decky.logger.info("auto_start is off — service not started")

    async def _unload(self) -> None:
        """Called when the plugin is disabled or Steam exits."""
        self._stop_server()
        decky.logger.info("RetroArch AI Translate service stopped")

    async def _uninstall(self) -> None:
        """Called when the plugin is fully removed."""
        self._stop_server()
        # Optionally clean up settings and runtime data
        try:
            if os.path.exists(SETTINGS_FILE):
                os.remove(SETTINGS_FILE)
        except OSError:
            pass

    # ═══════════════════════════════════════════════════════════════
    # Internal helpers
    # ═══════════════════════════════════════════════════════════════

    def _start_server(self) -> None:
        # If already running, stop first to ensure clean restart
        if self._manager is not None:
            if self._manager.running:
                return  # already running, nothing to do
            self._manager = None  # discard stopped instance

        try:
            proc = _ServiceProcess()
            proc.start()
            self._manager = proc
            decky.logger.info("HTTP server started (system-Python subprocess)")
        except Exception as exc:
            decky.logger.error(f"Failed to start server: {exc}")
            self._manager = None
            raise

    def _stop_server(self) -> None:
        if self._manager is None:
            return
        try:
            self._manager.stop(timeout=5.0)
            decky.logger.info("HTTP server stopped")
        except Exception as exc:
            decky.logger.error(f"Error stopping server: {exc}")
        finally:
            self._manager = None

    def _apply_env_from_settings(self, settings: dict[str, Any]) -> None:
        """Push settings into os.environ (for already-running service)."""
        if settings.get("vision_api_key"):
            os.environ["VISION_API_KEY"] = settings["vision_api_key"]
        if settings.get("vision_base_url"):
            os.environ["VISION_BASE_URL"] = settings["vision_base_url"]
        if settings.get("translate_api_key"):
            os.environ["TRANSLATE_API_KEY"] = settings["translate_api_key"]
        if settings.get("translate_base_url"):
            os.environ["TRANSLATE_BASE_URL"] = settings["translate_base_url"]
        if settings.get("translate_model"):
            os.environ["TRANSLATE_MODEL"] = settings["translate_model"]
        if settings.get("listen_port"):
            os.environ["LISTEN_PORT"] = str(settings["listen_port"])

    # ═══════════════════════════════════════════════════════════════
    # RPC methods (called by frontend via callable())
    # ═══════════════════════════════════════════════════════════════

    async def get_status(self) -> dict[str, Any]:
        """Return current service status for the frontend.

        Reads from ``os.environ`` so web UI settings changes are reflected
        immediately without restart.
        """
        from retroarch_ai import config as ra_config

        # Reflect changes saved by the service subprocess' web settings page.
        _sync_env_from_settings()
        running = self._manager is not None and self._manager.running
        port = int(os.environ.get("LISTEN_PORT", 4404))
        has_translate_key = bool(
            os.environ.get("TRANSLATE_API_KEY", ra_config.TRANSLATE_API_KEY)
        )

        return {
            "running": running,
            "port": port,
            "host": os.environ.get("LISTEN_HOST", "0.0.0.0"),
            "vision_model": os.environ.get(
                "VISION_OCR_MODEL", ra_config.VISION_OCR_MODEL
            ),
            "translate_model": (
                os.environ.get("TRANSLATE_MODEL", ra_config.TRANSLATE_MODEL)
                if has_translate_key
                else os.environ.get(
                    "TRANSLATE_MT_FREE_MODEL", ra_config.TRANSLATE_MT_FREE_MODEL
                )
            ),
            "has_vision_key": bool(
                os.environ.get("VISION_API_KEY", ra_config.VISION_API_KEY)
            ),
            "has_translate_key": has_translate_key,
            "cjk_font_path": os.environ.get(
                "CJK_FONT_PATH", ra_config._CJK_FONT_PATH
            ),
        }

    async def get_games(self) -> list[dict[str, str]]:
        """Return available game configs (id + display_name)."""
        from retroarch_ai.game_config import load_all

        configs = load_all()
        return [
            {
                "id": str(gc.get("game_id", "")),
                "name": str(gc.get("display_name", gc.get("game_id", ""))),
            }
            for gc in configs
        ]

    async def get_settings(self) -> dict[str, Any]:
        """Return current settings (API keys masked)."""
        settings = _load_settings()
        # Include current game_id (stored in .device_games.json, not settings.json)
        from retroarch_ai.game_config import current_game_id as _gid

        display = dict(settings)
        display["game_id"] = _gid or ""
        if display.get("vision_api_key"):
            display["vision_api_key"] = "••••" + display["vision_api_key"][-4:]
        if display.get("translate_api_key"):
            display["translate_api_key"] = (
                "••••" + display["translate_api_key"][-4:]
            )
        return display

    async def save_settings(
        self, settings: dict[str, Any]
    ) -> dict[str, Any]:
        """Persist settings, apply to env, and optionally restart server."""
        # Update settings
        current = _load_settings()
        current.update(settings)
        ok = _save_settings(current)
        if not ok:
            return {"success": False, "error": "Failed to save settings"}

        # Apply game_id to the translation pipeline (writes to .device_games.json)
        game_id = settings.get("game_id")
        if game_id is not None:
            from retroarch_ai.game_config import set_current_game
            set_current_game(game_id)
            decky.logger.info(f"Game set to: '{game_id or 'auto-detect'}'")

        # Apply to env
        self._apply_env_from_settings(current)

        # Restart server if port changed or if it was running
        was_running = self._manager is not None and self._manager.running
        if was_running:
            self._stop_server()
        if was_running or current.get("auto_start", True):
            self._start_server()

        return {"success": True}

    async def start_service(self) -> dict[str, Any]:
        """Start the HTTP translation server."""
        try:
            self._start_server()
        except Exception as exc:
            return {"running": False, "error": str(exc)}
        return await self.get_status()

    async def stop_service(self) -> dict[str, Any]:
        """Stop the HTTP translation server."""
        self._stop_server()
        return await self.get_status()

    async def get_logs(self, lines: int = 50) -> list[str]:
        """Return recent log lines from the ring buffer.

        The service runs in a subprocess; its stdout is pumped into the
        ``log_buffer`` that lives in this (loader) process.
        """
        from retroarch_ai.log_buffer import get_recent_logs

        return get_recent_logs(lines)
