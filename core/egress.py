"""core/egress.py — the operating-mode contract (JARVIS V3, WP-007).

  cloud       (default) today's behaviour.
  local_only  nothing leaves this PC.

Local-only is enforced in layers, because no single layer sees everything (independent review, engineering/DECISIONS.md
ADR-009):

1. Features. Tools that need the internet (web search, weather, flights, e-mail, messaging, streaming, browsing) are
   refused where every tool call is dispatched (core/tool_runtime.invoke); a few code paths that use native network
   clients the next layer cannot see call require_network() themselves. The owner may permit named tools with the
   "local_only_allow_tools" setting.
2. A process-wide audit hook (backstop). It refuses DNS lookups and outgoing connections except to:
     - loopback ports this process is listening on itself (asyncio's internal socket pair, the app's own servers),
     - loopback ports on the allow-list (default: 11434, Ollama),
     - LAN addresses the owner named in "local_only_allow" ("192.168.1.20" or "192.168.1.20:8000").
   Other loopback ports are refused too: a proxy (Clash, Fiddler, a system proxy) or a gateway such as OmniRoute
   listens on this PC but forwards to the internet. The hook also refuses handing a web address to the browser or the
   shell (webbrowser.open, os.startfile) and starting child processes that would download or connect (pip install,
   curl, a URL argument).
3. Host-side grants. Specialists run in their own processes; their online permission is refused by the host
   (core/prime/runtime.py, desktop.py, projects.py, cli.py). Cloud voice does not start; the phone dashboard and JARVIS
   Anywhere do not start.

Known limits: native code that does its own networking without going through layer 1 is not seen by layer 2, and on
Windows asyncio connections to IP literals skip the audit events; see ADR-009.

The mode is the "ai_mode" setting. Missing settings file (fresh install) means cloud. An unreadable settings file, or
any value this module does not recognise (a typo, "hybrid" before the Phase 2 router), means local_only: the safe side.
"""
from __future__ import annotations

import collections
import ipaddress
import re
import sys
import threading

CLOUD, LOCAL_ONLY = "cloud", "local_only"
MODES = (CLOUD, LOCAL_ONLY)
DEFAULT_LOOPBACK_PORTS = frozenset({11434})                        # Ollama
# Registered TOOL names (not module names): tests/test_local_only_mode.py checks each one is a real registered tool.
NETWORK_TOOLS = frozenset({
    "web_search", "weather_report", "flight_finder", "youtube_video", "play_media", "game_updater", "send_message",
    "email_control", "compose_email", "send_email", "open_email", "search_email",
    "browser_control", "navigate_browser", "click_browser_element", "fill_browser_field", "inspect_page",
})
# URI schemes that stay on this PC; any other scheme handed to the browser or the shell (spotify:, whatsapp://, ...)
# makes another program reach the internet.
LOCAL_SCHEMES = frozenset({"file", "ms-settings", "shell", "ms-screenclip", "ms-actioncenter"})
_NETWORK_EVENTS = frozenset({"socket.getaddrinfo", "socket.connect", "socket.sendto", "socket.sendmsg",
                             "socket.gethostbyname", "socket.gethostbyname_ex"})
_HANDOFF_EVENTS = frozenset({"webbrowser.open", "os.startfile", "subprocess.Popen"})
_URL = re.compile(r"(?i)\b(?:https?|ftp|wss?)://([^/\s:'\"]+)|\bwww\.[a-z0-9-]+\.[a-z]")
_DOWNLOADERS = re.compile(r"(?i)(?:^|[\\/\s])(?:curl|wget|bitsadmin)(?:\.exe)?(?:\s|$)|invoke-webrequest|\biwr\b|"
                          r"invoke-restmethod|start-bitstransfer|downloadstring|downloadfile")

_lock = threading.Lock()
_mode: str | None = None
_allowed_ips: frozenset = frozenset()                 # LAN hosts allowed on any port
_allowed_endpoints: frozenset = frozenset()           # (ip, port) pairs, loopback included
_allowed_tools: frozenset = frozenset()
_hooked = False
blocked: collections.deque = collections.deque(maxlen=200)   # (event, target) of refused attempts, newest last


class EgressBlocked(ConnectionRefusedError):
    """A refused connection or hand-off. A ConnectionRefusedError, so HTTP libraries report a normal connection failure."""


# ── settings ─────────────────────────────────────────────────────────────────────────────────────────────────────
def _read_settings():
    """(settings dict, status): status is "ok", "missing" (fresh install) or "lost" (unreadable)."""
    try:
        from memory import config_manager as cfg
        from memory import safe_store
        data, source = safe_store.load(cfg.CONFIG_FILE, valid=lambda d: isinstance(d, dict),
                                       log=lambda m: print(f"[Config] {m}"))
    except Exception as e:
        print(f"[Egress] Settings could not be read ({type(e).__name__}): using local_only.")
        return {}, "lost"
    if source == "missing":
        return {}, "missing"
    if not isinstance(data, dict):
        return {}, "lost"
    return data, "ok"


def _load() -> None:
    global _mode, _allowed_ips, _allowed_endpoints, _allowed_tools
    data, status = _read_settings()
    if status == "lost":
        print("[Egress] The settings file is unreadable: using local_only (nothing leaves this PC).")
        value = LOCAL_ONLY
    else:
        raw = data.get("ai_mode")
        value = CLOUD if raw is None else str(raw).strip().lower()
        if value not in MODES:
            print(f"[Egress] Unrecognised ai_mode {raw!r}: using local_only (nothing leaves this PC).")
            value = LOCAL_ONLY
    ips, endpoints = set(), {("127.0.0.1", p) for p in DEFAULT_LOOPBACK_PORTS} | {("::1", p) for p in DEFAULT_LOOPBACK_PORTS}
    allow = data.get("local_only_allow") or []
    for entry in allow if isinstance(allow, list) else []:
        host, port = _split_entry(str(entry))
        if host is None:
            print(f"[Egress] local_only_allow entry {entry!r} ignored: use an IP address, optionally with :port.")
            continue
        if port is None:
            ips.add(host)
        else:
            endpoints.add((host, port))
    tools = data.get("local_only_allow_tools") or []
    _allowed_tools = frozenset(str(t) for t in tools) if isinstance(tools, list) else frozenset()
    _allowed_ips, _allowed_endpoints = frozenset(ips), frozenset(endpoints)
    _mode = value


def _split_entry(entry: str):
    """'192.168.1.20', '192.168.1.20:8000', '::1', '[::1]:8000' -> (ip, port or None); (None, None) if not an address."""
    e, port = entry.strip(), None
    m = re.fullmatch(r"\[([^\]]+)\](?::(\d{1,5}))?", e)
    if m:
        host, port = m.group(1), m.group(2)
    elif e.count(":") == 1:
        host, port = e.split(":")
    else:
        host = e
    try:
        ip = str(ipaddress.ip_address(host))
    except ValueError:
        return None, None
    p = _port(port) if port else None
    if port and p is None:
        return None, None
    return ip, p


def install() -> None:
    """Load the mode and add the audit hook once. Safe to call from every entry point."""
    global _hooked
    with _lock:
        if _mode is None:
            _load()
        if not _hooked:
            sys.addaudithook(_audit)
            _hooked = True


def mode() -> str:
    if _mode is None or not _hooked:
        install()
    return _mode


def blocks_cloud() -> bool:
    return mode() == LOCAL_ONLY


def set_mode(value: str, persist: bool = True) -> str:
    """Switch modes at run time. New connections follow at once; an open voice session ends at the next restart."""
    global _mode
    if value not in MODES:
        raise ValueError(f"ai_mode must be one of {MODES}")
    install()
    if persist:
        from memory.config_manager import save_pref
        save_pref("ai_mode", value)
    _mode = value
    return value


# ── layer 1: features ────────────────────────────────────────────────────────────────────────────────────────────
def tool_refusal(name: str) -> str | None:
    """The sentence to return instead of running a tool, or None when it may run."""
    if name in NETWORK_TOOLS and name not in _allowed_tools and blocks_cloud():
        return (f"Local-only mode is on, so I did not run {name}: it needs the internet. "
                "Switch ai_mode to cloud, or add it to local_only_allow_tools.")
    return None


def require_network(feature: str) -> None:
    """Call before code that uses a native network client the audit hook cannot see."""
    if blocks_cloud():
        blocked.append(("feature", feature))
        raise EgressBlocked(f"Local-only mode is on: {feature} needs the internet.")


# ── layer 2: the audit hook ──────────────────────────────────────────────────────────────────────────────────────
def _ip(host):
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "ignore")
    h = str(host).strip().strip("[]").split("%")[0].lower()
    if h == "localhost":
        return ipaddress.ip_address("127.0.0.1")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return None                                    # a name: only "localhost" is local without DNS
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped or ip


def _port(value):
    try:
        port = int(value)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _listening_here(port: int) -> bool:
    """Whether this process itself listens on the loopback port (asyncio's self-pipe pair, the app's own servers)."""
    try:
        import psutil
        proc = psutil.Process()
        conns = proc.net_connections(kind="inet") if hasattr(proc, "net_connections") else proc.connections(kind="inet")
        return any(c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port for c in conns)
    except Exception:
        return False


def allowed_destination(host, port) -> bool:
    if host is None:
        return True                                    # a passive lookup (bind address), not a destination
    ip = _ip(host)
    if ip is None:
        return False
    if ip.is_loopback:
        if port is None:
            return True                                # resolving a loopback name; the connect is checked with its port
        canonical = "127.0.0.1" if ip.version == 4 else "::1"
        return (canonical, port) in _allowed_endpoints or (str(ip), port) in _allowed_endpoints or _listening_here(port)
    return str(ip) in _allowed_ips or (str(ip), port) in _allowed_endpoints


def _handoff_target(event: str, args: tuple) -> str | None:
    """A web address or downloader handed to another program, or None when the hand-off stays on this PC."""
    if event in ("webbrowser.open", "os.startfile"):
        target = str(args[0]).strip() if args else ""
        scheme = re.match(r"^([A-Za-z][A-Za-z0-9+.-]+):", target)          # 2+ letters: "C:" is a drive, not a scheme
        if scheme and scheme.group(1).lower() not in LOCAL_SCHEMES:
            m = _URL.match(target)
            loopback = m and m.group(1) and _ip(m.group(1)) is not None and _ip(m.group(1)).is_loopback
            return None if loopback else target
        if target.lower().endswith((".url", ".website", ".webloc")):     # an internet shortcut opens its web address
            return target
        if re.match(r"(?i)^www\.[a-z0-9-]+\.", target):
            return target
        return None
    # subprocess.Popen: (executable, args, cwd, env)
    argv = args[1] if len(args) > 1 else args[0] if args else ""
    text = " ".join(str(a) for a in argv) if isinstance(argv, (list, tuple)) else str(argv)
    m = _URL.search(text)
    if m and not (m.group(1) and _ip(m.group(1)) is not None and _ip(m.group(1)).is_loopback):
        return text[:200]
    if _DOWNLOADERS.search(text) or (re.search(r"(?i)\bpip(?:3|\.exe)?\b", text) and re.search(r"(?i)\binstall\b", text)):
        return text[:200]
    return None


def _audit(event: str, args: tuple) -> None:
    if _mode != LOCAL_ONLY:
        return
    if event in _NETWORK_EVENTS:
        if event in ("socket.getaddrinfo",):
            host, port = (args[0] if args else None), _port(args[1] if len(args) > 1 else None)
        elif event in ("socket.gethostbyname", "socket.gethostbyname_ex"):
            host, port = (args[0] if args else None), None
        else:
            address = args[1] if len(args) > 1 else None
            if not isinstance(address, tuple) or not address:
                return                                 # AF_UNIX path: local by definition
            host, port = address[0], _port(address[1] if len(address) > 1 else None)
        if allowed_destination(host, port):
            return
        target = f"{host}:{port}" if port else str(host)
        blocked.append((event, target))
        raise EgressBlocked(f"Local-only mode: refused a network connection to {target}. "
                            "Switch ai_mode to cloud, or add the address to local_only_allow.")
    if event in _HANDOFF_EVENTS:
        target = _handoff_target(event, args)
        if target is None:
            return
        blocked.append((event, target))
        raise EgressBlocked(f"Local-only mode: refused to hand {target[:80]} to another program.")
