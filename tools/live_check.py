"""
tools/live_check.py — try the on-screen features on YOUR real apps and print PASS / FAIL for each.

    python tools/live_check.py                       reads the screen, opens apps, searches inside them
    python tools/live_check.py --play "Believer"     also plays that song on Spotify (app)
    python tools/live_check.py --play-web "Believer" also plays that song on Spotify in Chrome
    python tools/live_check.py --chat "Suresh M"     also opens that WhatsApp chat and types a test message,
                                                     then removes it. It NEVER presses send.

Keep your hands off the mouse and keyboard while it runs. Your PC must be unlocked.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JARVIS_DISABLE_INDEXING", "1")

from core import app_driver, screen_reader as sr      # noqa: E402
from core import vision                               # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(name: str, fn) -> None:
    t0 = time.time()
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} ({time.time() - t0:.1f}s) {str(detail)[:150]}", flush=True)


def read_screen():
    v = sr.perceive()
    return bool(v.image is not None and v.lines), f"{v.process}: {len(v.lines)} lines, {len(v.controls)} controls"


def own_app(name):
    def run():
        from actions import open_app
        msg = open_app.open_app({"app_name": name, "allow_web": False})
        time.sleep(1.0)
        return ("is open" in msg or "foreground" in msg), msg
    return run


def app_reads(name):
    def run():
        v = sr.perceive(name)
        return bool(v.lines), f"{v.title[:50]}: {len(v.lines)} lines"
    return run


def search(app, query):
    def run():
        res = app_driver.search_in_app(query, app, submit=False)
        if res["ok"] and res.get("view"):
            app_driver._clear_search(res["view"].hwnd, query)
        return res["ok"], res["summary"]
    return run


def own_windows_hidden():
    with sr._OwnWindowsHidden() as h:
        return bool(h.ok), "capture exclusion available"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--play")
    ap.add_argument("--play-web")
    ap.add_argument("--chat")
    a = ap.parse_args()
    vision._dpi_aware()
    if sr.is_locked():
        print("Your PC is locked. Unlock it and run this again.")
        return 2
    check("Read the current window", read_screen)
    check("Keep JARVIS out of screenshots", own_windows_hidden)
    for name in ("YouTube", "Spotify", "WhatsApp"):
        check(f"Open installed app: {name}", own_app(name))
        check(f"Read {name}'s window", app_reads(name))
    check("Search inside Spotify", search("Spotify", "lofi"))
    check("Search inside WhatsApp (nothing sent)", search("WhatsApp", a.chat or "test"))
    if a.play or a.play_web:
        from actions import media_player
        if a.play:
            check(f"Play on Spotify app: {a.play}", lambda: ((lambda r: ("Now playing" in r, r))(media_player.play_media({"query": a.play, "platform": "spotify", "where": "app"}))))
        if a.play_web:
            check(f"Play on Spotify in Chrome: {a.play_web}", lambda: ((lambda r: ("Now playing" in r, r))(media_player.play_media({"query": a.play_web, "platform": "spotify", "where": "chrome"}))))
    if a.chat:
        check(f"Open {a.chat}'s chat and type (NOT sent)", lambda: ((lambda r: (r["ok"], r["summary"]))(app_driver.send_chat_message("WhatsApp", a.chat, "live check, please ignore", dry_run=True))))
    bad = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(bad)} of {len(results)} checks passed.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
