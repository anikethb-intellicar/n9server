"""
ULV Network Protocol — FTP file retrieval extensions for JT808.

Message IDs:
  0x9205  platform → device   Query AV resource list from SD card
  0x1205  device → platform   AV resource list response
  0x9206  platform → device   File upload instruction (inline FTP credentials)
  0x1206  device → platform   File upload completion notice
  0x9207  platform → device   File upload control (pause/resume/cancel)
  0xB050  platform → device   ULV parameter Get/Set (JSON-encoded config)
  0xB051  device → platform   ULV parameter response
"""

import logging
import struct
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from jt808 import build_frame

log = logging.getLogger("ftp_proto")


# ── Message IDs ───────────────────────────────────────────────────────────────
MSG_QUERY_AV_RESOURCE = 0x9205
MSG_AV_RESOURCE_LIST  = 0x1205
MSG_FILE_UPLOAD_CMD   = 0x9206
MSG_FILE_UPLOAD_DONE  = 0x1206
MSG_FILE_UPLOAD_CTRL  = 0x9207
MSG_ULV_PARAM_SET     = 0xB050
MSG_ULV_PARAM_RESP    = 0xB051


# ── BCD helpers ───────────────────────────────────────────────────────────────

def _dt_to_bcd(dt: datetime) -> bytes:
    """Encode datetime to 6-byte BCD YYMMDDHHMMSS."""
    parts = [dt.year % 100, dt.month, dt.day, dt.hour, dt.minute, dt.second]
    return bytes(((n // 10) << 4) | (n % 10) for n in parts)


def _bcd_to_dt(b: bytes) -> Optional[datetime]:
    """Decode 6-byte BCD YYMMDDHHMMSS to datetime, or None on invalid data."""
    if len(b) < 6:
        return None
    try:
        yr = (b[0] >> 4) * 10 + (b[0] & 0xF)
        mo = (b[1] >> 4) * 10 + (b[1] & 0xF)
        dy = (b[2] >> 4) * 10 + (b[2] & 0xF)
        hh = (b[3] >> 4) * 10 + (b[3] & 0xF)
        mm = (b[4] >> 4) * 10 + (b[4] & 0xF)
        ss = (b[5] >> 4) * 10 + (b[5] & 0xF)
        return datetime(2000 + yr, max(1, mo), max(1, dy), hh, mm, ss)
    except (ValueError, OverflowError):
        return None


# ── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class AVResource:
    channel:     int
    start_time:  datetime
    end_time:    datetime
    alarm_sign:  int
    res_type:    int
    stream_type: int
    memory_type: int
    file_size:   int


@dataclass
class AVResourceList:
    resp_serial: int
    total:       int
    resources:   list   # list[AVResource]


# ── Command builders ─────────────────────────────────────────────────────────

def build_query_av_resource(
    phone: str, serial: int,
    channel: int,
    start_time: datetime,
    end_time: datetime,
    alarm_sign: int = 0,
    resource_type: int = 0,
    stream_type: int = 0,
    memory_type: int = 0,
    is_2019: bool = False,
) -> bytes:
    """0x9205 — query SD card recording list.

    Body (24 bytes):
      channel(1) | start_bcd(6) | end_bcd(6) | alarm_sign(8) |
      res_type(1) | stream_type(1) | memory_type(1)
    """
    body = struct.pack(
        ">B6s6sQBBB",
        channel & 0xFF,
        _dt_to_bcd(start_time),
        _dt_to_bcd(end_time),
        alarm_sign & 0xFFFFFFFFFFFFFFFF,
        resource_type & 0xFF,
        stream_type & 0xFF,
        memory_type & 0xFF,
    )
    return build_frame(MSG_QUERY_AV_RESOURCE, phone, serial, body, is_2019)


def build_file_upload_cmd(
    phone: str, serial: int,
    ftp_host: str, ftp_port: int,
    ftp_user: str, ftp_pass: str,
    upload_path: str,
    channel: int,
    start_time: datetime, end_time: datetime,
    alarm_sign: int = 0,
    resource_type: int = 0,
    stream_type: int = 0,
    storage: int = 0,
    conditions: int = 0b111,
    is_2019: bool = False,
) -> bytes:
    """0x9206 — instruct device to FTP-upload matching recordings to our server.

    The FTP credentials are embedded directly in this message; the DVR uses
    them to connect to our FTP server.  The device's own FtpSet settings are
    NOT used, so the user never needs to change FtpSet on the device screen.

    Body (variable length):
      len(host)(1)+host | port(2) | len(user)(1)+user | len(pass)(1)+pass |
      len(path)(1)+path | channel(1) | start(6) | end(6) | alarm(8) |
      res_type(1) | stream(1) | storage(1) | conditions(1)
    """
    h = ftp_host.encode("ascii")
    u = ftp_user.encode("ascii")
    p = ftp_pass.encode("ascii")
    d = upload_path.encode("ascii")
    body = (
        bytes([len(h)]) + h +
        struct.pack(">H", ftp_port) +
        bytes([len(u)]) + u +
        bytes([len(p)]) + p +
        bytes([len(d)]) + d +
        struct.pack(
            ">B6s6sQBBBB",
            channel & 0xFF,
            _dt_to_bcd(start_time),
            _dt_to_bcd(end_time),
            alarm_sign & 0xFFFFFFFFFFFFFFFF,
            resource_type & 0xFF,
            stream_type & 0xFF,
            storage & 0xFF,
            conditions & 0xFF,
        )
    )
    log.info(
        "0x9206 TX phone=%s serial=%d ftp=%s:%d user=%s pass=%s path=%s "
        "channel=%d start=%s end=%s alarm_sign=%d resource_type=%d "
        "stream_type=%d storage=%d conditions=0x%02X",
        phone, serial, ftp_host, ftp_port, ftp_user, ftp_pass, upload_path,
        channel & 0xFF, start_time, end_time, alarm_sign,
        resource_type & 0xFF, stream_type & 0xFF, storage & 0xFF, conditions & 0xFF,
    )
    return build_frame(MSG_FILE_UPLOAD_CMD, phone, serial, body, is_2019)


def build_file_upload_ctrl(
    phone: str, serial: int,
    resp_serial: int,
    control: int,
    is_2019: bool = False,
) -> bytes:
    """0x9207 — file upload control.

    control: 0=pause, 1=resume, 2=cancel
    Body: resp_serial(2) | control(1)
    """
    body = struct.pack(">HB", resp_serial, control)
    return build_frame(MSG_FILE_UPLOAD_CTRL, phone, serial, body, is_2019)


def build_ulv_param_set(
    phone: str, serial: int,
    json_str: str,
    is_2019: bool = False,
) -> bytes:
    """0xB050 — ULV parameter Get/Set (JSON-encoded DVR configuration).

    Body: type(4)=0 | param_len(4) | json_utf8
    """
    payload = json_str.encode("utf-8")
    body = struct.pack(">II", 0, len(payload)) + payload
    return build_frame(MSG_ULV_PARAM_SET, phone, serial, body, is_2019)


def build_ulv_param_get(
    phone: str, serial: int,
    param_type: str,
    is_2019: bool = False,
) -> bytes:
    """0xB050 with CmdType=Get — query current DVR config for the given ParamType.

    Device should respond with 0xB051 containing JSON of current settings.
    """
    import json as _json
    cfg = {"CmdType": "Get", "ParamType": param_type}
    payload = _json.dumps(cfg).encode("utf-8")
    body = struct.pack(">II", 0, len(payload)) + payload
    return build_frame(MSG_ULV_PARAM_SET, phone, serial, body, is_2019)


# ── Response parsers ──────────────────────────────────────────────────────────

def parse_av_resource_list(body: bytes) -> Optional[AVResourceList]:
    """Parse 0x1205 — AV resource list from device SD card.

    Header: resp_serial(2) | total(4)  = 6 bytes
    Each item (28 bytes):
      channel(1) | start_bcd(6) | end_bcd(6) | alarm_sign(8) |
      res_type(1) | stream_type(1) | mem_type(1) | file_size(4)
    """
    if len(body) < 6:
        return None
    resp_serial = struct.unpack_from(">H", body, 0)[0]
    total       = struct.unpack_from(">I", body, 2)[0]
    resources   = []
    ITEM = 28
    offset = 6
    while offset + ITEM <= len(body):
        channel    = body[offset]
        start_dt   = _bcd_to_dt(body[offset + 1 : offset + 7])
        end_dt     = _bcd_to_dt(body[offset + 7 : offset + 13])
        alarm_sign = struct.unpack_from(">Q", body, offset + 13)[0]
        res_type   = body[offset + 21]
        stream_t   = body[offset + 22]
        mem_t      = body[offset + 23]
        file_size  = struct.unpack_from(">I", body, offset + 24)[0]
        resources.append(AVResource(
            channel=channel,
            start_time=start_dt or datetime(2000, 1, 1),
            end_time=end_dt     or datetime(2000, 1, 1),
            alarm_sign=alarm_sign,
            res_type=res_type,
            stream_type=stream_t,
            memory_type=mem_t,
            file_size=file_size,
        ))
        offset += ITEM
    return AVResourceList(resp_serial=resp_serial, total=total, resources=resources)


def parse_file_upload_done(body: bytes) -> Optional[tuple]:
    """Parse 0x1206 — file upload completion notice.

    Body: resp_serial(2) | result(1)
    Returns (resp_serial: int, success: bool) or None.
    """
    if len(body) < 3:
        return None
    resp_serial = struct.unpack_from(">H", body, 0)[0]
    success = body[2] == 0
    return (resp_serial, success)


def parse_ulv_param_resp(body: bytes) -> Optional[tuple]:
    """Parse 0xB051 — device response to 0xB050 parameter set/get.

    Body: reply_serial(2) | param_len(4) | json_utf8
    Returns (reply_serial: int, json_str: str) or None.
    """
    if len(body) < 6:
        return None
    reply_serial = struct.unpack_from(">H", body, 0)[0]
    param_len    = struct.unpack_from(">I", body, 2)[0]
    if len(body) < 6 + param_len:
        return None
    return (reply_serial, body[6 : 6 + param_len].decode("utf-8", errors="replace"))
