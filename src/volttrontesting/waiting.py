# -*- coding: utf-8 -*- {{{
# ===----------------------------------------------------------------------===
#
#                 Installable Component of Eclipse VOLTTRON
#
# ===----------------------------------------------------------------------===
#
# Copyright 2026 Battelle Memorial Institute
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may not
# use this file except in compliance with the License. You may obtain a copy
# of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.
#
# ===----------------------------------------------------------------------===
# }}}
"""Small helpers for tests that start servers: a free port, whether a port accepts connections, a sleep, and polling.

Standard library only, and importing this module imports nothing heavy, so any test may use it. ``sleep`` and
``wait_for`` are cooperative when gevent is in use, so a wait does not block a gevent server or agent running in the
same process. VOLTTRON does not patch ``time`` (agents' processes do not), so code that waits beside gevent uses these
or ``gevent.sleep``.
"""
import socket
import sys
import time
from typing import Any, Callable

__all__ = ["free_port", "port_open", "sleep", "wait_for"]


def _family(host: str) -> socket.AddressFamily:
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def free_port(host: str = "127.0.0.1") -> int:
    """A TCP port on ``host`` that the kernel will not hand out to anyone binding port 0 for about a minute.

    The port is reserved in TIME_WAIT, the technique of Yelp's ``ephemeral-port-reserve``: bind and listen on port 0,
    connect to it, accept, and close the accepted side first. That side's TIME_WAIT keeps the port out of the
    kernel's choices for port 0, so other tests and other runs do not take it. A server binding it explicitly with
    ``SO_REUSEADDR`` gets it at once. gevent's ``StreamServer``, asyncio, modbus_tk, Go, Rust and mosquitto set that by
    default on Linux; Python's ``socketserver.TCPServer`` does not unless ``allow_reuse_address`` is set, and without
    it the bind fails until the TIME_WAIT expires.

    This narrows the race between choosing a port and binding it, but cannot close it: a program that binds the
    port explicitly can still take it. A server in the test process should bind port 0 itself and report its port.
    UDP ports are not reserved.
    """
    family = _family(host)
    with socket.socket(family, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.socket(family, socket.SOCK_STREAM) as client:
            client.connect((host, port))
            accepted, _ = listener.accept()
            accepted.close()                    # closed first, so the TIME_WAIT is on the listening port's side
    return port


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """True if something accepts TCP connections on ``host:port``."""
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except OSError:
        return False


def sleep(seconds: float) -> None:
    """``gevent.sleep`` once gevent has been imported, else ``time.sleep``."""
    gevent = sys.modules.get("gevent")
    if gevent is not None:
        gevent.sleep(seconds)
    else:
        time.sleep(seconds)


def wait_for(predicate: Callable[[], Any], timeout: float = 5.0, interval: float = 0.05, *,
             ignore: tuple[type[BaseException], ...] = (Exception,)) -> Any:
    """Poll ``predicate`` until it returns something truthy or ``timeout`` seconds pass.

    Returns the truthy value, or the result of one last call after the deadline (falsy, or ``None`` if that call
    raised). Exceptions listed in ``ignore`` count as "not yet", so a predicate may touch a service that is still
    starting; pass ``ignore=()`` to let them propagate. Sleeps with ``gevent.sleep`` when gevent has been imported,
    else ``time.sleep``.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except ignore:
            value = None
        if value:
            return value
        sleep(interval)
    try:
        return predicate()
    except ignore:
        return None
