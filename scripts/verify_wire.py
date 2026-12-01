"""Verify the MCP server emits only lossless JSON on stdio.

Drives ``python -m swnx_switch.ai.mcp_server`` over stdio without overriding
``PYTHONIOENCODING``, saves each response line, parses it with strict finite
JSON rules, and runs ``swnx_switch.wire.scan`` across the full payload.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swnx_switch import wire  # noqa: E402


class Server:
    def __init__(self) -> None:
        env = dict(os.environ)
        existing_pp = env.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{SRC}{os.pathsep}{existing_pp}" if existing_pp else str(SRC)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "swnx_switch.ai.mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            cwd=str(REPO),
            env=env,
        )
        self.n = 0

    def rpc(self, method: str, params: dict | None = None) -> str:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.n += 1
        payload: dict[str, object] = {"jsonrpc": "2.0", "id": self.n, "method": method}
        if params is not None:
            payload["params"] = params
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline()

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        finally:
            self.proc.wait(timeout=30)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify swnx-switch MCP stdio responses pass lossless-JSON checks.")
    parser.add_argument("--shallow-only", action="store_true", help="Only call swnx_probe(deep=false) (offline).")
    parser.add_argument("--out-dir", type=Path, help="Optional directory to keep captured response JSON lines.")
    args = parser.parse_args(argv)

    depths = (False,) if args.shallow_only else (False, True)
    server = Server()
    temp_ctx = tempfile.TemporaryDirectory(prefix="swnx_verify_wire_", ignore_cleanup_errors=True)
    out_dir = args.out_dir.resolve() if args.out_dir else Path(temp_ctx.name)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        server.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "scan"}})
        failures = 0
        for deep in depths:
            line = server.rpc("tools/call", {"name": "swnx_probe", "arguments": {"deep": deep}})
            name = "probe_deep" if deep else "probe_shallow"
            target = out_dir / f"{name}_response.json"
            target.write_text(line, encoding="utf-8")
            print(f"{name}: {len(line)} bytes -> {target}")
            try:
                parsed = wire.loads_strict(line)
            except (ValueError, json.JSONDecodeError) as exc:
                failures += 1
                print(f"  PARSE FAIL: {exc}")
                continue
            result = parsed.get("result") or {}
            structured = result.get("structuredContent")
            if result.get("isError"):
                failures += 1
            print(f"  isError={result.get('isError')} structuredContent={'yes' if structured is not None else 'no'}")
            for label, value in (("structuredContent", structured), ("whole-line", parsed)):
                problems = wire.scan(value, label)
                if problems:
                    failures += len(problems)
                    for path, kind, shown in problems[:20]:
                        print(f"  HOST-REJECT {kind} at {path} = {shown}")
                else:
                    print(f"  {label}: clean for lossless JSON")
        return 1 if failures else 0
    finally:
        server.close()
        temp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
