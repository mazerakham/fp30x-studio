"""Switch the FP-30X's tone from the Mac: Bank Select MSB, Bank Select LSB, Program Change.

    ./tone strings                 # by name: case-, space- and punctuation-insensitive
    ./tone "concert piano"         # back to Piano button, tone 1
    ./tone other:1                 # group:number, as numbered in Roland's tone list
    ./tone --list                  # the whole table, from tones.py
    ./tone strings --dry-run       # print the bytes, touch no hardware
    ./tone --sequence changes.txt  # timed changes, one "<seconds> <tone>" per line

Two ways to reach the piano, tried in this order by ``--transport auto``:

``coremidi``
    The ``FP-30X MIDI Bluetooth`` output port, present only while the piano is
    connected in Audio MIDI Setup. mido sends plain MIDI and Apple's driver does
    the BLE framing.
``ble``
    Straight to the piano's BLE-MIDI GATT characteristic with bleak, as
    ``~/workspace/audio/bt_midi.py`` does for receiving. We do the framing
    (:func:`encode_ble_midi`). CoreBluetooth is permission-gated per app: a
    terminal without the Bluetooth grant is killed with SIGABRT, so this path
    runs in a child process and turns that into a readable message.

Why three messages, in this order. The tone list gives each tone a bank
(MSB, LSB) and a program. Bank Select alone changes nothing: the MIDI
Implementation says "Bank Select processing will be suspended until a Program
Change message is received". So the bank goes first, MSB then LSB, and the
Program Change both selects the program and commits the bank. Sending the PC
first would select that program in whatever bank was current.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from .tones import GROUPS, PANEL_GROUPS, TONES, Tone

MIDI_SERVICE = "03b80e5a-ede8-4b33-a751-6ce34ec4c700"
MIDI_CHAR = "7772e5db-3868-4112-a1a9-f2669d106bf3"
DEVICE_NAME = "FP-30X MIDI"
COREMIDI_MATCH = "FP-30X"
_CHILD_ENV = "FP30X_TONE_BLE_CHILD"


# --------------------------------------------------------------------------- MIDI

def tone_messages(tone: Tone, channel: int = 1) -> list[bytes]:
    """The three channel messages that select ``tone`` on ``channel`` (1-16)."""
    if not 1 <= channel <= 16:
        raise ValueError(f"channel must be 1-16, got {channel}")
    n = channel - 1
    return [
        bytes([0xB0 | n, 0x00, tone.msb]),     # CC0  Bank Select MSB
        bytes([0xB0 | n, 0x20, tone.lsb]),     # CC32 Bank Select LSB
        bytes([0xC0 | n, tone.program]),       # Program Change, 0-based byte
    ]


def note_messages(channel: int, note: int = 60, velocity: int = 64) -> tuple[bytes, bytes]:
    n = channel - 1
    return bytes([0x90 | n, note, velocity]), bytes([0x80 | n, note, 0])


# ----------------------------------------------------------------------- BLE-MIDI

def encode_ble_midi(messages: list[bytes], timestamp_ms: int) -> bytes:
    """Frame complete MIDI channel messages as one BLE-MIDI packet.

    MMA/AMEI "Specification for MIDI over Bluetooth Low Energy": a header byte
    ``1 0 t12..t7`` carrying the high 6 bits of a 13-bit millisecond timestamp,
    then, before each MIDI message, a timestamp byte ``1 t6..t0`` carrying the
    low 7 bits. Every message here keeps its own status byte (no running
    status), which the spec always permits. MIDI status bytes have the top bit
    set and data bytes do not, which is how a receiver tells a timestamp byte
    followed by a status byte from data.
    """
    if not messages:
        raise ValueError("no messages to encode")
    ts = timestamp_ms & 0x1FFF
    out = bytearray([0x80 | (ts >> 7)])
    for msg in messages:
        if not msg or not msg[0] & 0x80 or msg[0] >= 0xF0:
            raise ValueError(f"not a channel message: {msg.hex()}")
        out.append(0x80 | (ts & 0x7F))
        out += msg
    return bytes(out)


def encode_ble_midi_packets(messages: list[bytes], timestamp_ms: int, max_len: int = 20) -> list[bytes]:
    """Split messages into as few BLE-MIDI packets as fit ``max_len`` bytes each.

    ``max_len`` is the ATT payload, MTU minus 3; 20 is the BLE default. A message
    is never split across packets.
    """
    packets: list[bytes] = []
    batch: list[bytes] = []
    size = 1                                    # header byte
    for msg in messages:
        need = 1 + len(msg)                     # timestamp byte + message
        if 1 + need > max_len:
            raise ValueError(f"message {msg.hex()} does not fit a {max_len}-byte packet")
        if batch and size + need > max_len:
            packets.append(encode_ble_midi(batch, timestamp_ms))
            batch, size = [], 1
        batch.append(msg)
        size += need
    if batch:
        packets.append(encode_ble_midi(batch, timestamp_ms))
    return packets


def _data_len(status: int) -> int:
    return 1 if status & 0xF0 in (0xC0, 0xD0) else 2


def decode_ble_midi(pkt: bytes) -> list[bytes]:
    """Inverse of :func:`encode_ble_midi`, plus running status; for echoes and tests."""
    out: list[bytes] = []
    if len(pkt) < 3 or not pkt[0] & 0x80:
        return out
    i, status = 1, None
    while i < len(pkt):
        if pkt[i] & 0x80:                       # timestamp byte
            i += 1
            if i < len(pkt) and pkt[i] & 0x80:  # new status byte
                status = pkt[i]
                i += 1
        if status is None or status >= 0xF0:
            break
        n = _data_len(status)
        if i + n > len(pkt):
            break
        out.append(bytes([status]) + pkt[i:i + n])
        i += n
    return out


def _now_ms() -> int:
    return int(time.monotonic() * 1000)


# ------------------------------------------------------------------------- lookup

class ToneLookupError(LookupError):
    pass


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


_GROUP_ALIASES = {"piano": "Piano", "epiano": "E.Piano", "other": "Other",
                  "drums": "Drums", "drum": "Drums", "gm2": "GM2"}


def _rank(t: Tone) -> int:
    return GROUPS.index(t.group)


def _dedupe(tones: list[Tone]) -> list[Tone]:
    """One tone per distinct (MSB, LSB, PC), keeping the panel entry when a name repeats."""
    seen: dict[tuple[int, int, int], Tone] = {}
    for t in sorted(tones, key=_rank):
        seen.setdefault((t.msb, t.lsb, t.pc), t)
    return list(seen.values())


def find_tone(query: str) -> Tone:
    """Resolve a name or ``group:number`` to one tone, or raise ToneLookupError.

    Order: ``group:number``; exact name (ignoring case, spaces, punctuation);
    then substring. Where several match, panel tones (Piano, E.Piano, Other)
    win over Drums and GM2; if that still leaves more than one distinct tone,
    the query is ambiguous and the error lists the candidates.
    """
    q = query.strip()
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9.\s]*?)\s*:\s*(\d+)", q)
    if m:
        group = _GROUP_ALIASES.get(_norm(m[1]))
        if group is None:
            raise ToneLookupError(f"unknown group {m[1]!r}; use one of: piano, epiano, other, drums, gm2")
        hit = [t for t in TONES if t.group == group and t.number == int(m[2])]
        if not hit:
            count = sum(t.group == group for t in TONES)
            raise ToneLookupError(f"{group} has tones 1-{count}, not {m[2]}")
        return hit[0]
    if q.isdigit():
        raise ToneLookupError(f"a bare number is ambiguous across groups; write e.g. piano:{q} or gm2:{q}")

    nq = _norm(q)
    if not nq:
        raise ToneLookupError("empty tone name")

    for matcher in (lambda n: n == nq, lambda n: n.startswith(nq), lambda n: nq in n):
        hits = [t for t in TONES if matcher(_norm(t.name))]
        if not hits:
            continue
        panel = [t for t in hits if t.group in PANEL_GROUPS]
        pool = _dedupe(panel or hits)
        if len(pool) == 1:
            return pool[0]
        listing = ", ".join(f"{t.name} ({_label(t)})" for t in pool[:12])
        more = f", and {len(pool) - 12} more" if len(pool) > 12 else ""
        group = _GROUP_ALIASES.get(nq)
        hint = (f"; for the {group} button's tones write {nq}:1 to {nq}:{sum(t.group == group for t in TONES)}"
                if group else "")
        raise ToneLookupError(f"{query!r} matches {len(pool)} tones: {listing}{more}{hint}")

    close = difflib.get_close_matches(nq, {_norm(t.name): t.name for t in TONES}, n=5, cutoff=0.6)
    names = {_norm(t.name): t.name for t in TONES}
    hint = f"; did you mean {', '.join(names[c] for c in close)}?" if close else "; see --list"
    raise ToneLookupError(f"no tone matches {query!r}{hint}")


def _label(t: Tone) -> str:
    return f"{t.group.lower().replace('.', '')}:{t.number}"


def format_table() -> str:
    lines = [f"{'tone':12} {'name':16} {'MSB':>3} {'LSB':>3} {'PC':>3}"]
    group = None
    for t in TONES:
        if t.group != group:
            group = t.group
            note = "panel button" if group in PANEL_GROUPS else "MIDI only"
            lines.append(f"\n{group} ({note})")
        lines.append(f"{_label(t):12} {t.name:16} {t.msb:3} {t.lsb:3} {t.pc:3}")
    lines.append("\nPC is Roland's 1-based number; the byte sent is PC-1.")
    return "\n".join(lines)


# ---------------------------------------------------------------------- sequences

def parse_sequence(text: str) -> list[tuple[float, Tone]]:
    """``<seconds-from-start> <tone>`` per line; ``#`` starts a comment."""
    out: list[tuple[float, Tone]] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ValueError(f"line {lineno}: expected '<seconds> <tone>', got {raw!r}")
        try:
            at = float(parts[0])
        except ValueError:
            raise ValueError(f"line {lineno}: {parts[0]!r} is not a number of seconds") from None
        if at < 0 or (out and at < out[-1][0]):
            raise ValueError(f"line {lineno}: times must be non-negative and non-decreasing")
        try:
            out.append((at, find_tone(parts[1])))
        except ToneLookupError as e:
            raise ValueError(f"line {lineno}: {e}") from None
    if not out:
        raise ValueError("sequence is empty")
    return out


# --------------------------------------------------------------------- transports

class CoreMidiOut:
    name = "coremidi"

    def __init__(self, port_name: str):
        import mido
        self.port_name = port_name
        self.out = mido.open_output(port_name)
        self.inp = None
        self.echo: list[bytes] = []
        inputs = [n for n in mido.get_input_names() if COREMIDI_MATCH in n]
        if inputs:
            self.inp = mido.open_input(inputs[0], callback=lambda m: self.echo.append(bytes(m.bytes())))

    async def send(self, messages: list[bytes]) -> None:
        import mido
        for msg in messages:
            self.out.send(mido.Message.from_bytes(list(msg)))

    async def close(self) -> None:
        self.out.close()
        if self.inp:
            self.inp.close()


class BleOut:
    name = "ble"

    def __init__(self, client):
        self.client = client
        self.echo: list[bytes] = []

    @classmethod
    async def connect(cls, timeout: float = 20.0) -> "BleOut":
        from bleak import BleakClient, BleakScanner
        print(f"scanning up to {timeout:.0f}s for {DEVICE_NAME!r} ...", file=sys.stderr, flush=True)
        dev = await BleakScanner.find_device_by_filter(
            lambda d, adv: _is_fp30x(d.name or adv.local_name, adv.service_uuids),
            timeout=timeout,
        )
        if dev is None:
            raise ConnectionError(
                f"{DEVICE_NAME!r} not found. Is the piano on, with Bluetooth on "
                "(hold [Function], press the lowest key A0)? If Audio MIDI Setup is already "
                "connected to it, it stops advertising: use --transport coremidi.")
        client = BleakClient(dev)
        await client.connect()
        self = cls(client)
        await client.start_notify(MIDI_CHAR, lambda _c, data: self.echo.extend(decode_ble_midi(bytes(data))))
        print(f"connected to {dev.name!r} ({dev.address})", file=sys.stderr, flush=True)
        return self

    async def send(self, messages: list[bytes]) -> None:
        max_len = (getattr(self.client, "mtu_size", 23) or 23) - 3
        for pkt in encode_ble_midi_packets(messages, _now_ms(), max_len):
            await self.client.write_gatt_char(MIDI_CHAR, pkt, response=False)

    async def close(self) -> None:
        await asyncio.sleep(0.3)  # let write-without-response packets leave before the link drops
        await self.client.disconnect()


def _is_fp30x(name: str | None, service_uuids) -> bool:
    """The piano's BLE-MIDI peripheral, not just any BLE-MIDI device in range."""
    return (MIDI_SERVICE in [u.lower() for u in (service_uuids or [])]
            and "FP-30X" in (name or ""))


def coremidi_port() -> str | None:
    try:
        import mido
        names = mido.get_output_names()
    except Exception:
        return None
    return next((n for n in names if COREMIDI_MATCH in n), None)


# ---------------------------------------------------------------------------- run

def _describe(t: Tone, channel: int) -> str:
    return (f"{t.name} [{_label(t)}]  CC0={t.msb} CC32={t.lsb} PC={t.pc} "
            f"(byte {t.program}) on ch {channel}")


async def _play(out, plan: list[tuple[float, Tone]], channel: int, audition: bool, listen: float) -> None:
    start = time.monotonic()
    for at, tone in plan:
        delay = at - (time.monotonic() - start)
        if delay > 0:
            await asyncio.sleep(delay)
        await out.send(tone_messages(tone, channel))
        stamp = f"{time.monotonic() - start:7.2f}s  " if len(plan) > 1 else ""
        print(f"{stamp}sent {_describe(tone, channel)} via {out.name}", flush=True)
        if audition:
            on, off = note_messages(channel)
            await asyncio.sleep(0.15)
            await out.send([on])
            await asyncio.sleep(0.8)
            await out.send([off])
    if listen > 0:
        await asyncio.sleep(listen)
    if out.echo:
        print("piano sent back: " + " | ".join(m.hex(" ") for m in out.echo), flush=True)
    else:
        print(f"piano sent nothing back (listened {listen:.1f}s after the last change)", flush=True)


async def _run(transport: str, plan, channel: int, audition: bool, listen: float, scan: float) -> None:
    if transport == "coremidi":
        port = coremidi_port()
        if port is None:
            raise ConnectionError("no CoreMIDI output named like 'FP-30X'. Connect the piano in "
                                  "Audio MIDI Setup (docs/connecting-the-piano.md), or use --transport ble.")
        out = CoreMidiOut(port)
    else:
        out = await BleOut.connect(scan)
    try:
        await _play(out, plan, channel, audition, listen)
    finally:
        await out.close()


def _without_transport(argv: list[str]) -> list[str]:
    """argv minus any ``--transport X`` / ``--transport=X``; the child gets ``--transport ble``."""
    return [x for i, x in enumerate(argv)
            if x != "--transport" and not x.startswith("--transport=")
            and (i == 0 or argv[i - 1] != "--transport")]


def _ble_in_child(argv: list[str]) -> int:
    """Run the BLE path in a child so a CoreBluetooth permission abort is explained, not silent."""
    env = dict(os.environ, **{_CHILD_ENV: "1"})
    try:
        rc = subprocess.call([sys.executable, "-m", "fp30x_studio.tone", *argv, "--transport", "ble"], env=env)
    except KeyboardInterrupt:
        return 130
    if rc in (-6, 134):
        print("Bluetooth access was refused: macOS killed the process (SIGABRT) because this "
              "terminal app lacks the Bluetooth permission. Run it from a terminal that has it "
              "(System Settings > Privacy & Security > Bluetooth), or connect the piano in Audio "
              "MIDI Setup and use --transport coremidi.", file=sys.stderr)
    return 1 if rc < 0 or rc > 128 else rc


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    p = argparse.ArgumentParser(prog="tone", description="Switch the Roland FP-30X's tone over MIDI.")
    p.add_argument("tone", nargs="?", help="tone name (fuzzy) or group:number, e.g. strings, piano:1")
    p.add_argument("--list", action="store_true", help="print the tone table and exit")
    p.add_argument("--channel", type=int, default=1, help="MIDI channel 1-16 (default 1)")
    p.add_argument("--sequence", type=Path, help="file of '<seconds> <tone>' lines, played in real time")
    p.add_argument("--transport", choices=("auto", "coremidi", "ble"), default="auto")
    p.add_argument("--audition", action="store_true", help="after each change, play middle C on the same channel")
    p.add_argument("--listen", type=float, default=1.0, help="seconds to wait for anything the piano sends back")
    p.add_argument("--scan", type=float, default=20.0, help="BLE scan timeout in seconds")
    p.add_argument("--dry-run", action="store_true", help="print the MIDI and BLE-MIDI bytes; send nothing")
    a = p.parse_args(argv)

    if a.list:
        print(format_table())
        return 0
    if not 1 <= a.channel <= 16:
        p.error("--channel must be 1-16")
    try:
        if a.sequence:
            try:
                text = a.sequence.read_text()
            except OSError as e:
                raise ValueError(f"cannot read {a.sequence}: {e.strerror}") from None
            plan = parse_sequence(text)
        elif a.tone:
            plan = [(0.0, find_tone(a.tone))]
        else:
            p.error("name a tone, or pass --list or --sequence")
    except (ToneLookupError, ValueError) as e:
        print(f"tone: {e}", file=sys.stderr)
        return 2

    if a.dry_run:
        for at, t in plan:
            msgs = tone_messages(t, a.channel)
            print(f"{at:7.2f}s  {_describe(t, a.channel)}")
            print(f"          MIDI     {' | '.join(m.hex(' ') for m in msgs)}")
            print(f"          BLE-MIDI {encode_ble_midi(msgs, 0).hex(' ')}  (timestamp 0)")
        return 0

    transport = a.transport
    if transport == "auto":
        transport = "coremidi" if coremidi_port() else "ble"
    if transport == "ble" and not os.environ.get(_CHILD_ENV):
        return _ble_in_child(_without_transport(argv))
    try:
        asyncio.run(_run(transport, plan, a.channel, a.audition, a.listen, a.scan))
    except KeyboardInterrupt:
        print("stopped.", file=sys.stderr)
        return 130
    except Exception as e:  # bleak and rtmidi raise their own types; report, don't trace
        print(f"tone: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
