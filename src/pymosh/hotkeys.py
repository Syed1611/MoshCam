"""Customizable global hotkeys backed by native Windows RegisterHotKey.

Why RegisterHotKey instead of pynput low-level hooks on Windows?
- Works globally across Discord, Chrome, OBS, games, etc. with ZERO Admin rights.
- Immune to CapsLock, NumLock, and Ctrl+Alt -> AltGr/control-char bugs.
- Supports MOD_NOREPEAT so holding a key never rapid-toggles effects.
- Reports conflicts cleanly if another app already reserved a chord.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
import sys
import threading

logger = logging.getLogger(__name__)


DEFAULT_HOTKEYS: dict[str, str] = {
    "stretch": "F6",
    "glide": "F7",
    "break": "F8",
    "clean": "F9",
    "bypass": "F10",
    "mirror": "Ctrl+Shift+M",
    "stretch_down": "Ctrl+Shift+[",
    "stretch_up": "Ctrl+Shift+]",
    "stop": "Ctrl+Shift+Q",
}

ACTION_LABELS: dict[str, str] = {
    "stretch": "Stretch (toggle)",
    "glide": "Glide (toggle)",
    "break": "Break (toggle)",
    "clean": "Clean I-frame",
    "bypass": "Bypass raw cam",
    "mirror": "Mirror camera",
    "stretch_down": "Stretch -1",
    "stretch_up": "Stretch +1",
    "stop": "Stop camera",
}

# Win32 RegisterHotKey modifier flags
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

_SPECIAL_VKS: dict[str, int] = {
    "SPACE": 0x20,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "ESC": 0x1B,
    "ESCAPE": 0x1B,
    "BACKSPACE": 0x08,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "HOME": 0x24,
    "END": 0x23,
    "PGUP": 0x21,
    "PRIOR": 0x21,
    "PGDN": 0x22,
    "NEXT": 0x22,
    "UP": 0x26,
    "DOWN": 0x28,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "PAUSE": 0x13,
    "[": 0xDB,
    "BRACKETLEFT": 0xDB,
    "]": 0xDD,
    "BRACKETRIGHT": 0xDD,
    "-": 0xBD,
    "MINUS": 0xBD,
    "=": 0xBB,
    "EQUAL": 0xBB,
    ";": 0xBA,
    "SEMICOLON": 0xBA,
    "'": 0xDE,
    "APOSTROPHE": 0xDE,
    ",": 0xBC,
    "COMMA": 0xBC,
    ".": 0xBE,
    "PERIOD": 0xBE,
    "/": 0xBF,
    "SLASH": 0xBF,
    "\\": 0xDC,
    "BACKSLASH": 0xDC,
    "`": 0xC0,
    "GRAVE": 0xC0,
}

# Add F1..F24
for _n in range(1, 25):
    _SPECIAL_VKS[f"F{_n}"] = 0x6F + _n

# Add Numpad keys (VK_NUMPAD0..VK_NUMPAD9 and operators)
for _n in range(10):
    _SPECIAL_VKS[f"NUM{_n}"] = 0x60 + _n
    _SPECIAL_VKS[f"NUMPAD{_n}"] = 0x60 + _n
_SPECIAL_VKS.update(
    {
        "NUM*": 0x6A,
        "NUMMUL": 0x6A,
        "NUMADD": 0x6B,
        "NUMPLUS": 0x6B,
        "NUM-": 0x6D,
        "NUMSUB": 0x6D,
        "NUM.": 0x6E,
        "NUMDEC": 0x6E,
        "NUM/": 0x6F,
        "NUMDIV": 0x6F,
    }
)

_NUMPAD_KEYCODE_NAMES: dict[int, str] = {
    **{0x60 + n: f"Num{n}" for n in range(10)},
    0x6A: "Num*",
    0x6B: "NumAdd",
    0x6D: "Num-",
    0x6E: "Num.",
    0x6F: "Num/",
}


_MOD_ALIASES: dict[str, int] = {
    "CTRL": MOD_CONTROL,
    "CONTROL": MOD_CONTROL,
    "CONTROL_L": MOD_CONTROL,
    "CONTROL_R": MOD_CONTROL,
    "ALT": MOD_ALT,
    "ALT_L": MOD_ALT,
    "ALT_R": MOD_ALT,
    "SHIFT": MOD_SHIFT,
    "SHIFT_L": MOD_SHIFT,
    "SHIFT_R": MOD_SHIFT,
    "WIN": MOD_WIN,
    "SUPER": MOD_WIN,
    "META": MOD_WIN,
}


def merge_hotkeys(custom: dict[str, str] | None) -> dict[str, str]:
    """Return full action -> hotkey mapping merged on top of DEFAULT_HOTKEYS."""
    merged = dict(DEFAULT_HOTKEYS)
    if custom:
        for action, combo in custom.items():
            if action in merged:
                merged[action] = str(combo).strip()
    return merged


def parse_hotkey(combo: str) -> tuple[int, int] | None:
    """Parse 'Ctrl+Alt+S' or 'F6' into (win32_mods, win32_vk). Empty -> None."""
    text = combo.strip()
    if not text:
        return None

    # Handle literal '+' key carefully (e.g. 'Ctrl++')
    raw_parts = text.split("+")
    parts = [p.strip() for p in raw_parts if p.strip()]
    if text.endswith("+") and (not raw_parts[-1].strip()):
        parts.append("+")

    mods = 0
    key_token: str | None = None
    for part in parts:
        upper = part.upper()
        if upper in _MOD_ALIASES:
            mods |= _MOD_ALIASES[upper]
        elif key_token is None:
            key_token = part
        else:
            raise ValueError(f"Multiple main keys in hotkey {combo!r}.")

    if key_token is None:
        raise ValueError(f"No main key specified in hotkey {combo!r}.")

    upper_key = key_token.upper()
    if upper_key in _SPECIAL_VKS:
        vk = _SPECIAL_VKS[upper_key]
    elif upper_key == "+" or upper_key == "PLUS":
        vk = 0xBB
    elif len(upper_key) == 1 and ("A" <= upper_key <= "Z" or "0" <= upper_key <= "9"):
        vk = ord(upper_key)
    else:
        raise ValueError(f"Unsupported key {key_token!r} in hotkey {combo!r}.")

    return mods, vk


def format_hotkey_from_tk(event) -> str | None:
    """Convert a Tkinter KeyPress event into a canonical hotkey string."""
    keysym = str(event.keysym)
    if keysym.upper() in _MOD_ALIASES or keysym.upper() in ("NUM_LOCK", "CAPS_LOCK", "SCROLL_LOCK"):
        return None  # Ignore bare modifier and lock keys

    state = int(event.state)
    mods: list[str] = []
    if state & 0x0004:
        mods.append("Ctrl")
    # On Windows Tkinter, 0x0008 is NumLock (NOT Alt!). Real Alt is 0x20000.
    alt_mask = 0x20000 if sys.platform == "win32" else (0x20000 | 0x0008)
    if state & alt_mask:
        mods.append("Alt")
    if state & 0x0001:
        mods.append("Shift")

    keycode = int(getattr(event, "keycode", 0) or 0)
    if sys.platform == "win32" and keycode in _NUMPAD_KEYCODE_NAMES:
        key_name = _NUMPAD_KEYCODE_NAMES[keycode]
    else:
        sym_map = {
            "bracketleft": "[",
            "bracketright": "]",
            "minus": "-",
            "equal": "=",
            "plus": "=",
            "comma": ",",
            "period": ".",
            "slash": "/",
            "backslash": "\\",
            "semicolon": ";",
            "apostrophe": "'",
            "grave": "`",
            "space": "Space",
            "Return": "Enter",
            "BackSpace": "Backspace",
            "Escape": "Esc",
            "Prior": "PgUp",
            "Next": "PgDn",
            **{f"kp_{n}": f"Num{n}" for n in range(10)},
            "kp_multiply": "Num*",
            "kp_add": "NumAdd",
            "kp_subtract": "Num-",
            "kp_decimal": "Num.",
            "kp_divide": "Num/",
        }
        key_name = sym_map.get(
            keysym,
            sym_map.get(keysym.lower(), keysym.upper() if len(keysym) == 1 else keysym),
        )
        if key_name.startswith("F") and key_name[1:].isdigit():
            key_name = key_name.upper()

    candidate = "+".join([*mods, key_name])
    # Validate right away so unsupported keys can't be saved.
    parse_hotkey(candidate)
    return candidate


class GlobalHotkeyListener:
    """Dedicated Win32 RegisterHotKey message-loop thread."""

    def __init__(
        self,
        action_bindings: dict[str, str],
        callbacks: dict[str, Callable[[], None]],
    ) -> None:
        self._action_bindings = dict(action_bindings)
        self._callbacks = dict(callbacks)
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._ready = threading.Event()
        self.failed: list[str] = []
        self.registered_count = 0

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        self.stop()
        self.failed = []
        self.registered_count = 0
        self._ready.clear()

        if sys.platform != "win32":
            logger.warning("Global RegisterHotKey is Windows-only; using window keys.")
            return False

        self._thread = threading.Thread(target=self._win32_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self.registered_count > 0

    def _win32_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()

        id_to_action: dict[int, str] = {}
        next_id = 1
        for action, combo in self._action_bindings.items():
            if action not in self._callbacks:
                continue
            try:
                parsed = parse_hotkey(combo)
            except ValueError as exc:
                self.failed.append(f"{action} ({combo}): {exc}")
                continue
            if parsed is None:
                continue
            mods, vk = parsed
            if user32.RegisterHotKey(None, next_id, mods | MOD_NOREPEAT, vk):
                id_to_action[next_id] = action
                next_id += 1
            else:
                self.failed.append(f"{combo} ({action})")

        self.registered_count = len(id_to_action)
        if self.failed:
            logger.warning("Could not register global hotkeys: %s", ", ".join(self.failed))
        self._ready.set()

        if not id_to_action:
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    action = id_to_action.get(int(msg.wParam))
                    if action is not None:
                        cb = self._callbacks.get(action)
                        if cb is not None:
                            try:
                                cb()
                            except Exception as exc:
                                logger.error("Hotkey %s callback error: %s", action, exc)
        finally:
            for hk_id in id_to_action:
                user32.UnregisterHotKey(None, hk_id)
            self._thread_id = None

    def stop(self) -> None:
        thread = self._thread
        tid = self._thread_id
        if thread is not None and thread.is_alive():
            if sys.platform == "win32" and tid is not None:
                import ctypes

                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            thread.join(timeout=1.5)
        self._thread = None
        self._thread_id = None
