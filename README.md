# MoshCam

**Real-time H.264 bitstream datamoshing webcam app in pure Python** — inspired by **[Supermosh](https://supermosh.github.io/)** by **[Nino Filiu](https://ninofiliu.com)**.

> **Credit to the original creator:** MoshCam is an independent Python implementation inspired by **[Supermosh](https://github.com/supermosh/supermosh.github.io)** — *"The first browser-based datamosh editor"* — created by **Nino Filiu** ([ninofiliu.com](https://ninofiliu.com)). The `Stretch` (`S`), `Glide` (`G`), `Break` (`B`), and `Clean` (`C`) live workflow is modeled after [supermosh.github.io/live](https://supermosh.github.io/live). See [CREDITS.md](CREDITS.md) for full attribution.

Unlike shader "glitch" filters, **MoshCam** manipulates real constrained-baseline H.264 packets (`I`-frames and `P`-frames) live via **PyAV (`libavcodec`)** — zero B-frames, 1 reference frame, suppressed scenecuts, and live packet replay/dropping — strictly matching your **camera driver's native default 16:9 resolution and FPS 1:1**.

<p align="center">
  <img src="assets/screenshot.png" alt="MoshCam v2.5.1 control panel showing native camera selection, OBS and Direct Hook outputs, hotkey customization, and live effect deck" width="540" />
  <br />
  <sub><em>MoshCam v2.5.1 UI (screenshot shows customized Numpad hotkeys <code>Num1</code>–<code>Num7</code>; defaults are <code>F6</code>–<code>F10</code>).</em></sub>
</p>

---

## Single-File Portable App (`MoshCam.exe`)

Download **`MoshCam-v2.5.1-win64.zip`** from [GitHub Releases](https://github.com/Syed1611/MoshCam/releases/latest), extract it, and double-click **`MoshCam.exe`**:

- **Literally one EXE** (`--onefile` — no `_internal\` folder, no `.bat` files, no Python/pip/FFmpeg required).
- **Camera stays OFF on launch** until you click **`START CAMERA`**.
- **First-time setup notice:** checks cameras, OBS Virtual Camera, and UnityCapture, saves your permanent settings folder in `%LOCALAPPDATA%\MoshCam\`, and offers guided one-click UnityCapture setup if missing.
- **Safe to move anywhere:** drag `MoshCam.exe` to your Desktop or another drive—it never breaks with missing DLLs and reads `%LOCALAPPDATA%\MoshCam\state.json` so it never re-downloads or re-runs setup.
- **Windows SmartScreen note:** Unsigned indie executables may trigger *"Windows protected your PC"* on first launch → click **More info → Run anyway**. Releases include `SHA256SUMS.txt` and are built reproducibly via [build-release.yml](.github/workflows/build-release.yml).

---

## Only 2 Output Targets

Which option should you pick?

1. **Option 1 — `OBS`** *(pick this if you already have OBS Studio installed)*
   - Uses the **`OBS Virtual Camera`** driver directly from Python (**not** an OBS plugin; OBS Studio stays closed).
   - Select **`OBS Virtual Camera`** as your camera inside Discord, Zoom, your browser, or wherever you want to use MoshCam.

2. **Option 2 — `Direct Hook (No OBS)`** *(pick this if you don't have OBS Studio)*
   - Uses [UnityCapture](https://github.com/schellingb/UnityCapture) (no full OBS install required).
   - If not installed yet, MoshCam downloads the official GitHub ZIP over **HTTPS**, verifies **Zip-Slip safety**, **PE `MZ` headers**, and **SHA-256 digests**, extracts permanently to `%LOCALAPPDATA%\MoshCam\drivers\UnityCapture\Install\`, shows a plain-English explanation before Windows' official **UAC** prompt, runs `regsvr32.exe /s`, verifies registration in the Windows Registry, and offers an automatic relaunch.
   - Select **`Unity Video Capture`** as your camera inside Discord, Zoom, your browser, or wherever you want to use MoshCam *(restart that app once if it doesn't appear yet)*.
   - Remove anytime from **`Info & Uninstall → Remove Direct Hook`** (`regsvr32.exe /s /u`).

---

## Security Design

- **No silent auto-execution:** The GitHub update watcher (`supermosh/supermosh.github.io` and `Syed1611/MoshCam`) is **strictly read-only**—it only shows a clickable notice, never downloads or runs remote app code behind your back.
- **Download hardening:** HTTPS-only, allowlisted GitHub hosts (`github.com` / `codeload.github.com`), 50 MB download / 100 MB extract caps, Zip-Slip path traversal checks, PE `MZ` header check, and recorded SHA-256 verification.
- **Explicit elevation:** Standard Windows UAC prompt (`ShellExecuteExW` with `runas`) only after an in-app explanation.
- **Single-instance guard:** Prevents duplicate windows from fighting over the same webcam.

---

## Controls (Customizable Global Hotkeys!)

Uses native Windows **`RegisterHotKey`** (works across Discord, Chrome, OBS, games, *and* the preview window — no Admin rights, no `pynput` hooks, `MOD_NOREPEAT` enabled). There are no hidden conflicting preview-window keys (only `Esc` / `X` closes the preview).

**How to change hotkeys:**
1. Click **`Customize Hotkeys`** inside **Card 3 (`CONTROLS`)**.
2. Click **`Set Key`** next to any action and press your new key or combo (e.g. `F2`, `Alt+1`, `Ctrl+Shift+S`).
3. Click **`Save & Apply`** — saved to `%LOCALAPPDATA%\MoshCam\state.json` and hot-reloaded live without restarting the camera!

| Default Key | Action |
| --- | --- |
| `F6` | Toggle **Stretch** (replay P-frames ×N for motion smearing) |
| `F7` | Toggle **Glide** (loop last P-frame continuously / Bloom drift) |
| `F8` | Toggle **Break** (freeze call feed, track new pose, rip on release) |
| `F9` | **Clean** (force explicit I-frame back to normal) |
| `F10` | Toggle **Bypass** (raw un-moshed webcam pass-through) |
| `Ctrl+Shift+[` / `]` | Adjust Stretch multiplier (`2`–`12`, default `4`) |
| `Ctrl+Shift+M` | Toggle horizontal mirror |
| `Ctrl+Shift+Q` | Stop camera |

---

## Architecture

```mermaid
flowchart LR
    GUI["MoshCamGUI (First-Run Notice + 2 Outputs)"] -->|"START CAMERA"| A["Webcam / MP4 (CAP_MSMF Native 1:1)"]
    A --> B["libx264 Encoder (Baseline, Zero-Latency, GOP=100k)"]
    B --> C{"Bitstream Mosh Router"}
    C -->|"LIVE"| D["h264 Decoder"]
    C -->|"STRETCH (S)"| E["Replay P-Frame xN"] --> D
    C -->|"GLIDE (G)"| F["Loop Last P-Frame"] --> D
    C -->|"BREAK (B)"| G["Drop Packet (Encoder Keeps Tracking)"]
    C -->|"CLEAN (C)"| H["Force I-Frame"] --> D
    D --> I["OBS Virtual Camera OR UnityCapture"]
    D --> J["Local Preview (HUD + Private Break Ghost)"]
    I --> K["Discord / Zoom / Teams"]
```

---

## Building From Source

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]" pyinstaller

pytest -v             # Codec, capture, setup manager & security tests
.\build_release.ps1   # Builds dist\MoshCam-v2.5.1-win64.zip + SHA256SUMS.txt
```
