#!/usr/bin/env python3
"""GV-USB2 FFV1 lossless capture + live preview window + audio monitor.

usage: gv-capture.py [outfile.mkv] [PAL|NTSC] [mono]
  - audio keeps the source layout by default; pass "mono" to mix both channels down
  - stop = Ctrl-C, SIGTERM, SIGHUP or close the preview window; the mkv is finalized cleanly
  - outputs: mkv file, plus raw UYVY -> v4l2loopback /dev/video0 for the preview window
  - the audio monitor is its own ffmpeg, so its death never stops the recording
  - the capture device is discovered from /dev; GV_VIDEO names one explicitly
  - env: GV_VIDEO, GV_PREVIEW, GV_AUDIO, GV_SINK (monitor sink; default = pulse's default)

exit: 0 = finalized and the mkv is non-empty, 1 = refused to start / capture failed,
      2 = bad usage
"""
import glob
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

VIDEO_USER = "GV_VIDEO" in os.environ  # explicit config beats discovery
VIDEO = os.environ.get("GV_VIDEO", "/dev/video3")
PREVIEW_USER = "GV_PREVIEW" in os.environ
PREVIEW = os.environ["GV_PREVIEW"] if PREVIEW_USER else "/dev/video0"
AUDIO = os.environ.get(
    "GV_AUDIO",
    "alsa_input.usb-I-O_DATA_I-O_DATA_GV-USB2_000000000000001-02.stereo-fallback")
SINK = os.environ.get("GV_SINK", "")  # empty = whatever pulse calls the default

PROFILES = {
    # PAL: rows 0-6 and 575 are blanked (TW9910 delivers 576, ~568 active)
    "PAL": {"size": "720x576", "fps": "25",
            "vf": "setfield=tff,crop=720:566:0:8", "recsize": "720x566"},
    "NTSC": {"size": "720x486", "fps": "29.97", "vf": "setfield=tff", "recsize": "720x486"},
}
STOP_TIMEOUT = 120  # seconds to let ffmpeg write the trailer before we force it
GRACEFUL_RC = (0, 130, 255, -signal.SIGINT, -signal.SIGTERM, -signal.SIGHUP)
# Mono mixing. ffmpeg's -ac 1 is not an honest average in this pipeline: measured
# -3 dB for a signal on one channel only and +3 dB for common-mode content (which
# clips at full scale). Be explicit instead, and only when there are two channels.
MONO_AVERAGE = ["-af", "pan=mono|c0=0.5*c0+0.5*c1"]
MONO_FALLBACK = ["-ac", "1"]  # unknown layout: let ffmpeg cope with any channel count


def mono_args(channels):
    """Arguments that mix a source down to mono without losing or boosting level."""
    if channels is None:
        return list(MONO_FALLBACK)
    if channels == 2:
        return list(MONO_AVERAGE)
    return []  # already mono: nothing to mix

GEO_RE = re.compile(r"Width/Height\s*:\s*(\d+)/(\d+)")
GV_CARD_RE = re.compile(r"GV-?USB2", re.I)  # driver: gvusb2, card: GV-USB2
LOOPBACK_RE = re.compile(r"v4l2 ?loopback", re.I)  # driver name, spaced either way


def die(msg, code=1):
    print(f"gv-capture: {msg}", file=sys.stderr)
    sys.exit(code)


def usage(code=2):
    print(__doc__.strip() if code == 0 else "usage: gv-capture.py [outfile.mkv] "
          "[PAL|NTSC] [mono]", file=sys.stdout if code == 0 else sys.stderr)
    sys.exit(code)


def parse_args(argv):
    out, std, stereo, std_set = None, "PAL", True, False  # layout untouched by default
    for a in argv:
        if a in ("-h", "--help"):
            usage(0)
        elif a.upper() in PROFILES:
            if std_set:
                usage()  # two standards: ambiguous, don't guess
            std, std_set = a.upper(), True
        elif a.lower() in ("stereo", "mono"):
            stereo = a.lower() == "stereo"  # "stereo" is accepted for symmetry
        elif a.startswith("-"):
            usage()
        elif out is None:
            out = a
        else:
            usage()
    return out, std, stereo


def parse_geometry(fmt_dump):
    """(width, height) from `v4l2-ctl --get-fmt-video` output, or None."""
    m = GEO_RE.search(fmt_dump)
    return (int(m.group(1)), int(m.group(2))) if m else None


def v4l2_info(dev):
    r = subprocess.run(["v4l2-ctl", "-d", dev, "--info"],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def v4l2_fmt(dev):
    r = subprocess.run(["v4l2-ctl", "-d", dev, "--get-fmt-video"],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def audio_source():
    """Configured source, or another GV-USB2 one, or fail with the list of sources."""
    if not shutil.which("pactl"):
        return AUDIO  # cannot verify without pactl; trust the config
    r = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True)
    if r.returncode != 0:
        return AUDIO
    names = [line.split()[1] for line in r.stdout.splitlines() if len(line.split()) > 1]
    if AUDIO in names or not names:
        return AUDIO
    gv = [n for n in names if "GV-USB2" in n.upper()]
    if gv:
        print(f"note: using audio source {gv[0]}", file=sys.stderr)
        return gv[0]
    die(f"no GV-USB2 audio source (set GV_AUDIO). available: {', '.join(names)}")


def source_channels(name):
    """Channel count of a pulse source, or None when it cannot be determined."""
    if not shutil.which("pactl"):
        return None
    r = subprocess.run(["pactl", "list", "sources"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    block, wanted = [], None
    for line in r.stdout.splitlines():
        if line.startswith("Source #"):
            block = []
        block.append(line)
        if line.strip() == f"Name: {name}":
            wanted = block
    if wanted is None:
        return None
    m = re.search(r"Sample Specification:\s*\w+ (\d+)ch", "\n".join(wanted))
    return int(m.group(1)) if m else None


def default_sink():
    """(sink, note) for the audio monitor; sink is None when there is nowhere to play."""
    if not shutil.which("pactl"):
        return SINK or "default", None
    r = subprocess.run(["pactl", "list", "short", "sinks"], capture_output=True, text=True)
    if r.returncode != 0:
        return SINK or "default", None
    names = [line.split()[1] for line in r.stdout.splitlines() if len(line.split()) > 1]
    if SINK:
        if SINK in names:
            return SINK, None
        return None, f"GV_SINK={SINK} is not an audio sink; audio monitor disabled"
    if not names:
        return None, "no audio sink found; audio monitor disabled"
    d = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True)
    sink = d.stdout.strip() if d.returncode == 0 else ""
    return (sink if sink in names else "default"), None


def check_space(path):
    p = Path(path).parent
    while not p.exists() and p != p.parent:
        p = p.parent
    free = shutil.disk_usage(p).free / 2 ** 30
    if free < 1:
        die(f"only {free:.1f} GiB free on {p}; FFV1 4:2:2 needs tens of GiB per hour")
    if free < 20:
        print(f"warning: only {free:.1f} GiB free on {p}; FFV1 4:2:2 uses tens of GiB/hour",
              file=sys.stderr)


def resolve_video():
    """The video node: the configured one, else the only GV-USB2 one on /dev.

    USB renumbering (hub order, plug order, boot order) moves the card across
    the videoN names; the audio source is already followed, so follow this too.
    """
    if VIDEO_USER or not shutil.which("v4l2-ctl"):
        return VIDEO  # explicit config, or nothing to probe with: the config decides
    if GV_CARD_RE.search(v4l2_info(VIDEO)):
        return VIDEO
    found = [d for d in sorted(glob.glob("/dev/video[0-9]*"),
                               key=lambda p: int(re.search(r"\d+$", p).group()))
             if GV_CARD_RE.search(v4l2_info(d))]
    if found:
        if len(found) > 1:
            print(f"warning: several GV-USB2 video devices: {', '.join(found)}; "
                  f"set GV_VIDEO to pick", file=sys.stderr)
        print(f"note: using video device {found[0]} ({VIDEO} is not a GV-USB2)",
              file=sys.stderr)
        return found[0]
    return VIDEO  # no GV-USB2 anywhere: keep the config and let preflight explain


def resolve_preview():
    """The loopback node: the configured one, else the only v4l2loopback one.

    The default /dev/video0 is often a webcam instead (or the loopback sits
    elsewhere because the capture card took lower numbers); a non-loopback node
    only makes ffmpeg die, so follow the card type rather than the name.
    """
    if PREVIEW_USER or not PREVIEW or not shutil.which("v4l2-ctl"):
        return PREVIEW  # explicit, disabled, or unprobed: the config decides
    if LOOPBACK_RE.search(v4l2_info(PREVIEW)):
        return PREVIEW
    found = [d for d in sorted(glob.glob("/dev/video[0-9]*"),
                               key=lambda p: int(re.search(r"\d+$", p).group()))
             if LOOPBACK_RE.search(v4l2_info(d))]
    if found:
        print(f"note: using preview device {found[0]} ({PREVIEW} is not a loopback)",
              file=sys.stderr)
        return found[0]
    return PREVIEW  # no loopback anywhere: keep the config, "no preview" handles it


def preflight(out):
    for tool in ("ffmpeg", "ffprobe", "v4l2-ctl"):
        if not shutil.which(tool):
            die(f"{tool} not found in PATH")
    if not os.path.exists(VIDEO):
        die(f"capture device {VIDEO} missing (set GV_VIDEO)")
    if Path(out).exists():
        die(f"{out} already exists; move it or pass another name")
    check_space(out)


def desktop_env():
    # so the preview window lands on the KDE session even when launched via ssh
    rd = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    os.environ.setdefault("WAYLAND_DISPLAY", "wayland-1")
    os.environ.setdefault("DISPLAY", ":0")
    if not os.environ.get("XAUTHORITY"):
        xs = sorted(glob.glob(f"{rd}/xauth_*"))
        if xs:
            os.environ["XAUTHORITY"] = xs[0]
    os.environ.setdefault("SDL_VIDEODRIVER", "x11")  # SDL here has no wayland backend


def monitor_cmd(src, sink, mono):
    """The audio monitor, as a separate process from the recorder.

    ffmpeg's pulse *output* ignores the device in the URL and always plays to the
    default sink, so the sink is selected with PULSE_SINK in the environment.
    """
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin",
           "-f", "pulse", "-i", src]
    cmd += mono
    return cmd + ["-c:a", "pcm_s16le", "-f", "pulse", sink]


def start_monitor(src, sink, mono):
    env = dict(os.environ)
    if sink != "default":
        env["PULSE_SINK"] = sink
    try:
        return subprocess.Popen(monitor_cmd(src, sink, mono), env=env,
                                stdin=subprocess.DEVNULL)
    except OSError as e:
        print(f"warning: cannot start the audio monitor: {e}", file=sys.stderr)
        return None


def monitor_feedback(sink, src):
    """True when monitoring would play into the sink it records from: a howl loop."""
    return bool(sink) and src.endswith(".monitor") and src[:-len(".monitor")] == sink


def check_monitor(state):
    """Report a dead audio monitor once. It must never stop the recording.

    A monitor that went away because we are stopping is expected, not news.
    """
    mon = state.get("monitor")
    if mon is None or state.get("monitor_warned") or state.get("stopping"):
        return
    if mon.poll() is None:
        return
    state["monitor_warned"] = True
    print(f"warning: audio monitor stopped (exit {mon.returncode}); recording continues",
          file=sys.stderr)


def media_duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return None


def audio_peak(path, at):
    """Peak level in dB of ~2 s of the recorded audio, or None if there is no audio."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info",
                        "-ss", f"{at:.3f}", "-t", "2", "-i", str(path), "-map", "0:a:0",
                        "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", r.stderr)
    if not m:
        return None
    return float("-inf") if m.group(1) == "-inf" else float(m.group(1))


def ffmpeg_cmd(out, std, mono, prof, src, preview):
    ff_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-n",
        "-f", "v4l2", "-video_size", prof["size"], "-pix_fmt", "uyvy422", "-i", VIDEO,
        "-f", "pulse", "-i", src,
        "-vf", prof["vf"],
        # output 1: file
        "-map", "0:v", "-map", "1:a",
        "-c:v", "ffv1", "-level", "3", "-threads", "4", "-pix_fmt", "yuv422p",
        "-c:a", "aac", "-b:a", "256k",
    ]
    ff_cmd += mono
    ff_cmd += ["-f", "matroska", out]
    if preview:  # output 2: loopback preview (unfiltered, i.e. full frame geometry)
        ff_cmd += ["-map", "0:v", "-c:v", "rawvideo", "-pix_fmt", "uyvy422",
                   "-f", "v4l2", PREVIEW]
    return ff_cmd


def preview_free(dev):
    """False when another process holds the loopback (OBS virtual camera, a player).

    ffmpeg dies outright if it cannot claim the loopback, so check before using it.
    """
    if not shutil.which("fuser"):
        return True
    return subprocess.run(["fuser", "-s", dev], capture_output=True).returncode != 0


def wait_preview(ff, timeout=10.0):
    """Device geometry once the ffmpeg writer has claimed the loopback, else None."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if ff.poll() is not None:
            return None
        dump = v4l2_fmt(PREVIEW)
        if "UYVY" in dump.upper():
            return parse_geometry(dump)
        time.sleep(0.25)
    return None


def wait_player(p, ff, state):
    """Wait for ffplay, but put it down if it wedges (no writer left, or stopping).

    A dead ffmpeg leaves ffplay blocked on the loopback rather than exiting: its
    window stays up frozen and we would never finalize the mkv.
    """
    while True:
        try:
            return p.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        except KeyboardInterrupt:
            return None
        check_monitor(state)  # the preview loop is where we mostly sit
        if ff.poll() is not None or state["stopping"]:
            p.terminate()
            try:
                return p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                return p.wait()


def play(geo, std, state, ff):
    """Run ffplay until it exits; one retry if it raced the writer.

    Returns True when the capture should stop with it (window closed, or we were
    signalled), False when the preview never came up at all.
    """
    gw, gh = geo
    cmd = ["ffplay", "-hide_banner", "-loglevel", "error",
           "-fflags", "nobuffer", "-framedrop",
           "-window_title", f"GV-USB2 monitor ({std})",
           "-f", "v4l2", "-pixel_format", "uyvy422",
           "-video_size", f"{gw}x{gh}", "-i", PREVIEW]
    for _ in (1, 2):
        started = time.monotonic()
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
        state["player"] = p
        try:
            rc = wait_player(p, ff, state)
        finally:
            state["player"] = None
        if rc in (0, None) or state["stopping"] or ff.poll() is not None:
            return True
        if time.monotonic() - started > 2:
            return True  # it played for a while: the user closed it, don't argue
        time.sleep(0.5)  # it died right away: probably raced the writer, retry once
    return False  # never got a preview


def finalize(ff):
    """Wait for ffmpeg, forcing termination if it wedges; returns its exit code."""
    try:
        return ff.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        print("warning: ffmpeg did not stop; forcing it", file=sys.stderr)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if ff.poll() is not None:
            break
        ff.send_signal(sig)
        try:
            return ff.wait(timeout=10)
        except subprocess.TimeoutExpired:
            continue
    return ff.wait()


def main():
    out, std, stereo = parse_args(sys.argv[1:])
    prof = PROFILES[std]
    w, h = prof["size"].split("x")
    if out is None:
        out = str(Path.home() / "Videos" / f"gv-{time.strftime('%Y%m%d-%H%M%S')}.mkv")

    global VIDEO, PREVIEW
    desktop_env()  # before any pactl probe: over ssh PulseAudio needs the session env
    VIDEO = resolve_video()
    PREVIEW = resolve_preview()
    preflight(out)
    src = audio_source()
    monitor, monitor_note = default_sink()
    mono = [] if stereo else mono_args(source_channels(src))
    if monitor_note:
        print(f"note: {monitor_note}", file=sys.stderr)

    try:
        r = subprocess.run(["v4l2-ctl", "-d", VIDEO, "--set-standard", std],
                           capture_output=True, text=True)
    except OSError as e:
        die(f"cannot run v4l2-ctl: {e}")
    if r.returncode != 0:
        die(f"cannot set {std} on {VIDEO}: {(r.stderr or r.stdout).strip()}")
    # re-set format after standard: driver otherwise hands out short buffers (gvusb2 quirk)
    subprocess.run(["v4l2-ctl", "-d", VIDEO,
                    "--set-fmt-video", f"width={w},height={h},pixelformat=UYVY"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    Path(out).parent.mkdir(parents=True, exist_ok=True)
    preview = bool(PREVIEW) and os.path.exists(PREVIEW)
    if preview and not shutil.which("ffplay"):
        print("warning: ffplay not found; recording without a preview window", file=sys.stderr)
        preview = False  # also skips the rawvideo loopback output, which is not free
    elif preview and not preview_free(PREVIEW):
        print(f"warning: {PREVIEW} is in use (OBS virtual camera?); "
              f"recording without a preview", file=sys.stderr)
        preview = False

    print(f"recording -> {out} ({prof['recsize']} @ {prof['fps']}, FFV1 lossless 4:2:2, "
          f"audio {'stereo' if stereo else 'mono'}"
          f"{', monitor -> ' + monitor if monitor else ''})")
    if not preview:
        print(f"note: no preview device at {PREVIEW or '(unset)'}; recording only")
    print("Ctrl-C or close the preview window to stop")
    sys.stdout.flush()

    state = {"stopping": False, "signalled": False, "player": None, "ff": None,
             "monitor": None, "monitor_warned": False}

    def on_signal(_sig=None, _frm=None):
        state["signalled"] = True
        stop()

    def stop():
        # exactly ONE SIGINT to ffmpeg, ever — a second one aborts instead of finalizing
        if state["stopping"]:
            return
        state["stopping"] = True
        player = state["player"]
        if player is not None and player.poll() is None:
            player.terminate()  # a SIGTERM must not leave the preview blocking us
        mon = state["monitor"]
        if mon is not None and mon.poll() is None:
            mon.terminate()
        ff = state["ff"]
        if ff is not None and ff.poll() is None:
            ff.send_signal(signal.SIGINT)

    # installed before ffmpeg starts: a Ctrl-C landing in between must not leave an
    # orphaned ffmpeg recording in its own process group until the disk fills up
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, on_signal)

    try:
        # own pgrp: terminal SIGINT must not reach ffmpeg directly — the handler
        # above sends it exactly one SIGINT (two abort the trailer instead of
        # finalizing the mkv); ffplay stays in this group so Ctrl-C closes it
        ff = state["ff"] = subprocess.Popen(
            ffmpeg_cmd(out, std, mono, prof, src, preview),
            preexec_fn=os.setpgrp, stdin=subprocess.DEVNULL)
    except OSError as e:
        die(f"cannot start ffmpeg: {e}")

    if monitor and monitor_feedback(monitor, src):
        print(f"warning: the audio monitor would play into the sink it records from "
              f"({monitor}); skipping it to avoid feedback", file=sys.stderr)
        monitor = None
    if monitor:  # separate process: if it dies, the recording keeps going
        state["monitor"] = start_monitor(src, monitor, mono)

    try:
        if not preview:
            if ff.poll() is None:
                while not state["stopping"] and ff.poll() is None:
                    check_monitor(state)
                    time.sleep(0.2)
        else:
            geo = wait_preview(ff)
            if ff.poll() is None:  # ffmpeg died: no point playing, report below
                if geo is None:
                    print(f"warning: preview not ready on {PREVIEW}; recording continues",
                          file=sys.stderr)
                shown = play(geo or tuple(int(v) for v in prof["size"].split("x")),
                             std, state, ff)
                if not shown and ff.poll() is None and not state["stopping"]:
                    print(f"warning: preview failed on {PREVIEW}; recording continues",
                          file=sys.stderr)
                elif shown and ff.poll() is None and not state["stopping"]:
                    stop()  # the preview window was closed: the capture stops with it
                if ff.poll() is None:
                    while not state["stopping"] and ff.poll() is None:
                        check_monitor(state)
                        time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    finally:
        stop()
        rc = finalize(ff)
        mon = state["monitor"]
        if mon is not None:
            try:
                mon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mon.kill()
            check_monitor(state)

    size = Path(out).stat().st_size if Path(out).exists() else 0
    if not size:
        hint = f"; if OBS holds {PREVIEW}, stop its virtual camera" if preview else ""
        die(f"nothing written to {out} (ffmpeg exit {rc}){hint}. "
            f"see ffmpeg errors above")
    if size < 2 ** 16 and rc not in GRACEFUL_RC and not state["signalled"]:
        Path(out).unlink(missing_ok=True)  # header-only mkv from a failed start
        die(f"ffmpeg failed at startup (exit {rc}); nothing usable written. "
            f"see ffmpeg errors above")
    if rc not in GRACEFUL_RC and not state["signalled"]:
        die(f"ffmpeg exited unexpectedly ({rc}); {out} ({size / 2 ** 30:.2f} GiB) "
            f"may be truncated")
    dur = media_duration(out)
    peak = audio_peak(out, dur / 2 if dur and dur > 4 else 1.0)
    note = ""
    if peak is None:
        print("warning: the mkv has no audio track", file=sys.stderr)
    elif peak <= -80:
        print("warning: the audio track is silent; check the source, its level, and "
              "that GV_AUDIO points at it", file=sys.stderr)
    else:
        note = f", audio peak {peak:.1f} dBFS"
    print(f"done: {out} ({size / 2 ** 30:.2f} GiB{note})")


if __name__ == "__main__":
    main()
