# teardown-driver

Run a real **Teardown** instance (`teardown_modtest.exe`) in an isolated background Windows desktop, watch it live in your browser, and drive gameplay inputs over a local HTTP API—with **zero focus steal and zero cursor hijack**, even while playing your main `teardown.exe` session.

## How It Works

1. **Second instance without Steam lock:** Launches `teardown_modtest.exe` (which does not import `steam_api64.dll`) with `SteamAppId=1167630` and `-windowed -quarter_screen -mod_test_host`, skipping menus and loading straight into `PLAY` in ~5 seconds.
2. **Isolated Windows desktop (`CreateDesktopW`):** By default, spawns the game inside a dedicated background Windows desktop (`WinSta0\teardown_driver`) attached to a Windows **Job Object** (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) so it never clutters your screen, never steals focus, and can never leave orphan processes on exit.
3. **Zero-focus D3D12 capture:** A single desktop-bound worker thread captures frames via Win32 `PrintWindow(..., PW_RENDERFULLCONTENT)` with cached GDI buffers (zero per-frame handle leaks) and streams them at ~15 FPS over MJPEG.
4. **Zero-focus input injection:** Serializes keyboard holds/combos (`WM_KEYDOWN`/`WM_KEYUP` with hardware scan codes) and client-relative clicks (`WM_LBUTTONDOWN`/`WM_RBUTTONDOWN`) directly to the game's `HWND` via `PostMessageW`, with guaranteed `try/finally` key release.

## Quickstart

Requires **Windows 10/11**, **Teardown** (with Steam running), and **Python 3.10+**.

```powershell
pip install -e .
teardown-driver
```

Then open **`http://127.0.0.1:8765`** in your browser.

To launch a specific local mod map instead of the stock sandbox:

```powershell
teardown-driver --map "C:\Users\you\Documents\Teardown\mods\my_map\main.xml"
```

Pass `--visible` to run on your current desktop instead of a hidden desktop.

## CLI Options

| Flag | Default | Description |
|---|---|---|
| `--teardown-dir` | Auto-discovered via Steam | Path to Teardown install directory (or `TEARDOWN_DIR` env var) |
| `--map` | Bundled `arena.xml` | Map `.xml` path |
| `--mod-id` | Auto-derived | Mod ID passed to `-mod_test_host` |
| `--layers` | `""` | Optional scene layers |
| `--script` | `data/script/sandbox.lua` | Gamemode script path |
| `--host` / `--port` | `127.0.0.1` / `8765` | Local HTTP bind host and port |
| `--fps` | `15` | Capture rate (only encodes while a viewer or snapshot is active) |
| `--width` / `--quality` | `1280` / `82` | Max output width (px) and JPEG quality (`30..95`) |
| `--desktop` | `teardown_driver` | Hidden Windows desktop name |
| `--visible` | off | Run on the current desktop instead of a hidden desktop |
| `--logfile` | `%TEMP%/teardown_driver_<port>.log` | Dedicated Teardown log file path |
| `--token` | none | Optional bearer token for `/act`, `/release`, `/shot.jpg`, and `/log` |
| `--mcp` | off | Run as stdio MCP server (lazy-boots Teardown; viewer still runs) |

## MCP Server (Zero Extra Dependencies)

Run `teardown-driver --mcp` (or `teardown-driver-mcp`) to expose Teardown over stdio JSON-RPC 2.0 MCP. Teardown lazy-boots on the first tool call while keeping the live browser viewer up at `http://127.0.0.1:8765`:

```json
{
  "mcpServers": {
    "teardown-driver": {
      "command": "teardown-driver-mcp"
    }
  }
}
```

**3 MCP tools:**
- **`act`** `{steps?: Step[], width?: int}` — Runs a timeline of steps, auto-releases held inputs, and returns `{ok, elapsed_ms, alive, ready, size, fps, exit_code, seqs, log}` + native base64 client-area JPEG frame(s). Empty `steps: []` returns a fresh screenshot + status.
  - Steps: `{"key":"W","ms":80}` (`A-Z`, `0-9`, `F1-F12`, `SPACE`, `ESC`, `ENTER`, `TAB`, `SHIFT`, `CTRL`, `ALT`, `BACKSPACE`, `DELETE`, `INSERT`, `HOME`, `END`, `PAGEUP`, `PAGEDOWN`, `UP/DOWN/LEFT/RIGHT`, `LMB`, `RMB`, `MMB`; optional normalized `0..1` `x`,`y`), `{"keys":["SHIFT","W"],"ms":600}`, `{"down":"W"}`, `{"up":"W"}`, `{"move":[0.5,0.95]}`, `{"text":"tank"}`, `{"wait":500}`, `{"shot":true}`.
  - Motion burst example: `[{"shot":true},{"wait":700},{"shot":true},{"wait":700},{"shot":true}]` with `"width": 640`.
- **`log`** `{grep?: str, lines?: int}` — Reads/searches the dedicated Teardown `-logfile` tail.
- **`restart`** `{map?, mod_id?, layers?, script?}` — Relaunches Teardown and waits until ready.

## HTTP API

All endpoints validate `Host` and reject cross-origin `Origin` headers; `POST /act` requires `Content-Type: application/json` (`POST /release` needs no body).

- **`GET /`** — Auto-reconnecting live spectator viewer with status/FPS overlay.
- **`GET /stream.mjpg`** — Live MJPEG stream (`multipart/x-mixed-replace`).
- **`GET /shot.jpg`** — Latest client-area JPEG frame (`?fresh=1` forces a new frame; returns `X-Frame-Seq`).
- **`GET /status`** — JSON status (`alive`, `pid`, `hwnd`, `ready`, `size`, `seq`, `fps`, `exit_code`, `desktop`).
- **`GET /log`** — Dedicated log tail (`?since=<offset>&lines=<N>&grep=<regex>`).
- **`POST /act`** — Send a single legacy action or a batched `{"steps":[...], "width":1024}` sequence.
- **`POST /release`** — Out-of-band failsafe that aborts any running hold and releases all held inputs.

## Current Limitations & Roadmap

- **3D mouselook & scroll wheel:** Teardown reads first-person camera deltas and mouse-wheel scroll via Raw Input (`GetRawInputData`), not `WM_MOUSEMOVE`/`WM_MOUSEWHEEL`. Smooth 3D turning/aiming/flinging requires a `dxgi.dll` proxy hook (`{"look":[dx,dy]}` step, planned next).
- **Script Version 1 mods (DAM, Physics Gun, Gore, Noclip, etc.):** `-mod_test_host` launches in Teardown's multiplayer (`#version 2`) runtime, which disables legacy single-player v1 mods and greys out Subscribed/Local mods in the Spawn menu. A single-player boot mode is planned next.
- **Shared `%LOCALAPPDATA%\Teardown`:** Until a `SHGetSpecialFolderPathA` redirect hook is added in `dxgi.dll`, avoid changing game settings or saving in the background instance while playing your main `teardown.exe` session.
