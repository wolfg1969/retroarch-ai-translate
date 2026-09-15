"""Entry point for the Decky-hosted service subprocess.

Decky Loader v3+ executes plugin code inside a PyInstaller-frozen
interpreter whose bundled standard library only contains modules the
loader itself uses — ``http.server`` (and ``urllib``) are missing, so the
service cannot run in the loader process.  ``decky-plugin/main.py``
therefore spawns the service under the system Python as:

    python3 -m retroarch_ai.decky_service

with the plugin's vendored ``py_modules`` on ``PYTHONPATH``.
"""

import signal

from .retroarch_translate import main as _run_service


def _sigterm_to_keyboard_interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def main() -> int:
    # subprocess.Popen.terminate() sends SIGTERM; translate it so the
    # service's finally-block restores stdout/stderr and exits cleanly.
    signal.signal(signal.SIGTERM, _sigterm_to_keyboard_interrupt)
    try:
        return _run_service()
    except KeyboardInterrupt:
        print("Stopped.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
