"""Tone switching: the tone table, name lookup, MIDI bytes and BLE-MIDI framing. No hardware."""

import pytest

from fp30x_studio import tone as T
from fp30x_studio.tones import TONES, Tone


def by(group, number):
    return next(t for t in TONES if t.group == group and t.number == number)


# ------------------------------------------------------------------ the table

def test_table_has_every_group_of_the_roland_list():
    counts = {g: sum(t.group == g for t in TONES) for g in ("Piano", "E.Piano", "Other", "Drums", "GM2")}
    assert counts == {"Piano": 12, "E.Piano": 20, "Other": 24, "Drums": 9, "GM2": 256}
    for g in counts:
        assert [t.number for t in TONES if t.group == g] == list(range(1, counts[g] + 1))


def test_table_values_are_in_range():
    for t in TONES:
        assert 0 <= t.msb <= 127 and 0 <= t.lsb <= 127 and 1 <= t.pc <= 128, t


@pytest.mark.parametrize("group,number,name,msb,lsb,pc", [
    # spot rows read off the PDF, pages 10-12
    ("Piano", 1, "Concert Piano", 0, 68, 1),
    ("Piano", 12, "Harpsi 8'+4'", 8, 67, 7),
    ("E.Piano", 16, "Pipe Organ", 8, 70, 20),
    ("Other", 1, "Epic Strings", 1, 67, 49),
    ("Drums", 1, "Standard Set", 120, 0, 1),
    ("GM2", 104, "Strings", 121, 0, 49),
    ("GM2", 256, "Explosion", 121, 3, 128),
])
def test_spot_rows_match_the_pdf(group, number, name, msb, lsb, pc):
    assert by(group, number) == Tone(group, number, name, msb, lsb, pc)


def test_program_byte_is_one_less_than_the_printed_pc():
    # GM2 Strings is General MIDI program byte 48; Roland prints 49.
    assert by("GM2", 104).program == 48
    assert by("Piano", 1).program == 0


# ------------------------------------------------------------- MIDI messages

def test_tone_messages_order_and_bytes():
    msgs = T.tone_messages(by("Other", 1), channel=1)
    assert msgs == [bytes([0xB0, 0x00, 1]), bytes([0xB0, 0x20, 67]), bytes([0xC0, 48])]


def test_channel_goes_in_the_low_nibble():
    msgs = T.tone_messages(by("Piano", 1), channel=16)
    assert [m[0] for m in msgs] == [0xBF, 0xBF, 0xCF]


@pytest.mark.parametrize("ch", [0, 17])
def test_channel_out_of_range(ch):
    with pytest.raises(ValueError):
        T.tone_messages(by("Piano", 1), channel=ch)


# ---------------------------------------------------------------- BLE-MIDI

def test_encode_splits_the_13_bit_timestamp():
    # 0x1234 = 0b10_0100_011_0100: high six bits 0b100100 (0x24), low seven 0b0110100 (0x34)
    pkt = T.encode_ble_midi([bytes([0xC0, 0x05])], 0x1234)
    assert pkt == bytes([0x80 | 0x24, 0x80 | 0x34, 0xC0, 0x05])


def test_encode_wraps_timestamp_at_13_bits():
    msgs = [bytes([0x90, 60, 64])]
    assert T.encode_ble_midi(msgs, 0x2000 + 5) == T.encode_ble_midi(msgs, 5)


def test_encode_a_full_tone_change_exactly():
    pkt = T.encode_ble_midi(T.tone_messages(by("Piano", 1)), 0)
    assert pkt.hex(" ") == "80 80 b0 00 00 80 b0 20 44 80 c0 00"


def test_every_tone_change_fits_one_default_mtu_packet():
    # default ATT MTU 23 leaves 20 bytes of payload
    assert max(len(T.encode_ble_midi(T.tone_messages(t), 8191)) for t in TONES) <= 20


def test_encoded_bytes_after_the_header_are_timestamps_or_messages():
    pkt = T.encode_ble_midi(T.tone_messages(by("GM2", 104), channel=3), 4321)
    assert pkt[0] & 0xC0 == 0x80          # header: 10xxxxxx
    # CC (3 bytes), CC (3), PC (2): a timestamp byte before each, at 1, 5 and 9
    assert len(pkt) == 1 + (1 + 3) + (1 + 3) + (1 + 2)
    assert all(pkt[i] & 0x80 for i in (1, 5, 9))
    assert [pkt[i] for i in (2, 6, 10)] == [0xB2, 0xB2, 0xC2]


def test_decode_inverts_encode():
    msgs = T.tone_messages(by("E.Piano", 1), channel=7) + list(T.note_messages(7))
    assert T.decode_ble_midi(T.encode_ble_midi(msgs, 1000)) == msgs


def test_decode_running_status():
    # header, ts, note-on, then running-status data with no timestamp
    pkt = bytes([0x80, 0x81, 0x90, 60, 64, 62, 70])
    assert T.decode_ble_midi(pkt) == [bytes([0x90, 60, 64]), bytes([0x90, 62, 70])]


@pytest.mark.parametrize("bad", [[], [bytes([0xF0, 0x7E, 0xF7])], [bytes([0x40, 0x00])]])
def test_encode_rejects_non_channel_messages(bad):
    with pytest.raises(ValueError):
        T.encode_ble_midi(bad, 0)


# ------------------------------------------------------------------- lookup

def test_every_printed_name_resolves_to_its_own_messages():
    # Six names repeat across a panel group and GM2 with identical bytes
    # (Clav., Celesta, ...), so resolving to the panel copy changes nothing.
    # "Orchestra" is the one name whose two rows differ: the name gets the
    # panel tone, and gm2:105 reaches the other.
    for t in TONES:
        hit = T.find_tone(t.name)
        if t == by("GM2", 105):
            assert hit == by("Other", 5)
            continue
        assert (hit.msb, hit.lsb, hit.pc) == (t.msb, t.lsb, t.pc), t


def test_every_tone_is_reachable_by_group_number():
    for t in TONES:
        assert T.find_tone(T._label(t)) == t


@pytest.mark.parametrize("query,expected", [
    ("concert piano", ("Piano", 1)),
    ("CONCERT-PIANO", ("Piano", 1)),
    ("conc", ("Piano", 1)),             # panel wins over GM2 "Concert BD"
    ("strings", ("GM2", 104)),          # exact name beats substring
    ("epic", ("Other", 1)),
    ("harpsi 8 4", ("Piano", 12)),      # punctuation ignored
    ("clav", ("E.Piano", 5)),           # panel copy of a name GM2 also has
    ("pipe organ", ("E.Piano", 16)),
    ("piano:1", ("Piano", 1)),
    ("other : 1", ("Other", 1)),
    ("epiano:16", ("E.Piano", 16)),
    ("e.piano:16", ("E.Piano", 16)),
    ("gm2:104", ("GM2", 104)),
    ("drums:9", ("Drums", 9)),
    ("piano 1", ("GM2", 1)),            # without a colon it is the GM2 name "Piano 1"
])
def test_find_tone(query, expected):
    t = T.find_tone(query)
    assert (t.group, t.number) == expected


@pytest.mark.parametrize("query,fragment", [
    ("organ", "matches"),
    ("piano", "piano:1 to piano:12"),
    ("church", "matches"),
    ("stirngs", "did you mean Strings"),
    ("5", "piano:5"),
    ("piano:13", "1-12"),
    ("kazoo:1", "unknown group"),
    ("", "empty"),
])
def test_find_tone_errors(query, fragment):
    with pytest.raises(T.ToneLookupError, match=fragment):
        T.find_tone(query)


# ---------------------------------------------------------------- sequences

def test_parse_sequence():
    plan = T.parse_sequence("# demo\n0 epic strings\n\n2.5 pipe organ  # swell\n5 concert piano\n")
    assert [(at, t.name) for at, t in plan] == [(0.0, "Epic Strings"), (2.5, "Pipe Organ"), (5.0, "Concert Piano")]


@pytest.mark.parametrize("text,fragment", [
    ("1 strings\n0 organ 1\n", "line 2: times"),
    ("0 kazoo\n", "line 1: no tone"),
    ("soon strings\n", "not a number"),
    ("3\n", "expected"),
    ("# nothing\n", "empty"),
])
def test_parse_sequence_errors(text, fragment):
    with pytest.raises(ValueError, match=fragment):
        T.parse_sequence(text)


# ---------------------------------------------------------------------- CLI

def test_cli_dry_run_prints_bytes_and_sends_nothing(capsys, monkeypatch):
    monkeypatch.setattr(T, "coremidi_port", lambda: pytest.fail("dry run touched MIDI"))
    assert T.main(["strings", "--dry-run", "--channel", "2"]) == 0
    out = capsys.readouterr().out
    assert "b1 00 79 | b1 20 00 | c1 30" in out
    assert "80 80 b1 00 79 80 b1 20 00 80 c1 30" in out


def test_cli_list(capsys):
    assert T.main(["--list"]) == 0
    out = capsys.readouterr().out
    assert "piano:1      Concert Piano      0  68   1" in out
    assert "gm2:256" in out


def test_cli_bad_name_exits_2(capsys):
    assert T.main(["kazoo"]) == 2
    assert "no tone matches" in capsys.readouterr().err


# ----------------------------------------------- transport plumbing, faked

@pytest.mark.parametrize("argv,expected", [
    (["strings", "--transport", "coremidi"], ["strings"]),
    (["--transport=auto", "strings", "--channel", "2"], ["strings", "--channel", "2"]),
    (["strings"], ["strings"]),
])
def test_without_transport(argv, expected):
    assert T._without_transport(argv) == expected


@pytest.mark.parametrize("rc,expected", [(-6, 1), (134, 1), (0, 0), (2, 2)])
def test_ble_child_abort_is_explained(monkeypatch, capsys, rc, expected):
    seen = {}
    monkeypatch.setattr(T.subprocess, "call", lambda cmd, env: seen.update(cmd=cmd, env=env) or rc)
    assert T._ble_in_child(["strings"]) == expected
    assert seen["cmd"][-3:] == ["strings", "--transport", "ble"]
    assert seen["env"][T._CHILD_ENV] == "1"
    assert ("Bluetooth access was refused" in capsys.readouterr().err) == (rc in (-6, 134))


def test_cli_ble_goes_through_the_child(monkeypatch):
    monkeypatch.delenv(T._CHILD_ENV, raising=False)
    monkeypatch.setattr(T, "coremidi_port", lambda: None)
    calls = []
    monkeypatch.setattr(T, "_ble_in_child", lambda argv: calls.append(argv) or 0)
    assert T.main(["strings", "--transport", "coremidi", "--transport", "auto"]) == 0
    assert calls == [["strings"]]


@pytest.mark.parametrize("name,uuids,ok", [
    ("FP-30X MIDI", [T.MIDI_SERVICE.upper()], True),
    ("Some Other Keys", [T.MIDI_SERVICE], False),
    ("FP-30X Audio", [], False),
    (None, [T.MIDI_SERVICE], False),
])
def test_ble_filter_only_takes_the_piano(name, uuids, ok):
    assert T._is_fp30x(name, uuids) is ok


class FakeOut:
    name = "fake"

    def __init__(self, fail_on=None):
        self.sent, self.echo, self.closed, self.fail_on = [], [], False, fail_on

    async def send(self, messages):
        if self.fail_on is not None and len(self.sent) == self.fail_on:
            raise OSError("link dropped")
        self.sent.append((T.time.monotonic(), messages))

    async def close(self):
        self.closed = True


def test_play_keeps_the_sequence_schedule(capsys):
    out = FakeOut()
    plan = [(0.0, T.find_tone("epic")), (0.2, T.find_tone("pipe organ")), (0.4, T.find_tone("concert piano"))]
    T.asyncio.run(T._play(out, plan, channel=1, audition=False, listen=0))
    t0 = out.sent[0][0]
    offsets = [round(t - t0, 1) for t, _ in out.sent]
    assert offsets == [0.0, 0.2, 0.4]
    assert [m for _, m in out.sent] == [T.tone_messages(t) for _, t in plan]
    assert "piano sent nothing back" in capsys.readouterr().out


def test_audition_sends_note_on_then_off_on_the_same_channel():
    out = FakeOut()
    T.asyncio.run(T._play(out, [(0.0, T.find_tone("epic"))], channel=3, audition=True, listen=0))
    assert [m for _, m in out.sent][1:] == [[bytes([0x92, 60, 64])], [bytes([0x82, 60, 0])]]


def test_transport_is_closed_when_a_send_fails(monkeypatch):
    out = FakeOut(fail_on=0)

    async def connect(_scan):
        return out
    monkeypatch.setattr(T.BleOut, "connect", staticmethod(connect))
    with pytest.raises(OSError):
        T.asyncio.run(T._run("ble", [(0.0, T.find_tone("epic"))], 1, False, 0, 1))
    assert out.closed


def test_unreadable_sequence_file_is_a_clean_error(capsys, tmp_path):
    assert T.main(["--sequence", str(tmp_path / "missing.txt")]) == 2
    assert "cannot read" in capsys.readouterr().err
