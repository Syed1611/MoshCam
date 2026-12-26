"""Minimal telemetry HUD rendered only on the local preview window (ROI-optimized)."""

from __future__ import annotations

from collections import deque

import cv2
import numpy as np

from .engine import FrameResult


# BGR palette (sleek dark UI)
_BG = (16, 18, 22)
_TEXT = (238, 241, 244)
_MUTED = (145, 152, 165)
_LIVE = (100, 220, 120)
_STRETCH = (255, 195, 50)
_GLIDE = (225, 95, 255)
_BREAK = (70, 120, 255)
_BYPASS = (175, 175, 175)
_KEYFRAME = (60, 190, 255)


def _blend_rect(
    canvas: np.ndarray,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    color_bgr: tuple[int, int, int],
    alpha: float,
) -> None:
    """Alpha-blend a dark rectangle strictly inside its ROI (avoids full-frame copy)."""
    h, w = canvas.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return
    roi = canvas[y1:y2, x1:x2]
    fill = np.empty_like(roi)
    fill[:] = color_bgr
    cv2.addWeighted(fill, alpha, roi, 1.0 - alpha, 0, dst=roi)


def _draw_pill(
    canvas: np.ndarray,
    text: str,
    x: int,
    y: int,
    accent_bgr: tuple[int, int, int],
) -> int:
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = 0.52
    thickness = 1
    (tw, th), _ = cv2.getTextSize(text, font, scale, thickness)
    pad_x, pad_y = 10, 6
    w = tw + pad_x * 2 + 12
    h = th + pad_y * 2

    _blend_rect(canvas, x, y, x + w, y + h, _BG, 0.78)
    cv2.rectangle(canvas, (x, y), (x + w, y + h), accent_bgr, 1, cv2.LINE_AA)
    cv2.circle(canvas, (x + pad_x, y + h // 2), 4, accent_bgr, -1, cv2.LINE_AA)
    cv2.putText(
        canvas,
        text,
        (x + pad_x + 10, y + h - pad_y),
        font,
        scale,
        _TEXT,
        thickness,
        cv2.LINE_AA,
    )
    return w


class PreviewHUD:
    """Draws private alignment guide, mode badges, and packet-size sparkline."""

    def __init__(self, history_len: int = 64) -> None:
        self._packet_history: deque[tuple[int, str]] = deque(maxlen=history_len)

    def render(
        self,
        result: FrameResult,
        fps: float,
        show_break_ghost: bool = True,
        backend_label: str = "NONE",
        hotkey_labels: dict[str, str] | None = None,
    ) -> np.ndarray:
        frame = result.frame_bgr.copy()
        state = result.state
        stats = result.stats
        h, w = frame.shape[:2]

        self._packet_history.append((stats.packet_bytes, stats.packet_type))

        # Private framing overlay ONLY in local preview (never leaked to Discord!).
        if state.break_active and show_break_ghost:
            cv2.addWeighted(result.raw_bgr, 0.45, frame, 0.55, 0, frame)
            msg = "BREAK GHOST (HIDDEN FROM CALL)"
            (mw, _), _ = cv2.getTextSize(msg, cv2.FONT_HERSHEY_SIMPLEX, 0.55, 1)
            cv2.putText(
                frame,
                msg,
                ((w - mw) // 2, 34),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                _BREAK,
                2,
                cv2.LINE_AA,
            )

        # Top-left status pills
        px, py = 14, 14
        if state.bypass:
            _draw_pill(frame, "BYPASS", px, py, _BYPASS)
        elif not (state.stretch or state.glide or state.break_active):
            _draw_pill(frame, "LIVE", px, py, _LIVE)
        else:
            if state.stretch:
                px += _draw_pill(frame, f"STRETCH x{state.stretch_factor}", px, py, _STRETCH) + 8
            if state.glide:
                px += _draw_pill(frame, "GLIDE", px, py, _GLIDE) + 8
            if state.break_active:
                _draw_pill(frame, "BREAK", px, py, _BREAK)

        # Top-right compact telemetry card (ROI blend — no full-frame copy!)
        card_w, card_h = 262, 74
        cx, cy = w - card_w - 14, 14
        _blend_rect(frame, cx, cy, cx + card_w, cy + card_h, _BG, 0.78)
        cv2.rectangle(frame, (cx, cy), (cx + card_w, cy + card_h), (65, 72, 84), 1)

        pkt_kb = stats.packet_bytes / 1024.0
        pkt_color = _KEYFRAME if stats.packet_type == "I" else _TEXT
        if stats.packet_type == "REPLAY":
            pkt_color = _GLIDE
        elif stats.packet_type == "DROP":
            pkt_color = _BREAK

        font = cv2.FONT_HERSHEY_SIMPLEX
        cv2.putText(
            frame,
            f"{w}x{h} | {fps:4.1f} FPS | {stats.latency_ms:4.1f} ms",
            (cx + 10, cy + 22),
            font,
            0.41,
            _TEXT,
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            frame,
            f"PKT {stats.packet_type:<6} {pkt_kb:5.1f} KB  [{backend_label[:9]}]",
            (cx + 10, cy + 44),
            font,
            0.41,
            pkt_color,
            1,
            cv2.LINE_AA,
        )
        cv2.putText(
            frame,
            f"REPLAY {stats.packets_replayed}  DROP {stats.packets_dropped}  ERR {stats.decode_errors}",
            (cx + 10, cy + 64),
            font,
            0.39,
            _MUTED,
            1,
            cv2.LINE_AA,
        )

        # Bottom bar (ROI blend — no full-frame copy!)
        bar_h = 44
        by = h - bar_h
        _blend_rect(frame, 0, by, w, h, _BG, 0.75)

        sw = min(200, w // 3)
        sx0 = w - sw - 14
        max_bytes = max((b for b, _ in self._packet_history), default=1) or 1
        step = sw / max(len(self._packet_history), 1)
        for i, (size, ptype) in enumerate(self._packet_history):
            bh = max(2, int((size / max_bytes) * (bar_h - 14)))
            bx = int(sx0 + i * step)
            color = _STRETCH
            if ptype == "I":
                color = _KEYFRAME
            elif ptype == "REPLAY":
                color = _GLIDE
            elif ptype == "DROP":
                color = _BREAK
            elif ptype == "RAW":
                color = _BYPASS
            cv2.line(frame, (bx, h - 7), (bx, h - 7 - bh), color, 2)

        hk = hotkey_labels or {}
        hint = (
            f"[{hk.get('stretch', 'F6')}] Stretch  "
            f"[{hk.get('glide', 'F7')}] Glide  "
            f"[{hk.get('break', 'F8')}] Break  "
            f"[{hk.get('clean', 'F9')}] Clean  "
            f"[{hk.get('bypass', 'F10')}] Bypass  "
            f"[{hk.get('stop', 'Ctrl+Shift+Q')}] Stop"
        )
        cv2.putText(
            frame,
            hint,
            (14, h - 16),
            font,
            0.39,
            _TEXT,
            1,
            cv2.LINE_AA,
        )
        credit = "Inspired by Supermosh (Nino Filiu)"
        (cw, _), _ = cv2.getTextSize(credit, font, 0.36, 1)
        cv2.putText(
            frame,
            credit,
            (w - cw - 14, by - 8),
            font,
            0.36,
            _MUTED,
            1,
            cv2.LINE_AA,
        )
        return frame
