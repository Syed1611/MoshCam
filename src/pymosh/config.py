"""Configuration and CLI argument parsing for pymosh-live."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path


VALID_BACKENDS = ("auto", "obs", "unitycapture", "none")


@dataclass(slots=True)
class Config:
    """Runtime configuration for the live datamoshing pipeline.

    Input and output resolution/FPS always match the camera driver's (or video
    file's) native default stream 1:1 with no artificial resizing.
    """

    backend: str = "auto"
    camera_index: int = 0
    video_path: Path | None = None
    target_fps: int | None = None  # None = Auto/Max, or 30 / 60
    crf: int = 26
    stretch_factor: int = 4
    mirror: bool = True
    show_preview: bool = True
    clean_window: bool = False
    global_hotkeys: bool = True
    preview_break_ghost: bool = True
    public_break_ghost: bool = False

    def __post_init__(self) -> None:
        if self.backend not in VALID_BACKENDS:
            raise ValueError(
                f"Invalid backend {self.backend!r}. Expected one of {VALID_BACKENDS}."
            )
        if not 0 <= self.crf <= 51:
            raise ValueError(f"CRF must be between 0 and 51 (got {self.crf}).")
        if self.target_fps is not None and not 1 <= self.target_fps <= 120:
            raise ValueError(f"target_fps must be between 1 and 120 (got {self.target_fps}).")
        if not 2 <= self.stretch_factor <= 12:
            raise ValueError(
                f"stretch_factor must be between 2 and 12 (got {self.stretch_factor})."
            )
        if isinstance(self.video_path, str):
            self.video_path = Path(self.video_path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pymosh",
        description=(
            "Real-time H.264 bitstream datamoshing webcam app in Python. "
            "Uses your camera driver's native default resolution and FPS 1:1."
        ),
        epilog=(
            'Inspired by Supermosh ("The first browser-based datamosh editor") '
            "by Nino Filiu - https://supermosh.github.io/ | https://ninofiliu.com"
        ),
    )
    parser.add_argument(
        "--backend",
        choices=VALID_BACKENDS,
        default="auto",
        help=(
            "Virtual camera backend: 'obs' (uses OBS Virtual Camera driver headless), "
            "'unitycapture' (no OBS required), 'auto' (tries available driver), "
            "or 'none' (preview window only)."
        ),
    )
    parser.add_argument(
        "--camera",
        type=int,
        default=0,
        dest="camera_index",
        help="Physical webcam index (default: 0).",
    )
    parser.add_argument(
        "--video",
        type=Path,
        default=None,
        dest="video_path",
        help="Optional looping video file to use instead of a live webcam.",
    )
    parser.add_argument(
        "--fps",
        choices=("auto", "30", "60"),
        default="auto",
        help="Target camera FPS: 'auto' (camera max), '30', or '60'.",
    )
    parser.add_argument(
        "--crf",
        type=int,
        default=26,
        help="H.264 CRF quality (0-51; higher = blockier mosh artifacts).",
    )
    parser.add_argument(
        "--stretch",
        type=int,
        default=4,
        dest="stretch_factor",
        help="Initial Stretch mode P-frame repeat multiplier (2-12).",
    )
    parser.add_argument(
        "--no-mirror",
        action="store_true",
        help="Disable horizontal mirroring of the webcam feed.",
    )
    parser.add_argument(
        "--no-preview",
        action="store_true",
        help="Run headless without opening the local OpenCV preview window.",
    )
    parser.add_argument(
        "--clean-window",
        action="store_true",
        help="Hide HUD overlays in the preview window (useful for OBS Window Capture).",
    )
    parser.add_argument(
        "--no-global-hotkeys",
        action="store_true",
        help="Disable Ctrl+Alt+* global hotkeys and use preview-window keys only.",
    )
    parser.add_argument(
        "--no-break-ghost",
        action="store_true",
        help="Disable the private webcam alignment guide in preview during Break.",
    )
    parser.add_argument(
        "--public-break-ghost",
        action="store_true",
        help="Also send the Break framing overlay to the virtual camera output.",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run a quick offline codec/bundle sanity check and exit.",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> tuple[Config, bool]:
    args = build_parser().parse_args(argv)
    target_fps = None if args.fps == "auto" else int(args.fps)
    cfg = Config(
        backend=args.backend,
        camera_index=args.camera_index,
        video_path=args.video_path,
        target_fps=target_fps,
        crf=args.crf,
        stretch_factor=args.stretch_factor,
        mirror=not args.no_mirror,
        show_preview=not args.no_preview,
        clean_window=args.clean_window,
        global_hotkeys=not args.no_global_hotkeys,
        preview_break_ghost=not args.no_break_ghost,
        public_break_ghost=args.public_break_ghost,
    )
    return cfg, bool(args.selftest)
