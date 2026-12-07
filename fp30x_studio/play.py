"""Play a multi-track Standard MIDI File on the FP-30X's own sound engine, over Bluetooth MIDI.

    ./play FILE.mid                    # the whole file
    ./play FILE.mid --start 25         # from bar 25 (needs "bar N" cues in the file)
    ./play FILE.mid --start 95s        # from 95 seconds in; 1:35 works too
    ./play FILE.mid --start 51 --duration 30
    ./play FILE.mid --dry-run          # tone map and bandwidth; touch no hardware

What it does, in order.

1. Every channel the file uses gets Reset All Controllers, Volume 100, Expression
   127, then Bank Select 121/0 and the file's program. CC0=121 is the FP-30X's
   GM2 bank (``tones.py``), so General MIDI program *p* lands on the piano's GM2
   tone with PC *p*+1 and LSB 0, which for every GM program is the GM2 "capital"
   tone of the same name (Flute, Oboe, Violin ...). Channel 10 gets the drum
   bank (MSB 120) instead. Every Program Change inside the file is sent the same
   way, bank first, because the piano only commits a bank on a Program Change.
2. The events stream against a monotonic clock. Each event is sent at
   ``t0 + its time``, computed from the start, never by summing deltas, so a
   late event does not push later ones back and nothing drifts over 5.5 minutes.
3. Expression (CC11) is thinned before sending: a change smaller than 2 is
   dropped unless it is where a ramp lands (its end or a turning point), and no
   channel gets more than 30 per second. BLE-MIDI moves a few kilobytes a second at best, and a controller
   stream that queues up behind the notes makes them late. ``--dry-run`` prints
   the before/after rates.
4. On Ctrl-C or at the end: All Sound Off, All Notes Off, Reset All Controllers
   and the documented initial Volume/Pan/Reverb/Chorus on all 16 channels, then
   Concert Piano on channels 1 and 4. Which channel the keys play on is not in
   the MIDI Implementation; Roland's support material points at 4, and 1 is the
   default part, so both are restored and the piano is left playable.
5. ``--start`` seeks: the channel state at that moment (bank and program, the
   latest value of each controller, pitch bend) is sent first, and note-offs for
   notes that began before the start point are dropped.

Transports are the ones ``./tone`` uses (:mod:`fp30x_studio.tone`): the
CoreMIDI port Audio MIDI Setup creates for the piano, or bleak straight to the
BLE characteristic in a child process (macOS kills a process that touches
Bluetooth without the permission).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, NamedTuple

from . import tone as T
from .tones import TONES, Tone

GM2_MSB = 121
DRUM_MSB = 120
DRUM_CHANNEL = 10
KEYS_CHANNELS = (1, 4)
_CHILD_ENV = "FP30X_PLAY_BLE_CHILD"

# Controllers whose meaning depends on the order they arrive in (RPN/NRPN
# selection and data entry). A seek replays these in order instead of keeping
# only the latest value.
_ORDERED_CCS = {6, 38, 96, 97, 98, 99, 100, 101}
# Bank select is re-sent with each program; channel-mode messages are not state.
_NOT_STATE_CCS = {0, 32} | set(range(120, 128))
# What Reset All Controllers resets on this piano (MIDI Implementation, CC121):
# modulation, expression, Hold 1, portamento, sostenuto, soft; plus bend and pressure.
_RESET_BY_121 = {1, 11, 64, 65, 66, 67}


class Event(NamedTuple):
    t: float       # seconds from the start of the file
    msg: bytes     # one complete channel message


@dataclass
class Song:
    path: Path
    events: list[Event]                 # channel messages, in send order
    length: float                       # seconds, including any tail after the last note
    bars: dict[int, float] = field(default_factory=dict)       # "bar N" cue -> seconds
    markers: list[tuple[float, str]] = field(default_factory=list)
    names: dict[int, str] = field(default_factory=dict)        # channel 1-16 -> track name
    skipped_sysex: int = 0

    def channels(self) -> list[int]:
        return sorted({(e.msg[0] & 0x0F) + 1 for e in self.events})

    def programs(self) -> dict[int, int]:
        """Channel (1-16) -> its first program (0-127); 0 if the file never sets one."""
        out: dict[int, int] = {}
        for e in self.events:
            if e.msg[0] & 0xF0 == 0xC0:
                out.setdefault((e.msg[0] & 0x0F) + 1, e.msg[1])
        return {ch: out.get(ch, 0) for ch in self.channels()}


# ------------------------------------------------------------------ loading

def _rank(msg: bytes) -> int:
    """Same-time order after thinning: controllers and programs, then notes.

    Note-ons and note-offs share a rank so they keep the file's own order; a
    zero-length note (on and off at one tick) reordered to off-then-on would hang.
    """
    return 2 if msg[0] & 0xF0 in (0x80, 0x90) else 1


def load(path: str | Path) -> Song:
    import mido

    path = Path(path).expanduser()
    mid = mido.MidiFile(str(path))
    if mid.type == 2:
        raise ValueError("type-2 MIDI files (independent sequences) are not supported")
    tpb = mid.ticks_per_beat
    names: dict[int, str] = {}
    for tr in mid.tracks:
        chans = {m.channel for m in tr if not m.is_meta and hasattr(m, "channel")}
        tname = next((m.name for m in tr if m.type == "track_name"), "")
        for ch in chans:
            names.setdefault(ch + 1, tname)

    events: list[Event] = []
    bars: dict[int, float] = {}
    markers: list[tuple[float, str]] = []
    tempo, secs, skipped = 500000, 0.0, 0
    for msg in mido.merge_tracks(mid.tracks):
        secs += mido.tick2second(msg.time, tpb, tempo)
        if msg.is_meta:
            if msg.type == "set_tempo":
                tempo = msg.tempo
            elif msg.type in ("cue_marker", "marker"):
                m = re.fullmatch(r"\s*bar\s+(\d+)\s*", msg.text, re.I)
                if m:
                    bars.setdefault(int(m[1]), secs)
                elif msg.type == "marker":
                    markers.append((secs, msg.text))
            continue
        if msg.type == "sysex":
            skipped += 1
            continue
        b = bytes(msg.bytes())
        if not b or b[0] >= 0xF0:
            continue
        events.append(Event(secs, b))
    return Song(path, events, secs, bars, markers, names, skipped)


# ------------------------------------------------------------------ tone map

def gm2_tone(channel: int, program: int) -> Tone:
    """The FP-30X tone a GM program lands on: GM2 bank, LSB 0; drum bank on channel 10."""
    if not 0 <= program <= 127:
        raise ValueError(f"program byte must be 0-127, got {program}")
    if channel == DRUM_CHANNEL:
        drums = [t for t in TONES if t.group == "Drums" and t.msb == DRUM_MSB]
        return next((t for t in drums if t.program == program), drums[0])
    hit = [t for t in TONES if t.group == "GM2" and t.msb == GM2_MSB and t.lsb == 0 and t.program == program]
    if not hit:
        raise LookupError(f"no GM2 tone with LSB 0 for program byte {program}")
    return hit[0]


def _cc(channel: int, control: int, value: int) -> bytes:
    return bytes([0xB0 | (channel - 1), control, value])


def channel_setup(channel: int, program: int) -> list[bytes]:
    """Reset a channel, give it sane levels, and select the GM2 tone for ``program``."""
    return [_cc(channel, 121, 0), _cc(channel, 7, 100), _cc(channel, 11, 127),
            *T.tone_messages(gm2_tone(channel, program), channel)]


def setup_messages(song: Song) -> list[bytes]:
    out: list[bytes] = []
    for ch, prog in song.programs().items():
        out += channel_setup(ch, prog)
    return out


def expand_program_changes(events: list[Event]) -> list[Event]:
    """Each Program Change becomes Bank Select MSB, LSB, Program Change, at the same time.

    Any Bank Select the file carries itself is dropped: the bank always comes from
    :func:`gm2_tone`, so a stray CC0 cannot move a channel off the GM2 bank.
    """
    out: list[Event] = []
    for e in events:
        hi, ch = e.msg[0] & 0xF0, (e.msg[0] & 0x0F) + 1
        if hi == 0xB0 and e.msg[1] in (0, 32):
            continue
        if hi == 0xC0:
            out += [Event(e.t, m) for m in T.tone_messages(gm2_tone(ch, e.msg[1]), ch)]
        else:
            out.append(e)
    return out


# ------------------------------------------------------------------ thinning

def thin_cc(events: list[Event], control: int = 11, min_delta: int = 2,
            max_rate: float = 30.0, settle: float = 1.0) -> list[Event]:
    """Thin one controller's stream on every channel, keeping where it lands.

    Per channel, a change is sent when it differs from the last *sent* value by
    at least ``min_delta``, or when it is where a ramp lands: the last change on
    that channel, one followed by no change for ``settle`` seconds, or a turning
    point (the next change goes the other way). So a ramp always arrives at its
    true final value. ``settle`` must exceed the file's controller sampling
    interval: the orchestration writes CC11 every sixteenth, 0.3-0.4 s at the
    nocturne's tempos. Sends are at least ``1/max_rate`` apart: one that falls
    sooner is postponed to the earliest allowed time, unless a newer value is
    due by then, in which case the newer one carries it.
    """
    gap = 1.0 / max_rate if max_rate > 0 else 0.0
    series: dict[int, list[tuple[int, Event]]] = defaultdict(list)
    keep: list[tuple[float, int, int, Event]] = []
    for i, e in enumerate(events):
        if e.msg[0] & 0xF0 == 0xB0 and e.msg[1] == control:
            series[e.msg[0] & 0x0F].append((i, e))
        else:
            keep.append((e.t, _rank(e.msg), i, e))
    for ch, ser in series.items():
        last_v, last_t = None, float("-inf")
        for k, (i, e) in enumerate(ser):
            v = e.msg[2]
            nxt = ser[k + 1][1].t if k + 1 < len(ser) else None
            d_in = v - ser[k - 1][1].msg[2] if k else 0
            d_out = ser[k + 1][1].msg[2] - v if nxt is not None else 0
            turning = d_in * d_out < 0
            end_of_run = nxt is None or nxt - e.t > settle or turning
            if v == last_v:
                continue
            if last_v is not None and abs(v - last_v) < min_delta and not end_of_run:
                continue
            at = max(e.t, last_t + gap)
            if nxt is not None and at >= nxt and not end_of_run:
                continue
            keep.append((at, 1, i, Event(at, e.msg)))
            last_v, last_t = v, at
    keep.sort(key=lambda x: (x[0], x[1], x[2]))
    return [e for *_, e in keep]


# ------------------------------------------------------------------ bandwidth

def ble_bytes(groups: list[list[bytes]]) -> int:
    """Bytes on the BLE-MIDI link: a header per packet, a timestamp byte per message, no running status."""
    return sum(1 + sum(1 + len(m) for m in g) for g in groups if g)


def _peak(events: list[Event], window: float) -> tuple[int, int, float]:
    """Most messages, most bytes, and where the busiest span starts, over any ``window`` seconds."""
    peak_n = peak_b = 0
    peak_at = 0.0
    j = run_b = 0
    for i, e in enumerate(events):          # span [events[j].t, events[j].t + window) ending at i
        run_b += len(e.msg)
        while e.t - events[j].t >= window:
            run_b -= len(events[j].msg)
            j += 1
        if i - j + 1 > peak_n:
            peak_n, peak_at = i - j + 1, events[j].t
        peak_b = max(peak_b, run_b)
    return peak_n, peak_b, peak_at


def bandwidth(events: list[Event], window: float = 0.1) -> dict:
    """Message and byte rates: means over the file, and peaks over any ``window``-second span.

    ``peak_*`` counts everything; ``music_peak_*`` leaves out the messages at the
    very first instant, which in a rendered file are the per-channel set-up burst
    (programs, volumes, pans) rather than the music. ``cc11_max_per_ch_1s`` is the
    most CC11 messages any one channel gets in any one second.
    """
    n = len(events)
    if not n:
        return {"messages": 0, "bytes": 0, "seconds": 0.0}
    span = max(events[-1].t - events[0].t, 1e-9)
    total = sum(len(e.msg) for e in events)
    ble = ble_bytes([g for _, g in group_by_time(events)])
    peak_n, peak_b, peak_at = _peak(events, window)
    music = [e for e in events if e.t > events[0].t + 1e-9]
    m_n, m_b, m_at = _peak(music, window) if music else (0, 0, 0.0)
    per_ch: dict[int, list[Event]] = defaultdict(list)
    for e in events:
        if e.msg[0] & 0xF0 == 0xB0 and e.msg[1] == 11:
            per_ch[e.msg[0] & 0x0F].append(e)
    return {
        "messages": n, "bytes": total, "ble_bytes": ble, "seconds": round(span, 2),
        "cc11": sum(len(v) for v in per_ch.values()),
        "cc11_max_per_ch_1s": max((_peak(v, 1.0)[0] for v in per_ch.values()), default=0),
        "msgs_per_s": round(n / span, 1), "bytes_per_s": round(total / span, 1),
        "ble_bytes_per_s": round(ble / span, 1),
        "peak_msgs_100ms": peak_n, "peak_bytes_100ms": peak_b, "peak_at_s": round(peak_at, 2),
        "music_peak_msgs_100ms": m_n, "music_peak_bytes_100ms": m_b, "music_peak_at_s": round(m_at, 2),
    }


# ------------------------------------------------------------------ seeking

def state_at(events: list[Event], at: float) -> list[bytes]:
    """Messages that put every channel where the file has it just before ``at``.

    Bank and program, the latest value of each ordinary controller, the RPN/NRPN
    controllers in their original order, and pitch bend and channel pressure.
    Expects events whose Program Changes are already expanded (or not; a bare
    Program Change is expanded here).
    """
    prog: dict[int, int] = {}
    ccs: dict[int, dict[int, int]] = defaultdict(dict)
    ordered: dict[int, list[bytes]] = defaultdict(list)
    other: dict[int, dict[int, bytes]] = defaultdict(dict)
    for e in events:
        if e.t >= at:
            break
        hi, ch = e.msg[0] & 0xF0, (e.msg[0] & 0x0F) + 1
        if hi == 0xC0:
            prog[ch] = e.msg[1]
        elif hi == 0xB0:
            c = e.msg[1]
            if c in _ORDERED_CCS:
                ordered[ch].append(e.msg)
            elif c == 121:                      # Reset All Controllers clears what it resets
                ccs[ch] = {k: v for k, v in ccs[ch].items() if k not in _RESET_BY_121}
                other[ch].clear()
            elif c not in _NOT_STATE_CCS:
                ccs[ch].pop(c, None)            # re-insert: keep last-set order
                ccs[ch][c] = e.msg[2]
        elif hi in (0xD0, 0xE0):
            other[ch][hi] = e.msg
    out: list[bytes] = []
    for ch in sorted(set(prog) | set(ccs) | set(ordered) | set(other)):
        if ch in prog:
            out += T.tone_messages(gm2_tone(ch, prog[ch]), ch)
        out += [_cc(ch, c, v) for c, v in ccs[ch].items()]
        out += ordered[ch]
        out += [other[ch][k] for k in sorted(other[ch])]
    return out


def events_from(events: list[Event], at: float, until: float | None = None) -> list[Event]:
    """Events in ``[at, until)``, shifted to start at 0, minus note-offs for notes struck before ``at``."""
    held: dict[tuple[int, int], int] = defaultdict(int)
    out: list[Event] = []
    for e in events:
        hi, ch = e.msg[0] & 0xF0, e.msg[0] & 0x0F
        is_on = hi == 0x90 and e.msg[2] > 0
        is_off = hi == 0x80 or (hi == 0x90 and e.msg[2] == 0)
        key = (ch, e.msg[1]) if is_on or is_off else None
        if e.t < at:
            if is_on:
                held[key] += 1
            elif is_off and held[key]:
                held[key] -= 1
            continue
        if until is not None and e.t >= until:
            break
        if is_off and held[key]:
            held[key] -= 1
            continue
        out.append(Event(e.t - at, e.msg))
    return out


def group_by_time(events: list[Event]) -> list[tuple[float, list[bytes]]]:
    groups: list[tuple[float, list[bytes]]] = []
    for e in events:
        if groups and abs(groups[-1][0] - e.t) < 1e-9:
            groups[-1][1].append(e.msg)
        else:
            groups.append((e.t, [e.msg]))
    return groups


def parse_start(text: str, song: Song) -> tuple[float, str]:
    """``25`` is bar 25; ``95s``, ``95.5s`` and ``1:35`` are times. Returns (seconds, label)."""
    s = text.strip().lower()
    m = re.fullmatch(r"(?:bar\s*)?(\d+)", s)
    if m:
        bar = int(m[1])
        if not song.bars:
            raise ValueError(f"{song.path.name} has no 'bar N' cues, so bars cannot be found; "
                             f"give a time instead, e.g. --start {bar}s or --start 1:30")
        if bar not in song.bars:
            raise ValueError(f"no bar {bar}; this file has bars {min(song.bars)}-{max(song.bars)}")
        return song.bars[bar], f"bar {bar}"
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*s", s)
    if m:
        return float(m[1]), f"{float(m[1]):.1f} s"
    m = re.fullmatch(r"(\d+):(\d{1,2}(?:\.\d+)?)", s)
    if m:
        secs = int(m[1]) * 60 + float(m[2])
        return secs, f"{secs:.1f} s"
    raise ValueError(f"--start {text!r}: give a bar number (25), seconds (95s) or minutes:seconds (1:35)")


# ------------------------------------------------------------------ cleanup

def cleanup_messages(keys_channels: tuple[int, ...] = KEYS_CHANNELS) -> list[bytes]:
    """Silence everything, reset every channel to the documented initial values, give the keys their piano back."""
    out: list[bytes] = []
    for ch in range(1, 17):
        out += [_cc(ch, 120, 0),       # All Sound Off: cut now, tails included
                _cc(ch, 121, 0),       # Reset All Controllers: Hold off, Expression 127, bend centre
                _cc(ch, 123, 0),       # All Notes Off, after Hold is off so held notes stop too
                _cc(ch, 7, 100),       # Volume, initial 100 (MIDI Implementation)
                _cc(ch, 10, 64),       # Pan, initial centre
                _cc(ch, 91, 40),       # Reverb send, initial 40
                _cc(ch, 93, 0)]        # Chorus send, initial 0
    concert = next(t for t in TONES if t.group == "Piano" and t.number == 1)
    for ch in keys_channels:
        out += T.tone_messages(concert, ch)
    return out


# ------------------------------------------------------------------ streaming

@dataclass
class Plan:
    setup: list[bytes]
    groups: list[tuple[float, list[bytes]]]
    end_at: float                      # seconds after start to stop (tail included)
    before: dict
    after: dict


def build(song: Song, start: float = 0.0, duration: float | None = None, *, thin: bool = True,
          min_delta: int = 2, max_rate: float = 30.0) -> Plan:
    if start < 0 or start >= song.length:
        raise ValueError(f"start {start:.1f} s is outside the file (0-{song.length:.1f} s)")
    expanded = expand_program_changes(song.events)
    before = bandwidth(expanded)
    thin_ = (lambda ev: thin_cc(ev, 11, min_delta, max_rate)) if thin else (lambda ev: ev)
    after = bandwidth(thin_(expanded))
    until = start + duration if duration is not None else None
    # Cut first, then thin, so the first CC11 after the start point is always sent
    # and nothing thinned away before the cut can leave a channel on a stale value.
    stream = thin_(events_from(expanded, start, until))
    # Seek state from the unthinned stream: the true controller values at ``start``.
    setup = setup_messages(song) + (state_at(expanded, start) if start > 0 else [])
    end_at = song.length - start if until is None else min(duration, song.length - start)
    return Plan(setup, group_by_time(stream), end_at, before, after)


Wait = Callable[[float], "asyncio.Future[bool]"]


@dataclass
class Timing:
    sent: int = 0
    max_late_ms: float = 0.0
    total_late_ms: float = 0.0
    late_over_10ms: int = 0
    stopped_at: float | None = None

    def summary(self) -> str:
        mean = self.total_late_ms / self.sent if self.sent else 0.0
        return (f"{self.sent} sends; lateness mean {mean:.2f} ms, max {self.max_late_ms:.1f} ms, "
                f"{self.late_over_10ms} over 10 ms")


async def stream(out, groups: list[tuple[float, list[bytes]]], end_at: float, *,
                 clock: Callable[[], float] = time.monotonic, wait=None) -> Timing:
    """Send each group at ``t0 + at`` on ``clock``; return lateness stats.

    ``wait(seconds)`` sleeps (``seconds`` may be 0) and returns True if playback
    was stopped; it is called before every group, so a stop lands even while
    the stream runs behind. Tests pass a fake one that advances a fake clock.
    """
    if wait is None:
        async def wait(s: float) -> bool:
            await asyncio.sleep(max(s, 0))
            return False
    timing = Timing()
    t0 = clock()
    for at, msgs in groups:
        delay = t0 + at - clock()
        if await wait(max(delay, 0.0)):
            timing.stopped_at = clock() - t0
            return timing
        late = max(0.0, (clock() - t0 - at) * 1000)
        await out.send(msgs)
        timing.sent += 1
        timing.total_late_ms += late
        timing.max_late_ms = max(timing.max_late_ms, late)
        timing.late_over_10ms += late > 10
    rest = t0 + end_at - clock()
    if rest > 0 and await wait(rest):
        timing.stopped_at = clock() - t0
    return timing


# ------------------------------------------------------------------ output

def _describe_echo(echo: list[bytes]) -> str:
    if not echo:
        return "piano sent nothing back"
    kinds = defaultdict(int)
    for m in echo:
        kinds[f"{m[0]:02x}"[0] + "x" if m[0] < 0xF0 else f"{m[0]:02x}"] += 1
    head = " | ".join(m.hex(" ") for m in echo[:12])
    return f"piano sent back {len(echo)} messages (by status: {dict(kinds)}): {head}{' ...' if len(echo) > 12 else ''}"


def stop_waiter(stop: asyncio.Event):
    """A ``wait`` for :func:`stream` that ends early when ``stop`` is set."""
    async def wait(s: float) -> bool:
        if stop.is_set():
            return True
        if s <= 0:
            await asyncio.sleep(0)               # let a pending signal callback run
            return stop.is_set()
        try:
            await asyncio.wait_for(stop.wait(), s)
            return True
        except TimeoutError:
            return False
    return wait


async def perform(out, plan: Plan, cleanup: list[bytes], wait, listen: float = 0.0) -> Timing | None:
    """Setup, stream, and cleanup in a ``finally``: whatever happens, the piano is reset."""
    timing = None
    try:
        await out.send(plan.setup)
        await asyncio.sleep(0.05)
        print(f"playing {plan.end_at:.1f} s; Ctrl-C stops and resets the piano", flush=True)
        timing = await stream(out, plan.groups, plan.end_at, wait=wait)
    finally:
        await out.send(cleanup)
        if listen > 0:
            await asyncio.sleep(listen)
        print("cleanup sent: all notes off on 16 channels, Concert Piano on channels "
              + ", ".join(map(str, KEYS_CHANNELS)), flush=True)
        if timing:
            where = f"stopped at {timing.stopped_at:.1f} s; " if timing.stopped_at is not None else ""
            print(f"{where}{timing.summary()}", flush=True)
        print(_describe_echo(out.echo), flush=True)
    return timing


async def _run(transport: str, plan: Plan, cleanup: list[bytes], scan: float, listen: float) -> int:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    # SIGHUP too: closing the terminal must still reset the piano.
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)

    if transport == "coremidi":
        port = T.coremidi_port()
        if port is None:
            raise ConnectionError("no CoreMIDI output named like 'FP-30X'. Connect the piano in "
                                  "Audio MIDI Setup (docs/connecting-the-piano.md), or use --transport ble.")
        out = T.CoreMidiOut(port)
        print(f"sending to CoreMIDI port {port!r}", flush=True)
    else:
        out = await T.BleOut.connect(scan)   # splits each group to fit the MTU
    try:
        timing = await perform(out, plan, cleanup, stop_waiter(stop), listen)
    finally:
        await out.close()
    return 130 if timing and timing.stopped_at is not None else 0


def _ble_in_child(argv: list[str]) -> int:
    env = dict(os.environ, **{_CHILD_ENV: "1"})
    proc = subprocess.Popen([sys.executable, "-m", "fp30x_studio.play", *argv, "--transport", "ble"], env=env)
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)   # the child gets Ctrl-C and cleans up
    try:
        rc = proc.wait()
    finally:
        signal.signal(signal.SIGINT, old)
    if rc in (-6, 134):
        print("Bluetooth access was refused: macOS killed the process (SIGABRT) because this "
              "terminal app lacks the Bluetooth permission. Connect the piano in Audio MIDI Setup "
              "and use --transport coremidi, or run from a terminal that has the permission.",
              file=sys.stderr)
    return 1 if rc < 0 or (rc > 128 and rc != 130) else rc


def _fmt_bw(b: dict) -> str:
    return (f"{b['messages']} msgs, {b['msgs_per_s']} msg/s, {b['bytes_per_s']} B/s MIDI, "
            f"{b['ble_bytes_per_s']} B/s BLE-MIDI; busiest 100 ms: {b['peak_msgs_100ms']} msgs / "
            f"{b['peak_bytes_100ms']} B at {b['peak_at_s']} s (opening set-up), "
            f"{b['music_peak_msgs_100ms']} msgs / {b['music_peak_bytes_100ms']} B in the music at "
            f"{b['music_peak_at_s']} s; CC11 {b['cc11']} total, at most {b['cc11_max_per_ch_1s']}/s on one channel")


def describe(song: Song, plan: Plan, label: str, start: float) -> str:
    lines = [f"{song.path.name}: {len(song.events)} channel messages, {song.length:.1f} s, "
             f"channels {', '.join(map(str, song.channels()))}"]
    if song.skipped_sysex:
        lines.append(f"  {song.skipped_sysex} SysEx messages in the file are not sent")
    lines.append(f"{'ch':>3}  {'track':20} {'GM prog':>7}  FP-30X tone")
    for ch, prog in song.programs().items():
        t = gm2_tone(ch, prog)
        lines.append(f"{ch:>3}  {song.names.get(ch, ''):20} {prog + 1:>7}  {t.name} "
                     f"[{T._label(t)}]  CC0={t.msb} CC32={t.lsb} PC={t.pc}")
    lines.append(f"start {label} ({start:.1f} s), play {plan.end_at:.1f} s, "
                 f"{len(plan.setup)} setup messages, {sum(len(g) for _, g in plan.groups)} to stream")
    lines.append(f"before thinning: {_fmt_bw(plan.before)}")
    lines.append(f"after thinning:  {_fmt_bw(plan.after)}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    p = argparse.ArgumentParser(prog="play", description="Play a MIDI file on the Roland FP-30X's own GM2 sounds.")
    p.add_argument("file", type=Path)
    p.add_argument("--start", default=None, help="bar number (25), seconds (95s) or m:ss (1:35)")
    p.add_argument("--duration", type=float, help="seconds to play from the start point")
    p.add_argument("--transport", choices=("auto", "coremidi", "ble"), default="auto")
    p.add_argument("--no-thin", action="store_true", help="send every CC11 in the file")
    p.add_argument("--min-delta", type=int, default=2, help="smallest CC11 change sent mid-ramp (default 2)")
    p.add_argument("--max-rate", type=float, default=30.0, help="CC11 sends per second per channel, at most (default 30)")
    p.add_argument("--listen", type=float, default=1.0, help="seconds to wait after cleanup for what the piano sends back")
    p.add_argument("--scan", type=float, default=20.0, help="BLE scan timeout in seconds")
    p.add_argument("--dry-run", action="store_true", help="print the tone map and bandwidth; send nothing")
    a = p.parse_args(argv)
    if a.duration is not None and a.duration <= 0:
        p.error("--duration must be positive")

    try:
        song = load(a.file)
        start, label = parse_start(a.start, song) if a.start else (0.0, "the beginning")
        plan = build(song, start, a.duration, thin=not a.no_thin, min_delta=a.min_delta, max_rate=a.max_rate)
    except (OSError, ValueError, LookupError, EOFError) as e:
        print(f"play: {e}", file=sys.stderr)
        return 2

    if a.dry_run or not os.environ.get(_CHILD_ENV):
        print(describe(song, plan, label, start), flush=True)
    if a.dry_run:
        print(f"cleanup: {len(cleanup_messages())} messages (16 channels reset, Concert Piano on "
              f"{', '.join(map(str, KEYS_CHANNELS))})")
        return 0

    transport = a.transport
    if transport == "auto":
        transport = "coremidi" if T.coremidi_port() else "ble"
    if transport == "ble" and not os.environ.get(_CHILD_ENV):
        return _ble_in_child(T._without_transport(argv))
    try:
        return asyncio.run(_run(transport, plan, cleanup_messages(), a.scan, a.listen))
    except Exception as e:  # bleak and rtmidi raise their own types; report, don't trace
        print(f"play: {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
