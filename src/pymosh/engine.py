"""Real-time H.264 bitstream datamoshing engine backed by PyAV (libavcodec).

Matches Supermosh Live's core codec mechanics in pure Python:

- Frames are encoded as constrained-baseline H.264 with zero B-frames, 1
  reference frame, disabled scenecut, and GOP=100000 so only explicit Clean
  (or initial startup / Bypass resume) emits an I-frame.
- **Stretch**: replays each incoming P-frame packet ``stretch_factor`` times
  into the decoder, compounding motion vectors into melting smears.
- **Glide**: freezes on the most recent P-frame packet and repeatedly decodes
  copies of it, producing continuous motion-vector drift (classic Bloom).
- **Break**: keeps advancing the *encoder* reference picture while dropping
  packets before the *decoder*, creating a true stale-reference datamosh cut
  the moment Break is released. New movement naturally overwrites pixels via
  P-frames until you trigger Clean.
- **Clean**: forces an explicit I-frame (``PictureType.I``) to restore the
  decoder's reference state immediately.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import threading
import time

import av
from av.error import FFmpegError
from av.video.frame import PictureType
import numpy as np


@dataclass(slots=True)
class MoshState:
    """Thread-safe snapshot of active datamosh controls."""

    stretch: bool = False
    glide: bool = False
    break_active: bool = False
    bypass: bool = False
    clean_pending: bool = False
    stretch_factor: int = 4

    def label(self) -> str:
        if self.bypass:
            return "BYPASS"
        active: list[str] = []
        if self.break_active:
            active.append("BREAK")
        if self.glide:
            active.append("GLIDE")
        if self.stretch:
            active.append(f"STRETCH x{self.stretch_factor}")
        return " + ".join(active) if active else "LIVE"


@dataclass(slots=True)
class PacketStats:
    """Telemetry for a single processed frame."""

    frame_index: int
    packet_type: str  # "I", "P", "REPLAY", "DROP", "RAW"
    packet_bytes: int
    latency_ms: float
    packets_decoded: int
    packets_replayed: int
    packets_dropped: int
    decode_errors: int


@dataclass(slots=True)
class FrameResult:
    """Clean glitched frame plus telemetry snapshot."""

    frame_bgr: np.ndarray
    raw_bgr: np.ndarray
    state: MoshState
    stats: PacketStats


class DatamoshEngine:
    """Stateful single-stream real-time H.264 datamoshing engine."""

    def __init__(
        self,
        width: int = 1280,
        height: int = 720,
        fps: int = 30,
        crf: int = 26,
        stretch_factor: int = 4,
    ) -> None:
        if width % 2 != 0 or height % 2 != 0:
            raise ValueError(f"Dimensions must be even for yuv420p (got {width}x{height}).")
        self.width = width
        self.height = height
        self.fps = fps
        self.crf = crf

        self._lock = threading.RLock()
        self._state = MoshState(stretch_factor=max(2, min(12, stretch_factor)))

        self._encoder: av.VideoCodecContext | None = None
        self._decoder: av.VideoCodecContext | None = None
        self._pts = 0
        self._frame_index = 0
        self._last_p_packet: bytes | None = None
        self._last_output_bgr: np.ndarray | None = None
        self._need_keyframe = True

        self._packets_replayed = 0
        self._packets_dropped = 0
        self._decode_errors = 0

        self._init_codecs()

    def _init_codecs(self) -> None:
        self._close_codecs()

        encoder = av.CodecContext.create("libx264", "w")
        encoder.width = self.width
        encoder.height = self.height
        encoder.pix_fmt = "yuv420p"
        encoder.time_base = Fraction(1, self.fps)
        encoder.framerate = Fraction(self.fps, 1)
        encoder.max_b_frames = 0
        encoder.gop_size = 100000
        encoder.thread_count = 1
        encoder.options = {
            "profile": "baseline",
            "preset": "ultrafast",
            "tune": "zerolatency",
            "crf": str(self.crf),
            "x264-params": (
                "bframes=0:ref=1:scenecut=0:keyint=100000:min-keyint=100000:"
                "open-gop=0:repeat-headers=1:sliced-threads=0"
            ),
        }
        encoder.open()

        decoder = av.CodecContext.create("h264", "r")
        if encoder.extradata:
            decoder.extradata = encoder.extradata
        decoder.thread_count = 1
        decoder.options = {"flags": "low_delay"}
        decoder.open()

        self._encoder = encoder
        self._decoder = decoder
        self._pts = 0
        self._last_p_packet = None
        self._need_keyframe = True

    def _close_codecs(self) -> None:
        for ctx in (self._encoder, self._decoder):
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
        self._encoder = None
        self._decoder = None

    def close(self) -> None:
        """Release underlying FFmpeg/libavcodec contexts."""
        with self._lock:
            self._close_codecs()

    def __enter__(self) -> DatamoshEngine:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Thread-safe control methods (called from preview UI or hotkeys)
    # ------------------------------------------------------------------

    @property
    def state(self) -> MoshState:
        with self._lock:
            return MoshState(
                stretch=self._state.stretch,
                glide=self._state.glide,
                break_active=self._state.break_active,
                bypass=self._state.bypass,
                clean_pending=self._state.clean_pending,
                stretch_factor=self._state.stretch_factor,
            )

    def toggle_stretch(self) -> bool:
        with self._lock:
            self._state.bypass = False
            self._state.stretch = not self._state.stretch
            return self._state.stretch

    def set_stretch(self, enabled: bool) -> None:
        with self._lock:
            self._state.stretch = bool(enabled)

    def adjust_stretch_factor(self, delta: int) -> int:
        with self._lock:
            updated = max(2, min(12, self._state.stretch_factor + delta))
            self._state.stretch_factor = updated
            return updated

    def set_stretch_factor(self, factor: int) -> int:
        with self._lock:
            updated = max(2, min(12, int(factor)))
            self._state.stretch_factor = updated
            return updated

    def toggle_glide(self) -> bool:
        with self._lock:
            self._state.bypass = False
            self._state.glide = not self._state.glide
            return self._state.glide

    def set_glide(self, enabled: bool) -> None:
        with self._lock:
            self._state.glide = bool(enabled)

    def toggle_break(self) -> bool:
        with self._lock:
            self._state.bypass = False
            self._state.break_active = not self._state.break_active
            return self._state.break_active

    def set_break(self, enabled: bool) -> None:
        with self._lock:
            self._state.break_active = bool(enabled)

    def trigger_clean(self) -> None:
        """Queue an explicit I-frame and clear active glitch toggles."""
        with self._lock:
            self._state.stretch = False
            self._state.glide = False
            self._state.break_active = False
            self._state.clean_pending = True

    def toggle_bypass(self) -> bool:
        with self._lock:
            self._state.bypass = not self._state.bypass
            if not self._state.bypass:
                self._need_keyframe = True
            return self._state.bypass

    def reset(self) -> None:
        """Re-initialize encoder/decoder and clear accumulated state."""
        with self._lock:
            self._state.stretch = False
            self._state.glide = False
            self._state.break_active = False
            self._state.clean_pending = False
            self._last_output_bgr = None
            self._init_codecs()

    # ------------------------------------------------------------------
    # Codec pipeline
    # ------------------------------------------------------------------

    def _decode_bytes(self, payload: bytes) -> np.ndarray | None:
        assert self._decoder is not None
        pkt = av.Packet(payload)
        try:
            decoded_frames = self._decoder.decode(pkt)
        except (av.InvalidDataError, FFmpegError):
            self._decode_errors += 1
            return None

        if not decoded_frames:
            return None
        return decoded_frames[-1].to_ndarray(format="bgr24")

    def process(self, frame_bgr: np.ndarray) -> FrameResult:
        """Encode, optionally datamosh, and decode a single BGR frame."""
        t0 = time.perf_counter()

        if frame_bgr.ndim != 3 or frame_bgr.shape[2] != 3:
            raise ValueError(f"Expected HxWx3 BGR frame, got shape {frame_bgr.shape}.")
        if frame_bgr.shape[1] != self.width or frame_bgr.shape[0] != self.height:
            raise ValueError(
                f"Expected frame size {self.width}x{self.height}, "
                f"got {frame_bgr.shape[1]}x{frame_bgr.shape[0]}."
            )
        if frame_bgr.dtype != np.uint8:
            frame_bgr = frame_bgr.astype(np.uint8, copy=False)

        raw_bgr = np.ascontiguousarray(frame_bgr)

        with self._lock:
            self._frame_index += 1
            frame_idx = self._frame_index
            state = self.state

            if state.bypass:
                self._last_output_bgr = raw_bgr
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return FrameResult(
                    frame_bgr=raw_bgr,
                    raw_bgr=raw_bgr,
                    state=state,
                    stats=PacketStats(
                        frame_index=frame_idx,
                        packet_type="RAW",
                        packet_bytes=0,
                        latency_ms=latency_ms,
                        packets_decoded=0,
                        packets_replayed=self._packets_replayed,
                        packets_dropped=self._packets_dropped,
                        decode_errors=self._decode_errors,
                    ),
                )

            assert self._encoder is not None

            vframe = av.VideoFrame.from_ndarray(raw_bgr, format="bgr24")
            vframe.pts = self._pts
            vframe.time_base = Fraction(1, self.fps)
            self._pts += 1

            force_keyframe = self._need_keyframe or self._state.clean_pending
            if force_keyframe:
                vframe.pict_type = PictureType.I
                self._need_keyframe = False
                self._state.clean_pending = False
            else:
                vframe.pict_type = PictureType.P

            encoded_packets = self._encoder.encode(vframe)
            state = self.state

            packet_type = "DROP"
            packet_bytes = 0
            packets_decoded = 0
            output_bgr = self._last_output_bgr

            has_bootstrap_frame = output_bgr is not None

            if state.break_active and has_bootstrap_frame and not force_keyframe:
                self._packets_dropped += len(encoded_packets) or 1
                packet_bytes = sum(len(bytes(p)) for p in encoded_packets)
                packet_type = "DROP"
            elif (
                state.glide
                and has_bootstrap_frame
                and self._last_p_packet is not None
                and not force_keyframe
            ):
                replay_payload = self._last_p_packet
                packet_bytes = len(replay_payload)
                packet_type = "REPLAY"
                decoded = self._decode_bytes(replay_payload)
                packets_decoded += 1
                self._packets_replayed += 1
                if decoded is not None:
                    output_bgr = decoded
            else:
                for pkt in encoded_packets:
                    payload = bytes(pkt)
                    packet_bytes += len(payload)
                    is_key = bool(pkt.is_keyframe)

                    if is_key:
                        packet_type = "I"
                        self._last_p_packet = None
                        repeat_count = 1
                    else:
                        packet_type = "P"
                        self._last_p_packet = payload
                        repeat_count = state.stretch_factor if state.stretch else 1

                    for i in range(repeat_count):
                        decoded = self._decode_bytes(payload)
                        packets_decoded += 1
                        if i > 0:
                            self._packets_replayed += 1
                        if decoded is not None:
                            output_bgr = decoded

            if output_bgr is None:
                output_bgr = raw_bgr
            self._last_output_bgr = output_bgr

            latency_ms = (time.perf_counter() - t0) * 1000.0
            return FrameResult(
                frame_bgr=output_bgr,
                raw_bgr=raw_bgr,
                state=state,
                stats=PacketStats(
                    frame_index=frame_idx,
                    packet_type=packet_type,
                    packet_bytes=packet_bytes,
                    latency_ms=latency_ms,
                    packets_decoded=packets_decoded,
                    packets_replayed=self._packets_replayed,
                    packets_dropped=self._packets_dropped,
                    decode_errors=self._decode_errors,
                ),
            )
