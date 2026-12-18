# gv-capture

Captures the I-O DATA GV-USB2 (Linux gvusb2 driver) to FFV1 lossless 4:2:2 mkv
with a live preview window and audio monitor, on a PipeWire/KDE desktop.

## Usage (on the capture host)

    python3 gv-capture.py [outfile.mkv] [PAL|NTSC] [mono]

- default output: `~/Videos/gv-<timestamp>.mkv`
- audio keeps the source layout by default; pass `mono` to mix both channels down
- stop with Ctrl-C, `kill`, or by closing the preview window — the mkv is finalized cleanly
- preview goes through a v4l2loopback device (/dev/video0, "OBS Virtual Camera"), shown
  uncropped at the device's own geometry (720x576 PAL / 720x486 NTSC)
- PAL recordings are cropped 720x576 -> 720x566 (rows 0-6 and 575 are always blanked)
- if the loopback is already in use (OBS virtual camera), or ffplay is missing, the
  preview is skipped with a warning and the recording still happens
- an existing output file is never overwritten: the run refuses to start instead
- exit status: `0` finalized, `1` refused to start or capture failed/truncated,
  `2` bad usage

Device overrides, when the names below move (udev renumbering, a different card):

    GV_VIDEO=/dev/video3     # capture device (gvusb2); unset = discovered from /dev
    GV_PREVIEW=/dev/video0   # v4l2loopback preview sink, empty to disable
    GV_AUDIO=alsa_input...   # pulse source; falls back to another "GV-USB2" source
    GV_SINK=alsa_output...   # monitor sink; default is pulse's default sink

## Audio

The GV-USB2 delivers **stereo** audio; whether both channels carry signal depends on
what is wired into it (a mono source feeding one input shows up on one channel only,
with the other at the noise floor).

- default: the source layout is recorded as-is, so nothing is mixed or lost
- `mono`: a normal downmix of both channels. Measured on this card's pulse stream:
  both channels carrying the same signal stays at the same level, a signal on one
  channel alone comes out 6 dB lower (that is what averaging does)
- the monitor gets the same treatment as the file, so in `mono` both speakers play
- the monitor is a **separate ffmpeg process**: if it dies (sink unplugged, wrong name)
  the recording keeps going and you get one warning
- its sink is selected with `PULSE_SINK` in its environment — ffmpeg's pulse *output*
  ignores the device in the URL and would always play to the default sink
- monitoring is skipped when `GV_SINK` is the sink behind `GV_AUDIO`, which would howl
- at the end the audio track is sampled: a silent one is reported, and a dead/silent
  track is never discovered days later

## Requirements

gvusb2 kernel driver, ffmpeg + ffprobe (ffv1), v4l-utils, ffplay (with SDL/x11),
PipeWire (audio capture + monitor), psmisc (`fuser`, to spot a busy loopback —
optional, without it a busy loopback makes ffmpeg fail instead of skipping the preview).

## Checks

    python3 tests/test_gv_capture.py        # offline: args, command shape, failure paths
    python3 tests/test_audio.py             # on the capture host: audio, to the dB (~4 min)
    python3 tests/test_integration.py       # on the capture host: real captures (~3 min)
    python3 tests/test_integration.py --quick t_pal_mono   # shorter / single test
