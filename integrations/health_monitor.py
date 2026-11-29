"""
integrations/health_monitor.py — re-test connected services now and then, so the status shown is current.

Enabled connections and previously working connections in error are re-tested (a cheap read such as "who am I"). Nothing is ever
connected, signed in or consented by this monitor. A failed re-test turns the status to ERROR with the reason, and the
connector's tools disappear from what the models are offered until it passes again.
"""
from __future__ import annotations

import threading
import time

from integrations import base_connector as bc

INTERVAL_S = 15 * 60


class HealthMonitor:
    def __init__(self, reg=None, interval: float = INTERVAL_S):
        self._reg = reg
        self.interval = interval
        self._stop = threading.Event()
        self._t = None

    def reg(self):
        if self._reg is None:
            from integrations.integration_registry import registry
            self._reg = registry()
        return self._reg

    def check_once(self) -> dict:
        out = {}
        r = self.reg()
        for cid in list(r.connectors):
            from integrations import connection_manager as cm
            if cm.busy(cid) or self._stop.is_set():
                continue
            with r.operation_lock(cid):
                st = r.state_of(cid)
                status = r.status(cid)
                retry = status in (bc.CONNECTED, bc.UNVERIFIED) or (status == bc.ERROR and st.get("last_ok"))
                if retry and st.get("enabled", True):
                    out[cid] = r.test(cid)
        return out

    def start(self) -> None:
        if self._t is not None and self._t.is_alive():
            return
        self._stop.clear()
        self._t = threading.Thread(target=self._loop, daemon=True, name="integration-health")
        self._t.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception as e:
                print(f"[Integrations] health check failed: {type(e).__name__}: {e}")
            if self._stop.wait(self.interval):
                break

    def stop(self) -> None:
        self._stop.set()


MONITOR = HealthMonitor()


def started_at() -> float:
    return time.time()
