"""volttrontesting.waiting: free_port, port_open and wait_for."""
import socket
import subprocess
import sys
import types

import pytest

from volttrontesting import waiting
from volttrontesting.waiting import free_port, port_open, wait_for


def test_importing_the_module_imports_nothing_heavy():
    code = ("import sys, volttrontesting.waiting; "
            "print(sorted(m for m in ('gevent', 'volttron', 'docker', 'requests') if m in sys.modules))")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "[]"


def test_a_reserved_port_can_be_bound_with_so_reuseaddr():
    port = free_port()
    with socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", port))
        server.listen(1)
        assert port_open("127.0.0.1", port)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the kernel's choice of port 0 is Linux behaviour")
def test_binding_port_zero_does_not_hand_out_a_reserved_port():
    reserved = {free_port() for _ in range(20)}
    handed_out = set()
    for _ in range(200):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            handed_out.add(s.getsockname()[1])
    assert not reserved & handed_out


def test_port_open_is_false_when_nothing_listens():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]                  # bound but not listening: connections are refused
        assert not port_open("127.0.0.1", port, timeout=0.2)


def test_wait_for_returns_the_first_truthy_value():
    values = iter([0, None, "", "ready"])
    assert wait_for(lambda: next(values), timeout=2, interval=0.001) == "ready"


def test_wait_for_returns_the_last_value_after_the_deadline():
    assert wait_for(lambda: [], timeout=0.05, interval=0.01) == []


def test_wait_for_ignores_exceptions_unless_told_not_to():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("still starting")
        return True

    assert wait_for(flaky, timeout=2, interval=0.001) is True
    with pytest.raises(ConnectionError):
        wait_for(lambda: (_ for _ in ()).throw(ConnectionError("down")), timeout=0.05, ignore=())


def test_wait_for_sleeps_with_gevent_once_gevent_is_imported(monkeypatch):
    slept = []
    monkeypatch.setitem(sys.modules, "gevent", types.SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr(waiting.time, "sleep", lambda s: pytest.fail("time.sleep used although gevent is imported"))
    values = iter([False, False, True])
    assert wait_for(lambda: next(values), timeout=2, interval=0.01) is True
    assert slept == [0.01, 0.01]


def test_sleep_is_cooperative_once_gevent_is_imported(monkeypatch):
    slept = []
    monkeypatch.setitem(sys.modules, "gevent", types.SimpleNamespace(sleep=slept.append))
    monkeypatch.setattr(waiting.time, "sleep", lambda s: pytest.fail("time.sleep used although gevent is imported"))
    waiting.sleep(0.25)
    assert slept == [0.25]
