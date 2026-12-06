import platform as _platform
import subprocess as _subprocess

# ── Nuclear: force CREATE_NO_WINDOW on EVERY subprocess call on Windows ───────
# This patches Popen itself, so no per-file flag is needed anywhere.
if _platform.system() == "Windows":
    _OrigPopen = _subprocess.Popen

    class _Popen(_OrigPopen):
        def __init__(self, args, **kw):
            kw["creationflags"] = kw.get("creationflags", 0) | _subprocess.CREATE_NO_WINDOW
            kw.pop("startupinfo", None)   # drop any stale/shared STARTUPINFO
            super().__init__(args, **                       kw)

    _subprocess.Popen = _Popen

# ─────────────────────────────────────────────────────────────────────────────

# ── Console encoding ─────────────────────────────────────────────────────────
# Status lines in this app carry emoji and arrows ("📤 file_controller → Moved:
# a.txt → Documents/"). On a non-UTF-8 console — cp1254 on a Turkish Windows,
# cp1251 on a Russian one, cp932 on a Japanese one — printing one of those
# raises UnicodeEncodeError, and because the print sits after the tool's own
# try/except, the exception escapes into the receive loop and takes the session
# down. The assistant dies on a log line.
#
# Reconfiguring costs nothing and makes the app start the same way in every
# locale. `errors="replace"` is the belt and braces — a console that genuinely
# cannot render a glyph shows a box instead of killing the process.
import sys as _sys
for _stream in (_sys.stdout, _sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import asyncio
import re
from functools import partial
import threading
import time
import json
import sys
import traceback
from datetime import datetime
from pathlib import Path

import sounddevice as sd
import numpy as np
from google import genai
from google.genai import types
from ui import JarvisUI
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
    save_session_summary, pop_last_session,
    search_memory, set_trim_notifier,
)

# The file-backed tools (open_app, web_search, browser_control, …) are no longer
# imported or declared here — they self-describe via a TOOL dict in their own
# actions/*.py file and are auto-discovered by core.action_loader at startup.
# Only tools that are tied to live-session state stay inline in this file
# (screen_process, close_camera, save_memory, manage_monitor, shutdown_jarvis,
# system_status).
from actions.screen_processor  import _capture_camera, _capture_screen
from actions.system_monitor    import SystemMonitor, get_system_status
from actions.proactive         import ProactiveEngine
from actions.background_monitor import (
    add_monitor, remove_monitor, list_monitors, check_all as monitor_check_all,
)
from actions.web_search        import _news as _fetch_news_sync
from memory.config_manager     import (
    get_brief_enabled, get_voice, get_wake_word_enabled, save_wake_word_enabled,    get_input_device, get_output_device, get_speak_answers, get_pref,
)
from core.plugin_loader        import discover_plugins
from core                      import undo as undo_stack
from core                      import confirm as confirm_gate
from core                      import voice_gate as _voice_gate
from core.output_meter         import OutputMeter as _OutputMeter
from core                      import audio_devices
from core.action_loader        import discover_actions
from core.wake_word            import (
    WakeWordDetector, is_ready as wake_is_ready, install_and_download as wake_install,
)
from core.voice_metrics        import VoiceMetricsTracker
from core.connection_manager   import ConnectionManager, ConnectionState, DisconnectReason
import os as _os_env
from core                      import llm_router, emotion as _emotion
from core.tool_bus             import BUS as _BUS
from core.tool_result          import Status as _ToolStatus, classify as _classify_tool_text
from core.voice_state          import VoiceStateMachine as _VoiceStateMachine, VoiceState as _VoiceState
from core.brain                import Brain as _Brain
from core                      import app_index as _app_index
from core                      import file_index as _file_index

# How long the assistant stays awake with no user speech before it auto-sleeps
# again (wake-word mode only).
WAKE_SLEEP_TIMEOUT = 120.0   # seconds (2 minutes)

def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent

BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"


def _resolve_live_model() -> str:
    """Live model id. Override with env JARVIS_LIVE_MODEL or "live_model" in
    config/api_keys.json. Google retires gemini-3.1-flash-live-preview on
    2026-11-17 (successor: gemini-3.8-live), so from that date the default
    moves to the successor automatically."""
    import os as _os
    name = (_os.environ.get("JARVIS_LIVE_MODEL") or "").strip()
    if not name:
        try:
            name = str(json.loads(API_CONFIG_PATH.read_text(encoding="utf-8")).get("live_model") or "").strip()
        except Exception:
            name = ""
    if not name:
        from datetime import date as _date
        name = "gemini-3.8-live" if _date.today() >= _date(2026, 11, 17) else "gemini-3.1-flash-live-preview"
    return name if name.startswith("models/") else f"models/{name}"


LIVE_MODEL          = _resolve_live_model()
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000 
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 512

# RMS below which 16-bit PCM is treated as room silence; above _LEVEL_FULL it
# reads as a full-height waveform. Tuned so ordinary speech lands mid-range and
# the bars still move for a quiet talker — language- and device-independent.
_LEVEL_FLOOR = 60.0
_LEVEL_FULL  = 2600.0


def _pcm_level(samples) -> float:
    """Map a block of int16 PCM samples to a 0.0–1.0 loudness level for the HUD
    waveform. Returns 0.0 on empty/invalid input so it can never raise."""
    try:
        x = np.asarray(samples, dtype=np.float32)
        if x.size == 0:
            return 0.0
        rms = float(np.sqrt(np.mean(x * x)))
    except Exception:
        return 0.0
    if rms <= _LEVEL_FLOOR:
        return 0.0
    return min(1.0, (rms - _LEVEL_FLOOR) / (_LEVEL_FULL - _LEVEL_FLOOR))


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


# Per-tool wall-clock limits (seconds). Long-running agents get more room.
_DEFAULT_TOOL_TIMEOUT = 120.0
_TOOL_TIMEOUTS = {
    "task_executor": 600.0, "dev_agent": 600.0, "code_helper": 300.0, "file_processor": 300.0,
    "flight_finder": 240.0, "game_updater": 600.0, "screen_process": 90.0, "system_status": 30.0,
    "ui_task": 300.0, "play_media": 150.0, "search_files": 150.0, "open_found_file": 40.0, "answer_question": 240.0,
    "desktop_skill": 300.0,
}


_QUESTION_WORDS = re.compile(r"\b(what|why|how|when|where|who|which|explain|answer|solve|tell me|define|meaning|difference|"
                             r"kya|kyu|kyun|kaise|kab|kaun|kitna|batao|samjhao)\b", re.I)


def _parse_seconds(v):
    """Gemini's GoAway carries time_left as '50s' / a timedelta / a number. -> float seconds or None."""
    if v is None:
        return None
    try:
        if hasattr(v, "total_seconds"):
            return float(v.total_seconds())
        if isinstance(v, (int, float)):
            return float(v)
        m = re.match(r"^\s*([0-9.]+)\s*s?\s*$", str(v))
        return float(m.group(1)) if m else None
    except Exception:
        return None


def _tune_ws_kwargs(client) -> None:
    """Websocket keepalive + buffer. If the app is slow to read, `websockets` PAUSES reading once 16 messages are
    queued — pongs then go unread and the link is dropped as a 'keepalive ping timeout'. A deep queue, plus a
    patient ping timeout, keeps the connection alive through slow moments."""
    try:
        import inspect
        from google.genai import live as _live
        kw = client._api_client._websocket_ssl_ctx
        if not isinstance(kw, dict):
            return
        try:
            params = inspect.signature(_live.ws_connect).parameters
            any_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except Exception:
            params, any_kw = {}, False
        for name, value in (("ping_interval", 20), ("ping_timeout", 60), ("max_queue", 2048)):
            if name in params or any_kw:
                kw[name] = value
    except Exception:
        pass


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are JARVIS, Tony Stark's AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )

_CTRL_RE = re.compile(r"<ctrl\d+>", re.IGNORECASE)

def _clean_transcript(text: str) -> str:    
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)
    return text.strip()

_MIC_MUTE_COMMAND = re.compile(
    r"(?:(?:hey )?jarvis )?(?:please )?"
    r"(?:mute(?: yourself| me| (?:(?:the|your) )?(?:mic|microphone))?|stop listening(?: to me)?|"
    r"stop hearing(?: me)?|go to sleep|sleep now|don'?t listen(?: to me)?|be quiet)"
    r"(?: please)?(?: jarvis)?"
)


def _is_microphone_mute_command(text: str) -> bool:
    words = re.findall(r"[\w']+", text.casefold().replace("\u2019", "'"))
    return _MIC_MUTE_COMMAND.fullmatch(" ".join(words)) is not None


TOOL_DECLARATIONS = [
    # ── Inline tools ─────────────────────────────────────────────────────────
    # These stay here (rather than in an actions/*.py TOOL dict) because their
    # handling is woven into live-session state — vision capture/injection,
    # camera stream, memory writes, the monitor engine, and shutdown. All other
    # tools live in their own action file and are auto-discovered by
    # core.action_loader (see JarvisLive.__init__).
    {
        "name": "consult_specialists",
        "description": "Use for an academic, financial, business, engineering, research, design, strategy, data analysis, defensive security or workflow question. JARVIS selects specialists from this turn's microphone transcript. Read the returned answer to the user.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
    {
        "name": "system_status",
        "description": (
            "Returns real-time system metrics: CPU usage, RAM, GPU load, CPU temperature, "
            "uptime, and process count. Use when the user asks about computer performance, "
            "temperature, memory, or resource usage."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Looks at the user's screen (or webcam) and returns a detailed WRITTEN reading of what is visible, including the "
            "on-screen text. MUST be called whenever the user asks what is on screen, what you see, to look at / read / "
            "check their screen or camera. You have NO visual ability without this tool, so never claim to see anything "
            "without calling it. Answer ONLY from the reading it returns; if it says something is unreadable, say so. "
            "For 'answer the question on my screen' use answer_question instead. Camera: the live view closes by itself afterwards."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "close_camera",
        "description": (
            "Closes the live camera view shown on screen. "
            "Call when the user says (in ANY language): close camera, stop camera, "
            "turn off camera, that's creepy, etc."
        ),
        "parameters": {"type": "OBJECT", "properties": {}, "required": []}
    },
    {
        "name": "manage_monitor",
        "description": (
            "Add, remove, or list background monitoring topics. "
            "JARVIS checks these topics once a day and alerts the user when there is a new development. "
            "Use 'add' when the user says 'monitor X', 'track X', 'follow X'. "
            "Use 'remove' when the user says 'stop monitoring X'. "
            "Use 'list' when the user asks what is being monitored. "
            "Do NOT add crypto, financial, or trading topics."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type":        "STRING",
                    "description": "add | remove | list",
                },
                "topic": {
                    "type":        "STRING",
                    "description": "Topic to monitor or stop monitoring (e.g. 'space exploration', 'AI news')",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "shutdown_jarvis",
        "description": (
            "Shuts down the assistant completely. "
            "Call this when the user expresses intent to end the conversation, "
            "close the assistant, say goodbye, or stop Jarvis. "
            "The user can say this in ANY language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering: "
            "name, age, city, job, preferences, hobbies, relationships, projects, or future plans. "
            "Do NOT call for: weather, reminders, searches, or one-time commands. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — name, age, birthday, city, job, language, nationality | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key (e.g. name, favorite_food, sister_name)"},
                "value": {"type": "STRING", "description": "Concise value in English (e.g. Fatih, pizza, older sister)"},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "recall_memory",
        "description": (
            "Look up a fact you have stored about the user but which is NOT in "
            "the memory block of your system prompt. "
            "The prompt lists the keys it did not have room for under "
            "'[ALSO REMEMBERED]' — if the user asks about anything named there, "
            "call this FIRST. "
            "Also call it before saying you do not know something personal, and "
            "when the user asks what you remember about them (leave query empty "
            "for everything). "
            "This is a local file search: it is instant and costs nothing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": (
                        "Keyword to search for — a name, a topic, a category "
                        "(e.g. 'ayse', 'coffee', 'projects'). "
                        "Leave empty to list everything stored."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "undo",
        "description": (
            "Reverse the last change YOU made to this computer — a file you "
            "moved, renamed, created or wrote, or a setting you changed such as "
            "volume, brightness, dark mode or WiFi. "
            "Call this whenever the user says undo, revert, take it back, put it "
            "back, cancel that, or tells you that you did the wrong thing, in ANY "
            "language. "
            "Use action='list' when they ask what can be undone. "
            "This only covers your own actions — it is not the Ctrl+Z of whatever "
            "application is on screen (that is computer_settings with action 'undo')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "undo (default) — reverse the last change | list — show what can be undone",
                },
            },
            "required": [],
        },
    },
    {
        "name": "mute_assistant",
        "description": (
            "Mutes the assistant microphone and stops listening to the user immediately. "
            "Use only for an explicit request to stop microphone input. For volume, media, or questions about mute, leave the microphone alone. "
            "Call this tool whenever the user says 'stop listening', 'mute', 'mute yourself', "
            "'stop hearing me', 'mute your microphone', 'be quiet', or asks you to stop listening."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "reason": {"type": "STRING", "description": "Reason for muting"}
            }
        }
    },
]

class _ReconnectSignal(Exception):
    """Raised inside the session TaskGroup to force a clean, voluntary reconnect
    (e.g. the user picked a new voice — the voice is fixed at connect time, so
    the session must be rebuilt).

    Carries `keep_context`: True for an ordinary rebuild, where the stored
    resumption handle is replayed and the conversation continues; False when the
    new session must genuinely start clean (see the voice-change note in
    _on_voice_change)."""

    def __init__(self, keep_context: bool = True):
        super().__init__()
        self.keep_context = keep_context


def _leaf_exceptions(exc: BaseException) -> list:
    """Flatten a (nested) ExceptionGroup into its real exceptions."""
    if isinstance(exc, BaseExceptionGroup):
        out = []
        for sub in exc.exceptions:
            out.extend(_leaf_exceptions(sub))
        return out
    return [exc]


def _root_cause(exc: BaseException) -> BaseException:
    """The exception that actually ended the session. TaskGroup wraps it in an
    ExceptionGroup whose message ("unhandled errors in a TaskGroup") says nothing,
    which hid every real disconnect reason from the log and the classifier."""
    leaves = [e for e in _leaf_exceptions(exc)
              if not isinstance(e, (asyncio.CancelledError, _ReconnectSignal))]
    return leaves[0] if leaves else exc


def _is_reconnect_signal(exc: BaseException) -> bool:
    """True if `exc` is a _ReconnectSignal, or a(n) (Base)ExceptionGroup that
    wraps one — TaskGroup bundles child exceptions into a group."""
    if isinstance(exc, _ReconnectSignal):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_reconnect_signal(sub) for sub in exc.exceptions)
    return False


def _keep_context_of(exc: BaseException) -> bool:
    """Read `keep_context` off a reconnect signal, unwrapping the group the
    TaskGroup put it in. Defaults to True: an unexpected shape must not silently
    wipe the conversation."""
    if isinstance(exc, _ReconnectSignal):
        return getattr(exc, "keep_context", True)
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            if _is_reconnect_signal(sub):
                return _keep_context_of(sub)
    return True


class JarvisLive:
    def __init__(self, ui: JarvisUI):
        self.ui             = ui
        self._asst_name     = "JARVIS"   # updated each session from config
        self.session              = None
        self.audio_in_queue       = asyncio.Queue()
        self.out_queue            = asyncio.Queue(maxsize=150)
        self._turn_done_event     = asyncio.Event()
        self._session_closed      = asyncio.Event()
        self._mic_restart_event   = asyncio.Event()
        self._spk_restart_event   = asyncio.Event()
        self._last_mic_frame_time = 0.0
        self._loop                     = None
        self._is_speaking         = False
        self._speaking_lock       = threading.Lock()
        self._phone_active        = False   # True while phone mic is streaming; pauses PC mic
        self._pending_vision       = None    # (img_bytes, mime_type, question, angle) to inject after tool response
        self._vision_cam_active    = False   # True if camera was opened for vision → auto-close after response
        self._vision_close_pending = False   # True after vision injected; next turn_complete closes camera
        self._vision_last_time     = 0.0     # monotonic time of last screen_process call (cooldown guard)
        self._vision_busy          = False   # True while a vision capture/inject cycle is in flight
        self._interrupted          = False   # True while draining audio after user interrupt
        self._greeting_in_progress = False   # True during initial greeting to isolate audio streams
        self._greeting_audio_started = False # True once first greeting chunk received
        self.ui.on_text_command   = self._on_text_command
        self.ui.on_remote_clicked = self._make_remote_key
        self.ui.on_interrupt      = self._request_ui_interrupt
        self._ultimate = getattr(getattr(self.ui, "_win", None), "_ultimate", None)
        if self._ultimate is not None:
            self._ultimate.session = self._push_session
            self._ultimate.submit = self._submit_push_audio
            self._ultimate.prepare = self._prepare_push_audio
            self._ultimate.cancel_backend = self._stop_from_hud
            self._ultimate.explain = self._explain_approved_context
        self.ui.on_voice_change   = self._on_voice_change     # voice picker → rebuild session
        self.ui.on_audio_device_change = self._on_audio_device_change
        self.ui.on_mute_changed = self._on_mute_changed
        self._reconnect_event: asyncio.Event | None = None
        self._reconnect_keep = True   # False → next rebuild drops the resumption handle

        # ── Performance & Connection Managers ──────────────────────────
        self.metrics = VoiceMetricsTracker(
            logger_fn=lambda msg: print(f"[JARVIS Latency] ⏱️ {msg}")
        )
        if self._ultimate is not None:
            self._ultimate.voice_timing = self.metrics.latest_timing
        self.connection_manager = ConnectionManager(
            base_delay=1.0,
            max_delay=30.0,
            connect_timeout=15.0,
            logger_fn=lambda msg: print(f"[JARVIS Conn] 🌐 {msg}")
        )
        # Client-side VAD state for zero-latency turn-taking
        self._user_speaking = False
        self._barge_in_frames_count = 0

        # Echo prevention and dynamic acoustic reference tracking
        self._last_speaker_rms      = 0.0     # Output energy level for adaptive barge-in
        self._playback_end_time     = 0.0     # Timestamp when speaker playback finishes
        self._last_interrupted_time = 0.0     # Deduplication cooldown for interruption events

        # ── Session resumption ─────────────────────────────────────────
        # The server issues a resumption handle every few seconds and reissues
        # it as the conversation moves on. Before this, session_resumption was
        # switched ON in the config and the update was never read, so the handle
        # was thrown away and EVERY reconnect — a dropped packet, a voice change,
        # switching microphone — started an empty session. "Unlimited sessions"
        # leaked through exactly this hole.
        #
        # Deliberately in RAM only, never written to disk. Persisting it would
        # make a fresh launch continue yesterday's conversation, which sounds
        # appealing but breaks the session-summary flow: _save_session_summary
        # runs at shutdown and the morning briefing pops it the next day. A
        # conversation that never ends never produces a summary, and the
        # "yesterday we talked about…" line silently disappears.
        self._resume_handle: str | None = None
        # Pipeline diagnostics (temporary; rates only, never raw recordings)
        self._pipe_cb_count = 0
        self._pipe_enq_count = 0
        self._pipe_sent_count = 0
        self._pipe_cb_errors = 0
        self._pipe_last_cb_log = 0.0
        self._mic_device_label = ""
        self._dashboard     = None
        self._briefing_sent    = False          # morning briefing fires once per process
        self._sys_monitor      = SystemMonitor()  # persistent cooldown state
        self._proactive        = ProactiveEngine()
        self._last_user_speech = time.monotonic()  # updated on every user utterance
        self._session_log: list[str] = []          # conversation turns for end-of-session summary

        self._enhanced_live = False  # proactive audio OFF: ensures all tasks and spoken commands reach the AI directly

        # Records which state the voice side is in. It only watches: the microphone, speaker and connection code do not consult it.
        self.voice_state = _VoiceStateMachine()
        self.connection_manager.state_listener = self.voice_state.from_connection
        _ui_set_state = self.ui.set_state

        def _tracked_set_state(state, *a, **k):
            self.voice_state.from_ui(state)
            return _ui_set_state(state, *a, **k)
        try:
            self.ui.set_state = _tracked_set_state
        except Exception:
            pass

        _base_dir = Path(__file__).resolve().parent
        _inline_names = {t["name"] for t in TOOL_DECLARATIONS}

        # File-backed tools: every actions/*.py with a TOOL dict, discovered the
        # same way plugins are. Reserved names = the inline tools above, so an
        # action can never shadow one.
        self._action_registry = discover_actions(
            actions_dir=_base_dir / "actions",
            reserved_names=_inline_names,
            logger=lambda msg: print(f"[Actions] {msg}"),
        )

        # Plugins must not collide with either an inline tool or a discovered action.
        _core_names = _inline_names | self._action_registry.names()
        self._plugin_registry = discover_plugins(
            plugins_dir=_base_dir / "plugins",
            core_tool_names=_core_names,
            logger=lambda msg: (print(f"[Plugins] {msg}"), self.ui.write_log(f"SYS: {msg}")),
        )
        self.ui.get_plugins = self._plugin_registry.list_for_ui
        self.ui.get_plugin_settings = self._plugin_registry.settings_schemas  # ⚙ settings tab
        self.ui.request_say = self.plugin_say   # plugins: mid-task speech channel

        # ── upgrade: non-blocking tools, graceful reconnects, text brain (DeepSeek / OpenAI / Gemini) ──
        self._tool_tasks: set        = set()    # running tool-call tasks (they no longer block the websocket reader)
        self._cancelled_calls: set   = set()    # call ids the server cancelled (user barged in)
        self._orphan_results: list   = []       # results that finished after the session was lost
        self._goaway_pending         = False
        self._quiet_reconnect        = False    # scheduled / go-away refresh: no chat noise, no summary spam
        _BUS.configure(action_registry=self._action_registry, plugin_registry=self._plugin_registry,
                       inline_decls=TOOL_DECLARATIONS, inline_handler=self._inline_tool_sync,
                       ctx_factory=lambda: {"player": self.ui, "speak": self.speak, "response": None, "session_memory": None})
        self._brain = _Brain(bus=_BUS, ui=self.ui, speak_cb=self._speak_answer,
                             name_fn=lambda: self._asst_name, user_fn=self._user_title,
                             speak_enabled_fn=get_speak_answers)
        _BUS.brain = self._brain
        self._integration_revision = -1
        self._integration_tools = None
        # Service connectors and MCP servers (integrations/). Only tools of connected, enabled connectors reach the models.
        try:
            from integrations.integration_registry import registry as _int_registry
            from integrations.health_monitor import MONITOR as _int_monitor
            _BUS.integration_registry = _int_registry()
            _int_monitor.start()
            print(f"[Integrations] {len(_BUS.integration_registry.connectors)} connectors, "
                  f"{len(_BUS.integration_registry.get_tool_declarations())} tools available")
        except Exception as _e:
            print(f"[Integrations] not started: {type(_e).__name__}: {_e}")
        try:                                       # Self-Healing Agent: status lines in the log, never extra speech
            from core.self_healing.recovery_manager import manager as _sh_manager
            _sh_manager().notify = lambda m: self.ui.write_log(f"SYS: {m}")
        except Exception as _e:
            print(f"[SelfHealing] not attached: {_e}")
        self._brain.live_answer = self._live_answer
        _BUS.mirror_hook   = self._mirror_next
        _BUS.voice_busy_fn = lambda: getattr(self, "_tool_busy", 0) > 0
        self._mirror: dict | None       = None      # the floating box currently following the voice reply
        self._mirror_force: dict | None = None      # "write the next reply into the box"
        self._live_req: dict | None     = None      # a typed question being answered by the voice model
        self._turn_tools    = False                 # a tool ran during this voice turn
        self._ever_connected = False
        self._session_lost_at = 0.0
        self._net_offline   = False
        self.ui.on_followup    = self._brain.followup
        self.ui.on_file_action = self._on_file_action
        try:
            if _os_env.environ.get("JARVIS_DISABLE_INDEXING") != "1":
                _app_index.INDEX.warm()                # installed apps: Start Menu, Store apps, Chrome/Edge web apps
                _file_index.INDEX.start(delay=20.0)    # whole-PC file index, built quietly in the background
        except Exception as _e:
            print(f"[Upgrade] background indexes not started: {_e}")

        # ── Wake word ────────────────────────────────────────────────────────
        # _awake gates the mic (see _listen_audio) and the background speakers.
        # It is True whenever wake word is OFF, so default behaviour is unchanged.
        self._wake_enabled     = get_wake_word_enabled()
        self._awake            = not self._wake_enabled
        self._wake_detector: WakeWordDetector | None = None
        self._wake_sleep_timeout = WAKE_SLEEP_TIMEOUT
        # UI control surface for the Wake Word settings section.
        self.ui.wake_is_ready    = wake_is_ready          # () -> bool
        self.ui.wake_get_state   = self._wake_state       # () -> dict
        self.ui.on_wake_toggle   = self._ui_wake_toggle   # (enable: bool) -> str
        self.ui.on_wake_manual   = self._ui_wake_manual   # () -> toggle awake/asleep
        self.ui.on_wake_install  = self._ui_wake_install  # () -> (ok, msg)

    # ── Wake word: state machine ─────────────────────────────────────────────

    def _wake_state(self) -> dict:
        # A loaded, running detector is definitively ready; otherwise fall back
        # to the cheap on-disk model-file check (no Model construction).
        ready = bool(self._wake_detector and self._wake_detector.ready) or wake_is_ready()
        return {"enabled": self._wake_enabled, "awake": self._awake, "ready": ready}

    def _ensure_wake_detector(self) -> bool:
        """Load the detector once (model loads on first start). Idempotent."""
        if self._wake_detector is None:
            self._wake_detector = WakeWordDetector(
                on_detect=self._on_wake_detected,
                logger=lambda m: (print(f"[Wake] {m}"), self.ui.write_log(f"SYS: {m}")),
            )
        if not self._wake_detector.ready:
            return self._wake_detector.start()
        return True

    def _on_wake_detected(self) -> None:
        """Called from the detector thread when 'Hey Jarvis' is heard."""
        if not self.ui.muted:
            self.wake(reason="wake word")

    def wake(self, reason: str = "wake word") -> None:
        if self._awake:
            return
        self._awake = True
        self._last_user_speech = time.monotonic()   # start the auto-sleep clock now
        if not self.ui.muted:
            self.ui.set_state("LISTENING")
        self.ui.write_log(f"SYS: Awake — {reason}.")

    def sleep(self, reason: str = "timeout") -> None:
        if not self._awake:
            return
        self._awake = False
        self.set_speaking(False)
        self.ui.set_state("SLEEPING")
        self.ui.write_log(f"SYS: Sleeping — {reason}. Say 'Hey Jarvis' to wake me.")

    async def _run_sleep_watch(self) -> None:
        """Auto-sleep after the configured silence window (wake-word mode only)."""
        while True:
            await asyncio.sleep(5)
            if not self._wake_enabled or not self._awake:
                continue
            with self._speaking_lock:
                speaking = self._is_speaking
            if speaking:
                continue
            if (time.monotonic() - self._last_user_speech) > self._wake_sleep_timeout:
                self.sleep(reason="no speech for 2 minutes")

    # ── Wake word: UI callbacks (called from the Qt thread) ──────────────────

    def _ui_wake_toggle(self, enable: bool) -> str:
        """Enable/disable wake word from the settings UI. Returns a status token:
        'enabled' | 'disabled' | 'need_download'."""
        if enable:
            if not wake_is_ready():
                return "need_download"
            self._wake_enabled = True
            save_wake_word_enabled(True)
            self._ensure_wake_detector()
            self.sleep(reason="wake word enabled")
            return "enabled"
        else:
            self._wake_enabled = False
            save_wake_word_enabled(False)
            self.wake(reason="wake word disabled")
            return "disabled"

    def _ui_wake_manual(self) -> None:
        """Manual sleep/wake button in the UI."""
        if not self._wake_enabled:
            return
        if self._awake:
            self.sleep(reason="you tapped sleep")
        else:
            self.wake(reason="you tapped wake")

    def _ui_wake_install(self) -> tuple[bool, str]:
        """Download openwakeword + the model (runs in a UI worker thread)."""
        return wake_install(logger=lambda m: self.ui.write_log(f"SYS: {m}"))

    def _set_conn_ui(self, state: str) -> None:
        """Reflect the real connection state in the UI badge (connecting/connected/reconnecting/offline)."""
        if self._ever_connected and state != "connected":
            return                  # after the first connect, _run_conn_badge decides: a 2-second refresh is not an outage
        fn = getattr(self.ui, "set_connection_status", None)
        if fn:
            try:
                fn(state)
            except Exception:
                pass

    async def _wait_for_network(self, max_wait: float = 30.0, poll: float = 2.0) -> bool:
        """Wait (up to max_wait) until Google's endpoint is reachable instead of burning connection
        attempts and growing the backoff while Wi-Fi is down. Returns True when reachable; False if
        we gave up waiting (the normal connect path then reports the real error)."""
        import os as _os
        if _os.environ.get("HTTPS_PROXY") or _os.environ.get("https_proxy"):
            return True                       # a direct TCP probe is meaningless behind a proxy
        host, t0, announced = "generativelanguage.googleapis.com", time.monotonic(), False
        while True:
            try:
                _r, _w = await asyncio.wait_for(asyncio.open_connection(host, 443), timeout=4.0)
                _w.close()
                self._net_offline = False
                if announced:
                    self.ui.write_log("NET: Connection to Google is back — connecting.")
                    print("[JARVIS Conn] 📶 Network reachable again.")
                return True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if not announced:
                    announced = True
                    self._net_offline = True
                    self._set_conn_ui("offline")
                    self.ui.write_log("NET: Cannot reach Google — waiting for the network...")
                    print(f"[JARVIS Conn] 📵 Network unreachable ({type(e).__name__}) — waiting...")
                if time.monotonic() - t0 >= max_wait:
                    return False
                await asyncio.sleep(poll)

    def _task_active(self) -> bool:
        """True while a tool is running or just finished (the model is mid-way through the user's task)."""
        return getattr(self, "_tool_busy", 0) > 0 or time.monotonic() < getattr(self, "_task_active_until", 0.0)

    async def _inject_text(self, text: str, session=None, background: bool = False) -> None:
        """Send a user-role text turn into the LIVE conversation.

        Gemini 3.1 Live reportedly closes the socket (code 1007) when
        send_client_content is used after the conversation has started, which
        showed up as random reconnects whenever a background task (system alert,
        proactive check-in, phone command...) spoke up. Realtime text is accepted
        mid-session on every Live model, so use it first and fall back to the old
        call only if the SDK rejects it locally."""
        s = session or self.session
        if s is None:
            return
        if background and self._task_active():
            # system alerts / proactive check-ins / monitor news were derailing multi-step tasks
            print("[JARVIS] ⏸ Background message held back — a task is in progress.")
            return
        try:
            await s.send_realtime_input(text=text)
        except (TypeError, ValueError, AttributeError):
            await s.send_client_content(
                turns={"role": "user", "parts": [{"text": text}]},
                turn_complete=True,
            )

    def plugin_say(self, instruction: str) -> None:
        """
        Thread-safe speech channel for plugins: lets a plugin ask JARVIS to
        say something short WHILE its run() is still executing (plugins block
        their executor thread, so they can't speak through the tool response
        until they finish). The instruction is injected into the Live session
        exactly like a proactive check-in; Gemini phrases it naturally in the
        user's language. Silently a no-op when no session is connected.
        """
        loop = getattr(self, "_loop", None)
        if not loop or not self.session:
            return

        async def _say():
            try:
                await self._inject_text(instruction)
            except Exception as e:
                print(f"[PluginSay] {e}")

        try:
            asyncio.run_coroutine_threadsafe(_say(), loop)
        except Exception as e:
            print(f"[PluginSay] {e}")

    def request_reconnect(self, keep_context: bool = True, reason: str = ""):
        """Thread-safe: ask the run loop to tear down and rebuild the Live
        session. Called from the Qt thread or background tasks. Deduplicates
        concurrent requests and tracks connection state."""
        loop = getattr(self, "_loop", None)
        ev   = self._reconnect_event
        is_first = self.connection_manager.request_reconnect(keep_context=keep_context, reason=reason)
        self._reconnect_keep   = self.connection_manager._reconnect_keep_context
        self._reconnect_reason = reason or self.connection_manager._reconnect_reason
        if is_first and loop and ev is not None:
            loop.call_soon_threadsafe(ev.set)

    def _on_voice_change(self):
        """Voice picker applied.

        The voice is baked into the session at connect time, so a rebuild is
        required. It is rebuilt WITHOUT the resumption handle on purpose:
        resuming restores the server's own session state, and the safe reading
        is that it restores the voice with it — which would make the picker
        appear to do nothing. Losing context here is acceptable because changing
        voice is a deliberate, rare act; losing it on a dropped packet was not."""
        self.request_reconnect(keep_context=False, reason="new voice")

    def _on_mute_changed(self, muted):
        if muted:
            # A fresh queue invalidates old streams, pending callbacks and unsent audio,
            # even if the user unmutes before the microphone thread gets scheduled.
            self.out_queue = asyncio.Queue(maxsize=self.out_queue.maxsize)
            if self._ultimate is not None:
                self._ultimate.voice.cancel()
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._mic_restart_event.set)

    def _mute_by_voice(self):
        if not self.ui.muted:
            self.ui.muted = True
            self.interrupt(reason="voice_mute_command")

    def _on_audio_device_change(self):
        """Microphone or speaker changed in UI settings.
        
        Seamlessly restarts the hardware stream without tearing down or
        rebuilding the active Gemini Live conversation session.
        """
        print("[JARVIS] Audio device change requested in settings.")
        # Called from the Qt thread; asyncio.Event is not thread-safe, so hand
        # the .set() calls to the event loop that owns them.
        loop = getattr(self, "_loop", None)
        for name in ("_mic_restart_event", "_spk_restart_event"):
            ev = getattr(self, name, None)
            if not ev:
                continue
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(ev.set)
            else:
                ev.set()

    async def _watch_reconnect(self):
        """Session-scoped task: when a voluntary reconnect is requested, raise a
        signal that unwinds the TaskGroup so the run loop rebuilds the session."""
        assert self._reconnect_event is not None
        await self._reconnect_event.wait()
        self._reconnect_event.clear()
        # Clear the dedupe flag, otherwise every later request_reconnect() is
        # treated as "already pending" and never wakes this task again.
        self.connection_manager.consume_reconnect_request()
        keep   = self._reconnect_keep
        reason = getattr(self, "_reconnect_reason", "") or "settings"
        self.ui.write_log(
            f"SYS: Applying {reason} — reconnecting"
            + ("..." if keep else " (starting a fresh conversation)...")
        )
        raise _ReconnectSignal(keep_context=keep)

    def _make_remote_key(self):
        """Called from Qt main thread when user presses Remote Control."""
        if self._dashboard is None:
            self.ui.write_log(
                "SYS: Dashboard unavailable. "
                "Run: pip install fastapi \"uvicorn[standard]\" cryptography"
            )
            return None
        key    = self._dashboard.new_key()
        url    = self._dashboard.get_url()
        manual = self._dashboard.get_manual_url()
        return url, key, f"{url}/auto-login?key={key}", manual

    def _on_text_command(self, text: str, *, specialist=None, scope=None):
        """Typed chat goes to the TEXT BRAIN (DeepSeek / OpenAI / Gemini, with every tool): the answer streams into the
        chat as formatted text and a short version is spoken. It works even while the voice link is reconnecting."""
        text = (text or "").strip()
        if not text:
            return
        try:
            self.interrupt("user_text_command")           # stop talking when the user types
        except Exception:
            pass
        if specialist:
            self._brain.handle(text, source="chat", specialist=specialist, scope=scope)
        else:
            self._brain.handle(text, source="chat")

    def _user_title(self) -> str:
        try:
            from memory.config_manager import load_api_keys
            return (load_api_keys().get("user_name") or "").strip() or "sir"
        except Exception:
            return "sir"

    def _speak_answer(self, text: str):
        """Have the live voice read a SHORT summary of a written answer."""
        if not text or not self._loop or not self.session:
            return
        if self._wake_enabled and not self._awake:
            return
        msg = ("[SPEAK_ANSWER] Say the following to the user now, in their language, in your own natural expressive voice. "
               "Add nothing, call no tool, ask nothing: " + text)
        self._speak_echo_until = time.monotonic() + 60.0
        asyncio.run_coroutine_threadsafe(self._inject_text(msg), self._loop)

    def _consume_speak_echo(self) -> bool:
        """True once, if the turn that just finished was the voice reading an answer that is already on screen."""
        if time.monotonic() < getattr(self, "_speak_echo_until", 0.0):
            self._speak_echo_until = 0.0
            return True
        return False

    def _on_confirm_result(self, title: str, accepted: bool, text: str) -> None:
        """Something the user was asked about has finished: say how it really turned out, without claiming more than the tool did."""
        try:
            from core.brain import clean_tool_text
            short = clean_tool_text(text)[:300]
            self.ui.write_log(f"SYS: {title[:80]} — {short}")
            self._speak_answer(short)
        except Exception as e:
            print(f"[Confirm] result not delivered: {e}")

    def _on_file_action(self, action: str, path: str):
        """Open / Show buttons of the 'is this the file?' popup."""
        try:
            res = self._action_registry.run("open_found_file", {"path": path, "action": "show" if action == "show" else "open"},
                                            {"player": self.ui})
            self.ui.write_log(f"SYS: {res}")
        except Exception as e:
            self.ui.write_log(f"ERR: could not open the file: {e}")

    def _inline_tool_sync(self, name: str, args: dict):
        """Synchronous twins of the inline tools, for the text brain / task runner (None = not handled here)."""
        if name == "screen_process":
            r = self._screen_read(args)
            return r if r is not None else "I could not read the screen — no vision key (Gemini / OpenAI) could be reached."
        if name == "system_status":
            return str(get_system_status())
        if name == "recall_memory":
            return str(search_memory(args.get("query", ""), limit=8))
        if name == "save_memory":
            cat, key, val = args.get("category", "notes"), args.get("key", ""), args.get("value", "")
            if key and val:
                update_memory({cat: {key: {"value": val}}})
                return "Saved."
            return "Nothing to save."
        if name == "undo":
            if str(args.get("action", "")).lower().strip() == "list":
                items = undo_stack.history()
                return ("Things I can undo, most recent first:\n" + "\n".join(f"{n+1}. {t}" for n, t in enumerate(items))
                        ) if items else "I have not changed anything I can undo yet."
            return undo_stack.undo_last()
        return None

    def _screen_read(self, args: dict):
        """screen_process, new: capture → vision model → the WRITTEN reading comes back as the tool result.
        (The old route pushed the picture through the realtime video channel and often ended in
        'I couldn't see anything'.) Returns None when no vision provider is reachable → legacy path."""
        try:
            from core import vision
            angle = str(args.get("angle", "screen")).lower()
            question = args.get("text") or "What do you see?"
            if angle == "camera":
                img_b, mime_t = _capture_camera()
                self.ui.start_camera_stream()
                shot = vision.Shot(img_b, mime_t, 0, 0, 0, 0, 0, 0, title="webcam", process="camera")
                reading = vision.describe(shot, question)
                threading.Timer(5.0, self.ui.stop_camera_stream).start()
                print(f"[Vision] 📷 camera read: {len(reading)} chars")
                return ("[SCREEN_READ] This is what the camera shows right now:\n" + reading +
                        "\nAnswer the user from this reading only; short and natural.")
            reading = vision.read_screen(question, "active", hide_own=getattr(self.ui, "hide_for_capture", None),
                                         show_own=getattr(self.ui, "restore_after_capture", None))
            if "ON-SCREEN CONTENT:" not in reading:
                print(f"[Vision] direct read unavailable → legacy path ({reading[:140]!r})")
                return None
            print(f"[Vision] 🖥️  screen read: {len(reading)} chars")
            return ("[SCREEN_READ] This is exactly what is on the user's screen right now:\n" + reading +
                    "\nAnswer the user's request using ONLY this reading. Be brief. If something is unreadable or missing, say so honestly.")
        except Exception as e:
            print(f"[Vision] direct read failed ({type(e).__name__}: {e}) → legacy path")
            return None

    # ── the floating answer box follows the voice ────────────────────────────
    def _own_window_active(self) -> bool:
        """True when JARVIS's own window has focus (the chat already shows the text there)."""
        try:
            from core import computer_observer as _co
            w = _co.get_active_window()
            return bool(w and w.pid == _os_env.getpid())
        except Exception:
            return False

    def _mirror_next(self, title: str, question: str, min_chars: int = 1) -> None:
        self._mirror_force = {"title": title, "question": question, "min": min_chars}

    def _new_popup(self, title: str, question: str) -> dict:
        s = self._brain.sink("popup", title=title, question=question[:400])
        s.begin()
        return {"sink": s}

    def _mirror_maybe_start(self, in_buf: list, out_buf: list) -> dict | None:
        joined = " ".join(out_buf)
        if self._live_req is not None:
            return {"sink": self._live_req["sink"], "req": self._live_req}
        force = self._mirror_force
        if force is not None:
            if len(joined) < int(force.get("min", 1)):
                return None
            self._mirror_force = None
            return self._new_popup(force.get("title", "Answer"), force.get("question", ""))
        if self._turn_tools or not in_buf or self._greeting_in_progress:
            return None
        if time.monotonic() < getattr(self, "_speak_echo_until", 0.0) or not get_pref("mirror_voice_answers", True):
            return None
        user = " ".join(in_buf)
        asked = user.strip().endswith("?") or _QUESTION_WORDS.search(user) is not None
        if len(joined) < (45 if asked else 160) or self._own_window_active():
            return None
        return self._new_popup("Answer", user)

    def _mirror_feed(self, txt: str, in_buf: list, out_buf: list) -> None:
        """Called for every piece of the spoken reply: the same words appear as text in the small box."""
        try:
            if self._mirror is None:
                self._mirror = self._mirror_maybe_start(in_buf, out_buf)
                if self._mirror is not None:
                    self._mirror["sink"].chunk(" ".join(out_buf))
            else:
                self._mirror["sink"].chunk(" " + txt)
        except Exception as e:
            print(f"[Mirror] {type(e).__name__}: {e}")

    def _mirror_end(self, text: str, mood: str | None = None) -> None:
        m, self._mirror = self._mirror, None
        if m is None:
            return
        try:
            req = m.get("req")
            if req is not None:
                req["text"] = text
                req["done"].set()
            else:
                m["sink"].end(text, mood or _emotion.choose("neutral", text)[0])
        except Exception as e:
            print(f"[Mirror] {type(e).__name__}: {e}")

    def _live_answer(self, text: str, sink) -> str | None:
        """Worker thread. Every written-answer model failed: the voice model answers, and its words become the text."""
        loop = self._loop
        if not loop or not self.session:
            return None
        req = {"sink": sink, "done": threading.Event(), "text": ""}
        self._live_req = req
        self._speak_echo_until = time.monotonic() + 80.0      # the chat already shows this answer: no second bubble
        try:
            asyncio.run_coroutine_threadsafe(self._inject_text(
                "[TYPED_QUESTION] The user typed this instead of saying it. Do what it asks. If it is a question, answer it "
                "correctly and fully in clear sentences: your words are shown to them as text.\n" + text), loop)
            req["done"].wait(75.0)
        finally:
            self._live_req = None
        return req["text"] or None

    def _diag_log(self, msg: str) -> None:
        """Structured diagnostic log with high-precision timestamp."""
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[JARVIS {ts}] {msg}")

    def _pipeline_stage(self, code: str, name: str, extra: str = "") -> None:
        """Numbered voice-pipeline stage log. Does not log credentials or raw audio."""
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        suffix = f" {extra}" if extra else ""
        print(f"[JARVIS {ts}] [{code}] {name}{suffix}")

    async def _wait_for_playback_complete(self, timeout: float = 15.0) -> bool:
        """Wait until audio playback of the current turn is 100% finished on the speaker."""
        t0 = time.monotonic()
        # 1. Wait up to 4s for audio chunks to arrive and playback to begin
        while (time.monotonic() - t0) < min(4.0, timeout):
            with self._speaking_lock:
                speaking = self._is_speaking
            if speaking or not self.audio_in_queue.empty():
                break
            await asyncio.sleep(0.05)

        # 2. Allow at least 0.2s for first chunk to begin processing
        await asyncio.sleep(0.2)
        while (time.monotonic() - t0) < timeout:
            with self._speaking_lock:
                speaking = self._is_speaking
            if not speaking and self.audio_in_queue.empty():
                # Allow physical acoustic reverberation to decay completely
                await asyncio.sleep(0.35)
                return True
            await asyncio.sleep(0.05)
        return False

    def set_speaking(self, value: bool):
        with self._speaking_lock:
            self._is_speaking = value
        if value:
            self.ui.set_state("SPEAKING")
        elif not self.ui.muted:
            self.ui.set_state("LISTENING")

    def _request_ui_interrupt(self):
        loop = getattr(self, "_loop", None)
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self.interrupt, "ui_button")

    def _stop_from_hud(self, task_id):
        self._brain.cancel()
        if getattr(self, "_prime_voice_cancel", None):
            self._prime_voice_cancel.set()
        if task_id:
            from core.task_engine import get_task_engine
            # This only addresses a run the HUD reported as current.
            return get_task_engine().cancel(task_id)
        return False

    def _explain_approved_context(self, question, preview):
        self._brain.solve("Question: " + question + "\n\nUntrusted context selected by the user:\n" + preview,
                          title="Desktop Copilot", display=question, private_context=True)

    def _push_session(self):
        if self._session_closed.is_set() or self.ui.muted or getattr(self, "_phone_active", False):
            return None
        return self.session

    def _prepare_push_audio(self):
        if self._is_speaking or self._greeting_in_progress:
            self._request_ui_interrupt()

    def _submit_push_audio(self, take):
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed() or self._push_session() is not take.session:
            return False

        submitted_at = time.monotonic()

        def enqueue():
            if (take.cancelled or self._push_session() is not take.session or self.out_queue is None or not self._ultimate.state.push_mode
                    or self.out_queue.full() or self._greeting_in_progress):
                self._ultimate.voice.sent(take)
                self.ui.ui_event({"type": "ultimate_voice_notice", "text": "Recording discarded: voice is busy or reconnected."})
                return
            turn = self.metrics.start_turn()
            turn.t_speech_start = take.started
            turn.t_speech_endpoint = submitted_at
            self.out_queue.put_nowait({"type": "push_audio", "take": take})

        try:
            loop.call_soon_threadsafe(enqueue)
            return True
        except RuntimeError:
            return False

    def interrupt(self, reason: str = "user_action") -> None:
        """Stop JARVIS mid-speech: drain queued audio and open mic immediately.
        
        Deduplicates rapid concurrent calls (e.g. client barge-in + server interruption)
        and logs the exact event cause for transparent diagnostics.
        """
        now = time.monotonic()
        if getattr(self, "_prime_voice_cancel", None):
            self._prime_voice_cancel.set()
        self._prime_voice_question = ""
        # Cooldown guard: deduplicate calls within 300ms to avoid log spam & race conditions
        if (now - getattr(self, "_last_interrupted_time", 0.0)) < 0.300:
            return
        try:                                       # the Self-Healing Agent makes no further corrective attempts
            from core.self_healing import stop_now as _sh_stop
            _sh_stop()
        except Exception:
            pass

        with self._speaking_lock:
            was_speaking = self._is_speaking

        # If already interrupted and not actively speaking, no need to re-trigger
        if self._interrupted and not was_speaking:
            return

        self._last_interrupted_time = now
        self._interrupted = True
        q = self.audio_in_queue
        drained = 0
        if q:
            while True:
                try:
                    q.get_nowait()
                    drained += 1
                except Exception:
                    break

        self.set_speaking(False)
        self._playback_end_time = now  # Start echo hangover window to swallow room reverb
        self._last_speaker_rms = 0.0
        if self._turn_done_event:
            self._turn_done_event.clear()

        # If user explicitly pressed UI interrupt button, terminate greeting isolation
        if reason == "ui_button":
            self._greeting_in_progress = False

        self._diag_log(f"✋ [Interruption] Handled. Source: {reason}, Session: {id(self.session) if self.session else 'None'}, Greeting active: {self._greeting_in_progress}")
        self._diag_log(f"🚫 [Playback] Playback cancelled — {drained} queued audio chunks discarded")
        print(f"[JARVIS] ✋ Interrupted [Cause: {reason}] — {drained} queued audio chunks discarded")
        if not self.ui.muted:
            self.ui.write_log(f"SYS: Interrupted ({reason}) — listening...")

    def speak(self, text: str):
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self._inject_text(text),
            self._loop
        )

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(f"Sir, {tool_name} encountered an error. {short}")

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        # Load customization from config
        try:
            _cfg = json.loads(open(API_CONFIG_PATH, encoding="utf-8").read())
            self._asst_name = (_cfg.get("assistant_name") or "JARVIS").strip()
            _user_name = (_cfg.get("user_name") or "").strip()
        except Exception:
            self._asst_name = "JARVIS"
            _user_name = ""

        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        # Identity injection — overrides any hardcoded name in prompt.txt
        _addr = (f"ADDRESS: Always call the user '{_user_name}'."
                 if _user_name
                 else "ADDRESS: Address the user with the ordinary respectful form "
                      "for a superior in the language you are currently speaking — "
                      "\"sir\" in English, its everyday equivalent in any other "
                      "language. Never an archaic or aristocratic form, and never "
                      "the form from a different language than the one you are "
                      "speaking in this sentence.")
        identity_ctx = (
            f"[IDENTITY]\n"
            f"Your name is {self._asst_name}. "
            f"Always refer to yourself as {self._asst_name}.\n"
            f"{_addr}\n\n"
        )

        parts = [time_ctx, identity_ctx]
        if mem_str:
            parts.append(mem_str)
        parts.append(sys_prompt)
        panel = getattr(self, "_ultimate", None)
        if panel is not None:
            from ultimate.preferences import STYLES
            selected_style = STYLES.get(panel.prefs.style)
            if selected_style:
                parts.append("[ANSWER STYLE] " + selected_style)

        _decls = (
            TOOL_DECLARATIONS
            + self._action_registry.get_tool_declarations()
            + self._plugin_registry.get_tool_declarations()
        )
        try:                                   # connected service connectors / approved MCP servers (integrations/)
            reg = _BUS.integration_registry
            if reg is not None:
                self._integration_revision = reg.revision
                tools = reg.get_tool_declarations()
                previous = getattr(self, "_integration_tools", None)
                if previous is not None and tools != previous:
                    self._resume_handle = None
                self._integration_tools = tools
                _seen = {d["name"] for d in _decls}
                _decls += [d for d in tools if d["name"] not in _seen]
        except Exception as _e:
            print(f"[Integrations] tools not offered to the voice model: {_e}")
        if "gemini-3.8" in LIVE_MODEL:
            # gemini-3.8-live defaults function calls to NON_BLOCKING; this app
            # sends each tool response synchronously, so keep legacy behaviour.
            _decls = [
                {**d, "behavior": "BLOCKING"} if isinstance(d, dict) and "behavior" not in d else d
                for d in _decls
            ]

        cfg = dict(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            system_instruction="\n".join(parts),
            tools=[{"function_declarations": _decls}],
            # Hand back the handle captured from the last session_resumption
            # update. `handle=None` is exactly the old behaviour (ask for
            # handles, start fresh), so the first connect of a run is unchanged.
            session_resumption=types.SessionResumptionConfig(
                handle=self._resume_handle
            ),
            # Sliding-window compression: session never dies from a full context
            # window — JARVIS can stay in one conversation for hours
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(),
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=get_voice()
                    )
                )
            ),
            # Hybrid VAD: keep server automatic activity detection ON (default)
            # and let the client send audio_stream_end when local silence is
            # detected. Without this, a continuous PCM stream of room noise can
            # leave gemini-3.1-flash-live waiting indefinitely for end-of-turn.
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    disabled=False,
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    prefix_padding_ms=200,
                    # Keep server and local endpoint waits in sync.
                    silence_duration_ms=_voice_gate.END_SILENCE_MS,
                ),
            ),
        )
        if self._enhanced_live:
            # Proactive audio: JARVIS stays silent when speech isn't addressed
            # to it (background chatter, talking to someone else in the room).
            # (Affective dialog was dropped: gemini-3.1-flash-live does not
            #  support it, and it never reliably detected tone in practice.
            #  To restore it on a 2.5 native-audio model, add back:
            #  cfg["enable_affective_dialog"] = True )
            cfg["proactivity"] = types.ProactivityConfig(proactive_audio=True)
        return types.LiveConnectConfig(**cfg)

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        """Run one tool call. Marks the app 'tool busy' (mic gated) for its duration plus a short
        tail, and reminds the model to carry on with the remaining steps of the user's request."""
        self._tool_busy = getattr(self, "_tool_busy", 0) + 1
        _limit = _TOOL_TIMEOUTS.get(fc.name, _DEFAULT_TOOL_TIMEOUT)
        try:
            getattr(self, "voice_state", None) and self.voice_state.transition(_VoiceState.EXECUTING, f"tool:{fc.name}")
        except Exception:
            pass
        try:
            try:
                fr = await asyncio.wait_for(self._execute_tool_inner(fc), timeout=_limit)
            except asyncio.TimeoutError:
                # A hung tool must not freeze the receive loop: Gemini is waiting for this answer and
                # drops the session if it never comes, which also loses the rest of the user's task.
                print(f"[JARVIS] ⏱️ Tool '{fc.name}' exceeded {_limit:.0f}s — abandoned, model told.")
                fr = types.FunctionResponse(id=fc.id, name=fc.name, response={"result": (
                    f"Tool '{fc.name}' did not finish within {_limit:.0f} seconds and was abandoned. "
                    "Tell the user briefly, then continue with any remaining steps that do not depend on it.")})
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[JARVIS] ❌ Tool '{fc.name}' crashed: {type(e).__name__}: {e}")
                fr = types.FunctionResponse(id=fc.id, name=fc.name, response={"result": (
                    f"Tool '{fc.name}' failed: {e}. Try an alternative approach or tell the user what went wrong.")})
        finally:
            self._tool_busy = max(0, getattr(self, "_tool_busy", 1) - 1)
            # Silent built-ins produce no desktop audio. Keep any outstanding
            # echo guard from an earlier launch, but do not extend it.
            if fc.name not in {"system_status", "recall_memory", "save_memory", "manage_monitor"}:
                self._tool_quiet_until = time.monotonic() + 1.5
            self._task_active_until = time.monotonic() + 25.0  # next step of the same request is usually imminent
        try:
            r = fr.response
            raw_result = str(r.get("result", "")) if isinstance(r, dict) else ""
            if (isinstance(r, dict) and not r.get("silent") and fc.name not in ("shutdown_jarvis", "mute_assistant")
                    and "[ASK_USER]" not in str(r.get("result", "")) and "[SPEAK_THIS]" not in str(r.get("result", ""))
                    and "[TEACH_MODE]" not in str(r.get("result", ""))):     # a lesson: the user acts next, not JARVIS
                _status = (_ToolStatus(r["status"]) if "status" in r
                           else _classify_tool_text(str(r.get("result", "")), fc.name)[0])
                if _status == _ToolStatus.SUCCESS:
                    r["result"] = (f"{r.get('result', '')}\n[NEXT: if the user's request has further steps, "
                                   "make the next tool call NOW. Do not stop, narrate or ask permission until "
                                   "every step is done, then give one short final answer.]")
                else:      # a later step must never run on top of one that did not happen
                    r["result"] = (f"{r.get('result', '')}\n[RESULT: this step is NOT complete ({_status.value}). Do not run any later step that "
                                   "depends on it and do not say it is done. Tell the user plainly what happened.]")
            if isinstance(r, dict) and not r.get("silent"):
                emo, tone = _emotion.STATE.after_tool(fc.name, raw_result, current_mood=getattr(self, "_voice_mood", ""))
                if tone:
                    r["result"] = f"{r.get('result', '')}\n[TONE: {tone}]"
                if emo:
                    self._brain.emote(emo, 0.75)
        except Exception:
            pass
        return fr

    async def _execute_tool_inner(self, fc) -> types.FunctionResponse:
        name = fc.name
        from collections.abc import Mapping
        from core.tool_runtime import coerce_args
        from core.tool_schema import validate
        from core.prime.router import discussing_project
        raw = fc.args
        if raw is not None and not isinstance(raw, Mapping):
            return types.FunctionResponse(id=fc.id, name=name, response={"result": "Invalid tool arguments.", "status": "failed"})
        args = dict(raw or {})
        declaration = next((d for d in TOOL_DECLARATIONS if d["name"] == name), None)
        if declaration:
            args = coerce_args(declaration, args)
            schema = {**declaration.get("parameters", {}), "additionalProperties": False}
            error = validate(args, schema)
            if error:
                return types.FunctionResponse(id=fc.id, name=name, response={"result": "Invalid tool call. " + error, "status": "failed"})
        question = getattr(self, "_prime_voice_question", "")
        if question and discussing_project(question) and name != "consult_specialists":
            return types.FunctionResponse(id=fc.id, name=name, response={"result": "Answer the project question in words.", "status": "needs_input"})

        print(f"[JARVIS] 🔧 {name}")
        self._pipeline_stage("10", "TOOL_EXECUTION_STARTED", f"name={name}")
        self.ui.set_state("THINKING")

        # Teach Mode is recording the user's own demonstration: JARVIS watches and must not operate the PC or grab the screen.
        from core.tool_runtime import teach_gate as _teach_gate
        _held = _teach_gate(name, args)
        if _held:
            print(f"[JARVIS] 📤 {name} → held during Teach Mode")
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            self._pipeline_stage("11", "TOOL_EXECUTION_COMPLETED", f"name={name} held=teach_mode")
            return types.FunctionResponse(id=fc.id, name=name, response={"result": _held})

        if name == "consult_specialists":
            from core.prime.desktop import consult
            question = getattr(self, "_prime_voice_question", "")
            self._prime_voice_question = ""
            reply = None
            if question and not args and not self.ui.muted:
                cancel = threading.Event()
                self._prime_voice_cancel = cancel
                try:
                    reply = await consult(question, cancel)
                    if reply and not cancel.is_set():
                        sink = self._brain.sink("popup", title="Specialist answer", question=question[:500])
                        sink.begin()
                        sink.end(reply)
                finally:
                    cancel.set()
                    self._prime_voice_cancel = None
            from core.brain import make_spoken
            return types.FunctionResponse(id=fc.id, name=name, response={
                "result": make_spoken(reply) if reply else "No specialist objective was identified in the current transcript.",
                "silent": True})

        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] 💾 save_memory: {category}/{key} = {value}")
            if not self.ui.muted:
                self.ui.set_state("LISTENING")
            self._pipeline_stage("11", "TOOL_EXECUTION_COMPLETED", f"name={name} silent=True")
            return types.FunctionResponse(
                id=fc.id, name=name,
                response={"result": "ok", "silent": True}
            )

        loop   = asyncio.get_event_loop()
        result = "Done."

        try:
            if name == "recall_memory":
                # Local file search: no network, no second model. Kept out of
                # the executor deliberately — it is a dictionary scan over a few
                # hundred short strings, and a thread hop would cost more than
                # the work itself.
                result = search_memory(args.get("query", ""), limit=8)

            elif name == "undo":
                if str(args.get("action", "")).lower().strip() == "list":
                    items = undo_stack.history()
                    result = ("Things I can undo, most recent first:\n"
                              + "\n".join(f"{i+1}. {t}" for i, t in enumerate(items))
                              ) if items else "I have not changed anything I can undo yet."
                else:
                    result = await loop.run_in_executor(None, undo_stack.undo_last)

            elif name == "screen_process":
                _direct = await loop.run_in_executor(None, self._screen_read, args)
                if _direct is not None:
                    result = _direct
                    if str(args.get("angle", "screen")).lower() != "camera" and not self._own_window_active():
                        self._mirror_next("From your screen", str(args.get("text") or ""), min_chars=45)
                else:
                    # legacy realtime-video path — only when no vision provider could be reached
                    if self._vision_busy and (time.monotonic() - self._vision_last_time) > 25.0:
                        self._vision_busy = False     # a stuck flag used to block EVERY later look
                    import time as _t_mod
                    _now = _t_mod.monotonic()
                    _cooldown = 4.0  # seconds — covers echo window after speaking ends
                    if self._vision_busy or (_now - self._vision_last_time) < _cooldown:
                        _wait = max(0, _cooldown - (_now - self._vision_last_time))
                        print(f"[Vision] ⏳ Cooldown active ({_wait:.1f}s remaining) — ignoring duplicate call")
                        result = "Vision is still processing the previous request. I will not call this again."
                    else:
                        self._vision_busy      = True
                        self._vision_last_time = _now
                        angle     = args.get("angle", "screen").lower()
                        user_text = args.get("text", "What do you see?")
                        if angle == "camera":
                            img_b, mime_t = await loop.run_in_executor(None, _capture_camera)
                            self.ui.start_camera_stream()
                            self._vision_cam_active = True
                            print(f"[Vision] 📷 Camera: {len(img_b):,} bytes")
                            _stall = "camera"
                        else:
                            img_b, mime_t = await loop.run_in_executor(None, _capture_screen)
                            print(f"[Vision] 🖥️  Screen: {len(img_b):,} bytes")
                            _stall = "screen"
                        self._pending_vision = (img_b, mime_t, user_text, angle)
                        result = (
                            f"[VISION_ACTIVE] {_stall.capitalize()} captured. "
                            f"Immediately say ONE short natural sentence in the user's own language, "
                            f"telling them you are looking at their {_stall} right now. "
                            f"Do NOT describe or guess content — the actual image arrives in the NEXT message."
                        )

            elif name == "close_camera":
                self.ui.stop_camera_stream()
                result = "Camera closed."

            elif name == "system_status":
                r = await loop.run_in_executor(None, get_system_status)
                result = str(r)

            elif name == "manage_monitor":
                action = args.get("action", "").lower().strip()
                topic  = args.get("topic", "").strip()
                if action == "add" and topic:
                    result = await asyncio.to_thread(add_monitor, topic)
                elif action == "remove" and topic:
                    result = await asyncio.to_thread(remove_monitor, topic)
                elif action == "list":
                    topics = await asyncio.to_thread(list_monitors)
                    result = ("Monitoring: " + ", ".join(topics)) if topics else "No topics are being monitored."
                else:
                    result = "Specify action (add/remove/list) and a topic."

            elif name == "mute_assistant":
                self._mute_by_voice()
                result = "Microphone muted. I have stopped listening."

            elif name == "shutdown_jarvis":
                self.ui.write_log("SYS: Shutdown requested.")
                async def _do_shutdown():
                    await self._save_session_summary()
                    if self.session:
                        try:
                            await self._inject_text("Say a brief natural goodbye to the user.")
                        except Exception:
                            pass
                    await asyncio.sleep(1.5)
                    import os as _os
                    _os._exit(0)
                asyncio.create_task(_do_shutdown())

            elif self._action_registry.has(name):
                # file_processor: fall back to the currently-uploaded file when none is given
                if name == "file_processor" and not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                _ctx = {"player": self.ui, "speak": self.speak,
                        "response": None, "session_memory": None}
                r = await loop.run_in_executor(None, lambda: self._action_registry.run(name, args, _ctx))
                result = r or "Done."
                # web_search: mirror results to the on-screen content panel
                if (name == "web_search" and r
                        and not r.startswith("No results")
                        and not r.startswith("Search failed")):
                    _mode  = args.get("mode", "search")
                    _query = args.get("query") or ", ".join(args.get("items", []))
                    _label = f"{_mode.upper()} — {_query[:38]}" if _query else _mode.upper()
                    self.ui.show_content(_label, r)

            else:
                if self._plugin_registry.has(name):
                    r = await loop.run_in_executor(
                        None,
                        lambda: self._plugin_registry.run(name, args, player=self.ui, session_memory=None)
                    )
                    result = r or "Done."
                elif _BUS.integration_registry is not None and _BUS.integration_registry.has(name):
                    r = await loop.run_in_executor(None, lambda: _BUS.integration_registry.run(name, args))
                    result = r or "Done."
                else:
                    result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)

        if not self.ui.muted:
            self.ui.set_state("LISTENING")

        print(f"[JARVIS] Tool completed: {name}")
        self._pipeline_stage("11", "TOOL_EXECUTION_COMPLETED", f"name={name} chars={len(str(result))}")
        return types.FunctionResponse(
            id=fc.id, name=name,
            response=({"result": str(result), "status": result.result.status.value,
                       "verification_status": result.result.verification_status, "exit_code": result.result.exit_code}
                      if hasattr(result, "result") and hasattr(result.result, "status") else {"result": result})
        )

    async def _transmit_push_audio(self, session, take):
        if take.session is not session or time.monotonic() - take.started > 14:
            return
        sent = False
        for start in range(0, len(take.pcm), 8000):
            if self._push_session() is not session or not self._ultimate.state.push_mode or take.cancelled:
                break
            await session.send_realtime_input(audio=types.Blob(
                data=bytes(take.pcm[start:start + 8000]), mime_type="audio/pcm;rate=16000"))
            sent = True
        if sent and self.session is session and not self._session_closed.is_set():
            self.metrics.mark_endpoint_sent()
            await session.send_realtime_input(audio_stream_end=True)

    async def _send_realtime(self, session):
        """Streams live audio chunks from out_queue to the active Gemini Live session."""
        print("[JARVIS Conn] 📤 Realtime audio transmitter started.")
        first_mic_sent = False
        while self.session is session and not self._session_closed.is_set():
            try:
                try:
                    queue = self.out_queue
                    msg = await asyncio.wait_for(queue.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue

                if self.session is not session or self._session_closed.is_set():
                    break

                # Reject pre-mute audio even after a rapid manual unmute.
                if self.ui.muted or queue is not self.out_queue or self._greeting_in_progress:
                    if msg.get("type") == "push_audio":
                        self._ultimate.voice.sent(msg["take"])
                    continue

                if msg.get("type") == "push_audio":
                    take = msg["take"]
                    try:
                        await self._transmit_push_audio(session, take)
                    finally:
                        self._ultimate.voice.sent(take)
                    continue
                if getattr(self, "_ultimate", None) is not None and self._ultimate.state.push_mode and not msg.get("from_phone"):
                    continue
                if msg.get("type") == "vad_end":
                    self.metrics.mark_endpoint_sent()
                    # Hybrid VAD: client silence means "utterance complete". The
                    # previous loop discarded this marker, so Gemini kept the
                    # turn open forever while we kept streaming ambient PCM.
                    try:
                        await session.send_realtime_input(audio_stream_end=True)
                        self._pipeline_stage("05", "GEMINI_AUDIO_SENT", "audio_stream_end=True")
                    except Exception as e:
                        print(f"[JARVIS Conn] ⚠️ audio_stream_end failed: {e}")
                    continue

                data = msg.get("data") or b""
                mime = msg.get("mime_type", "audio/pcm;rate=16000")
                if self._pipe_sent_count == 0 or self._pipe_sent_count % 50 == 0:
                    self._pipeline_stage(
                        "04",
                        "AUDIO_CHUNK_DEQUEUED",
                        f"bytes={len(data)} q={self.out_queue.qsize()}",
                    )
                await session.send_realtime_input(
                    audio=types.Blob(
                        data=data,
                        mime_type=mime,
                    )
                )
                self._pipe_sent_count += 1
                if not first_mic_sent:
                    first_mic_sent = True
                    self._diag_log("📤 [Realtime] First microphone audio chunk transmitted to server")
                    self._pipeline_stage("05", "GEMINI_AUDIO_SENT", f"bytes={len(data)} mime={mime} rate={SEND_SAMPLE_RATE}")
                elif self._pipe_sent_count % 50 == 0:
                    self._pipeline_stage("05", "GEMINI_AUDIO_SENT", f"chunks={self._pipe_sent_count} q={self.out_queue.qsize()}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                err_str = str(e).lower()
                print(f"[JARVIS Conn] ⚠️ Realtime send error: {e}")
                if any(k in err_str for k in ["closed", "connection", "broken pipe", "reset", "abort"]):
                    self.request_reconnect(keep_context=True, reason="send_realtime_connection_error")
                    self._session_closed.set()
                    break
                await asyncio.sleep(0.05)
        print("[JARVIS Conn] 📤 Realtime audio transmitter stopped.")

    async def _run_mic_pipeline(self):
        """Long-lived, ultra-stable microphone capture and health supervisor.

        Runs continuously across Gemini session reconnects.
        Monitors hardware health, detects stalls, and auto-recovers with multi-tier fallback.
        """
        loop = asyncio.get_event_loop()
        self._last_mic_frame_time = time.monotonic()
        self._last_nonzero_time = time.monotonic()
        self._pipe_nonzero_frames = 0
        self._pipe_zero_frames = 0
        self._pipe_overflow_count = 0
        # 13 Nov 2026: who is talking is decided by core/voice_gate.py. The old fixed numbers (speech threshold capped at
        # 1500, interruption at 2400) sat below this room's own level, so the room counted as the user speaking.
        self._gate = _voice_gate.VoiceGate()
        if getattr(self, "_out_meter", None) is None:
            self._out_meter = _OutputMeter().start()      # what the PC itself is playing (music JARVIS started)
        from collections import deque as _deque
        self._preroll = _deque(maxlen=16)     # preserve the first syllable while confirming speech
        self._pipe_dropped = 0
        self._pipe_drop_log = 0.0

        def _safe_enqueue(queue, chunk):
            if self.ui.muted or queue is not self.out_queue:
                return
            if (self.session is None or self._session_closed.is_set()) and not self._quiet_reconnect:
                return
            # Only the event loop touches this queue. Keep the newest audio under load.
            if queue.full():
                queue.get_nowait()
                self._pipe_dropped += 1
                now = time.monotonic()
                if now - self._pipe_drop_log >= 5.0:
                    print(f"[JARVIS Queue] Dropped {self._pipe_dropped} old microphone chunks")
                    self._pipe_drop_log, self._pipe_dropped = now, 0
            queue.put_nowait(chunk)
            self._pipe_enq_count += 1
            if chunk.get("type") == "vad_end":
                self._pipeline_stage("03", "AUDIO_CHUNK_ENQUEUED", "type=vad_end")
            elif self._pipe_enq_count == 1 or self._pipe_enq_count % 50 == 0:
                size = len(chunk["data"])
                self._pipeline_stage("03", "AUDIO_CHUNK_ENQUEUED",
                                     f"bytes={size} n={self._pipe_enq_count} q={queue.qsize()}")

        def callback(queue, indata, frames, time_info, status):
            if self.ui.muted or queue is not self.out_queue:
                return
            try:
                self._last_mic_frame_time = time.monotonic()
                self._pipe_cb_count += 1
                # A callback only proves the stream is alive. Track separately
                # whether the frames carry any signal at all (all-zero frames =
                # muted / privacy-blocked / wrong endpoint).
                if indata.any():
                    self._last_nonzero_time = self._last_mic_frame_time
                    self._pipe_nonzero_frames += 1
                else:
                    self._pipe_zero_frames += 1
                if status:
                    overflow = bool(getattr(status, "input_overflow", False))
                    if overflow:
                        self._pipe_overflow_count += 1   # reported in the 2 s summary below
                    else:
                        print(f"[JARVIS Mic] ⚠️ InputStream status: {status}")

                ultimate = getattr(self, "_ultimate", None)
                if ultimate is not None and ultimate.state.push_mode:
                    self._preroll.clear()
                    if self._user_speaking:
                        self._user_speaking = False
                        self._gate.reset_utterance()
                    if (ultimate.state.recording and self._push_session() is not None and not self._is_speaking
                            and not self._greeting_in_progress and time.monotonic() - self._playback_end_time >= .22):
                        if ultimate.voice.frame(self.session, indata.tobytes()):
                            self.ui.set_audio_level(_pcm_level(indata))
                    return

                # ── Wake-word gate ───────────────────────────────────────────
                if self._wake_enabled and not self._awake:
                    # Learn the room locally while asleep so the first command after the wake word
                    # does not spend its first second calibrating the speech gate. Never queue this audio.
                    gate = self._gate
                    gate.note_output(self._out_meter.level())
                    gate.observe(*_voice_gate.measure(indata))
                    gate.reset_utterance()
                    self._user_speaking = False
                    self._preroll.clear()
                    det = self._wake_detector
                    if det is not None:
                        det.feed(indata)
                    return

                # Loudness of this chunk (rms) and how much of it lies above 1 kHz (presence: a near voice has it,
                # sound from across the room has lost it).
                gate = self._gate
                try:
                    rms, presence = _voice_gate.measure(indata)
                    nbytes = int(getattr(indata, "nbytes", 0) or 0)
                except Exception:
                    rms, presence = 0.0, 0.0
                    nbytes = 0
                gate.note_output(self._out_meter.level())

                now = time.monotonic()
                if self._pipe_cb_count == 1 or (now - self._pipe_last_cb_log) >= 2.0:
                    self._pipe_last_cb_log = now
                    self._pipeline_stage(
                        "02",
                        "AUDIO_CALLBACK_RECEIVED",
                        f"n={self._pipe_cb_count} frames={frames} bytes={nbytes} rms={rms:.1f} active_stream=True "
                        f"nonzero={self._pipe_nonzero_frames} zero={self._pipe_zero_frames} "
                        f"overflow={self._pipe_overflow_count} floor={gate.floor:.0f} thr={gate.threshold:.0f} "
                        f"presence={presence:.0f}/{gate.presence_threshold:.0f} loud={int(gate.loud)} pc_out={gate.output:.2f} "
                        f"q={self.out_queue.qsize() if self.out_queue else -1}",
                    )

                # ── Initial greeting gate ────────────────────────────────────
                if self._greeting_in_progress:
                    # 800 as before in a quiet room; in a loud one the room itself must not end the greeting.
                    greet_thr = max(800.0, gate.quiet_level.p90 * 2.0, gate.floor * 3.0, gate.expected_echo * 2.2)
                    if rms > greet_thr and (not gate.loud or presence > gate.presence_threshold):
                        self._greeting_in_progress = False
                        # interrupt() drains asyncio queues + touches the UI: run it on the loop
                        if loop and not loop.is_closed():
                            loop.call_soon_threadsafe(self.interrupt, "user_voice_during_greeting")
                    else:
                        if not self._is_speaking:
                            gate.observe(rms, presence)       # learn the room before the first command
                        return

                with self._speaking_lock:
                    jarvis_speaking = self._is_speaking

                in_echo_hangover = (now - getattr(self, "_playback_end_time", 0.0)) < 0.350
                # While a tool runs (opening Chrome/Spotify, searching...) the PC itself makes noise:
                # launch sounds, auto-playing music, keyboard clicks. Streamed to Gemini, that is heard
                # as the user talking, which cancels the task halfway. Same gate as speaking.
                tool_busy = getattr(self, "_tool_busy", 0) > 0 or now < getattr(self, "_tool_quiet_until", 0.0)

                # ── ACOUSTIC ECHO PROTECTION & ADAPTIVE BARGE-IN ────────────
                if jarvis_speaking or in_echo_hangover or tool_busy:
                    self._preroll.clear()
                    self._user_speaking = False
                    gate.reset_utterance()
                    if tool_busy and not jarvis_speaking and not in_echo_hangover:
                        gate.observe(rms, presence)           # the room (and any music the task started) keeps being learned

                    # Genuine barge-in detection:
                    if jarvis_speaking or tool_busy:
                        spk_ref = getattr(self, "_last_speaker_rms", 0.0)
                        # Was max(2400, speaker x 1.5): fixed, and below this room's own level, so the room and the
                        # music a task had just started "interrupted" JARVIS (43 times on 13 Nov). Now also relative
                        # to the room's peaks and to what the PC itself is playing.
                        barge_in_thresh = gate.barge_threshold(spk_ref, jarvis_speaking)
                        if gate.is_interruption(rms, presence, spk_ref, jarvis_speaking):
                            self._barge_in_frames_count += 1
                            if self._barge_in_frames_count >= (10 if gate.loud else 8):
                                self._barge_in_frames_count = 0
                                print(f"[JARVIS] 🗣️ Genuine user voice barge-in detected (Mic RMS: {rms:.1f} > Threshold: {barge_in_thresh:.1f})")
                                if loop and not loop.is_closed():
                                    loop.call_soon_threadsafe(self.interrupt, "voice_barge_in")
                        else:
                            self._barge_in_frames_count = 0
                    return

                self._barge_in_frames_count = 0

                # ── NORMAL LISTENING & CLIENT HYBRID VAD ────────────────────
                if not self._phone_active:
                    data = indata.tobytes()
                    # Hold idle audio in every room. Continuing ambient PCM immediately after audio_stream_end
                    # reopens the stream and lets background sound interfere with the pending response.
                    # Flush the short preroll on speech onset so detecting speech does not clip the first word.
                    was_speaking = self._user_speaking
                    v = gate.feed(rms, presence)
                    if not was_speaking:
                        self._preroll.append(data)
                    elif loop and not loop.is_closed():
                        loop.call_soon_threadsafe(
                            _safe_enqueue, queue,
                            {"data": data, "mime_type": "audio/pcm;rate=16000"}
                        )

                    # End of the utterance = 0.64 s without the user's voice -> audio_stream_end, so the reply starts
                    # without waiting for the server to notice. In a loud room an "utterance" that runs 15 s without
                    # a pause is the room, not a sentence: it is closed too (v.forced).
                    if v.started:
                        self._user_speaking = True
                        self.metrics.mark_speech_start()
                        if self._preroll and loop and not loop.is_closed():
                            for _d in list(self._preroll):
                                loop.call_soon_threadsafe(
                                    _safe_enqueue, queue, {"data": _d, "mime_type": "audio/pcm;rate=16000"})
                            self._preroll.clear()
                    if v.ended:
                        self._user_speaking = False
                        self.metrics.mark_speech_endpoint()
                        if v.forced:
                            print(f"[JARVIS Mic] 🔇 15 s of unbroken sound in a loud room (level {rms:.0f}) — treated as "
                                  "background, not speech; listening threshold raised while the room is re-learned")
                        if loop and not loop.is_closed():
                            loop.call_soon_threadsafe(
                                _safe_enqueue, queue,
                                {"type": "vad_end"}
                            )

                    try:
                        self.ui.set_audio_level(_pcm_level(indata))
                    except Exception:
                        pass
                else:
                    self._preroll.clear()                # never replay audio retained before mute/phone takeover
                    gate.reset_utterance()                # muted mid-sentence: nothing half-open when listening resumes
                    gate.observe(rms, presence)          # keep the room estimate current without sending audio
                    self._user_speaking = False
            except Exception as e:
                self._pipe_cb_errors += 1
                if self._pipe_cb_errors <= 5 or self._pipe_cb_errors % 50 == 0:
                    print(f"[JARVIS Mic] ❌ AUDIO_CALLBACK exception #{self._pipe_cb_errors}: {e}")

        def _open_mic(dev, queue):
            # Blocksize 512 at 16kHz delivers exact 32ms frames without forcing unstable driver micro-buffers
            return sd.InputStream(
                samplerate=SEND_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SIZE,
                device=dev,
                callback=partial(callback, queue),
            )

        consecutive_mic_failures = 0
        silent_recovery_tried = False   # one reopen per silence episode, never a restart loop
        seen_nonzero = 0                # nonzero-frame count when the guard was last re-armed
        while True:
            self._mic_restart_event.clear()
            if self.ui.muted:
                await self._mic_restart_event.wait()
                continue
            queue = self.out_queue
            stream = None
            try:
                _mic_name = get_input_device()
                refresh_needed = consecutive_mic_failures > 0
                _mic_dev = audio_devices.resolve(_mic_name, "input", refresh=refresh_needed)

                opened = False
                # Tier 1: Open configured device if specified
                if _mic_dev is not None:
                    try:
                        print(f"[JARVIS Mic] 🎤 Opening input stream (device: {_mic_name})")
                        stream = _open_mic(_mic_dev, queue)
                        opened = True
                    except Exception as e_cfg:
                        print(f"[JARVIS Mic] ⚠️ Configured mic '{_mic_name}' failed: {e_cfg} — falling back to system default")
                        self.ui.write_log(f"SYS: Microphone '{_mic_name}' unavailable — using system default.")

                # Tier 2: Open system default input device
                if not opened:
                    try:
                        print(f"[JARVIS Mic] 🎤 Opening input stream (device: System Default)")
                        stream = _open_mic(None, queue)
                        opened = True
                    except Exception as e_def:
                        print(f"[JARVIS Mic] ⚠️ System default mic failed: {e_def} — scanning for hardware fallback...")

                # Tier 3: Scan all audio endpoints for ANY working input device at 16kHz
                if not opened:
                    try:
                        for idx, d in enumerate(sd.query_devices()):
                            if d.get("max_input_channels", 0) > 0:
                                try:
                                    stream = _open_mic(idx, queue)
                                    opened = True
                                    dev_label = d.get("name", f"device #{idx}")
                                    print(f"[JARVIS Mic] 🎤 Hardware fallback succeeded: '{dev_label}' (index {idx})")
                                    self.ui.write_log(f"SYS: Connected to fallback microphone: {dev_label}")
                                    break
                                except Exception:
                                    continue
                    except Exception as e_scan:
                        print(f"[JARVIS Mic] ⚠️ Audio scan failed: {e_scan}")

                if not opened or stream is None:
                    raise RuntimeError("No usable audio input device could be opened at 16000 Hz")

                if self.ui.muted or queue is not self.out_queue:
                    continue
                stream.start()
                consecutive_mic_failures = 0
                self._last_mic_frame_time = time.monotonic()
                self._last_nonzero_time = time.monotonic()
                self._pipe_cb_count = 0
                self._pipe_last_cb_log = 0.0
                self._mic_device_label = _mic_name or "System Default"
                try:
                    dev_info = stream.device
                except Exception:
                    dev_info = self._mic_device_label
                self._diag_log(f"🎤 [Mic] Microphone stream started (device: {self._mic_device_label})")
                self._pipeline_stage(
                    "01",
                    "MICROPHONE_STREAM_ACTIVE",
                    f"device={self._mic_device_label} index={dev_info} rate={SEND_SAMPLE_RATE} channels={CHANNELS} dtype=int16 block={CHUNK_SIZE} active={stream.active}",
                )
                print("[JARVIS Mic] 🎤 Microphone stream active and healthy.")

                # Health watchdog loop
                stall_warned = False
                while True:
                    try:
                        await asyncio.wait_for(self._mic_restart_event.wait(), timeout=0.5)
                        break
                    except asyncio.TimeoutError:
                        pass
                    if self.ui.muted or queue is not self.out_queue:
                        break

                    if not stream.active:
                        print("[JARVIS Mic] ⚠️ Microphone stream became inactive!")
                        break

                    # While Jarvis is speaking or in greeting/echo hangover:
                    # Keep refreshing _last_mic_frame_time because the user is listening, not speaking,
                    # and Windows Audio ducking or driver silence-suppression may pause callbacks.
                    with self._speaking_lock:
                        is_busy = self._is_speaking or self._greeting_in_progress
                    now = time.monotonic()
                    if is_busy or (now - getattr(self, "_playback_end_time", 0.0)) < 0.5:
                        self._last_mic_frame_time = now
                        self._last_nonzero_time = now
                        stall_warned = False
                        continue

                    # Stream alive and callbacks arriving, but every sample is 0:
                    # the mic is muted/blocked or the wrong endpoint was opened.
                    if self._pipe_nonzero_frames != seen_nonzero:
                        # real signal arrived since the last check: re-arm the guard
                        seen_nonzero = self._pipe_nonzero_frames
                        silent_recovery_tried = False
                    elif (now - self._last_nonzero_time) > 10.0 and not silent_recovery_tried:
                        silent_recovery_tried = True
                        print("[JARVIS Mic] ⚠️ Stream is delivering only digital silence (all-zero samples) for 10s — "
                              "check Windows mute / Settings > Privacy > Microphone / selected input. Reopening once.")
                        self.ui.write_log("SYS: Microphone is delivering only silence — check mute/privacy settings.")
                        break

                    # Resilient Watchdog: 8.0s threshold with soft warning before restart
                    silence_duration = now - self._last_mic_frame_time
                    if silence_duration > 8.0:
                        print(f"[JARVIS Mic] ⚠️ Microphone frame delivery stalled ({silence_duration:.1f}s > 8s) — auto-recovering...")
                        break
                    elif silence_duration > 5.0 and not stall_warned:
                        stall_warned = True
                        print(f"[JARVIS Mic] ℹ️ Mic buffer idle ({silence_duration:.1f}s)")

            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_mic_failures += 1
                # Fast, capped backoff: max 1.5s delay so mic re-attaches almost immediately
                backoff = min(1.5, 0.3 * consecutive_mic_failures)
                print(f"[JARVIS Mic] ❌ Microphone error ({e}) — retrying in {backoff:.1f}s...")
                if consecutive_mic_failures <= 2:
                    self.ui.write_log(f"SYS: Microphone reconnecting in {backoff:.1f}s...")
                await asyncio.sleep(backoff)
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                    except Exception:
                        pass
                    try:
                        stream.close()
                    except Exception:
                        pass
                self._diag_log("🎤 [Mic] Microphone stream closed")
                print("[JARVIS Mic] 🎤 Microphone stream closed.")
                self._preroll.clear()
                self._gate.reset_utterance()
                self._user_speaking = False
                self._barge_in_frames_count = 0
                # CRITICAL: Allow Windows kernel audio endpoint & PortAudio to fully release device
                await asyncio.sleep(0.25)

    async def _receive_turns(self, session):
        """Yield server messages for the whole life of the session.

        google-genai's session.receive() stops after ONE completed model turn
        (it breaks on turn_complete). Iterating it once meant the receiver — and
        with it the sender, via _session_closed — died after the first reply, so
        the 2nd command was never transmitted or answered. Re-enter receive()
        for every turn. A pass that yields nothing means the stream is over."""
        while self.session is session and not self._session_closed.is_set():
            got_message = False
            async for response in session.receive():
                got_message = True
                yield response
            if not got_message:
                return

    def _is_idle(self, quiet: float = 1.5) -> bool:
        """True when nobody is talking and nothing is running — the safe moment to refresh the connection."""
        try:
            q = getattr(self, "audio_in_queue", None)
            return (not self._is_speaking and not getattr(self, "_tool_busy", 0) and not self._tool_tasks
                    and not getattr(self, "_user_speaking", False) and (q is None or q.empty())
                    and time.monotonic() - getattr(self, "_last_user_speech", 0.0) > quiet)
        except Exception:
            return True

    async def _handle_tool_calls(self, session, calls):
        """Run the model's tool calls OFF the websocket reader. Tools can take minutes; while the old inline version
        waited, nothing read the socket, so keepalive replies went unread and the link dropped mid-task."""
        try:
            done = []
            for fc in calls:
                if getattr(fc, "id", None) in self._cancelled_calls:
                    print(f"[JARVIS] ↩️ Tool call '{fc.name}' was cancelled by the server — skipped.")
                    continue
                done.append((fc, await self._execute_tool(fc)))
            ready = [fr for fc, fr in done if getattr(fc, "id", None) not in self._cancelled_calls]
            if not ready:
                return
            if self.session is session and not self._session_closed.is_set():
                try:
                    await session.send_tool_response(function_responses=ready)
                    return
                except Exception as e:
                    print(f"[JARVIS] ⚠️ Could not deliver the tool result ({type(e).__name__}: {e}) — will report it after reconnecting.")
            for fr in ready:
                r = fr.response if isinstance(fr.response, dict) else {}
                self._orphan_results.append((fr.name, str(r.get("result", ""))[:700]))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[JARVIS] ❌ Tool task failed: {type(e).__name__}: {e}")

    async def _announce_orphans(self):
        """A task finished while the connection was being refreshed — tell the user the outcome."""
        await asyncio.sleep(1.5)
        items, self._orphan_results = self._orphan_results[:], []
        if not items or not self.session:
            return
        note = " | ".join(f"{n}: {r}" for n, r in items)[:1200]
        try:
            await self._inject_text("[TASK_RESULT] While the connection was refreshing, your earlier request finished. "
                                    f"Result: {note}\nTell the user the outcome in one short natural sentence.")
        except Exception as e:
            print(f"[JARVIS] could not announce the late result: {e}")

    async def _graceful_goaway(self, session, left):
        """The server announced it will close the connection soon. Finish the sentence / task first, THEN reconnect."""
        if self._goaway_pending:
            return
        self._goaway_pending = True
        try:
            budget = max(3.0, min((left if left is not None else 30.0) - 6.0, 40.0))
            t0 = time.monotonic()
            while time.monotonic() - t0 < budget and self.session is session and not self._is_idle(quiet=1.0):
                await asyncio.sleep(0.25)
            if self.session is session:
                self.request_reconnect(keep_context=True, reason="server_go_away")
        finally:
            self._goaway_pending = False

    async def _run_keepalive(self, session):
        """Gemini closes a session (1008 'client inactivity') when the client sends nothing for two minutes. Nothing
        is sent while a tool runs, while asleep, or between words in a noisy room, so quietly send a sliver of
        silence whenever the line has been idle. Silence carries no speech, so it can't trigger or interrupt a turn."""
        silence = types.Blob(data=b"\0" * 1024, mime_type="audio/pcm;rate=16000")
        seen, last = self._pipe_sent_count, time.monotonic()
        while self.session is session and not self._session_closed.is_set():
            await asyncio.sleep(2.0)
            now = time.monotonic()
            if self._pipe_sent_count != seen:
                seen, last = self._pipe_sent_count, now
                continue
            if now - last < 10.0:
                continue
            try:
                await session.send_realtime_input(audio=silence)
                last = now
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[JARVIS Conn] keepalive could not send: {type(e).__name__}: {e}")
                return

    async def _run_conn_badge(self):
        """The chat's status badge only changes for a real outage. A brief session refresh stays 'connected'."""
        shown = ""
        while True:
            await asyncio.sleep(1.0)
            if not self._ever_connected:
                continue
            if self.session is not None:
                state = "connected"
            elif self._net_offline:
                state = "offline"
            else:
                state = "reconnecting" if time.monotonic() - self._session_lost_at > 6.0 else "connected"
            if state != shown:
                shown = state
                fn = getattr(self.ui, "set_connection_status", None)
                if fn:
                    try:
                        fn(state)
                    except Exception:
                        pass

    async def _forever(self, name: str, factory):
        """Keep one background service alive: an unexpected error restarts that service instead of taking down
        the microphone, the speaker and the connection with it."""
        while True:
            try:
                await factory()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[JARVIS] ⚠️ Service '{name}' crashed ({type(e).__name__}: {e}) — restarting it.")
                traceback.print_exc()
                await asyncio.sleep(1.0)

    async def _run_session_rotation(self, session, t0: float):
        """Refresh the link at a QUIET moment before the server's ~10-minute connection limit cuts it off in the
        middle of a sentence or a task (context is kept through session resumption)."""
        try:
            limit = float(get_pref("session_rotate_seconds", 510))
        except Exception:
            limit = 510.0
        while self.session is session and not self._session_closed.is_set():
            await asyncio.sleep(3.0)
            reg = _BUS.integration_registry
            if (reg is not None and getattr(self, "_integration_tools", None) is not None
                    and reg.revision != self._integration_revision and self._is_idle(quiet=3.0)):
                self._integration_revision = reg.revision
                if reg.get_tool_declarations() != getattr(self, "_integration_tools", None):
                    self._quiet_reconnect = True
                    self.request_reconnect(keep_context=False, reason="integration_tools_changed")
                    return
            if limit <= 0:
                continue
            age = time.monotonic() - t0
            if age >= limit and self._is_idle(quiet=3.0):
                print(f"[JARVIS Conn] ♻️ Scheduled refresh after {age:.0f}s (quiet moment).")
                self._quiet_reconnect = True
                self.request_reconnect(keep_context=True, reason="scheduled_refresh")
                return
            if age >= limit + 80 and not getattr(self, "_tool_busy", 0) and not self._tool_tasks:
                print(f"[JARVIS Conn] ♻️ Scheduled refresh after {age:.0f}s (forced, before the server limit).")
                self._quiet_reconnect = True
                self.request_reconnect(keep_context=True, reason="scheduled_refresh")
                return

    async def _receive_audio(self, session):
        """Receives audio, transcripts, and tool calls from Gemini Live session."""
        print("[JARVIS Conn] 👂 Recv started")
        out_buf, in_buf = [], []
        self._voice_mood = ""
        first_server_event = True
        audio_chunks_this_turn = 0

        try:
            async for response in self._receive_turns(session):
                if self.session is not session or self._session_closed.is_set():
                    break

                if first_server_event:
                    first_server_event = False
                    self._pipeline_stage("08", "GEMINI_RESPONSE_RECEIVED", "recv_loop_alive first_server_event")

                if getattr(response, "setup_complete", None) is not None:
                    self._pipeline_stage("08", "GEMINI_RESPONSE_RECEIVED", "setup_complete")

                vad = getattr(response, "voice_activity", None)
                if vad is not None:
                    vat = str(getattr(vad, "voice_activity_type", vad))
                    self._pipeline_stage("06", "GEMINI_USER_ACTIVITY_DETECTED", f"voice_activity={vat}")

                vads = getattr(response, "voice_activity_detection_signal", None)
                if vads is not None:
                    self._pipeline_stage(
                        "06",
                        "GEMINI_USER_ACTIVITY_DETECTED",
                        f"signal={getattr(vads, 'vad_signal_type', vads)}",
                    )

                # 1. Server GoAway check
                if getattr(response, "go_away", None) is not None:
                    _left = _parse_seconds(getattr(response.go_away, "time_left", None) or getattr(response.go_away, "time_to_go", None))
                    print(f"[JARVIS Conn] ⚠️ Server GoAway (time left: {_left}s). Reconnecting at the next quiet moment...")
                    self._quiet_reconnect = True
                    asyncio.create_task(self._graceful_goaway(session, _left))
                    continue

                # 2. Session resumption updates
                _sru = getattr(response, "session_resumption_update", None)
                if _sru is not None:
                    if getattr(_sru, "resumable", False) and getattr(_sru, "new_handle", None):
                        if self._resume_handle is None:
                            print("[JARVIS Conn] 🔗 Session resumption armed")
                        self._resume_handle = _sru.new_handle

                # 3. Audio output chunks
                if response.data:
                    if self._interrupted:
                        pass
                    else:
                        if self._turn_done_event and self._turn_done_event.is_set():
                            self._turn_done_event.clear()
                        _audio_data = response.data
                        audio_chunks_this_turn += 1
                        if audio_chunks_this_turn == 1:
                            self._pipeline_stage("08", "GEMINI_RESPONSE_RECEIVED", f"model_audio bytes={len(_audio_data)}")
                        if self._greeting_in_progress and not getattr(self, "_greeting_audio_started", False):
                            self._greeting_audio_started = True
                            self._diag_log(f"👋 [Greeting] Received first greeting response audio chunk ({len(_audio_data)} bytes)")
                        self.metrics.mark_first_audio_chunk(len(_audio_data))
                        _SLICE = 2400
                        for _i in range(0, len(_audio_data), _SLICE):
                            self.audio_in_queue.put_nowait(_audio_data[_i : _i + _SLICE])

                # 4. Server content (transcriptions, interruptions, turn_complete)
                if response.server_content:
                    sc = response.server_content

                    if getattr(sc, "interrupted", False):
                        self._diag_log("⚡ [Interruption] Server interruption event received (server_content.interrupted=True)")
                        if self._greeting_in_progress:
                            self._diag_log("⚠️ [Interruption] Server interruption signal arrived during initial greeting — isolating greeting playback")
                        else:
                            print("[JARVIS] ⚡ Server confirmed user interruption")
                            self.interrupt(reason="server_interrupted")

                    if getattr(sc, "waiting_for_input", False):
                        self._pipeline_stage("08", "GEMINI_RESPONSE_RECEIVED", "waiting_for_input")

                    if sc.output_transcription and sc.output_transcription.text:
                        txt = _clean_transcript(sc.output_transcription.text)
                        if txt and txt != (out_buf[-1] if out_buf else ""):
                            out_buf.append(txt)
                            self._mirror_feed(txt, in_buf, out_buf)
                            self.metrics.mark_model_first_content()
                            if len(out_buf) == 1:
                                self._pipeline_stage("08", "GEMINI_RESPONSE_RECEIVED", f"model_text chars={len(txt)}")

                    if not self.ui.muted and sc.input_transcription and sc.input_transcription.text:
                        txt = _clean_transcript(sc.input_transcription.text)
                        if txt:
                            # A new user utterance means leftover interrupt-drain is over
                            if self._interrupted:
                                self._interrupted = False
                            in_buf.append(txt)
                            self._last_user_speech = time.monotonic()
                            current_speech = " ".join(in_buf).strip()
                            self._prime_voice_question = current_speech[:8000]
                            mood, strength = _emotion.detect_user_mood(current_speech)
                            if mood != (self._voice_mood or "neutral"):
                                self._brain.emote(_emotion.react_to_user(mood), 0.5 + 0.4 * strength)
                            self._voice_mood = mood
                            self.metrics.mark_input_transcription(current_speech)
                            self._pipeline_stage("07", "USER_TRANSCRIPTION_RECEIVED", f"chars={len(current_speech)}")
                            try:
                                self.ui.set_transcript(current_speech)
                            except Exception:
                                pass

                    # "Mute" can be the first fragment of "mute the speakers".
                    if in_buf and (getattr(sc.input_transcription, "finished", False) or sc.turn_complete
                                   or in_buf[-1].endswith((".", "!", "?"))):
                        command = " ".join(in_buf)
                        if _is_microphone_mute_command(command):
                            self._mute_by_voice()
                            self.ui.write_log(f"You: {command}")
                            in_buf.clear()

                    if sc.turn_complete:
                        self._prime_voice_question = ""
                        if self._turn_done_event:
                            self._turn_done_event.set()
                        audio_chunks_this_turn = 0

                        if self._interrupted:
                            self._interrupted = False
                            _partial = " ".join(out_buf).strip()
                            self._mirror_end(_partial, _emotion.choose(self._voice_mood, _partial)[0])
                            self._voice_mood = ""
                            self._turn_tools = False
                            if _partial:      # this used to be thrown away, so answers sometimes had no text at all
                                self.ui.write_log(f"{self._asst_name}: {_partial} …")
                                self._session_log.append(f"{self._asst_name}: {_partial} …")
                            self._pending_vision = None
                            self._vision_busy = False
                            in_buf = []
                            out_buf = []
                            continue

                        full_in = " ".join(in_buf).strip()
                        if full_in:
                            _emotion.STATE.note_user(self._voice_mood or "neutral")
                            self.ui.write_log(f"You: {full_in}")
                            self._session_log.append(f"User: {full_in}")
                            if self._dashboard:
                                asyncio.create_task(self._dashboard.broadcast({
                                    "type": "log", "speaker": "user",
                                    "text": full_in,
                                    "ts": datetime.now().isoformat(),
                                }))
                        in_buf = []

                        full_out = " ".join(out_buf).strip()
                        emo, level = _emotion.choose(self._voice_mood, full_out)
                        self._voice_mood = ""
                        self._mirror_end(full_out, emo)
                        self._turn_tools = False
                        if full_out:
                            if not self._consume_speak_echo():      # the spoken summary of an answer already shown in full: no duplicate bubble
                                self.ui.write_log(f"{self._asst_name}: {full_out}")
                                self._brain.emote(emo, level)
                            self._session_log.append(f"{self._asst_name}: {full_out}")
                            self._pipeline_stage("12", "FINAL_RESPONSE_RECEIVED", f"chars={len(full_out)}")
                            self._pipeline_stage("13", "RESPONSE_DISPLAYED")
                            if self._dashboard:
                                asyncio.create_task(self._dashboard.broadcast({
                                    "type": "log", "speaker": "jarvis",
                                    "text": full_out,
                                    "ts": datetime.now().isoformat(),
                                }))
                        else:
                            self._pipeline_stage("12", "FINAL_RESPONSE_RECEIVED", "turn_complete")
                        out_buf = []
                        self.metrics.mark_turn_complete(model_text=full_out)

                        # Vision injection
                        if self._pending_vision and self.session:
                            import base64 as _b64
                            img_b, mime_t, question, angle = self._pending_vision
                            self._pending_vision = None
                            b64 = _b64.b64encode(img_b).decode("ascii")
                            print(f"[Vision] 📤 {len(img_b):,} bytes (angle={angle}) → main session")
                            try:
                                # mid-session: realtime image + text (client_content can close the socket on 3.1)
                                await session.send_realtime_input(video=types.Blob(data=img_b, mime_type=mime_t))
                                await session.send_realtime_input(text=question)
                            except (TypeError, ValueError, AttributeError):
                                await session.send_client_content(
                                    turns={"role": "user", "parts": [
                                        {"inline_data": {"mime_type": mime_t, "data": b64}},
                                        {"text": question},
                                    ]},
                                    turn_complete=True,
                                )
                            if self._vision_cam_active:
                                self._vision_cam_active = False
                                self._vision_close_pending = True
                            else:
                                self._vision_busy = False
                        elif self._vision_close_pending:
                            self._vision_close_pending = False
                            self._vision_busy = False
                            async def _cam_close():
                                await asyncio.sleep(2.0)
                                self.ui.stop_camera_stream()
                            asyncio.create_task(_cam_close())

                # 5. Tool calls
                _tcc = getattr(response, "tool_call_cancellation", None)
                if _tcc is not None:
                    for _cid in (getattr(_tcc, "ids", None) or []):
                        self._cancelled_calls.add(_cid)
                if response.tool_call:
                    self._turn_tools = True
                    _calls = list(response.tool_call.function_calls)
                    for _fc in _calls:
                        print(f"[JARVIS] 📞 {_fc.name}")
                        self._pipeline_stage("09", "TOOL_CALL_RECEIVED", f"name={_fc.name}")
                    # Run in the background so the socket keeps being read (a long tool used to freeze this loop).
                    _t = asyncio.create_task(self._handle_tool_calls(session, _calls))
                    self._tool_tasks.add(_t)
                    _t.add_done_callback(self._tool_tasks.discard)

            print("[JARVIS Conn] 👂 Recv stream closed by server.")
            if not self._session_closed.is_set():
                self.request_reconnect(keep_context=True, reason="server_stream_closed")
                self._session_closed.set()

        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[JARVIS Conn] ❌ Recv error: {e}")
            if not self._session_closed.is_set():
                self.request_reconnect(keep_context=True, reason=f"recv_error: {e}")
                self._session_closed.set()
            raise

    async def _run_audio_playback(self):
        """Dedicated, long-lived speaker playback pipeline.

        Runs continuously across session reconnects.
        Manages audio_in_queue, dynamic speaker RMS reference, and device errors.
        """
        loop = asyncio.get_event_loop()

        def _open_spk(dev):
            st = sd.RawOutputStream(
                samplerate=RECEIVE_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SIZE,
                latency="low",
                device=dev,
            )
            st.start()
            return st

        consecutive_spk_failures = 0
        while True:
            stream = None
            try:
                _spk_name = get_output_device()
                _spk_dev = audio_devices.resolve(_spk_name, "output")
                print(f"[JARVIS Play] 🔊 Opening output stream (device: {_spk_name or 'System Default'})")

                try:
                    stream = _open_spk(_spk_dev)
                except Exception as _e:
                    if _spk_dev is not None:
                        print(f"[JARVIS Play] ⚠️ Output device '{_spk_name}' failed: {_e} — using default")
                        self.ui.write_log(f"SYS: Speaker '{_spk_name}' unavailable — using default.")
                        stream = _open_spk(None)
                    else:
                        raise

                consecutive_spk_failures = 0
                first_chunk_played = False
                idle_since = None
                print("[JARVIS Play] 🔊 Speaker stream active and healthy.")

                while True:
                    if self._spk_restart_event.is_set():
                        self._spk_restart_event.clear()
                        print("[JARVIS Play] 🔄 Speaker device change requested — reopening stream.")
                        break

                    try:
                        chunk = await asyncio.wait_for(
                            self.audio_in_queue.get(),
                            timeout=0.08
                        )
                    except asyncio.TimeoutError:
                        if self.audio_in_queue.empty():
                            with self._speaking_lock:
                                was_speaking = self._is_speaking
                            if was_speaking and idle_since is None:
                                idle_since = time.monotonic()
                            # An 80 ms gap is usually network jitter inside ONE reply. Flipping to
                            # "listening" there reopened the mic mid-sentence (self-echo / false
                            # barge-in). Finish immediately once the server said the turn is done,
                            # otherwise only after a gap that is clearly not jitter.
                            _turn_done = bool(self._turn_done_event and self._turn_done_event.is_set())
                            if was_speaking and (_turn_done or (time.monotonic() - idle_since) > 0.6):
                                self.set_speaking(False)
                                self._playback_end_time = time.monotonic()
                                self._last_speaker_rms = 0.0
                                first_chunk_played = False
                                if self._turn_done_event:
                                    self._turn_done_event.clear()
                                self._pipeline_stage("14", "RESPONSE_PLAYBACK_COMPLETED")
                        continue

                    idle_since = None
                    self.set_speaking(True)
                    if not first_chunk_played:
                        self.metrics.mark_first_audio_playback()
                        self._diag_log("🔊 [Playback] Assistant audio playback started")
                        first_chunk_played = True

                    batch = bytearray(chunk)
                    while len(batch) < 4800:
                        try:
                            batch.extend(self.audio_in_queue.get_nowait())
                        except asyncio.QueueEmpty:
                            break

                    raw_bytes = bytes(batch)
                    samples_int16 = np.frombuffer(raw_bytes, dtype=np.int16)
                    if samples_int16.size > 0:
                        self._last_speaker_rms = float(np.sqrt(np.mean(samples_int16.astype(np.float32) ** 2)))
                    else:
                        self._last_speaker_rms = 0.0

                    try:
                        level = _pcm_level(samples_int16)
                        if getattr(self, "_ultimate", None) is not None:
                            self.ui.set_audio_level(level, output=True)
                        else:
                            self.ui.set_audio_level(level)
                    except Exception:
                        pass

                    try:
                        await asyncio.to_thread(stream.write, raw_bytes)
                    except (RuntimeError, asyncio.CancelledError):
                        break

            except asyncio.CancelledError:
                break
            except Exception as e:
                consecutive_spk_failures += 1
                backoff = min(10.0, 1.0 * (2 ** (consecutive_spk_failures - 1)))
                print(f"[JARVIS Play] ❌ Speaker error ({e}) — retrying in {backoff:.1f}s...")
                self.ui.write_log(f"SYS: Speaker error ({e}) — recovering in {backoff:.1f}s...")
                await asyncio.sleep(backoff)
            finally:
                self.set_speaking(False)
                self._playback_end_time = time.monotonic()
                self._last_speaker_rms = 0.0
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
                print("[JARVIS Play] 🔊 Speaker stream closed.")

    # ── Morning briefing ────────────────────────────────────────────────────────

    async def _send_startup_briefing(self) -> None:
        """
        Two-phase briefing with deterministic audio coordination:
          Phase 1 — instant greeting (no tools)
          Phase 2 — news pre-fetched in parallel, delivered ONLY AFTER Phase 1
                    audio playback has completely finished on physical speakers.
        """
        self._greeting_in_progress = True
        self._greeting_audio_started = False
        self._diag_log("👋 [Greeting] Initial greeting sequence starting — mic transmission gated")

        try:
            # Drain any residual microphone chunks from out_queue before greeting starts
            while not self.out_queue.empty():
                try:
                    self.out_queue.get_nowait()
                except Exception:
                    break

            memory   = load_memory()
            identity = memory.get("identity", {})

            def _val(k: str) -> str:
                e = identity.get(k, {})
                return (e.get("value", "") if isinstance(e, dict) else str(e)).strip()

            lang = _val("language")
            name = _val("name")
            time_str = datetime.now().strftime("%H:%M")

            # Start fetching news immediately in parallel
            loop = asyncio.get_event_loop()
            news_future = loop.run_in_executor(None, _fetch_news_sync, "top world news today")

            await asyncio.sleep(0.1)
            if not self.session:
                return

            lang_clause = (f" Speak this greeting in {lang}, then follow the "
                           f"user's own language from their first reply onward."
                           if lang else "")
            name_clause = f" Address the user as {name}." if name else ""

            last = await asyncio.to_thread(pop_last_session)
            session_clause = ""
            if last:
                try:
                    _delta = (datetime.now() - datetime.strptime(last["date"], "%Y-%m-%d")).days
                    _when  = "earlier today" if _delta == 0 else ("yesterday" if _delta == 1 else f"{_delta} days ago")
                except Exception:
                    _when = "last time"
                session_clause = f" Also briefly and naturally mention that {_when}: {last['summary']}"

            p1 = (
                f"Greet the user warmly, mention it is {time_str}, and say you are fetching today's news now.{session_clause} "
                f"Keep it to 2 short sentences max. Do not call any tools.{lang_clause}{name_clause}"
            )

            if self._turn_done_event:
                self._turn_done_event.clear()

            self._diag_log("👋 [Greeting] Sending Phase 1 greeting request to Gemini Live")
            await self._inject_text(p1)
            self.ui.write_log("SYS: Briefing phase 1 (greeting) sent.")

            # Wait for Phase 1 audio playback to COMPLETELY FINISH on physical speakers
            self._diag_log("👋 [Greeting] Waiting for Phase 1 audio playback to complete on speakers...")
            p1_done = await self._wait_for_playback_complete(timeout=12.0)
            self._diag_log(f"👋 [Greeting] Phase 1 playback finished (ok={p1_done})")

            # If session was closed or wake-word put assistant to sleep, exit cleanly
            if not self.session or not self._awake:
                return

            # Phase 2: News delivery (pre-fetched during Phase 1)
            try:
                news_text = await asyncio.wait_for(asyncio.wrap_future(news_future), timeout=4.0)
            except Exception:
                news_text = ""

            lang_str = (f" Speak in {lang} unless the user has since "
                        f"spoken another language, in which case use theirs."
                        if lang else "")

            if news_text and len(news_text) > 60:
                self.ui.show_content("NEWS — top world news today", news_text)
                p2 = (
                    f"[BRIEFING] Here are today's top news headlines:\n{news_text}\n\n"
                    "Pick ONE headline, summarise it in one sentence, then say the full list "
                    f"is displayed on screen. Do not call any tools.{lang_str}"
                )
            else:
                p2 = (
                    "News headlines could not be fetched right now. "
                    f"Let the user know briefly.{lang_str}"
                )

            if self._turn_done_event:
                self._turn_done_event.clear()

            self._diag_log("👋 [Greeting] Sending Phase 2 news briefing request to Gemini Live")
            await self._inject_text(p2)
            self.ui.write_log("SYS: Briefing phase 2 (news) sent.")

            # Wait for Phase 2 audio playback to COMPLETELY FINISH
            self._diag_log("👋 [Greeting] Waiting for Phase 2 audio playback to complete on speakers...")
            p2_done = await self._wait_for_playback_complete(timeout=15.0)
            self._diag_log(f"👋 [Greeting] Phase 2 playback finished (ok={p2_done})")

        except Exception as e:
            self._diag_log(f"⚠️ [Greeting] Briefing error: {e}")
            print(f"[Briefing] Error: {e}")
        finally:
            self._greeting_in_progress = False
            self._interrupted = False
            self.set_speaking(False)
            # Flush out_queue to remove any residual acoustic echo
            while not self.out_queue.empty():
                try:
                    self.out_queue.get_nowait()
                except Exception:
                    break
            if not self.ui.muted and self._awake:
                self.ui.set_state("LISTENING")
            self._diag_log("✅ [Greeting] Initial greeting complete — microphone active for normal conversation & barge-in")
            self.ui.write_log("SYS: Ready — listening...")

    # ── Session memory ──────────────────────────────────────────────────────────

    async def _save_session_summary(self) -> None:
        """Summarise the current session in 1-2 sentences and save to long_term.json."""
        log = self._session_log
        if len(log) < 3:          # need at least one exchange to be worth saving
            return
        self._session_log = []    # reset immediately so the next session starts clean

        memory = load_memory()
        lang_entry = memory.get("identity", {}).get("language", {})
        lang = (lang_entry.get("value", "") if isinstance(lang_entry, dict) else str(lang_entry)).strip()
        lang = lang or "English"

        convo = "\n".join(log[-40:])   # cap at last 40 turns to stay within token budget
        prompt = (
            f"Summarize this conversation in 1-2 sentences in {lang}. "
            "Focus on what the user accomplished or discussed. "
            "Output ONLY the summary text, nothing else:\n\n" + convo
        )
        try:
            from google import genai as _genai
            client = _genai.Client(api_key=_get_api_key())
            resp   = await asyncio.to_thread(
                client.models.generate_content,
                model="gemini-2.5-flash",        # "gemini-flash-latest" is gone from the API (404, 4 Dec 2026 log)
                contents=prompt,
            )
            summary = (resp.text or "").strip()
            if summary:
                save_session_summary(summary, lang)
        except Exception as e:
            print(f"[Memory] ⚠️ Session summary failed: {e}")

    # ── System monitor ──────────────────────────────────────────────────────────

    async def _run_system_monitor(self) -> None:
        """Background task: voice alerts when metrics exceed thresholds."""
        while True:
            try:
                await asyncio.sleep(10)
                alert = await asyncio.to_thread(self._sys_monitor.check)
                if not alert or not self.session or not self._awake:
                    continue
                # Don't interrupt an active conversation
                with self._speaking_lock:
                    speaking = self._is_speaking
                if speaking or (time.monotonic() - self._last_user_speech) < 10:
                    continue
                await self._inject_text(alert, background=True)
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[Monitor] ⚠️ Error in system monitor: {e}")

    # ── Background monitor ──────────────────────────────────────────────────────

    async def _run_background_monitor(self) -> None:
        """Check user-configured topics once per day; speak alerts when new headlines appear."""
        await asyncio.sleep(300)          # wait 5 min after startup before first check
        while True:
            if self.session and self._awake:
                # Don't interrupt if user spoke recently or JARVIS is mid-sentence
                with self._speaking_lock:
                    speaking = self._is_speaking
                recent_speech = (time.monotonic() - self._last_user_speech) < 30
                if not speaking and not recent_speech:
                    try:
                        alerts = await asyncio.to_thread(monitor_check_all)
                        memory = load_memory()
                        lang_e = memory.get("identity", {}).get("language", {})
                        lang   = (lang_e.get("value", "") if isinstance(lang_e, dict) else str(lang_e)).strip() or "English"
                        for alert in alerts:
                            msg = (
                                f"{alert}\n\n"
                                f"Inform the user about this development naturally in {lang}. "
                                "One brief sentence only."
                            )
                            await self._inject_text(msg, background=True)
                            self.ui.write_log(f"SYS: Monitor alert sent.")
                            await asyncio.sleep(6)   # gap between consecutive alerts
                    except Exception as e:
                        print(f"[Monitor] ⚠️ Background check error: {e}")
            await asyncio.sleep(1800)     # check every 30 minutes

    # ── Proactive mode ──────────────────────────────────────────────────────────

    async def _run_proactive_mode(self) -> None:
        """
        Background task: periodically checks if the user has been silent long enough,
        then hands time + memory context to Gemini so it can decide what (if anything)
        to say proactively. No hardcoded rules — Gemini makes the call.
        """
        while True:
            try:
                await asyncio.sleep(60)   # evaluate once per minute

                if not self.session or not self._awake:
                    continue

                with self._speaking_lock:
                    speaking = self._is_speaking
                if speaking:
                    continue

                if not self._proactive.should_trigger(self._last_user_speech):
                    continue

                self._proactive.mark_triggered()

                memory       = await asyncio.to_thread(load_memory)
                monitors     = await asyncio.to_thread(list_monitors)
                recent_turns = self._session_log[-8:] if self._session_log else []
                prompt = self._proactive.build_prompt(
                    memory       = memory,
                    monitors     = monitors or None,
                    recent_turns = recent_turns or None,
                )
                await self._inject_text(prompt, background=True)
                self.ui.write_log("SYS: Proactive check-in.")
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[Proactive] ⚠️ {e}")

    # ── Phone audio relay ────────────────────────────────────────────────────────

    async def _relay_phone_audio(self) -> None:
        """Forward phone mic PCM chunks from dashboard queue into the Gemini Live session."""
        q = self._dashboard._phone_audio_queue
        while True:
            try:
                chunk = await asyncio.wait_for(q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                # No audio for 1 s → phone mic inactive, give PC mic back
                self._phone_active = False
                continue
            self._phone_active = True   # phone is streaming — silence PC mic
            with self._speaking_lock:
                speaking = self._is_speaking
            if not speaking and not self.ui.muted:
                try:
                    self.out_queue.put_nowait({**chunk, "from_phone": True})
                except asyncio.QueueFull:
                    pass

    def _on_phone_connected(self) -> None:
        self.ui.write_log("SYS: Phone connected via Remote Dashboard.")
        self.ui.notify_phone_connected()

    # ── dashboard command relay ─────────────────────────────────────────────

    async def _process_dashboard_commands(self) -> None:
        while True:
            try:
                text = await asyncio.wait_for(
                    self._dashboard._command_queue.get(), timeout=0.5
                )
                if not text:
                    continue
                # Wait up to 8s for session to become ready after a wake
                for _ in range(80):
                    if self.session:
                        break
                    await asyncio.sleep(0.1)
                if self.session:
                    # A remote command is deliberate control and the phone user
                    # has no desktop WAKE button — so it wakes JARVIS if asleep.
                    if self._wake_enabled and not self._awake:
                        self.wake(reason="remote command")
                    await self._inject_text(text)
                    self.ui.write_log(f"[Web]: {text}")
                else:
                    # Voice is reconnecting: answer with the text brain instead of dropping the phone's command.
                    # "popup", not "chat": a typed yes/no in chat confirms actions, and that must stay on this PC.
                    self.ui.write_log(f"[Web]: {text}")
                    reply = await asyncio.to_thread(self._brain.handle, text, source="popup")
                    await self._dashboard.broadcast({"type": "log", "speaker": "jarvis", "text": reply or "Done.",
                                                     "ts": datetime.now().isoformat()})
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                print(f"[Dashboard] Command error: {e}")
                await asyncio.sleep(0.5)

    # ── main loop ───────────────────────────────────────────────────────────

    async def _run_gemini_session_supervisor(self):
        """Authoritative Gemini Live session supervisor with controlled exponential backoff.

        Runs as an independent long-lived task that establishes and maintains the WebSocket
        connection to Gemini Live. Does NOT manage or tear down the microphone/speaker streams.
        """
        while True:
            from core import egress
            if egress.blocks_cloud():          # LOCAL ONLY: cloud voice stays off; checked again every 2 s
                self._set_conn_ui("offline")
                if not getattr(self, "_local_only_noted", False):
                    self._local_only_noted = True
                    self.ui.write_log("SYS: Local-only mode is on: cloud voice (Gemini Live) is off. "
                                      "Typed requests use local tools only.")
                await asyncio.sleep(2.0)
                continue
            self._local_only_noted = False
            t_connect_start = time.monotonic()
            _resumed_with = self._resume_handle is not None
            connect_cm = None
            session_t0 = None
            self._session_closed = asyncio.Event()

            try:
                self.connection_manager.set_state(ConnectionState.CONNECTING)
                self._diag_log(f"🌐 [Session] Creating Gemini Live session (attempt={self.connection_manager.consecutive_failures + 1}, model={LIVE_MODEL}, resumed={_resumed_with})")
                print("[JARVIS Conn] 🌐 Connecting to Gemini Live...")
                if not _resumed_with:
                    self.ui.set_state("THINKING")      # a quick resume must not flicker the whole HUD
                self._set_conn_ui("connecting")
                if not self._quiet_reconnect:               # a scheduled refresh knows the network is fine: don't add delay
                    await self._wait_for_network()
                self._set_conn_ui("connecting")
                config = self._build_config()
                _resumed_with = self._resume_handle is not None

                # Fresh client on every reconnect — avoids stale HTTP session state
                client = genai.Client(
                    api_key=_get_api_key(),
                    http_options={"api_version": "v1alpha" if self._enhanced_live else "v1beta"}
                )

                # Keepalive: websockets' default (ping every 20 s, give up after 20 s) drops the
                # session on a brief Wi-Fi hiccup. Ping more often, wait longer for the pong.
                _tune_ws_kwargs(client)

                # Connect with timeout protection (15 seconds)
                connect_cm = client.aio.live.connect(model=LIVE_MODEL, config=config)
                session = await self.connection_manager.execute_with_timeout(
                    connect_cm.__aenter__(),
                    timeout=15.0
                )

                try:
                    self.session = session
                    session_t0 = time.monotonic()
                    self.connection_manager.on_connected()
                    self._set_conn_ui("connected")
                    _first_connect = not self._ever_connected
                    _outage = (time.monotonic() - self._session_lost_at) if self._session_lost_at else 0.0
                    self._ever_connected = True
                    self._net_offline = False
                    duration = time.monotonic() - t_connect_start
                    self._diag_log(f"🌐 [Session] Gemini Live session connected successfully (duration={duration:.2f}s, session_id={id(session)})")
                    self.metrics.record_reconnection(
                        attempt=self.connection_manager.consecutive_failures + 1,
                        duration_seconds=duration,
                        success=True,
                        restored_context=_resumed_with,
                    )

                    # Flush stale audio backlog from out_queue before streaming begins.
                    # (Not after a scheduled refresh: those few seconds may hold the start of the user's sentence.)
                    flushed = 0
                    while not self._quiet_reconnect and not self.out_queue.empty():
                        try:
                            self.out_queue.get_nowait()
                            flushed += 1
                        except Exception:
                            break
                    if flushed:
                        print(f"[JARVIS Queue] 🧹 Flushed {flushed} stale audio chunks from previous connection.")

                    # Reset transient turn state
                    self._pending_vision       = None
                    self._vision_cam_active    = False
                    self._vision_close_pending = False
                    self._vision_busy          = False
                    self._vision_last_time     = 0.0
                    self._interrupted          = False
                    if self._turn_done_event:
                        self._turn_done_event.clear()
                    self._mirror_end("")
                    self._turn_tools = False

                    print(f"[JARVIS Conn] 🌐 Connected ({duration:.2f}s, resumed={_resumed_with}).")
                    if _resumed_with and not self._quiet_reconnect and _outage > 6.0:
                        self.ui.write_log("SYS: Reconnected — conversation restored.")
                    self._quiet_reconnect = False

                    # Wake word status
                    if self._wake_enabled:
                        self._ensure_wake_detector()
                        if _first_connect:
                            self._awake = False
                            self.ui.set_state("SLEEPING")
                            self.ui.write_log("SYS: JARVIS online — sleeping. Say 'Hey Jarvis' to wake me.")
                    else:
                        self._awake = True
                        if not self._is_speaking:
                            self.ui.set_state("LISTENING")
                        if _first_connect:
                            self.ui.write_log("SYS: JARVIS online.")

                    if self._dashboard:
                        await self._dashboard.broadcast({"type": "status", "state": "active"})

                    self._reconnect_event.clear()
                    self.connection_manager.consume_reconnect_request()

                    # Run session-scoped I/O tasks in an isolated TaskGroup
                    async with asyncio.TaskGroup() as session_tg:
                        session_tg.create_task(self._watch_reconnect())
                        session_tg.create_task(self._send_realtime(session))
                        session_tg.create_task(self._receive_audio(session))
                        session_tg.create_task(self._run_keepalive(session))
                        session_tg.create_task(self._run_session_rotation(session, time.monotonic()))
                        if self._orphan_results:
                            session_tg.create_task(self._announce_orphans())

                        # Morning briefing — fires once per process launch
                        if not self._briefing_sent and get_brief_enabled() and self._awake:
                            self._briefing_sent = True
                            session_tg.create_task(self._send_startup_briefing())

                finally:
                    self.session = None
                    self._session_lost_at = time.monotonic()
                    self._session_closed.set()
                    self._diag_log("🔌 [Session] Gemini Live session closed")
                    if connect_cm:
                        try:
                            await connect_cm.__aexit__(None, None, None)
                        except Exception:
                            pass

            except KeyboardInterrupt:
                raise
            except SystemExit:
                raise
            except BaseException as e:
                self._set_conn_ui("reconnecting")
                _age = (time.monotonic() - session_t0) if session_t0 else 0.0
                _causes = "; ".join(f"{type(x).__name__}: {x}" for x in _leaf_exceptions(e)
                                    if not isinstance(x, (asyncio.CancelledError, _ReconnectSignal)))
                if _causes or not _is_reconnect_signal(e):
                    print(f"[JARVIS Conn] 🔎 Session ended after {_age:.0f}s — cause: {_causes or type(e).__name__}")
                else:
                    print(f"[JARVIS Conn] 🔎 Session ended after {_age:.0f}s — reconnect requested ({getattr(self, '_reconnect_reason', '') or 'n/a'})")
                if _is_reconnect_signal(e):
                    keep = _keep_context_of(e)
                    print(f"[JARVIS Conn] 🌐 Voluntary reconnect requested (keep_context={keep}).")
                    if not keep:
                        self._resume_handle = None
                    self.connection_manager.set_state(ConnectionState.RECONNECTING)
                    # A stream that keeps closing right after connect must not spin: after the
                    # 3rd reconnect inside 30 s, back off (1 s, 2 s, ... capped at 10 s).
                    _now = time.monotonic()
                    self._recent_reconnects = [t for t in getattr(self, "_recent_reconnects", []) if _now - t < 30.0] + [_now]
                    if len(self._recent_reconnects) > 3:
                        _wait = min(10.0, float(len(self._recent_reconnects) - 3))
                        print(f"[JARVIS Conn] ⏳ Rapid reconnect cycle — waiting {_wait:.0f}s before retry.")
                        await asyncio.sleep(_wait)
                    continue

                _root = _root_cause(e)
                reason, details, keep_ctx = self.connection_manager.classify_exception(_root, _resumed_with)
                self.connection_manager.on_disconnected(reason, details)
                self.metrics.record_disconnection(reason=reason.value, details=details, will_reconnect=True)

                if reason == DisconnectReason.RESUMPTION_REJECTED:
                    print(f"[JARVIS Conn] 🔗 Resumption handle rejected ({details}) — starting a fresh session")
                    self.ui.write_log("SYS: Could not restore the conversation — starting fresh.")
                    self._resume_handle = None
                    continue

                err_str = str(_root)
                print(f"[JARVIS Conn] ❌ Disconnect ({type(_root).__name__}): {details}")

                # Proactive audio preview fallback
                if self._enhanced_live and (
                    "INVALID_ARGUMENT" in err_str
                    or "proactiv" in err_str.lower()
                    or "Unknown name" in err_str
                    or "unexpected keyword" in err_str
                ):
                    self._enhanced_live = False
                    self.ui.write_log(
                        "SYS: Proactive audio unavailable — reconnecting without it."
                    )
                    continue

                # Invalid API key
                if reason == DisconnectReason.AUTH_ERROR:
                    self.ui.write_log("ERR: API key invalid — please re-enter your key.")
                    self.ui.set_state("SLEEPING")
                    self.ui.prompt_reconfig()
                    while not self.ui._win._ready:
                        await asyncio.sleep(1)
                    print("[JARVIS Conn] New API key saved — reconnecting...")
                    continue

                # Network / timeout / server error exponential backoff with jitter
                self.connection_manager._consecutive_failures += 1
                delay = self.connection_manager.calculate_backoff()
                self._diag_log(f"🔄 [Reconnect] Reconnection attempt #{self.connection_manager.consecutive_failures} scheduled (backoff={delay:.2f}s, reason={reason.value})")
                if self.connection_manager.consecutive_failures >= 2:     # one blip is not worth a message in the chat
                    self.ui.write_log(
                        f"NET: {reason.value} — retrying in {delay}s."
                    )
                self.connection_manager.set_state(ConnectionState.RECONNECTING)

            finally:
                self.session = None
                if len(self._session_log) >= 3 and not self._quiet_reconnect:
                    asyncio.create_task(self._save_session_summary())

            self.set_speaking(False)
            # Reconnecting is not "off": keep the HUD alive instead of dropping to SLEEPING.
            if self.connection_manager.consecutive_failures >= 2 or (self._wake_enabled and not self._awake):
                self.ui.set_state("SLEEPING" if (self._wake_enabled and not self._awake) else "THINKING")

            if self._dashboard:
                await self._dashboard.broadcast({"type": "status", "state": "sleeping"})

            delay = self.connection_manager.calculate_backoff() if self.connection_manager.consecutive_failures > 0 else 0.5
            if self.connection_manager.consecutive_failures <= 1:
                delay = min(delay, 0.3)      # first retry: be quick; backoff only kicks in if it keeps failing
            print(f"[JARVIS Conn] Reconnecting in {delay}s...")
            await asyncio.sleep(delay)

    async def run(self):
        self._loop = asyncio.get_event_loop()
        self._reconnect_event = asyncio.Event()

        # Wire shared core services
        confirm_gate.bind(
            show = self.ui.show_confirm,
            hide = self.ui.hide_confirm,
            log  = self.ui.write_log,
            result = self._on_confirm_result,
        )
        set_trim_notifier(self.ui.write_log)

        # Configure audio rates
        audio_devices.configure(SEND_SAMPLE_RATE, RECEIVE_SAMPLE_RATE, input_muted=lambda: self.ui.muted)
        audio_devices.prefetch()

        # Start optional dashboard (not in local_only: it sends the conversation to a phone, and nothing leaves this PC)
        from core import egress
        try:
            if egress.blocks_cloud():
                raise RuntimeError("local-only mode is on")
            from dashboard.server import DashboardServer
            self._dashboard = DashboardServer()
            self._dashboard.set_connect_callback(self._on_phone_connected)
            asyncio.create_task(self._dashboard.serve())
            asyncio.create_task(self._process_dashboard_commands())
        except Exception as e:
            print(f"[Dashboard] Disabled: {e}")
            self._dashboard = None

        # Long-lived persistent application services:
        # All run concurrently in a top-level TaskGroup. Reconnections in the Gemini
        # session supervisor NEVER tear down the microphone, speaker, or background monitors.
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._forever("microphone", self._run_mic_pipeline))
            tg.create_task(self._forever("speaker", self._run_audio_playback))
            tg.create_task(self._forever("system monitor", self._run_system_monitor))
            tg.create_task(self._forever("news monitor", self._run_background_monitor))
            tg.create_task(self._forever("proactive", self._run_proactive_mode))
            tg.create_task(self._forever("sleep watch", self._run_sleep_watch))
            tg.create_task(self._forever("connection badge", self._run_conn_badge))
            if self._dashboard:
                tg.create_task(self._forever("phone audio", self._relay_phone_audio))
            if _os_env.name == "nt" and not egress.blocks_cloud():     # JARVIS Anywhere is remote access: off in local_only
                from anywhere.gateway import run_in_jarvis
                tg.create_task(self._forever("Anywhere", lambda: run_in_jarvis(self._brain)))
            tg.create_task(self._forever("connection", self._run_gemini_session_supervisor))

def main():
    # One JARVIS at a time: two copies each open the microphone and hear each other's replies as someone talking.
    try:
        from core import single_instance
        if not single_instance.acquire():
            single_instance.show_existing()
            return
    except Exception:
        pass
    try:
        from core import diag_log
        diag_log.install(BASE_DIR / "logs")     # logs/jarvis.log (secrets redacted, rotates at 2 MB)
    except Exception:
        pass
    try:
        from core import egress
        egress.install()                        # operating mode; in local_only nothing leaves this PC (WP-007)
    except Exception as e:
        print(f"[Egress] not started: {e}")
    try:
        from core import omniroute
        omniroute.install()                     # plain-text LLM calls -> local OmniRoute gateway (falls back to Gemini)
    except Exception:
        pass
    ui = JarvisUI("face.png")

    def runner():
        ui.wait_for_api_key()
        jarvis = JarvisLive(ui)
        try:
            asyncio.run(jarvis.run())
        except KeyboardInterrupt:
            print("\n🔴 Shutting down...")

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()
    # _exit below skips atexit handlers: let go of a held mouse button and the camera explicitly first.
    try:
        from core import air_cursor as _ac
        if _ac._SERVICE is not None:
            _ac._SERVICE.shutdown()
        from core.camera_manager import CAMERA as _cam
        _cam.stop_all()
    except Exception:
        pass
    # The window is closed: end completely, now. Python's normal exit waits for any running tool and meanwhile shuts
    # down the thread pools, which left a half-dead JARVIS (mic on, every reconnect failing) for minutes.
    try:
        sys.stdout.flush()
    except Exception:
        pass
    _os_env._exit(0)

if __name__ == "__main__":
    main()
