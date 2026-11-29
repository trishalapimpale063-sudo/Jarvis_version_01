"""LAN dashboard startup and explicit Windows setup, with no real listeners or firewall changes."""
import asyncio
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dashboard import server


@pytest.mark.parametrize("tls", [False, True])
def test_dashboard_startup_uses_existing_lan_ports_without_firewall_setup(monkeypatch, tls):
    monkeypatch.setattr(server, "_local_ip", lambda: "192.0.2.1")
    monkeypatch.setattr(server.DashboardServer, "_ssl_enabled", staticmethod(lambda: tls))
    configure = Mock(side_effect=AssertionError("setup must be explicit"))
    monkeypatch.setattr(server, "_allow_private_lan", configure)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=AssertionError("unexpected subprocess")))
    listeners = []

    class Listener:
        def __init__(self, config):
            listeners.append((config.host, config.port))

        async def serve(self):
            await asyncio.sleep(0)

    monkeypatch.setattr(server.uvicorn, "Server", Listener)
    dashboard = server.DashboardServer()
    asyncio.run(dashboard.serve())
    assert set(listeners) == {("0.0.0.0", p) for p in ([8000, 8001] if tls else [8000])}
    assert dashboard.new_key() and dashboard.get_url().endswith("192.0.2.1:8000")
    configure.assert_not_called()


@pytest.mark.parametrize("tls,ports", [(False, ["8000"]), (True, ["8000", "8001"])])
def test_explicit_windows_rules_restrict_program_profile_and_subnet(monkeypatch, tls, ports):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(server.DashboardServer, "_ssl_enabled", staticmethod(lambda: tls))
    run = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(subprocess, "run", run)
    server._allow_private_lan()
    assert [call.kwargs["env"]["JARVIS_DASHBOARD_PORT"] for call in run.call_args_list] == ports
    for call in run.call_args_list:
        assert call.kwargs["env"]["JARVIS_DASHBOARD_PROGRAM"] == sys.executable
        command = call.args[0][-1]
        for line in (s for s in command.splitlines() if "NetFirewallRule -Name $name -" in s and "Get-" not in s):
            assert all(x in line for x in ("-Profile Private", "-RemoteAddress LocalSubnet", "-Program", "-Protocol TCP"))
        assert all(x not in command.lower() for x in ("set-netconnectionprofile", "runas", "start-process"))
