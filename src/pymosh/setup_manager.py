"""Persistent app home, safe UnityCapture auto-setup, updates, and mutex guard."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile


APP_NAME = "MoshCam"
APP_VERSION = "2.5.1"

# Read-only GitHub release check for MoshCam + upstream Supermosh commit watch.
APP_REPO: str | None = "NiftySnek173/MoshCam"
SUPERMOSH_REPO = "supermosh/supermosh.github.io"

UNITY_CAPTURE_ZIP_URL = (
    "https://github.com/schellingb/UnityCapture/archive/refs/heads/master.zip"
)
# Real verified SHA-256 digests measured from official schellingb/UnityCapture DLLs.
PINNED_UNITY_DLL_SHA256: dict[str, str] = {
    "UnityCaptureFilter32.dll": "aa3ebdf03dea7f3aab3dd7b724751f49ed71672256b57c6a19aa6809cabf30ba",
    "UnityCaptureFilter64.dll": "72812f5363d8ecb45632253f8c8c888844b1b62e27616f3c8cc21064ccde25e5",
}
ALLOWED_DOWNLOAD_HOSTS = frozenset({"github.com", "codeload.github.com"})
MAX_ZIP_BYTES = 50 * 1024 * 1024
MAX_EXTRACT_BYTES = 100 * 1024 * 1024

DSHOW_VIDEO_INPUT_KEY = (
    r"SOFTWARE\Classes\CLSID\{860BB310-5D01-11d0-BD3B-00A0C911CE86}\Instance"
)
OBS_VIRTUAL_CAM_CLSID = r"CLSID\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"


def get_app_home() -> Path:
    """Permanent per-user app home independent of where MoshCam.exe is moved."""
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def get_current_exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


@dataclass(slots=True)
class AppState:
    """Persisted metadata stored in %LOCALAPPDATA%\\MoshCam\\state.json."""

    original_launch_dir: str = ""
    unitycapture_dir: str = ""
    unitycapture_registered: bool = False
    dll_sha256: dict[str, str] = field(default_factory=dict)
    first_run_completed: bool = False
    installed_at: str = ""
    last_supermosh_sha: str = ""
    last_app_release: str = ""
    hotkeys: dict[str, str] = field(default_factory=dict)
    # Persisted UI preferences & per-camera mode cache
    preferred_output: str = ""
    preferred_fps: str = "Auto (Max)"
    stretch_factor: int = 4
    crf: int = 26
    mirror: bool = True
    show_preview: bool = True
    show_hud: bool = True
    camera_modes: dict[str, list[int]] = field(default_factory=dict)


def load_state(app_home: Path | None = None) -> tuple[AppState, bool]:
    """Load state.json; returns (state, existed_on_disk)."""
    home = app_home or get_app_home()
    state_file = home / "state.json"
    if not state_file.exists():
        return AppState(), False
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        return (
            AppState(
                original_launch_dir=str(raw.get("original_launch_dir", "")),
                unitycapture_dir=str(raw.get("unitycapture_dir", "")),
                unitycapture_registered=bool(raw.get("unitycapture_registered", False)),
                dll_sha256={
                    str(k): str(v) for k, v in dict(raw.get("dll_sha256", {})).items()
                },
                first_run_completed=bool(raw.get("first_run_completed", False)),
                installed_at=str(raw.get("installed_at", "")),
                last_supermosh_sha=str(raw.get("last_supermosh_sha", "")),
                last_app_release=str(raw.get("last_app_release", "")),
                hotkeys={str(k): str(v) for k, v in dict(raw.get("hotkeys", {})).items()},
                preferred_output=str(raw.get("preferred_output", "")),
                preferred_fps=str(raw.get("preferred_fps", "Auto (Max)")),
                stretch_factor=max(2, min(12, int(raw.get("stretch_factor", 4)))),
                crf=max(16, min(42, int(raw.get("crf", 26)))),
                mirror=bool(raw.get("mirror", True)),
                show_preview=bool(raw.get("show_preview", True)),
                show_hud=bool(raw.get("show_hud", True)),
                camera_modes={
                    str(k): [int(x) for x in v]
                    for k, v in dict(raw.get("camera_modes", {})).items()
                    if isinstance(v, list) and len(v) == 3
                },
            ),
            True,
        )
    except Exception:
        return AppState(), False


def save_state(state: AppState, app_home: Path | None = None) -> Path:
    """Atomically write state.json into the permanent app home."""
    home = app_home or get_app_home()
    home.mkdir(parents=True, exist_ok=True)
    state_file = home / "state.json"
    tmp_file = state_file.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    tmp_file.replace(state_file)
    return state_file


def ensure_launch_dir_recorded(
    exe_dir: Path | None = None,
    app_home: Path | None = None,
) -> AppState:
    """Preserve the original launch directory even if the EXE is later moved."""
    state, _ = load_state(app_home)
    current = str((exe_dir or get_current_exe_dir()).resolve())
    if not state.original_launch_dir:
        state.original_launch_dir = current
        save_state(state, app_home)
    return state


def is_obs_virtual_cam_registered() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, OBS_VIRTUAL_CAM_CLSID):
            return True
    except OSError:
        return False


def find_registered_unity_capture_name() -> str | None:
    """Return DirectShow FriendlyName if UnityCapture is registered in Windows."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, DSHOW_VIDEO_INPUT_KEY) as root:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root, idx)
                    idx += 1
                    with winreg.OpenKey(root, sub_name) as sub:
                        friendly, _ = winreg.QueryValueEx(sub, "FriendlyName")
                        low = str(friendly).lower()
                        if "unity" in low and "capture" in low:
                            return str(friendly)
                except OSError:
                    break
    except OSError:
        pass
    return None


def _has_unity_dll(install_dir: Path) -> bool:
    return install_dir.is_dir() and (install_dir / "UnityCaptureFilter64.dll").is_file()


def locate_unitycapture_install_dir(
    exe_dir: Path | None = None,
    app_home: Path | None = None,
    state: AppState | None = None,
) -> Path | None:
    """Find UnityCapture files without re-downloading even if the EXE was moved.

    Search order:
      1. Next to current EXE: <exe_dir>/drivers/UnityCapture/Install
      2. Saved unitycapture_dir in state.json
      3. Saved original_launch_dir in state.json
      4. Permanent cache: <app_home>/drivers/UnityCapture/Install
    """
    home = app_home or get_app_home()
    cur_exe_dir = (exe_dir or get_current_exe_dir()).resolve()
    st = state if state is not None else load_state(home)[0]

    candidates: list[Path] = [cur_exe_dir / "drivers" / "UnityCapture" / "Install"]
    if st.unitycapture_dir:
        candidates.append(Path(st.unitycapture_dir))
    if st.original_launch_dir:
        candidates.append(Path(st.original_launch_dir) / "drivers" / "UnityCapture" / "Install")
    candidates.append(home / "drivers" / "UnityCapture" / "Install")

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if _has_unity_dll(cand):
            return cand
    return None


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_pe_header(dll_path: Path) -> bool:
    """Basic sanity check that a downloaded DLL starts with the PE 'MZ' magic."""
    try:
        with dll_path.open("rb") as fh:
            return fh.read(2) == b"MZ"
    except OSError:
        return False


def verify_dll_integrity(install_dir: Path, expected_hashes: dict[str, str]) -> bool:
    """Verify DLL hashes against recorded SHA-256 digests when available."""
    if not expected_hashes:
        return _has_unity_dll(install_dir)
    for name, digest in expected_hashes.items():
        path = install_dir / name
        if not path.is_file():
            return False
        if compute_sha256(path).lower() != digest.lower():
            return False
    return True


def _validate_https_host(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_DOWNLOAD_HOSTS:
        raise ValueError(f"Refusing download from untrusted host: {host}")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_https_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_extract_unitycapture_install(zip_path: Path, dest_install_dir: Path) -> dict[str, str]:
    """Safely extract UnityCapture Install/ files with Zip-Slip and size guards.

    Returns a mapping of extracted DLL filename -> SHA-256 hex digest.
    """
    if dest_install_dir.exists():
        shutil.rmtree(dest_install_dir)
    dest_install_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_install_dir.resolve()

    total_bytes = 0
    dll_hashes: dict[str, str] = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue

            # Reject path traversal / absolute paths cleanly.
            posix = PurePosixPath(info.filename.replace("\\", "/"))
            if posix.is_absolute() or ".." in posix.parts:
                raise ValueError(f"Unsafe path in archive: {info.filename}")

            parts = posix.parts
            if "Install" not in parts:
                continue
            install_idx = parts.index("Install")
            rel_parts = parts[install_idx + 1 :]
            if not rel_parts or len(rel_parts) > 2:
                continue

            total_bytes += info.file_size
            if total_bytes > MAX_EXTRACT_BYTES:
                raise ValueError("Archive exceeds maximum allowed extracted size.")

            target = (dest_resolved / Path(*rel_parts)).resolve()
            if not target.is_relative_to(dest_resolved):
                raise ValueError(f"Zip-Slip attempt blocked: {info.filename}")

            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)

            if target.suffix.lower() == ".dll":
                if not verify_pe_header(target):
                    raise ValueError(f"Downloaded DLL failed PE header check: {target.name}")
                digest = compute_sha256(target)
                dll_hashes[target.name] = digest

    if "UnityCaptureFilter64.dll" not in dll_hashes:
        raise RuntimeError("UnityCapture archive did not contain Install/UnityCaptureFilter64.dll.")
    return dll_hashes


def verify_pinned_unity_hashes(
    dll_hashes: dict[str, str],
    pinned: dict[str, str] | None = None,
) -> None:
    """Abort if downloaded UnityCapture DLLs differ from pinned SHA-256 digests."""
    expected = PINNED_UNITY_DLL_SHA256 if pinned is None else pinned
    for name, exp_hash in expected.items():
        actual = dll_hashes.get(name)
        if actual is None:
            continue
        if actual.lower() != exp_hash.lower():
            raise ValueError(
                f"SHA-256 mismatch for {name} (expected {exp_hash[:12]}..., "
                f"got {actual[:12]}...). Download aborted for safety."
            )


def download_and_extract_unitycapture(
    app_home: Path | None = None,
    on_progress: Callable[[str], None] | None = None,
    zip_url: str = UNITY_CAPTURE_ZIP_URL,
    enforce_pinned_hashes: bool = True,
) -> tuple[Path, dict[str, str]]:
    """Download official UnityCapture ZIP over HTTPS and extract Install/ safely."""
    _validate_https_host(zip_url)
    home = app_home or get_app_home()
    dest_install = home / "drivers" / "UnityCapture" / "Install"

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        zip_url,
        headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"},
    )

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_zip = Path(tmp_dir) / "unitycapture.zip"
        if on_progress:
            on_progress("Downloading UnityCapture from GitHub...")
        with opener.open(req, timeout=30) as resp, tmp_zip.open("wb") as out:
            content_len = int(resp.headers.get("Content-Length") or 0)
            if content_len > MAX_ZIP_BYTES:
                raise ValueError("Download exceeds maximum allowed archive size.")
            downloaded = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > MAX_ZIP_BYTES:
                    raise ValueError("Download exceeded maximum allowed archive size.")
                out.write(chunk)
                if on_progress and content_len > 0:
                    pct = min(100, int((downloaded / content_len) * 100))
                    on_progress(f"Downloading UnityCapture... {pct}%")

        if on_progress:
            on_progress("Verifying archive integrity (Zip-Slip & SHA-256)...")
        dll_hashes = safe_extract_unitycapture_install(tmp_zip, dest_install)
        if enforce_pinned_hashes:
            try:
                verify_pinned_unity_hashes(dll_hashes)
            except ValueError:
                shutil.rmtree(dest_install, ignore_errors=True)
                raise

    return dest_install, dll_hashes


def _run_elevated_regsvr32(dll_paths: list[Path], uninstall: bool = False) -> bool:
    """Invoke Windows' official UAC prompt to run regsvr32.exe cleanly."""
    if sys.platform != "win32":
        return False

    import ctypes

    flag = "/s /u" if uninstall else "/s"
    commands = [f'regsvr32.exe {flag} "{p}"' for p in dll_paths if p.is_file()]
    if not commands:
        return False

    joined = " & ".join(commands)
    args = f'/c "{joined}"'

    # SEE_MASK_NOCLOSEPROCESS = 0x00000040 so we can wait for regsvr32 to finish.
    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("fMask", ctypes.c_ulong),
            ("hwnd", ctypes.c_void_p),
            ("lpVerb", ctypes.c_wchar_p),
            ("lpFile", ctypes.c_wchar_p),
            ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p),
            ("nShow", ctypes.c_int),
            ("hInstApp", ctypes.c_void_p),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", ctypes.c_wchar_p),
            ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_ulong),
            ("hIcon", ctypes.c_void_p),
            ("hProcess", ctypes.c_void_p),
        ]

    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x00000040
    info.lpVerb = "runas"
    info.lpFile = "cmd.exe"
    info.lpParameters = args
    info.nShow = 0  # SW_HIDE

    ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info))
    if not ok or not info.hProcess:
        return False

    ctypes.windll.kernel32.WaitForSingleObject(info.hProcess, 60_000)
    exit_code = ctypes.c_ulong(1)
    ctypes.windll.kernel32.GetExitCodeProcess(info.hProcess, ctypes.byref(exit_code))
    ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return exit_code.value == 0


def install_unitycapture(
    on_progress: Callable[[str], None] | None = None,
    app_home: Path | None = None,
    exe_dir: Path | None = None,
) -> tuple[bool, str]:
    """Ensure UnityCapture files exist permanently, verify, and register via UAC."""
    home = app_home or get_app_home()
    state = ensure_launch_dir_recorded(exe_dir=exe_dir, app_home=home)

    if find_registered_unity_capture_name() is not None:
        state.unitycapture_registered = True
        save_state(state, home)
        return True, "UnityCapture is already registered."

    existing_dir = locate_unitycapture_install_dir(
        exe_dir=exe_dir, app_home=home, state=state
    )
    dll_hashes = dict(state.dll_sha256)

    if existing_dir is not None and verify_dll_integrity(existing_dir, dll_hashes):
        install_dir = existing_dir
        if not dll_hashes:
            dll_hashes = {
                p.name: compute_sha256(p)
                for p in install_dir.glob("UnityCaptureFilter*.dll")
                if verify_pe_header(p)
            }
        if on_progress:
            on_progress(f"Found cached UnityCapture at {install_dir}")
    else:
        install_dir, dll_hashes = download_and_extract_unitycapture(
            app_home=home,
            on_progress=on_progress,
        )

    state.unitycapture_dir = str(install_dir)
    state.dll_sha256 = dll_hashes
    state.installed_at = datetime.now(timezone.utc).isoformat()
    save_state(state, home)

    if on_progress:
        on_progress("Waiting for Windows Administrator approval (regsvr32)...")
    dlls = [
        install_dir / "UnityCaptureFilter64.dll",
        install_dir / "UnityCaptureFilter32.dll",
    ]
    _run_elevated_regsvr32(dlls, uninstall=False)

    if find_registered_unity_capture_name() is not None:
        state.unitycapture_registered = True
        save_state(state, home)
        return True, "UnityCapture registered successfully."
    return False, "Registration was cancelled or did not complete."


def uninstall_unitycapture(app_home: Path | None = None) -> tuple[bool, str]:
    """Unregister UnityCapture cleanly via UAC regsvr32 /u and remove cached DLLs."""
    home = app_home or get_app_home()
    state, _ = load_state(home)
    install_dir = locate_unitycapture_install_dir(app_home=home, state=state)

    if install_dir is not None:
        dlls = [
            install_dir / "UnityCaptureFilter64.dll",
            install_dir / "UnityCaptureFilter32.dll",
        ]
        if not _run_elevated_regsvr32(dlls, uninstall=True):
            return False, "Uninstall was cancelled or failed."

    if find_registered_unity_capture_name() is not None:
        return False, "UnityCapture still appears registered in Windows."

    drivers_root = home / "drivers" / "UnityCapture"
    if drivers_root.exists():
        shutil.rmtree(drivers_root, ignore_errors=True)

    state.unitycapture_dir = ""
    state.unitycapture_registered = False
    state.dll_sha256 = {}
    save_state(state, home)
    return True, "UnityCapture removed cleanly."


@dataclass(frozen=True, slots=True)
class UpdateNotice:
    label: str
    url: str


def parse_github_update(
    supermosh_json: list[dict] | None,
    last_supermosh_sha: str,
    release_json: dict | None = None,
    current_version: str = APP_VERSION,
) -> tuple[UpdateNotice | None, str]:
    """Pure parser for read-only GitHub update checks (never runs remote code)."""
    new_sha = last_supermosh_sha
    if isinstance(supermosh_json, list) and supermosh_json:
        top = supermosh_json[0]
        sha = str(top.get("sha", ""))[:12]
        if sha:
            new_sha = sha
            if last_supermosh_sha and sha != last_supermosh_sha:
                msg = str(top.get("commit", {}).get("message", "")).splitlines()[0][:60]
                return (
                    UpdateNotice(
                        label=f"Supermosh updated ({sha}): {msg}",
                        url=f"https://github.com/{SUPERMOSH_REPO}/commits",
                    ),
                    new_sha,
                )

    if isinstance(release_json, dict):
        tag = str(release_json.get("tag_name", "")).lstrip("v")
        html_url = str(release_json.get("html_url", ""))
        if tag and tag != current_version and html_url.startswith("https://github.com/"):
            return (
                UpdateNotice(label=f"{APP_NAME} v{tag} available", url=html_url),
                new_sha,
            )

    return None, new_sha


def check_for_updates(app_home: Path | None = None) -> UpdateNotice | None:
    """Read-only background check against GitHub API (never downloads/executes code)."""
    home = app_home or get_app_home()
    state, _ = load_state(home)
    headers = {"User-Agent": f"{APP_NAME}/{APP_VERSION}", "Accept": "application/vnd.github+json"}

    supermosh_json = None
    release_json = None
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{SUPERMOSH_REPO}/commits?per_page=1",
            headers=headers,
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            supermosh_json = json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass

    if APP_REPO:
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{APP_REPO}/releases/latest",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                release_json = json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass

    notice, new_sha = parse_github_update(
        supermosh_json,
        state.last_supermosh_sha,
        release_json=release_json,
    )
    if new_sha and new_sha != state.last_supermosh_sha:
        state.last_supermosh_sha = new_sha
        save_state(state, home)
    return notice


_ACTIVE_MUTEX = None


def acquire_single_instance_mutex() -> object | None:
    """Prevent two copies of MoshCam from fighting over the same webcam."""
    global _ACTIVE_MUTEX
    if sys.platform != "win32":
        return object()
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}_SingleInstance")
    ERROR_ALREADY_EXISTS = 183
    if not handle:
        return object()
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    _ACTIVE_MUTEX = handle
    return handle


def release_single_instance_mutex() -> None:
    global _ACTIVE_MUTEX
    if sys.platform == "win32" and _ACTIVE_MUTEX is not None:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(_ACTIVE_MUTEX)
        _ACTIVE_MUTEX = None


def build_relaunch_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean environment so a --onefile EXE unpacks a fresh _MEI dir."""
    env = dict(os.environ if base_env is None else base_env)
    for key in list(env):
        if key == "_MEIPASS2" or key.startswith("_PYI_"):
            env.pop(key, None)
    # Official PyInstaller switch forcing a fresh unpack instead of reusing parent _MEIPASS.
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def relaunch_self() -> None:
    """Spawn a completely independent fresh instance of this EXE/script."""
    release_single_instance_mutex()
    if getattr(sys, "frozen", False):
        cmd = [sys.executable]
    else:
        cmd = [sys.executable, "-m", "pymosh"]
    kwargs: dict[str, object] = {
        "env": build_relaunch_env(),
        "close_fds": True,
    }
    if sys.platform == "win32":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP so parent exit doesn't affect child.
        kwargs["creationflags"] = 0x00000008 | 0x00000200
    subprocess.Popen(cmd, **kwargs)
