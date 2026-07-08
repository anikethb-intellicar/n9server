# SD-card retrieval investigation — status

(Note: `README.md` in this folder is an older, generic setup guide and is now
stale in places — wrong ports, wrong file layout. This file is the current,
accurate record of what's actually going on.)

## Goal

Pull video recordings off the SD card of two physical MDVR dashcams (a
KN6204, 4-channel, and an N5, up to 4-channel) over the network, using a
custom Python server (`main_with_ftp.py` + friends) that speaks JT/T808-2019
(device signalling) and JT/T1078-2016 (video transport).

Devices, for reference:
| Device | Phone ID (current) | Phone ID (legacy, inactive since 2026-07-06) |
|---|---|---|
| KN6204 | `00000000000123456789` | `01000000000001234567` |
| N5     | `00000000088556000002` | `01000000000885560000` |

Both ID pairs are the *same* physical unit — confirmed by matching
model/plate in registration logs. The two formats come from how the JT808
phone-number BCD field gets padded depending on protocol version; the DVR's
own `Device ID` setting is just `0123456789` (10 digits).

## The one mechanism that actually works: `0x9201` historical playback

- `0x9205`/`0x1205` (query SD-card file list) and `0x9206`/`0x1206` (FTP-push
  upload trigger) are both **unreliable-to-broken on this firmware** — 0x9206
  has never once returned success across ~14+ spec-correct attempts (treated
  as a dead firmware stub); 0x9205 sometimes completes a round trip but
  reports 0 results even when footage demonstrably exists.
- `0x9201`/`0x9202` (request/control historical playback) is the mechanism
  proven to retrieve real footage — verified repeatedly by reading the DVR's
  own burned-in on-screen timestamp and confirming it's *behind* the file's
  actual write time by the expected margin.
- The server exploits this two ways:
  - **Auto-capture**: on every successful device auth, ask for "the last 6
    minutes, ending 1 minute ago" on one rotating channel — chips away at
    coverage across many short connections instead of needing one long one.
  - **Live-trigger**: the moment a channel is confirmed live (a fresh JT1078
    connection just claimed it), immediately fire the same kind of request —
    targets a connection already proven alive instead of guessing at timing.
  - **Manual**: `POST /api/playback/start` with an explicit `phone`,
    `channel`, `start`, `end` — for pulling any arbitrary historical window,
    not just the last few minutes. Retries every 4s for up to 6 minutes,
    finalizing the recorder once the window's covered or time runs out.
    Check progress via `GET /api/playback/status?phone=...&channel=...`.

## The core, still-unsolved bottleneck: connection instability

The devices repeatedly get stuck in a **register loop** — sending JT808
`0x0100` (register) over and over without ever completing `0x0102` (auth) —
sometimes for minutes at a stretch. Even once authed, JT1078 video
connections routinely last only **~1–90 seconds** before dropping and
reconnecting.

Ruled out as the cause: **weak cellular signal**. Checked directly on the
DVR's own menu — `4G Status: Signal -63 dBm` (Airtel, Quectel EC200A modem),
which is a strong signal. So the churn is either a carrier/APN NAT-timeout
issue or a bug in the device's own JT808 client — not fixable by anything on
our side.

The server has a safety net: if *all* devices are stuck in a register loop
for too long, it auto-restarts itself (`os.execv`, same PID) to force a clean
reconnect. This works, but wipes all in-memory state — see below.

## SD card retention (finally answered, from the DVR's own menu)

`0x9205` couldn't reliably answer "how many days of footage does the card
hold," but the DVR's `Maintenance → Disk` and `Setup → RecSet` screens could:

- Card: 238 GB, exFAT, ~99.7% full (loop/overwrite recording, "Disk
  Override: By capacity").
- 5-minute segments, H265: ch1 ≈56 MB (720p), ch2/ch3 ≈111 MB each (1080p),
  ch4 ≈5 MB (1080p but usually "Video Loss" — no camera plugged into that
  port, so mostly empty).
- ≈280 MB / 5 min across all 4 channels ⇒ ≈79 GB/day ⇒ **≈3 days of rolling
  retention** before the card starts overwriting itself.

Also confirmed: a second CMS server is configured on the device
(`8.222.192.111:6608`) alongside ours (`34.14.175.79:10000`) — this is the
vendor's own (Chinese) factory-default CMS platform, not something we set up.
Benign, but worth knowing the device is technically dual-reporting.

## Fixes made this session

1. **Removed dead `0x9205`/`0x9206` experiment code** that fired on every
   connection for no benefit (confirmed non-functional, see above).
2. **Playback isolation + retry/finalize** (`/api/playback/start`,
   `_playback_retry_and_finalize`) — re-sends `0x9201` every 4s across
   multiple short-lived connections instead of relying on one to survive the
   whole window. Fixed two real bugs in the process: duplicate background
   tasks spawned on repeated polling, and `asyncio.ensure_future()` tasks
   silently vanishing with zero logs because nothing held a reference to them.
3. **Wired `recorder.py` into the live pipeline** — it existed but was never
   actually plugged in; `patch_get_device_streams()` now tees every JT1078
   frame into an MP4 recorder in addition to the live view.
4. **Auto-capture dialed back**: first expanded to fire on *every* channel on
   every burst, which measurably worsened live-view connection churn (both
   requests fight over the same channel-ownership slot). Reverted to
   round-robin — one channel per auth cycle — and live-trigger restricted to
   channel 1 only (the one proven safe).
5. **Fixed real video corruption** (reported as "half the screen is
   white/pink/garbled"). Root-caused in two layers:
   - `main.py` had a `FrameAssembler` meant to reassemble JT1078 packets
     split across `FIRST_FRAG`/`MIDDLE_FRAG`/`LAST_FRAG` — it was
     instantiated but **never actually called**; every packet's raw payload
     went straight to the recorder regardless of fragment state. Wired it in
     properly.
   - The recorder's ffmpeg process runs *continuously per channel*, but
     nothing ever told it when a new, unrelated JT1078 connection took over
     that channel — so independent encoder sessions from different
     connections were getting spliced into one ongoing decode context,
     corrupting the seam. Fixed by overriding `RecordingStreamManager.soft_reset()`
     to finalize and restart the recorder cleanly every time a channel
     changes hands. **Confirmed fixed** by capturing the untouched raw
     `.265` bytes alongside the MP4 and comparing: raw decoded perfectly
     clean, MP4 didn't — proving the bug was in our own re-encode step, not
     the device or the network. Also added a smaller keyframe-confirmation
     gate (don't trust a keyframe until one more frame arrives after it,
     since a keyframe cut short by a connection drop looks identical from
     the recorder's point of view).
6. **Raw `.265`/`.264` files are now saved alongside every MP4** in
   `recordings/raw_capture/<phone>/<date>/raw_ch<N>_<time>.265` — lets any
   future "this looks corrupted" report be checked against the untouched
   original bytes.
7. **Fixed a pre-existing, unrelated download bug**: `/api/video/<phone>/<date>/<file>`
   404'd for *everything* (not something introduced this session) because it
   was missing the `raw_capture/` path segment that the files actually live
   under. Now works for `.mp4`, `.265`, and `.264`.
8. **Fixed a self-collision bug** that was silently preventing "pull older
   footage" requests from ever completing: the auto-capture rotation and the
   live-trigger mechanism both fire their own opportunistic `0x9201` on
   whatever channel they land on, **without checking** whether a manual
   playback session was already using that exact channel. Result: a manual
   request and the server's own automatic requests would evict each other
   off the same channel within about a second, and neither ever held it long
   enough to produce a file. Added the missing `_playback_isolation` checks
   in both burst functions and the live-trigger.
9. **Added visibility for a second, previously-silent bug**: the
   register-loop auto-restart wipes all in-memory state, including any
   playback session mid-retry — but gave zero indication this had happened;
   `/api/playback/status` just quietly started returning `"no session for
   phone"`. Now logs exactly which session got discarded and why, e.g.:
   `Auto-restart is discarding 1 in-progress playback session(s): {...}`.
10. **Stopped auto-capture wasting cycles on cameraless channels**: KN6204's
    channel 4 has no camera physically attached (permanent "Video Loss") —
    confirmed by comparing a day's worth of auto-capture output: 74 attempts
    on ch4 that day, all empty/near-empty, vs 1–2 real files each for ch1–3
    (which do have cameras). Added a `_NO_CAMERA_CHANNELS` map so the
    round-robin skips known-dead channels per device instead of wasting a
    quarter of every device's connection windows on a port with nothing
    plugged in.

## Log evidence — tracing 4 downloaded files back to the protocol exchange

For four real (non-black) MP4s pulled off the KN6204
(`00000000000123456789`) and checked directly, here's the exact TX/RX log
trail that produced each one. This also doubles as a live demonstration of
`0x9205` reliably returning zero results and `0x9206` reliably failing,
every single auth cycle, while `0x9201` keeps working.

**`video_ch1_074006.mp4`** — 07:37–07:40 UTC burst window:
```
07:37:11  Auto-capture 0x9201 queued in burst for ...123456789 (last 6m, ch1)
07:37:12  LIVE-TRIGGERED 0x9201 sent for ...123456789 ch1 (channel just went live)
07:37:13  AV resource list (0x1205) from ...123456789: resp_serial=12 total=0 resources=0
07:37:13  AV resource list (0x1205) from ...123456789: resp_serial=14 total=0 resources=0
07:37:13  Recording start: phone=...123456789 ch=1 → video_ch1_%H%M%S.mp4
```

**`video_ch2_070649.mp4`** — 07:06 UTC burst window:
```
07:06:46  0x9206 TX phone=...123456789 serial=14 ftp=34.14.175.79:10003 user=dvr
          channel=0 start=2026-07-07 00:00:00 end=2026-07-07 07:10:00
07:06:47  0x1206 RX phone=...123456789 serial=14 result=1(failed)   ← explicit failure, not just silence
07:06:47  AV resource list (0x1205) from ...123456789: resp_serial=12 total=0 resources=0
07:06:47  Recording start: phone=...123456789 ch=2 → video_ch2_%H%M%S.mp4
```

**`video_ch3_081859.mp4`** — 08:18 UTC burst window:
```
08:18:40  Auto-capture 0x9201 queued in burst for ...123456789 (last 6m, ch1)
08:18:41  LIVE-TRIGGERED 0x9201 sent for ...123456789 ch1
08:18:43  AV resource list (0x1205) from ...123456789: resp_serial=12 total=0 resources=0
08:18:43  AV resource list (0x1205) from ...123456789: resp_serial=14 total=0 resources=0
08:18:44  Recording start: phone=...123456789 ch=3 → video_ch3_%H%M%S.mp4
```
(this one's Recording start came from ch3's own `0x9101` live-view slot in
the same burst, not the ch1-targeted auto-capture — see the caveat below)

**`video_ch1_114713.mp4`** — 11:47 UTC burst window, the cleanest of the
four (auto-capture's rotating channel and the resulting file match exactly):
```
11:47:06  Auto-capture 0x9201 queued in burst for ...123456789 (last 6m, ch1)
11:47:07  LIVE-TRIGGERED 0x9201 sent for ...123456789 ch1
11:47:10  Recording start: phone=...123456789 ch=1 → video_ch1_114713.mp4
```

**Caveat on attribution**: every burst sends `0x9101` (live view) for all
channels *and* `0x9201` (historical) for one rotating channel, all in the
same TCP write — and both write into the same per-channel recorder
indiscriminately, with no tag on which request produced which frame. So logs
can show you *everything that was sent and received* in a window, but can't
always mechanically prove *which specific command* produced a *specific*
file — ch1's files above are unambiguous (auto-capture explicitly targeted
ch1 right before), but ch2/ch3's files could in principle be `0x9101` live
view instead. The on-screen-timestamp-vs-file-mtime comparison (used
throughout this investigation) remains the reliable way to settle
historical-vs-live regardless of which command's log line you're looking at.

## Confirmed working, end to end

- Physically pulled the SD card twice (card reader → Windows → this server)
  and converted the native `.asf`-container `.265` files (H265 video + PCM
  A-law audio) to MP4 — lossless video remux, audio transcoded to AAC only
  (MP4 can't hold PCM A-law directly). 35 five-minute clips converted across
  both rounds, in `old_recordings/mp4/`.
- Retrieved real historical footage over the network via `0x9201` and
  verified it's genuinely historical (not live) by comparing the DVR's
  burned-in timestamp against the file's actual write time — confirmed
  multiple times, margin matches the requested window each time.

## Still open / not fixable purely from here

- **The register-loop churn itself.** Signal strength is good, so this is
  either a carrier/APN NAT-timeout issue or a bug in the device's JT808
  client — outside what a server-side fix can reach.
- **Pulling footage older than a few minutes back reliably.** Protocol-wise
  and server-wise this now works correctly (self-collision fixed, verified
  via logs) — but it still needs a JT1078 connection that survives long
  enough, and right now register loops are recurring roughly every 3 minutes
  for both devices, faster than the 6-minute playback retry window. Not a
  design problem, just bad luck on timing; worth retrying when the
  connection looks calmer.
- **`0x9205` SD-card listing** remains unreliable enough that it can't be
  trusted as a source of truth for "what's on the card" — the DVR's own menu
  screens are more reliable for that right now.
- **`0x9206`/`0x1206` FTP-push** — confirmed dead firmware stub, likely worth
  reporting to the vendor as a bug rather than continuing to work around it.
