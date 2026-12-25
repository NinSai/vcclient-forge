"""VCClient Forge backend package.

Keep this module import-light: importing any ``vcclient.*`` submodule runs
this file first, and the startup shell must listen before ONNX Runtime /
device providers load. ``setup_runtime_env`` therefore resolves lazily; the
entry point and ``vcclient.device`` call it explicitly before device work.
"""

from __future__ import annotations

from typing import Any

__all__ = ["setup_runtime_env"]


def __getattr__(name: str) -> Any:
    if name == "setup_runtime_env":
        from .device import setup_runtime_env

        return setup_runtime_env
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
