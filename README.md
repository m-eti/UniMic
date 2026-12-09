# UniMic

Turn any phone into a microphone **and** a speaker for your PC, on
Fedora / PipeWire. No phone app.

```
phone mic ──wss──> unimic.py ──> virtual mic ──> Zoom / Discord / OBS
Zoom / Discord ──> virtual speaker sink ──> unimic.py ──wss──> phone speaker
(laptop speakers: silent)
```

If you just want it working, read [INSTRUCTIONS.txt](INSTRUCTIONS.txt).
The rest of this file is how it works and why.

## The problem, and the correction

Originally audio only went one way. The conference came out of the
laptop speakers, leaked back into the phone microphone, and the remote
speaker heard themselves a second later.

An early attempt tried to fix that by *also* sending the laptop output to the
phone — but it left the laptop speakers playing. That made the echo
**worse**, and the reason is worth stating plainly, because it is the
whole design: the phone microphone then heard the laptop speakers
too, and that sound is not in the phone's echo-canceller reference
at all. The canceller only knows what the phone itself plays. A
second speaker playing the same call, in the same room, is
uncancellable by construction.

The fix creates an **independent
output for the phone** — a virtual sink called
**UniMic (Phone Speaker)**. The conference app sends its audio
there instead of to the laptop speakers, UniMic captures that
sink's monitor and sends it to the phone, and the phone plays it.
The laptop speakers stay silent, so the only conference sound in
the room is the sound the phone itself produced — and that is
exactly the sound its echo canceller is built to remove:

* **The reference is bit-exact.** The phone plays the very samples
  it must cancel, at the same 48 kHz, with no room transfer to guess.
* **The canceller runs next to the microphone.** iOS and Android
  tune their echo canceller for their own speaker and mic; the
  browser's `echoCancellation` (on by default) drives it.
* **There is no second source.** Nothing comes out of the laptop
  speakers while the call is routed this way.

## How the two directions work

### Microphone (up): phone → apps

The phone captures mono 48 kHz PCM and streams it over a WebSocket;
the server feeds it into a PipeWire virtual source
(`Audio/Source/Virtual`, created with `pactl`), so any app sees an
ordinary microphone called **UniMic (Phone)**.

### Laptop audio (down): virtual sink → phone

The server creates a second device of its own, a plain null sink
named `UniMicSpk` — **UniMic (Phone Speaker)** — and records its
monitor (`UniMicSpk.monitor`) with `parecord`. That monitor carries
only what apps send to that sink: the conference, when you select
it as the app's output. No system sounds, no laptop speaker, and
no phone microphone (that goes to the virtual source, not to any
sink), so there is no feedback loop on the laptop side.

It is sent as raw stereo 48 kHz PCM, 20 ms frames (3840 bytes),
over the *same* WebSocket. No per-frame header is needed: binary
frames from the server can only be speaker audio, binary frames
from the phone can only be microphone audio — the direction tells
them apart.

The phone plays it through its own jitter-buffering AudioWorklet
(~100 ms pre-buffer, silence on underrun, oldest audio dropped
past ~300 ms).

**In your conference app, select both devices:**

| | Select |
|---|---|
| Input (microphone) | **UniMic (Phone)** |
| Output (speaker) | **UniMic (Phone Speaker)** |

If you only select the input and leave the output on the laptop
speakers, you have rebuilt the original problem — the phone will
be silent and the echo will be back.

### Calls in a browser (Google Meet, etc.)

A browser call cannot pick an output per app; it uses the system
default. For those, run UniMic with:

```bash
python3 unimic.py --default-output
```

That makes **UniMic (Phone Speaker)** the system default output
while UniMic runs, and restores your previous default when it
stops. Everything the browser plays then goes to the phone.

### Why two AudioContexts on the phone

The page keeps capture and playback on two separate engines:

* `micCtx` — `getUserMedia` → gain → PCM worklet → WebSocket
* `spkCtx` — WebSocket → playback worklet → gain → output

They share no node, no worklet and no gain. On iOS a single
AudioContext doing both capture and playback can be torn down
when the screen locks, taking the microphone with it. Two
independent engines keep rendering independently: the playback
engine is fed continuously (even silence frames keep it rendering,
so the audio session never goes idle) while the capture engine
keeps streaming the mic. The echo canceller still works across
them — it lives in the OS audio session both contexts share, and
its reference is whatever this page is playing.

## Quality and latency

* **No codec, either way.** Raw s16 PCM at 48 kHz in both
  directions: mono up, stereo down. No compression artefacts, no
  codec delay. On a LAN that is ~0.8 Mbit/s up + ~1.5 Mbit/s down.
* **48 kHz everywhere.** Browser, capture and virtual devices all
  run at 48 kHz, so nothing is resampled anywhere in the chain.
* **Jitter buffers on both ends.** Mic: 120 ms pre-buffer on the
  server, 400 ms max. Speaker: ~100 ms pre-buffer in the phone
  worklet, ~300 ms max. Gaps become silence, never a stalled
  stream; latency creep is corrected by dropping the oldest audio.
* **TCP_NODELAY** is set on the WebSocket, and frames are sent as
  soon as a full 20 ms frame exists.
* **Gain on the phone, in float.** Mic volume (0–300%) and speaker
  volume (0–200%) are applied as GainNodes, so boosting does not
  raise a quantised noise floor.
* **Echo cancellation on by default.** Turning it off brings the
  echo back; the page warns you if you start with it off.

## Requirements

**On the laptop (Fedora 46):** Python 3.8+, no pip packages.

```
sudo dnf install pipewire pipewire-pulse pulseaudio-utils
```

That provides `pactl`, `pw-cat`, `pw-link` and `parecord`.
`openssl` is used for the certificate when present, but is not
required — UniMic writes its own certificate otherwise.

**On the phone:** any browser with AudioWorklet support — Chrome
66+, Firefox 76+, Safari 14.1 / iOS 14.5+. Nothing to install.

WiFi is not required. Anything that routes IP to your PC works,
including USB tethering or the phone's hotspot.

## Use

```bash
python3 unimic.py
```

It prints a URL like `https://192.168.1.190:8443/`. Open that on
the phone, tap through the certificate warning, then tap **Start
microphone**.

Then, in Zoom / Discord / OBS, pick **UniMic (Phone)** as the
input **and UniMic (Phone Speaker) as the output**. Your laptop
speakers will go silent during the call — that is the fix working,
not a bug. Switch the output back to your speakers afterwards if
you want laptop sound again.

The page shows, for the mic, a level meter, volume slider and stats
(buffer, bytes sent, dropouts, link); for laptop audio, a separate
level meter, volume slider, on/off toggle and stats (speaker buffer,
bytes received, dropouts, which sink is being captured).

Ctrl-C shuts everything down cleanly: it removes the virtual mic
and the virtual speaker sink, and restores the default output if
`--default-output` changed it.

### Options

```
--port 8443            listen port
--name UniMic          virtual source node name
--description "..."    name shown in app microphone lists
--monitor SINK         capture this sink's monitor instead of the
                       virtual speaker sink's (advanced only)
--no-speaker           microphone only (the echo returns)
--default-output       make the virtual speaker sink the system
                       default output while running (for browser calls)
--backend auto|pipewire|dummy
                       dummy is test-only: no real audio devices
--list-devices         show the devices UniMic creates and your own sinks
--check                report whether this machine is ready, exit 0 if so
--certdir ./certs      where the self-signed cert lives
```

### Is this machine ready?

```bash
python3 unimic.py --check
```

Reports what's present and what's missing, and exits 0 only when
both directions can run. It changes nothing.

### One device at a time

The first device to start streaming owns the microphone (and the
speaker feed with it). Anyone else is refused with *"Another device
is already using the microphone"*. The holder is identified by a
secret token, not by IP. Losing WiFi reserves the mic for the owner
for 30 seconds so its automatic reconnect wins; pressing **Stop**
frees it immediately.

## Troubleshooting

**The other side still hears themselves**
Check, in order: (1) the conference app's *output* is
**UniMic (Phone Speaker)** — not the laptop speakers; (2) *Echo
cancellation* is on in the Capture card; (3) *Play laptop audio
on this phone* is on; (4) the *Speaker level* meter on the phone
is moving while the conference talks. If the laptop speakers are
playing the call at all, the routing is wrong — that is the echo.

**I hear nothing on the phone**
The conference app's output is probably still on the laptop
speakers. Select **UniMic (Phone Speaker)** as its output. For a
browser call, restart UniMic with `--default-output`.

**Speaker level is flat / "Capturing: No"**
Run `python3 unimic.py --check`. `parecord` must be installed,
and the virtual speaker sink must have been created (the server
log says so at startup). Check the sink exists while UniMic runs:
`pactl list sinks short` should show `UniMicSpk`.

**Audio stops when the screen turns off**
Leave *Keep screen awake* on. The speaker is routed through
a real `<audio>` element (media playback, which iOS keeps alive on the
lock screen, with lock-screen Now Playing), plus a silent keep-alive
loop and a watchdog that re-resumes a suspended engine every 2 s —
so mic and speaker should both survive locking now. If the speaker
still cuts on lock, check two things: (1) the lock-screen media controls show "UniMic — Laptop
audio" — if they do, the media route is active and the speaker is
being played by iOS itself, not by the page. A browser that is fully
suspended by the OS cannot stream at all, but that is no longer the
normal case.

**Buffer climbing, dropouts rising**
WiFi congestion. Move closer to the router, or use the phone's
hotspot. Both buffers self-correct by dropping old audio once
latency passes their maximum.

**No "UniMic (Phone)" / "UniMic (Phone Speaker)" in the app's list**
Some apps cache the device list at startup. Restart the app after
starting UniMic.

**Too quiet, or distorted**
Use the Mic / Speaker volume sliders on the phone page.
If the mic meter turns amber, back off — nothing downstream can
undo clipping.

## Tests

```bash
python3 tests/test_lock.py    # who owns the mic, and when
python3 tests/test_cert.py    # the built-in certificate generator
python3 tests/test_wire.py    # real server, real WSS, both directions
```

`test_wire.py` runs the server with `--backend dummy`, so it needs
no PipeWire at all. It streams a 440 Hz mic tone in, checks the
440 Hz stereo speaker tone coming back, and checks that turning the
speaker off with a control message actually stops the frames and
turning it back on resumes them. It also checks the mic drain rate,
the virtual speaker sink's monitor name, the lock, and that an
oversized frame does not kill the server.

## About that certificate warning

`getUserMedia` only works in a secure context, so plain HTTP is out.
The server generates a self-signed certificate for your LAN IP on
first run — tap *Advanced > Proceed*. The cert lasts 10 years and
regenerates if your LAN address changes.

## Security

TLS isn't optional here. The audio crosses the network as raw PCM,
and over plain `ws://` anyone on your WiFi could listen. `wss://`
also covers the lock token. Cross-origin WebSocket upgrades are
refused. The mic lock isn't authentication: on an untrusted network,
treat the URL as the only thing standing between a stranger and
the microphone.

## License

MIT. See [LICENSE](LICENSE).