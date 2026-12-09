#!/usr/bin/env python3
"""End-to-end tests for UniMic: real server, real WSS, both directions.

Runs the server with ``--backend dummy``, so it needs no PipeWire at all:
the dummy mic discards audio at real time and the dummy speaker feed
generates a 440 Hz stereo sine, standing in for the
UniMicSpk virtual sink's monitor. That is enough to prove the whole wire
protocol — handshake, lock, mic frames in, speaker frames out, the
speaker on/off control message, stats, and survival of a bad frame.

    python3 tests/test_wire.py
"""
import argparse
import base64
import json
import math
import os
import signal
import socket
import ssl
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "unimic.py")
HOST, PORT = "127.0.0.1", 8446
NAME = "UniMicTest"

sys.path.insert(0, os.path.join(HERE, ".."))
import unimic  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"   [{detail}]" if detail else ""))
    if not cond:
        failures.append(name)


class WS:
    """Just enough WebSocket client to impersonate a phone."""

    def __init__(self, token=None):
        raw = socket.create_connection((HOST, PORT), timeout=10)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self.s = ctx.wrap_socket(raw, server_hostname=HOST)
        key = base64.b64encode(os.urandom(16)).decode()
        path = "/ws" + (f"?token={token}" if token else "")
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {HOST}:{PORT}\r\n"
                        f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\n"
                        f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        self.status = buf.split(b"\r\n")[0].decode()

    def _exact(self, n):
        b = b""
        while len(b) < n:
            c = self.s.recv(n - len(b))
            if not c:
                return None
            b += c
        return b

    def recv(self, timeout=5):
        """-> ('text', obj) | ('binary', bytes) | ('close', code) | None"""
        self.s.settimeout(timeout)
        try:
            head = self._exact(2)
            if not head:
                return None
            op = head[0] & 0x0F
            n = head[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            payload = self._exact(n) if n else b""
            if payload is None:
                return None
            if op == 0x1:
                return ("text", json.loads(payload.decode()))
            if op == 0x2:
                return ("binary", payload)
            if op == 0x8:
                return ("close",
                        struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005)
            return ("other", op)
        except (socket.timeout, TimeoutError):
            return None

    def await_type(self, want, timeout=6.0):
        # Time-based, skipping binary speaker frames, which arrive at 50/s
        # and would otherwise exhaust a fixed try-count before a 1 Hz
        # stats message shows up.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            m = self.recv(timeout=max(0.1, deadline - time.monotonic()))
            if m is None or m[0] == "close":
                return m
            if m[0] == "text" and m[1].get("type") == want:
                return m
        return None

    def drain_binary(self, seconds=0.5):
        """Discard everything already buffered (e.g. speaker frames sent
        while this client was busy elsewhere)."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            m = self.recv(timeout=max(0.1, deadline - time.monotonic()))
            if m is None:
                break

    def collect_binary(self, seconds, want_frames=10):
        """Collect binary (speaker) frames for `seconds`. Returns [payloads]."""
        frames = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and len(frames) < want_frames:
            m = self.recv(timeout=max(0.1, deadline - time.monotonic()))
            if m and m[0] == "binary":
                frames.append(m[1])
        return frames

    def _frame(self, payload, opcode):
        n = len(payload)
        mask = os.urandom(4)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        else:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        key = (mask * (n // 4 + 1))[:n]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")) \
            .to_bytes(n, "big") if n else b""
        self.s.sendall(bytes(hdr) + mask + masked)

    def send_text(self, obj):
        self._frame(json.dumps(obj).encode(), 0x1)

    def send_tone(self, chunks=1, phase=[0]):
        for _ in range(chunks):
            self._frame(tone(960, phase), 0x2)

    def send_oversized_header(self):
        self.s.sendall(bytes([0x82, 0xFF]) + struct.pack(">Q", 1 << 32) + os.urandom(4))

    def close_clean(self):
        self._frame(struct.pack(">H", 1000), 0x8)
        time.sleep(0.3)
        self.s.close()

    def drop(self):
        self.s.close()


def fetch(path):
    import http.client
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(HOST, PORT, context=ctx, timeout=5)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()


def tone(frames, phase=[0], hz=440, amp=12000):
    buf = bytearray()
    for _ in range(frames):
        buf += struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * phase[0] / 48000)))
        phase[0] += 1
    return bytes(buf)


def spawn_server(extra_args):
    return subprocess.Popen(
        [sys.executable, SERVER, "--port", str(PORT), "--name", NAME,
         "--description", "UniMic Test"] + extra_args,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True)


def interrupt_server(proc):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGINT)
    except (OSError, ValueError):
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def wait_for_port(proc, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            socket.create_connection((HOST, PORT), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


def drain_check():
    """The dummy mic drains at real time: 4 s of audio takes ~4 s."""
    mic = unimic.DummyMic(NAME + "Drain", "UniMic Drain Test")
    written = [0]
    inner = mic._write

    def counting(chunk):
        inner(chunk)
        written[0] += 1

    mic._write = counting
    mic.start()
    try:
        t0 = time.monotonic()
        deadline = t0 + 4.0
        phase = [0]
        while time.monotonic() < deadline:
            mic.buffer.push(tone(480, phase, amp=600))
            time.sleep(0.01)
        elapsed = time.monotonic() - t0
    finally:
        mic.stop()
    expected = elapsed / (unimic.FRAME_MS / 1000.0)
    ratio = written[0] / expected
    check("microphone drains at real time", 0.9 < ratio < 1.1,
          f"{written[0]} chunks in {elapsed:.1f}s, expected ~{expected:.0f}")
    check("draining did not underrun", mic.buffer.underruns <= 2,
          f"{mic.buffer.underruns} underruns")


def speaker_freq(frames):
    """Zero-crossing frequency of the left channel across all frames."""
    samples = []
    for f in frames:
        samples.extend(struct.unpack(f"<{len(f)//2}h", f)[0::2])
    loud = [i for i, v in enumerate(samples) if abs(v) > 3000]
    if not loud:
        return None
    seg = samples[loud[0]:loud[-1]]
    crossings = sum(1 for i in range(1, len(seg)) if (seg[i - 1] < 0) != (seg[i] < 0))
    return crossings / 2 / (len(seg) / 48000)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", default="dummy", choices=("dummy", "pipewire"))
    args = ap.parse_args()

    print("--- chunking helper ---")
    frames, rest = unimic.chunk_frames(b"0123456789ABCDEF" + b"XY", 8)
    check("chunk_frames splits exact frames", len(frames) == 2 and rest == b"XY",
          f"{len(frames)} frames, rest={rest!r}")

    print("--- the speaker direction has its own sink, not the default one ---")
    feed = unimic.SpeakerFeed(enabled=True, dummy=False,
                              sink_name=unimic.SPK_SINK_NAME)
    check("speaker feed captures the virtual speaker sink's monitor",
          feed._monitor_name() == "UniMicSpk.monitor", feed._monitor_name())
    check("the virtual speaker sink is not the default sink",
          unimic.SPK_SINK_NAME not in ("default", ""))
    check("VirtualSpeakerSink reports its monitor without touching audio",
          unimic.VirtualSpeakerSink().monitor == "UniMicSpk.monitor")
    check("dummy speaker sink reports its monitor",
          unimic.DummySpeakerSink().monitor == "dummy.monitor")

    print("--- the audio path itself ---")
    drain_check()

    proc = spawn_server(["--backend", args.backend])
    if not wait_for_port(proc):
        print("server failed to start:\n" + (proc.stdout.read() if proc.stdout else ""))
        return 1

    try:
        print("--- the page is served over TLS ---")
        status, body = fetch("/")
        check("GET / returns the phone page", status == 200 and b"UniMic" in body,
              f"HTTP {status}, {len(body)} bytes")
        check("the page has separate mic and speaker engines",
              b"micCtx" in body and b"spkCtx" in body)
        check("the page carries the capture worklet",
              b"registerProcessor('pcm'" in body)
        check("the page carries the playback worklet",
              b"registerProcessor('spk'" in body)
        check("echo cancellation defaults to on",
              b'id="ec" checked' in body)
        check("speaker survives the lock screen via a media element",
              b'id="spkAudio"' in body
              and b"createMediaStreamDestination" in body
              and b"mediaSession" in body)
        check("speaker has a silent keep-alive and a resume watchdog",
              b'id="keepAudio"' in body
              and b"silentWavURL" in body
              and b"startWatchdog" in body)
        status, _ = fetch("/nope")
        check("unknown paths 404", status == 404, f"HTTP {status}")

        print("--- claiming the microphone ---")
        a = WS()
        check("handshake upgrades", "101" in a.status, a.status)
        m = a.await_type("hello")
        check("server greets the owner with a token",
              m and m[0] == "text" and m[1].get("token"))
        token = m[1]["token"] if m else None
        check("hello advertises the speaker direction",
              m and m[1].get("speaker") is True and m[1].get("spk_channels") == 2)
        a.send_tone(5)

        print("--- a second device is turned away ---")
        b = WS()
        m = b.recv()
        check("it is told why", m and m[0] == "text" and m[1].get("reason") == "in-use",
              str(m))
        m = b.recv()
        check("and closed with code 4001", m and m[0] == "close" and m[1] == 4001, str(m))

        print("--- speaker audio flows down ---")
        frames = a.collect_binary(3.0, want_frames=25)
        check("speaker frames arrive", len(frames) >= 25,
              f"{len(frames)} frames in 3s")
        check("speaker frames are 20ms stereo 48kHz",
              all(len(f) == unimic.SPK_FRAME_BYTES for f in frames),
              f"sizes: {sorted({len(f) for f in frames})}")
        freq = speaker_freq(frames)
        check("speaker tone is 440 Hz stereo", freq is not None and 435 < freq < 445,
              f"{freq:.1f} Hz" if freq else "silent")

        print("--- the owner is unaffected, and stats cover both directions ---")
        a.send_tone(5)
        m = a.await_type("stats")
        check("still receiving stats", m is not None)
        check("stats name the speaker sink and frame count",
              m and m[1].get("speaker_sink") == "dummy"
              and m[1].get("spk_frames", 0) > 0, str(m[1]) if m else "")

        print("--- turning the speaker off stops the frames ---")
        a.send_text({"type": "spk", "want": False})
        # Frames already in the socket buffer were sent before the toggle;
        # drain them first, then the next 1.5 s must be silent.
        a.drain_binary(0.5)
        quiet = a.collect_binary(1.5, want_frames=3)
        check("no speaker frames while off", len(quiet) == 0,
              f"{len(quiet)} frames leaked")
        a.send_text({"type": "spk", "want": True})
        back = a.collect_binary(3.0, want_frames=5)
        check("speaker frames resume when turned back on", len(back) >= 5,
              f"{len(back)} frames")

        print("--- an oversized frame is refused ---")
        c = WS(token=token)
        c.await_type("hello")
        c.send_oversized_header()
        time.sleep(0.5)
        d = WS()
        m = d.recv()
        check("server survived and is still serving",
              m is not None and m[0] == "text", str(m))
        if m and m[0] == "text" and m[1].get("type") == "hello":
            d.close_clean()
        else:
            d.drop()

        print("--- an unexpected drop reserves the mic ---")
        try:
            a.drop()
        except OSError:
            pass
        time.sleep(0.2)
        e = WS()
        m = e.recv()
        check("a stranger cannot walk in",
              m and m[0] == "text" and m[1].get("type") == "denied", str(m))
        e.drop()
    finally:
        interrupt_server(proc)

    check("server shut down cleanly", proc.returncode in (0, None),
          f"exit {proc.returncode}")

    print()
    if failures:
        print(f"FAILED: {len(failures)}: " + "; ".join(failures))
        return 1
    print("all wire tests pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
