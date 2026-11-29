"""
integrations/connection_manager.py — connect, disconnect and test connectors off the UI thread.

OAuth sign-ins wait for the user in a browser and HTTP tests can be slow, so the UI calls these and gets the result in a
callback. Only one operation per connector runs at a time.
"""
from __future__ import annotations

import threading
from typing import Callable, Optional

from integrations.integration_registry import registry

_busy: set = set()
_lock = threading.Lock()
Done = Callable[[str, bool, str], None]          # (connector id, ok, message)


def _run(cid: str, fn, done: Optional[Done]) -> bool:
    with _lock:
        if cid in _busy:
            return False
        _busy.add(cid)

    def work():
        try:
            out = fn()
            ok, msg = out if isinstance(out, tuple) else (True, str(out))
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        finally:
            with _lock:
                _busy.discard(cid)
        if done:
            done(cid, ok, msg)
    threading.Thread(target=work, daemon=True, name=f"integration-{cid}").start()
    return True


def busy(cid: str) -> bool:
    with _lock:
        return cid in _busy


def connect(cid: str, values: dict | None = None, done: Optional[Done] = None, *, reg=None) -> bool:
    return _run(cid, lambda: (reg or registry()).connect(cid, values), done)


def test(cid: str, done: Optional[Done] = None, *, reg=None) -> bool:
    return _run(cid, lambda: (reg or registry()).test(cid), done)


def check_available(reg) -> str:
    """An explicit bulk check can discover desktop sessions and already-configured accounts."""
    from integrations import base_connector as bc
    checked = []
    for cid in list(reg.connectors):
        if busy(cid):
            continue
        with reg.operation_lock(cid):
            c = reg.connectors.get(cid)
            st = reg.state_of(cid)
            if c is None or not st.get("enabled", True) or not getattr(c, "approved", True):
                continue
            # Older releases recorded an explicit disconnect without an enabled flag.
            if st.get("status") == bc.DISCONNECTED and "enabled" not in st:
                continue
            if reg.status(cid) == bc.NOT_CONFIGURED:
                continue
            reg.test(cid)
            checked.append(reg.status(cid))
    if not checked:
        return "No available integrations to check. Choose a service and select Connect."
    return (f"Checked {len(checked)} · {checked.count(bc.CONNECTED)} connected · "
            f"{checked.count(bc.UNVERIFIED)} sign-in unverified · {checked.count(bc.ERROR)} with errors")


def test_all(done: Optional[Done] = None, *, reg=None) -> bool:
    return _run("all_integrations", lambda: check_available(reg or registry()), done)


def test_provider(name: str, done: Optional[Done] = None, *, reg=None) -> bool:
    return _run(f"provider_{name}", lambda: (reg or registry()).test_provider(name), done)


def disconnect(cid: str, done: Optional[Done] = None, *, reg=None) -> bool:
    return _run(cid, lambda: (True, (reg or registry()).disconnect(cid)), done)


def enable_feature(cid: str, feature: str, done: Optional[Done] = None, *, reg=None) -> bool:
    """Ask for a further permission (e.g. Gmail 'send'). OAuth connectors run a new consent for just that scope."""
    def go():
        r = reg or registry()
        with r.operation_lock(cid):
            c = r.connectors.get(cid)
            if c is None:
                return False, f"No connector called {cid}."
            ok, msg = c.enable_feature(feature)
            if ok:
                checked, detail = r.test(cid)
                if not checked:
                    return False, detail
            return ok, msg
    return _run(cid, go, done)
