import os
import time
import subprocess
import platform
import shutil

try:
    import psutil
    _PSUTIL = True
except ImportError:
    _PSUTIL = False

_SYSTEM = platform.system()

_APP_ALIASES: dict[str, dict[str, str]] = {

    "chrome":             {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "google chrome":      {"Windows": "chrome",                  "Darwin": "Google Chrome",        "Linux": "google-chrome"},
    "firefox":            {"Windows": "firefox",                 "Darwin": "Firefox",              "Linux": "firefox"},
    "edge":               {"Windows": "msedge",                  "Darwin": "Microsoft Edge",       "Linux": "microsoft-edge"},
    "brave":              {"Windows": "brave",                   "Darwin": "Brave Browser",        "Linux": "brave-browser"},
    "safari":             {"Windows": "msedge",                  "Darwin": "Safari",               "Linux": "firefox"},
    "opera":              {"Windows": "opera",                   "Darwin": "Opera",                "Linux": "opera"},
    "whatsapp":           {"Windows": "WhatsApp",                "Darwin": "WhatsApp",             "Linux": "whatsapp"},
    "telegram":           {"Windows": "Telegram",                "Darwin": "Telegram",             "Linux": "telegram"},
    "discord":            {"Windows": "Discord",                 "Darwin": "Discord",              "Linux": "discord"},
    "slack":              {"Windows": "Slack",                   "Darwin": "Slack",                "Linux": "slack"},
    "zoom":               {"Windows": "Zoom",                    "Darwin": "zoom.us",              "Linux": "zoom"},
    "teams":              {"Windows": "msteams",                 "Darwin": "Microsoft Teams",      "Linux": "teams"},
    "skype":              {"Windows": "skype",                   "Darwin": "Skype",                "Linux": "skype"},
    "signal":             {"Windows": "signal",                  "Darwin": "Signal",               "Linux": "signal"},
    "spotify":            {"Windows": "Spotify",                 "Darwin": "Spotify",              "Linux": "spotify"},
    "vlc":                {"Windows": "vlc",                     "Darwin": "VLC",                  "Linux": "vlc"},
    "netflix":            {"Windows": "Netflix",                 "Darwin": "Netflix",              "Linux": "firefox"},
    "vscode":             {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "visual studio code": {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "code":               {"Windows": "code",                    "Darwin": "Visual Studio Code",   "Linux": "code"},
    "terminal":           {"Windows": "wt",                      "Darwin": "Terminal",             "Linux": "x-terminal-emulator"},
    "cmd":                {"Windows": "cmd.exe",                 "Darwin": "Terminal",             "Linux": "bash"},
    "powershell":         {"Windows": "powershell.exe",          "Darwin": "Terminal",             "Linux": "bash"},
    "postman":            {"Windows": "Postman",                 "Darwin": "Postman",              "Linux": "postman"},
    "git":                {"Windows": "git-bash",                "Darwin": "Terminal",             "Linux": "bash"},
    "figma":              {"Windows": "Figma",                   "Darwin": "Figma",                "Linux": "figma"},
    "blender":            {"Windows": "blender",                 "Darwin": "Blender",              "Linux": "blender"},
    "word":               {"Windows": "winword",                 "Darwin": "Microsoft Word",       "Linux": "libreoffice --writer"},
    "excel":              {"Windows": "excel",                   "Darwin": "Microsoft Excel",      "Linux": "libreoffice --calc"},
    "powerpoint":         {"Windows": "powerpnt",                "Darwin": "Microsoft PowerPoint", "Linux": "libreoffice --impress"},
    "libreoffice":        {"Windows": "soffice",                 "Darwin": "LibreOffice",          "Linux": "libreoffice"},
    "notepad":            {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "textedit":           {"Windows": "notepad.exe",             "Darwin": "TextEdit",             "Linux": "gedit"},
    "explorer":           {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "file explorer":      {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "finder":             {"Windows": "explorer.exe",            "Darwin": "Finder",               "Linux": "nautilus"},
    "task manager":       {"Windows": "taskmgr.exe",             "Darwin": "Activity Monitor",     "Linux": "gnome-system-monitor"},
    "settings":           {"Windows": "ms-settings:",            "Darwin": "System Preferences",   "Linux": "gnome-control-center"},
    "calculator":         {"Windows": "calc.exe",                "Darwin": "Calculator",           "Linux": "gnome-calculator"},
    "paint":              {"Windows": "mspaint.exe",             "Darwin": "Preview",              "Linux": "gimp"},
    "instagram":          {"Windows": "Instagram",               "Darwin": "Instagram",            "Linux": "firefox"},
    "tiktok":             {"Windows": "TikTok",                  "Darwin": "TikTok",               "Linux": "firefox"},
    "notion":             {"Windows": "Notion",                  "Darwin": "Notion",               "Linux": "notion"},
    "obsidian":           {"Windows": "Obsidian",                "Darwin": "Obsidian",             "Linux": "obsidian"},
    "capcut":             {"Windows": "CapCut",                  "Darwin": "CapCut",               "Linux": "capcut"},
    "steam":              {"Windows": "steam",                   "Darwin": "Steam",                "Linux": "steam"},
    "epic":               {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
    "epic games":         {"Windows": "EpicGamesLauncher",       "Darwin": "Epic Games Launcher",  "Linux": "legendary"},
}


def _normalize(raw: str) -> str:
    key = raw.lower().strip()

    if key in _APP_ALIASES:
        return _APP_ALIASES[key].get(_SYSTEM, raw)

    for alias_key, os_map in _APP_ALIASES.items():
        if alias_key in key or key in alias_key:
            return os_map.get(_SYSTEM, raw)

    return raw  

# Apps that are NOT on PATH but are registered with Windows (App Paths / URI scheme).
# Spotify in particular is never on PATH, so the old PATH check skipped straight to typing
# into the Start menu.
_WIN_PROTOCOLS = {"spotify": "spotify:"}
_KNOWN_WIN_TARGETS = {v["Windows"].lower() for v in _APP_ALIASES.values()}

# Used only when the desktop app cannot be launched at all.
_WEB_FALLBACKS = {
    "spotify": "https://open.spotify.com", "whatsapp": "https://web.whatsapp.com", "telegram": "https://web.telegram.org",
    "discord": "https://discord.com/app", "youtube": "https://www.youtube.com", "youtube music": "https://music.youtube.com",
    "instagram": "https://www.instagram.com", "facebook": "https://www.facebook.com", "twitter": "https://x.com",
    "x": "https://x.com", "linkedin": "https://www.linkedin.com", "github": "https://github.com", "gmail": "https://mail.google.com",
    "netflix": "https://www.netflix.com", "chatgpt": "https://chatgpt.com", "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com", "hotstar": "https://www.hotstar.com", "prime video": "https://www.primevideo.com",
    "google maps": "https://maps.google.com", "maps": "https://maps.google.com", "google drive": "https://drive.google.com",
    "google docs": "https://docs.google.com", "google sheets": "https://sheets.google.com", "canva": "https://www.canva.com",
    "reddit": "https://www.reddit.com", "pinterest": "https://www.pinterest.com", "wikipedia": "https://www.wikipedia.org",
}


def _launch_windows(app_name: str) -> bool:
    # ShellExecute resolves App Paths (chrome, msedge, firefox...) and URI handlers (spotify:,
    # ms-settings:). Restricted to known targets so a project folder that happens to share the
    # spoken name (e.g. "dashboard") is never opened instead of an app.
    low = app_name.lower().strip()
    _targets = [t for t in (_WIN_PROTOCOLS.get(low), app_name)
                if t and (":" in t or t.lower() in _KNOWN_WIN_TARGETS)]
    for _t in _targets:
        try:
            import os as _os
            _os.startfile(_t)            # type: ignore[attr-defined]  (Windows only)
            time.sleep(0.8)
            return True
        except Exception:
            continue                     # not registered / not installed -> next strategy


    if shutil.which(app_name) or shutil.which(app_name.split(".")[0]):
        try:
            subprocess.Popen(
                app_name,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(1.5)
            return True
        except Exception as e:
            print(f"[open_app] subprocess failed: {e}")

    if ":" in app_name:
        try:
            subprocess.Popen(f"start {app_name}", shell=True)
            time.sleep(1.0)
            return True
        except Exception:
            pass

    # Deliberately NO blind Start-menu typing here: if Windows' search had not finished when Enter was
    # pressed it ran the default "search the web" entry (Bing in Edge) even for installed apps.
    return False


def _launch_macos(app_name: str) -> bool:

    try:
        result = subprocess.run(
            ["open", "-a", app_name],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    try:
        result = subprocess.run(
            ["open", "-a", f"{app_name}.app"],
            capture_output=True, timeout=8
        )
        if result.returncode == 0:
            time.sleep(1.0)
            return True
    except Exception:
        pass

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        import pyautogui
        pyautogui.hotkey("command", "space")
        time.sleep(0.6)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(0.8)
        pyautogui.press("enter")
        time.sleep(1.5)
        return True
    except Exception as e:
        print(f"[open_app] Spotlight failed: {e}")

    return False


_LINUX_TERMINAL_FALLBACKS = [
    "x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
    "xterm", "lxterminal", "mate-terminal", "tilix", "alacritty", "kitty",
]

def _launch_linux(app_name: str) -> bool:

    # terminal emulators: try common ones in order
    if app_name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        for term in _LINUX_TERMINAL_FALLBACKS:
            if shutil.which(term):
                try:
                    subprocess.Popen([term], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    time.sleep(1.0)
                    return True
                except Exception:
                    continue

    binary = (
        shutil.which(app_name) or
        shutil.which(app_name.lower()) or
        shutil.which(app_name.lower().replace(" ", "-")) or
        shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            time.sleep(1.0)
            return True
        except Exception:
            pass

    try:
        subprocess.run(
            ["xdg-open", app_name],
            capture_output=True, timeout=5
        )
        return True
    except Exception:
        pass

    for desktop_name in [
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ]:
        try:
            result = subprocess.run(
                ["gtk-launch", desktop_name],
                capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    return False


_OS_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin":  _launch_macos,
    "Linux":   _launch_linux,
}

_BROWSER_PROCS = ("chrome", "msedge", "firefox", "brave", "opera", "iexplore")


def _find_app_window(co, queries, allow_title: bool = False, allow_browser: bool = False):
    """Match by process name (spotify.exe). Title matches are a late fallback for apps whose process
    name differs from their spoken name (e.g. Settings), and never accept a browser tab - a Chrome tab
    titled 'Spotify - Web Player' is not the Spotify app."""
    wins = co.list_windows(visible_only=True, skip_system=False)
    for q in queries:
        ql = q.lower()
        for w in wins:
            if ql and ql in (w.process_name or "").lower():
                return w
    if not allow_title:
        return None
    want_browser = allow_browser or any(b in q.lower() for q in queries for b in _BROWSER_PROCS)
    for q in queries:
        ql = q.lower()
        for w in wins:
            if not ql or ql not in (w.title or "").lower():
                continue
            if not want_browser and any(b in (w.process_name or "").lower() for b in _BROWSER_PROCS):
                continue
            return w
    return None


def _confirm_window(app_name: str, normalized: str, timeout: float = 15.0, extra_queries=(), allow_browser: bool = False):
    """Windows only. Waits until the app has a visible window, brings it to the front and returns
    its WindowInfo; None if it did not appear in time. Returns the string 'unverified' when this
    machine cannot check (non-Windows or helper unavailable)."""
    if _SYSTEM != "Windows":
        return "unverified"
    try:
        from core import computer_observer as co
    except Exception:
        return "unverified"
    queries = []
    for q in (*extra_queries, normalized, app_name, normalized.split(".")[0]):
        if q and q not in queries:
            queries.append(q)
    start = time.monotonic()
    deadline = start + timeout
    while True:
        try:
            w = _find_app_window(co, queries, allow_title=allow_browser or (time.monotonic() - start) > timeout * 0.4,
                                 allow_browser=allow_browser)
        except Exception:
            return "unverified"
        if w is not None:
            try:
                co.activate_window(w.hwnd)
            except Exception:
                pass
            time.sleep(0.4)              # let the UI finish painting before the next step types into it
            return w
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.5)


def _opened_msg(name: str, win) -> str:
    if win == "unverified":
        return f"Opened {name}."
    if win is None:
        return (f"Launched {name} but no window appeared within 15 seconds - it may still be loading. "
                f"Use observe_screen to check before the next step, and retry once if it is not there.")
    return (f"Opened {name}; its window ('{getattr(win, 'title', '')}') is open and in the "
            f"foreground, ready for the next step.")


def _open_windows_smart(app_name: str, normalized: str, allow_web: bool = True, *, wait_for_window: bool = True) -> str:
    """Windows: look the app up in the installed-app index (Start Menu, Store apps, Chrome/Edge web apps,
    registry) and open THAT. Website only as an honest, announced fallback."""
    alias = app_name.casefold()
    if alias in _WINDOWS_BUILTINS:
        try:
            return open_windows_builtin(alias, wait_for_window=wait_for_window)
        except (ImportError, OSError):
            # Some Windows installations omit an accessory. Try registered apps next.
            pass
    from core import app_index
    cands = app_index.INDEX.find(app_name, limit=4)
    if not cands and normalized.lower() != app_name.lower():
        cands = app_index.INDEX.find(normalized, limit=4)
    problems = []
    for sc, entry in cands[:2]:
        print(f"[open_app] index match: '{entry.name}' ({entry.kind}/{entry.source}{'/web-app' if entry.pwa else ''}) score={sc:.0f}")
        ok, why = app_index.launch(entry)
        if not ok:
            problems.append(f"{entry.name}: {why}")
            continue
        if not wait_for_window:
            return f"Launch requested for {entry.name}."
        win = _confirm_window(entry.name, entry.process_stem() or normalized, extra_queries=(entry.name,), allow_browser=entry.pwa)
        return _opened_msg(entry.name, win)

    # classic targets: calc.exe, notepad, ms-settings:, spotify: URI, App Paths (chrome, msedge ...)
    for cand in dict.fromkeys((normalized, app_name)):
        if _launch_windows(cand):
            if not wait_for_window:
                return f"Launch requested for {app_name}."
            return _opened_msg(app_name, _confirm_window(app_name, normalized))

    url = _WEB_FALLBACKS.get(app_name.lower().strip()) or _WEB_FALLBACKS.get(normalized.lower().strip())
    if url and allow_web:
        from memory import config_manager as _cfg
        ok, used = app_index.open_url(url, _cfg.get_preferred_browser())
        if ok:
            return (f"{app_name} is not installed as an app on this PC, so I opened its website in {used}: {url}. "
                    f"Tell the user it was opened in the browser because the app is not installed.")
    similar = [e.name for _s, e in app_index.rank(app_name, app_index.INDEX.entries, limit=3, min_score=40)]
    hint = f" Similar installed apps: {', '.join(similar)}." if similar else ""
    extra = f" ({'; '.join(problems)})" if problems else ""
    return (f"I could not find an installed app called '{app_name}' on this PC{extra}.{hint} "
            f"Do NOT search the web for it unless the user asks; tell the user it is not installed.")


_WINDOWS_BUILTINS = {"notepad": ("notepad.exe", "Notepad"), "calculator": ("calc.exe", "Calculator")}


def open_windows_builtin(alias: str, *, wait_for_window: bool = True) -> str:
    """Launch one of two Windows accessories by absolute path, independently of the app index."""
    from pathlib import Path

    if _SYSTEM != "Windows" or alias not in _WINDOWS_BUILTINS:
        return "Failed to open: this Windows app is not approved."
    import win32api

    executable, label = _WINDOWS_BUILTINS[alias]
    os.startfile(str(Path(win32api.GetSystemDirectory()) / executable))
    if not wait_for_window:
        return f"Launch requested for {label}."
    window = _confirm_window(label, executable, timeout=12.0, extra_queries=(label, "calculatorapp") if alias == "calculator" else ())
    if window == "unverified":
        return f"Not verified: {label} was requested but Windows window inspection is unavailable."
    return _opened_msg(label, window) if window is not None else f"Not verified: {label} was requested but its window did not appear."


def open_app(
    parameters=None,
    response=None,
    player=None,
    session_memory=None,
    *,
    wait_for_window: bool = True,
) -> str:
    app_name = (parameters or {}).get("app_name", "").strip()

    if not app_name:
        return "No application name provided."

    launcher = _OS_LAUNCHERS.get(_SYSTEM)
    if launcher is None:
        return f"Unsupported operating system: {_SYSTEM}"

    normalized = _normalize(app_name)
    print(f"[open_app] Launching: '{app_name}' → '{normalized}' ({_SYSTEM})")

    if player:
        player.write_log(f"[open_app] {app_name}")

    if _SYSTEM == "Windows":
        try:
            return _open_windows_smart(app_name, normalized, allow_web=(parameters or {}).get("allow_web", True) is not False,
                                       wait_for_window=wait_for_window)
        except Exception as e:
            print(f"[open_app] smart launch error: {type(e).__name__}: {e}")
            return f"Failed to open {app_name}: {e}"

    try:
        launched = bool(launcher(normalized))
        if not launched and normalized.lower() != app_name.lower():
            launched = bool(launcher(app_name))

        if not launched:
            web = _WEB_FALLBACKS.get(app_name.lower().strip())
            if web:
                import webbrowser
                webbrowser.open(web)
                return (f"The {app_name} desktop app could not be launched, so I opened the "
                        f"{app_name} web version in the browser instead ({web}).")
            return (
                f"Could not confirm that {app_name} launched. "
                f"It may still be loading, or it might not be installed."
            )

        win = _confirm_window(app_name, normalized)
        if win == "unverified":
            return f"Opened {app_name}."
        if win is None:
            return (f"Launched {app_name} but no window appeared within 15 seconds - it may still be "
                    f"loading. Use observe_screen to check before the next step, and retry once if it is not there.")
        return (f"Opened {app_name}; its window ('{getattr(win, 'title', '')}') is open and in the "
                f"foreground, ready for the next step.")
    except Exception as e:
        print(f"[open_app] Error: {e}")
        return f"Failed to open {app_name}: {e}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "open_app",
    "description": "Opens an INSTALLED app on this computer by name (YouTube, Spotify, WhatsApp, Chrome, VS Code, Word, Settings, File Explorer ...). It looks the app up in the PC's installed apps (Start Menu, Store apps, Chrome/Edge installed web apps), opens it and confirms its window appeared. Use for every 'open / launch / start X' request. NEVER use it to search the web, and never type an app name into the Start menu. If the app is not installed the result says so.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_name": {
                "type": "STRING",
                "description": "Name of the application as the user said it (e.g. 'YouTube', 'WhatsApp', 'Chrome', 'Spotify')"
            },
            "allow_web": {
                "type": "BOOLEAN",
                "description": "If the app is not installed, open its website instead (default true). Set false to only open installed apps."
            }
        },
        "required": [
            "app_name"
        ]
    },
    "handler": open_app,
}
