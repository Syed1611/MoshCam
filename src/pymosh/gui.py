"""Dark control-panel GUI for MoshCam v2.0.

Key design guarantees:
- Camera light stays OFF on launch until the user clicks START CAMERA.
- First-time launch displays a clear notice explaining what MoshCam checks and
  prepares, and offers safe one-click UnityCapture setup if missing.
- Only 2 clean output options: **OBS** and **Direct Hook (No OBS)**.
- Persistent home (%LOCALAPPDATA%\\MoshCam) keeps state and drivers valid even
  if MoshCam.exe is dragged to a completely different folder later.
"""

from __future__ import annotations

from pathlib import Path
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser

from .app import SessionController, run
from .config import Config
from .devices import CameraInfo, detect_output_backends, list_physical_cameras
from .hotkeys import (
    ACTION_LABELS,
    DEFAULT_HOTKEYS,
    format_hotkey_from_tk,
    merge_hotkeys,
)
from .setup_manager import (
    APP_NAME,
    APP_VERSION,
    UpdateNotice,
    check_for_updates,
    ensure_launch_dir_recorded,
    get_app_home,
    install_unitycapture,
    load_state,
    relaunch_self,
    save_state,
    uninstall_unitycapture,
)


# Dark palette
_BG = "#0f1116"
_CARD = "#171b23"
_BORDER = "#262d3b"
_FG = "#eef1f6"
_MUTED = "#98a2b3"
_ACCENT_GREEN = "#2fd684"
_ACCENT_RED = "#ff4f5e"
_ACCENT_AMBER = "#ffbe3b"
_ACCENT_MAGENTA = "#d86bff"
_ACCENT_CORAL = "#ff7657"
_ACCENT_BLUE = "#58a6ff"
_BTN_IDLE = "#222836"

_UAC_EXPLANATION = (
    "Windows is about to show an Administrator prompt (click Yes to continue).\n\n"
    "What MoshCam will do:\n"
    "  1. Download the official open-source UnityCapture driver from GitHub\n"
    "     (HTTPS only, Zip-Slip checked, PE header & SHA-256 verified).\n"
    "  2. Save it permanently inside %LOCALAPPDATA%\\MoshCam\\drivers\\.\n"
    "  3. Run Windows' built-in regsvr32.exe /s on UnityCaptureFilter64.dll\n"
    "     to register \"Unity Video Capture\" as a webcam device.\n\n"
    "Nothing hidden runs, and you can remove it anytime from Info -> Remove Direct Hook."
)


class MoshCamGUI:
    """Single-window launcher, onboarding notice, and live effect deck."""

    def __init__(self, root: tk.Tk, *, skip_dialogs: bool = False) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} v{APP_VERSION}  |  Inspired by Supermosh (Nino Filiu)")
        self.root.configure(bg=_BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._skip_dialogs = skip_dialogs
        self._app_home = get_app_home()
        self._state = ensure_launch_dir_recorded(app_home=self._app_home)
        self._apply_window_icon()

        self._worker: threading.Thread | None = None
        self._setup_worker: threading.Thread | None = None
        self._controller: SessionController | None = None
        self._cameras: list[CameraInfo] = []
        self._backends = detect_output_backends()
        self._video_path: Path | None = None
        self._pending_update: UpdateNotice | None = None
        self._device_watch_busy = False
        self._device_watch_stopped = False
        self._last_cam_scan = 0.0
        self._hotkeys = merge_hotkeys(self._state.hotkeys)

        # Form state (restored from state.json)
        self._source_mode = tk.StringVar(value="camera")
        self._camera_var = tk.StringVar()
        fps_default = (
            self._state.preferred_fps
            if self._state.preferred_fps in ("Auto (Max)", "30 FPS", "60 FPS")
            else "Auto (Max)"
        )
        self._fps_var = tk.StringVar(value=fps_default)
        self._video_var = tk.StringVar(value="No video file selected")
        self._output_mode = tk.StringVar(value=self._pick_default_output())
        self._show_preview = tk.BooleanVar(value=self._state.show_preview)
        self._show_hud = tk.BooleanVar(value=self._state.show_hud)
        self._mirror = tk.BooleanVar(value=self._state.mirror)
        self._stretch_var = tk.IntVar(value=self._state.stretch_factor)
        self._crf_var = tk.IntVar(value=self._state.crf)

        self._output_hint_var = tk.StringVar()
        self._status_var = tk.StringVar(value="IDLE  -  Camera OFF (waiting for your choice)")
        self._update_var = tk.StringVar(value="")

        self._config_widgets: list[tk.Widget] = []
        self._effect_buttons: dict[str, tk.Button] = {}
        self._badge_labels: dict[str, tk.Label] = {}

        self._configure_styles()
        self._build_ui()
        self._refresh_cameras()
        self._refresh_badges()
        self._update_output_hint()
        self._update_primary_button()

        if not self._skip_dialogs:
            self.root.after(150, self._maybe_first_run_prompt)
            self._start_update_check()
            self.root.after(2500, self._schedule_device_watch)
        self._poll_loop()

    def _apply_window_icon(self) -> None:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
        ico = base / "assets" / "moshcam.ico"
        if ico.is_file():
            try:
                self.root.iconbitmap(str(ico))
            except Exception:
                pass

    def _save_ui_prefs(self) -> None:
        st, _ = load_state(self._app_home)
        st.preferred_output = self._output_mode.get()
        st.preferred_fps = self._fps_var.get()
        st.stretch_factor = int(self._stretch_var.get())
        st.crf = int(self._crf_var.get())
        st.mirror = bool(self._mirror.get())
        st.show_preview = bool(self._show_preview.get())
        st.show_hud = bool(self._show_hud.get())
        save_state(st, self._app_home)
        self._state = st

    def _pick_default_output(self) -> str:
        pref = self._state.preferred_output
        if pref in ("obs", "unitycapture") and self._backends[pref].installed:
            return pref
        if self._backends["obs"].installed:
            return "obs"
        return "unitycapture"

    def _configure_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=_BTN_IDLE,
            background=_BTN_IDLE,
            foreground=_FG,
            arrowcolor=_FG,
            bordercolor=_BORDER,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", _BTN_IDLE)],
            foreground=[("readonly", _FG)],
        )

    def _make_card(self, parent: tk.Widget, title: str) -> tk.Frame:
        outer = tk.Frame(parent, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        outer.pack(fill="x", padx=16, pady=(0, 10))
        self._last_card = outer
        tk.Label(
            outer,
            text=title,
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(8, 4))
        body = tk.Frame(outer, bg=_CARD)
        body.pack(fill="x", padx=12, pady=(0, 10))
        return body

    def _build_ui(self) -> None:
        # Header
        header = tk.Frame(self.root, bg=_BG)
        header.pack(fill="x", padx=16, pady=(14, 8))

        title_col = tk.Frame(header, bg=_BG)
        title_col.pack(side="left", fill="x", expand=True)
        tk.Label(
            title_col,
            text=APP_NAME,
            bg=_BG,
            fg=_FG,
            font=("Segoe UI", 17, "bold"),
            anchor="w",
        ).pack(anchor="w")
        tk.Label(
            title_col,
            text="Real-time H.264 bitstream datamoshing  •  Camera stays OFF until START",
            bg=_BG,
            fg=_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        ).pack(anchor="w")

        credit = tk.Label(
            header,
            text="Inspired by Supermosh\n(Nino Filiu)",
            bg=_BG,
            fg=_ACCENT_BLUE,
            font=("Segoe UI", 8),
            justify="right",
            cursor="hand2",
        )
        credit.pack(side="right", anchor="n")
        credit.bind(
            "<Button-1>",
            lambda _e: webbrowser.open("https://github.com/supermosh/supermosh.github.io"),
        )

        # Optional update notice bar (hidden until an update is detected)
        self._update_bar = tk.Frame(self.root, bg="#172438")
        self._update_lbl = tk.Label(
            self._update_bar,
            textvariable=self._update_var,
            bg="#172438",
            fg=_ACCENT_BLUE,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
            anchor="w",
        )
        self._update_lbl.pack(fill="x", padx=16, pady=5)
        self._update_lbl.bind("<Button-1>", self._open_update_url)

        # Card 1: Input Source
        src = self._make_card(self.root, "1. INPUT SOURCE  (NATIVE 1:1 DRIVER QUALITY)")
        self._first_card = self._last_card
        row_cam = tk.Frame(src, bg=_CARD)
        row_cam.pack(fill="x", pady=2)
        rb_cam = tk.Radiobutton(
            row_cam,
            text="Camera",
            variable=self._source_mode,
            value="camera",
            bg=_CARD,
            fg=_FG,
            selectcolor=_BG,
            activebackground=_CARD,
            activeforeground=_FG,
            font=("Segoe UI", 9),
            command=self._on_source_change,
        )
        rb_cam.pack(side="left")
        self._cam_combo = ttk.Combobox(
            row_cam,
            textvariable=self._camera_var,
            state="readonly",
            style="Dark.TCombobox",
            width=36,
        )
        self._cam_combo.pack(side="left", padx=(10, 6))
        btn_refresh = tk.Button(
            row_cam,
            text="Refresh",
            bg=_BTN_IDLE,
            fg=_FG,
            activebackground=_BORDER,
            activeforeground=_FG,
            relief="flat",
            font=("Segoe UI", 8),
            padx=8,
            command=self._refresh_cameras,
        )
        btn_refresh.pack(side="left")
        self._config_widgets.extend([rb_cam, self._cam_combo, btn_refresh])

        row_vid = tk.Frame(src, bg=_CARD)
        row_vid.pack(fill="x", pady=(4, 0))
        rb_vid = tk.Radiobutton(
            row_vid,
            text="Video File",
            variable=self._source_mode,
            value="video",
            bg=_CARD,
            fg=_FG,
            selectcolor=_BG,
            activebackground=_CARD,
            activeforeground=_FG,
            font=("Segoe UI", 9),
            command=self._on_source_change,
        )
        rb_vid.pack(side="left")
        tk.Label(
            row_vid,
            textvariable=self._video_var,
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8),
            width=34,
            anchor="w",
        ).pack(side="left", padx=(6, 6))
        btn_browse = tk.Button(
            row_vid,
            text="Browse...",
            bg=_BTN_IDLE,
            fg=_FG,
            activebackground=_BORDER,
            activeforeground=_FG,
            relief="flat",
            font=("Segoe UI", 8),
            padx=8,
            command=self._browse_video,
        )
        btn_browse.pack(side="left")
        self._config_widgets.extend([rb_vid, btn_browse])

        row_fps = tk.Frame(src, bg=_CARD)
        row_fps.pack(fill="x", pady=(6, 0))
        tk.Label(row_fps, text="FPS Target:", bg=_CARD, fg=_MUTED, font=("Segoe UI", 8)).pack(
            side="left"
        )
        fps_combo = ttk.Combobox(
            row_fps,
            textvariable=self._fps_var,
            values=("Auto (Max)", "30 FPS", "60 FPS"),
            state="readonly",
            style="Dark.TCombobox",
            width=12,
        )
        fps_combo.pack(side="left", padx=(8, 12))
        tk.Label(
            row_fps,
            text="Auto-selects highest native mode (720p / 1080p / 1440p / 4K)",
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        self._config_widgets.append(fps_combo)

        # Card 2: Output Target (ONLY 2 clean options!)
        out = self._make_card(
            self.root,
            "2. OUTPUT TARGET  (SELECT THE SAME VIRTUAL CAMERA IN DISCORD / ZOOM / ETC.)",
        )
        for key, label in [
            ("obs", "Option 1: OBS  (if OBS Studio is installed — keep OBS closed)"),
            ("unitycapture", "Option 2: Direct Hook  (no OBS? uses UnityCapture)"),
        ]:
            row = tk.Frame(out, bg=_CARD)
            row.pack(fill="x", pady=2)
            rb = tk.Radiobutton(
                row,
                text=label,
                variable=self._output_mode,
                value=key,
                bg=_CARD,
                fg=_FG,
                selectcolor=_BG,
                activebackground=_CARD,
                activeforeground=_FG,
                font=("Segoe UI", 9),
                command=self._on_output_change,
            )
            rb.pack(side="left", padx=(0, 14))
            badge = tk.Label(row, text="", bg=_CARD, font=("Segoe UI", 7, "bold"))
            badge.pack(side="right")
            self._badge_labels[key] = badge
            self._config_widgets.append(rb)

        hint_box = tk.Frame(out, bg="#12161e", highlightbackground=_BORDER, highlightthickness=1)
        hint_box.pack(fill="x", pady=(6, 0))
        tk.Label(
            hint_box,
            textvariable=self._output_hint_var,
            bg="#12161e",
            fg=_ACCENT_BLUE,
            font=("Segoe UI", 8),
            justify="left",
            wraplength=500,
            anchor="w",
        ).pack(fill="x", padx=8, pady=6)

        # Card 3: Minimal Controls
        opts = self._make_card(self.root, "3. CONTROLS  (GLOBAL HOTKEYS WORK IN ANY APP)")
        row_opts = tk.Frame(opts, bg=_CARD)
        row_opts.pack(fill="x")
        for text, var in [
            ("Show Preview", self._show_preview),
            ("Show HUD", self._show_hud),
            ("Mirror", self._mirror),
        ]:
            cb = tk.Checkbutton(
                row_opts,
                text=text,
                variable=var,
                bg=_CARD,
                fg=_FG,
                selectcolor=_BG,
                activebackground=_CARD,
                activeforeground=_FG,
                font=("Segoe UI", 9),
            )
            cb.pack(side="left", padx=(0, 18))
            self._config_widgets.append(cb)

        tk.Button(
            row_opts,
            text="Customize Hotkeys",
            bg=_BTN_IDLE,
            fg=_ACCENT_BLUE,
            activebackground=_BORDER,
            activeforeground=_ACCENT_BLUE,
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
            command=self._open_hotkeys_dialog,
        ).pack(side="right")

        tk.Label(
            opts,
            text="To change keys: click 'Customize Hotkeys' -> 'Set Key' -> press your new key -> 'Save & Apply'.",
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", pady=(6, 0))

        # Primary Action Bar
        action = tk.Frame(self.root, bg=_BG)
        action.pack(fill="x", padx=16, pady=(2, 10))
        self._start_btn = tk.Button(
            action,
            text="START CAMERA",
            bg=_ACCENT_GREEN,
            fg="#09130d",
            activebackground="#27b870",
            relief="flat",
            font=("Segoe UI", 11, "bold"),
            pady=9,
            cursor="hand2",
            command=self._on_primary_action,
        )
        self._start_btn.pack(side="left", fill="x", expand=True)

        tk.Button(
            action,
            text="Info & Uninstall",
            bg=_BTN_IDLE,
            fg=_ACCENT_BLUE,
            activebackground=_BORDER,
            activeforeground=_ACCENT_BLUE,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=9,
            cursor="hand2",
            command=self._open_info_dialog,
        ).pack(side="left", padx=(8, 0))

        # Card 4: Live Effect Deck
        fx = self._make_card(self.root, "4. LIVE EFFECT DECK")
        btn_row1 = tk.Frame(fx, bg=_CARD)
        btn_row1.pack(fill="x", pady=(0, 6))
        for key, cmd in [
            ("stretch", self._on_fx_stretch),
            ("glide", self._on_fx_glide),
            ("break", self._on_fx_break),
        ]:
            b = tk.Button(
                btn_row1,
                text=self._fx_button_text(key),
                bg=_BTN_IDLE,
                fg=_FG,
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                pady=8,
                state="disabled",
                disabledforeground="#667085",
                cursor="hand2",
                command=cmd,
            )
            b.pack(side="left", fill="x", expand=True, padx=3)
            self._effect_buttons[key] = b

        btn_row2 = tk.Frame(fx, bg=_CARD)
        btn_row2.pack(fill="x", pady=(0, 8))
        for key, cmd in [
            ("clean", self._on_fx_clean),
            ("bypass", self._on_fx_bypass),
        ]:
            b = tk.Button(
                btn_row2,
                text=self._fx_button_text(key),
                bg=_BTN_IDLE,
                fg=_FG,
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                pady=8,
                state="disabled",
                disabledforeground="#667085",
                cursor="hand2",
                command=cmd,
            )
            b.pack(side="left", fill="x", expand=True, padx=3)
            self._effect_buttons[key] = b

        sliders = tk.Frame(fx, bg=_CARD)
        sliders.pack(fill="x")
        tk.Label(
            sliders, text="Stretch Multiplier (live):", bg=_CARD, fg=_MUTED, font=("Segoe UI", 8)
        ).grid(row=0, column=0, sticky="w")
        tk.Scale(
            sliders,
            from_=2,
            to=12,
            orient="horizontal",
            variable=self._stretch_var,
            bg=_CARD,
            fg=_FG,
            troughcolor=_BG,
            highlightthickness=0,
            length=150,
            command=self._on_stretch_slide,
        ).grid(row=0, column=1, padx=(6, 18))

        tk.Label(
            sliders, text="CRF Blockiness (next start):", bg=_CARD, fg=_MUTED, font=("Segoe UI", 8)
        ).grid(row=0, column=2, sticky="w")
        s_crf = tk.Scale(
            sliders,
            from_=16,
            to=42,
            orient="horizontal",
            variable=self._crf_var,
            bg=_CARD,
            fg=_FG,
            troughcolor=_BG,
            highlightthickness=0,
            length=150,
        )
        s_crf.grid(row=0, column=3, padx=(6, 0))
        self._config_widgets.append(s_crf)

        # Status bar
        status_bar = tk.Frame(
            self.root, bg="#0b0d11", highlightbackground=_BORDER, highlightthickness=1
        )
        status_bar.pack(fill="x", side="bottom")
        tk.Label(
            status_bar,
            textvariable=self._status_var,
            bg="#0b0d11",
            fg=_FG,
            font=("Consolas", 9),
            anchor="w",
        ).pack(side="left", padx=12, pady=7)

    # ------------------------------------------------------------------
    # First-run onboarding & UnityCapture auto-setup
    # ------------------------------------------------------------------

    def _maybe_first_run_prompt(self) -> None:
        state, _ = load_state(self._app_home)
        if state.first_run_completed:
            return

        dlg = tk.Toplevel(self.root)
        dlg.title(f"Welcome to {APP_NAME} - First-Time Setup")
        dlg.configure(bg=_BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        obs_line = "FOUND (ready to use)" if self._backends["obs"].installed else "Not found"
        unity_line = (
            "FOUND (ready to use)" if self._backends["unitycapture"].installed else "Not installed yet"
        )

        body = tk.Frame(dlg, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        body.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(
            body,
            text="First-Time Environment Check",
            bg=_CARD,
            fg=_FG,
            font=("Segoe UI", 12, "bold"),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 6))

        tk.Label(
            body,
            text=(
                f"Since this is your first time launching {APP_NAME}, it will check what\n"
                "is ready on your PC and prepare a permanent settings folder at:\n"
                f"  {self._app_home}\n\n"
                f"  • Option 1 — OBS Virtual Camera:  {obs_line}\n"
                f"  • Option 2 — Direct Hook (UnityCapture):  {unity_line}\n\n"
                "Have OBS installed? Use Option 1 (zero extra setup).\n"
                "Don't have OBS? Use Option 2 (MoshCam installs UnityCapture once).\n"
                "Then select that camera (\"OBS Virtual Camera\" or \"Unity Video Capture\")\n"
                "inside Discord, Zoom, or whichever app you want to use MoshCam in.\n\n"
                "Moving MoshCam.exe elsewhere later will NOT re-download or reset setup."
            ),
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 9),
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=14, pady=(0, 10))

        install_var = tk.BooleanVar(value=not self._backends["unitycapture"].installed)
        if not self._backends["unitycapture"].installed:
            tk.Checkbutton(
                body,
                text="Automatically download & install UnityCapture for Direct Hook (asks UAC once)",
                variable=install_var,
                bg=_CARD,
                fg=_ACCENT_BLUE,
                selectcolor=_BG,
                activebackground=_CARD,
                activeforeground=_ACCENT_BLUE,
                font=("Segoe UI", 8, "bold"),
            ).pack(anchor="w", padx=14, pady=(0, 12))

        btns = tk.Frame(body, bg=_CARD)
        btns.pack(fill="x", padx=14, pady=(0, 12))

        def finish(do_install: bool) -> None:
            st, _ = load_state(self._app_home)
            st.first_run_completed = True
            save_state(st, self._app_home)
            self._state = st
            dlg.destroy()
            if do_install and not self._backends["unitycapture"].installed:
                self._output_mode.set("unitycapture")
                self._update_output_hint()
                self._update_primary_button()
                self._start_unitycapture_setup()

        tk.Button(
            btns,
            text="Set Up & Continue",
            bg=_ACCENT_GREEN,
            fg="#09130d",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=6,
            command=lambda: finish(install_var.get()),
        ).pack(side="left")

        tk.Button(
            btns,
            text="Skip Driver Setup",
            bg=_BTN_IDLE,
            fg=_FG,
            relief="flat",
            font=("Segoe UI", 9),
            padx=12,
            pady=6,
            command=lambda: finish(False),
        ).pack(side="left", padx=(8, 0))

    def _start_unitycapture_setup(self) -> None:
        if self._setup_worker is not None and self._setup_worker.is_alive():
            return

        proceed = messagebox.askokcancel(
            "Administrator Permission Required",
            _UAC_EXPLANATION,
            parent=self.root,
        )
        if not proceed:
            self._status_var.set("IDLE  -  Direct Hook setup cancelled")
            return

        self._start_btn.configure(state="disabled", text="SETTING UP...", bg=_BTN_IDLE, fg=_FG)

        def on_progress(msg: str) -> None:
            self.root.after(0, lambda: self._status_var.set(msg))

        def worker() -> None:
            ok, msg = install_unitycapture(on_progress=on_progress, app_home=self._app_home)

            def done() -> None:
                self._backends = detect_output_backends()
                self._refresh_badges()
                self._update_output_hint()
                self._update_primary_button()
                self._start_btn.configure(state="normal")
                if ok:
                    should_relaunch = messagebox.askyesno(
                        "Direct Hook Installed",
                        f"{msg}\n\nRelaunch {APP_NAME} now so Windows refreshes the camera list?",
                        parent=self.root,
                    )
                    if should_relaunch:
                        relaunch_self()
                        self._on_close()
                else:
                    self._status_var.set(f"IDLE  -  {msg}")
                    messagebox.showwarning("Direct Hook Setup", msg, parent=self.root)

            self.root.after(0, done)

        self._setup_worker = threading.Thread(target=worker, daemon=True)
        self._setup_worker.start()

    def _start_update_check(self) -> None:
        def worker() -> None:
            notice = check_for_updates(self._app_home)
            if notice is not None:
                self.root.after(0, lambda: self._show_update_notice(notice))

        threading.Thread(target=worker, daemon=True).start()

    def _show_update_notice(self, notice: UpdateNotice) -> None:
        self._pending_update = notice
        self._update_var.set(f"↗  {notice.label}  (click to view on GitHub - nothing runs automatically)")
        self._update_bar.pack(fill="x", before=self._first_card)

    def _open_update_url(self, _event=None) -> None:
        if self._pending_update is not None:
            webbrowser.open(self._pending_update.url)

    def _open_info_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{APP_NAME} - Info & Uninstall")
        dlg.configure(bg=_BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        st, _ = load_state(self._app_home)
        body = tk.Frame(dlg, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        body.pack(fill="both", expand=True, padx=16, pady=16)

        info_text = (
            f"{APP_NAME} v{APP_VERSION}\n"
            'Inspired by Supermosh ("The first browser-based datamosh editor")\n'
            "Original creator: Nino Filiu  |  https://ninofiliu.com\n\n"
            "Which Output Option Should I Pick?\n"
            "  - Have OBS Studio installed? Pick Option 1 (OBS) — keep OBS closed,\n"
            "    and select 'OBS Virtual Camera' inside Discord / Zoom / browser.\n"
            "  - Don't have OBS? Pick Option 2 (Direct Hook / UnityCapture) —\n"
            "    and select 'Unity Video Capture' inside Discord / Zoom / browser.\n\n"
            "Security & Storage:\n"
            f"  App home:      {self._app_home}\n"
            f"  Original dir:  {st.original_launch_dir or 'n/a'}\n"
            f"  UnityCapture:  {st.unitycapture_dir or 'not installed'}\n"
            "  Auto-updates are read-only notifications (never auto-executed)."
        )
        tk.Label(
            body,
            text=info_text,
            bg=_CARD,
            fg=_FG,
            font=("Consolas", 8),
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=12, pady=12)

        btns = tk.Frame(body, bg=_CARD)
        btns.pack(fill="x", padx=12, pady=(0, 12))

        def do_uninstall() -> None:
            if not messagebox.askyesno(
                "Remove Direct Hook",
                "Unregister UnityCapture via Windows UAC and delete its cached DLLs?",
                parent=dlg,
            ):
                return
            ok, msg = uninstall_unitycapture(self._app_home)
            self._backends = detect_output_backends()
            self._refresh_badges()
            self._update_output_hint()
            self._update_primary_button()
            messagebox.showinfo("Remove Direct Hook", msg, parent=dlg)

        tk.Button(
            btns,
            text="Remove Direct Hook",
            bg=_ACCENT_RED,
            fg="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=5,
            command=do_uninstall,
        ).pack(side="left")

        tk.Button(
            btns,
            text="Supermosh GitHub",
            bg=_BTN_IDLE,
            fg=_ACCENT_BLUE,
            relief="flat",
            font=("Segoe UI", 8),
            padx=10,
            pady=5,
            command=lambda: webbrowser.open("https://github.com/supermosh/supermosh.github.io"),
        ).pack(side="left", padx=(8, 0))

        tk.Button(
            btns,
            text="Close",
            bg=_BTN_IDLE,
            fg=_FG,
            relief="flat",
            font=("Segoe UI", 8),
            padx=12,
            pady=5,
            command=dlg.destroy,
        ).pack(side="right")

    # ------------------------------------------------------------------
    # Camera / session handlers
    # ------------------------------------------------------------------

    def _schedule_device_watch(self) -> None:
        """Auto-detect drivers (2.5s via fast registry) and webcams (6s via PnP) while idle."""
        if self._device_watch_stopped:
            return
        is_streaming = self._worker is not None and self._worker.is_alive()
        is_setting_up = self._setup_worker is not None and self._setup_worker.is_alive()
        if not is_streaming and not is_setting_up and not self._device_watch_busy:
            self._device_watch_busy = True
            should_scan_cams = (time.monotonic() - self._last_cam_scan) >= 6.0

            def scan() -> None:
                backends = detect_output_backends()
                cams = list_physical_cameras() if should_scan_cams else None
                if should_scan_cams:
                    self._last_cam_scan = time.monotonic()

                def apply() -> None:
                    self._device_watch_busy = False
                    if self._device_watch_stopped:
                        return
                    if cams is not None and cams != self._cameras:
                        prev = self._camera_var.get()
                        self._cameras = cams
                        labels = [c.display() for c in cams]
                        self._cam_combo["values"] = labels
                        if prev in labels:
                            self._camera_var.set(prev)
                        elif labels:
                            self._camera_var.set(labels[0])
                    if backends != self._backends:
                        self._backends = backends
                        self._refresh_badges()
                        self._update_output_hint()
                        self._update_primary_button()

                try:
                    self.root.after(0, apply)
                except tk.TclError:
                    self._device_watch_busy = False

            threading.Thread(target=scan, daemon=True).start()

        self.root.after(2500, self._schedule_device_watch)

    def _refresh_cameras(self) -> None:
        self._last_cam_scan = time.monotonic()
        self._cameras = list_physical_cameras()
        labels = [c.display() for c in self._cameras]
        self._cam_combo["values"] = labels
        if labels and self._camera_var.get() not in labels:
            self._camera_var.set(labels[0])

    def _refresh_badges(self) -> None:
        for key, lbl in self._badge_labels.items():
            st = self._backends[key]
            if st.installed:
                lbl.configure(text="READY", fg=_ACCENT_GREEN)
            else:
                text = "NOT INSTALLED" if key == "obs" else "NEEDS SETUP"
                lbl.configure(text=text, fg=_ACCENT_CORAL)

    def _on_source_change(self) -> None:
        if self._source_mode.get() == "video" and self._video_path is None:
            self._browse_video()

    def _browse_video(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Select a Video File",
            filetypes=[("Video files", "*.mp4 *.mov *.mkv *.avi *.webm"), ("All files", "*.*")],
        )
        if chosen:
            self._video_path = Path(chosen)
            self._video_var.set(self._video_path.name)
            self._source_mode.set("video")

    def _on_output_change(self) -> None:
        self._update_output_hint()
        self._update_primary_button()

    def _update_output_hint(self) -> None:
        mode = self._output_mode.get()
        if mode == "obs":
            if self._backends["obs"].installed:
                self._output_hint_var.set(
                    'Have OBS installed? Keep OBS Studio closed. In Discord, Zoom, or wherever you want '
                    'to use MoshCam, select "OBS Virtual Camera" as your camera.'
                )
            else:
                self._output_hint_var.set(
                    "OBS Studio is not installed on this PC — select Option 2 (Direct Hook) below instead."
                )
        else:
            if self._backends["unitycapture"].installed:
                self._output_hint_var.set(
                    'No OBS needed! In Discord, Zoom, or wherever you want to use MoshCam, select '
                    '"Unity Video Capture" as your camera. (Restart that app once if not listed yet.)'
                )
            else:
                self._output_hint_var.set(
                    "Don't have OBS? Click SET UP DIRECT HOOK below: installs UnityCapture once "
                    '(HTTPS, Zip-Slip & SHA-256 checked, one UAC prompt), then select "Unity Video Capture" '
                    "inside Discord, Zoom, or whichever app you want to use it in."
                )

    def _update_primary_button(self, force_running: bool | None = None) -> None:
        is_running = (
            force_running
            if force_running is not None
            else (self._worker is not None and self._worker.is_alive())
        )
        if is_running:
            self._start_btn.configure(
                text="STOP CAMERA",
                bg=_ACCENT_RED,
                activebackground="#e03b4a",
                fg="#ffffff",
                activeforeground="#ffffff",
            )
            return
        mode = self._output_mode.get()
        if mode == "unitycapture" and not self._backends["unitycapture"].installed:
            self._start_btn.configure(
                text="SET UP DIRECT HOOK",
                bg=_ACCENT_BLUE,
                activebackground="#3b8eed",
                fg="#09111a",
                activeforeground="#09111a",
            )
        else:
            self._start_btn.configure(
                text="START CAMERA",
                bg=_ACCENT_GREEN,
                activebackground="#27b870",
                fg="#09130d",
                activeforeground="#09130d",
            )

    def _set_running_ui(self, running: bool) -> None:
        cfg_state = "disabled" if running else "normal"
        for w in self._config_widgets:
            if isinstance(w, ttk.Combobox):
                w.configure(state="disabled" if running else "readonly")
            else:
                w.configure(state=cfg_state)

        fx_state = "normal" if running else "disabled"
        for b in self._effect_buttons.values():
            b.configure(state=fx_state, bg=_BTN_IDLE, fg=_FG)

        self._update_primary_button(force_running=running)

    def _build_config(self) -> Config | None:
        mode = self._output_mode.get()
        if mode == "obs" and not self._backends["obs"].installed:
            messagebox.showwarning(
                "OBS Virtual Camera Not Found",
                "OBS Studio is not installed. Switch to Direct Hook (No OBS) instead.",
                parent=self.root,
            )
            return None

        video_path: Path | None = None
        cam_index = 0
        if self._source_mode.get() == "video":
            if self._video_path is None:
                messagebox.showwarning("No Video Selected", "Pick a video file first.", parent=self.root)
                return None
            video_path = self._video_path
        else:
            sel = self._camera_var.get()
            if sel and ":" in sel:
                cam_index = int(sel.split(":", 1)[0].strip())

        fps_sel = self._fps_var.get()
        target_fps: int | None = None
        if fps_sel == "30 FPS":
            target_fps = 30
        elif fps_sel == "60 FPS":
            target_fps = 60

        return Config(
            backend=mode,
            camera_index=cam_index,
            video_path=video_path,
            target_fps=target_fps,
            crf=int(self._crf_var.get()),
            stretch_factor=int(self._stretch_var.get()),
            mirror=self._mirror.get(),
            show_preview=self._show_preview.get(),
            clean_window=not self._show_hud.get(),
            global_hotkeys=True,
            preview_break_ghost=True,
        )

    def _on_primary_action(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            if self._controller is not None:
                self._controller.stop()
            self._status_var.set("Stopping camera...")
            return

        if (
            self._output_mode.get() == "unitycapture"
            and not self._backends["unitycapture"].installed
        ):
            self._start_unitycapture_setup()
            return

        config = self._build_config()
        if config is None:
            return

        self._save_ui_prefs()
        cam_label = self._camera_var.get()
        cached_raw = self._state.camera_modes.get(cam_label) if config.video_path is None else None
        cached_mode = (
            (int(cached_raw[0]), int(cached_raw[1]), int(cached_raw[2]))
            if isinstance(cached_raw, list) and len(cached_raw) == 3
            else None
        )

        def remember_mode(w: int, h: int, fps: int) -> None:
            st, _ = load_state(self._app_home)
            st.camera_modes[cam_label] = [w, h, fps]
            save_state(st, self._app_home)
            self._state = st

        controller = SessionController()
        self._controller = controller
        self._status_var.set("Starting H.264 engine...")

        def target() -> None:
            try:
                run(
                    config,
                    controller=controller,
                    hotkeys_map=dict(self._hotkeys),
                    cached_mode=cached_mode,
                    on_mode_detected=remember_mode,
                )
            except Exception as exc:
                controller.error = str(exc)

        self._worker = threading.Thread(target=target, daemon=True)
        self._worker.start()
        self._set_running_ui(True)

    def _fx_button_text(self, action: str, stretch_mult: int | None = None) -> str:
        key = self._hotkeys.get(action, "")
        suffix = f" [{key}]" if key else ""
        if action == "stretch":
            mult = stretch_mult if stretch_mult is not None else self._stretch_var.get()
            return f"STRETCH x{mult}{suffix}"
        return f"{action.upper()}{suffix}"

    def _refresh_effect_button_labels(self) -> None:
        for key, btn in self._effect_buttons.items():
            btn.configure(text=self._fx_button_text(key))

    def _open_hotkeys_dialog(self) -> None:
        dlg = tk.Toplevel(self.root)
        dlg.title(f"{APP_NAME} - Customize Global Hotkeys")
        dlg.configure(bg=_BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        working = dict(self._hotkeys)
        capturing: dict[str, tk.Button | str | None] = {"action": None, "btn": None}
        key_labels: dict[str, tk.Label] = {}

        body = tk.Frame(dlg, bg=_CARD, highlightbackground=_BORDER, highlightthickness=1)
        body.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(
            body,
            text="Global Hotkeys (Work In Any App — Discord, Chrome, Games)",
            bg=_CARD,
            fg=_FG,
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(10, 4))
        info_var = tk.StringVar(
            value="1) Click 'Set Key'   2) Press any key/combo (e.g. F6, Alt+1, Ctrl+Shift+S)   3) Click 'Save & Apply'."
        )
        tk.Label(
            body,
            textvariable=info_var,
            bg=_CARD,
            fg=_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", padx=12, pady=(0, 8))

        def start_capture(action: str, btn: tk.Button) -> None:
            prev_btn = capturing["btn"]
            if isinstance(prev_btn, tk.Button):
                prev_btn.configure(text="Set Key", bg=_BTN_IDLE, fg=_FG)
            capturing["action"] = action
            capturing["btn"] = btn
            btn.configure(text="Press key...", bg=_ACCENT_BLUE, fg="#09111a")
            info_var.set(f"Listening for '{ACTION_LABELS[action]}' — press Esc to cancel.")
            dlg.focus_force()

        def clear_key(action: str) -> None:
            working[action] = ""
            key_labels[action].configure(text="(none)", fg=_MUTED)

        for action, desc in ACTION_LABELS.items():
            row = tk.Frame(body, bg=_CARD)
            row.pack(fill="x", padx=12, pady=2)
            tk.Label(row, text=desc, bg=_CARD, fg=_FG, font=("Segoe UI", 9), width=18, anchor="w").pack(
                side="left"
            )
            lbl_text = working.get(action) or "(none)"
            lbl = tk.Label(
                row,
                text=lbl_text,
                bg="#12161e",
                fg=_ACCENT_GREEN if working.get(action) else _MUTED,
                font=("Consolas", 9, "bold"),
                width=16,
                anchor="center",
                highlightbackground=_BORDER,
                highlightthickness=1,
            )
            lbl.pack(side="left", padx=(6, 8), pady=1)
            key_labels[action] = lbl

            btn_set = tk.Button(
                row,
                text="Set Key",
                bg=_BTN_IDLE,
                fg=_FG,
                relief="flat",
                font=("Segoe UI", 8),
                width=10,
                cursor="hand2",
            )
            btn_set.configure(command=lambda a=action, b=btn_set: start_capture(a, b))
            btn_set.pack(side="left", padx=(0, 4))

            tk.Button(
                row,
                text="Clear",
                bg=_BTN_IDLE,
                fg=_MUTED,
                relief="flat",
                font=("Segoe UI", 8),
                padx=8,
                cursor="hand2",
                command=lambda a=action: clear_key(a),
            ).pack(side="left")

        def on_key(event) -> None:
            action = capturing["action"]
            btn = capturing["btn"]
            if not isinstance(action, str) or not isinstance(btn, tk.Button):
                return
            if event.keysym == "Escape":
                btn.configure(text="Set Key", bg=_BTN_IDLE, fg=_FG)
                capturing["action"] = None
                capturing["btn"] = None
                info_var.set("Cancelled.")
                return
            try:
                combo = format_hotkey_from_tk(event)
            except ValueError as exc:
                info_var.set(str(exc))
                return
            if combo is None:
                return  # Only a modifier pressed so far

            # Prevent duplicate bindings cleanly
            for other, other_combo in working.items():
                if other != action and other_combo.upper() == combo.upper():
                    info_var.set(f"{combo} is already assigned to '{ACTION_LABELS[other]}'.")
                    return

            working[action] = combo
            key_labels[action].configure(text=combo, fg=_ACCENT_GREEN)
            btn.configure(text="Set Key", bg=_BTN_IDLE, fg=_FG)
            capturing["action"] = None
            capturing["btn"] = None
            info_var.set(f"Assigned '{combo}' to {ACTION_LABELS[action]}.")

        dlg.bind("<KeyPress>", on_key)

        footer = tk.Frame(body, bg=_CARD)
        footer.pack(fill="x", padx=12, pady=(12, 12))

        def reset_defaults() -> None:
            for action, combo in DEFAULT_HOTKEYS.items():
                working[action] = combo
                key_labels[action].configure(text=combo, fg=_ACCENT_GREEN)
            info_var.set("Reset to defaults (F6-F10). Click Save & Apply.")

        def save_and_apply() -> None:
            self._hotkeys = merge_hotkeys(working)
            st, _ = load_state(self._app_home)
            st.hotkeys = dict(self._hotkeys)
            save_state(st, self._app_home)
            self._state = st
            self._refresh_effect_button_labels()

            failed: list[str] = []
            if self._controller is not None:
                failed = self._controller.set_hotkeys(self._hotkeys)
            dlg.destroy()
            if failed:
                messagebox.showwarning(
                    "Hotkey Conflict",
                    "These hotkeys are already used by another app:\n  "
                    + "\n  ".join(failed)
                    + "\n\nPick a different key for them in Customize Hotkeys.",
                    parent=self.root,
                )

        tk.Button(
            footer,
            text="Save & Apply",
            bg=_ACCENT_GREEN,
            fg="#09130d",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=6,
            command=save_and_apply,
        ).pack(side="left")

        tk.Button(
            footer,
            text="Reset Defaults",
            bg=_BTN_IDLE,
            fg=_FG,
            relief="flat",
            font=("Segoe UI", 9),
            padx=12,
            pady=6,
            command=reset_defaults,
        ).pack(side="left", padx=(8, 0))

        tk.Button(
            footer,
            text="Cancel",
            bg=_BTN_IDLE,
            fg=_MUTED,
            relief="flat",
            font=("Segoe UI", 9),
            padx=12,
            pady=6,
            command=dlg.destroy,
        ).pack(side="right")

    # Effect button callbacks
    def _on_fx_stretch(self) -> None:
        if self._controller:
            self._controller.toggle_stretch()

    def _on_fx_glide(self) -> None:
        if self._controller:
            self._controller.toggle_glide()

    def _on_fx_break(self) -> None:
        if self._controller:
            self._controller.toggle_break()

    def _on_fx_clean(self) -> None:
        if self._controller:
            self._controller.trigger_clean()

    def _on_fx_bypass(self) -> None:
        if self._controller:
            self._controller.toggle_bypass()

    def _on_stretch_slide(self, value: str) -> None:
        if self._controller:
            self._controller.set_stretch_factor(int(float(value)))

    def _poll_loop(self) -> None:
        worker = self._worker
        ctrl = self._controller

        if worker is not None and not worker.is_alive():
            err = ctrl.error if ctrl else None
            self._worker = None
            self._controller = None
            self._set_running_ui(False)
            self._status_var.set("IDLE  -  Camera OFF (stopped)")
            if err:
                messagebox.showerror(f"{APP_NAME} Error", err, parent=self.root)
        elif ctrl is not None and ctrl.telemetry is not None:
            self._update_primary_button(force_running=True)
            t = ctrl.telemetry
            st = t.state
            self._effect_buttons["stretch"].configure(
                bg=_ACCENT_AMBER if st.stretch else _BTN_IDLE,
                fg="#101216" if st.stretch else _FG,
                text=self._fx_button_text("stretch", stretch_mult=st.stretch_factor),
            )
            self._effect_buttons["glide"].configure(
                bg=_ACCENT_MAGENTA if st.glide else _BTN_IDLE,
                fg="#101216" if st.glide else _FG,
                text=self._fx_button_text("glide"),
            )
            self._effect_buttons["break"].configure(
                bg=_ACCENT_CORAL if st.break_active else _BTN_IDLE,
                fg="#101216" if st.break_active else _FG,
                text=self._fx_button_text("break"),
            )
            self._effect_buttons["clean"].configure(text=self._fx_button_text("clean"))
            self._effect_buttons["bypass"].configure(
                bg="#667085" if st.bypass else _BTN_IDLE,
                fg="#ffffff" if st.bypass else _FG,
                text=self._fx_button_text("bypass"),
            )

            pkt_kb = t.packet_bytes / 1024.0
            warn_suffix = f" | HK ERR:{len(t.hotkey_warnings)}" if t.hotkey_warnings else ""
            self._status_var.set(
                f"{st.label():<10} | {t.width}x{t.height} | {t.fps:4.1f} FPS | "
                f"{t.latency_ms:4.1f} ms | PKT {t.packet_type:<6} {pkt_kb:4.1f}KB | "
                f"REP {t.packets_replayed} DROP {t.packets_dropped}{warn_suffix}"
            )

        self.root.after(100, self._poll_loop)

    def _on_close(self) -> None:
        self._device_watch_stopped = True
        self._save_ui_prefs()
        if self._controller is not None:
            self._controller.stop()
        if self._worker is not None and self._worker.is_alive():
            self._worker.join(timeout=2.0)
        self.root.destroy()


def launch_gui() -> int:
    root = tk.Tk()
    MoshCamGUI(root)
    root.mainloop()
    return 0
