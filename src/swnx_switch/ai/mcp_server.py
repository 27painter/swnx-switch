"""Dependency-free MCP stdio server exposing the swnx-switch tools.

Why hand-rolled instead of the official SDK: this server has to run inside the
user's DSH/CAD environment where only ``pywin32`` is guaranteed.  The MCP stdio
transport is newline-delimited JSON-RPC 2.0, so the wire half is small; the
semantic half is ``tools/list`` + ``tools/call`` + ``initialize``.

stdout is protocol-only.  Anything diagnostic goes to stderr, because a stray
``print`` on stdout corrupts the stream and the client then sees a server that
"dies silently".
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any

from .. import __version__
from . import wire
from .tools import TOOLS, call_tool

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _configure_stdio_utf8() -> None:
    """Reconfigure MCP stdio streams to UTF-8 so Chinese/Unicode never fails on Windows."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _log(message: str) -> None:
    try:
        sys.stderr.write(f"[swnx-switch] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _send(payload: Any) -> None:
    """Write one protocol line; never emit NaN/Infinity or crash on encoding."""
    try:
        line = wire.dumps(payload)
    except Exception:  # pragma: no cover - last-resort guard
        req_id = payload.get("id") if isinstance(payload, dict) else None
        line = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": "unserialisable response"}},
            ensure_ascii=True,
        )
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except UnicodeEncodeError:  # pragma: no cover - fallback if stdout couldn't reconfigure
        try:
            sys.stdout.buffer.write((line + "\n").encode("utf-8", errors="replace"))
            sys.stdout.buffer.flush()
        except Exception:
            ascii_line = json.dumps(wire.sanitize(payload), ensure_ascii=True, allow_nan=False)
            sys.stdout.write(ascii_line + "\n")
            sys.stdout.flush()


def _result(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def handle(request: Any, context: dict) -> dict | None:
    if not isinstance(request, dict):
        return _error(None, -32600, "invalid request: expected JSON object")
    method = request.get("method")
    request_id = request.get("id")
    raw_params = request.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return _error(request_id, -32602, "invalid params: expected object")
    params = raw_params or {}

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return _result(
            request_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "swnx-switch", "version": __version__},
                "instructions": (
                    "swnx-switch 读取 SolidWorks/NX 零件为中立模型并互转格式。"
                    "先调用 swnx_probe 确认环境（deep=true 会真的试启动一次）；"
                    "转换前用 swnx_read_part 看零件摘要；"
                    "长转换用 swnx_convert_start + swnx_job_status 轮询（能看到 stage 与耗时），"
                    "不要把同一个转换重复发起。"
                ),
            },
        )
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None  # notifications never get a reply
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        raw_arguments = params.get("arguments")
        if raw_arguments is not None and not isinstance(raw_arguments, dict):
            return _error(request_id, -32602, "invalid params: arguments must be an object")
        arguments = raw_arguments or {}
        if not isinstance(name, str) or not name.strip():
            return _error(request_id, -32602, "invalid params: missing tool name")
        _log(f"tools/call {name} {wire.dumps(arguments)[:200]}")
        outcome = call_tool(name, arguments, context=context)
        content = [{"type": "text", "text": outcome.get("text") or ""}]
        result: dict[str, Any] = {"content": content, "isError": bool(outcome.get("isError"))}
        if isinstance(outcome.get("data"), dict):
            # Sanitised again here: a handler may embed a value from a driver
            # payload that this module never saw.
            result["structuredContent"] = wire.sanitize(outcome["data"])
        return _result(request_id, result)
    if method in ("resources/list", "prompts/list", "logging/setLevel"):
        if method == "resources/list":
            return _result(request_id, {"resources": []})
        if method == "prompts/list":
            return _result(request_id, {"prompts": []})
        return _result(request_id, {})
    if request_id is None:
        return None
    return _error(request_id, -32601, f"method not found: {method}")


def _handle_guarded(item: Any, context: dict) -> dict | None:
    try:
        return handle(item, context)
    except Exception as exc:  # a tool bug must not kill the session
        _log("unhandled exception:\n" + traceback.format_exc())
        req_id = item.get("id") if isinstance(item, dict) else None
        return _error(req_id, -32603, f"internal error: {exc}")


def serve(*, workdir: str | None = None, outdir: str | None = None) -> int:
    _configure_stdio_utf8()
    context = {"workdir": workdir, "outdir": outdir}
    _log(f"serving MCP over stdio (version {__version__})")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            _send(_error(None, -32700, f"parse error: {exc}"))
            continue
        if isinstance(payload, list):
            if not payload:
                _send(_error(None, -32600, "invalid request: empty batch"))
                continue
            replies = [reply for reply in (_handle_guarded(item, context) for item in payload) if reply]
            if replies:
                _send(replies)
            continue
        if not isinstance(payload, dict):
            _send(_error(None, -32600, "invalid request: expected JSON object or array"))
            continue
        reply = _handle_guarded(payload, context)
        if reply:
            _send(reply)
    _log("stdin closed, exiting")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(serve())
