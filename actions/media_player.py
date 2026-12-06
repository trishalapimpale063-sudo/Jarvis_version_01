"""
actions/media_player.py — "play XYZ on Spotify / YouTube", done completely and VERIFIED.

The old behaviour: open Spotify, stop. Now one call does the whole job:

    find the exact song  →  open it where the user wants (Spotify app / Chrome / Edge …)
    →  make sure it is really playing  →  report what the player itself says is playing

Verification uses the player window's own title (Spotify shows "Artist - Song" only while playing;
the web player shows "Song • Artist"). If a step does not start playback the next fallback runs
(media key → vision click on the Play button). If it still cannot be confirmed, the result says so
honestly instead of claiming success.

"play A" followed later by "play B" are independent, complete jobs — just call the tool again.
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import threading
import time
import urllib.parse

import requests

_SYSTEM = platform.system()
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/124.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}
_SP_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]{2,3}/)?(track|album|playlist|artist|episode|show)/([A-Za-z0-9]{22})")
_SP_IDLE = {"spotify", "spotify free", "spotify premium", "spotify - web player", ""}
_BROWSERS = ("chrome", "msedge", "firefox", "brave", "opera")
_STOP = {"the", "a", "an", "feat", "ft", "official", "video", "audio", "lyrics", "song", "music", "by", "and", "of", "hd", "full"}


# ═════════════════════════════════════════════════════════════════════════════
#  Pure helpers (OS independent → unit-testable)
# ═════════════════════════════════════════════════════════════════════════════
def _tokset(s: str) -> set[str]:
    return {t for t in re.split(r"[^\w]+", (s or "").lower()) if len(t) > 1 and t not in _STOP}


def title_matches(actual: str, wanted: str, min_ratio: float = 0.5) -> bool:
    a, w = _tokset(actual), _tokset(wanted)
    if not w:
        return bool(a)
    return len(a & w) / len(w) >= min_ratio


def clean_spotify_title(raw: str) -> str:
    t = re.sub(r"\s+", " ", raw or "").strip()
    m = re.match(r"^(.*?) - (?:song|single|album|playlist|artist|EP)(?: and lyrics)? by (.*?)(?: \| Spotify)?$", t, re.I)
    if m:
        return f"{m.group(1)} — {m.group(2)}"
    return re.sub(r"\s*\|\s*Spotify$", "", t).strip()


def is_spotify_playing_title(title: str) -> bool:
    t = (title or "").strip()
    return t.lower() not in _SP_IDLE and any(sep in t for sep in (" - ", " – ", " • "))


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def parse_youtube_results(html: str) -> list[dict]:
    """[{'id','title','channel'}] from a YouTube results page (ytInitialData, with a regex fallback)."""
    out: list[dict] = []
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});\s*</script>", html or "", re.S)
    if m:
        try:
            for d in _walk(json.loads(m.group(1))):
                vr = d.get("videoRenderer")
                if isinstance(vr, dict) and vr.get("videoId") and not vr.get("upcomingEventData"):
                    runs = (vr.get("title") or {}).get("runs") or [{}]
                    chan = ((vr.get("ownerText") or {}).get("runs") or [{}])[0].get("text", "")
                    out.append({"id": vr["videoId"], "title": runs[0].get("text", ""), "channel": chan})
        except Exception:
            out = []
    if not out:
        for mm in re.finditer(r'"videoId":"([A-Za-z0-9_-]{11})".{0,400}?"title":\{"runs":\[\{"text":"(.*?)"', html or "", re.S):
            out.append({"id": mm.group(1), "title": mm.group(2), "channel": ""})
    seen, uniq = set(), []
    for v in out:
        if v["id"] not in seen:
            seen.add(v["id"])
            uniq.append(v)
    return uniq


def _search_urls(query: str, limit: int = 10) -> list[dict]:
    """[{'url','title'}] from the web: DuckDuckGo library → DuckDuckGo HTML → Bing."""
    res: list[dict] = []
    try:
        from core import egress
        egress.require_network("DuckDuckGo search")    # native client: the audit hook cannot see it
        try:
            from ddgs import DDGS                      # type: ignore
        except ImportError:
            from duckduckgo_search import DDGS          # type: ignore
        with DDGS() as d:
            for r in d.text(query, max_results=limit):
                res.append({"url": r.get("href") or r.get("url") or "", "title": r.get("title", "")})
    except Exception as e:
        print(f"[media] ddgs search failed: {type(e).__name__}")
    if res:
        return res
    try:
        r = requests.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=_UA, timeout=10)
        for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
            href = m.group(1)
            if "uddg=" in href:
                href = urllib.parse.unquote(href.split("uddg=")[1].split("&")[0])
            res.append({"url": href, "title": re.sub(r"<[^>]+>", "", m.group(2))})
    except Exception as e:
        print(f"[media] duckduckgo html failed: {type(e).__name__}")
    if res:
        return res
    try:
        r = requests.get("https://www.bing.com/search", params={"q": query}, headers=_UA, timeout=10)
        for m in re.finditer(r'<li class="b_algo".*?<a href="(https?://[^"]+)"[^>]*>(.*?)</a>', r.text, re.S):
            res.append({"url": m.group(1), "title": re.sub(r"<[^>]+>", "", m.group(2))})
    except Exception as e:
        print(f"[media] bing failed: {type(e).__name__}")
    return res


def resolve_spotify(query: str, kind: str = "auto") -> dict | None:
    kinds = ["track", "playlist", "album", "artist"] if kind in ("auto", "", None) else [kind]
    for k in kinds:
        for r in _search_urls(f"site:open.spotify.com/{k} {query}", 10):
            m = _SP_RE.search(r.get("url", ""))
            if m and m.group(1) == k:
                return {"kind": k, "id": m.group(2), "url": f"https://open.spotify.com/{k}/{m.group(2)}",
                        "uri": f"spotify:{k}:{m.group(2)}", "title": clean_spotify_title(r.get("title", "")) or query}
    return None


def resolve_youtube(query: str) -> dict | None:
    try:
        r = requests.get("https://www.youtube.com/results", params={"search_query": query, "sp": "EgIQAQ%3D%3D"},
                         headers={**_UA, "Cookie": "CONSENT=YES+1; SOCS=CAI"}, timeout=12)
        vids = parse_youtube_results(r.text)
        if vids:
            v = vids[0]
            return {"id": v["id"], "url": f"https://www.youtube.com/watch?v={v['id']}",
                    "title": v["title"] or query, "channel": v.get("channel", "")}
    except Exception as e:
        print(f"[media] youtube scrape failed: {type(e).__name__}: {e}")
    for r in _search_urls(f"site:youtube.com/watch {query}", 8):
        m = re.search(r"youtube\.com/watch\?v=([A-Za-z0-9_-]{11})", r.get("url", ""))
        if m:
            return {"id": m.group(1), "url": f"https://www.youtube.com/watch?v={m.group(1)}",
                    "title": re.sub(r"\s*-\s*YouTube$", "", r.get("title", "")) or query, "channel": ""}
    return None


# ═════════════════════════════════════════════════════════════════════════════
#  Windows helpers
# ═════════════════════════════════════════════════════════════════════════════
def _log(player, msg: str) -> None:
    print(f"[media] {msg}")
    if player is not None and hasattr(player, "write_log"):
        try:
            player.write_log(f"SYS: {msg}")
        except Exception:
            pass


def _windows(visible_only: bool = False):
    try:
        from core import computer_observer as co
        return co.list_windows(visible_only=visible_only, skip_system=False)
    except Exception:
        return []


def _spotify_window() -> tuple[str, bool, int]:
    """(title, is_playing, hwnd) of the Spotify desktop window; ('', False, 0) when it is not running.
    (Store installs also keep a hidden helper window of class 'SpotifyLauncher', which the class check skips.)"""
    for w in _windows():
        if "spotify" in (w.process_name or "").lower() and (w.title or "").strip() and w.class_name == "Chrome_WidgetWin_1":
            return w.title.strip(), is_spotify_playing_title(w.title), w.hwnd
    return "", False, 0


def _sessions() -> list[dict]:
    try:
        from core import winrt_bridge
        return winrt_bridge.media_sessions()
    except Exception:
        return []


def _session_confirms(want: str, app_hint: str = "") -> bool:
    """Windows' own media session says this title is playing right now."""
    for s in _sessions():
        if s.get("status") != "Playing":
            continue
        if app_hint and app_hint not in str(s.get("app", "")).lower():
            continue
        if title_matches(f"{s.get('title', '')} {s.get('artist', '')}", want):
            return True
    return False


def _press_play_locally(hwnd: int, want: str) -> str:
    """Start playback by looking at the window on this PC: the green Play button, else the song's row."""
    from core import app_driver, inputs
    from core import screen_reader as sr
    if not hwnd or not app_driver.front(hwnd):
        return ""
    time.sleep(0.3)
    view = sr.perceive(hwnd, with_controls=False)
    button = sr.find_green_play_button(view)
    if button is not None:
        inputs.click(button.x, button.y)
        return "clicked the green Play button"
    name = re.split(r"\s+[—–-]\s+", want)[0].strip() or want
    row = sr.find_text(view, name, region=view.region(0.12, 0.12, 1.0, 1.0), min_score=0.72)
    if row is not None:
        inputs.click(row.x, row.y, clicks=2)
        return f"double-clicked '{row.label}'"
    return ""


def _browser_titles(contains: str) -> list[tuple[str, int]]:
    out = []
    for w in _windows(visible_only=True):
        if any(b in (w.process_name or "").lower() for b in _BROWSERS) and contains.lower() in (w.title or "").lower():
            out.append((w.title, w.hwnd))
    return out


def _open_uri(uri: str) -> None:
    if _SYSTEM == "Windows":
        os.startfile(uri)                               # type: ignore[attr-defined]
    elif _SYSTEM == "Darwin":
        subprocess.Popen(["open", uri])
    else:
        subprocess.Popen(["xdg-open", uri])


def _spotify_app_installed() -> bool:
    if _SYSTEM == "Windows":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "spotify"):
                return True
        except Exception:
            pass
        try:
            from core import app_index
            return any(e.name.lower().startswith("spotify") and not e.pwa for _s, e in app_index.INDEX.find("spotify", 3))
        except Exception:
            return False
    return bool(__import__("shutil").which("spotify"))


def _press(key: str) -> None:
    from core import inputs
    inputs.press(key)


def _click_play(description: str, hwnd_query: str, hwnd: int = 0) -> str:
    """Vision fallback: find the Play button on screen and click it. `hwnd` pins the EXACT window (so the Chrome
    tab is never confused with the Spotify desktop app, or vice-versa)."""
    from core import inputs, vision
    if not (hwnd and inputs.focus_hwnd(hwnd)):
        inputs.focus_window(hwnd_query)
    time.sleep(0.8)
    shot = vision.capture("active", max_edge=1800)
    hit = vision.locate(shot, description)
    if not hit:
        return "I could not see a Play button on the screen."
    inputs.click(hit["x"], hit["y"])
    return f"clicked '{hit['label']}'"


# ═════════════════════════════════════════════════════════════════════════════
#  Spotify
# ═════════════════════════════════════════════════════════════════════════════
def _play_spotify_app(query: str, res: dict | None, player) -> str:
    want = (res or {}).get("title") or query
    uri = res["uri"] if res else "spotify:search:" + urllib.parse.quote(query)
    _, _, hwnd0 = _spotify_window()
    _log(player, f"Spotify app → {uri}")
    try:
        _open_uri(uri)
    except Exception as e:
        return f"Could not open the Spotify app ({e})."
    if _SYSTEM != "Windows":
        return f"Opened '{want}' in the Spotify app. (I cannot verify playback on this OS.)"

    def _confirmed(wait: float) -> str:
        end = time.time() + wait
        while True:
            t, p, _hw = _spotify_window()
            if p and title_matches(t, want):
                return t
            if time.time() >= end:
                return ""
            time.sleep(0.5)

    deadline = time.time() + (5 if hwnd0 else 25)         # a cold start of Spotify takes a while
    hwnd = hwnd0
    while time.time() < deadline and not hwnd:
        _t, _p, hwnd = _spotify_window()
        time.sleep(0.4)
    if not hwnd:
        return f"I asked Windows to open '{want}' in Spotify, but no Spotify window appeared. Tell the user honestly."
    time.sleep(2.5 if hwnd0 else 5.0)                     # the page has to render before its Play button exists

    how = ""
    for attempt in range(3):
        done = _confirmed(1.5)
        if done:
            return f"Now playing on Spotify: {done}. (Confirmed from the Spotify window title.)"
        try:
            how = _press_play_locally(_spotify_window()[2], want)
        except Exception as e:
            print(f"[media] local play failed: {type(e).__name__}: {e}")
            how = ""
        if how:
            _log(player, f"Spotify: {how}")
        elif attempt:
            _log(player, "Using the vision model to find Play")
            try:
                how = _click_play(f'the large green round Play button that plays "{want}" (on the track page next to its title, '
                                  'or on the Top result card) — NOT the small play/pause control in the bottom bar', "Spotify",
                                  hwnd=_spotify_window()[2])
            except Exception as e:
                how = f"screen click failed ({type(e).__name__}: {e})"
        done = _confirmed(6.0)
        if done:
            return f"Now playing on Spotify: {done}. ({how or 'Started'}; confirmed from the Spotify window title.)"
    title, playing, _h = _spotify_window()
    if not playing:
        _log(player, "Pressing the media Play key as a last resort")
        try:
            _press("playpause")
        except Exception as e:
            print(f"[media] media key failed: {e}")
        done = _confirmed(5.0)
        if done:
            return f"Now playing on Spotify: {done}. (Started with the media key; confirmed from the window title.)"
        title, playing, _h = _spotify_window()
    return (f"I opened '{want}' in the Spotify app but could NOT confirm that it is playing "
            f"(Spotify window says: '{title or 'not visible'}'; last step: {how or 'no Play control found'}). Tell the user honestly.")


def _play_spotify_web(query: str, res: dict | None, browser: str, player) -> str:
    from core import app_index
    want = (res or {}).get("title") or query
    url = res["url"] if res else "https://open.spotify.com/search/" + urllib.parse.quote(query)
    ok, used = app_index.open_url(url, browser)
    if not ok:
        return "I could not open the browser."
    _log(player, f"Spotify web in {used} → {url}")
    if _SYSTEM != "Windows":
        return f"Opened '{want}' on Spotify web in {used}. (I cannot verify playback on this OS.)"
    t_end = time.time() + 25
    while time.time() < t_end and not _browser_titles("spotify"):
        time.sleep(0.8)
    if not _browser_titles("spotify"):
        return f"I opened Spotify web in {used} but the page did not appear."
    time.sleep(3.0)                                                 # let the web player render
    for attempt in range(3):
        titles = _browser_titles(" • ")
        if any(t.lower().find("spotify") == -1 and title_matches(t, want) for t, _h in titles):
            break
        tab = (_browser_titles("spotify") or [("", 0)])[0][1]
        how = ""
        try:
            how = _press_play_locally(tab, want)
        except Exception as e:
            print(f"[media] local play failed: {type(e).__name__}: {e}")
        if not how and attempt:
            try:
                how = _click_play(f'the large green round Play button that plays "{want}" (next to the track title, or on the Top result card)', "Spotify", hwnd=tab)
            except Exception as e:
                how = f"screen click failed ({type(e).__name__})"
        _log(player, f"web player: {how or 'Play button not visible yet'}")
        time.sleep(3.0)
    t_end = time.time() + 8
    while time.time() < t_end:
        for t, _h in _browser_titles(" • "):
            if "| spotify" not in t.lower() and title_matches(t, want):
                return f"Now playing on Spotify web ({used}): {t}. (Confirmed from the browser tab title.)"
        time.sleep(0.7)
    low = " ".join(t for t, _h in _browser_titles("spotify")).lower()
    try:
        from core import screen_reader as sr
        tabs = _browser_titles("spotify")
        if tabs:
            low += " " + sr.perceive(tabs[0][1], with_controls=False).text(4000).lower()
    except Exception:
        pass
    if "log in" in low or "login" in low:
        return f"Spotify web in {used} is asking you to log in — log in once and I will play it."
    return (f"I opened '{want}' on Spotify web in {used} and pressed Play, but I could NOT confirm playback "
            f"(tab titles: {[t for t, _h in _browser_titles('spotify')][:2]}). Tell the user honestly.")


def _play_spotify(query: str, kind: str, where: str, player) -> str:
    res = resolve_spotify(query, kind)
    _log(player, f"resolved '{query}' → {res['title'] + ' (' + res['kind'] + ')' if res else 'no exact match, using search'}")
    web_browsers = {"chrome", "edge", "firefox", "brave", "opera", "browser", "web"}
    if where in web_browsers:
        return _play_spotify_web(query, res, "auto" if where in ("browser", "web") else where, player)
    if _spotify_app_installed():
        return _play_spotify_app(query, res, player)
    if where == "app":
        return "The Spotify desktop app is not installed on this PC. Offer to play it on Spotify web in Chrome instead."
    _log(player, "Spotify app not installed — using Spotify web")
    return _play_spotify_web(query, res, "auto", player)


# ═════════════════════════════════════════════════════════════════════════════
#  YouTube
# ═════════════════════════════════════════════════════════════════════════════
def _play_youtube(query: str, where: str, player) -> str:
    from core import app_index
    from memory import config_manager as cfg
    res = resolve_youtube(query)
    if not res:
        url, want = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(query), query
    else:
        url, want = res["url"], res["title"]
    _log(player, f"YouTube → {want}")
    browser = "auto" if where in ("", "auto", "browser", "web", "app") else where
    opened_in = ""
    if where in ("app", "auto", "") and _SYSTEM == "Windows":
        for _s, e in app_index.INDEX.find("youtube", 3):
            if e.pwa and e.name.lower() == "youtube":
                b = "edge" if "msedge" in e.exe else "chrome"
                path = app_index.find_browser(b)
                if path:
                    try:
                        subprocess.Popen([path, f"--app={url}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        opened_in = "the YouTube app"
                    except Exception as ex:
                        print(f"[media] PWA launch failed: {ex}")
                break
    if not opened_in:
        ok, used = app_index.open_url(url, browser if browser != "auto" else cfg.get_preferred_browser())
        if not ok:
            return "I could not open a browser for YouTube."
        opened_in = used
    if _SYSTEM != "Windows":
        return f"Opened '{want}' on YouTube in {opened_in}. (I cannot verify playback on this OS.)"
    t_end = time.time() + 18
    while time.time() < t_end:
        for w in _windows(visible_only=True):
            t = w.title or ""
            if "youtube" in t.lower() and (title_matches(t, want) or not res):
                suffix = f" — {res['channel']}" if res and res.get("channel") else ""
                if not res:
                    return f"Opened YouTube search results for '{query}' in {opened_in}. The user can pick a video."
                time.sleep(2.5)
                sessions = _sessions()
                if not sessions:                         # Windows reports no media state here, so judge by the window
                    return f"Now playing on YouTube in {opened_in}: {want}{suffix}. (The window is open on that video.)"
                if _session_confirms(want):
                    return f"Now playing on YouTube in {opened_in}: {want}{suffix}. (Confirmed by Windows' media controls.)"
                try:
                    from core import app_driver, inputs
                    if app_driver.front(w.hwnd):
                        inputs.press("k")                # YouTube's play shortcut, for when autoplay was blocked
                        time.sleep(2.0)
                        if _session_confirms(want):
                            return f"Now playing on YouTube in {opened_in}: {want}{suffix}. (Pressed Play; confirmed by Windows' media controls.)"
                except Exception as e:
                    print(f"[media] youtube play key failed: {type(e).__name__}: {e}")
                return f"I opened '{want}' on YouTube in {opened_in}, but could NOT confirm that it started playing. Tell the user honestly."
        time.sleep(0.8)
    return f"I opened '{want}' on YouTube in {opened_in}, but the window did not show that video within 18 seconds. Tell the user honestly."


# ═════════════════════════════════════════════════════════════════════════════
#  Transport controls + tool entry point
# ═════════════════════════════════════════════════════════════════════════════
_QUEUE: list[dict] = []
_QUEUE_LOCK = threading.Lock()
_queue_running = False
_user_paused = False
_LAST_PLAY: dict = {"platform": "", "where": "", "t": 0.0}


def _current_session() -> dict | None:
    # Store Spotify reports a blank title to Windows, so its own window title is the reliable source.
    if _LAST_PLAY.get("platform") == "spotify" and _LAST_PLAY.get("where") in ("app", "auto", ""):
        title, playing, hwnd = _spotify_window()
        if hwnd:
            return {"app": "spotify", "title": title if playing else "", "artist": "", "status": "Playing" if playing else "Paused", "pos": 0, "end": 0}
    sessions = _sessions()
    return next((s for s in sessions if s.get("status") == "Playing"), None) or (sessions[0] if sessions else None)


def _queue_worker(player) -> None:
    """Waits for the current song to finish, then plays the next one the user asked for."""
    global _queue_running
    try:
        while True:
            with _QUEUE_LOCK:
                if not _QUEUE:
                    return
            cur = _current_session()
            base = str((cur or {}).get("title", ""))
            idle_since = 0.0
            while True:
                time.sleep(4.0)
                with _QUEUE_LOCK:
                    if not _QUEUE:
                        return
                cur = _current_session()
                title, status = str((cur or {}).get("title", "")), str((cur or {}).get("status", ""))
                pos, end = float((cur or {}).get("pos") or 0), float((cur or {}).get("end") or 0)
                if status == "Playing":
                    idle_since = 0.0
                    if base and title and title != base:
                        break                                 # autoplay moved on: the song is over
                    if not base:
                        base = title
                    if end > 0 and 0 <= end - pos <= 5:
                        time.sleep(max(0.0, end - pos))
                        break
                elif not _user_paused:
                    idle_since = idle_since or time.time()
                    if time.time() - idle_since >= 14 or (end > 0 and end - pos <= 3):
                        break                                 # it stopped by itself
            with _QUEUE_LOCK:
                if not _QUEUE:
                    return
                item = _QUEUE.pop(0)
            _log(player, f"Up next: {item['query']}")
            print(f"[media] queue → {_dispatch_play(item['query'], item['platform'], item['where'], item['kind'], player)[:120]}")
    finally:
        with _QUEUE_LOCK:
            _queue_running = False


def _enqueue(query: str, platform_name: str, where: str, kind: str, player) -> str:
    global _queue_running
    with _QUEUE_LOCK:
        _QUEUE.append({"query": query, "platform": platform_name, "where": where, "kind": kind})
        pos = len(_QUEUE)
        start = not _queue_running
        _queue_running = True
    if start:
        threading.Thread(target=_queue_worker, args=(player,), daemon=True, name="MediaQueue").start()
    return f"Queued '{query}' (number {pos} in line). It will start by itself when the current song ends."


def _dispatch_play(query: str, plat: str, where: str, kind: str, player) -> str:
    _LAST_PLAY.update(platform=plat, where=where, t=time.time())
    return _play_youtube(query, where, player) if plat == "youtube" else _play_spotify(query, kind, where, player)


def _transport(action: str) -> str:
    global _user_paused
    keys = {"pause": "playpause", "resume": "playpause", "next": "nexttrack", "previous": "prevtrack", "stop": "playpause"}
    if action in ("pause", "stop"):
        _user_paused = True
    elif action in ("resume", "next", "previous"):
        _user_paused = False
    if action == "stop":
        with _QUEUE_LOCK:
            _QUEUE.clear()
    title, playing, _h = _spotify_window()
    if action in ("pause", "stop") and title and not playing:
        return "Spotify is already paused."
    if action == "resume" and playing:
        return f"Already playing: {title}"
    try:
        _press(keys[action])
    except Exception as e:
        return f"Could not send the media key: {e}"
    time.sleep(1.2)
    t2, p2, _h = _spotify_window()
    return f"Sent '{action}'." + (f" Spotify now shows: {t2}" if t2 else "")


def play_media(parameters=None, response=None, player=None, session_memory=None) -> str:
    global _user_paused
    p = parameters or {}
    action = str(p.get("action") or "play").lower().strip()
    if action in ("pause", "resume", "next", "previous", "stop"):
        return _transport(action)
    query = str(p.get("query") or "").strip()
    if not query:
        return "Tell me what to play (a song, artist, playlist or video)."
    recent = _LAST_PLAY if time.time() - float(_LAST_PLAY.get("t") or 0) < 6 * 3600 else {}
    plat = str(p.get("platform") or "").lower().strip()
    if plat not in ("spotify", "youtube"):
        if re.search(r"\b(youtube|video|trailer|vlog)\b", query, re.I):
            plat = "youtube"
        else:
            plat = str(recent.get("platform") or "spotify")
    where = str(p.get("where") or "").lower().strip()
    if where in ("", "auto"):                      # "play ABC" right after "play XYZ on Spotify on Chrome" stays on Chrome
        where = str(recent.get("where") or "auto") if recent.get("platform") == plat else "auto"
    kind = str(p.get("kind") or "auto").lower().strip()
    then = str(p.get("then") or "").strip()
    if str(p.get("when") or "now").lower().strip() in ("after_current", "after", "next", "queue", "later"):
        return _enqueue(query, plat, where, kind, player)
    _user_paused = False
    try:
        result = _dispatch_play(query, plat, where, kind, player)
        if then:
            result += " " + _enqueue(then, plat, where, "auto", player)
        return result
    except Exception as e:
        print(f"[media] error: {type(e).__name__}: {e}")
        return f"Playing '{query}' failed: {type(e).__name__}: {e}"


TOOL = {
    "name": "play_media",
    "description": (
        "Plays music or a video and CONFIRMS it is playing — the WHOLE job in one call: finds the exact song, opens it "
        "where the user wants, presses play and verifies from the player window. Use for EVERY 'play X on Spotify / "
        "YouTube' request, also 'play X on Spotify on Chrome'. platform: spotify (default) | youtube. where: app | chrome | "
        "edge | firefox | browser (default: Spotify desktop app if installed, else browser). One call per song: for a "
        "second request ('now play Y') simply call it again. Also controls playback: action = pause | resume | next | "
        "previous | stop. NEVER do this with open_app plus typing. Report the result honestly: say 'playing' only if the "
        "result says Now playing."),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {"type": "STRING", "description": "Song / artist / playlist / video to play, as the user said it (e.g. 'Believer Imagine Dragons')."},
            "platform": {"type": "STRING", "description": "spotify or youtube (default spotify)."},
            "where": {"type": "STRING", "description": "app | chrome | edge | firefox | browser | auto. 'on chrome' → chrome."},
            "kind": {"type": "STRING", "description": "track | playlist | album | artist | auto (default auto, Spotify only)."},
            "action": {"type": "STRING", "description": "play (default) | pause | resume | next | previous | stop."},
            "when": {"type": "STRING", "description": "now (default) | after_current: queue this to start by itself when the current song ends ('after this song play X')."},
            "then": {"type": "STRING", "description": "A second song to play automatically after this one, when one sentence asks for both ('play X and after this play Y')."},
        },
        "required": [],
    },
    "handler": play_media,
}
