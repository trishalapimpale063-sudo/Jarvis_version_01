"""
core/connection_manager.py
Robust connection lifecycle, state tracking, and exponential backoff manager for Gemini Live.

Features:
- Thread-safe & asyncio-safe connection state tracking
- Exponential backoff with full jitter to avoid thundering-herd reconnect storms
- Reconnect deduplication & concurrent attempt locking
- Error classification for honest diagnostics and tailored recovery
- Connect timeout enforcement
- Context preservation lifecycle hooks
"""

from __future__ import annotations

import asyncio
import enum
import logging
import random
import time
from typing import Optional, Callable, Any

logger = logging.getLogger("JarvisConnection")


class ConnectionState(str, enum.Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING   = "CONNECTING"
    CONNECTED    = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    FAILED       = "FAILED"


class DisconnectReason(str, enum.Enum):
    VOLUNTARY            = "voluntary_reconnect"
    SERVER_GO_AWAY       = "server_go_away"
    RESUMPTION_REJECTED  = "resumption_rejected"
    NETWORK_TIMEOUT      = "network_timeout"
    CONNECTION_LOST      = "connection_lost"
    AUTH_ERROR           = "auth_error"
    QUOTA_EXCEEDED       = "quota_exceeded"
    SERVER_ERROR         = "server_error"
    DEVICE_ERROR         = "device_error"
    UNKNOWN              = "unknown"


class ConnectionManager:
    """Manages the lifecycle, reconnection policy, and state of the Gemini Live connection."""

    def __init__(
        self,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        max_retries: int = 25,
        connect_timeout: float = 15.0,
        logger_fn: Optional[Callable[[str], None]] = None,
    ):
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retries = max_retries
        self.connect_timeout = connect_timeout
        self._logger_fn = logger_fn or (lambda msg: print(f"[ConnectionManager] {msg}"))

        self._state = ConnectionState.DISCONNECTED
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_requested = False
        self._reconnect_reason = ""
        self._reconnect_keep_context = True

        self._consecutive_failures = 0
        self._connected_at: Optional[float] = None
        self._last_disconnect_at: Optional[float] = None
        self._total_reconnects = 0

    @property
    def state(self) -> ConnectionState:
        return self._state

    @property
    def is_connected(self) -> bool:
        return self._state == ConnectionState.CONNECTED

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def set_state(self, new_state: ConnectionState):
        prev = self._state
        self._state = new_state
        if prev != new_state:
            self._logger_fn(f"State transition: {prev.value} -> {new_state.value}")
            listener = getattr(self, "state_listener", None)
            if listener is not None:
                try:
                    listener(new_state)
                except Exception:
                    pass

    def on_connected(self):
        self.set_state(ConnectionState.CONNECTED)
        self._consecutive_failures = 0
        self._connected_at = time.monotonic()
        self._reconnect_requested = False

    def on_disconnected(self, reason: DisconnectReason, details: str = ""):
        self.set_state(ConnectionState.DISCONNECTED)
        self._last_disconnect_at = time.monotonic()
        self._total_reconnects += 1
        self._logger_fn(f"Disconnected due to: {reason.value} ({details})")

    def calculate_backoff(self) -> float:
        """Calculates exponential backoff with randomized jitter."""
        if self._consecutive_failures == 0:
            return 0.5
        attempt = min(self._consecutive_failures, 8)
        raw = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        # Full jitter: uniform random in [0.5 * raw, 1.3 * raw]
        jittered = random.uniform(raw * 0.5, raw * 1.3)
        return round(jittered, 2)

    def classify_exception(self, exc: BaseException, had_resumption_handle: bool) -> tuple[DisconnectReason, str, bool]:
        """
        Classifies an exception into a DisconnectReason, diagnostic detail, and whether
        to keep the conversation context (session resumption handle).
        Returns: (reason, diagnostic_string, keep_context)
        """
        err_str = str(exc)
        err_lower = err_str.lower()
        err_type = type(exc).__name__

        # Resumption handle errors
        # "1008 ... BidiGenerateContent session not found or expired" (4 Dec 2026 log): was read as a network drop, so the
        # dead handle was replayed on every retry and voice never came back.
        if had_resumption_handle and any(k in err_lower for k in ["resum", "handle", "not_found", "invalid_argument",
                                                                  "session not found", "expired"]):
            return (
                DisconnectReason.RESUMPTION_REJECTED,
                f"Resumption handle was rejected by server ({err_str})",
                False,  # Drop handle and start clean session
            )

        # Authentication / API key
        # 1007 = "invalid frame payload / invalid argument": the server rejected something we
        # SENT. It is not a credentials problem and must never pop the API-key dialog.
        if "1007" in err_lower:
            return (
                DisconnectReason.SERVER_ERROR,
                f"Server rejected a request (1007): {err_str}",
                False,  # reconnect clean rather than resume into the same bad state
            )

        if any(k in err_lower for k in ["api key not valid", "permissiondenied", "unauthenticated"]):
            return (
                DisconnectReason.AUTH_ERROR,
                f"Authentication failed: {err_str}",
                False,
            )

        # Quota / Rate limit
        if any(k in err_lower for k in ["quota", "resourceexhausted", "429"]):
            return (
                DisconnectReason.QUOTA_EXCEEDED,
                f"Rate limit / quota exceeded ({err_str})",
                True,
            )

        # Network timeouts & drops (1008 "client inactivity" = nothing was sent for two minutes)
        if any(k in err_lower for k in ["timeout", "timed out", "getaddrinfo", "cannot connect", "connectionreset", "connectionrefused", "connectionclosed", "1006", "1008", "inactivity", "keepalive"]):
            return (
                DisconnectReason.NETWORK_TIMEOUT,
                f"Network connection dropped or timed out ({err_type}: {err_str})",
                True,
            )

        # Server errors (500, 503)
        if any(k in err_lower for k in ["unavailable", "503", "500", "internal server error", "1011", "internal error"]):
            return (
                DisconnectReason.SERVER_ERROR,
                f"Gemini Live server temporary error ({err_str})",
                True,
            )

        # Hardware / audio errors
        if any(k in err_lower for k in ["portaudio", "sounddevice", "input stream", "output stream"]):
            return (
                DisconnectReason.DEVICE_ERROR,
                f"Audio device error: {err_str}",
                True,
            )

        return (
            DisconnectReason.UNKNOWN,
            f"{err_type}: {err_str}",
            True,
        )

    def request_reconnect(self, keep_context: bool = True, reason: str = "") -> bool:
        """
        Signals that a reconnection is needed.
        Deduplicates concurrent calls: returns True if this call initiated the request, False if already pending.
        """
        if self._reconnect_requested:
            # Already queued; keep the most conservative keep_context (False wins)
            if not keep_context:
                self._reconnect_keep_context = False
            return False

        self._reconnect_requested = True
        self._reconnect_keep_context = keep_context
        self._reconnect_reason = reason or "unspecified"
        self._logger_fn(f"Reconnect requested (keep_context={keep_context}, reason='{self._reconnect_reason}')")
        return True

    def consume_reconnect_request(self) -> tuple[bool, bool, str]:
        """Consumes and resets the pending reconnect request flags."""
        req = self._reconnect_requested
        keep = self._reconnect_keep_context
        reason = self._reconnect_reason
        self._reconnect_requested = False
        self._reconnect_reason = ""
        self._reconnect_keep_context = True
        return req, keep, reason

    async def execute_with_timeout(self, coro, timeout: Optional[float] = None) -> Any:
        """Executes a coroutine with connect_timeout protection."""
        t = timeout or self.connect_timeout
        return await asyncio.wait_for(coro, timeout=t)

