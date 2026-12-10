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
"""Drive a real VOLTTRON platform through its command-line tools, the way an operator does.

The platform runs as a subprocess in a temporary ``VOLTTRON_HOME``, using the Python environment that runs the tests.
Agents are installed with ``vctl install``, configuration is stored with ``vctl config store``, points are read and
written with ``vctl driver`` (the Platform Driver's vctl plugin), and assertions read the platform log. Nothing of the
platform is imported into the test process, so tests written against this class survive platform API changes; for
bus-level assertions use :class:`volttrontesting.PlatformWrapper` instead.

On its first start the platform records the environment it runs in as its poetry project, every distribution as
installed, and locks it without installing anything (volttron-core#398). ``exclude`` passes names to leave out of that
project as the platform's ``poetry-project-exclude`` setting.

Commands run through the standard library's ``subprocess``, which VOLTTRON's gevent patching makes cooperative (it
patches ``subprocess`` with ``os``), and waits use :func:`volttrontesting.waiting.sleep`, which is ``gevent.sleep``
once gevent is imported. So in a gevent process (``PlatformWrapper`` building agents in the test process), agents keep
running while vctl does, and elsewhere these are ordinary blocking calls, which suits tests that do not use gevent.
VOLTTRON does not patch ``time``, so ``time.sleep`` would block agents in the same process.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Callable, Iterable

from volttrontesting.configs import AgentSpec
from volttrontesting.waiting import free_port, sleep

__all__ = ["PlatformCLI", "PlatformError", "WebOptions", "POETRY_LOCAL_CONFIG"]

# Keep poetry (which the platform uses to record installed agents) in the environment running the tests.
POETRY_LOCAL_CONFIG = "[virtualenvs]\ncreate = false\n\n[keyring]\nenabled = false\n"


class PlatformError(RuntimeError):
    pass


@dataclass
class WebOptions:
    """Enable the web service. ``bind_address=None`` picks a free local port; ``secret_key=None`` a random key."""
    bind_address: str | None = None
    secret_key: str | None = None


class PlatformCLI:
    """A platform in ``home`` (conventionally ``<tmp>/volttron_home``; the log goes beside it).

    ``address=None`` gives a platform that listens only on its IPC socket inside ``home``, which is all ``vctl``
    needs and lets any number of instances run side by side; pass ``"auto"`` (a free local TCP port) or an address
    for multi-platform tests. ``exclude`` names distributions to leave out of the platform's poetry project (its
    ``poetry-project-exclude`` setting).
    """

    def __init__(self, home: str | Path, instance_name: str = "volttron-test", *, address: str | None = None,
                 web: WebOptions | bool | None = None, rpc_allow_list: Iterable[str] = (), message_bus: str = "zmq",
                 auth_enabled: bool = True, agent_isolation_mode: bool = False, extra_config: str = "",
                 exclude: Iterable[str] = (), env: dict[str, str] | None = None, agent_monitor_frequency: int = 600):
        self.home = Path(home)
        self.instance_name = instance_name
        self.address = f"tcp://127.0.0.1:{free_port()}" if address == "auto" else address
        if web is True:
            web = WebOptions()
        self.web = web or None
        if self.web is not None:
            self.web = WebOptions(bind_address=self.web.bind_address or f"http://127.0.0.1:{free_port()}",
                                  secret_key=self.web.secret_key or secrets.token_hex(32))
        self.rpc_allow_list = list(rpc_allow_list)
        self.message_bus = message_bus
        self.auth_enabled = auth_enabled
        self.agent_isolation_mode = agent_isolation_mode
        self.extra_config = extra_config
        self.exclude = list(exclude)
        self.agent_monitor_frequency = agent_monitor_frequency
        self.log = self.home.parent / "volttron.log"
        self.stdout = self.home.parent / "volttron.stdout"
        self.bin = Path(sys.executable).parent
        base = dict(os.environ if env is None else env)
        self.env = {**base, "VOLTTRON_HOME": str(self.home), "VIRTUAL_ENV": str(self.bin.parent),
                    "PATH": f"{self.bin}:{base.get('PATH', '')}",
                    "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
        self.process: subprocess.Popen | None = None

    # ------------------------------------------------------------------ availability
    @classmethod
    def missing(cls, *, driver: bool = False, web: bool = False, message_bus: str | None = None,
                auth: bool = True) -> list[str]:
        """What the running environment lacks for a platform (and, if asked, ``vctl driver`` or the web service).

        The message bus is ``message_bus`` if given, else any bus with an available provider
        (:mod:`volttrontesting.providers`); with ``auth``, the platform also needs its one auth module.
        """
        from volttrontesting import providers
        bin = Path(sys.executable).parent
        missing = [exe for exe in ("volttron", "vctl") if not (bin / exe).exists()]
        if message_bus is not None:
            try:
                providers.provider_class("bus", message_bus)
            except providers.ProviderError as e:
                missing.append(f"message bus {message_bus!r}: {e}")
        elif not providers.available("bus"):
            buses = ", ".join(f"{n} ({', '.join(providers.distributions('bus', n))})" for n in providers.registered("bus"))
            missing.append(f"a message bus (registered: {buses})")
        if auth:
            try:
                providers.selected_auth()
            except providers.ProviderError as e:
                missing.append(f"an auth module: {e}")
        if driver and importlib.util.find_spec("volttron.plugins.vctl.driver") is None:
            missing.append("the Platform Driver (for the vctl driver plugin)")
        if web and not _installed("volttron-lib-web"):
            missing.append("volttron-lib-web")
        return missing

    @classmethod
    def available(cls, *, driver: bool = False, web: bool = False, message_bus: str | None = None,
                  auth: bool = True) -> bool:
        return not cls.missing(driver=driver, web=web, message_bus=message_bus, auth=auth)

    # ------------------------------------------------------------------ configuration
    def platform_config(self) -> str:
        lines = ["[volttron]", f"instance-name = {self.instance_name}",
                 f"agent-isolation-mode = {self.agent_isolation_mode}", f"messagebus = {self.message_bus}",
                 f"auth-enabled = {self.auth_enabled}", "server-messagebus-id = vip.server",
                 f"agent-monitor-frequency = {self.agent_monitor_frequency}"]
        if self.address:
            lines.append(f"address = {self.address}")
        if self.exclude:
            lines.append(f"poetry-project-exclude = {', '.join(self.exclude)}")
        if self.web is not None:
            allow = "".join(f"\n    {line}" for line in self.rpc_allow_list)
            lines += ["", "[web]", f"bind-web-address = {self.web.bind_address}",
                      f"web-secret-key = {self.web.secret_key}", f"rpc-allow-list ={allow}"]
        text = "\n".join(lines) + "\n"
        return text + (self.extra_config if self.extra_config.endswith("\n") or not self.extra_config
                       else self.extra_config + "\n")

    @property
    def bind_address(self) -> str | None:
        return self.web.bind_address if self.web is not None else None

    @property
    def web_port(self) -> int | None:
        return int(self.bind_address.rsplit(":", 1)[1].rstrip("/")) if self.bind_address else None

    # ------------------------------------------------------------------ lifecycle
    def start(self, timeout: float = 480.0) -> "PlatformCLI":
        """Prepare the home and launch the platform: :meth:`prepare` then :meth:`launch`."""
        self.prepare()
        return self.launch(timeout)

    def prepare(self) -> "PlatformCLI":
        """Write the platform config, and on the first start the poetry config.

        ``poetry.toml`` is written only if absent. The platform writes its own project on the first start and records
        installed agents in it, so a restart in the same home keeps it. Callers that need files in the home before the
        platform starts (credentials, service config) write them between ``prepare`` and ``launch``.
        """
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config").write_text(self.platform_config())
        if not (self.home / "poetry.toml").exists():
            (self.home / "poetry.toml").write_text(POETRY_LOCAL_CONFIG)
        return self

    def launch(self, timeout: float = 480.0) -> "PlatformCLI":
        """Start the platform process and wait until ``vctl status`` answers (and the web server, with ``web``).

        ``vctl status`` succeeding proves the router, the control service and the control credentials all work; a
        call costs about 0.35 s and a platform typically answers 3 to 7 s after launch.
        """
        with open(self.stdout, "a") as out:
            self.process = subprocess.Popen([str(self.bin / "volttron"), "-vv", "-l", str(self.log)], env=self.env,
                                            cwd=str(self.home.parent), stdout=out, stderr=subprocess.STDOUT)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.process.poll() is not None:
                raise PlatformError(f"platform exited with {self.process.returncode}:\n{self.log_tail()}")
            if self._run(["vctl", "status"], check=False, timeout=30).returncode == 0 and self._web_up():
                return self
            sleep(1)
        raise PlatformError(f"platform did not become ready within {timeout}s:\n{self.log_tail()}")

    def _web_up(self) -> bool:
        if self.web_port is None:
            return True
        try:
            with socket.create_connection(("127.0.0.1", self.web_port), timeout=2):
                return True
        except OSError:
            return False

    def shutdown(self) -> None:
        if self.process is None:
            return
        self._run(["vctl", "shutdown", "--platform"], check=False, timeout=60)
        try:
            self.process.wait(30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(10)
        self.process = None

    def __enter__(self) -> "PlatformCLI":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.shutdown()

    # ------------------------------------------------------------------ logs
    def log_tail(self, lines: int = 40) -> str:
        parts = []
        if self.stdout.exists() and self.stdout.read_text(errors="replace").strip():
            parts.append("--- stdout/stderr ---\n" + "\n".join(self.stdout.read_text(errors="replace").splitlines()[-lines:]))
        log = "\n".join(self.log.read_text(errors="replace").splitlines()[-lines:]) if self.log.exists() else "(no log)"
        parts.append("--- log ---\n" + log)
        return "\n".join(parts)

    def log_size(self) -> int:
        """Current length of the platform log, for use as the ``since`` argument of wait_for_log and log_since."""
        return len(self.log.read_text(errors="replace")) if self.log.exists() else 0

    def log_since(self, since: int) -> str:
        """The platform log text appended after the given log_size() value."""
        return self.log.read_text(errors="replace")[since:] if self.log.exists() else ""

    def wait_for_log(self, pattern: str, timeout: float = 90.0, since: int = 0) -> str:
        """Wait for a line matching the regular expression to appear in the platform log (after offset ``since``)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for line in reversed(self.log_since(since).splitlines()):
                if re.search(pattern, line):
                    return line
            sleep(1)
        raise PlatformError(f"{pattern!r} did not appear in the log within {timeout}s:\n{self.log_tail()}")

    # ------------------------------------------------------------------ commands
    def _run(self, args, check: bool = True, timeout: float = 120.0) -> subprocess.CompletedProcess:
        args = [str(self.bin / args[0]), *map(str, args[1:])]
        result = subprocess.run(args, env=self.env, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode != 0:
            raise PlatformError(f"{' '.join(args)} failed ({result.returncode}):\n{result.stdout}\n{result.stderr}")
        return result

    def vctl(self, *args, timeout: float = 180.0) -> str:
        return self._run(["vctl", *args], timeout=timeout).stdout

    def vctl_json(self, *args, timeout: float = 180.0):
        """Run ``vctl --json <args>`` and return the parsed JSON document.

        Tolerates lines printed before the document: ``vctl --json install`` prints progress messages first
        (volttron-core#364).
        """
        output = self.vctl("--json", *args, timeout=timeout)
        starts = [i for i in (output.find("{"), output.find("[")) if i >= 0]
        if not starts:
            raise PlatformError(f"no JSON document in the output of vctl --json {' '.join(map(str, args))}: {output!r}")
        return json.JSONDecoder().raw_decode(output[min(starts):])[0]

    def python(self, code: str, timeout: float = 60.0) -> str:
        """Run a snippet with the platform's environment (``VOLTTRON_HOME`` set)."""
        return self._run(["python", "-c", code], timeout=timeout).stdout

    # ------------------------------------------------------------------ agents
    def install_agent(self, source: str | Path, vip_identity: str, tag: str, *, config: str | Path | None = None,
                      start: bool = True, timeout: float = 400.0) -> None:
        """Install (editable when ``source`` is a directory) and, by default, start an agent; with ``start`` wait
        until it reports running."""
        args = ["install", str(source), "--vip-identity", vip_identity, "--tag", tag]
        if config is not None:
            args += ["--agent-config", str(config)]
        if start:
            args.append("--start")
        self.vctl(*args, timeout=timeout)
        if start:
            self.wait_for_running(vip_identity)

    def install(self, specs: Iterable[AgentSpec], log: Callable[[str], None] | None = None) -> dict[str, float]:
        """Install and start each agent from ``spec.source``, as ``vctl install`` takes it. Returns seconds per
        identity."""
        timings = {}
        for spec in specs:
            t0 = time.time()
            self.install_agent(spec.source, spec.identity, spec.tag, config=spec.config)
            timings[spec.identity] = time.time() - t0
            if log is not None:
                log(f"installed {spec.identity} in {timings[spec.identity]:.0f}s")
        return timings

    def restart_agent(self, vip_identity: str, tag: str) -> None:
        """Restart an agent, so that it reloads every configuration from the store, and wait until it is running."""
        self.vctl("restart", "--tag", tag)
        self.wait_for_running(vip_identity)

    def wait_for_running(self, vip_identity: str, timeout: float = 60.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if re.search(rf"\s{re.escape(vip_identity)}\s.*running", self.vctl("status")):
                return
            sleep(2)
        raise PlatformError(f'{vip_identity} did not start:\n{self.vctl("status")}\n{self.log_tail()}')

    def store_config(self, identity: str, name: str, path: str | Path, csv: bool = False) -> None:
        self.vctl("config", "store", identity, name, str(path), *(["--csv"] if csv else []))

    def grant(self, identity: str, *rpc_capabilities: str) -> None:
        """Add RPC capabilities to an agent's authorization, through the environment's auth provider (for lib-auth,
        ``vctl authz add agent``). Does nothing on a platform with auth disabled."""
        from volttrontesting import providers
        name = providers.selected_auth() if self.auth_enabled else providers.NO_AUTH
        providers.provider_class("auth", name)().grant(self, identity, rpc_capabilities)

    def add_web_user(self, username: str, password: str, groups: Iterable[str] = ("admin", "vui")) -> None:
        self.python("from volttron.services.web.user_manager import add_web_user; "
                    f"add_web_user({username!r}, {password!r}, {list(groups)!r}, overwrite=True)")

    # ------------------------------------------------------------------ points (vctl driver)
    def driver(self, *args, timeout: float = 90.0):
        """Run a ``vctl driver`` command and return its printed Python literal: a dict, or a (results, errors) pair,
        which the JSON round trip through vctl delivers as a two-element list."""
        return _literal(self._run(["vctl", "driver", *args], timeout=timeout).stdout)

    def get(self, topic: str) -> dict:
        """Values keyed by full topic. For a point topic the dict has one entry."""
        results, errors = self.driver("get", topic)
        if errors:
            raise PlatformError(f"get {topic} failed: {errors}")
        return results

    def get_point(self, topic: str):
        values = self.get(topic)
        if topic not in values:
            raise PlatformError(f"{topic} not returned; got {values}")
        return values[topic]

    def set_point(self, topic: str, value):
        results, errors = self.driver("set", "--", topic, str(value))
        if errors:
            raise PlatformError(f"set {topic} failed: {errors}")
        return results[topic]

    def revert(self, topic: str):
        return self.driver("revert", topic)


def _installed(distribution: str) -> bool:
    try:
        metadata.distribution(distribution)
        return True
    except metadata.PackageNotFoundError:
        return False


def _literal(output: str):
    """The first dict, tuple or list literal in a command's output (vctl may print log lines before it)."""
    start = min((i for i in (output.find(c) for c in "{([") if i >= 0), default=-1)
    if start < 0:
        raise PlatformError(f"unexpected vctl driver output: {output!r}")
    return ast.literal_eval(output[start:].strip())
