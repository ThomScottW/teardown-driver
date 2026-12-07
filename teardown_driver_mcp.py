"""Zero-dependency stdio JSON-RPC 2.0 MCP server for teardown-driver."""

from __future__ import annotations

import base64
import json
import sys
import time
from typing import Any

SUPPORTED_PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}

TOOLS = [
    {
        "name": "act",
        "description": (
            "Run a sequence of input/observation steps in Teardown and return status, "
            "incremental log delta, and fresh client-area JPEG frame(s). Empty steps=[] "
            "returns a fresh screenshot + status. All held inputs auto-release on completion. "
            "Steps: {key, ms?, x?, y?} (A-Z, 0-9, F1-F12, SPACE, ESC, ENTER, TAB, SHIFT, CTRL, "
            "ALT, BACKSPACE, DELETE, INSERT, HOME, END, PAGEUP, PAGEDOWN, UP/DOWN/LEFT/RIGHT, "
            "LMB, RMB, MMB; x/y are normalized 0..1 image coords), {keys:[...], ms?}, "
            "{down:key}, {up:key}, {move:[x,y]}, {text:str}, {wait:ms}, {shot:true}. "
            "Caps: <=30s total, <=8 shots. Use width=640 for multi-frame motion bursts. "
            "Note: Teardown buffers -logfile in ~4 KB chunks so short log deltas may lag."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "Ordered action/shot steps. If no shot step is present, one final shot is captured.",
                    "items": {"type": "object"},
                },
                "width": {
                    "type": "integer",
                    "description": "Optional max JPEG width in pixels (default: server width; use 640 for bursts).",
                },
            },
        },
    },
    {
        "name": "log",
        "description": "Read or search the dedicated Teardown -logfile tail (last N lines, optional regex grep; note Teardown buffers small logs until ~4 KB).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "grep": {"type": "string", "description": "Optional case-insensitive regex filter."},
                "lines": {"type": "integer", "description": "Max lines to return (default 100, max 400)."},
            },
        },
    },
    {
        "name": "restart",
        "description": "Stop and relaunch Teardown (optionally switching map, mod_id, layers, or script) and wait until ready.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": {"type": "string", "description": "Optional map XML path."},
                "mod_id": {"type": "string", "description": "Optional mod ID (e.g. local-dam-dev-staging)."},
                "layers": {"type": "string", "description": "Optional scene layers."},
                "script": {"type": "string", "description": "Optional gamemode script path."},
            },
        },
    },
]


def _text(obj: Any) -> dict[str, Any]:
    return {"type": "text", "text": obj if isinstance(obj, str) else json.dumps(obj)}


def _err(msg: str) -> dict[str, Any]:
    return {"content": [_text(msg)], "isError": True}


def _int_opt(val: Any, default: int | None, name: str) -> int | None:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"'{name}' must be an integer")
    return val


def serve(session: Any) -> int:
    # Keep stdout exclusively for NDJSON MCP frames.
    out = sys.stdout.buffer
    sys.stdout = sys.stderr
    inp = sys.stdin.buffer
    log_offset = 0
    last_drv: Any = None

    def send(msg: dict[str, Any]) -> None:
        out.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
        out.flush()

    def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        nonlocal log_offset, last_drv
        if name == "restart":
            drv = session.restart(
                map_arg=args.get("map"),
                mod_id=args.get("mod_id"),
                layers=args.get("layers"),
                script=args.get("script"),
            )
            last_drv = drv
            log_offset = 0
            return {"content": [_text(drv.status())]}

        drv = session.ensure_started()
        if drv is not last_drv:
            last_drv = drv
            log_offset = 0

        if name == "log":
            lines = max(1, min(400, _int_opt(args.get("lines"), 100, "lines") or 100))
            grep = args.get("grep")
            if grep is not None and not isinstance(grep, str):
                return _err("'grep' must be a string")
            _, text = drv.read_log(lines=lines, grep=grep or None)
            return {"content": [_text(text or "(log empty)")]}

        if name == "act":
            steps = args.get("steps")
            if steps is None:
                steps = []
            if not isinstance(steps, list):
                return _err("'steps' must be a list")
            width = _int_opt(args.get("width"), None, "width")
            t0 = time.monotonic()
            res = drv.dispatch_action({"steps": steps, "width": width, "auto_shot": True})
            if not res.get("ok"):
                return _err(str(res.get("error", "action failed")))
            log_offset, delta = drv.read_log(since=log_offset, max_bytes=4096)
            st = drv.status()
            meta = {
                "ok": True,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
                "alive": st["alive"],
                "ready": st["ready"],
                "size": st["size"],
                "fps": st["fps"],
                "exit_code": st["exit_code"],
                "seqs": res.get("seqs", []),
                "log": delta,
            }
            content: list[dict[str, Any]] = [_text(meta)]
            for jpg in res.get("frames", []):
                content.append({
                    "type": "image",
                    "data": base64.b64encode(jpg).decode("ascii"),
                    "mimeType": "image/jpeg",
                })
            return {"content": content}

        return _err(f"unknown tool: {name}")

    valid_tools = {t["name"] for t in TOOLS}
    try:
        for raw in inp:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception as exc:
                send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}})
                continue
            if not isinstance(msg, dict):
                send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
                continue
            has_id = "id" in msg
            req_id = msg.get("id")
            method = msg.get("method")
            if not has_id:
                continue  # Never reply to notifications (e.g. notifications/initialized).
            if not isinstance(method, str):
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "missing method"}})
                continue
            raw_params = msg.get("params")
            if raw_params is not None and not isinstance(raw_params, dict):
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "params must be an object"}})
                continue
            params = raw_params or {}
            try:
                if method == "initialize":
                    pv = params.get("protocolVersion")
                    proto = pv if pv in SUPPORTED_PROTOCOLS else "2025-03-26"
                    send({
                        "jsonrpc": "2.0", "id": req_id,
                        "result": {
                            "protocolVersion": proto,
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "teardown-driver", "version": "0.2.0"},
                        },
                    })
                elif method == "ping":
                    send({"jsonrpc": "2.0", "id": req_id, "result": {}})
                elif method == "tools/list":
                    send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
                elif method == "tools/call":
                    tname = params.get("name")
                    targs = params.get("arguments")
                    if targs is None:
                        targs = {}
                    if not isinstance(tname, str) or not isinstance(targs, dict):
                        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "invalid params"}})
                    elif tname not in valid_tools:
                        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"unknown tool: {tname}"}})
                    else:
                        try:
                            res = call_tool(tname, targs)
                        except Exception as exc:
                            res = _err(str(exc))
                        send({"jsonrpc": "2.0", "id": req_id, "result": res})
                else:
                    send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}})
            except (BrokenPipeError, OSError):
                break
            except Exception as exc:
                try:
                    send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}})
                except (BrokenPipeError, OSError):
                    break
    except (KeyboardInterrupt, BrokenPipeError, OSError):
        pass
    finally:
        session.stop()
    return 0


def main() -> int:
    import teardown_driver
    return teardown_driver.main(["--mcp", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
