#!/usr/bin/env python3
"""
check_recordings.py — find new files under recordings/raw_capture/, read the
DVR's own on-screen timestamp out of each one via OCR, and report whether it's
genuinely historical SD-card footage or just live view that got swept up.

Usage:
  python3 check_recordings.py              # show only files not seen before
  python3 check_recordings.py --all        # re-check every file, ignore state
  python3 check_recordings.py --live-ok N  # frames within N minutes of file
                                            # mtime count as "live" (default 3)

State is kept in recordings/.check_recordings_state.json so re-running only
reports newly-arrived files — safe to put on a cron/loop.
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECORDINGS_DIR = Path(__file__).parent / "recordings" / "raw_capture"
STATE_FILE = Path(__file__).parent / "recordings" / ".check_recordings_state.json"

# Crop is tuned for this DVR's 1280x720 overlay: date+time sits in the top-left
# corner, "No Login" directly below it — cropped tight to exclude that line.
CROP = "crop=420:55:0:0,scale=2100:275,format=gray"
THRESHOLDS = (200, 180, 220, 160, 240)  # tried in order until one parses

TS_RE = re.compile(r"(\d{4})\D?(\d{2})\D?(\d{2}).{0,6}?(\d{2})\D?(\d{2})\D?(\d{2})")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


REVIEW_DIR = Path(__file__).parent / "recordings" / ".ocr_review"


def ocr_timestamp(video_path: Path) -> tuple[datetime | None, Path | None]:
    """Extract the first frame, OCR the on-screen clock.

    Returns (datetime, None) on success, or (None, saved_frame_path) on
    failure — the frame is kept under recordings/.ocr_review/ so a failed
    read can be glanced at without re-running ffmpeg.
    """
    frame_png = Path("/tmp") / f"_ocrframe_{video_path.stem}.png"
    cropped_png = Path("/tmp") / f"_ocrcropped_{video_path.stem}.png"
    thresh_png = Path("/tmp") / f"_ocrthresh_{video_path.stem}.png"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-frames:v", "1", str(frame_png)],
            capture_output=True, timeout=20,
        )
        if not frame_png.exists():
            return None, None

        # Split into two passes: chaining crop+scale+lut in one -vf string
        # breaks (mis-sizes the output) for single-PNG image2 input.
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(frame_png), "-vf", CROP, str(cropped_png)],
            capture_output=True, timeout=20,
        )
        if not cropped_png.exists():
            return None, _save_for_review(frame_png, video_path)

        for th in THRESHOLDS:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(cropped_png), "-vf",
                 f"lut=y='if(gt(val,{th}),0,255)'", str(thresh_png)],
                capture_output=True, timeout=20,
            )
            result = subprocess.run(
                ["tesseract", str(thresh_png), "stdout", "--psm", "7",
                 "-c", "tessedit_char_whitelist=0123456789/:"],
                capture_output=True, text=True, timeout=20,
            )
            text = result.stdout.strip()
            m = TS_RE.search(text)
            if m:
                y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
                try:
                    return datetime(y, mo, d, hh, mm, ss), None
                except ValueError:
                    continue
        return None, _save_for_review(frame_png, video_path)
    finally:
        frame_png.unlink(missing_ok=True)
        cropped_png.unlink(missing_ok=True)
        thresh_png.unlink(missing_ok=True)


def _save_for_review(frame_png: Path, video_path: Path) -> Path:
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    dest = REVIEW_DIR / f"{video_path.stem}.png"
    dest.write_bytes(frame_png.read_bytes())
    return dest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="re-check every file, ignore state")
    ap.add_argument("--live-ok", type=float, default=3.0,
                     help="minutes of drift from file mtime still counted as 'live' (default 3)")
    ap.add_argument("--limit", type=int, default=20,
                     help="max files to process per run, oldest-new first (default 20) "
                          "— keeps CPU/disk use bounded on a shared box; re-run to continue")
    args = ap.parse_args()

    if not RECORDINGS_DIR.exists():
        print(f"No recordings directory at {RECORDINGS_DIR}")
        return

    state = {} if args.all else load_state()
    files = sorted(RECORDINGS_DIR.glob("*/*/*.mp4"))
    new_files = [f for f in files if str(f) not in state]

    if not new_files:
        print("No new recordings since last check.")
        return

    remaining = max(len(new_files) - args.limit, 0)
    batch = new_files[: args.limit]
    print(f"{len(new_files)} new file(s); processing {len(batch)} now"
          + (f" ({remaining} left — re-run to continue)" if remaining else "") + "\n")

    for f in batch:
        mtime_utc = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc).replace(tzinfo=None)
        mtime_ist = mtime_utc + timedelta(hours=5, minutes=30)
        size_kb = f.stat().st_size / 1024

        ts, review_frame = ocr_timestamp(f)
        rel = f.relative_to(RECORDINGS_DIR)

        if ts is None:
            verdict = f"OCR FAILED — see {review_frame}" if review_frame else "OCR FAILED"
        else:
            drift_min = abs((mtime_ist - ts).total_seconds()) / 60
            verdict = "LIVE" if drift_min <= args.live_ok else f"HISTORICAL ({drift_min:.0f} min before capture)"

        print(f"{rel}")
        print(f"  size: {size_kb:.0f} KB   file written (IST): {mtime_ist:%Y-%m-%d %H:%M:%S}")
        print(f"  on-screen timestamp: {ts if ts else '(unreadable)'}")
        print(f"  verdict: {verdict}\n")

        state[str(f)] = {"checked_at": datetime.now().isoformat(), "verdict": verdict}

    save_state(state)


if __name__ == "__main__":
    main()
