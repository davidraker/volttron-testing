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
"""Configuration helpers shared by platform-level tests."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["AgentSpec"]


@dataclass(frozen=True)
class AgentSpec:
    """One agent to install. ``source`` is anything ``vctl install`` accepts, passed to it unchanged: a distribution
    name (the copy installed in the platform's environment, else the one on the package index), a path or a wheel."""
    source: str
    identity: str
    tag: str
    config: str | Path | None = None
