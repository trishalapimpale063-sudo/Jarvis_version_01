"""Regression checks for cursor reacquisition and connector recovery. No real input or network."""
import threading
import time
from types import SimpleNamespace

import pytest

from core import air_cursor as ac
from core.cursor_controller import CursorController, CursorConfig
from core.gesture_engine import Event
from integrations import base_connector as bc
from integrations.integration_registry import IntegrationRegistry
from integrations.credential_vault import CredentialVault


def test_reacquiring_hand_does_not_move_pointer():
    c = CursorController(CursorConfig(mode="relative"), preview=True, screen=(1366, 768), start=(400, 300))
    for i in range(10):
        c.apply([Event("anchor", .3 + i * .001, .4), Event("move", .3 + i * .001, .4)], i / 30)
    before = c.pos
    c.apply([Event("found"), Event("anchor", .8, .8), Event("move", .8, .8)], 1.0)
    assert c.pos == before


def test_brief_tracking_dropout_does_not_catch_up():
    c = CursorController(CursorConfig(mode="relative"), preview=True, screen=(1366, 768), start=(400, 300))
    for i in range(10):
        c.apply([Event("anchor", .3 + i * .001, .4), Event("move", .3 + i * .001, .4)], i / 30)
    before = c.pos
    c.apply([], .34)
    c.apply([Event("anchor", .7, .7), Event("move", .7, .7)], .38)
    assert c.pos == before


@pytest.mark.parametrize("version", ["broken", {}, [], float("inf")])
def test_malformed_settings_version_recovers(monkeypatch, version):
    from memory import config_manager
    monkeypatch.setattr(config_manager, "get_pref", lambda *a: {"version": version})
    assert ac.load_settings()["steer"] == "finger"


def test_zero_smoothing_can_be_set_from_tool(monkeypatch):
    from actions.air_cursor_control import air_cursor
    saved = {}
    svc = SimpleNamespace(settings={"smoothing": .5}, update_settings=lambda **kw: saved.update(kw))
    monkeypatch.setattr(ac, "service", lambda: svc)
    air_cursor({"action": "set", "setting": "smoothing", "value": 0})
    assert saved == {"smoothing": 0.0}


def test_health_check_recovers_previously_working_service(tmp_path):
    from integrations.health_monitor import HealthMonitor
    class Connector(bc.BaseConnector):
        id, name, auth_kind = "fake", "Fake", "app"
        healthy = True
        def test_connection(self):
            return self.healthy, "online" if self.healthy else "temporarily offline"
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[Connector], reserved=lambda: set())
    assert r.connect("fake")[0]
    r.connectors["fake"].healthy = False
    monitor = HealthMonitor(r)
    monitor.check_once()
    assert r.status("fake") == bc.ERROR
    r.connectors["fake"].healthy = True
    monitor.check_once()
    assert r.status("fake") == bc.CONNECTED
    r.disconnect("fake")
    assert monitor.check_once() == {}


def test_broken_vault_does_not_break_integrations_page(tmp_path):
    class Connector(bc.BaseConnector):
        id, name = "broken", "Broken"
        fields = [bc.Field("token", "Token", secret=True)]
        def secrets(self):
            raise RuntimeError("Saved credentials cannot be decrypted")
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[Connector], reserved=lambda: set())
    rows = r.list_for_ui()
    assert rows[0]["status"] == bc.ERROR
    assert "decrypted" in rows[0]["error"]


def test_connection_manager_uses_supplied_registry():
    from integrations import connection_manager as cm
    done = threading.Event()
    called = []
    r = SimpleNamespace(test=lambda cid: (called.append(cid) or True, "ok"))
    assert cm.test("isolated", lambda *a: done.set(), reg=r)
    assert done.wait(2) and called == ["isolated"]


def test_stop_during_inference_discards_result(monkeypatch):
    from test_air_cursor import make_service, hand, POINT, wait_for
    svc, cam, tracker = make_service([hand(**POINT)], monkeypatch)
    entered, release = threading.Event(), threading.Event()
    def process(*args):
        entered.set()
        assert release.wait(3)
        return SimpleNamespace(hands=[hand(**POINT)], ms=1)
    tracker.process = process
    applied = []
    svc.start(preview=True)
    assert entered.wait(2)
    monkeypatch.setattr(svc.controller, "apply", lambda *args: applied.append(args) or [])
    stop_thread = threading.Thread(target=svc.stop)
    stop_thread.start()
    assert wait_for(svc._stop.is_set)
    release.set()
    stop_thread.join(3)
    assert not stop_thread.is_alive() and applied == []
    assert not svc.running


def test_preview_to_live_registers_emergency_stop(monkeypatch):
    from test_air_cursor import make_service, hand, POINT
    svc, _, _ = make_service([hand(**POINT)], monkeypatch)
    hotkeys = []
    class Hotkey:
        def __init__(self, fn):
            hotkeys.append(self)
            self.stopped = False
        def start(self):
            return True
        def stop(self):
            self.stopped = True
    monkeypatch.setattr(ac, "_Hotkey", Hotkey)
    monkeypatch.setattr(svc, "_new_controller", lambda preview: CursorController(preview=True, screen=(1366, 768)))
    try:
        svc.start(preview=True)
        assert not hotkeys
        svc.start(preview=False)
        assert len(hotkeys) == 1
        svc.start(preview=True)
        assert hotkeys[0].stopped
    finally:
        svc.stop()


def test_still_stopping_worker_cannot_be_replaced(monkeypatch):
    from test_air_cursor import make_service, hand, POINT
    svc, _, _ = make_service([hand(**POINT)], monkeypatch)
    old = SimpleNamespace(is_alive=lambda: True)
    svc._thread = old
    svc._stop.set()
    try:
        assert "still stopping" in svc.start(preview=True)
        assert svc._thread is old
    finally:
        svc._thread = None


def test_unknown_app_signin_is_not_connected(tmp_path, monkeypatch):
    from integrations.connectors.instagram import InstagramWebConnector
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[InstagramWebConnector], reserved=lambda: set())
    c = r.connectors["instagram_web"]
    monkeypatch.setattr(c, "_window", lambda: None)
    assert r.connect(c.id)[0]
    assert r.status(c.id) == bc.UNVERIFIED
    assert not r.state_of(c.id).get("last_ok")
    assert "instagram_web_status" in r.names()


def test_health_checks_skip_disabled_and_never_connected(tmp_path):
    from integrations.health_monitor import HealthMonitor
    class Connector(bc.BaseConnector):
        id, auth_kind = "offline", "app"
        def test_connection(self):
            raise AssertionError("must not probe")
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[Connector], reserved=lambda: set())
    r.update_state("offline", status=bc.ERROR)
    assert HealthMonitor(r).check_once() == {}
    r.update_state("offline", status=bc.CONNECTED, enabled=False)
    assert HealthMonitor(r).check_once() == {}


def test_health_check_does_not_race_disconnect(tmp_path):
    class Connector(bc.BaseConnector):
        id, auth_kind = "serial", "app"
        def test_connection(self):
            entered.set()
            assert release.wait(3)
            return True, "ok"
    entered, release = threading.Event(), threading.Event()
    r = IntegrationRegistry(tmp_path / "i.json", CredentialVault(tmp_path / "v"), connector_classes=[Connector], reserved=lambda: set())
    testing = threading.Thread(target=lambda: r.test("serial"))
    testing.start()
    assert entered.wait(2)
    disconnecting = threading.Thread(target=lambda: r.disconnect("serial"))
    disconnecting.start()
    release.set()
    testing.join(3)
    disconnecting.join(3)
    assert r.status("serial") == bc.DISCONNECTED


def test_click_snap_cannot_be_overwritten_by_older_glide(monkeypatch):
    from core.cursor_controller import _Glide
    from core import inputs
    entered, release, snapped = threading.Event(), threading.Event(), threading.Event()
    moves = []
    def move(x, y):
        if not entered.is_set():
            entered.set()
            assert release.wait(2)
        moves.append((x, y))
    monkeypatch.setattr(inputs, "move_to", move)
    glide = _Glide(.05)
    glide.set(200, 200)
    assert entered.wait(1)
    def snap():
        glide.set(500, 500)
        glide.snap()
        glide._stop.set()
        snapped.set()
    thread = threading.Thread(target=snap)
    thread.start()
    snapped.wait(.1)
    release.set()
    thread.join(2)
    glide.stop()
    assert snapped.is_set() and moves[-1] == (500, 500)


def test_stale_camera_frame_cannot_trigger_gestures(monkeypatch):
    from test_air_cursor import make_service, hand, POINT
    svc, _, tracker = make_service([hand(**POINT)], monkeypatch)
    frames = 0
    class Subscription:
        def wait(self, timeout):
            nonlocal frames
            frames += 1
            if frames == 1:
                return object(), time.monotonic() - 1, 1
            svc._stop.set()
            return None, 0, 1
        def close(self):
            pass
    monkeypatch.setattr(svc.camera, "subscribe", lambda name: Subscription())
    observed = []
    monkeypatch.setattr(svc.engine, "update", lambda hands, now: observed.append(hands) or [])
    svc._run(svc._stop)
    assert observed == [[]]


def test_changing_selected_hand_rebuilds_tracker(monkeypatch):
    from core import hand_tracker
    from test_air_cursor import make_service, hand, POINT
    svc, _, _ = make_service([hand(**POINT)], monkeypatch)
    svc._tracker_factory = None
    trackers = []
    class Tracker:
        def __init__(self, max_hands):
            self.count, self.closed = max_hands, False
            trackers.append(self)
        def close(self):
            self.closed = True
    monkeypatch.setattr(hand_tracker, "HandTracker", Tracker)
    svc._make_tracker()
    svc.settings["active_hand"] = "left"
    svc._make_tracker()
    assert [t.count for t in trackers] == [1, 2] and trackers[0].closed
    svc.shutdown()
