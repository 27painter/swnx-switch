"""Backwards-compatible re-export of :mod:`swnx_switch.wire`."""

from ..wire import (
    MAX_DEPTH,
    MAX_SAFE_INT,
    dumps,
    loads_strict,
    parse_constant,
    sanitize,
    scan,
)

__all__ = ["sanitize", "dumps", "parse_constant", "loads_strict", "scan", "MAX_SAFE_INT", "MAX_DEPTH"]
