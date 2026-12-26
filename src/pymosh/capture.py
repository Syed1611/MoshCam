"""Webcam and looping video capture using the camera's true native mode (up to 4K / 60fps)."""

from __future__ import annotations

from pathlib import Path
import sys
import time

import cv2
import numpy as np


# Preferred hardware sensor probes (largest first) — zero software resizing.
# Covers 4K DSLRs / capture cards, 1440p pro cams, 1080p cams, and 720p laptops.
_PREFERRED_CAMERA_MODES: tuple[tuple[int, int], ...] = (
    (3840, 2160),
    (2560, 1440),
    (1920, 1080),
    (1280, 720),
)


def ensure_even_dimensions(frame: np.ndarray) -> np.ndarray:
    """Trim at most 1 trailing pixel so dimensions are even for H.264 yuv420p."""
    h, w = frame.shape[:2]
    even_h = h & ~1
    even_w = w & ~1
    if even_h == h and even_w == w:
        return frame
    return frame[:even_h, :even_w]


def normalize_fps(raw_fps: float) -> int:
    """Convert driver-reported FPS into a sane integer (fallback 30 if unknown)."""
    if raw_fps <= 0.0 or raw_fps > 120.0:
        return 30
    return max(1, int(round(raw_fps)))


def resolve_requested_fps(target_fps: int | None) -> float:
    """Map user FPS choice (None=Auto/Max, 30, 60) to initial driver probe target."""
    if target_fps is None:
        return 60.0
    return float(max(1, min(120, target_fps)))


def build_fps_candidates(target_fps: int | None) -> tuple[float, ...]:
    """Ordered FPS candidates so 60fps DSLRs unlock 60 while 30fps cams don't drop to 10fps YUY2."""
    if target_fps == 30:
        return (30.0,)
    # For Auto (None) or 60: probe 60 first, then fall back to 30 if driver fell back to slow YUY2.
    return (60.0, 30.0)


def snap_measured_fps(measured_fps: float, fallback_fps: int) -> int:
    """Snap a measured real-world capture rate to a clean standard FPS."""
    if measured_fps <= 5.0 or measured_fps > 140.0:
        return fallback_fps
    for std in (60, 50, 30, 25, 24, 15):
        if abs(measured_fps - std) <= std * 0.22:
            return std
    return max(1, min(120, int(round(measured_fps))))


def _measure_camera_fps(cap: cv2.VideoCapture, samples: int = 7) -> tuple[np.ndarray | None, float]:
    """Time real frame arrivals because DirectShow echoes requested FPS and can fall back to YUY2."""
    last_frame: np.ndarray | None = None
    t0: float | None = None
    count = 0
    for _ in range(samples):
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        last_frame = frame
        if t0 is None:
            t0 = time.perf_counter()
        else:
            count += 1
    if t0 is None or count < 3:
        return last_frame, 0.0
    elapsed = time.perf_counter() - t0
    return last_frame, ((count / elapsed) if elapsed > 0 else 0.0)


def _select_native_camera_mode(
    cap: cv2.VideoCapture,
    target_fps: int | None = None,
    cached_mode: tuple[int, int, int] | None = None,
) -> tuple[np.ndarray | None, int]:
    """Negotiate MJPG + highest supported hardware resolution & real >=20fps rate."""
    mjpg = cv2.VideoWriter_fourcc(*"MJPG")
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    # Fast path: try the last verified working mode for this exact camera first.
    if cached_mode is not None:
        cw, ch, cfps = cached_mode
        if (target_fps is None or cfps <= target_fps) and cw >= 640 and ch >= 480:
            cap.set(cv2.CAP_PROP_FOURCC, float(mjpg))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(cw))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(ch))
            cap.set(cv2.CAP_PROP_FPS, float(cfps))
            ok, frame = cap.read()
            if ok and frame is not None and frame.shape[1] == cw and frame.shape[0] == ch:
                return frame, cfps

    fps_candidates = build_fps_candidates(target_fps)
    best_frame: np.ndarray | None = None
    best_score = (0, 0.0)

    for target_w, target_h in _PREFERRED_CAMERA_MODES:
        for req_fps in fps_candidates:
            # Set MJPG before size, and FPS last — matches CAP_MSMF 29.5fps negotiation.
            cap.set(cv2.CAP_PROP_FOURCC, float(mjpg))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(target_w))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(target_h))
            cap.set(cv2.CAP_PROP_FPS, req_fps)

            probe_frame, measured = _measure_camera_fps(cap)
            if probe_frame is None:
                continue
            h, w = probe_frame.shape[:2]
            score = (w * h, measured)
            if score > best_score and (best_frame is None or measured >= best_score[1] or w * h > best_score[0]):
                best_frame = probe_frame
                best_score = score

            # Accept immediately if we hit >= 720p hardware mode with smooth >= 20 fps.
            if w >= 1280 and h >= 720 and measured >= 20.0:
                snapped = snap_measured_fps(measured, int(req_fps))
                if target_fps is not None and snapped > target_fps:
                    snapped = target_fps
                return probe_frame, snapped

    if best_frame is None:
        ok, frame = cap.read()
        if not ok or frame is None:
            return None, 30
        best_frame = frame

    reported = normalize_fps(float(cap.get(cv2.CAP_PROP_FPS)))
    snapped = snap_measured_fps(best_score[1], reported)
    if target_fps is not None and snapped > target_fps:
        snapped = target_fps
    return best_frame, snapped


class FrameSource:
    """Capture wrapper that strictly preserves the hardware frame 1:1 (no resizing)."""

    def __init__(
        self,
        camera_index: int = 0,
        video_path: Path | None = None,
        mirror: bool = True,
        target_fps: int | None = None,
        cached_mode: tuple[int, int, int] | None = None,
    ) -> None:
        self.camera_index = camera_index
        self.video_path = video_path
        self.mirror = mirror
        self.target_fps = target_fps
        self.is_file = video_path is not None
        self._cap = self._open_capture()

        if self.is_file:
            ok, first = self._cap.read()
            first = first if ok and first is not None else None
            detected_fps = normalize_fps(float(self._cap.get(cv2.CAP_PROP_FPS)))
        else:
            first, detected_fps = _select_native_camera_mode(
                self._cap, target_fps=target_fps, cached_mode=cached_mode
            )

        if first is None:
            self._cap.release()
            raise RuntimeError(
                "Camera opened, but no frame arrived. Close Discord, Zoom, or the "
                "Camera app if another program is holding the webcam."
            )

        if self.mirror and not self.is_file:
            first = cv2.flip(first, 1)
        first = ensure_even_dimensions(first)
        self._first_frame: np.ndarray | None = first
        self.height, self.width = first.shape[:2]
        self.fps = detected_fps

    def _open_capture(self) -> cv2.VideoCapture:
        if self.video_path is not None:
            if not self.video_path.exists():
                raise FileNotFoundError(f"Video file not found: {self.video_path}")
            cap = cv2.VideoCapture(str(self.video_path))
            if not cap.isOpened():
                raise RuntimeError(f"Failed to open video file: {self.video_path}")
            return cap

        # Prefer Windows Media Foundation (CAP_MSMF): delivers true 30/60 FPS at
        # native 720p/1080p/1440p/4K across laptop cams and DSLRs (whereas CAP_DSHOW
        # can silently cap 1280x720 at 10 FPS YUY2).
        if sys.platform == "win32":
            for backend in (cv2.CAP_MSMF, cv2.CAP_DSHOW, cv2.CAP_ANY):
                cap = cv2.VideoCapture(self.camera_index, backend)
                if cap.isOpened():
                    return cap
                cap.release()
        else:
            cap = cv2.VideoCapture(self.camera_index)
            if cap.isOpened():
                return cap

        raise RuntimeError(
            f"Could not open camera index {self.camera_index}.\n\n"
            "Make sure no other app (Discord, Zoom, Teams, OBS, or Camera) is using it."
        )

    def read(self) -> np.ndarray | None:
        if self._first_frame is not None:
            frame = self._first_frame
            self._first_frame = None
            return frame

        ok, frame = self._cap.read()
        if not ok and self.is_file:
            self._cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = self._cap.read()
        if not ok or frame is None:
            return None

        if self.mirror and not self.is_file:
            frame = cv2.flip(frame, 1)
        return ensure_even_dimensions(frame)

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()

    def __enter__(self) -> FrameSource:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
