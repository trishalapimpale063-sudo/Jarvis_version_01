"""
Conversation History Manager for JARVIS AI Assistant.
Provides single continuous persistent main conversation storage across
application restarts, reconnections, and network interruptions.
Distinct from long-term Chat Memory (long_term.json).
"""

from __future__ import annotations

import sys
import threading
import time
import uuid
from pathlib import Path


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _get_base_dir()
CONV_DIR = BASE_DIR / "memory"
CONV_FILE = CONV_DIR / "conversation_history.json"
_lock = threading.Lock()
_append_lock = threading.Lock()

# Cap in-file message history to prevent unbounded storage while retaining deep history (e.g., 2000 messages)
MAX_SAVED_MESSAGES = 2000


def _ensure_dir():
    try:
        CONV_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def load_conversation() -> list[dict]:
    """Load persistent conversation history from disk. Returns list of message dicts."""
    _ensure_dir()
    from memory import safe_store
    with _lock:
        # A damaged history file is moved aside and the last backup is used; it is never silently replaced by an empty one.
        data, _source = safe_store.load(CONV_FILE, valid=lambda d: isinstance(d, (dict, list)),
                                        log=lambda m: print(f"[ConversationManager] ⚠️ {m}"))
    if isinstance(data, dict):
        msgs = data.get("messages", [])
        return msgs if isinstance(msgs, list) else []
    if isinstance(data, list):
        return data
    return []


def save_conversation(messages: list[dict]) -> bool:
    """Save conversation messages list to disk atomically."""
    _ensure_dir()
    with _lock:
        try:
            # Keep up to MAX_SAVED_MESSAGES
            trimmed = messages[-MAX_SAVED_MESSAGES:]
            payload = {
                "session_id": "primary_persistent_thread",
                "updated_at": time.time(),
                "message_count": len(trimmed),
                "messages": trimmed,
            }
            # Atomic replace (no moment without a history file), with the previous good file kept as a backup.
            from memory import safe_store
            safe_store.save(CONV_FILE, payload, valid=lambda d: isinstance(d, (dict, list)))
            return True
        except Exception as e:
            print(f"[ConversationManager] ⚠️ Error saving conversation: {e}")
            return False


def append_message(role: str, content: str, epoch: float | None = None) -> dict:
    """Append a single message to persistent conversation history and save to disk."""
    if not content or not content.strip():
        return {}
    if epoch is None:
        epoch = time.time()
    ts_str = time.strftime("%H:%M:%S", time.localtime(epoch))

    msg = {
        "id": f"msg_{uuid.uuid4().hex[:10]}",
        "role": role,  # "user" | "assistant" | "system"
        "content": content.strip(),
        "timestamp": ts_str,
        "epoch": epoch,
    }

    with _append_lock:                      # voice and chat threads append at the same time; one must not overwrite the other
        current = load_conversation()
        # Deduplicate consecutive identical messages if sent within 0.5s
        if current:
            last = current[-1]
            if last.get("role") == role and last.get("content") == msg["content"]:
                if abs(epoch - last.get("epoch", 0)) < 0.5:
                    return last

        current.append(msg)
        save_conversation(current)
    return msg


def clear_conversation() -> bool:
    """Clear conversation history (e.g. when user triggers New Chat)."""
    with _append_lock:
        return save_conversation([])

