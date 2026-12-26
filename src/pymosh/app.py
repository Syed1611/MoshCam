"""Main real-time loop combining native-format capture, datamoshing, and virtual cam."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
import logging
import sys
import threading
import time

import cv2
import pyvirtualcam

from .capture import FrameSource
from .config import Config, parse_args
from .engine import DatamoshEngine, MoshState
from .hotkeys import DEFAULT_HOTKEYS, GlobalHotkeyListener, merge_hotkeys
from .hud import PreviewHUD
from .setup_manager import APP_NAME, APP_VERSION, acquire_single_instance_mutex

logger = logging.getLogger("moshcam")

WINDOW_TITLE = f"{APP_NAME}  |  Inspired by Supermosh (Nino Filiu)"

ATTRIBUTION_BANNER = (
    f"{APP_NAME} v{APP_VERSION} - Real-time H.264 bitstream datamoshing\n"
    'Inspired by Supermosh ("The first browser-based datamosh editor")\n'
    "Original creator: Nino Filiu  |  https://supermosh.github.io/  |  https://ninofiliu.com\n"
)


@dataclass(slots=True)
class RuntimeTelemetry:
    """Thread-safe snapshot pushed to the GUI control panel."""

    width: int
    height: int
    target_fps: int
    fps: float
    latency_ms: float
    packet_type: str
    packet_bytes: int
    packets_replayed: int
    packets_dropped: int
    decode_errors: int
    backend_label: str
    state: MoshState
    hotkey_warnings: tuple[str, ...] = ()


class SessionController:
    """Thread-safe bridge allowing the GUI to control a running MoshCam session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._engine: DatamoshEngine | None = None
        self._toggle_mirror_fn: Callable[[], None] | None = None
        self._reload_hotkeys_fn: Callable[[dict[str, str]], list[str]] | None = None
        self.telemetry: RuntimeTelemetry | None = None
        self.error: str | None = None

    def attach(
        self,
        engine: DatamoshEngine,
        toggle_mirror: Callable[[], None],
        reload_hotkeys: Callable[[dict[str, str]], list[str]] | None = None,
    ) -> None:
        with self._lock:
            self._engine = engine
            self._toggle_mirror_fn = toggle_mirror
            self._reload_hotkeys_fn = reload_hotkeys

    def detach(self) -> None:
        with self._lock:
            self._engine = None
            self._toggle_mirror_fn = None
            self._reload_hotkeys_fn = None

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    def stop(self) -> None:
        self._stop_event.set()

    def toggle_stretch(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.toggle_stretch()

    def toggle_glide(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.toggle_glide()

    def toggle_break(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.toggle_break()

    def trigger_clean(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.trigger_clean()

    def toggle_bypass(self) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.toggle_bypass()

    def set_stretch_factor(self, factor: int) -> None:
        with self._lock:
            if self._engine is not None:
                self._engine.set_stretch_factor(factor)

    def toggle_mirror(self) -> None:
        with self._lock:
            fn = self._toggle_mirror_fn
        if fn is not None:
            fn()

    def set_hotkeys(self, mapping: dict[str, str]) -> list[str]:
        with self._lock:
            fn = self._reload_hotkeys_fn
        if fn is not None:
            return fn(mapping)
        return []

    def update_telemetry(self, telemetry: RuntimeTelemetry) -> None:
        with self._lock:
            self.telemetry = telemetry


def _run_selftest() -> int:
    """Verify bundled codec, OpenCV, NumPy, pyvirtualcam, hotkeys, and tkinter."""
    import numpy as np
    import tkinter  # noqa: F401
    from .hotkeys import parse_hotkey

    assert parse_hotkey("F6") is not None
    assert parse_hotkey("Ctrl+Shift+M") is not None
    assert hasattr(pyvirtualcam, "_native_windows_obs")
    assert hasattr(pyvirtualcam, "_native_windows_unity_capture")
    if sys.platform == "win32":
        for backend in ("obs", "unitycapture"):
            try:
                with pyvirtualcam.Camera(640, 480, 30, backend=backend, fmt=pyvirtualcam.PixelFormat.BGR) as cam:
                    cam.send(np.zeros((480, 640, 3), dtype=np.uint8))
            except Exception as exc:
                # Driver might not be installed on clean machines; import error must still fail!
                if isinstance(exc, ImportError):
                    raise

    with DatamoshEngine(width=320, height=240, fps=30, crf=24, stretch_factor=4) as eng:
        frame = np.zeros((240, 320, 3), dtype=np.uint8)
        frame[60:160, 40:140] = (50, 220, 90)
        r0 = eng.process(frame)
        assert r0.stats.packet_type == "I"
        frame2 = np.zeros((240, 320, 3), dtype=np.uint8)
        frame2[60:160, 90:190] = (50, 220, 90)
        eng.set_stretch(True)
        r1 = eng.process(frame2)
        assert r1.stats.packets_replayed > 0
        eng.set_glide(True)
        r2 = eng.process(frame2)
        assert r2.stats.packet_type == "REPLAY"
        eng.set_break(True)
        r3 = eng.process(frame2)
        assert r3.stats.packet_type == "DROP"
        eng.trigger_clean()
        r4 = eng.process(frame2)
        assert r4.stats.packet_type == "I"

    if sys.stdout is not None:
        print("SELFTEST_OK: H.264 codec, OpenCV, NumPy, pyvirtualcam, RegisterHotKey, and tkinter verified.")
    return 0


def _open_virtual_cam(config: Config, width: int, height: int, fps: int):
    """Open pyvirtualcam matching the camera's exact native format 1:1."""
    if config.backend == "none":
        return None

    kwargs: dict[str, object] = {
        "width": width,
        "height": height,
        "fps": fps,
        "fmt": pyvirtualcam.PixelFormat.BGR,
    }
    if config.backend != "auto":
        kwargs["backend"] = config.backend

    try:
        return pyvirtualcam.Camera(**kwargs)
    except Exception as exc:
        if config.backend == "unitycapture":
            hint = "Direct Hook (UnityCapture) driver is not registered. Use Set Up Direct Hook."
        elif config.backend == "obs":
            hint = (
                "OBS Virtual Camera driver not available. Install OBS Studio "
                "(keep OBS closed) or switch to Direct Hook (No OBS)."
            )
        else:
            hint = "No virtual camera driver found (OBS / UnityCapture)."
        raise RuntimeError(f"{exc}\n\n{hint}") from exc


def run(
    config: Config,
    controller: SessionController | None = None,
    hotkeys_map: dict[str, str] | None = None,
    cached_mode: tuple[int, int, int] | None = None,
    on_mode_detected: Callable[[int, int, int], None] | None = None,
) -> int:
    """Run the live MoshCam pipeline using the source's native default format."""
    stop_event = controller.stop_event if controller is not None else threading.Event()
    hud = PreviewHUD()
    active_hotkeys = merge_hotkeys(hotkeys_map)

    with FrameSource(
        camera_index=config.camera_index,
        video_path=config.video_path,
        mirror=config.mirror,
        target_fps=config.target_fps,
        cached_mode=cached_mode,
    ) as source:
        width, height, fps = source.width, source.height, source.fps
        if on_mode_detected is not None and not source.is_file:
            on_mode_detected(width, height, fps)

        with DatamoshEngine(
            width=width,
            height=height,
            fps=fps,
            crf=config.crf,
            stretch_factor=config.stretch_factor,
        ) as engine:

            def toggle_mirror() -> None:
                source.mirror = not source.mirror
                logger.info("Mirror -> %s", "ON" if source.mirror else "OFF")

            callbacks = {
                "stretch": lambda: logger.info("STRETCH -> %s", engine.toggle_stretch()),
                "glide": lambda: logger.info("GLIDE   -> %s", engine.toggle_glide()),
                "break": lambda: logger.info("BREAK   -> %s", engine.toggle_break()),
                "clean": lambda: (engine.trigger_clean(), logger.info("CLEAN   -> I-frame")),
                "bypass": lambda: logger.info("BYPASS  -> %s", engine.toggle_bypass()),
                "mirror": toggle_mirror,
                "stretch_down": lambda: logger.info(
                    "STRETCH_FACTOR -> x%d", engine.adjust_stretch_factor(-1)
                ),
                "stretch_up": lambda: logger.info(
                    "STRETCH_FACTOR -> x%d", engine.adjust_stretch_factor(+1)
                ),
                "stop": stop_event.set,
            }

            hotkey_lock = threading.Lock()
            hotkeys_holder: list[GlobalHotkeyListener] = [
                GlobalHotkeyListener(active_hotkeys, callbacks)
            ]

            def reload_hotkeys(new_map: dict[str, str]) -> list[str]:
                nonlocal active_hotkeys
                merged = merge_hotkeys(new_map)
                with hotkey_lock:
                    old = hotkeys_holder[0]
                    old.stop()
                    active_hotkeys = merged
                    if not config.global_hotkeys:
                        hotkeys_holder[0] = GlobalHotkeyListener({}, callbacks)
                        return []
                    nxt = GlobalHotkeyListener(merged, callbacks)
                    nxt.start()
                    hotkeys_holder[0] = nxt
                    return list(nxt.failed)

            if controller is not None:
                controller.attach(engine, toggle_mirror, reload_hotkeys)

            cam_ctx = _open_virtual_cam(config, width, height, fps)
            cm = cam_ctx if cam_ctx is not None else nullcontext(None)

            try:
                with cm as vcam:
                    backend_label = vcam.device if vcam is not None else "PREVIEW"
                    logger.info(
                        "%s ready | native %dx%d @ %dfps | output=%s",
                        APP_NAME,
                        width,
                        height,
                        fps,
                        backend_label,
                    )
                    if config.global_hotkeys and hotkeys_holder[0].start():
                        logger.info(
                            "Global RegisterHotKey active (%d bindings)",
                            hotkeys_holder[0].registered_count,
                        )

                    if config.show_preview:
                        cv2.namedWindow(WINDOW_TITLE, cv2.WINDOW_NORMAL)

                    smoothed_fps = float(fps)
                    last_tick = time.perf_counter()

                    try:
                        while not stop_event.is_set():
                            frame_bgr = source.read()
                            if frame_bgr is None:
                                logger.warning("No frame received from capture source; exiting.")
                                break

                            result = engine.process(frame_bgr)
                            vcam_frame = result.frame_bgr

                            if config.public_break_ghost and result.state.break_active:
                                vcam_frame = cv2.addWeighted(
                                    result.raw_bgr, 0.45, result.frame_bgr, 0.55, 0
                                )

                            if vcam is not None:
                                vcam.send(vcam_frame)

                            now = time.perf_counter()
                            dt = max(now - last_tick, 1e-6)
                            last_tick = now
                            smoothed_fps = smoothed_fps * 0.9 + (1.0 / dt) * 0.1

                            if controller is not None:
                                with hotkey_lock:
                                    hk_warn = tuple(hotkeys_holder[0].failed)
                                controller.update_telemetry(
                                    RuntimeTelemetry(
                                        width=width,
                                        height=height,
                                        target_fps=fps,
                                        fps=smoothed_fps,
                                        latency_ms=result.stats.latency_ms,
                                        packet_type=result.stats.packet_type,
                                        packet_bytes=result.stats.packet_bytes,
                                        packets_replayed=result.stats.packets_replayed,
                                        packets_dropped=result.stats.packets_dropped,
                                        decode_errors=result.stats.decode_errors,
                                        backend_label=backend_label,
                                        state=result.state,
                                        hotkey_warnings=hk_warn,
                                    )
                                )

                            if config.show_preview:
                                display = (
                                    vcam_frame
                                    if config.clean_window
                                    else hud.render(
                                        result=result,
                                        fps=smoothed_fps,
                                        show_break_ghost=config.preview_break_ghost,
                                        backend_label=backend_label,
                                        hotkey_labels=active_hotkeys,
                                    )
                                )
                                cv2.imshow(WINDOW_TITLE, display)
                                # Effect keys are handled strictly by customizable global
                                # RegisterHotKey bindings so there are zero conflicting keys.
                                key = cv2.waitKey(1) & 0xFF
                                if key == 27:  # Esc closes the session
                                    break
                                try:
                                    if cv2.getWindowProperty(WINDOW_TITLE, cv2.WND_PROP_VISIBLE) < 1:
                                        break
                                except cv2.error:
                                    break
                            elif vcam is None:
                                time.sleep(
                                    max(0.0, (1.0 / fps) - (result.stats.latency_ms / 1000.0))
                                )

                            if vcam is not None:
                                vcam.sleep_until_next_frame()
                    except KeyboardInterrupt:
                        logger.info("Interrupted by user.")
                    finally:
                        with hotkey_lock:
                            hotkeys_holder[0].stop()
                        if config.show_preview:
                            cv2.destroyAllWindows()
            finally:
                if controller is not None:
                    controller.detach()

    return 0


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )

    # Double-clicking MoshCam.exe opens the idle control panel GUI.
    if len(raw_args) == 0:
        mutex = acquire_single_instance_mutex()
        if mutex is None:
            try:
                import tkinter as tk
                from tkinter import messagebox

                r = tk.Tk()
                r.withdraw()
                messagebox.showinfo(
                    APP_NAME,
                    f"{APP_NAME} is already running. Check your taskbar.",
                )
                r.destroy()
            except Exception:
                pass
            return 0

        from .gui import launch_gui

        return launch_gui()

    if sys.stdout is not None:
        print(ATTRIBUTION_BANNER, flush=True)
    try:
        config, selftest = parse_args(raw_args)
        if selftest:
            return _run_selftest()
        return run(config)
    except Exception as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
