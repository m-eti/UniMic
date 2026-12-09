#!/usr/bin/env python3
"""
UniMic — turn any phone into a microphone *and* a speaker, over the browser.

Fedora / PipeWire only.

    phone mic ──> unimic.py ──> virtual mic ──> Zoom / Discord
    Zoom / Discord ──> virtual speaker sink ──> unimic.py ──> phone speaker
    (laptop speakers: silent — nothing is played on them)

The fix: an independent output for the phone — a virtual sink called
"UniMic (Phone Speaker)". The conference app sends its audio there instead
of to the laptop speakers, UniMic captures that sink's monitor and sends it
to the phone, and the phone plays it. The laptop speakers stay silent, so
the only conference sound in the room is the sound the phone itself
produced — and that is exactly the sound its echo canceller is built to
remove:

  * the reference is bit-exact: the phone plays the very samples it must
    cancel, at the same 48 kHz, with no speaker-to-mic room transfer to guess;
  * the canceller runs in the browser / OS, next to the microphone, where
    iOS and Android already tune it for their own speaker and mic;
  * there is no second, uncancellable source: nothing comes out of the
    laptop speakers at all while the call is routed this way.

Audio is raw PCM in both directions (no codec, no loss, no codec delay).
On a LAN that is 768 kbit/s up (mono mic) + 1.5 Mbit/s down
(stereo laptop audio) — trivial for Wi-Fi, and the price of zero
compression artefacts.

The phone page keeps the two directions on two separate AudioContexts —
micCtx for capture and spkCtx for playback — on purpose. On iOS a single
context that both captures and plays can be torn down when the screen locks,
taking the microphone with it. Two independent engines keep rendering
independently: the playback engine keeps the audio session alive (it is fed
continuously, even with silence, so it never goes idle) while the capture
engine keeps streaming the microphone.

    python3 unimic.py

Then open the printed https:// URL on the phone and tap Start.

Linux / PipeWire notes
----------------------
* Mic: UniMic creates a PipeWire virtual source (Audio/Source/Virtual)
  and feeds it with pw-cat.
* Speaker: UniMic creates its own virtual sink, UniMicSpk
  ("UniMic (Phone Speaker)"), and records its monitor
  (UniMicSpk.monitor) with parecord. That monitor carries only
  what apps send to that sink — the conference, when you select it as
  the app's output — and nothing else. No system sound, no laptop
  speaker, and no phone microphone (that goes to the virtual source,
  not to any sink), so there is no feedback loop on the laptop side.
  Select it as the output in Zoom / Discord; select "UniMic (Phone)"
  as the input. Apps that cannot pick an output (browser-based calls)
  need the sink made the default instead — see --default-output.
* Windows / macOS are intentionally unsupported. They need a driver for a
  virtual microphone, and the virtual-sink trick above is PipeWire specific.
"""

import argparse
import base64
import errno
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# ---------------------------------------------------------------------------
# Audio format — one format, both directions, no resampling anywhere.
# ---------------------------------------------------------------------------
RATE = 48000
MIC_CHANNELS = 1
SPK_CHANNELS = 2
SAMPLE_BYTES = 2
FRAME_MS = 20
MIC_FRAME_BYTES = RATE * MIC_CHANNELS * SAMPLE_BYTES * FRAME_MS // 1000   # 1920
SPK_FRAME_BYTES = RATE * SPK_CHANNELS * SAMPLE_BYTES * FRAME_MS // 1000   # 3840
MIC_BYTES_PER_SEC = RATE * MIC_CHANNELS * SAMPLE_BYTES                     # 96000
SPK_BYTES_PER_SEC = RATE * SPK_CHANNELS * SAMPLE_BYTES                     # 192000

# The independent output the phone listens to. Apps send the conference
# here; the laptop speakers are never involved.
SPK_SINK_NAME = "UniMicSpk"
SPK_SINK_DESC = "UniMic (Phone Speaker)"

# The phone's clock and ours never agree exactly, and WiFi delivers in
# bursts. A small buffer absorbs jitter; too small and every hiccup punches
# a hole in the audio, too large and you hear yourself late.
MIC_PREBUFFER_MS = 120
MIC_MAX_BUFFER_MS = 400
SPK_PREBUFFER_MS = 100     # playback tolerates a slightly shorter cushion
SPK_MAX_BUFFER_MS = 300

QUIET = False


def log(msg):
    if not QUIET:
        print(f"[unimic] {msg}", flush=True)


# ---------------------------------------------------------------------------
# Jitter buffer (shared by the mic feed; the phone has its own for playback)
# ---------------------------------------------------------------------------

class JitterBuffer:
    """Absorbs network jitter between the phone and the audio graph.

    Underruns yield silence rather than stalling the writer. A stalled
    writer is what produces the classic chopped "robot voice".
    """

    def __init__(self, bytes_per_sec, prebuffer_ms, max_ms):
        self._bps = bytes_per_sec
        self._pre = prebuffer_ms * bytes_per_sec // 1000
        self._max = max_ms * bytes_per_sec // 1000
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.underruns = 0
        self.dropped_bytes = 0
        self.total_in = 0
        self.primed = False

    def push(self, data):
        with self._lock:
            self._buf += data
            self.total_in += len(data)
            if len(self._buf) > self._max:
                excess = len(self._buf) - self._max
                del self._buf[:excess]
                self.dropped_bytes += excess
            if not self.primed and len(self._buf) >= self._pre:
                self.primed = True

    def pop(self, n):
        with self._lock:
            if not self.primed:
                return b"\x00" * n
            have = len(self._buf)
            if have >= n:
                out = bytes(self._buf[:n])
                del self._buf[:n]
                return out
            out = bytes(self._buf) + b"\x00" * (n - have)
            self._buf.clear()
            self.underruns += 1
            self.primed = False
            return out

    def reset(self):
        with self._lock:
            self._buf.clear()
            self.primed = False

    def depth_ms(self):
        with self._lock:
            return len(self._buf) * 1000 // self._bps


def chunk_frames(data, frame_bytes):
    """Split a byte stream into exact frames. Returns (frames, remainder)."""
    frames = []
    n = len(data) // frame_bytes * frame_bytes
    for i in range(0, n, frame_bytes):
        frames.append(data[i:i + frame_bytes])
    return frames, data[n:]


# ---------------------------------------------------------------------------
# Virtual microphone (uplink: phone -> apps)
# ---------------------------------------------------------------------------

class FeedError(RuntimeError):
    def __init__(self, msg, hint=None):
        super().__init__(msg)
        self.hint = hint


class VirtualMic:
    BACKEND = "?"

    def __init__(self, name="UniMic", description="UniMic (Phone)"):
        self.name = name
        self.description = description
        self.module_id = None
        self.proc = None
        self.buffer = JitterBuffer(MIC_BYTES_PER_SEC, MIC_PREBUFFER_MS,
                                   MIC_MAX_BUFFER_MS)
        self._stop = threading.Event()
        self._feeder = None

    def _create_device(self):
        pass

    def _start_feed(self):
        raise NotImplementedError

    def _write(self, chunk):
        raise NotImplementedError

    def _close_feed(self):
        pass

    def _destroy_device(self):
        pass

    def _unload_stale(self):
        pass

    @property
    def source_name(self):
        return self.name

    @property
    def display_name(self):
        return self.description

    def ready_lines(self):
        return [f"   Select '{self.description}' as the mic in your apps."]

    def _run(self, args, **kw):
        return subprocess.run(args, capture_output=True, text=True, **kw)

    def start(self):
        self._unload_stale()
        self._create_device()
        try:
            self._start_feed()
        except BaseException:
            self._close_feed()
            self._destroy_device()
            raise
        self._feeder = threading.Thread(target=self._feed_loop, daemon=True)
        self._feeder.start()
        log(f"microphone ready: apps will see it as '{self.display_name}'")

    def _feed_loop(self):
        """Write to the feed at exactly real time, gaps filled with silence."""
        next_t = time.monotonic()
        while not self._stop.is_set():
            next_t += FRAME_MS / 1000.0
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_t = time.monotonic()
            try:
                self._write(self.buffer.pop(MIC_FRAME_BYTES))
            except Exception:
                if not self._stop.is_set():
                    log("microphone feed closed unexpectedly")
                return

    def stats(self):
        return {
            "buffer_ms": self.buffer.depth_ms(),
            "underruns": self.buffer.underruns,
            "dropped_ms": self.buffer.dropped_bytes * 1000 // MIC_BYTES_PER_SEC,
            "received_kb": self.buffer.total_in // 1024,
        }

    def stop(self):
        self._stop.set()
        if self._feeder:
            self._feeder.join(timeout=1.0)
        self._close_feed()
        self._destroy_device()


class PipeWireMic(VirtualMic):
    """A real virtual source, fed through pw-cat.

    WirePlumber's policy will not route a playback stream onto a node whose
    media.class is Audio/Source/Virtual — it classes the node as a source
    and silently connects the stream to the default sink instead, so the
    audio goes to the speakers while the microphone stays dead. pw-cat
    therefore runs with autoconnect disabled and gets linked by hand.
    """

    BACKEND = "pipewire"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.feed_node = "unimic-feed"

    def _unload_stale(self):
        r = self._run(["pactl", "list", "modules", "short"])
        for line in r.stdout.splitlines():
            if f"sink_name={self.name}" in line:
                mid = line.split("\t")[0]
                self._run(["pactl", "unload-module", mid])
                log(f"removed stale virtual source (module {mid})")

    def _create_device(self):
        r = self._run([
            "pactl", "load-module", "module-null-sink",
            "media.class=Audio/Source/Virtual",
            f"sink_name={self.name}",
            "channel_map=mono",
            f'node.description="{self.description}"',
        ])
        if r.returncode != 0:
            raise FeedError(f"could not create virtual source: {r.stderr.strip()}")
        self.module_id = r.stdout.strip()
        log(f"virtual source '{self.name}' created (module {self.module_id})")

    def _destroy_device(self):
        if self.module_id:
            self._run(["pactl", "unload-module", self.module_id])
            self.module_id = None
            log("virtual source removed")

    def _start_feed(self):
        env = dict(os.environ)
        env["PIPEWIRE_PROPS"] = (
            "{ node.autoconnect=false node.name=%s }" % self.feed_node
        )
        self.proc = subprocess.Popen(
            ["pw-cat", "--playback", "--format=s16", f"--rate={RATE}",
             f"--channels={MIC_CHANNELS}", "--raw", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env, bufsize=0,
            start_new_session=True)
        if not self._link():
            raise FeedError("could not link the feed into the virtual source")

    def _link(self, timeout=5.0):
        src = f"{self.feed_node}:output_MONO"
        dst = f"{self.name}:input_MONO"
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                return False
            ports = self._run(["pw-link", "-o"]).stdout
            if src in ports:
                r = self._run(["pw-link", src, dst])
                if r.returncode == 0 or "exists" in r.stderr.lower():
                    return True
            try:
                self.proc.stdin.write(b"\x00" * MIC_FRAME_BYTES)
            except (BrokenPipeError, ValueError):
                return False
            time.sleep(0.05)
        return False

    def _write(self, chunk):
        self.proc.stdin.write(chunk)

    def _close_feed(self):
        if not self.proc:
            return
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc = None


class DummyMic(VirtualMic):
    """Test-only backend: discards mic audio, drains at real time.

    Lets the wire tests exercise the whole server (handshake, lock,
    bidirectional frames, stats) on a machine with no PipeWire at all.
    Never the default; only ``--backend dummy`` selects it.
    """

    BACKEND = "dummy"
    writes = 0

    def _start_feed(self):
        pass

    def _write(self, chunk):
        DummyMic.writes += 1


# ---------------------------------------------------------------------------
# Virtual speaker sink (downlink: an independent output for the phone)
# ---------------------------------------------------------------------------

class VirtualSpeakerSink:
    """The independent output the conference app plays into.

    A plain PipeWire null sink, created and removed by UniMic like the
    virtual microphone. Apps see it as an ordinary output device called
    "UniMic (Phone Speaker)". Nothing is ever played out of the laptop
    speakers from this sink — that is the entire point: with the laptop
    speakers silent, the only conference sound in the room is the sound
    the phone itself plays, which its echo canceller can remove.

    Its monitor (``UniMicSpk.monitor``) is what SpeakerFeed captures.
    """

    def __init__(self, name=SPK_SINK_NAME, description=SPK_SINK_DESC):
        self.name = name
        self.description = description
        self.module_id = None

    def _run(self, args):
        return subprocess.run(args, capture_output=True, text=True)

    def start(self):
        self._unload_stale()
        r = self._run([
            "pactl", "load-module", "module-null-sink",
            f"sink_name={self.name}",
            "channel_map=stereo",
            f'sink_properties=device.description="{self.description}"',
        ])
        if r.returncode != 0:
            raise FeedError(f"could not create virtual speaker sink: "
                            f"{r.stderr.strip()}")
        self.module_id = r.stdout.strip()
        log(f"virtual speaker sink '{self.name}' created "
            f"(module {self.module_id}) — select '{self.description}' "
            f"as the output in your conference app")

    def _unload_stale(self):
        r = self._run(["pactl", "list", "modules", "short"])
        for line in r.stdout.splitlines():
            if f"sink_name={self.name}" in line:
                mid = line.split("\t")[0]
                self._run(["pactl", "unload-module", mid])
                log(f"removed stale virtual speaker sink (module {mid})")

    def stop(self):
        if self.module_id:
            self._run(["pactl", "unload-module", self.module_id])
            self.module_id = None
            log("virtual speaker sink removed")

    @property
    def monitor(self):
        return f"{self.name}.monitor"


class DummySpeakerSink:
    """Test-only stand-in: creates nothing, reports the dummy sink name."""

    name = "dummy"
    description = "Dummy (test only)"
    monitor = "dummy.monitor"

    def start(self):
        pass

    def stop(self):
        pass


# ---------------------------------------------------------------------------
# Speaker feed (downlink: laptop output -> phone)
# ---------------------------------------------------------------------------

def default_sink():
    """Name of the current default sink, or None if it cannot be found."""
    for argv in (["pactl", "get-default-sink"],):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        name = r.stdout.strip()
        if r.returncode == 0 and name:
            return name
    try:
        r = subprocess.run(["pactl", "info"], capture_output=True, text=True,
                           timeout=5)
        for line in r.stdout.splitlines():
            if line.startswith("Default Sink:"):
                name = line.split(":", 1)[1].strip()
                if name:
                    return name
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def list_sinks():
    """[(name, is_default)] from `pactl list sinks short`."""
    out = []
    try:
        r = subprocess.run(["pactl", "list", "sinks", "short"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return out
    default = default_sink()
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out.append((parts[1], parts[1] == default))
    return out


class SpeakerFeed:
    """Captures the virtual speaker sink's monitor and streams it to the phone.

    Source: the monitor of UniMic's own virtual speaker sink
    (``UniMicSpk.monitor``), or of the sink named by ``--monitor``.
    Deliberately *not* the default sink's monitor: capturing the default
    sink would mean the laptop speakers keep playing the call, and the
    phone microphone would hear them — sound the phone's echo canceller
    has no reference for, so it cannot cancel it.
    ``parecord`` is the primary capture tool — under PipeWire-Pulse
    ``<sink>.monitor`` is a normal source name, so this works without
    knowing any PipeWire node ids. ``pw-cat --record`` is the fallback;
    it is less predictable about monitor targeting, so a failure there
    only disables the speaker direction (the microphone keeps working)
    and is reported in stats.

    Only one phone can hold the microphone, so there is at most one
    recipient at a time. ``attach()`` starts capture, ``detach()`` stops
    it — no capture process runs while nobody is listening, and no audio
    is captured at all when the user turns the speaker off on the phone.

    Frames are emitted at exactly 20 ms / 3840 bytes (48 kHz stereo s16).
    The phone's playback worklet re-buffers them, so a burst or a short
    stall on this side never reaches the speaker as a click.
    """

    def __init__(self, monitor_override=None, enabled=True, dummy=False,
                 sink_name=SPK_SINK_NAME):
        self.enabled = enabled
        self.monitor_override = monitor_override
        self.dummy = dummy
        # The sink whose monitor we capture: UniMic's virtual speaker sink,
        # unless --monitor named another one. Never the default sink.
        self._sink = "dummy" if dummy else sink_name
        self._lock = threading.Lock()
        self._send = None          # fn(frame: bytes) -> None, set by attach()
        self._want = False
        self._proc = None
        self._reader = None
        self._run_id = 0
        self._stop = threading.Event()
        self._watcher = None
        self.frames_sent = 0
        self.bytes_sent = 0
        self.capture_errors = 0
        self.last_error = None
        self._dummy_phase = 0

    # -- public ------------------------------------------------------------
    def stats(self):
        with self._lock:
            return {
                "speaker_sink": self._sink,
                "speaker_monitor": self._monitor_name(),
                "speaker_capturing": self._capture_alive(),
                "speaker_enabled": self.enabled,
                "spk_frames": self.frames_sent,
                "spk_kb": self.bytes_sent // 1024,
                "spk_error": self.last_error,
            }

    def _capture_alive(self):
        if self._proc is not None:
            return self._proc.poll() is None
        if self.dummy:
            return self._reader is not None and self._reader.is_alive()
        return False

    def attach(self, send_fn):
        """A phone connected and wants laptop audio. Start capturing."""
        with self._lock:
            self._send = send_fn
            self._want = True
        self._ensure_capture()
        if self._watcher is None or not self._watcher.is_alive():
            self._watcher = threading.Thread(target=self._watch_loop,
                                             daemon=True)
            self._watcher.start()

    def detach(self):
        with self._lock:
            self._send = None
            self._want = False
        self._stop_capture()

    def set_want(self, want):
        """The phone toggled laptop audio on/off."""
        with self._lock:
            self._want = bool(want)
            active = self._send is not None and self._want
        if active:
            self._ensure_capture()
        else:
            self._stop_capture()

    def stop(self):
        self._stop.set()
        self.detach()

    # -- sink resolution ----------------------------------------------------
    def _monitor_name(self):
        if self.monitor_override:
            o = self.monitor_override
            return o if o.endswith(".monitor") else f"{o}.monitor"
        return f"{self._sink}.monitor" if self._sink else None

    def _resolve_sink(self):
        if self.monitor_override:
            # An explicit sink name still lets us report what we follow.
            self._sink = self.monitor_override.replace(".monitor", "")
            return self._sink
        return self._sink

    # -- capture ------------------------------------------------------------
    def _capture_argv(self, monitor):
        if shutil.which("parecord"):
            return ["parecord", f"--device={monitor}", "--format=s16le",
                    f"--rate={RATE}", f"--channels={SPK_CHANNELS}", "--raw",
                    "--latency-msec=20"]
        if shutil.which("pw-cat"):
            # Fallback only: monitor targeting via pw-cat is node-dependent.
            return ["pw-cat", "--record", "--target", monitor,
                    "--format=s16", f"--rate={RATE}",
                    f"--channels={SPK_CHANNELS}", "--raw", "-"]
        return None

    def _ensure_capture(self):
        with self._lock:
            if not self.enabled or self._send is None or not self._want:
                return
            if self._proc is not None and self._proc.poll() is None:
                return
            if self.dummy and self._reader is not None and self._reader.is_alive():
                return
        if self.dummy:
            self._start_dummy()
            return
        sink = self._resolve_sink()
        monitor = self._monitor_name()
        if not sink or not monitor:
            self.last_error = "could not determine the speaker sink"
            self.capture_errors += 1
            return
        argv = self._capture_argv(monitor)
        if argv is None:
            self.last_error = "neither parecord nor pw-cat is installed"
            self.capture_errors += 1
            log("speaker feed unavailable: " + self.last_error)
            return
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, start_new_session=True)
        except OSError as e:
            self.last_error = str(e)
            self.capture_errors += 1
            return
        with self._lock:
            self._proc = proc
            self._run_id += 1
            run_id = self._run_id
        self.last_error = None
        log(f"speaker feed: capturing monitor of '{sink}' "
            f"({argv[0]}, 48 kHz stereo)")
        self._reader = threading.Thread(target=self._read_loop,
                                        args=(proc, run_id), daemon=True)
        self._reader.start()

    def _stop_capture(self):
        with self._lock:
            proc, self._proc = self._proc, None
            self._run_id += 1
            reader = self._reader
        if proc is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)

    def _read_loop(self, proc, run_id):
        """Read capture stdout, slice into exact 20 ms frames, forward them."""
        leftover = b""
        try:
            while True:
                with self._lock:
                    if run_id != self._run_id or self._send is None:
                        return
                    send = self._send
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                data = leftover + chunk
                frames, leftover = chunk_frames(data, SPK_FRAME_BYTES)
                for frame in frames:
                    try:
                        send(frame)
                    except OSError:
                        return
                    self.frames_sent += 1
                    self.bytes_sent += len(frame)
        except (OSError, ValueError):
            pass
        finally:
            # Capture died (sink vanished, device unplugged). The watcher
            # restarts it if a phone is still listening.
            with self._lock:
                if run_id == self._run_id and self._proc is proc:
                    self._proc = None
            self.capture_errors += 1

    def _start_dummy(self):
        """Test tone generator: a 440 Hz stereo sine, paced at real time."""
        with self._lock:
            self._run_id += 1
            run_id = self._run_id
            self._sink = "dummy"
        self.last_error = None
        self._reader = threading.Thread(target=self._dummy_loop,
                                        args=(run_id,), daemon=True)
        self._reader.start()

    def _dummy_loop(self, run_id):
        phase = 0
        next_t = time.monotonic()
        while True:
            with self._lock:
                if run_id != self._run_id or self._send is None or not self._want:
                    return
                send = self._send
            buf = bytearray()
            for _ in range(RATE * FRAME_MS // 1000):
                v = int(12000 * math.sin(2 * math.pi * 440 * phase / RATE))
                phase += 1
                buf += struct.pack("<hh", v, v)
            try:
                send(bytes(buf))
            except OSError:
                return
            self.frames_sent += 1
            self.bytes_sent += len(buf)
            next_t += FRAME_MS / 1000.0
            delay = next_t - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.5:
                next_t = time.monotonic()

    def _watch_loop(self):
        """Restart capture if it died while a phone is still listening.

        The sink itself never changes now — it is UniMic's own virtual
        sink, not the default sink — so there is nothing to re-target.
        This only recovers from a capture process that exited (sink
        removed out from under us, parecord killed, …).
        """
        while not self._stop.is_set():
            time.sleep(2.0)
            with self._lock:
                active = self._send is not None and self._want
            if not active or self.dummy:
                continue
            if not self._capture_alive():
                log("speaker capture died; restarting it")
                self._ensure_capture()


BACKENDS = {"pipewire": PipeWireMic, "dummy": DummyMic}


def choose_backend(preference="auto"):
    if preference != "auto":
        return BACKENDS[preference]
    if shutil.which("pw-cat") and shutil.which("pw-link"):
        return PipeWireMic
    sys.exit("no supported audio backend: install PipeWire (pw-cat, pw-link) "
             "— on Fedora: sudo dnf install pipewire pipewire-pulse "
             "pulseaudio-utils")

# --------------------------------------------------------------------------
# WebSocket
# --------------------------------------------------------------------------

MAX_FRAME_BYTES = 1 << 20


def ws_recv(sock):
    """Read one WebSocket frame. Returns (opcode, payload) or None on close."""

    def exact(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    hdr = exact(2)
    if not hdr:
        return None
    opcode = hdr[0] & 0x0F
    masked = hdr[1] & 0x80
    length = hdr[1] & 0x7F
    if length == 126:
        ext = exact(2)
        if not ext:
            return None
        length = struct.unpack(">H", ext)[0]
    elif length == 127:
        ext = exact(8)
        if not ext:
            return None
        length = struct.unpack(">Q", ext)[0]
    if length > MAX_FRAME_BYTES:
        return None
    mask = exact(4) if masked else None
    payload = exact(length) if length else b""
    if payload is None:
        return None
    if mask and length:
        key = (mask * (length // 4 + 1))[:length]
        payload = (int.from_bytes(payload, "big") ^
                   int.from_bytes(key, "big")).to_bytes(length, "big")
    return opcode, payload


def ws_send(sock, data, opcode=0x1):
    header = bytearray([0x80 | opcode])
    n = len(data)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header += struct.pack(">H", n)
    else:
        header.append(127)
        header += struct.pack(">Q", n)
    sock.sendall(bytes(header) + data)


CLOSE_IN_USE = 4001
CLOSE_RESERVED = 4002


class MicLock:
    """Grants the microphone to one device at a time, first come first served.

    The holder gets a secret token and is the only one who can reclaim the
    stream after a drop. A brief reservation after an unexpected disconnect
    is what makes this usable over WiFi: without it, a dropped connection
    would free the lock and the holder's own automatic reconnect could lose
    a race to some other device on the network. A deliberate Stop skips the
    reservation and frees the mic at once.
    """

    RESERVE_SECONDS = 30.0

    def __init__(self):
        self._lock = threading.Lock()
        self._token = None
        self._connected = False
        self._freed_at = None
        self.holder = None

    def _expire(self):
        if (not self._connected and self._freed_at is not None
                and time.monotonic() - self._freed_at > self.RESERVE_SECONDS):
            self._token = None
            self._freed_at = None

    def claim(self, token, peer):
        with self._lock:
            self._expire()
            if self._connected:
                if token and secrets.compare_digest(token, self._token):
                    self.holder = peer
                    return True, self._token, None
                return False, None, "in-use"
            if self._token is not None:
                if token and secrets.compare_digest(token, self._token):
                    self._connected = True
                    self._freed_at = None
                    self.holder = peer
                    return True, self._token, None
                return False, None, "reserved"
            self._token = secrets.token_urlsafe(18)
            self._connected = True
            self._freed_at = None
            self.holder = peer
            return True, self._token, None

    def release(self, token, deliberate):
        with self._lock:
            if not self._token or not token or not secrets.compare_digest(token, self._token):
                return
            self._connected = False
            if deliberate:
                self._token = None
                self._freed_at = None
            else:
                self._freed_at = time.monotonic()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "unimic"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/ws":
            self._handle_ws()
        elif path in ("/", "/index.html"):
            self._serve_file("index.html", "text/html; charset=utf-8")
        else:
            self.send_error(404)

    def _serve_file(self, name, ctype):
        try:
            with open(os.path.join(HERE, name), "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlparse(origin).netloc == self.headers.get("Host")

    def _handle_ws(self):
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self.send_error(400, "not a websocket request")
            return
        if not self._same_origin():
            log(f"refused cross-origin websocket from {self.headers.get('Origin')}")
            self.send_error(403, "cross-origin websocket refused")
            return
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode()).digest()
        ).decode()
        self.wfile.write(
            b"HTTP/1.1 101 Switching Protocols\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
        )
        self.wfile.flush()
        self.close_connection = True

        mic = self.server.mic
        speaker = self.server.speaker
        lock = self.server.lock
        sock = self.connection
        peer = self.client_address[0]
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

        # One lock for everything written to this socket: the stats thread
        # and the speaker thread both send, and interleaved frames would
        # corrupt the stream. Binary frames are direction-typed by the
        # socket itself — server->phone binary is always speaker audio,
        # phone->server binary is always microphone audio — so no per-frame
        # header is needed, and no byte is wasted on one.
        send_lock = threading.Lock()

        def send_text(obj):
            with send_lock:
                ws_send(sock, json.dumps(obj).encode())

        def send_binary(frame):
            with send_lock:
                ws_send(sock, frame, opcode=0x2)

        offered = parse_qs(urlparse(self.path).query).get("token", [None])[0]
        granted, token, refusal = lock.claim(offered, peer)
        if not granted:
            log(f"refused {peer}: microphone {refusal} by {lock.holder}")
            try:
                ws_send(sock, json.dumps({"type": "denied", "reason": refusal}).encode())
                ws_send(sock, struct.pack(
                    ">H", CLOSE_IN_USE if refusal == "in-use" else CLOSE_RESERVED),
                    opcode=0x8)
            except OSError:
                pass
            return

        log(f"phone connected from {peer}")
        mic.buffer.reset()

        stop = threading.Event()
        deliberate = False

        def stats_loop():
            while not stop.wait(1.0):
                try:
                    payload = mic.stats()
                    payload.update(speaker.stats())
                    payload["type"] = "stats"
                    send_text(payload)
                except OSError:
                    return

        try:
            send_text({"type": "hello", "token": token,
                       "speaker": speaker.enabled,
                       "rate": RATE, "spk_channels": SPK_CHANNELS})
        except OSError:
            lock.release(token, deliberate=False)
            return

        # Attach the speaker *after* hello, so the phone's spkCtx exists
        # before the first downlink frame can arrive.
        speaker.attach(send_binary)

        reporter = threading.Thread(target=stats_loop, daemon=True)
        reporter.start()

        try:
            while True:
                frame = ws_recv(sock)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x2:            # binary: microphone PCM (mono)
                    mic.buffer.push(payload)
                elif opcode == 0x1:          # text: control from the phone
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "spk":
                        # {"type": "spk", "want": true/false}
                        speaker.set_want(bool(msg.get("want", True)))
                elif opcode == 0x8:          # close
                    code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
                    deliberate = (code == 1000)
                    break
                elif opcode == 0x9:          # ping
                    try:
                        with send_lock:
                            ws_send(sock, payload, opcode=0xA)
                    except OSError:
                        break
        except (OSError, ssl.SSLError):
            pass
        finally:
            stop.set()
            speaker.detach()
            mic.buffer.reset()
            lock.release(token, deliberate)
            log(f"phone disconnected ({peer})"
                + ("" if deliberate else f", reserved for {int(MicLock.RESERVE_SECONDS)}s"))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------
# TLS: getUserMedia only works in a secure context
# --------------------------------------------------------------------------
# openssl is used when it is there; otherwise the certificate is written
# directly as DER (hashlib + pow() cover RSA).

def _dlen(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _dlen(len(body)) + body


def _der_int(v):
    return _tlv(0x02, v.to_bytes(v.bit_length() // 8 + 1, "big"))


def _der_oid(dotted):
    parts = [int(x) for x in dotted.split(".")]
    body = bytes([parts[0] * 40 + parts[1]])
    for p in parts[2:]:
        chunk = []
        while True:
            chunk.insert(0, p & 0x7F)
            p >>= 7
            if not p:
                break
        body += bytes([c | 0x80 for c in chunk[:-1]] + [chunk[-1]])
    return _tlv(0x06, body)


_DER_NULL = b"\x05\x00"
_der_seq = lambda *p: _tlv(0x30, b"".join(p))
_der_set = lambda *p: _tlv(0x31, b"".join(p))
_der_octet = lambda d: _tlv(0x04, d)
_der_bits = lambda d, unused=0: _tlv(0x03, bytes([unused]) + d)
_der_utf8 = lambda s: _tlv(0x0C, s.encode())
_der_bool = lambda v: _tlv(0x01, b"\xff" if v else b"\x00")
_der_ctx = lambda n, body: _tlv(0xA0 | n, body)
_der_time = lambda t: _tlv(0x17, time.strftime("%y%m%d%H%M%SZ",
                                               time.gmtime(t)).encode())

_OID_RSA = "1.2.840.113549.1.1.1"
_OID_SHA256_RSA = "1.2.840.113549.1.1.11"
_OID_SHA256 = "2.16.840.1.101.3.4.2.1"
_OID_CN = "2.5.4.3"

_SMALL_PRIMES = [p for p in range(2, 512)
                 if all(p % q for q in range(2, int(p ** 0.5) + 1))]


def _probable_prime(n, rounds=40):
    for p in _SMALL_PRIMES:
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d //= 2
        s += 1
    for _ in range(rounds):
        x = pow(secrets.randbelow(n - 3) + 2, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(s - 1):
            x = x * x % n
            if x == n - 1:
                break
        else:
            return False
    return True


def _gen_prime(bits):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probable_prime(c):
            return c


def _gen_rsa(bits=2048):
    e = 65537
    while True:
        p, q = _gen_prime(bits // 2), _gen_prime(bits // 2)
        if p == q:
            continue
        if p < q:
            p, q = q, p
        phi = (p - 1) * (q - 1)
        if math.gcd(e, phi) != 1:
            continue
        d = pow(e, -1, phi)
        return {"n": p * q, "e": e, "d": d, "p": p, "q": q,
                "dp": d % (p - 1), "dq": d % (q - 1), "qinv": pow(q, -1, p)}


def _rsa_sign_sha256(key, message):
    digest_info = _der_seq(_der_seq(_der_oid(_OID_SHA256), _DER_NULL),
                           _der_octet(hashlib.sha256(message).digest()))
    k = (key["n"].bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (k - len(digest_info) - 3) + b"\x00" + digest_info
    return pow(int.from_bytes(em, "big"), key["d"], key["n"]).to_bytes(k, "big")


def _pem(label, der):
    b64 = base64.b64encode(der).decode()
    body = "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64))
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n"


def _self_signed(ip, days=3650):
    key = _gen_rsa(2048)
    spki = _der_seq(
        _der_seq(_der_oid(_OID_RSA), _DER_NULL),
        _der_bits(_der_seq(_der_int(key["n"]), _der_int(key["e"]))))
    name = _der_seq(_der_set(_der_seq(_der_oid(_OID_CN), _der_utf8("unimic"))))
    sig_alg = _der_seq(_der_oid(_OID_SHA256_RSA), _DER_NULL)
    now = time.time()
    san = _der_seq(
        _tlv(0x87, socket.inet_aton(ip)),
        _tlv(0x87, socket.inet_aton("127.0.0.1")),
        _tlv(0x82, b"localhost"))
    ext = lambda oid, critical, val: _der_seq(
        *( [_der_oid(oid)] + ([_der_bool(True)] if critical else []) +
           [_der_octet(val)] ))
    extensions = _der_ctx(3, _der_seq(
        ext("2.5.29.19", True, _der_seq()),
        ext("2.5.29.15", True, _der_bits(b"\xa0", 5)),
        ext("2.5.29.37", False, _der_seq(_der_oid("1.3.6.1.5.5.7.3.1"))),
        ext("2.5.29.17", False, san)))
    tbs = _der_seq(
        _der_ctx(0, _der_int(2)),
        _der_int(secrets.randbits(63) | 1),
        sig_alg, name,
        _der_seq(_der_time(now - 3600), _der_time(now + days * 86400)),
        name, spki, extensions)
    cert = _der_seq(tbs, sig_alg, _der_bits(_rsa_sign_sha256(key, tbs)))
    pkcs1 = _der_seq(_der_int(0), _der_int(key["n"]), _der_int(key["e"]),
                     _der_int(key["d"]), _der_int(key["p"]), _der_int(key["q"]),
                     _der_int(key["dp"]), _der_int(key["dq"]),
                     _der_int(key["qinv"]))
    pkcs8 = _der_seq(_der_int(0), _der_seq(_der_oid(_OID_RSA), _DER_NULL),
                     _der_octet(pkcs1))
    return _pem("CERTIFICATE", cert), _pem("PRIVATE KEY", pkcs8)


def _lock_down(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def ensure_cert(certdir, ip):
    os.makedirs(certdir, exist_ok=True)
    cert = os.path.join(certdir, "cert.pem")
    keyf = os.path.join(certdir, "key.pem")
    stamp = os.path.join(certdir, "issued-for")
    if os.path.exists(cert) and os.path.exists(keyf) and os.path.exists(stamp):
        try:
            with open(stamp) as f:
                if f.read().strip() == ip:
                    return cert, keyf
        except OSError:
            pass
        log("LAN address changed, regenerating certificate")
    log("generating self-signed certificate...")
    if shutil.which("openssl"):
        r = subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", keyf, "-out", cert, "-days", "3650",
            "-subj", "/CN=unimic",
            "-addext", f"subjectAltName=IP:{ip},IP:127.0.0.1,DNS:localhost",
        ], capture_output=True, text=True)
        if r.returncode != 0:
            log("openssl could not generate it, using the built-in generator")
            log(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "")
            _write_builtin_cert(cert, keyf, ip)
    else:
        _write_builtin_cert(cert, keyf, ip)
    _lock_down(keyf)
    with open(stamp, "w") as f:
        f.write(ip)
    return cert, keyf


def _write_builtin_cert(cert, keyf, ip):
    cert_pem, key_pem = _self_signed(ip)
    with open(cert, "w") as f:
        f.write(cert_pem)
    with open(keyf, "w") as f:
        f.write(key_pem)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None,
                                           socket.AF_INET):
                addr = info[4][0]
                if not addr.startswith("127."):
                    return addr
        except OSError:
            pass
        return "127.0.0.1"
    finally:
        s.close()

# --------------------------------------------------------------------------
# Device listing / setup check (Fedora / PipeWire)
# --------------------------------------------------------------------------

def list_devices():
    print("Devices UniMic creates itself (they appear once it is running):")
    print(f"  output (select in your conference app): {SPK_SINK_DESC}")
    print(f"     node: {SPK_SINK_NAME}   monitor: {SPK_SINK_NAME}.monitor")
    print("  input  (select in your conference app): UniMic (Phone)")
    sinks = list_sinks()
    if sinks:
        print("\nYour laptop's own output sinks (for reference — the")
        print("conference must NOT be sent to these while UniMic runs):")
        for name, is_default in sinks:
            mark = "  <- default" if is_default else ""
            print(f"  {name}{mark}")
    else:
        print("\nNo laptop output sinks found. Is PipeWire running?")
        return 1
    return 0


def check_setup(monitor=None):
    """Report whether this machine can run UniMic. Exit 0 means yes."""
    global QUIET
    QUIET = True
    print("UniMic setup check (Fedora / PipeWire)\n")
    print(f"  [ok]  Python {sys.version.split()[0]}")
    ready, hint = True, None

    for tool in ("pactl", "pw-cat", "pw-link"):
        if shutil.which(tool):
            print(f"  [ok]  {tool}")
        else:
            print(f"  [--]  {tool} is missing")
            ready = False
    if shutil.which("parecord"):
        print("  [ok]  parecord (speaker feed)")
    else:
        print("  [--]  parecord is missing — the speaker feed will not work")
        print("        (the microphone still would, but UniMic is about the echo)")
        ready = False
        hint = ("Install the PipeWire / PulseAudio tools:\n\n"
                "    sudo dnf install pipewire pipewire-pulse pulseaudio-utils")

# The speaker sink is UniMic's own; the only thing PipeWire must
    # already provide is at least one sink, i.e. a running audio graph.
    sinks = list_sinks()
    if sinks:
        default = next((n for n, d in sinks if d), sinks[0][0])
        print(f"  [ok]  PipeWire running (default sink: {default})")
        print(f"  [ok]  virtual speaker sink will be: {SPK_SINK_DESC}")
        print(f"        speaker feed will capture: {SPK_SINK_NAME}.monitor")
    else:
        print("  [--]  no output sinks found (is PipeWire running?)")
        ready = False

    print()
    if ready:
        print("Ready. Run: python3 unimic.py")
        return 0
    if hint:
        print(hint)
        print()
    print("Not ready.")
    return 1


def _tls_context():
    ctx = ssl.create_default_context()
    if ctx.get_ca_certs():
        return ctx
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:                                # noqa: BLE001
        pass
    if not ctx.get_ca_certs():
        raise RuntimeError("no trusted CA certificates are installed for this "
                           "Python, so the download cannot be verified")
    return ctx


def _open(url, timeout):
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "UniMic"})
    return urllib.request.urlopen(req, timeout=timeout, context=_tls_context())


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass

    ap = argparse.ArgumentParser(
        prog="unimic",
        description="UniMic: phone as microphone + speaker (Fedora/PipeWire).")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--name", default="UniMic",
                    help="virtual source node name")
    ap.add_argument("--description", default="UniMic (Phone)",
                    help="name shown in app microphone lists")
    ap.add_argument("--certdir", default=os.path.join(HERE, "certs"))
    ap.add_argument("--backend", choices=("auto",) + tuple(sorted(BACKENDS)),
                    default="auto",
                    help="audio backend (default: pipewire; dummy is test-only)")
    ap.add_argument("--monitor", metavar="SINK",
                    help="capture this sink's monitor instead of the virtual "
                         f"speaker sink's ({SPK_SINK_NAME}.monitor). Only for "
                         "advanced setups; normally leave it unset.")
    ap.add_argument("--no-speaker", action="store_true",
                    help="disable the laptop-audio-to-phone direction entirely "
                         "(microphone only — the echo returns)")
    ap.add_argument("--default-output", action="store_true",
                    help="make the virtual speaker sink the system default "
                         "output while UniMic runs (restored on exit). For "
                         "calls in a browser, which cannot pick an output "
                         "per app. Without it, pick the sink per app.")
    ap.add_argument("--list-devices", action="store_true",
                    help="show the devices UniMic creates and your own sinks")
    ap.add_argument("--check", action="store_true",
                    help="report whether this machine is ready to run UniMic, "
                         "and exit 0 if it is")
    args = ap.parse_args()

    if args.list_devices:
        return list_devices()
    if args.check:
        return check_setup(args.monitor)

    backend_cls = choose_backend(args.backend)
    dummy = backend_cls is DummyMic
    # The dummy backend touches no audio tools at all (it exists so the
    # wire tests can run on a machine with no PipeWire). A real backend
    # needs pactl to create the virtual source.
    if not dummy and not shutil.which("pactl"):
        sys.exit("missing required tool: pactl "
                 "(sudo dnf install pulseaudio-utils)")
    if backend_cls is PipeWireMic and not (
            shutil.which("pw-cat") and shutil.which("pw-link")):
        sys.exit("missing required tools: pw-cat / pw-link "
                 "(sudo dnf install pipewire pipewire-pulse)")

    if dummy:
        log("dummy backend: no real audio devices are touched (tests only)")

    ip = lan_ip()
    cert, keyf = ensure_cert(args.certdir, ip)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, keyf)

    try:
        httpd = Server(("0.0.0.0", args.port), Handler)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            sys.exit(f"port {args.port} is already in use. UniMic may "
                     f"already be running. Use --port to pick another.")
        raise
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)

    mic = start_mic(backend_cls, args)
    if mic is None:
        httpd.server_close()
        return 1
    httpd.mic = mic
    httpd.lock = MicLock()

    # The independent output, created before the feed that captures it.
    # If it cannot be created, the microphone still works, but the
    # speaker direction — the echo fix — is off, and that is said loudly.
    speaker_sink = None
    speaker_enabled = not args.no_speaker
    if speaker_enabled:
        speaker_sink = (DummySpeakerSink() if dummy else VirtualSpeakerSink())
        try:
            speaker_sink.start()
        except Exception as e:                       # noqa: BLE001
            log(f"could not create the virtual speaker sink ({e}); "
                f"continuing microphone-only")
            speaker_sink = None
            speaker_enabled = False
    httpd.speaker = SpeakerFeed(
        monitor_override=args.monitor, enabled=speaker_enabled, dummy=dummy,
        sink_name=(speaker_sink.name if speaker_sink else SPK_SINK_NAME))

    # Browser-based calls cannot pick an output per app, so optionally
    # point the whole system at the virtual sink while we run.
    prev_default = None
    if args.default_output and speaker_sink is not None and not dummy:
        prev_default = default_sink()
        if prev_default and prev_default != SPK_SINK_NAME:
            subprocess.run(["pactl", "set-default-sink", SPK_SINK_NAME],
                           capture_output=True)
            log(f"default output is now '{SPK_SINK_DESC}' "
                f"(was '{prev_default}'; restored on exit)")

    url = f"https://{ip}:{args.port}/"
    print()
    print("  " + "=" * 52)
    print("   U N I M I C".center(54))
    print(f"   Open this on your phone:   {url}")
    print("  " + "=" * 52)
    print("   The certificate is self-signed, so the browser will warn.")
    print("   Tap Advanced -> Proceed. Then tap Start.")
    for line in mic.ready_lines():
        print(line)
    if not speaker_enabled:
        print("   [!!] Speaker feed disabled: there is no independent")
        print("        output for the phone, so the echo fix is off.")
    else:
        print(f"   Output for the phone: '{SPK_SINK_DESC}' "
              f"(monitor of '{httpd.speaker._resolve_sink()}').")
        print("   In your conference app select:")
        print(f"     output: {SPK_SINK_DESC}")
        print("     input:  UniMic (Phone)")
        print("   Your laptop speakers will stay silent — that is the fix.")
        if args.default_output:
            print("   (It is also the system default output while UniMic runs.)")
    print("   Ctrl-C to stop.")
    print()
    sys.stdout.flush()

    def shutdown(*_):
        log("shutting down")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for signame in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, signame, None)
        if sig is not None:
            try:
                signal.signal(sig, shutdown)
            except (ValueError, OSError):
                pass

    try:
        httpd.serve_forever()
    finally:
        httpd.speaker.stop()
        if speaker_sink is not None:
            speaker_sink.stop()
        if prev_default and prev_default != SPK_SINK_NAME:
            subprocess.run(["pactl", "set-default-sink", prev_default],
                           capture_output=True)
            log(f"default output restored to '{prev_default}'")
        mic.stop()
        httpd.server_close()
    return 0


def start_mic(backend_cls, args):
    mic = backend_cls(args.name, args.description)
    try:
        mic.start()
        return mic
    except Exception as e:                       # noqa: BLE001
        print(f"\nunimic: {e}", file=sys.stderr)
        hint = getattr(e, "hint", None)
        if hint:
            print("\n" + hint, file=sys.stderr)
        print(file=sys.stderr)
        return None


if __name__ == "__main__":
    sys.exit(main() or 0)
