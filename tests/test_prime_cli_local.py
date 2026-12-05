"""WP-001: `python -m core.prime.cli ask --local-model` must fail closed, without a traceback, when the loopback
model service is absent or replies with something unusable, and must keep working when the model is installed."""
import json

import pytest
import requests

from core.prime import cli
from core.prime.gateway import LocalGateway


class _Host:
    """Stands in for the Coordinator so no specialist process starts."""
    def __init__(self):
        self.calls = []
        self.registry = None

    async def run(self, route, scopes=(), limits=None, gateway=None):
        self.calls.append(gateway)
        return {"status": "completed", "results": [], "gateway_model": getattr(gateway, "model", None)}


@pytest.fixture
def host(monkeypatch):
    h = _Host()
    monkeypatch.setattr(cli, "Coordinator", lambda: h)
    return h


@pytest.mark.parametrize("failure", [
    requests.ConnectTimeout("connect timeout=1"),          # what this PC produced with no Ollama running
    requests.ConnectionError("connection refused"),
    requests.HTTPError("500 Server Error"),
    KeyError("models"),                                     # a reply without the expected catalog field
    ValueError("not JSON"),
    AttributeError("'str' object has no attribute 'get'"),   # {"models": ["llama3"]} from something else on :11434
])
def test_unreachable_or_malformed_local_service_fails_closed(monkeypatch, capsys, host, failure):
    def broken(cls=None):
        raise failure
    monkeypatch.setattr(LocalGateway, "catalog", classmethod(lambda cls: broken()))
    code = cli.main(["ask", "Compute angular momentum for I=2, w=-3", "--agent", "athena", "--local-model", "llama3"])
    out, err = capsys.readouterr()
    assert code == 2
    assert "Traceback" not in out + err
    assert "local model service" in err.lower() and "unavailable" in err.lower()
    assert host.calls == []                                  # nothing ran, no other provider was tried


def test_model_not_installed_is_still_a_usage_error(monkeypatch, host):
    monkeypatch.setattr(LocalGateway, "catalog", classmethod(lambda cls: [{"name": "qwen3:4b"}]))
    with pytest.raises(SystemExit) as stop:
        cli.main(["ask", "x", "--agent", "athena", "--local-model", "llama3"])
    assert stop.value.code == 2 and host.calls == []


def test_installed_local_model_is_used(monkeypatch, capsys, host):
    monkeypatch.setattr(LocalGateway, "catalog", classmethod(lambda cls: [{"name": "llama3"}]))
    code = cli.main(["ask", "x", "--agent", "athena", "--local-model", "llama3", "--json"])
    assert code == 0
    assert len(host.calls) == 1 and isinstance(host.calls[0], LocalGateway) and host.calls[0].model == "llama3"
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
