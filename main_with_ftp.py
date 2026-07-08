"""
main_with_ftp.py — N9 Dashcam Server with FTP file retrieval from DVR SD cards.

Extends main.py via subclassing. Does NOT modify main.py.

Startup command:
  python3 main_with_ftp.py --808-port 10000 --server-ip 34.14.175.79
      --1078-port 10001 --http-port 10002

New capabilities over main.py:
  • asyncio FTP server (port 10003) receives files uploaded by the DVR
  • 0x9205 / 0x1205  Query recording list from SD card
  • 0x9206 / 0x1206  Trigger file upload (DVR connects to our FTP server)
  • 0x9207           Pause / resume / cancel an in-progress upload
  • 0xB050 / 0xB051  ULV JSON parameter set/get — configure DVR remotely

HTTP API (all original routes preserved, new ones added):
  GET  /api/recordings               — list files received by our FTP server
  GET  /api/files?phone=&channel=&start=&end=
                                     — send 0x9205, wait up to 30 s for 0x1205
  POST /api/fetch   {phone,channel,start,end}
                                     — send 0x9206, DVR uploads matching files
  GET  /api/status[?serial=N]        — check upload progress
  POST /api/cancel  {phone,serial}   — send 0x9207 to cancel an upload
  POST /api/configure {phone,params} — send 0xB050 to push JSON config to DVR

═══════════════════════════════════════════════════════════════════════════════
CONNECTED DEVICES
═══════════════════════════════════════════════════════════════════════════════

KN6204  phone=01000000000001234567  IP=106.222.242.58
  4-channel dashcam; channels 1-4; model string "081899KN6204"

N5      phone=01000000000885560000  IP=106.222.243.86
  3-channel dashcam; channels 1-3; model string "081899N5"
  Plate field carries secondary ID "088556000002" (used as device key for
  register-loop detection).

═══════════════════════════════════════════════════════════════════════════════
FTP SERVER
═══════════════════════════════════════════════════════════════════════════════

Address   : 34.14.175.79:10003  (embedded in every 0x9206 and B050 NetFtp SET)
Credentials: user=dvr  password=dvr123
PASV range : 10004-10010  (device opens a data connection in this range)
Storage    : recordings/Upload/<phone>/<filename>.ts

The server is a minimal asyncio implementation in ftp_server.py.  It supports
only the commands the DVR firmware requires: USER, PASS, SYST, TYPE, PASV,
STOR, QUIT.  Standard FTP clients (FileZilla, lftp) will NOT work because LIST
and RETR are not implemented.

Upload flow:
  1. Device opens control connection to 34.14.175.79:10003
  2. Server sends 220 banner
  3. Device sends USER dvr / PASS dvr123
  4. Device sends PASV — server opens a random port in 10004-10010
  5. Device opens data connection to that PASV port
  6. Device sends STOR <filename>.ts — server writes to recordings/Upload/<phone>/
  7. Device closes data connection; server closes PASV listener
  8. Repeat for each file in the upload job

FTP probe pattern (normal):
  Between actual uploads the device frequently opens a TCP connection, receives
  the 220 banner, and immediately disconnects without sending any commands.
  This is the device probing whether the FTP server is reachable before
  deciding whether to retry a queued upload.  It is normal; it does not
  indicate a problem.

File format received:
  Devices convert .265 (raw H.265 ES) to .ts (MPEG-2 Transport Stream) before
  upload.  The .ts wrapper means received files play in VLC, ffmpeg, etc.
  Staged in PROS_Video/ftp_tmp/ on the SD card before upload begins.
  Received filename: U{YYYYMMDD}_{HHMMSS}_CH{01-04}_{seq}.ts

═══════════════════════════════════════════════════════════════════════════════
SD CARD LAYOUT  (verified 2026-06-23, both devices, Windows Explorer)
═══════════════════════════════════════════════════════════════════════════════

SD card is mounted at /mnt/sd/sd0/ on the device.  On Windows the card shows:

  PROS_Video/
    YYYY-MM-DD/                 — one folder per recording day
      U{YYYYMMDD}-{HHMMSS}{fps}N{CCCC}.265   — raw H.265 video clips
      RecFile.in                              — recording index (binary, 48-byte
                                                entries, magic "2ILU")
    ftp_tmp/                    — staging area; .265 converted to .ts here
                                  before upload; files deleted after upload
  PROS_Vehicle/
    YYYY-MM-DD/
      gps_position.dat          — GPS track log
      driver_driving.dat        — driving behaviour events
  PROS_Log/
    YYYY-MM-DD/
      YYYYMMDD-Normal.log       — firmware diagnostic log
  PROS_Reissue/
    YYYY-MM-DD/
      *.ref / *.ref.add         — device-side FTP retry queue entries
  PROS_Picture/
    Timing/YYYY-MM-DD/
      E{lon}_N{lat}_timestamp.jpeg  — periodic GPS-stamped JPEG snapshots

Video filename format:
  U{YYYYMMDD}-{HHMMSS}{fps_tag}N{CCCC}.265
  Example: U20260623-115033 19 N0200.265

  fps_tag  16 = CH1 (front camera, main stream)
           19 = CH2 / CH3 / CH4
  CCCC     0100=CH1  0200=CH2  0300=CH3  0400=CH4

  Clips are 5-minute segments (rolling loop overwrites oldest).
  Typical sizes: CH1 ~63 MB, CH2/CH3 ~123 MB, CH4 ~8 MB (sub-stream).
  Timestamps in the filename are in IST (UTC+5:30); the device RTC is
  IST-aligned even when GPS fix is absent.

RecFile.in index:
  Binary file in each date folder, 48 bytes per entry, magic header "2ILU".
  This is the only authoritative recording list.  It is NOT accessible via
  0x9205 (the protocol command times out on both devices).  The index can
  only be read by physically removing the SD card.

═══════════════════════════════════════════════════════════════════════════════
JT808/JT1078 CONNECTION BEHAVIOUR — WHAT IS WORKING
═══════════════════════════════════════════════════════════════════════════════

JT808 authentication:
  Both devices follow: 0x6401 pre-register → 0x0100 Register → 0x0102 Auth.
  The server detects KN6204 vs N5 by model string in 0x0100 and dispatches
  to the appropriate burst handler.

Auth burst (sent as one TCP write immediately after 0x0102):
  KN6204: auth_resp + B050 GET×5 + B050 NetFtp SET + 4×0x9101 + 0x9205 + 0x9206
  N5:     auth_resp + 3×0x9101 + B050 GET×5 + B050 NetFtp SET + 0x9205 + 0x9206

JT1078 live streaming (WORKING):
  All channels stream reliably.  KN6204 sends 4 channels; N5 sends 3 channels.
  The MJPEG streamer (streamer.py) transcodes the H.265 stream to MJPEG for
  the browser.  Channels appear in the live-view UI at /stream/<phone>/<ch>.

B050 NetFtp SET (WORKING — triggers automatic upload from device queue):
  Sent on every auth.  Tells the device the FTP server address, credentials,
  and upload mode (VisitType=0 = device pushes to our server in passive mode).
  When the device receives this command it starts uploading files from its
  own internal FTP queue to our server.  This is the primary upload mechanism.

═══════════════════════════════════════════════════════════════════════════════
JT808/JT1078 CONNECTION BEHAVIOUR — WHAT IS NOT WORKING / KNOWN ISSUES
═══════════════════════════════════════════════════════════════════════════════

DEVICE DISCONNECTS FREQUENTLY:
  Both devices drop the JT808 TCP connection every 20-90 seconds.  After each
  drop they immediately reconnect (0x6401 → 0x0100 → 0x0102 → burst).  The
  cause appears to be firmware behaviour triggered by the burst commands
  (especially B050 NetFtp SET which may cause a partial reboot/reconfigure
  cycle).  KN6204 connections last ~25 seconds; N5 ~15 seconds.  The
  _9206_INTERVAL (600 s) rate-limit prevents the 0x9206 from being sent on
  every reconnect.  JT1078 streams reconnect independently and are not
  significantly impacted.

KN6204 register loop after first burst:
  After the initial auth+burst, KN6204 enters a register loop: it repeatedly
  sends 0x0100 Register (every ~12 seconds on the same connection) without
  ever sending 0x0102 Auth.  The server issues a new auth code on each attempt
  but the device never proceeds.  Root cause: the burst triggers FTP queue
  processing and stream requests simultaneously; the device gets stuck between
  states.  Workaround: the first connection after each server start does
  complete auth; subsequent connections loop until the device's internal timer
  resets (typically after a full power cycle or ~5 minutes of inactivity).

N5 register loop — FIXED:
  N5 would loop on 0x0100 Register indefinitely in "persistent mode" (triggered
  by the proprietary 0x6401 ACK).  Fixed by detecting the loop after
  _REGISTER_LOOP_THRESHOLD consecutive 0x6401 retries and permanently switching
  that device to brief-connect mode (0x8001 ACK).  The set _permanent_brief_connect
  is in-memory and resets on server restart; N5 will re-detect on first reconnect.

0x9205 recording list query (NOT WORKING):
  0x9205 is sent in every burst (channel=0, resource_type=0, time=2000-2099).
  Neither KN6204 nor N5 ever sends a 0x1205 response.  The firmware on both
  devices appears to not implement this command.  The recordings page shows
  "SD card file list unavailable" as a result.  The only way to list recordings
  is to physically read RecFile.in from the SD card.

0x9206 FTP upload trigger (WAS NOT WORKING — returned result=1 immediately):
  0x9206 was sent with channel=0xFF, stream_type=0xFF, storage=0xFF,
  conditions=0b111/0xFF depending on call site.  Both devices responded with
  0x1206 result=1 (failed) within 1 second for every time range tried, or (in
  the manual /api/fetch path) never responded at all before the connection
  dropped.  The immediate/instant rejection pointed at parameter validation
  failure rather than an empty SD card search.

  Root cause found 2026-07-03: cross-checked against the ULV protocol PDF
  (Table 3.21.1).  channel is documented as "start at 1" with NO wildcard
  value defined; stream_type and storage are enums restricted to {0,1,2}.
  0xFF is out of range for all three and is almost certainly rejected by
  firmware bounds-checking before any SD card search happens.  This mirrors
  a bug already found and fixed on the sibling command 0x9205 in this same
  file (channel 0xFF → 0), which was never propagated to 0x9206.

  Fix applied: channel=0xFF → 0, stream_type=0xFF → 0, storage=0xFF → 0,
  conditions standardized to 0x07 (only bits 0-2 are defined by the spec)
  across all three burst call sites and the /api/fetch HTTP handler.
  Status: fix applied, live re-verification against real hardware pending.

0-byte files in recordings/Upload/:
  All files uploaded so far are 0 bytes.  These came from the device's own
  FTP queue (populated at B050 SET time) attempting to upload clips that
  were already overwritten by the recording loop (error -6 = file inaccessible).
  They are NOT from 0x9206-triggered uploads (which have never returned result=0).
  The recordings/Upload/ directory shows these stubs with dates April 30 -
  June 10 2026, all CH1 (0100), all from phone 01000000000001234567 (KN6204).

═══════════════════════════════════════════════════════════════════════════════
0x9206 PACKET STRUCTURE  (ftp_protocol.py build_file_upload_cmd)
═══════════════════════════════════════════════════════════════════════════════

  len(host)(1) + host | port(2) | len(user)(1) + user | len(pass)(1) + pass |
  len(path)(1) + path | channel(1) | start_bcd(6) | end_bcd(6) |
  alarm_sign(8) | resource_type(1) | stream_type(1) | storage(1) | conditions(1)

  Current values sent (fixed 2026-07-03, see status note above):
    host=34.14.175.79  port=10003  user=dvr  pass=dvr123
    path=/  channel=0  resource_type=0-3 (varies by call site)  stream_type=0
    storage=0  conditions=0x07
    start = IST midnight 5 days ago
    end   = IST midnight tomorrow

  Time encoding: 6-byte BCD YYMMDDHHMMSS in IST (device clock is IST).
  The start/end window is in main_with_ftp.py at the three 0x9206 call sites
  (KN6204 burst line ~640, N5 burst line ~793, standalone _trigger_ftp_upload
  line ~919).
"""

import asyncio
import glob
import json
import logging
import argparse
import os
import struct
import sys
import time
import socket
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import main as _main_module
# Increase JT1078 read timeout from 30s to 300s so streaming channels don't
# disconnect after a brief pause and trigger the device's JT808 reset cycle.
_main_module.READ_TIMEOUT = 300

from main import (
    JT808Connection, JT1078Connection,
    devices, active_jt808, device_streams, get_device_streams,
    auth_store, READ_TIMEOUT, WRITE_TIMEOUT, _NUM_CAMERAS, _jt1078_owners,
    PLAYER_HTML,
)
from jt808 import (
    build_general_resp, build_query_all_params, build_frame,
    MSG_AUTH,
    RESULT_SUCCESS, RESULT_FAILURE, RESULT_NOT_SUPPORTED,
)
from ftp_server import FTPServer
import recorder as _recorder
from ftp_protocol import (
    MSG_QUERY_AV_RESOURCE, MSG_AV_RESOURCE_LIST,
    MSG_FILE_UPLOAD_CMD, MSG_FILE_UPLOAD_DONE, MSG_FILE_UPLOAD_CTRL,
    MSG_ULV_PARAM_SET, MSG_ULV_PARAM_RESP,
    build_query_av_resource, build_file_upload_cmd,
    build_file_upload_ctrl, build_ulv_param_set, build_ulv_param_get,
    parse_av_resource_list, parse_file_upload_done, parse_ulv_param_resp,
)

log = logging.getLogger("main_ftp")

# ── 0x9201 / 0x9202  Historical playback helpers ─────────────────────────────

MSG_PLAYBACK_REQ  = 0x9201
MSG_PLAYBACK_CTRL = 0x9202

# phone → {serial, channel}  for stopping active playback sessions
_playback_sessions: dict = {}


async def _playback_retry_and_finalize(phone: str, channel: int,
                                        start_dt: datetime, end_dt: datetime,
                                        deadline: float):
    """Keep re-issuing 0x9201 for (phone, channel) until `deadline` (monotonic).

    This device's JT1078 connections churn every ~1-2s, so a single 0x9201 send
    rarely survives long enough to deliver a full clip. Re-sending periodically
    while playback isolation is active (burst live-view requests suppressed)
    lets the RawChannelRecorder accumulate frames from the historical window
    across multiple short-lived connections into one continuous file. Once the
    window closes, the channel's recorder is stopped so ffmpeg finalizes the
    segment and the resulting MP4 becomes playable.
    """
    log.info("PLAYBACK_SESSION_START phone=%s ch=%d deadline_in=%.0fs",
              phone, channel, deadline - time.monotonic())
    try:
        attempt = 1
        while True:
            await asyncio.sleep(4)
            if time.monotonic() >= deadline:
                log.info("PLAYBACK_SESSION deadline reached phone=%s ch=%d", phone, channel)
                break
            conn = active_jt808.get(phone)
            if conn is None:
                continue
            attempt += 1
            try:
                serial = conn._next_serial()
                cmd = build_playback_request(
                    phone=phone, serial=serial,
                    server_ip=conn.server_ip, tcp_port=conn.jt1078_port, udp_port=0,
                    channel=channel, start_time=start_dt, end_time=end_dt,
                    av_type=1, is_2019=conn._is_2019,
                )
                await conn._send(cmd)
                log.info("PLAYBACK_RETRY attempt=%d phone=%s ch=%d %s→%s",
                         attempt, phone, channel, start_dt, end_dt)
            except OSError as e:
                log.debug("PLAYBACK_RETRY send failed attempt=%d phone=%s ch=%d: %s",
                           attempt, phone, channel, e)

        _playback_isolation.pop((phone, channel), None)

        mgr = device_streams.get(phone)
        result_path = None
        if mgr is not None and hasattr(mgr, "_raw") and channel in mgr._raw:
            rec = mgr._raw[channel]
            was_recording = rec.is_recording
            await rec.stop()
            del mgr._raw[channel]
            pattern = str(_raw_capture_dir / phone / "*" / f"video_ch{channel}_*.mp4")
            files = sorted(glob.glob(pattern), key=lambda p: Path(p).stat().st_mtime)
            result_path = files[-1] if files else None
            log.info("PLAYBACK_DONE phone=%s ch=%d attempts=%d recorded=%s file=%s",
                      phone, channel, attempt, was_recording, result_path)
        else:
            log.info("PLAYBACK_DONE phone=%s ch=%d attempts=%d — no recorder was active",
                      phone, channel, attempt)

        sess = _playback_sessions.get(phone)
        if sess is not None:
            sess["done"] = True
            sess["file"] = result_path
    except Exception:
        log.exception("PLAYBACK_SESSION crashed phone=%s ch=%d", phone, channel)


def _bcd6(dt: datetime) -> bytes:
    parts = [dt.year % 100, dt.month, dt.day, dt.hour, dt.minute, dt.second]
    return bytes(((n // 10) << 4) | (n % 10) for n in parts)


def build_playback_request(
    phone: str, serial: int,
    server_ip: str, tcp_port: int, udp_port: int,
    channel: int,
    start_time: datetime, end_time: datetime,
    av_type: int = 1,        # 1 = video only
    stream_type: int = 0,    # 0 = main stream
    storage: int = 0,        # 0 = main storage
    mode: int = 0,           # 0 = normal speed
    speed: int = 0,
    is_2019: bool = False,
) -> bytes:
    """0x9201 — platform AV historical data playback request.

    Device responds with 0x1201 then streams the recording via RTP to
    tcp_port/udp_port, identical to a live stream — the existing MJPEG
    endpoint for that channel will show the playback immediately.
    """
    ip = server_ip.encode("ascii")
    body = (
        bytes([len(ip)]) + ip +
        struct.pack(">HH", tcp_port, udp_port) +
        bytes([channel, av_type, stream_type, storage, mode, speed]) +
        _bcd6(start_time) + _bcd6(end_time)
    )
    return build_frame(MSG_PLAYBACK_REQ, phone, serial, body, is_2019)


def build_playback_ctrl(
    phone: str, serial: int,
    resp_serial: int,
    control: int,   # 0=start 1=pause 2=stop
    is_2019: bool = False,
) -> bytes:
    """0x9202 — platform playback control (pause / stop)."""
    body = struct.pack(">HB", resp_serial, control)
    return build_frame(MSG_PLAYBACK_CTRL, phone, serial, body, is_2019)


# Auto-capture: how far back / how recent a rolling window to request on every
# successful auth. Ends a margin before "now" so we don't ask for a segment
# the device may still be actively writing.
_AUTO_CAPTURE_LOOKBACK_MIN = 6
_AUTO_CAPTURE_MARGIN_MIN = 1


def build_auto_capture_cmd(phone: str, serial: int, channel: int,
                            server_ip: str, jt1078_port: int,
                            is_2019: bool = False) -> bytes:
    """0x9201 — opportunistic 'grab the last few minutes' request sent on every
    auth (see _kn6204_auth_burst / _n5_stream_burst).

    This device's connections are too short-lived (~1-25s) for one deliberate,
    long-held pull to reliably work end to end. Instead of fighting for a
    single perfect window, this chips away at coverage by requesting a small
    rolling window every single time the device connects, accumulating
    snippets in recordings/raw_capture/ over many auth cycles. Replaces the
    2026-07-03 0x9205/0x9206 experiment calls, which never returned a
    successful (result=0) response on this firmware and were sent on every
    single connection for no benefit — removed to lighten the burst.
    """
    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    start = ist_now - timedelta(minutes=_AUTO_CAPTURE_LOOKBACK_MIN)
    end   = ist_now - timedelta(minutes=_AUTO_CAPTURE_MARGIN_MIN)
    # Log the exact decoded window here (not just "last 6m") — previously only
    # the manual /api/playback/start path logged resolved start/end times, so
    # matching an auto-capture/live-trigger file back to its request required
    # hand-decoding the BCD timestamp bytes out of the raw TX hex every time.
    log.info("0x9201 TX (auto) phone=%s serial=%d ch=%d %s→%s",
              phone, serial, channel, start, end)
    return build_playback_request(
        phone=phone, serial=serial,
        server_ip=server_ip, tcp_port=jt1078_port, udp_port=0,
        channel=channel, start_time=start, end_time=end,
        av_type=1, is_2019=is_2019,
    )


# phone -> next channel to auto-capture. Dialed back from "all channels every
# burst" (which competed with live-view connections for the same channels and
# worsened connection churn) to one channel per auth cycle, rotating — still
# covers every channel over time, just spread out instead of concentrated.
_auto_capture_rr: dict = {}

# phone -> channels confirmed to have no camera attached (permanent "Video
# Loss" on that port) — auto-capture skips these since there's nothing to
# see, just wasted requests producing empty files. KN6204's ch4 confirmed
# 2026-07-08: 74 auto-capture attempts that day all landed empty, vs 1-2 real
# files each for ch1-3, which do have cameras.
_NO_CAMERA_CHANNELS: dict = {
    "00000000000123456789": {4},
}


def next_auto_capture_channel(phone: str, num_channels: int) -> int:
    skip = _NO_CAMERA_CHANNELS.get(phone, set())
    ch = _auto_capture_rr.get(phone, 1)
    for _ in range(num_channels):
        if ch not in skip:
            break
        ch = (ch % num_channels) + 1
    _auto_capture_rr[phone] = (ch % num_channels) + 1
    return ch


# (phone, channel) → monotonic time of last live-triggered auto-capture send
_live_trigger_last: dict = {}
_LIVE_TRIGGER_COOLDOWN_S = 20


class LiveTriggeredStreamManager(_recorder.RecordingStreamManager):
    """
    Extends RecordingStreamManager (which already tees every JT1078 frame to
    an MP4 recorder — see recorder.patch_get_device_streams). This class
    additionally reacts the moment ANY channel is (re)claimed by a fresh
    JT1078 connection: main.py's JT1078Connection.run() calls soft_reset()
    exactly once, right when a new connection starts carrying data for that
    channel — i.e. the one moment we KNOW for certain a connection is open
    right now. Firing the historical-playback request at that instant,
    instead of on a fixed auth-time schedule, targets the request at a
    connection already proven to be alive rather than guessing at timing.

    Covers every channel (not just 1) so all of a device's cameras get
    coverage, not just the first — more total footage retrieved, at the same
    per-connection reliability. Rate-limited per (phone, channel) since a
    single reconnect burst re-claims every channel it carries, and channels
    flap every ~1-2s on this hardware.
    """

    async def soft_reset(self, channel: int):
        await super().soft_reset(channel)
        if channel != 1:
            # Dialed back: only channel 1 is proven safe to trigger on.
            # Triggering every channel simultaneously competes with live-view
            # connections for the same channel and was worsening churn.
            return
        now = time.monotonic()
        key = (self._phone, channel)
        if now < _playback_isolation.get(key, 0):
            # A manual/explicit playback session already owns this channel —
            # see the matching guard in the auto-capture bursts for why firing
            # another 0x9201 at the same channel here would just evict it.
            return
        last = _live_trigger_last.get(key, 0)
        if now - last < _LIVE_TRIGGER_COOLDOWN_S:
            return
        _live_trigger_last[key] = now
        conn = active_jt808.get(self._phone)
        if conn is None:
            return
        try:
            cmd = build_auto_capture_cmd(
                self._phone, conn._next_serial(), channel,
                server_ip=conn.server_ip, jt1078_port=conn.jt1078_port,
                is_2019=conn._is_2019,
            )
            await conn._send(cmd)
            log.info("LIVE-TRIGGERED 0x9201 sent for %s ch%d (channel just went live)",
                      self._phone, channel)
        except Exception:
            log.exception("LIVE-TRIGGERED send failed for %s ch%d", self._phone, channel)


def patch_get_device_streams_live_triggered(recordings_dir):
    """Like recorder.patch_get_device_streams(), but uses
    LiveTriggeredStreamManager so channel-1 connections also trigger an
    immediate 0x9201 the moment they're proven live."""
    import main as _main

    def _patched(phone: str):
        if phone not in _main.device_streams:
            _main.device_streams[phone] = LiveTriggeredStreamManager(phone, recordings_dir)
        return _main.device_streams[phone]

    _main.get_device_streams = _patched
    log.info("Patched get_device_streams → LiveTriggeredStreamManager (dir=%s)", recordings_dir)
    return _patched


# ── Module-level state ────────────────────────────────────────────────────────

# serial → asyncio.Future[AVResourceList]  — resolved when 0x1205 arrives
_pending_queries: dict[int, asyncio.Future] = {}

# phone → (timestamp_float, AVResourceList)  — latest 0x1205 response per device
_last_file_list: dict = {}

# phone → list[bytes]  — commands queued to be sent on the NEXT device authentication
_queued_cmds: dict = {}

# serial → {phone, status, done, start, end}
_upload_status: dict[int, dict] = {}

# serial → {phone, channel}  — temporary map for the 2026-07-03 channel-sweep experiment
_9205_experiment_map: dict[int, dict] = {}

# (phone, channel) → monotonic deadline. While now < deadline, live-view 0x9101
# requests for that channel are suppressed so a 0x9201 playback session's frames
# aren't interleaved with / evicted by the normal live stream.
_playback_isolation: dict = {}

# Strong references to background playback-retry tasks. asyncio.ensure_future()
# with a discarded return value can let a Task be garbage-collected before it
# ever runs a single iteration (no other strong reference exists once the HTTP
# handler coroutine returns) — this set keeps every spawned task alive until it
# completes, then self-removes via the done callback.
_playback_tasks: set = set()


def _spawn_playback_task(coro):
    task = asyncio.ensure_future(coro)
    _playback_tasks.add(task)
    task.add_done_callback(_playback_tasks.discard)
    return task

# Files received via FTP STOR
_received_files: list[dict] = []

# Photos received via JT808 0x0801 multimedia upload
_received_photos: list[dict] = []

# Subpacket reassembly buffer: (phone, pkg_total) → {pkg_index: body_bytes}
_media_subpkts: dict = {}

# Phones that have already received DVR auto-config (persisted across restarts to avoid reboot loops)
_dvr_configured: set = set()
_dvr_configured_file: Path = Path("./dvr_configured.json")

# Phones that received a RecSet reboot command — maps 0x6401 device_id hex →
# remaining cycles of post-reboot 0x8001 ACK treatment.  Each reconnect after a
# RecSet reboot decrements the counter; proprietary ACK resumes when it hits 0.
# Using 5 cycles gives the device 5 brief-connect chances to receive 0x9101 and
# store our JT1078 server address before reverting to persistent mode.
_post_reboot_phones: dict = {}

# Track consecutive 0x0100 Register messages per device that don't lead to 0x0102 Auth.
# Keyed by 0x6401 device_id hex (same format as _post_reboot_phones).
# When count exceeds threshold the device is stuck in a register loop (sends 0x0100
# repeatedly but never 0x0102) — we force brief-connect mode to break the loop because
# devices authenticate reliably in brief-connect mode but not persistent mode.
_register_retry_counts: dict = {}
_REGISTER_LOOP_THRESHOLD = 3

# Devices that have been caught in a register loop at least once this session.
# Once a device lands here it gets brief-connect (0x8001) on every 0x6401 for the
# rest of the session — reverting to proprietary ACK just puts them back in the loop.
_permanent_brief_connect: set = set()

# Per-device camera counts — N5 physically has 3 cameras; ch4 opens JT1078 but
# never sends video data.  Keyed by phone number (self.phone).
_DEVICE_NUM_CAMERAS: dict = {
    "01000000000885560000": 3,  # N5: channels 1-3 only
}

# Auto-restart support: replace the process when all devices are stuck in
# register loop, which is the only known recovery (devices re-auth on fresh server).
_server_start_time: float = time.time()
_restart_pending: bool = False
_MIN_UPTIME_BEFORE_RESTART: float = 90.0  # seconds

def _load_dvr_configured():
    """Load persisted set of already-configured device phones from disk."""
    global _dvr_configured
    if _dvr_configured_file.exists():
        try:
            data = json.loads(_dvr_configured_file.read_text())
            _dvr_configured = set(data)
            log.info("Loaded %d persisted DVR-configured phones: %s", len(_dvr_configured), _dvr_configured)
        except Exception as e:
            log.warning("Failed to load dvr_configured.json: %s", e)

def _save_dvr_configured():
    """Persist the set of configured phones to disk."""
    try:
        _dvr_configured_file.write_text(json.dumps(list(_dvr_configured)))
    except Exception as e:
        log.warning("Failed to save dvr_configured.json: %s", e)


async def _auto_restart_server(delay: float = 5.0) -> None:
    """Replace the server process with a fresh instance via os.execv().

    Devices always re-authenticate successfully on a fresh server.  This is the
    only known way to break the register loop without a device reboot.  Called
    when multiple devices are simultaneously stuck (all sending 0x0100 without
    0x0102 for >_REGISTER_LOOP_THRESHOLD cycles each).
    """
    global _restart_pending
    if _restart_pending:
        return
    uptime = time.time() - _server_start_time
    if uptime < _MIN_UPTIME_BEFORE_RESTART:
        log.warning("Auto-restart skipped — server only %.0fs old (min=%.0fs); "
                    "will retry on next loop detection", uptime, _MIN_UPTIME_BEFORE_RESTART)
        return
    _restart_pending = True
    log.warning("Auto-restart in %.0fs — all devices in register loop "
                "(uptime=%.0fs)", delay, uptime)
    await asyncio.sleep(delay)
    # os.execv() below wipes all in-memory state, including any playback
    # session mid-retry (2026-07-07 investigation: a session silently vanished
    # this way, with /api/playback/status just reporting "no session for
    # phone" and no indication a restart — not a completed/failed session —
    # was the cause). Log what's being discarded so that isn't a silent gap.
    _active_sessions = {p: s for p, s in _playback_sessions.items() if not s.get("done")}
    if _active_sessions:
        log.warning("Auto-restart is discarding %d in-progress playback session(s): %s",
                    len(_active_sessions), _active_sessions)
    log.warning("Auto-restart: exec %s %s", sys.executable, " ".join(sys.argv))
    os.execv(sys.executable, [sys.executable] + sys.argv)

# Set in main()
_ftp_srv: FTPServer | None = None
_recordings_dir: Path = Path("./recordings")
_raw_capture_dir: Path = Path("./recordings/raw_capture")

# Track when 0x9206 was last sent per device — rate-limit to once per 10 minutes
# so the device has time to stage and upload files between commands.
_last_9206: dict[str, float] = {}
_9206_INTERVAL = 600  # seconds


# ─────────────────────────────────────────────────────────────────────────────
#  FTP-aware JT808 connection
# ─────────────────────────────────────────────────────────────────────────────

class FTPJt808Connection(JT808Connection):
    """
    Subclass that fixes KN6204 firmware incompatibilities and adds ULV FTP
    message handling (0x1205, 0x1206, 0xB051).

    For KN6204: after auth, we skip 0x8104 (query all params) and 0x9101
    (stream request) because both cause the DVR firmware to send TCP RST and
    drop the connection.  All other devices use the original post-auth sequence
    from JT808Connection._on_auth unchanged.
    """

    def _is_kn6204(self) -> bool:
        model = devices.get(self.phone or "", {}).get("reg_info", {}).get("terminal_model", "")
        return "KN6204" in model

    def _is_n5(self) -> bool:
        model = devices.get(self.phone or "", {}).get("reg_info", {}).get("terminal_model", "")
        return "N5" in model and "KN6204" not in model

    def _skip_8104_9101(self) -> bool:
        """KN6204 RSTs immediately after auth — handled via burst instead."""
        model = devices.get(self.phone or "", {}).get("reg_info", {}).get("terminal_model", "")
        return "KN6204" in model

    async def _on_auth(self, hdr, body: bytes):
        self.phone = hdr.phone

        # Decode auth code (JT808-2019: [len(1)][code...]; 2013: bare bytes)
        if hdr.is_2019 and len(body) > 0:
            auth_len = body[0]
            presented = body[1 : 1 + auth_len].decode("ascii", errors="replace")
        else:
            presented = body.decode("ascii", errors="replace")

        log.info("AUTH %s | code=%r", self.phone, presented)

        if auth_store.validate(self.phone, presented):
            result = RESULT_SUCCESS
            if self.phone not in devices:
                devices[self.phone] = {
                    "phone": self.phone, "registered": True, "authed": False,
                    "online": True, "last_seen": time.time(), "location": {},
                    "peer": self.peer, "reg_info": {},
                }
            devices[self.phone]["authed"]    = True
            devices[self.phone]["online"]    = True
            devices[self.phone]["last_seen"] = time.time()
            devices[self.phone]["peer"]      = self.peer
            active_jt808[self.phone]        = self
            log.info("Terminal %s authenticated", self.phone)
        else:
            result = RESULT_FAILURE
            log.warning("Terminal %s auth FAILED", self.phone)

        resp = build_general_resp(
            self.phone, hdr.serial, MSG_AUTH,
            result=result, serial=self._next_serial(), is_2019=self._is_2019,
        )

        if result == RESULT_SUCCESS and self._is_kn6204() and _ftp_srv:
            # KN6204 RSTs the TCP connection immediately after receiving the auth
            # response, causing any subsequent _send() calls to fail with ECONNRESET.
            # Solution: buffer auth resp + all follow-up commands into one write()
            # so they travel in the same TCP window before the device sends RST.
            await self._kn6204_auth_burst(resp)
        elif result == RESULT_SUCCESS and self._is_n5():
            # N5 also RSTs the connection ~2 seconds after auth. Burst auth + stream
            # requests in one write so they all arrive before the RST window closes.
            await self._n5_stream_burst(resp)
        else:
            await self._send(resp)

        if result != RESULT_SUCCESS:
            return

        if self._is_kn6204():
            # KN6204: fully handled by _kn6204_auth_burst above
            pass
        elif self._is_n5():
            # N5: fully handled by _n5_stream_burst above
            pass
        else:
            # All other devices: exact same flow as main.py
            await asyncio.sleep(2)
            qry = build_query_all_params(
                self.phone, self._next_serial(), is_2019=self._is_2019
            )
            await self._send(qry)
            await asyncio.sleep(2)
            for ch in range(1, _NUM_CAMERAS + 1):
                await self._request_stream(channel=ch)
                await asyncio.sleep(0.5)

    async def _handle_0x6401(self, frame: bytes) -> None:
        """
        Respond to the proprietary 0x6401 pre-register check-in.

        KN6204 and N5 both send this custom frame on every TCP connect — before
        the standard JT808 Register (0x0100).  The frame starts with 0x64 0x01
        (no 7e start byte) and ends with a checksum + 7e.  Structure:
          64 01 | 10-byte device-id | 2-byte serial | 100-byte body | checksum | 7e

        We respond with a proprietary ACK in the SAME 64 01 format.  This is
        required for the device to proceed to Auth (0x0102).  After receiving one
        or more proprietary ACKs the device stores "this server = proprietary mode"
        in flash; a standard 0x8001 response at that point causes the device to
        loop in Register probe forever (never Auth).

        With the proprietary ACK the device authenticates and we send a burst
        including 0x9101.  In persistent mode the device ACKs 0x9101 but never
        opens a JT1078 connection because its media module only activates after
        a JT808 RST (the same RST that happens in brief-connect mode).  We close
        the JT808 connection from the server side ~3 s after the burst so the
        device's media module sees the RST and starts JT1078.
        """
        if len(frame) < 14:
            log.debug("0x6401 frame too short (%d bytes) — skipping", len(frame))
            return

        device_id = frame[2:12]
        serial    = struct.unpack(">H", frame[12:14])[0]
        phone_hex = device_id.hex()

        log.info("0x6401 pre-register: device_id=%s serial=%d — sending ACK", phone_hex, serial)

        # Store the 0x6401 device_id hex on the instance so burst methods can
        # add it to _post_reboot_phones using the same key format.
        self._6401_device_id = phone_hex

        # Register-loop detection: if the device has been retrying 0x0100 without
        # ever sending 0x0102 (persistent mode auth broken), force brief-connect mode
        # so the device can authenticate (brief-connect auth always works).
        _loop_retries = _register_retry_counts.get(phone_hex, 0)
        if _loop_retries >= _REGISTER_LOOP_THRESHOLD and phone_hex not in _post_reboot_phones:
            # Count other devices already stuck (before resetting this device's counter).
            _other_in_loop = sum(
                1 for k, v in _register_retry_counts.items()
                if k != phone_hex and v >= _REGISTER_LOOP_THRESHOLD
            )
            first_detection = phone_hex not in _permanent_brief_connect
            _permanent_brief_connect.add(phone_hex)
            _register_retry_counts[phone_hex] = 0
            _post_reboot_phones[phone_hex] = _REGISTER_LOOP_THRESHOLD
            log.warning("Register loop detected for %s (retries=%d) — permanent brief-connect%s",
                        phone_hex, _loop_retries,
                        " (first time)" if first_detection else " (recurring)")
            if _other_in_loop >= 1:
                # All known devices are stuck — only server restart breaks this.
                asyncio.ensure_future(_auto_restart_server())

        # Devices in _permanent_brief_connect always get 0x8001 — reverting to
        # proprietary ACK just puts them back in the register loop.
        use_brief = phone_hex in _permanent_brief_connect

        _remaining = _post_reboot_phones.get(phone_hex, 0)
        if _remaining > 0:
            _post_reboot_phones[phone_hex] = _remaining - 1
            if _post_reboot_phones[phone_hex] == 0:
                del _post_reboot_phones[phone_hex]

        if use_brief or _remaining > 0:
            ack = build_general_resp(
                phone_hex, serial, 0x6401,
                result=RESULT_SUCCESS,
                serial=self._next_serial(),
                is_2019=True,
            )
            log.info("0x6401 0x8001 ACK → %s  (%d bytes) [%s]",
                     self.peer, len(ack),
                     "permanent brief-connect" if use_brief else f"post-reboot cycle {_REGISTER_LOOP_THRESHOLD - _remaining + 1}/{_REGISTER_LOOP_THRESHOLD}")
        else:
            # Normal: proprietary ACK so device proceeds to Auth (persistent mode).
            ack_data = b'\x64\x01' + device_id + frame[12:14] + bytes(100)
            ck = 0
            for bv in ack_data:
                ck ^= bv
            ack = ack_data + bytes([ck]) + b'\x7e'
            log.info("0x6401 proprietary ACK → %s  (%d bytes)", self.peer, len(ack))

        try:
            self.writer.write(ack)
            await asyncio.wait_for(self.writer.drain(), timeout=WRITE_TIMEOUT)
        except Exception as exc:
            log.warning("0x6401 ACK write failed for %s: %s", self.peer, exc)

    # Minimum seconds between consecutive 0x9101 for the same channel.
    # Prevents the flood of re-requests that occurs when JT1078 channels
    # rapidly connect/disconnect in the first few seconds after the burst,
    # which can cause the device to reset its JT808 connection.
    _REQ_STREAM_INTERVAL = 60

    async def _request_stream(self, channel: int = 1):
        """Rate-limited override — suppress 0x9101 storms from main.py disconnect handler."""
        if time.monotonic() < _playback_isolation.get((self.phone, channel), 0):
            log.debug("_request_stream ch%d suppressed — playback isolation active → %s", channel, self.phone)
            return
        now = time.time()
        ts_key = f"_req_ts_{channel}"
        if now - getattr(self, ts_key, 0) < self._REQ_STREAM_INTERVAL:
            log.debug("_request_stream ch%d suppressed (< %ds since last) → %s",
                      channel, self._REQ_STREAM_INTERVAL, self.phone)
            return
        setattr(self, ts_key, now)
        log.info("_request_stream ch%d → %s (rate-limit OK)", channel, self.phone)
        await super()._request_stream(channel=channel)

    async def _close_after_burst(self, delay: float = 3.0) -> None:
        """Close JT808 connection after `delay` seconds to trigger device JT1078 connect.

        In persistent mode the device's JT1078 media module only activates after the
        JT808 RST that normally happens in brief-connect mode.  By closing from the
        server side a few seconds after sending the burst we replicate that RST
        signal, causing the device to switch to media mode and open JT1078.
        """
        await asyncio.sleep(delay)
        try:
            self.writer.close()
            log.info("Closed JT808 after burst (%.1fs delay) → %s — expecting JT1078", delay, self.phone)
        except Exception as exc:
            log.debug("close_after_burst for %s: %s", self.phone, exc)

    async def run(self):
        """Override: keep device in `devices` on disconnect (online=False) so that
        JT1078Connection can still identify the camera by IP after JT808 drops."""
        log.info("JT808 connect from %s", self.peer)
        _connect_ts = time.time()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        self.reader.read(4096), timeout=READ_TIMEOUT)
                except asyncio.TimeoutError:
                    log.warning("Read timeout for %s — closing", self.peer)
                    break
                if not chunk:
                    break
                log.debug("RX %d bytes from %s | hex: %s", len(chunk), self.peer, chunk.hex())

                # 0x6401 pre-register proprietary frame: starts with 0x64 0x01, ends with 7e.
                # Detect only when the receive buffer is empty (first bytes of connection).
                # Respond immediately so the device stays in persistent mode instead of
                # timing out after 12 s and falling back to brief-connect Register+RST.
                # Trailing bytes after the 0x6401 frame (partial Register header) are discarded —
                # the device always retransmits the complete Register in the next recv.
                if not self._buf and len(chunk) >= 2 and chunk[0] == 0x64 and chunk[1] == 0x01:
                    end_7e = chunk.find(0x7E)
                    if end_7e != -1:
                        await self._handle_0x6401(chunk[:end_7e + 1])
                    continue  # wait for next recv (complete Register frame)

                if chunk:
                    self._buf += chunk
                    await self._process_buf()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError) as e:
            log.debug("JT808 connection closed (%s): %s", type(e).__name__, self.peer)
        finally:
            phone = self.phone or self.peer
            duration = time.time() - _connect_ts
            log.info("JT808 disconnect: %s  (connection lasted %.2fs)", phone, duration)
            if self.phone:
                if self.phone in devices:
                    devices[self.phone]["online"] = False
                    devices[self.phone]["authed"] = False
                auth_store.revoke(self.phone)
                active_jt808.pop(self.phone, None)
                # Keep StreamManager in device_streams so HTTP clients registered to
                # it survive JT808 brief-connect cycles.  The next JT1078 burst will
                # find the same manager, call soft_reset(), and deliver frames to any
                # waiting browser clients.  ffmpeg instances stay idle (not exited)
                # because their stdin pipes remain open.

    async def _kn6204_auth_burst(self, auth_resp: bytes):
        """Send auth response + all KN6204 follow-up commands in one TCP flush.

        KN6204 sends TCP RST immediately after receiving the auth response, so
        any _send() calls made afterwards fail with ECONNRESET.  Sending the
        auth response and all our commands in a single write()+drain() means
        they arrive at the device in the same TCP window, before the RST.
        """
        import json as _json
        buf = bytearray(auth_resp)

        # 0x9101 live stream requests — placed FIRST after auth_resp so they are
        # received by the device even in brief-connect mode (device RSTs ~100ms
        # after auth; commands later in the burst may not arrive before the RST).
        from jt808 import build_av_request
        for ch in range(1, _NUM_CAMERAS + 1):
            if time.monotonic() < _playback_isolation.get((self.phone, ch), 0):
                log.debug("KN6204 burst: ch%d live-view request skipped — playback isolation active", ch)
                continue
            buf += build_av_request(
                phone=self.phone, serial=self._next_serial(),
                channel=ch, av_type=0, stream_type=0,
                server_ip=self.server_ip, tcp_port=self.jt1078_port, udp_port=0,
                is_2019=self._is_2019,
            )

        # 0xB050 GET — query current device config across all known param types.
        # B051 responses arrive before RST if the device is in persistent mode;
        # responses are logged and saved to b051_<phone>.jsonl for analysis.
        for _pt in ("NetFtp", "BasicSet", "VideoSet", "StreamSet", "CmsSet"):
            buf += build_ulv_param_get(
                self.phone, self._next_serial(), _pt, is_2019=self._is_2019
            )

        # 0xB050 SET NetFtp VisitType=0 — every connection
        # VisitType=0 = IP mode; device default is VisitType=1 (domain name) which
        # may fail when ServersAddr contains a bare IP address.
        if _ftp_srv:
            ftp_addr = f"{_ftp_srv.server_ip}:{_ftp_srv.port}"
            cfg = {
                "CmdType": "Set", "ParamType": "NetFtp",
                "Enable": 1, "VisitType": 0,
                "ServersAddr": ftp_addr,
                "User": _ftp_srv.username, "Pwd": _ftp_srv.password,
            }
            buf += build_ulv_param_set(
                self.phone, self._next_serial(), _json.dumps(cfg), is_2019=self._is_2019
            )
            log.info("KN6204 NetFtp SET (VisitType=0) pushed for %s → %s", self.phone, ftp_addr)

        # 0xB050 SET RecSet — first connection only (causes firmware reboot).
        # When RecSet fires, arm 5 post-reboot 0x8001 ACK cycles so the device
        # gets multiple brief-connect chances to receive 0x9101 and store our
        # JT1078 server address before reverting to persistent mode.
        if self.phone not in _dvr_configured:
            _dvr_configured.add(self.phone)
            _save_dvr_configured()
            rec_cfg = {"CmdType": "Set", "ParamType": "RecSet", "Enable": 1}
            buf += build_ulv_param_set(
                self.phone, self._next_serial(), _json.dumps(rec_cfg), is_2019=self._is_2019
            )
            _key = getattr(self, "_6401_device_id", self.phone)
            _post_reboot_phones[_key] = 5
            log.info("DVR burst: RecSet + 5 post-reboot brief-connect cycles armed for %s (key=%s)",
                     self.phone, _key)
        else:
            log.debug("RecSet already sent for %s — skipping", self.phone)

        # Auto-capture: 0x9205/0x9206 never returned a successful response on
        # this firmware (2026-07-03 investigation) and were being sent on
        # every single connection for no benefit — removed. Replaced with an
        # opportunistic 0x9201 "grab the last few minutes" request instead,
        # which is the mechanism actually proven to retrieve real SD-card
        # footage. Dialed back from "every channel every burst" (competed with
        # live-view connections for the same channel, worsening churn) to one
        # channel per auth cycle, rotating — still covers every channel over
        # many short-lived connections, just spread out instead of concentrated.
        _ac_ch = next_auto_capture_channel(self.phone, _NUM_CAMERAS)
        if time.monotonic() < _playback_isolation.get((self.phone, _ac_ch), 0):
            # A manual/explicit playback session already owns this channel —
            # firing our own opportunistic request at the same channel would
            # evict it mid-transfer (both are 0x9201 targeting the same
            # channel key) and neither ever accumulates enough frames to
            # produce a file. Skip this round; the rotation picks it up again
            # once the explicit session is done.
            log.debug("Auto-capture skipped for %s ch%d — playback isolation active", self.phone, _ac_ch)
        else:
            buf += build_auto_capture_cmd(
                self.phone, self._next_serial(), channel=_ac_ch,
                server_ip=self.server_ip, jt1078_port=self.jt1078_port,
                is_2019=self._is_2019,
            )
            log.info("Auto-capture 0x9201 queued in burst for %s (last %dm, ch%d)",
                     self.phone, _AUTO_CAPTURE_LOOKBACK_MIN, _ac_ch)

        # Flush any queued commands (e.g. 0x9201 historical playback)
        queued = _queued_cmds.pop(self.phone, [])
        for qcmd in queued:
            buf += qcmd
        if queued:
            log.info("KN6204 burst: flushed %d queued command(s) for %s", len(queued), self.phone)

        payload = bytes(buf)
        log.debug("TX %d bytes (KN6204 burst) to %s | hex: %s",
                  len(payload), self.peer, payload.hex())
        self.writer.write(payload)
        try:
            await asyncio.wait_for(self.writer.drain(), timeout=WRITE_TIMEOUT)
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("TX burst failed to %s: %s", self.peer, e)
        log.info("KN6204 burst: auth_resp + GET×5 + NetFtp(SET) + 0x9101×%d + 0x9205 + 0x9206 → %s (%d bytes)",
                 _NUM_CAMERAS, self.phone, len(payload))
        _now = time.time()
        self._last_9101_ts = _now
        # Mark all channels as recently requested so _request_stream is rate-limited
        # immediately after the burst, preventing 0x9101 floods from the JT1078
        # disconnect handler that cause the device to reset its JT808 connection.
        for _ch in range(1, _NUM_CAMERAS + 1):
            setattr(self, f"_req_ts_{_ch}", _now)

    async def _ensure_kn6204_streams(self):
        """Send 0x9101 for channels not yet streaming. Called on 0x0002/0x0704 heartbeats.

        Delegates to _request_stream() so the same 60-second per-channel rate limit
        applies here as in the burst and the JT1078 disconnect handler — preventing
        0x9101 floods that cause the device to close JT808 and enter a register loop.
        """
        if not self.phone:
            return  # not authenticated yet
        mgr = get_device_streams(self.phone)
        status = mgr.status
        num_ch = _DEVICE_NUM_CAMERAS.get(self.phone, _NUM_CAMERAS)
        missing = [ch for ch in range(1, num_ch + 1)
                   if not status.get(str(ch), {}).get("live")]
        if not missing:
            return  # all channels live, nothing to do
        for ch in missing:
            await self._request_stream(channel=ch)

    async def _n5_stream_burst(self, auth_resp: bytes):
        """Send auth response + B050 NetFtp SET (once) + 4×0x9101 + 0x9206 in one TCP flush.

        N5 (like KN6204) closes the JT808 connection ~2 seconds after auth.
        The standard 2s sleep before 0x8104 means commands land after the RST.
        Sending everything in one write() gets all commands to the device
        before the close window expires.  0x8104 is skipped because N5 RSTs on it.

        B050 NetFtp SET is sent once per server session (guarded by _dvr_configured)
        to re-register the FTP server address and reset the device's upload queue.
        """
        import json as _json
        from jt808 import build_av_request
        buf = bytearray(auth_resp)

        # 0x9101 live stream requests — placed FIRST after auth_resp so they are
        # received even in brief-connect mode where the device RSTs immediately
        # after auth.  Commands later in the burst may not arrive before the RST.
        _n5_num_ch = _DEVICE_NUM_CAMERAS.get(self.phone, _NUM_CAMERAS)
        for ch in range(1, _n5_num_ch + 1):
            if time.monotonic() < _playback_isolation.get((self.phone, ch), 0):
                log.debug("N5 burst: ch%d live-view request skipped — playback isolation active", ch)
                continue
            buf += build_av_request(
                phone=self.phone,
                serial=self._next_serial(),
                channel=ch,
                av_type=0,
                stream_type=0,
                server_ip=self.server_ip,
                tcp_port=self.jt1078_port,
                udp_port=0,
                is_2019=self._is_2019,
            )

        # 0xB050 GET — query device config before the SET commands so we know
        # what the device currently has.  B051 responses arrive before RST in
        # persistent mode; saved to b051_<phone>.jsonl for analysis.
        for _pt in ("NetFtp", "BasicSet", "VideoSet", "StreamSet", "CmsSet"):
            buf += build_ulv_param_get(
                self.phone, self._next_serial(), _pt, is_2019=self._is_2019
            )

        # B050 NetFtp SET — every connection (N5 won't reboot on NetFtp SET)
        # Sending this every cycle is what triggers N5 to attempt FTP login.
        if _ftp_srv:
            ftp_addr = f"{_ftp_srv.server_ip}:{_ftp_srv.port}"
            cfg = {
                "CmdType": "Set", "ParamType": "NetFtp",
                "Enable": 1,
                "VisitType": 0,  # 0=IP access (we provide an IP, not a domain name)
                "ServersAddr": ftp_addr,
                "User": _ftp_srv.username, "Pwd": _ftp_srv.password,
            }
            buf += build_ulv_param_set(
                self.phone, self._next_serial(), _json.dumps(cfg), is_2019=self._is_2019
            )
            log.info("N5 NetFtp SET pushed for %s → %s", self.phone, ftp_addr)

        # RecSet (first connection only) — clears N5's stuck ftp_tmp staging area
        # and applies the NetFtp config.  Device reboots; reconnects fresh.
        # Arm 5 post-reboot brief-connect cycles so the device gets multiple
        # chances to receive 0x9101 and store our JT1078 server address.
        if self.phone not in _dvr_configured:
            _dvr_configured.add(self.phone)
            _save_dvr_configured()
            rec_cfg = {"CmdType": "Set", "ParamType": "RecSet", "Enable": 1}
            buf += build_ulv_param_set(
                self.phone, self._next_serial(), _json.dumps(rec_cfg), is_2019=self._is_2019
            )
            _key = getattr(self, "_6401_device_id", self.phone)
            _post_reboot_phones[_key] = 5
            log.info("N5 RecSet + 5 post-reboot brief-connect cycles armed for %s (key=%s)",
                     self.phone, _key)

        # Auto-capture: 0x9205/0x9206 never returned a successful response on
        # this firmware (2026-07-03 investigation) — removed. Replaced with an
        # opportunistic 0x9201 "grab the last few minutes" request, the
        # mechanism actually proven to retrieve real SD-card footage. Dialed
        # back from "every channel every burst" (competed with live-view
        # connections for the same channel, worsening churn) to one channel
        # per auth cycle, rotating — still covers every channel over many
        # short-lived connections, just spread out instead of concentrated.
        _ac_ch = next_auto_capture_channel(self.phone, _n5_num_ch)
        if time.monotonic() < _playback_isolation.get((self.phone, _ac_ch), 0):
            log.debug("Auto-capture skipped for %s ch%d — playback isolation active", self.phone, _ac_ch)
        else:
            buf += build_auto_capture_cmd(
                self.phone, self._next_serial(), channel=_ac_ch,
                server_ip=self.server_ip, jt1078_port=self.jt1078_port,
                is_2019=self._is_2019,
            )
            log.info("Auto-capture 0x9201 queued in N5 burst for %s (last %dm, ch%d)",
                     self.phone, _AUTO_CAPTURE_LOOKBACK_MIN, _ac_ch)
        # Flush any queued commands (e.g. 0x9201 historical playback)
        queued = _queued_cmds.pop(self.phone, [])
        for qcmd in queued:
            buf += qcmd
        if queued:
            log.info("N5 burst: flushed %d queued command(s) for %s", len(queued), self.phone)

        payload = bytes(buf)
        log.debug("TX %d bytes (N5 burst) to %s | hex: %s",
                  len(payload), self.peer, payload.hex())
        self.writer.write(payload)
        try:
            await asyncio.wait_for(self.writer.drain(), timeout=WRITE_TIMEOUT)
        except (asyncio.TimeoutError, OSError) as e:
            log.warning("N5 burst TX failed to %s: %s", self.peer, e)
        log.info("N5 burst: auth_resp + B050_NetFtp(SET) + 0x9205 + 0x9101×%d + 0x9206(ch=0xFF,res=3) → %s (%d bytes)",
                 _n5_num_ch, self.phone, len(payload))
        _now = time.time()
        self._last_9101_ts = _now
        # Mark active channels as recently requested so _request_stream is rate-limited
        # immediately after the burst, preventing 0x9101 floods from the JT1078
        # disconnect handler that cause the device to reset its JT808 connection.
        for _ch in range(1, _n5_num_ch + 1):
            setattr(self, f"_req_ts_{_ch}", _now)

    async def _get_dvr_config(self):
        """Query current NetFtp config from device (0xB050 GET) on every auth.

        Device should respond with 0xB051 containing current JSON config.
        This lets us verify whether VisitType=0 was actually saved to flash.
        """
        cmd = build_ulv_param_get(
            self.phone, self._next_serial(), "NetFtp", is_2019=self._is_2019
        )
        await self._send(cmd)
        log.info("0xB050 GET NetFtp query sent to %s", self.phone)

    async def _push_dvr_config(self):
        """Push NetFtp VisitType=0 + RecSet to KN6204 once per session.

        VisitType=0: manual mode — device keeps persistent JT808 connection and
        waits for 0x9206 commands.  VisitType=1 causes brief periodic connections.

        RecSet is included to trigger a firmware reboot so VisitType=0 takes
        effect and the SD card recording queue is cleared (removing any
        "permanently failed" marks left by earlier 550 errors).  The reboot
        only happens once per server process lifetime because _dvr_configured
        is an in-memory set — it persists across device reconnects.
        """
        import json as _json
        if self.phone in _dvr_configured:
            log.debug("DVR config already pushed for %s this session — skipping", self.phone)
            return
        _dvr_configured.add(self.phone)
        ftp_addr = f"{_ftp_srv.server_ip}:{_ftp_srv.port}"
        # VisitType=0: persistent JT808 connection, wait for 0x9206 commands
        cfg = {
            "CmdType": "Set", "ParamType": "NetFtp",
            "Enable": 1, "VisitType": 0,
            "ServersAddr": ftp_addr,
            "User": _ftp_srv.username, "Pwd": _ftp_srv.password,
        }
        cmd = build_ulv_param_set(
            self.phone, self._next_serial(), _json.dumps(cfg), is_2019=self._is_2019
        )
        await self._send(cmd)
        log.info("DVR auto-config pushed: NetFtp VisitType=0 for %s → %s", self.phone, ftp_addr)
        # RecSet triggers firmware reboot — clears "permanently failed" upload queue
        # and applies the VisitType=0 config saved above.
        rec_cfg = {"CmdType": "Set", "ParamType": "RecSet", "Enable": 1}
        cmd = build_ulv_param_set(
            self.phone, self._next_serial(), _json.dumps(rec_cfg), is_2019=self._is_2019
        )
        await self._send(cmd)
        log.info("RecSet pushed to %s — firmware reboot expected to apply config", self.phone)

    async def _query_recordings(self):
        """Send 0x9205 to query SD card recording list on every auth.

        Device should respond with 0x1205 listing available recordings.
        This helps diagnose whether the upload queue is truly empty or the
        device still has recordings it could upload.
        """
        start = datetime(2000, 1, 1)
        end   = datetime(2099, 12, 31, 23, 59, 59)
        cmd = build_query_av_resource(
            self.phone, self._next_serial(),
            channel=0,
            start_time=start,
            end_time=end,
            resource_type=0,
            is_2019=self._is_2019,
        )
        await self._send(cmd)
        log.info("0x9205 recording list query sent to %s", self.phone)

    async def _trigger_ftp_upload(self):
        """Send 0x9206 to force device to connect to our FTP server.

        Embeds FTP credentials directly so the device doesn't need its saved
        NetFtp config.  Broad time range catches all recordings.
        """
        if not _ftp_srv:
            return
        _ist_now  = datetime.utcnow() + timedelta(hours=5, minutes=30)
        _ist_today = _ist_now.date()
        start = datetime(_ist_today.year, _ist_today.month, _ist_today.day) - timedelta(days=5)
        end   = datetime(_ist_today.year, _ist_today.month, _ist_today.day) + timedelta(days=1)
        cmd = build_file_upload_cmd(
            self.phone, self._next_serial(),
            ftp_host=_ftp_srv.server_ip,
            ftp_port=_ftp_srv.port,
            ftp_user=_ftp_srv.username,
            ftp_pass=_ftp_srv.password,
            upload_path="/",
            channel=0,
            start_time=start,
            end_time=end,
            alarm_sign=0,
            resource_type=0,
            stream_type=0,
            storage=0,
            conditions=0x07,
            is_2019=self._is_2019,
        )
        await self._send(cmd)
        log.info("0x9206 FTP upload trigger sent to %s (5-day IST window: %s → %s)",
                 self.phone, start.strftime("%H:%M"), end.strftime("%H:%M"))

    async def _handle(self, msg):
        """Intercept FTP-related messages; delegate everything else to parent."""
        mid = msg.header.msg_id
        self._is_2019 = msg.header.is_2019

        _MSG_NAMES = {
            0x0001: "Heartbeat",      0x0002: "Heartbeat",
            0x0100: "Register",       0x0102: "Auth",
            0x0200: "Location",       0x0704: "BatchLocation",
            0x0800: "MediaEvent",     0x0801: "MediaUpload",
            0x1003: "MediaInfo",      0x1005: "MediaUpload2",
            0x1205: "AV-ResourceList",0x1206: "FileUploadDone",
            0xB051: "ULV-ParamResp",  0x8001: "GeneralResp",
        }
        log.debug("MSG 0x%04X (%s) from %s  serial=%d  body=%d bytes",
                  mid, _MSG_NAMES.get(mid, "Unknown"), self.phone, msg.header.serial, len(msg.body))

        if mid == MSG_AV_RESOURCE_LIST:
            await self._on_av_resource_list(msg.header, msg.body)
        elif mid == MSG_FILE_UPLOAD_DONE:
            await self._on_file_upload_done(msg.header, msg.body)
        elif mid == MSG_ULV_PARAM_RESP:
            await self._on_ulv_param_resp(msg.header, msg.body)
        elif mid == 0x0800:   # multimedia event notification — ACK so device doesn't retry
            log.info("0x0800 MediaEvent from %s — sending ACK", self.phone)
            resp = build_general_resp(
                msg.header.phone, msg.header.serial, 0x0800,
                result=RESULT_SUCCESS, serial=self._next_serial(), is_2019=self._is_2019,
            )
            await self._send(resp)
        elif mid == 0x0801:   # multimedia data upload (JPEG/video from device camera)
            await self._on_media_upload(msg.header, msg.body)
        elif mid == 0x8001:   # device ACK to our commands
            resp_serial = int.from_bytes(msg.body[:2], "big") if len(msg.body) >= 2 else -1
            resp_id     = int.from_bytes(msg.body[2:4], "big") if len(msg.body) >= 4 else -1
            result_code = msg.body[4] if len(msg.body) >= 5 else -1
            log.info("0x8001 GeneralResp from %s: acking serial=%d  msg_id=0x%04X  result=%d",
                     self.phone, resp_serial, resp_id, result_code)
        elif mid == 0x0100:  # Register — track for register-loop detection
            dev_id = getattr(self, '_6401_device_id', None)
            if dev_id:
                _register_retry_counts[dev_id] = _register_retry_counts.get(dev_id, 0) + 1
            log.debug("MSG 0x0100 unhandled — delegating to parent (phone=%s body=%s)",
                      self.phone, msg.body[:32].hex())
            await super()._handle(msg)
        elif mid == 0x0102:  # Auth — reset register-loop counter on any auth attempt
            dev_id = getattr(self, '_6401_device_id', None)
            if dev_id:
                _register_retry_counts.pop(dev_id, None)
            log.debug("MSG 0x0102 unhandled — delegating to parent (phone=%s body=%s)",
                      self.phone, msg.body[:32].hex())
            await super()._handle(msg)
        elif mid == 0x0002:  # JT808 Heartbeat — also a good trigger for stream check
            await super()._handle(msg)
            await self._ensure_kn6204_streams()
        elif mid == 0x0704:  # BatchLocation — KN6204 persistent mode heartbeat
            await super()._handle(msg)
            # Once KN6204 is in persistent mode (evidenced by sending batch location),
            # send 0x9101 stream requests for any channels that aren't already live.
            await self._ensure_kn6204_streams()
        else:
            log.debug("MSG 0x%04X unhandled — delegating to parent (phone=%s body=%s)",
                      mid, self.phone, msg.body[:32].hex())
            await super()._handle(msg)

    async def _on_av_resource_list(self, hdr, body: bytes):
        """0x1205 — device responds with SD card recording list."""
        log.info("0x1205 raw body (%d bytes): %s", len(body), body.hex())
        result = parse_av_resource_list(body)
        if result is None:
            log.warning("0x1205 parse failed from %s body=%s", hdr.phone, body.hex())
            return

        exp_ctx = _9205_experiment_map.pop(result.resp_serial, None)
        log.info("AV resource list from %s: resp_serial=%d total=%d resources=%d experiment=%s",
                 hdr.phone, result.resp_serial, result.total, len(result.resources), exp_ctx)
        for r in result.resources:
            log.info("  ch=%d  %s → %s  size=%d B  type=%d",
                     r.channel, r.start_time, r.end_time, r.file_size, r.res_type)

        # Cache the result for /api/files (served even when device is disconnected)
        _last_file_list[hdr.phone] = (time.time(), result)

        # Resolve a waiting /api/files Future if one exists
        log.info("0x1205 resp_serial=%d pending_keys=%s", result.resp_serial, list(_pending_queries.keys()))
        fut = _pending_queries.pop(result.resp_serial, None)
        if fut and not fut.done():
            fut.set_result(result)

        resp = build_general_resp(
            hdr.phone, hdr.serial, MSG_AV_RESOURCE_LIST,
            result=RESULT_SUCCESS, serial=self._next_serial(), is_2019=self._is_2019,
        )
        await self._send(resp)

    async def _on_file_upload_done(self, hdr, body: bytes):
        """0x1206 — device finished uploading files."""
        log.info("0x1206 raw body (%d bytes): %s", len(body), body.hex())
        parsed = parse_file_upload_done(body)
        if parsed is None:
            log.warning("0x1206 parse failed from %s", hdr.phone)
            return
        resp_serial, success = parsed
        raw_result = body[2] if len(body) > 2 else -1
        status = "success" if success else "failed"
        req_ctx = _upload_status.get(resp_serial)
        log.info("0x1206 RX phone=%s serial=%d result=%d(%s) matched_request=%s",
                 hdr.phone, resp_serial, raw_result, status, req_ctx)
        if resp_serial in _upload_status:
            _upload_status[resp_serial].update(status=status, done=True, end=time.time())

        resp = build_general_resp(
            hdr.phone, hdr.serial, MSG_FILE_UPLOAD_DONE,
            result=RESULT_SUCCESS, serial=self._next_serial(), is_2019=self._is_2019,
        )
        await self._send(resp)

    async def _on_ulv_param_resp(self, hdr, body: bytes):
        """0xB051 — device responds to our 0xB050 parameter set/get."""
        parsed = parse_ulv_param_resp(body)
        if parsed is None:
            log.warning("0xB051 parse failed from %s body=%s", hdr.phone, body.hex())
            return
        reply_serial, json_str = parsed
        log.info("ULV param response: phone=%s serial=%d json=%s",
                 hdr.phone, reply_serial, json_str)
        # Append to per-device JSONL file so B051 responses survive log rotation
        try:
            import time as _t
            line = f'{{"ts":"{_t.strftime("%Y-%m-%dT%H:%M:%S")}","serial":{reply_serial},"json":{json_str}}}\n'
            Path(f"b051_{hdr.phone}.jsonl").open("a").write(line)
        except Exception:
            pass
        # No ACK required for 0xB051

    async def _on_media_upload(self, hdr, body: bytes):
        """0x0801 — device sends photo directly over JT808 (no FTP needed).

        Multi-packet JPEGs are buffered by (phone, pkg_total) and reassembled
        when all subpackets arrive, then saved to the recordings directory.
        """
        # ACK every subpacket immediately so the device keeps sending
        resp = build_general_resp(
            hdr.phone, hdr.serial, 0x0801,
            result=RESULT_SUCCESS, serial=self._next_serial(), is_2019=self._is_2019,
        )
        await self._send(resp)

        if hdr.has_subpkg and hdr.pkg_total > 1:
            key = (hdr.phone, hdr.pkg_total)
            buf = _media_subpkts.setdefault(key, {})
            buf[hdr.pkg_index] = body
            if len(buf) < hdr.pkg_total:
                return
            full_body = b"".join(buf[i] for i in range(1, hdr.pkg_total + 1))
            del _media_subpkts[key]
        else:
            full_body = body

        # Photo saving disabled — ACK only so device doesn't retry
        _ = full_body


# ─────────────────────────────────────────────────────────────────────────────
#  FTP file-received callback
# ─────────────────────────────────────────────────────────────────────────────

async def _on_file_received(path: Path, size: int, peer: str):
    entry = {
        "path":     str(path),
        "filename": path.name,
        "size":     size,
        "peer":     peer,
        "received": time.time(),
    }
    _received_files.append(entry)
    log.info("FTP file received: %s  %d bytes  from %s", path.name, size, peer)


async def _save_media(phone: str, body: bytes):
    """Save a reassembled 0x0801 multimedia body to disk.

    The body is: media_id(4)|type(1)|encoding(1)|channel(1)|event(1)|location_data|jpeg_bytes
    We find the JPEG SOI marker (ffd8ff) and save everything from there.
    """
    # Find JPEG start
    soi = body.find(b"\xff\xd8\xff")
    if soi == -1:
        log.debug("0x0801 body has no JPEG SOI — skipping save")
        return

    # Parse header fields we do have
    channel   = body[6] if len(body) > 6 else 0
    jpeg_data = body[soi:]

    ts    = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    short = phone[-8:] if len(phone) >= 8 else phone
    fname = f"photo_{short}_ch{channel}_{ts}.jpg"
    dest  = _recordings_dir / fname
    dest.parent.mkdir(parents=True, exist_ok=True)

    try:
        dest.write_bytes(jpeg_data)
    except OSError as e:
        log.error("Failed to save photo %s: %s", fname, e)
        return

    entry = {
        "path":     str(dest),
        "filename": fname,
        "size":     len(jpeg_data),
        "phone":    phone,
        "channel":  channel,
        "received": time.time(),
    }
    _received_photos.append(entry)
    # Keep at most 500 photos in memory
    if len(_received_photos) > 500:
        _received_photos.pop(0)

    log.info("Photo saved: %s  %d bytes  ch=%d  phone=%s", fname, len(jpeg_data), channel, phone)


RECORDINGS_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>N9 Recordings</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,sans-serif;background:#0f0f0f;color:#eee;display:flex;height:100vh;overflow:hidden}
#sidebar{width:320px;min-width:260px;background:#1a1a1a;border-right:1px solid #2a2a2a;display:flex;flex-direction:column;overflow:hidden}
#main{flex:1;display:flex;flex-direction:column;padding:16px;gap:12px;overflow:hidden}
.sec-hdr{font-size:.72rem;font-weight:600;color:#666;text-transform:uppercase;letter-spacing:.08em;padding:12px 16px 6px}
.tabs{display:flex;border-bottom:1px solid #2a2a2a}
.tab{padding:8px 16px;font-size:.78rem;cursor:pointer;color:#666;border-bottom:2px solid transparent;user-select:none}
.tab.active{color:#3b82f6;border-bottom-color:#3b82f6}
.file-list{flex:1;overflow-y:auto}
.file-item{padding:9px 16px;cursor:pointer;border-bottom:1px solid #1e1e1e;transition:background .1s}
.file-item:hover{background:#252525}
.file-item.active{background:#1e3a5f;border-left:3px solid #3b82f6}
.file-name{font-size:.8rem;color:#ccc;font-weight:500}
.file-meta{font-size:.7rem;color:#555;margin-top:2px}
.tag-red{color:#ef4444}.tag-green{color:#22c55e}.tag-yellow{color:#eab308}
.ctrl-bar{padding:10px 16px;background:#1a1a1a;border-top:1px solid #222;display:flex;flex-direction:column;gap:6px}
.status{font-size:.72rem;color:#555}
.btn-row{display:flex;gap:6px;align-items:center}
.btn{padding:5px 12px;border-radius:4px;border:none;cursor:pointer;font-size:.75rem;font-weight:500}
.btn-primary{background:#3b82f6;color:#fff}.btn-primary:hover{background:#2563eb}
.btn-danger{background:#ef4444;color:#fff}.btn-danger:hover{background:#dc2626}
.btn-sm{padding:3px 8px}
.form-row{display:flex;flex-direction:column;gap:4px;padding:8px 16px}
.form-row label{font-size:.7rem;color:#666}
.form-row input,.form-row select{background:#222;color:#ccc;border:1px solid #333;border-radius:4px;padding:5px 8px;font-size:.78rem;width:100%}
.stream-card{flex:1;background:#1c1c1c;border-radius:8px;overflow:hidden;display:flex;flex-direction:column;min-height:0}
.stream-hdr{padding:8px 12px;background:#222;font-size:.75rem;color:#888;display:flex;justify-content:space-between;align-items:center}
.stream-card img,.stream-card video{width:100%;flex:1;object-fit:contain;background:#000;min-height:0}
.placeholder{flex:1;display:flex;align-items:center;justify-content:center;color:#333;font-size:.85rem}
.page-hdr{display:flex;align-items:center;gap:12px}
.page-hdr h1{font-size:1rem;font-weight:500;color:#ccc}
.now-playing{font-size:.78rem;color:#3b82f6}
.live-link{margin-left:auto;font-size:.72rem;color:#3b82f6;text-decoration:none}
</style>
</head>
<body>
<div id="sidebar">
  <div class="sec-hdr">Recordings</div>
  <div class="tabs">
    <div class="tab active" id="tab-btn-uploaded" onclick="showTab('uploaded')">Uploaded</div>
    <div class="tab" id="tab-btn-sdcard" onclick="showTab('sdcard')">SD Card</div>
  </div>

  <div id="pane-uploaded" class="file-list" style="display:flex;flex-direction:column"></div>

  <div id="pane-sdcard" style="display:none;flex-direction:column;overflow:hidden;flex:1">
    <div class="form-row">
      <label>Device</label>
      <select id="q-phone"></select>
    </div>
    <div class="form-row">
      <label>Channel</label>
      <select id="q-ch">
        <option value="0">All channels</option>
        <option value="1">1</option><option value="2">2</option>
        <option value="3">3</option><option value="4">4</option>
      </select>
    </div>
    <div class="form-row">
      <label>Start</label>
      <input type="datetime-local" id="q-start" value="2026-01-01T00:00">
    </div>
    <div class="form-row">
      <label>End</label>
      <input type="datetime-local" id="q-end">
    </div>
    <div class="form-row">
      <button class="btn btn-primary" onclick="querySd()">Query SD Card</button>
    </div>
    <div class="file-list" id="sd-list">
      <div style="padding:16px;font-size:.78rem;color:#555">Select device and query</div>
    </div>
  </div>

  <div class="ctrl-bar">
    <div class="status" id="status">Ready</div>
    <div class="btn-row">
      <button class="btn btn-danger btn-sm" onclick="stopPlayback()">Stop Playback</button>
      <a class="live-link" href="/">Live Feed →</a>
    </div>
  </div>
</div>

<div id="main">
  <div class="page-hdr">
    <h1>N9 Recordings Viewer</h1>
    <span class="now-playing" id="now-playing"></span>
  </div>
  <div class="stream-card">
    <div class="stream-hdr">
      <span id="stream-label">No playback active</span>
    </div>
    <img id="stream-img" style="display:none" onerror="this.src=this.src">
    <video id="stream-video" controls style="display:none"></video>
    <div class="placeholder" id="stream-ph">Select a recording from the left panel</div>
  </div>
</div>

<script>
let playbackSerial = null, playbackPhone = null;

document.getElementById('q-end').value = new Date().toISOString().slice(0,16);

function showTab(t) {
  ['uploaded','sdcard'].forEach(n => {
    document.getElementById('tab-btn-'+n).classList.toggle('active', n===t);
    document.getElementById('pane-'+n).style.display = n===t ? (n==='sdcard'?'flex':'') : 'none';
  });
  if (t==='sdcard') loadDevices();
}

function setStatus(msg, cls) {
  const el = document.getElementById('status');
  el.textContent = msg;
  el.className = 'status' + (cls ? ' tag-'+cls : '');
}

function fmtSz(b) {
  if (!b) return '0 B';
  if (b<1024) return b+' B';
  if (b<1048576) return (b/1024).toFixed(1)+' KB';
  return (b/1048576).toFixed(1)+' MB';
}

async function loadUploaded() {
  const pane = document.getElementById('pane-uploaded');
  try {
    const r = await fetch('/api/sdfiles');
    const d = await r.json();
    if (!d.files || !d.files.length) {
      pane.innerHTML = '<div style="padding:16px;font-size:.78rem;color:#555">No uploaded files yet.<br>FTP uploads from the device will appear here.</div>';
      return;
    }
    pane.innerHTML = d.files.map((f,i) => {
      const ok = f.size > 0;
      const meta = ok
        ? fmtSz(f.size)+' &bull; '+new Date(f.modified*1000).toLocaleString()
        : '<span class=\\'tag-red\\'>0 bytes — device connected but file inaccessible on SD card</span>';
      const onclick = ok ? `onclick="playUploaded('${encodeURIComponent(f.path)}','${f.name}',${i},'ul-')"` : '';
      const style = ok ? '' : 'opacity:.5;cursor:default';
      return `<div class="file-item" id="ul-${i}" ${onclick} style="${style}">
        <div class="file-name">${f.name}</div>
        <div class="file-meta">${meta}</div>
      </div>`;
    }).join('');
  } catch(e) {
    pane.innerHTML = '<div style="padding:16px;font-size:.78rem;color:#ef4444">Error loading files</div>';
  }
}

async function loadDevices() {
  try {
    const r = await fetch('/status');
    const d = await r.json();
    const sel = document.getElementById('q-phone');
    const phones = Object.keys(d.devices||{});
    sel.innerHTML = phones.length
      ? phones.map(p=>`<option value="${p}">${p.slice(-8)} (${(d.devices[p].reg_info?.terminal_model||'Unknown')})</option>`).join('')
      : '<option>No devices connected</option>';
  } catch(e) {}
}

let _sdRetry = null, _sdRetryCount = 0;

async function querySd() {
  const phone = document.getElementById('q-phone').value;
  const ch    = document.getElementById('q-ch').value;
  const start = document.getElementById('q-start').value.replace('T',' ')+':00';
  const end   = document.getElementById('q-end').value.replace('T',' ')+':00';
  if (!phone || phone==='No devices connected') { setStatus('No device selected','red'); return; }

  if (_sdRetry) { clearInterval(_sdRetry); _sdRetry = null; }
  _sdRetryCount = 0;

  const list = document.getElementById('sd-list');
  const url = `/api/files?phone=${encodeURIComponent(phone)}&channel=${ch}&start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}&res_type=3`;

  async function tryFetch() {
    _sdRetryCount++;
    try {
      const resp = await fetch(url, {signal: AbortSignal.timeout(35000)});
      const d = await resp.json();

      if (d.error) {
        if (_sdRetryCount >= 12) {
          // ~60 seconds of retrying — device doesn't respond to file list queries
          if (_sdRetry) { clearInterval(_sdRetry); _sdRetry = null; }
          list.innerHTML = `<div style="padding:16px;font-size:.78rem;color:#888">
            <b style="color:#eab308">SD card file list unavailable</b><br><br>
            This device doesn't respond to remote file list queries (0x9205).<br><br>
            <span style="color:#555">Files are being uploaded automatically via FTP on each device connection.
            Check the <b>Uploaded</b> tab for any files that have successfully arrived.</span></div>`;
          setStatus('File list not supported by this device','yellow');
          return;
        }
        const secs = _sdRetryCount * 5;
        list.innerHTML = `<div style="padding:16px;font-size:.78rem;color:#888">
          Waiting for device (connects every ~45s)… ${secs}s<br>
          <span style="color:#555;font-size:.7rem">${d.error}</span></div>`;
        setStatus(`Waiting for device… (${secs}s)`,'yellow');
        if (!_sdRetry) _sdRetry = setInterval(tryFetch, 5000);
        return;
      }

      if (_sdRetry) { clearInterval(_sdRetry); _sdRetry = null; }

      const ageNote = d.cache_age_s != null ? ` (cached ${d.cache_age_s}s ago${d.warning?', '+d.warning:''})` : '';
      setStatus(`Found ${d.total} recording(s)${ageNote}`,'green');

      if (!d.resources||!d.resources.length) {
        list.innerHTML='<div style="padding:16px;font-size:.78rem;color:#555">No recordings found for this range</div>';
        return;
      }
      list.innerHTML = d.resources.map((rec,i)=>`
        <div class="file-item" id="sd-${i}" onclick="playRtp('${phone}',${rec.channel},'${rec.start_time}','${rec.end_time}',${i})">
          <div class="file-name">Ch${rec.channel} &bull; ${String(rec.start_time).replace('T',' ')}</div>
          <div class="file-meta">&rarr; ${String(rec.end_time).replace('T',' ')} &bull; ${fmtSz(rec.file_size)} &bull; Click to stream</div>
        </div>`).join('');
    } catch(e) {
      setStatus('Fetch error — retrying…','yellow');
      if (!_sdRetry) _sdRetry = setInterval(tryFetch, 5000);
    }
  }

  setStatus('Checking SD card list…','yellow');
  list.innerHTML = '<div style="padding:16px;font-size:.78rem;color:#888">Checking…</div>';
  await tryFetch();
}

async function playRtp(phone, ch, start, end, idx) {
  document.querySelectorAll('.file-item').forEach((el,i)=>el.classList.toggle('active',el.id==='sd-'+idx));
  setStatus(`Sending playback request ch${ch}…`,'yellow');
  try {
    const resp = await fetch('/api/playback/start', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({phone,channel:ch,start,end})
    });
    const d = await resp.json();
    if (d.error) { setStatus(d.error,'red'); return; }
    playbackSerial = d.serial; playbackPhone = phone;

    if (d.status === 'queued') {
      setStatus(`Queued — device will stream ch${ch} on next connection (~45s)`,'yellow');
      document.getElementById('now-playing').textContent = `Pending: ch${ch}  ${start}`;
    } else {
      showMjpeg(`/mjpeg/${encodeURIComponent(phone)}/${ch}?t=${Date.now()}`, `Ch${ch} Playback`);
      document.getElementById('now-playing').textContent = `Streaming: ch${ch}  ${start} → ${end}`;
      setStatus(`RTP playback active — ch${ch}`,'green');
    }
  } catch(e) { setStatus('Error: '+e.message,'red'); }
}

function playUploaded(encPath, name, idx, pfx) {
  document.querySelectorAll('.file-item').forEach(el=>el.classList.toggle('active',el.id===pfx+idx));
  const vid = document.getElementById('stream-video');
  document.getElementById('stream-img').style.display='none';
  document.getElementById('stream-ph').style.display='none';
  vid.style.display='';
  vid.src = '/api/sdvideo/'+encPath;
  vid.play().catch(()=>{});
  document.getElementById('stream-label').textContent = name;
  document.getElementById('now-playing').textContent = 'Playing: '+name;
  setStatus('Streaming via ffmpeg…','green');
}

function showMjpeg(url, label) {
  const img = document.getElementById('stream-img');
  document.getElementById('stream-video').style.display='none';
  document.getElementById('stream-ph').style.display='none';
  img.style.display='';
  img.src = url;
  document.getElementById('stream-label').textContent = label;
}

async function stopPlayback() {
  if (!playbackPhone||!playbackSerial) { setStatus('No active RTP playback',''); return; }
  try {
    await fetch('/api/playback/stop',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({phone:playbackPhone,serial:playbackSerial})});
    playbackSerial=null; playbackPhone=null;
    document.getElementById('stream-img').src=''; document.getElementById('stream-img').style.display='none';
    document.getElementById('stream-ph').style.display='';
    document.getElementById('now-playing').textContent='';
    setStatus('Playback stopped','');
  } catch(e) { setStatus('Error: '+e.message,'red'); }
}

loadUploaded();
setInterval(loadUploaded, 30000);
loadDevices();
setInterval(loadDevices, 15000);
</script>
</body>
</html>
"""

# ─────────────────────────────────────────────────────────────────────────────
#  HTTP handler — all original routes + FTP API
# ─────────────────────────────────────────────────────────────────────────────

async def http_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        try:
            request_line = (await asyncio.wait_for(
                reader.readline(), timeout=10
            )).decode(errors="replace").strip()
        except asyncio.TimeoutError:
            return
        if not request_line:
            return

        headers = {}
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
            except asyncio.TimeoutError:
                break
            if line in (b"\r\n", b"\n", b""):
                break
            if b":" in line:
                k, _, v = line.decode(errors="replace").partition(":")
                headers[k.strip().lower()] = v.strip()

        # Read POST body
        body_bytes = b""
        content_len = int(headers.get("content-length", "0") or "0")
        if content_len > 0:
            try:
                body_bytes = await asyncio.wait_for(reader.read(content_len), timeout=10)
            except asyncio.TimeoutError:
                pass

        parts = request_line.split(" ")
        if len(parts) < 2:
            return
        method    = parts[0].upper()
        full_path = parts[1]
        path, _, query = full_path.partition("?")
        qs = parse_qs(query)

        # ── MJPEG streaming ──────────────────────────────────────────────────
        if path.startswith("/mjpeg/"):
            path_parts = path.strip("/").split("/")
            try:
                phone = path_parts[1]
                ch    = int(path_parts[2].split("?")[0])
            except (ValueError, IndexError):
                writer.close()
                return
            mgr = get_device_streams(phone)
            writer.write(
                b"HTTP/1.0 200 OK\r\n"
                b"Content-Type: multipart/x-mixed-replace; boundary=frame\r\n"
                b"Cache-Control: no-cache, no-store\r\n"
                b"Access-Control-Allow-Origin: *\r\n"
                b"\r\n"
            )
            await writer.drain()
            mgr.add_mjpeg_client(ch, writer)
            try:
                while not writer.is_closing():
                    await asyncio.sleep(1)
            except Exception:
                pass
            finally:
                mgr.remove_mjpeg_client(ch, writer)
                try:
                    writer.close()
                except Exception:
                    pass
            return

        # ── Helper closures ──────────────────────────────────────────────────
        def respond(status: str, ct: str, body: bytes):
            hdr = (
                f"HTTP/1.0 {status}\r\n"
                f"Content-Type: {ct}\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Access-Control-Allow-Origin: *\r\n"
                f"Cache-Control: no-cache\r\n\r\n"
            ).encode()
            writer.write(hdr + body)

        def json_ok(obj):
            respond("200 OK", "application/json",
                    json.dumps(obj, indent=2, default=str).encode())

        def json_err(msg: str, code: str = "400 Bad Request"):
            respond(code, "application/json",
                    json.dumps({"error": msg}).encode())

        # ── Original routes ──────────────────────────────────────────────────
        if path in ("/", "/player"):
            respond("200 OK", "text/html", PLAYER_HTML.encode())

        elif path == "/status":
            # Sort: online devices with active streams first so JS auto-selects best device
            def _device_sort_key(item):
                phone, info = item
                streams = get_device_streams(phone).status
                live_count = sum(1 for s in streams.values() if s.get("live"))
                online = 1 if info.get("online") else 0
                return (online, live_count)
            sorted_devices = sorted(devices.items(), key=_device_sort_key, reverse=True)
            json_ok({
                "devices": {
                    phone: {**info, "streams": get_device_streams(phone).status}
                    for phone, info in sorted_devices
                }
            })

        # ── FTP API: list files our FTP server has received ──────────────────
        elif path == "/api/recordings":
            json_ok({"recordings": _received_files})

        # ── Live stream recordings (MP4 segments) ────────────────────────────
        elif path == "/api/videos":
            phone_f = qs.get("phone", [""])[0]
            date_f  = qs.get("date",  [""])[0]   # optional YYYYMMDD filter
            mp4s = sorted(
                _recordings_dir.rglob("video_*.mp4"),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            result = []
            for p in mp4s:
                if phone_f and phone_f[-8:] not in p.name:
                    continue
                if date_f and date_f not in p.parts:
                    continue
                st = p.stat()
                result.append({
                    "filename": p.name,
                    "path":     str(p.relative_to(_recordings_dir)),
                    "size":     st.st_size,
                    "modified": st.st_mtime,
                })
            json_ok({"count": len(result), "videos": result})

        elif path.startswith("/api/video/"):
            # accepts  /api/video/<phone>/YYYYMMDD/filename.(mp4|265|264)
            # .265/.264 = untouched raw elementary stream, saved alongside the
            # re-encoded MP4 (see recorder.py) — for pulling down to inspect
            # the original bytes directly, bypassing our own re-encode step.
            rel = path[len("/api/video/"):]
            parts = [p for p in rel.split("/") if p]
            _content_types = {
                ".mp4": "video/mp4",
                ".265": "application/octet-stream",
                ".264": "application/octet-stream",
            }
            if len(parts) > 3 or ".." in rel:
                json_err("invalid path", "400 Bad Request")
            else:
                # Files actually live under recordings/raw_capture/<phone>/<date>/,
                # one level deeper than this endpoint's <phone>/<date>/<file> URLs
                # — this was missing before, so every download 404'd regardless
                # of the file existing.
                target = _recordings_dir / "raw_capture" / rel
                if not target.exists() or target.suffix not in _content_types:
                    respond("404 Not Found", "text/plain", b"Not found")
                else:
                    size = target.stat().st_size
                    writer.write((
                        f"HTTP/1.1 200 OK\r\n"
                        f"Content-Type: {_content_types[target.suffix]}\r\n"
                        f"Content-Length: {size}\r\n"
                        f"Content-Disposition: attachment; filename=\"{parts[-1]}\"\r\n"
                        f"Access-Control-Allow-Origin: *\r\n\r\n"
                    ).encode())
                    with open(target, "rb") as fh:
                        while True:
                            chunk = fh.read(65536)
                            if not chunk:
                                break
                            writer.write(chunk)

        # ── Recording manager status ──────────────────────────────────────────
        elif path == "/api/recorder":
            json_ok({"recorders": []})

        # ── Photos received via 0x0801 JT808 multimedia upload ───────────────
        elif path == "/api/photos":
            phone_f = qs.get("phone", [""])[0]
            photos = _received_photos
            if phone_f:
                photos = [p for p in photos if p.get("phone") == phone_f]
            json_ok({"count": len(photos), "photos": photos})

        # ── FTP API: query SD card recording list (0x9205) ───────────────────
        # Strategy: serve from _last_file_list cache (populated by the burst
        # 0x9205 sent on every device authentication, every ~46 s).  If the
        # cache is empty or stale (> 120 s) AND the device is currently live,
        # send a fresh 0x9205 and wait up to 30 s for the 0x1205 reply.
        elif path == "/api/files":
            phone    = qs.get("phone", [""])[0].strip()
            ch_str   = qs.get("channel", ["0"])[0]
            start_s  = qs.get("start",  [""])[0]
            end_s    = qs.get("end",    [""])[0]
            res_type = int(qs.get("res_type",    ["3"])[0])  # 3=audio OR video (any recording)
            stream_t = int(qs.get("stream_type", ["0"])[0])
            mem_t    = int(qs.get("mem_type",    ["0"])[0])
            force    = qs.get("force", ["0"])[0] == "1"

            if not phone:
                json_err("phone required")
            else:
                def _make_response(res):
                    return {
                        "total": res.total,
                        "cached": True,
                        "resources": [
                            {
                                "channel":     r.channel,
                                "start_time":  str(r.start_time),
                                "end_time":    str(r.end_time),
                                "file_size":   r.file_size,
                                "res_type":    r.res_type,
                                "stream_type": r.stream_type,
                                "memory_type": r.memory_type,
                                "alarm_sign":  r.alarm_sign,
                            }
                            for r in res.resources
                        ],
                    }

                cached = _last_file_list.get(phone)
                cache_age = (time.time() - cached[0]) if cached else float("inf")

                if cached and cache_age < 120 and not force:
                    # Fresh cache — return immediately
                    resp_data = _make_response(cached[1])
                    resp_data["cached"] = True
                    resp_data["cache_age_s"] = round(cache_age, 1)
                    json_ok(resp_data)
                elif phone not in active_jt808:
                    # Device offline and no usable cache
                    if cached:
                        # Return stale cache with a warning
                        resp_data = _make_response(cached[1])
                        resp_data["cached"] = True
                        resp_data["cache_age_s"] = round(cache_age, 1)
                        resp_data["warning"] = "device offline — showing last known list"
                        json_ok(resp_data)
                    else:
                        json_err("device not connected and no cached file list available")
                else:
                    # Device is live — send a fresh 0x9205 and wait for 0x1205
                    conn   = active_jt808[phone]
                    serial = conn._next_serial()
                    fut    = asyncio.get_running_loop().create_future()
                    _pending_queries[serial] = fut
                    try:
                        channel  = int(ch_str) if ch_str else 0xFF
                        start_dt = datetime.fromisoformat(start_s) if start_s else datetime(2000, 1, 1)
                        end_dt   = datetime.fromisoformat(end_s)   if end_s   else datetime.now()
                    except ValueError as e:
                        _pending_queries.pop(serial, None)
                        json_err(f"bad parameter: {e}")
                    else:
                        cmd = build_query_av_resource(
                            phone, serial, channel, start_dt, end_dt,
                            resource_type=res_type,
                            stream_type=stream_t,
                            memory_type=mem_t,
                            is_2019=conn._is_2019,
                        )
                        log.info("0x9205 TX serial=%d len=%d", serial, len(cmd))
                        try:
                            await conn._send(cmd)
                        except OSError as e:
                            _pending_queries.pop(serial, None)
                            if cached:
                                resp_data = _make_response(cached[1])
                                resp_data["cache_age_s"] = round(cache_age, 1)
                                resp_data["warning"] = f"send failed ({e}) — showing last known list"
                                json_ok(resp_data)
                            else:
                                json_err(f"device disconnected: {e}")
                        else:
                            try:
                                res = await asyncio.wait_for(fut, timeout=30)
                                resp_data = _make_response(res)
                                resp_data["cached"] = False
                                json_ok(resp_data)
                            except asyncio.TimeoutError:
                                _pending_queries.pop(serial, None)
                                if cached:
                                    resp_data = _make_response(cached[1])
                                    resp_data["cache_age_s"] = round(cache_age, 1)
                                    resp_data["warning"] = "device timed out — showing last known list"
                                    json_ok(resp_data)
                                else:
                                    json_err("device did not respond in time", "504 Gateway Timeout")

        # ── FTP API: trigger file upload via 0x9206 ───────────────────────────
        elif path == "/api/fetch" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone    = req.get("phone", "")
                ch       = int(req.get("channel", 0))  # 0 = all channels (per 0x9205 finding; spec has no wildcard)
                start_s  = req.get("start", "")
                end_s    = req.get("end", "")
                # Optional overrides for testing different FTP endpoints
                ftp_host = req.get("ftp_host", _ftp_srv.server_ip if _ftp_srv else "")
                ftp_port = int(req.get("ftp_port", _ftp_srv.port if _ftp_srv else 10003))
                ftp_user = req.get("ftp_user", _ftp_srv.username if _ftp_srv else "dvr")
                ftp_pass = req.get("ftp_pass", _ftp_srv.password if _ftp_srv else "dvr123")
                ftp_path = req.get("ftp_path", f"/{phone}/")
                # Experimentation overrides (default to spec-legal values)
                res_type   = int(req.get("resource_type", 0))
                stream_t   = int(req.get("stream_type", 0))
                storage_t  = int(req.get("storage", 0))
                conditions = int(req.get("conditions", 0x07))
                alarm_sign = int(req.get("alarm_sign", 0))

                if not phone or phone not in active_jt808:
                    json_err("device not connected")
                elif _ftp_srv is None:
                    json_err("FTP server not running")
                else:
                    try:
                        start_dt = (datetime.fromisoformat(start_s)
                                    if start_s else datetime(2000, 1, 1))
                        end_dt   = (datetime.fromisoformat(end_s)
                                    if end_s else datetime.now())
                    except ValueError as e:
                        json_err(f"bad datetime: {e}")
                    else:
                        conn   = active_jt808[phone]
                        serial = conn._next_serial()
                        _upload_status[serial] = {
                            "phone":  phone,
                            "serial": serial,
                            "status": "pending",
                            "done":   False,
                            "start":  time.time(),
                            "end":    None,
                        }
                        _upload_status[serial].update(
                            channel=ch, resource_type=res_type, stream_type=stream_t,
                            storage=storage_t, conditions=conditions,
                            start_req=start_s, end_req=end_s,
                        )
                        cmd = build_file_upload_cmd(
                            phone=phone, serial=serial,
                            ftp_host=ftp_host,
                            ftp_port=ftp_port,
                            ftp_user=ftp_user,
                            ftp_pass=ftp_pass,
                            upload_path=ftp_path,
                            channel=ch,
                            start_time=start_dt, end_time=end_dt,
                            alarm_sign=alarm_sign,
                            resource_type=res_type,
                            stream_type=stream_t,
                            storage=storage_t,
                            conditions=conditions,
                            is_2019=conn._is_2019,
                        )
                        await conn._send(cmd)
                        json_ok({"serial": serial, "status": "upload_started"})

        # ── FTP API: check upload status ─────────────────────────────────────
        elif path == "/api/status":
            serial_s = qs.get("serial", [""])[0]
            if serial_s:
                try:
                    st = _upload_status.get(int(serial_s), {"error": "unknown serial"})
                    json_ok(st)
                except ValueError:
                    json_err("bad serial")
            else:
                json_ok({"uploads": list(_upload_status.values())})

        # ── FTP API: cancel upload via 0x9207 ────────────────────────────────
        elif path == "/api/cancel" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone    = req.get("phone", "")
                serial_n = int(req.get("serial", 0))
                if not phone or phone not in active_jt808:
                    json_err("device not connected")
                else:
                    conn = active_jt808[phone]
                    cmd  = build_file_upload_ctrl(
                        phone, conn._next_serial(), serial_n, 2,
                        is_2019=conn._is_2019,
                    )
                    await conn._send(cmd)
                    if serial_n in _upload_status:
                        _upload_status[serial_n].update(status="cancelled", done=True)
                    json_ok({"status": "cancel_sent"})

        # ── FTP API: push DVR config via 0xB050 ──────────────────────────────
        # Example body: {"phone":"...", "params":{"CmdType":"Set","ParamType":"NetFtp",
        #                "Enable":1,"ServersAddr":"34.14.175.79:10003",
        #                "User":"dvr","Pwd":"dvr123"}}
        elif path == "/api/configure" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone = req.get("phone", "")
                if not phone or phone not in active_jt808:
                    json_err("device not connected")
                else:
                    conn     = active_jt808[phone]
                    params   = req.get("params", {})
                    json_str = json.dumps(params)
                    cmd = build_ulv_param_set(
                        phone, conn._next_serial(), json_str, is_2019=conn._is_2019
                    )
                    await conn._send(cmd)
                    json_ok({"status": "sent", "params": params})

        # ── Recordings viewer page ────────────────────────────────────────────
        elif path == "/recordings":
            respond("200 OK", "text/html", RECORDINGS_HTML.encode())

        # ── List FTP-uploaded .265 files ──────────────────────────────────────
        elif path == "/api/sdfiles":
            upload_root = _recordings_dir / "Upload"
            files = []
            if upload_root.exists():
                for f in sorted(upload_root.rglob("*.265"), key=lambda p: p.stat().st_mtime, reverse=True):
                    st = f.stat()
                    files.append({
                        "path":     str(f.relative_to(_recordings_dir)),
                        "name":     f.name,
                        "size":     st.st_size,
                        "modified": st.st_mtime,
                    })
            json_ok({"count": len(files), "files": files})

        # ── Stream an uploaded .265 file via ffmpeg (transcodes to fMP4) ─────
        elif path.startswith("/api/sdvideo/"):
            rel = path[len("/api/sdvideo/"):]
            if ".." in rel:
                respond("400 Bad Request", "text/plain", b"Invalid path")
            else:
                target = (_recordings_dir / rel).resolve()
                if (not str(target).startswith(str(_recordings_dir))
                        or not target.exists()):
                    respond("404 Not Found", "text/plain", b"Not found")
                elif target.suffix not in (".265", ".mp4", ".ts"):
                    respond("400 Bad Request", "text/plain", b"Unsupported file type")
                elif target.stat().st_size == 0:
                    respond("422 Unprocessable Entity", "text/plain",
                            b"File is empty - device connected to FTP but the recording was inaccessible on its SD card")
                else:
                    writer.write(
                        b"HTTP/1.0 200 OK\r\n"
                        b"Content-Type: video/mp4\r\n"
                        b"Cache-Control: no-cache\r\n"
                        b"Access-Control-Allow-Origin: *\r\n\r\n"
                    )
                    await writer.drain()
                    ffcmd = [
                        "ffmpeg", "-f", "hevc", "-i", str(target),
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
                        "-an",
                        "-f", "mp4",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "pipe:1",
                    ]
                    proc = None
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *ffcmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.DEVNULL,
                        )
                        while True:
                            chunk = await asyncio.wait_for(
                                proc.stdout.read(65536), timeout=30
                            )
                            if not chunk:
                                break
                            writer.write(chunk)
                            await asyncio.wait_for(writer.drain(), timeout=10)
                    except Exception as e:
                        log.debug("sdvideo stream error for %s: %s", target.name, e)
                    finally:
                        if proc and proc.returncode is None:
                            proc.kill()
                        try:
                            writer.close()
                        except Exception:
                            pass
                    return  # skip the regular drain + close below

        # ── Start 0x9201 historical playback (device streams via RTP → MJPEG) ─
        elif path == "/api/playback/start" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone    = req.get("phone", "")
                channel  = int(req.get("channel", 1))
                start_s  = req.get("start", "")
                end_s    = req.get("end",   "")
                if not phone:
                    json_err("phone required")
                else:
                    try:
                        start_dt = datetime.fromisoformat(start_s) if start_s else datetime(2000, 1, 1)
                        end_dt   = datetime.fromisoformat(end_s)   if end_s   else datetime.now()
                    except ValueError as e:
                        json_err(f"bad datetime: {e}")
                    else:
                      if time.monotonic() < _playback_isolation.get((phone, channel), 0):
                        # A retry/finalize task is already running for this channel —
                        # calling this endpoint again (e.g. polling while the device is
                        # offline) must NOT spawn a duplicate task or reset the recorder.
                        json_ok({"status": "already_running",
                                 "message": "a playback session for this phone/channel is already active"})
                      else:
                        # Build the command bytes (we need server_ip and jt1078_port)
                        conn = active_jt808.get(phone)
                        srv_ip   = conn.server_ip  if conn else _ftp_srv.server_ip if _ftp_srv else ""
                        jt1078_p = conn.jt1078_port if conn else 10001
                        is_2019  = conn._is_2019    if conn else True
                        serial   = conn._next_serial() if conn else 1

                        cmd = build_playback_request(
                            phone=phone, serial=serial,
                            server_ip=srv_ip,
                            tcp_port=jt1078_p,
                            udp_port=0,
                            channel=channel,
                            start_time=start_dt,
                            end_time=end_dt,
                            av_type=1,
                            is_2019=is_2019,
                        )

                        # Suppress live-view re-requests for this channel for the
                        # duration of the clip + retry buffer, so the recorder isn't
                        # fed a mix of live and historical frames.
                        _RETRY_BUFFER_S = 60
                        clip_seconds = max((end_dt - start_dt).total_seconds(), 0)
                        deadline = time.monotonic() + clip_seconds + _RETRY_BUFFER_S
                        _playback_isolation[(phone, channel)] = deadline

                        # Reset any existing recorder for this channel so the new
                        # file only contains frames from this playback session
                        # (old file, if any, is finalized in the background).
                        mgr = device_streams.get(phone)
                        if mgr is not None and hasattr(mgr, "_raw") and channel in mgr._raw:
                            old_rec = mgr._raw.pop(channel)
                            _spawn_playback_task(old_rec.stop())

                        if conn:
                            # Device currently connected — send immediately
                            try:
                                await conn._send(cmd)
                            except OSError:
                                conn = None  # fall through to queue

                        if not conn:
                            # Device offline — queue for next authentication
                            _queued_cmds.setdefault(phone, []).append(cmd)
                            _playback_sessions[phone] = {"serial": serial, "channel": channel, "done": False, "file": None}
                            log.info("0x9201 queued for next auth: phone=%s ch=%d %s→%s",
                                     phone, channel, start_dt, end_dt)
                            _spawn_playback_task(
                                _playback_retry_and_finalize(phone, channel, start_dt, end_dt, deadline)
                            )
                            json_ok({"serial": serial, "status": "queued",
                                     "message": "device offline — command queued for next connection (~45s)"})
                        else:
                            _playback_sessions[phone] = {"serial": serial, "channel": channel, "done": False, "file": None}
                            log.info("0x9201 TX phone=%s serial=%d ch=%d %s→%s",
                                     phone, serial, channel, start_dt, end_dt)
                            _spawn_playback_task(
                                _playback_retry_and_finalize(phone, channel, start_dt, end_dt, deadline)
                            )
                            json_ok({"serial": serial, "status": "playback_started",
                                     "isolation_seconds": clip_seconds + _RETRY_BUFFER_S})

        # ── Terminal restart (0x8105 command word 0x74) ───────────────────────
        elif path == "/api/restart" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone = req.get("phone", "")
                if not phone:
                    json_err("phone required")
                else:
                    conn = active_jt808.get(phone)
                    serial = conn._next_serial() if conn else 1
                    is_2019 = conn._is_2019 if conn else True
                    # 0x8105 body: command word 0x0074 = restart terminal
                    cmd = build_frame(0x8105, phone, serial, b'\x00\x74', is_2019)
                    if conn:
                        try:
                            await conn._send(cmd)
                            log.info("0x8105 restart sent immediately to %s", phone)
                            json_ok({"status": "sent", "message": "restart command sent to connected device"})
                        except OSError as e:
                            _queued_cmds.setdefault(phone, []).append(cmd)
                            log.info("0x8105 restart queued for %s (send failed: %s)", phone, e)
                            json_ok({"status": "queued", "message": "send failed — queued for next connection"})
                    else:
                        _queued_cmds.setdefault(phone, []).append(cmd)
                        log.info("0x8105 restart queued for %s (device offline)", phone)
                        json_ok({"status": "queued", "message": "device offline — restart queued for next connection (~45s)"})

        # ── Playback session status (done flag + resulting file path) ─────────
        elif path == "/api/playback/status":
            phone = qs.get("phone", [""])[0]
            sess = _playback_sessions.get(phone)
            json_ok(sess if sess is not None else {"error": "no session for phone"})

        # ── Stop 0x9202 historical playback ───────────────────────────────────
        elif path == "/api/playback/stop" and method == "POST":
            try:
                req = json.loads(body_bytes)
            except Exception:
                json_err("invalid JSON body")
            else:
                phone     = req.get("phone", "")
                serial_n  = int(req.get("serial", 0))
                if not phone or phone not in active_jt808:
                    json_err("device not connected")
                else:
                    conn = active_jt808[phone]
                    cmd  = build_playback_ctrl(
                        phone, conn._next_serial(), serial_n, control=2,
                        is_2019=conn._is_2019,
                    )
                    await conn._send(cmd)
                    sess = _playback_sessions.pop(phone, None)
                    if sess is not None:
                        _playback_isolation.pop((phone, sess.get("channel")), None)
                    log.info("0x9202 stop TX phone=%s resp_serial=%d", phone, serial_n)
                    json_ok({"status": "stop_sent"})

        else:
            respond("404 Not Found", "text/plain", b"Not found")

        try:
            await asyncio.wait_for(writer.drain(), timeout=WRITE_TIMEOUT)
        except asyncio.TimeoutError:
            pass

    except Exception as e:
        log.debug("HTTP error: %s", e)
    finally:
        writer.close()


# ─────────────────────────────────────────────────────────────────────────────
#  JT1078 server keepalive — keeps device streaming beyond the initial burst
# ─────────────────────────────────────────────────────────────────────────────

_JT1078_KA_INTERVAL = 5   # seconds between server→device heartbeat packets

def _install_jt1078_keepalive():
    """
    Monkey-patch JT1078Connection.run() to send a 30-byte server heartbeat
    packet every 5 seconds on the JT1078 channel.

    ULV/KN6204/N5 firmware sends a brief keyframe burst then closes the
    connection when the server never responds.  Sending a periodic server-side
    heartbeat (same MAGIC, zero payload) keeps many DVR firmwares connected
    for continuous live streaming instead of just snapshot bursts.
    """
    from jt1078 import MAGIC
    import main as _main

    _orig_run = _main.JT1078Connection.run

    async def _run_with_keepalive(self):
        _seq = 0

        async def _ka_loop():
            nonlocal _seq
            # Wait 3s so the device can send its initial burst uninterrupted,
            # then check if it's still alive and start sending heartbeats.
            await asyncio.sleep(3)
            while True:
                try:
                    _seq = (_seq + 1) & 0xFFFF
                    ts_ms = int(time.monotonic() * 1000) & 0xFFFFFFFFFFFFFFFF
                    # Mirror the device's own status-packet format (PT=6 / datatype=0x30)
                    # so the firmware is more likely to recognise it as a valid server frame.
                    ka = (MAGIC
                          + b'\x81\x86'                     # flags matching device status pkts
                          + struct.pack('>H', _seq)         # sequence
                          + bytes(6)                        # SIM = zeros (server side)
                          + b'\x00'                         # channel 0
                          + b'\x30'                         # data type 0x30 (status)
                          + struct.pack('>Q', ts_ms)        # timestamp ms
                          + b'\x00\x00'                     # I-frame interval
                          + b'\x00\x00'                     # frame interval
                          + b'\x00\x00')                    # payload length = 0
                    self.writer.write(ka)
                    await asyncio.wait_for(self.writer.drain(), timeout=5)
                    log.debug("JT1078 keepalive → %s (seq=%d)", self.peer, _seq)
                except Exception:
                    break
                await asyncio.sleep(_JT1078_KA_INTERVAL)

        ka_task = asyncio.ensure_future(_ka_loop())
        try:
            await _orig_run(self)
        finally:
            ka_task.cancel()
            try:
                await asyncio.wait_for(ka_task, timeout=1)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass

    _main.JT1078Connection.run = _run_with_keepalive
    log.info("JT1078 server keepalive installed (every %ds)", _JT1078_KA_INTERVAL)


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────

async def main():
    global _ftp_srv, _recordings_dir, _raw_capture_dir

    parser = argparse.ArgumentParser(
        description="N9 Dashcam Server — JT808/JT1078/HTTP + FTP SD card retrieval"
    )
    parser.add_argument("--808-port",       type=int, default=6608,    dest="port_808")
    parser.add_argument("--1078-port",      type=int, default=1078,    dest="port_1078")
    parser.add_argument("--http-port",      type=int, default=8080,    dest="port_http")
    parser.add_argument("--ftp-port",       type=int, default=10003,   dest="port_ftp")
    parser.add_argument("--pasv-min",       type=int, default=10004,   dest="pasv_min")
    parser.add_argument("--pasv-max",       type=int, default=10010,   dest="pasv_max")
    parser.add_argument("--ftp-user",       type=str, default="dvr",   dest="ftp_user")
    parser.add_argument("--ftp-pass",       type=str, default="dvr123",dest="ftp_pass")
    parser.add_argument("--recordings-dir", type=str, default="./recordings", dest="rec_dir")
    parser.add_argument("--host",           type=str, default="0.0.0.0")
    parser.add_argument("--server-ip",      type=str, default="")
    args = parser.parse_args()

    server_ip = args.server_ip
    if not server_ip:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("8.8.8.8", 80))
                server_ip = s.getsockname()[0]
            except Exception:
                server_ip = "127.0.0.1"
        log.info("Auto-detected server IP: %s", server_ip)

    _recordings_dir = Path(args.rec_dir).resolve()
    _recordings_dir.mkdir(parents=True, exist_ok=True)

    # EXPERIMENT 2026-07-03: wire raw-channel MP4 recording into every JT1078
    # connection (live AND 0x9201-triggered playback) so we can verify whether
    # historical playback actually delivers historical content.
    _raw_capture_dir = _recordings_dir / "raw_capture"
    _raw_capture_dir.mkdir(parents=True, exist_ok=True)
    global get_device_streams
    get_device_streams = patch_get_device_streams_live_triggered(_raw_capture_dir)

    _load_dvr_configured()
    _install_jt1078_keepalive()

    # Start FTP server
    _ftp_srv = FTPServer(
        host=args.host,
        port=args.port_ftp,
        root_dir=args.rec_dir,
        server_ip=server_ip,
        username=args.ftp_user,
        password=args.ftp_pass,
        on_file_received=_on_file_received,
        pasv_min=args.pasv_min,
        pasv_max=args.pasv_max,
    )
    await _ftp_srv.start()

    # JT808 + JT1078 combined dispatcher (same as main.py but uses FTPJt808Connection)
    async def jt808_dispatcher(reader, writer):
        from jt1078 import MAGIC as JT1078_MAGIC
        try:
            first4 = await asyncio.wait_for(reader.read(4), timeout=10)
        except asyncio.TimeoutError:
            writer.close()
            return
        if not first4:
            writer.close()
            return
        reader.feed_data(first4)
        if first4 == JT1078_MAGIC:
            await JT1078Connection(reader, writer).run()
        else:
            await FTPJt808Connection(reader, writer, server_ip, args.port_1078).run()

    jt808_srv = await asyncio.start_server(
        jt808_dispatcher, host=args.host, port=args.port_808
    )
    jt1078_srv = await asyncio.start_server(
        lambda r, w: JT1078Connection(r, w).run(),
        host=args.host, port=args.port_1078,
    )
    http_srv = await asyncio.start_server(
        http_handler, host=args.host, port=args.port_http,
    )

    rec_dir = Path(args.rec_dir).resolve()
    log.info("=" * 60)
    log.info("JT808  listening on  %s:%d", args.host, args.port_808)
    log.info("JT1078 listening on  %s:%d", args.host, args.port_1078)
    log.info("HTTP   listening on  http://%s:%d", server_ip, args.port_http)
    log.info("FTP    listening on  %s:%d  user=%s", args.host, args.port_ftp, args.ftp_user)
    log.info("PASV   range         %d–%d", args.pasv_min, args.pasv_max)
    log.info("Recordings →         %s", rec_dir)
    log.info("=" * 60)

    async with jt808_srv, jt1078_srv, http_srv:
        await asyncio.gather(
            jt808_srv.serve_forever(),
            jt1078_srv.serve_forever(),
            http_srv.serve_forever(),
            _ftp_srv.serve_forever(),
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Shutting down")
