# Credits & Attribution

## Original Concept & Inspiration

**MoshCam** is an independent Python implementation inspired by **[Supermosh](https://supermosh.github.io/)**, created by **[Nino Filiu](https://ninofiliu.com)**.

From the official [Supermosh README](https://github.com/supermosh/supermosh.github.io):

> *"The first browser-based datamosh editor"*
>
> *"Supermosh brings datamoshing capabilities to everyone through a free web-based editor, allowing anyone to glitch their images and videos."*

The real-time webcam datamoshing controls (**Stretch**, **Glide**, **Break**, and **Clean**) and keyboard layout (`S`, `G`, `B`, `C`) in MoshCam are directly inspired by Supermosh's Live mode (`supermosh.github.io/live`, originally implemented in TypeScript using WebCodecs in `supermosh/supermosh.github.io` PR #44).

- Supermosh Web App: https://supermosh.github.io/
- Supermosh GitHub Repository: https://github.com/supermosh/supermosh.github.io
- Original Author: Nino Filiu — https://ninofiliu.com

---

## Core Open-Source Libraries & Drivers

- **[PyAV](https://pyav.org/)** — Pythonic bindings for FFmpeg / `libavcodec` (`libx264` encoder & `h264` decoder)
- **[FFmpeg](https://ffmpeg.org/) & [x264](https://www.videolan.org/developers/x264.html)** — Codec backbone for zero-latency constrained-baseline H.264 bitstream manipulation
- **[OpenCV](https://opencv.org/)** — Webcam capture and local telemetry preview HUD
- **[NumPy](https://numpy.org/)** — Frame buffers and array manipulation
- **[pyvirtualcam](https://github.com/letmaik/pyvirtualcam)** — Virtual camera output bridge for Windows (`OBS Virtual Camera` & `UnityCapture`)
- **[UnityCapture](https://github.com/schellingb/UnityCapture)** — Optional open-source MIT DirectShow virtual camera filter for zero-OBS Direct Hook setups
- **[OBS Studio Virtual Camera](https://obsproject.com/)** — Optional Windows virtual camera driver (driven headless without opening OBS Studio)
- **[pynput](https://github.com/moses-palmer/pynput)** — Non-admin global hotkey listener on Windows
- **[PyInstaller](https://pyinstaller.org/)** — Single-file Windows executable packaging
