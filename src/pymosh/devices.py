"""Silent Windows camera and virtual-camera driver discovery (never opens webcams)."""

from __future__ import annotations

from dataclasses import dataclass
import subprocess
import sys

from .setup_manager import (
    find_registered_unity_capture_name,
    is_obs_virtual_cam_registered,
)

CREATE_NO_WINDOW = 0x08000000


@dataclass(frozen=True, slots=True)
class CameraInfo:
    index: int
    name: str

    def display(self) -> str:
        return f"{self.index}: {self.name}"


@dataclass(frozen=True, slots=True)
class BackendStatus:
    key: str
    installed: bool
    detail: str


def list_physical_cameras() -> list[CameraInfo]:
    """Return physical camera names without activating any webcam light."""
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    (
                        "Get-PnpDevice -Class Camera,Image -Status OK "
                        "-ErrorAction SilentlyContinue | "
                        "Select-Object -ExpandProperty FriendlyName"
                    ),
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=CREATE_NO_WINDOW,
            )
            names = [
                line.strip()
                for line in proc.stdout.splitlines()
                if line.strip() and "virtual" not in line.lower()
            ]
            if names:
                return [CameraInfo(i, name) for i, name in enumerate(names)]
        except Exception:
            pass

    return [CameraInfo(0, "Default Camera"), CameraInfo(1, "Secondary Camera")]


def detect_output_backends() -> dict[str, BackendStatus]:
    """Detect the 2 supported virtual-camera outputs without opening webcams or OBS."""
    obs_ok = is_obs_virtual_cam_registered()
    unity_name = find_registered_unity_capture_name()
    return {
        "obs": BackendStatus(
            "obs",
            obs_ok,
            "Installed (keep OBS closed)" if obs_ok else "Not installed",
        ),
        "unitycapture": BackendStatus(
            "unitycapture",
            unity_name is not None,
            f"Installed ({unity_name})" if unity_name else "Needs one-time setup",
        ),
    }
