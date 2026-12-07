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
| `--script` | `data/script/sandbox.lua` | Gamemode script path |
| `--port` | `8765` | Local HTTP port (`127.0.0.1`) |
| `--fps` | `15` | Capture rate (only encodes while a viewer or snapshot is active) |
| `--width` | `1280` | Max output width in pixels |
| `--desktop` | `teardown_driver` | Hidden Windows desktop name |
| `--visible` | off | Run on the current desktop instead of a hidden desktop |
| `--token` | none | Optional bearer token for `/act`, `/release`, and `/shot.jpg` |

## HTTP API

All endpoints validate `Host` and reject cross-origin `Origin` headers; mutating routes require `POST` with `Content-Type: application/json`.

- **`GET /`** — Auto-reconnecting live spectator viewer with status/FPS overlay.
- **`GET /stream.mjpg`** — Live MJPEG stream (`multipart/x-mixed-replace`).
- **`GET /shot.jpg`** — Latest JPEG frame (returns `X-Frame-Seq` header; `503` if booting/offline).
- **`GET /status`** — JSON status (`alive`, `pid`, `hwnd`, `ready`, `size`, `seq`, `fps`, `exit_code`, `desktop`).
- **`POST /act`** — Send a serialized input action:
  ```powershell
  # Left-click (optional x, y in pixels or 0.0..1.0 normalized client coords)
  curl -X POST http://127.0.0.1:8765/act -H "Content-Type: application/json" -d '{"click":"left","ms":180}'

  # Hold a single key
  curl -X POST http://127.0.0.1:8765/act -H "Content-Type: application/json" -d '{"key":"W","ms":700}'

  # Hold a key combo (sprint forward)
  curl -X POST http://127.0.0.1:8765/act -H "Content-Type: application/json" -d '{"keys":["SHIFT","W"],"ms":600}'
  ```
- **`POST /release`** — Failsafe to immediately release all held keys and mouse buttons.

## Current Limitations & Roadmap

- **3D mouselook:** Teardown reads first-person camera deltas via `GetRawInputData` (`WM_INPUT`), not `WM_MOUSEMOVE`. Smooth 3D turning/aiming requires a lightweight `dxgi.dll` proxy hook (planned next).
- **Script Version 1 mods:** `-mod_test_host` launches in Teardown's multiplayer (`#version 2`) runtime, which disables legacy single-player v1 scripts. A single-player auto-boot mode is planned for v1 mod testing.
- **Shared `%LOCALAPPDATA%\Teardown`:** Until a `SHGetSpecialFolderPathA` redirect hook is added in `dxgi.dll`, avoid changing game settings or saving in the background instance while playing your main `teardown.exe` session.
