"""
recorder.py — Raw H.265/H.264 stream recorder for N9 Dashcam Server.

Intercepts frames at write_frame() and pipes them directly to a single
long-running ffmpeg process that segments at 15-minute clock boundaries:

    recordings/YYYYMMDD/video_<phone8>_ch<N>_HHMMSS.mp4

ffmpeg handles the segmentation natively (-f segment -segment_atclocktime 1)
so recording is perfectly continuous — no gap between segments.
Date subdirectories for the next 3 days are pre-created at startup so ffmpeg
can cross the midnight boundary without any strftime_mkdir support.
"""

import asyncio
import datetime as dt
import logging
import time
from pathlib import Path

from hls import StreamManager

log = logging.getLogger("recorder")

SEGMENT_SECONDS = 900   # 15 minutes

_H265_VPS       = b'\x00\x00\x00\x01\x40'
_H265_VPS_SHORT = b'\x00\x00\x01\x40'
_H264_SPS       = b'\x00\x00\x00\x01\x67'
_H264_SPS_SHORT = b'\x00\x00\x01\x67'
_PRE_BUF_MAX    = 512 * 1024   # discard if no keyframe in 512 KB


def _has_keyframe(data: bytes, codec: str) -> bool:
    if codec in ("h265", "hevc"):
        return _H265_VPS in data or _H265_VPS_SHORT in data
    return _H264_SPS in data or _H264_SPS_SHORT in data


class RawChannelRecorder:
    """
    Records one camera channel to segmented MP4 files using a single ffmpeg
    process.  Buffers frames until the first keyframe, then starts ffmpeg and
    feeds all subsequent frames to its stdin.  ffmpeg cuts new files every 15
    minutes at clock boundaries automatically.
    """

    def __init__(self, phone: str, channel: int, recordings_dir: Path, codec: str = "h265"):
        self.phone    = phone
        self.channel  = channel
        self._dir     = recordings_dir
        self._codec   = codec.lower()
        self._proc    = None
        self._started = False
        self._pre_buf = bytearray()
        self._keyframe_confirmed = False
        self._raw_fh          = None   # file handle for the untouched elementary stream
        self._raw_opened_mono = 0.0

    @property
    def is_recording(self) -> bool:
        return self._started and self._proc is not None and self._proc.returncode is None

    async def write(self, frame: bytes):
        if not self._started:
            self._pre_buf.extend(frame)
            if not _has_keyframe(bytes(self._pre_buf), self._codec):
                if len(self._pre_buf) > _PRE_BUF_MAX:
                    self._pre_buf.clear()
                    self._keyframe_confirmed = False
                return
            if not self._keyframe_confirmed:
                # A VPS/SPS marker showing up here doesn't guarantee the
                # keyframe's own slice data wasn't truncated by a connection
                # cutoff mid-transmission — that looks identical from here,
                # and starting from it produces a half-corrupted first frame.
                # Wait for one more frame to arrive before trusting it: if the
                # connection survives long enough to deliver it, the keyframe
                # was real; if not, we never start from a truncated one.
                self._keyframe_confirmed = True
                return
            initial = bytes(self._pre_buf)
            self._pre_buf.clear()
            self._keyframe_confirmed = False
            await self._start_proc(initial)
            return

        if self._proc and self._proc.returncode is None:
            try:
                self._proc.stdin.write(frame)
            except (BrokenPipeError, ConnectionResetError, OSError):
                log.warning("Recorder pipe broken: phone=%s ch=%d — waiting for keyframe",
                            self.phone, self.channel)
                self._started = False
                self._pre_buf.clear()
                self._keyframe_confirmed = False
            self._write_raw(frame)
            if time.monotonic() - self._raw_opened_mono > SEGMENT_SECONDS:
                self._rotate_raw()

    def _raw_pattern_path(self) -> Path:
        today    = dt.date.today()
        base_dir = self._dir / self.phone / today.strftime("%Y%m%d")
        base_dir.mkdir(parents=True, exist_ok=True)
        ext = "265" if self._codec in ("h265", "hevc") else "264"
        ts  = dt.datetime.now().strftime("%H%M%S")
        return base_dir / f"raw_ch{self.channel}_{ts}.{ext}"

    def _write_raw(self, data: bytes):
        # Untouched copy of exactly what arrived over JT1078, saved alongside
        # the re-encoded MP4 — lets a corrupted-looking recording be checked
        # against the original bytes to tell whether the corruption came from
        # the device/connection or from our own decode+re-encode step.
        try:
            if self._raw_fh is None:
                self._raw_fh = open(self._raw_pattern_path(), "wb")
                self._raw_opened_mono = time.monotonic()
            self._raw_fh.write(data)
        except OSError:
            log.warning("Raw file write failed: phone=%s ch=%d", self.phone, self.channel)

    def _rotate_raw(self):
        if self._raw_fh is not None:
            try:
                self._raw_fh.close()
            except Exception:
                pass
            self._raw_fh = None

    async def _start_proc(self, initial_data: bytes):
        # Pre-create  recordings/<phone>/YYYYMMDD/  for today + next 3 days
        today    = dt.date.today()
        base_dir = self._dir / self.phone
        for i in range(4):
            (base_dir / (today + dt.timedelta(days=i)).strftime("%Y%m%d")).mkdir(
                parents=True, exist_ok=True
            )

        pattern = str(base_dir / f"%Y%m%d/video_ch{self.channel}_%H%M%S.mp4")
        fmt     = "hevc" if self._codec in ("h265", "hevc") else "h264"

        cmd = [
            "ffmpeg", "-loglevel", "warning",
            "-fflags", "+genpts+discardcorrupt",
            "-f", fmt, "-r", "25",
            "-i", "pipe:0",
            "-c:v", "libx264", "-crf", "23", "-preset", "fast",
            "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
            "-movflags", "+faststart",
            "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-segment_atclocktime", "1",
            "-segment_format", "mp4",
            "-reset_timestamps", "1",
            "-strftime", "1",
            pattern,
        ]
        log.info("Recording start: phone=%s ch=%d codec=%s → %s",
                 self.phone, self.channel, self._codec, pattern)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._started = True
        asyncio.ensure_future(self._drain_stderr())

        if initial_data:
            self._proc.stdin.write(initial_data)
            self._write_raw(initial_data)

    async def _drain_stderr(self):
        if not (self._proc and self._proc.stderr):
            return
        try:
            async for line in self._proc.stderr:
                txt = line.decode(errors="replace").rstrip()
                if txt:
                    log.debug("[rec %s ch%d] %s", self.phone[-4:], self.channel, txt)
        except Exception:
            pass

    async def stop(self):
        if not self._started:
            return
        self._started = False
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=30)
            except asyncio.TimeoutError:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._rotate_raw()
        log.info("Recording stopped: phone=%s ch=%d", self.phone, self.channel)


class RecordingStreamManager(StreamManager):
    """
    StreamManager that tees every H.265/H.264 frame to a RawChannelRecorder
    in addition to the normal MJPEG live-stream pipeline.
    """

    def __init__(self, phone: str, recordings_dir: Path):
        super().__init__()
        self._phone          = phone
        self._recordings_dir = recordings_dir
        self._raw: dict[int, RawChannelRecorder] = {}

    async def write_frame(self, channel: int, frame: bytes, codec: str = "h265"):
        await super().write_frame(channel, frame, codec)
        if self._phone == "unknown":
            return
        if channel not in self._raw:
            self._raw[channel] = RawChannelRecorder(
                self._phone, channel, self._recordings_dir, codec
            )
        await self._raw[channel].write(frame)

    async def soft_reset(self, channel: int):
        await super().soft_reset(channel)
        # A new JT1078 connection just claimed this channel (main.py evicts the
        # old owner). Confirmed by direct comparison of a raw .265 dump against
        # its re-encoded MP4 (2026-07-07): the raw bytes decode perfectly clean,
        # but the MP4 shows corruption — because the raw recorder's ffmpeg
        # process runs continuously across many independent connections/encoder
        # sessions for the same channel, splicing them into one ongoing decode
        # context. Even well-formed, complete data from a brand new session can
        # produce artifacts when appended mid-stream to an already-running
        # decoder. Finalize the current recorder now so the new connection
        # starts its own fresh ffmpeg process instead of being spliced in.
        rec = self._raw.pop(channel, None)
        if rec is not None:
            await rec.stop()

    async def stop_all(self):
        await super().stop_all()
        for rec in self._raw.values():
            await rec.stop()
        self._raw.clear()

    def recording_status(self) -> list[dict]:
        return [
            {"channel": ch, "recording": rec.is_recording, "codec": rec._codec}
            for ch, rec in self._raw.items()
        ]


def patch_get_device_streams(recordings_dir: Path):
    """
    Monkey-patch main.get_device_streams to create RecordingStreamManager
    instances instead of plain StreamManager.
    """
    import main as _main

    def _patched(phone: str):
        if phone not in _main.device_streams:
            _main.device_streams[phone] = RecordingStreamManager(phone, recordings_dir)
        return _main.device_streams[phone]

    _main.get_device_streams = _patched
    log.info("Patched get_device_streams → RecordingStreamManager (dir=%s)", recordings_dir)
    return _patched
