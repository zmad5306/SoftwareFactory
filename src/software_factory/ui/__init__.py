"""Local web dashboard backend for SoftwareFactory (`factory ui`)."""

from __future__ import annotations

from software_factory.ui.runtime import FactoryRuntimeManager
from software_factory.ui.server import create_app

__all__ = ["FactoryRuntimeManager", "create_app"]
