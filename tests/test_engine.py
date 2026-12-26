"""Unit and integration tests for PyMosh Live."""

from __future__ import annotations

from pathlib import Path
import zipfile

import numpy as np
import pytest

from pymosh.app import SessionController
from pymosh.capture import (
    build_fps_candidates,
    ensure_even_dimensions,
    normalize_fps,
    resolve_requested_fps,
    snap_measured_fps,
)
from pymosh.config import Config, parse_args
from pymosh.devices import detect_output_backends, list_physical_cameras
from pymosh.engine import DatamoshEngine
from pymosh.hud import PreviewHUD
from pymosh.hotkeys import (
    DEFAULT_HOTKEYS,
    GlobalHotkeyListener,
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    format_hotkey_from_tk,
    merge_hotkeys,
    parse_hotkey,
)
from pymosh.setup_manager import (
    AppState,
    PINNED_UNITY_DLL_SHA256,
    build_relaunch_env,
    ensure_launch_dir_recorded,
    load_state,
    locate_unitycapture_install_dir,
    parse_github_update,
    safe_extract_unitycapture_install,
    save_state,
    verify_dll_integrity,
    verify_pinned_unity_hashes,
)


def _make_moving_frame(t: int, width: int = 320, height: int = 240, color=(40, 220, 90)) -> np.ndarray:
    """Create a synthetic scene with strong textured motion for H.264 motion vectors."""
    yy, xx = np.mgrid[0:height, 0:width]
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[..., 0] = ((xx + t * 2) % 256).astype(np.uint8)
    frame[..., 1] = ((yy + t) % 256).astype(np.uint8)
    frame[..., 2] = 45

    size = 72
    cx = (t * 14) % (width - size)
    cy = 40 + ((t * 7) % (height - size - 40))
    frame[cy : cy + size, cx : cx + size] = color
    frame[cy + 12 : cy + size - 12, cx + 12 : cx + size - 12] = (240, 240, 250)
    return frame


def _mae(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.mean(np.abs(a.astype(np.float32) - b.astype(np.float32))))


def test_config_validation_and_cli() -> None:
    cfg, selftest = parse_args(["--backend", "unitycapture", "--crf", "28", "--clean-window"])
    assert selftest is False
    assert cfg.backend == "unitycapture"
    assert cfg.crf == 28
    assert cfg.clean_window is True
    assert cfg.show_preview is True

    with pytest.raises(ValueError, match="backend"):
        Config(backend="invalid")
    with pytest.raises(ValueError, match="stretch_factor"):
        Config(stretch_factor=1)
    with pytest.raises(ValueError, match="CRF"):
        Config(crf=99)


def test_native_format_helpers() -> None:
    odd = np.zeros((721, 1281, 3), dtype=np.uint8)
    even = ensure_even_dimensions(odd)
    assert even.shape == (720, 1280, 3)

    already_even = np.zeros((1080, 1920, 3), dtype=np.uint8)
    assert ensure_even_dimensions(already_even) is already_even

    assert normalize_fps(0.0) == 30
    assert normalize_fps(29.97) == 30
    assert normalize_fps(60.0) == 60
    assert normalize_fps(999.0) == 30
    assert resolve_requested_fps(None) == 60.0
    assert resolve_requested_fps(30) == 30.0
    assert resolve_requested_fps(60) == 60.0
    assert snap_measured_fps(29.4, 60) == 30
    assert snap_measured_fps(58.7, 30) == 60
    assert snap_measured_fps(0.0, 30) == 30
    assert build_fps_candidates(None) == (60.0, 30.0)
    assert build_fps_candidates(60) == (60.0, 30.0)
    assert build_fps_candidates(30) == (30.0,)


def test_live_mode_emits_i_then_p_frames_with_low_error() -> None:
    with DatamoshEngine(width=320, height=240, fps=30, crf=20) as engine:
        first = engine.process(_make_moving_frame(0))
        assert first.stats.packet_type == "I"
        assert first.stats.decode_errors == 0
        assert first.frame_bgr.shape == (240, 320, 3)

        second = engine.process(_make_moving_frame(1))
        assert second.stats.packet_type == "P"
        assert second.stats.decode_errors == 0
        assert _mae(second.frame_bgr, second.raw_bgr) < 20.0


def test_stretch_replays_p_frames_and_accumulates_motion() -> None:
    with DatamoshEngine(width=320, height=240, fps=30, crf=24, stretch_factor=4) as engine:
        for t in range(3):
            engine.process(_make_moving_frame(t))

        engine.set_stretch(True)
        for t in range(3, 12):
            res = engine.process(_make_moving_frame(t))

        assert res.stats.packets_replayed > 0
        assert res.stats.decode_errors == 0
        assert _mae(res.frame_bgr, res.raw_bgr) > 8.0


def test_glide_repeats_last_delta_packet() -> None:
    with DatamoshEngine(width=320, height=240, fps=30, crf=24) as engine:
        for t in range(5):
            engine.process(_make_moving_frame(t))

        engine.set_glide(True)
        glide_res = None
        for t in range(5, 13):
            glide_res = engine.process(_make_moving_frame(t))

        assert glide_res is not None
        assert glide_res.stats.packet_type == "REPLAY"
        assert glide_res.stats.packets_replayed == 8
        assert glide_res.stats.decode_errors == 0
        assert _mae(glide_res.frame_bgr, glide_res.raw_bgr) > 10.0


def test_break_freezes_output_then_causes_stale_reference_cut_and_clean_recovers() -> None:
    with DatamoshEngine(width=320, height=240, fps=30, crf=22) as engine:
        for t in range(4):
            before = engine.process(_make_moving_frame(t, color=(40, 220, 90)))

        engine.set_break(True)
        frozen_ref = before.frame_bgr.copy()
        for t in range(4, 14):
            new_scene = _make_moving_frame(t + 10, color=(230, 50, 40))[:, :, ::-1].copy()
            b_res = engine.process(new_scene)
            assert b_res.stats.packet_type == "DROP"
            assert np.array_equal(b_res.frame_bgr, frozen_ref)

        assert b_res.stats.packets_dropped == 10

        engine.set_break(False)
        cut_scene = _make_moving_frame(25, color=(230, 50, 40))[:, :, ::-1].copy()
        cut_res = engine.process(cut_scene)
        assert cut_res.stats.packet_type == "P"
        assert _mae(cut_res.frame_bgr, cut_scene) > 15.0

        engine.trigger_clean()
        clean_res = engine.process(cut_scene)
        assert clean_res.stats.packet_type == "I"
        assert clean_res.state.break_active is False
        assert _mae(clean_res.frame_bgr, cut_scene) < 20.0


def test_bypass_passes_raw_frame_and_resumes_cleanly() -> None:
    with DatamoshEngine(width=320, height=240, fps=30) as engine:
        engine.process(_make_moving_frame(0))
        engine.toggle_bypass()

        raw = _make_moving_frame(1)
        bypass_res = engine.process(raw)
        assert bypass_res.stats.packet_type == "RAW"
        assert np.array_equal(bypass_res.frame_bgr, raw)

        engine.toggle_bypass()
        resume_res = engine.process(_make_moving_frame(2))
        assert resume_res.stats.packet_type == "I"


def test_hud_does_not_mutate_clean_output_frame() -> None:
    hud = PreviewHUD()
    with DatamoshEngine(width=320, height=240, fps=30) as engine:
        engine.process(_make_moving_frame(0))
        engine.set_break(True)
        res = engine.process(_make_moving_frame(10))
        clean_copy = res.frame_bgr.copy()

        preview = hud.render(res, fps=30.0, backend_label="OBS")
        assert preview.shape == res.frame_bgr.shape
        assert preview.dtype == np.uint8
        assert np.array_equal(res.frame_bgr, clean_copy)
        assert not np.array_equal(preview, clean_copy)


def test_device_discovery_and_session_controller() -> None:
    backends = detect_output_backends()
    assert set(backends.keys()) == {"obs", "unitycapture"}

    cams = list_physical_cameras()
    assert len(cams) >= 1
    assert ":" in cams[0].display()

    ctrl = SessionController()
    with DatamoshEngine(width=320, height=240, fps=30) as eng:
        flags = {"mir": 0}
        ctrl.attach(eng, toggle_mirror=lambda: flags.__setitem__("mir", flags["mir"] + 1))
        ctrl.toggle_stretch()
        ctrl.set_stretch_factor(7)
        ctrl.toggle_glide()
        ctrl.toggle_break()
        ctrl.toggle_mirror()
        assert eng.state.stretch is True
        assert eng.state.stretch_factor == 7
        assert eng.state.glide is True
        assert eng.state.break_active is True
        assert flags == {"mir": 1}
        ctrl.trigger_clean()
        assert eng.state.clean_pending is True
        ctrl.detach()


def test_moved_exe_resolves_original_dir_without_resetting(tmp_path: Path) -> None:
    home = tmp_path / "localappdata"
    orig_dir = tmp_path / "downloads_orig"
    moved_dir = tmp_path / "desktop_moved"
    orig_dir.mkdir()
    moved_dir.mkdir()

    # Place fake UnityCapture DLL in original launch dir
    install_dir = orig_dir / "drivers" / "UnityCapture" / "Install"
    install_dir.mkdir(parents=True)
    (install_dir / "UnityCaptureFilter64.dll").write_bytes(b"MZfake-dll-bytes")

    # First launch records original_launch_dir
    st1 = ensure_launch_dir_recorded(exe_dir=orig_dir, app_home=home)
    assert Path(st1.original_launch_dir) == orig_dir.resolve()

    # Second launch from moved_dir preserves original_launch_dir and finds the DLL
    st2 = ensure_launch_dir_recorded(exe_dir=moved_dir, app_home=home)
    assert Path(st2.original_launch_dir) == orig_dir.resolve()
    found = locate_unitycapture_install_dir(exe_dir=moved_dir, app_home=home, state=st2)
    assert found == install_dir


def test_safe_extract_verifies_pe_sha256_and_blocks_zip_slip(tmp_path: Path) -> None:
    # 1. Valid archive extracts Install/ DLL and computes SHA-256
    good_zip = tmp_path / "good.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("UnityCapture-master/Install/UnityCaptureFilter64.dll", b"MZvalidpe")
        zf.writestr("UnityCapture-master/Install/Install.bat", b"@echo off")

    dest = tmp_path / "out_install"
    hashes = safe_extract_unitycapture_install(good_zip, dest)
    assert "UnityCaptureFilter64.dll" in hashes
    assert verify_dll_integrity(dest, hashes) is True
    # Tampered hash must fail integrity check
    assert verify_dll_integrity(dest, {"UnityCaptureFilter64.dll": "0" * 64}) is False

    # 2. Zip-Slip path traversal must be rejected
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("UnityCapture-master/Install/../../evil.dll", b"MZevil")

    with pytest.raises(ValueError, match="Unsafe path"):
        safe_extract_unitycapture_install(bad_zip, tmp_path / "bad_out")


def test_read_only_update_parser() -> None:
    commits = [{"sha": "abcdef1234567890", "commit": {"message": "Fix live glitch"}}]
    # First seen SHA sets baseline with no noisy alert
    notice, sha = parse_github_update(commits, last_supermosh_sha="")
    assert notice is None
    assert sha == "abcdef123456"

    # Subsequent newer SHA triggers read-only notice
    notice2, sha2 = parse_github_update(commits, last_supermosh_sha="111111111111")
    assert notice2 is not None
    assert "Supermosh updated" in notice2.label
    assert notice2.url.startswith("https://github.com/supermosh/")
    assert sha2 == "abcdef123456"


def test_build_relaunch_env_strips_pyinstaller_vars() -> None:
    dirty = {
        "PATH": r"C:\Windows\System32",
        "_MEIPASS2": r"C:\Temp\_MEI0001",
        "_PYI_APPLICATION_HOME_DIR": r"C:\Temp\_MEI0001",
        "_PYI_ARCHIVE_FILE": r"C:\MoshCam.exe",
    }
    clean = build_relaunch_env(dirty)
    assert "_MEIPASS2" not in clean
    assert "_PYI_APPLICATION_HOME_DIR" not in clean
    assert "_PYI_ARCHIVE_FILE" not in clean
    assert clean["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert clean["PATH"] == r"C:\Windows\System32"


def test_hotkey_parser_merge_and_live_registration() -> None:
    assert parse_hotkey("") is None
    assert parse_hotkey("F6") == (0, 0x75)
    assert parse_hotkey("Ctrl+Alt+S") == (MOD_CONTROL | MOD_ALT, ord("S"))
    assert parse_hotkey("Ctrl+Shift+[") == (MOD_CONTROL | MOD_SHIFT, 0xDB)
    assert parse_hotkey("Alt+1") == (MOD_ALT, ord("1"))
    assert parse_hotkey("Num1") == (0, 0x61)
    assert parse_hotkey("NumAdd") == (0, 0x6B)
    assert parse_hotkey("Ctrl+NumAdd") == (MOD_CONTROL, 0x6B)

    class _FakeEvent:
        def __init__(self, keysym: str, state: int, keycode: int = 0) -> None:
            self.keysym = keysym
            self.state = state
            self.keycode = keycode

    # NumLock flag (0x0008 on Windows Tk) must NOT be treated as Alt!
    assert format_hotkey_from_tk(_FakeEvent("1", 0x0008, keycode=0x61)) == "Num1"
    assert format_hotkey_from_tk(_FakeEvent("F6", 0x0008, keycode=0x75)) == "F6"
    # Real Alt on Windows Tk is 0x20000
    assert format_hotkey_from_tk(_FakeEvent("1", 0x20008, keycode=0x61)) == "Alt+Num1"
    assert format_hotkey_from_tk(_FakeEvent("Num_Lock", 0x0008, keycode=0x90)) is None

    with pytest.raises(ValueError):
        parse_hotkey("Ctrl+Alt")
    with pytest.raises(ValueError):
        parse_hotkey("A+B")

    merged = merge_hotkeys({"stretch": "F2"})
    assert merged["stretch"] == "F2"
    assert merged["glide"] == DEFAULT_HOTKEYS["glide"]

    listener = GlobalHotkeyListener(
        DEFAULT_HOTKEYS,
        {k: (lambda: None) for k in DEFAULT_HOTKEYS},
    )
    try:
        started = listener.start()
        assert started is True
        assert listener.registered_count >= 5
    finally:
        listener.stop()
        assert listener.active is False


def test_pinned_hashes_and_persisted_ui_prefs(tmp_path: Path) -> None:
    # Pinned hash guard must reject tampered UnityCapture DLLs.
    verify_pinned_unity_hashes(dict(PINNED_UNITY_DLL_SHA256))
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_pinned_unity_hashes({"UnityCaptureFilter64.dll": "f" * 64})

    # Persisted UI preferences & camera mode cache round-trip cleanly.
    home = tmp_path / "home"
    st = AppState(
        preferred_output="unitycapture",
        preferred_fps="60 FPS",
        stretch_factor=8,
        crf=32,
        mirror=False,
        show_preview=True,
        show_hud=False,
        camera_modes={"0: Integrated Camera": [1280, 720, 30]},
    )
    save_state(st, home)
    loaded, existed = load_state(home)
    assert existed is True
    assert loaded.preferred_output == "unitycapture"
    assert loaded.preferred_fps == "60 FPS"
    assert loaded.stretch_factor == 8
    assert loaded.crf == 32
    assert loaded.mirror is False
    assert loaded.show_hud is False
    assert loaded.camera_modes["0: Integrated Camera"] == [1280, 720, 30]

