"""
MARK LIII — one-time setup.

Installs the Python dependencies for THIS operating system only: the OS-specific
packages in requirements.txt carry `sys_platform` markers, so a macOS or Linux
user never pulls Windows-only libraries (and vice-versa). Then it fetches the
Playwright browsers needed for web automation (current-OS builds only).

The optional local wake word ("Hey Jarvis") is NOT installed here — it's a
one-click, opt-in download from ⚙ → WAKE WORD inside the app.
"""
import argparse
import platform
import subprocess
import sys
from pathlib import Path

OS = platform.system()  # "Windows" | "Darwin" | "Linux"
ROOT = Path(__file__).resolve().parent


def _run(label: str, args: list[str]) -> None:
    print(f"\n{label}", flush=True)
    subprocess.run(args, check=True)


def install_air_cursor() -> None:
    # JARVIS already provides cv2, NumPy and sounddevice. Installing a second
    # OpenCV distribution would overwrite files in the same cv2 package.
    _run("Installing Air Cursor hand tracking", [
        sys.executable, "-m", "pip", "install", "--only-binary=:all:", "--no-deps",
        "-c", str(ROOT / "requirements-lock.txt"), "mediapipe", "absl-py", "flatbuffers",
    ])
    from core.hand_tracker import HandTracker
    HandTracker().close()
    print("Air Cursor loaded the bundled hand model.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Set up JARVIS on this computer.")
    parser.add_argument("--air-cursor", action="store_true", help="repair hand tracking in an existing JARVIS installation")
    if parser.parse_args().air_cursor:
        install_air_cursor()
        return
    print(f"JARVIS setup for {OS or 'this computer'}")

    # requirements.txt filters OS-specific extras by itself via pip markers.
    _run("Installing Python dependencies",
         [sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")])
    if OS == "Windows" and platform.machine().lower() in {"amd64", "x86_64"} and sys.maxsize > 2**32:
        install_air_cursor()

    # Chromium covers Chrome/Edge/Opera/Brave/Vivaldi; Firefox for Firefox.
    # (Safari automation additionally needs: python -m playwright install webkit)
    _run("Installing Playwright browsers (Chromium and Firefox)",
         [sys.executable, "-m", "playwright", "install", "chromium", "firefox"])

    # ── OS-specific post-install notes ────────────────────────────────────────
    if OS == "Windows":
        try:
            import win32com.client  # noqa: F401
        except ImportError:
            postinstall = Path(sys.executable).parent / "Scripts" / "pywin32_postinstall.py"
            print(
                "\npywin32 did not register correctly. Desktop-shortcut "
                "creation will use a slower fallback. To fix it, run:\n"
                f'    "{sys.executable}" -m pip install --force-reinstall pywin32\n'
                f'    "{sys.executable}" "{postinstall}" -install'
            )
    elif OS == "Linux":
        print(
            "\nSome Linux voice controls use "
            "native tools. Install the ones you'll use via your package manager:\n"
            "    Volume: pulseaudio-utils (pactl)\n"
            "    Brightness: brightnessctl\n"
            "    Reminders: systemd (systemd-run) or 'at'\n"
            "    Open URLs: xdg-utils (xdg-open)"
        )
    elif OS == "Darwin":
        print(
            "\nOn macOS, volume, brightness and reminders use the built-in "
            "'osascript' / LaunchAgents, so no extra tools are required.\n"
            "    For Safari automation only: python -m playwright install webkit"
        )

    print("\nSetup complete.")
    print("   1) Launch it:  python main.py")
    print("   2) Paste your free Gemini API key when the setup screen appears.")
    print("   3) (Optional) Enable 'Hey Jarvis' in Settings > Wake Word.")


if __name__ == "__main__":
    main()
