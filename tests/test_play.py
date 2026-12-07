"""./play: tone map, channel setup, CC thinning, seeking, cleanup and the scheduler. No hardware."""

import asyncio

import mido
import pytest

from fp30x_studio import play as P
from fp30x_studio import tone as T
from fp30x_studio.tones import TONES

E = P.Event


def cc(ch, c, v):
    return bytes([0xB0 | (ch - 1), c, v])


def on(ch, n, v=80):
    return bytes([0x90 | (ch - 1), n, v])


def off(ch, n):
    return bytes([0x80 | (ch - 1), n, 0])


def pc(ch, p):
    return bytes([0xC0 | (ch - 1), p])


def cc11(events, ch=None):
    return [(e.t, e.msg[2]) for e in events
            if e.msg[0] & 0xF0 == 0xB0 and e.msg[1] == 11 and (ch is None or (e.msg[0] & 0x0F) + 1 == ch)]


# ------------------------------------------------------------------ tone map

def test_every_gm_program_has_a_gm2_capital_tone():
    for prog in range(128):
        t = P.gm2_tone(1, prog)
        assert (t.group, t.msb, t.lsb, t.pc) == ("GM2", 121, 0, prog + 1)


@pytest.mark.parametrize("prog,name", [
    (73, "Flute"), (68, "Oboe"), (69, "English Horn"), (71, "Clarinet"), (70, "Bassoon"),
    (60, "French Horn1"), (56, "Trumpet"), (57, "Trombone 1"), (47, "Timpani"),
    (40, "Violin"), (41, "Viola"), (42, "Cello"), (43, "Contrabass"), (45, "PizzicatoStr"),
])
def test_the_nocturne_instruments_land_on_their_gm2_namesakes(prog, name):
    assert P.gm2_tone(5, prog).name == name


def test_channel_10_gets_the_drum_bank():
    t = P.gm2_tone(10, 0)
    assert (t.group, t.msb, t.lsb, t.pc) == ("Drums", 120, 0, 1)
    assert P.gm2_tone(10, 99).name == "Standard Set"      # no such kit: fall back, still drums


# ------------------------------------------------------------- channel setup

def test_channel_setup_resets_levels_then_bank_then_program():
    assert P.channel_setup(3, 40) == [
        cc(3, 121, 0), cc(3, 7, 100), cc(3, 11, 127),
        cc(3, 0, 121), cc(3, 32, 0), pc(3, 40),
    ]


def test_setup_covers_every_used_channel_with_its_first_program():
    song = P.Song(P.Path("x.mid"), [E(0, pc(1, 73)), E(0, on(1, 60)), E(1, pc(1, 10)), E(0.5, on(2, 40))], 2.0)
    msgs = P.setup_messages(song)
    assert pc(1, 73) in msgs and pc(2, 0) in msgs and pc(1, 10) not in msgs
    assert len(msgs) == 12


def test_program_changes_in_the_stream_carry_the_gm2_bank_and_file_bank_selects_are_dropped():
    out = P.expand_program_changes([E(0, cc(2, 0, 0)), E(0, cc(2, 32, 5)), E(1.0, pc(2, 68)), E(1.0, on(2, 60))])
    assert out == [E(1.0, cc(2, 0, 121)), E(1.0, cc(2, 32, 0)), E(1.0, pc(2, 68)), E(1.0, on(2, 60))]


# ----------------------------------------------------------------- thinning

def ramp(ch, t0, step_t, values):
    return [E(t0 + i * step_t, cc(ch, 11, v)) for i, v in enumerate(values)]


def test_small_steps_are_dropped_but_the_ramp_lands_on_its_final_value():
    ev = ramp(1, 0.0, 0.1, [80, 81, 82, 83, 84, 85])
    got = cc11(P.thin_cc(ev))
    assert got[0] == (0.0, 80)
    assert got[-1][1] == 85
    for (_, a), (_, b) in zip(got, got[1:-1]):
        assert abs(b - a) >= 2


def test_rate_is_capped_per_channel():
    ev = ramp(1, 0.0, 0.005, list(range(0, 120, 3)))      # 200/s, big steps
    got = cc11(P.thin_cc(ev, max_rate=30))
    gaps = [b[0] - a[0] for a, b in zip(got, got[1:])]
    assert min(gaps) >= 1 / 30 - 1e-9
    assert got[-1][1] == 117


def test_channels_are_thinned_independently_and_other_events_untouched():
    ev = sorted(ramp(1, 0, 0.1, [10, 11, 50]) + ramp(2, 0, 0.1, [10, 30]) + [E(0.05, on(1, 60))])
    out = P.thin_cc(ev)
    assert cc11(out, 2) == [(0.0, 10), (0.1, 30)]
    assert cc11(out, 1) == [(0.0, 10), (0.2, 50)]
    assert E(0.05, on(1, 60)) in out


def test_repeated_values_are_never_sent_twice():
    out = P.thin_cc(ramp(1, 0, 1.0, [90, 90, 90]))
    assert cc11(out) == [(0.0, 90)]


def test_thinning_keeps_controllers_before_notes_at_the_same_time():
    out = P.thin_cc([E(1.0, on(1, 60)), E(1.0, cc(1, 11, 70))])
    assert [e.msg for e in out] == [cc(1, 11, 70), on(1, 60)]


def test_bandwidth_counts_the_busiest_100ms():
    ev = [E(0.0, cc(1, 7, 100)), E(1.0, on(1, 60)), E(1.05, on(1, 64)), E(1.09, on(1, 67)), E(1.2, off(1, 60))]
    b = P.bandwidth(ev)
    assert b["messages"] == 5 and b["bytes"] == 15
    assert b["music_peak_msgs_100ms"] == 3 and b["music_peak_bytes_100ms"] == 9
    assert b["ble_bytes"] == 5 * 4 + 5            # 5 groups: header + (timestamp + 3) each


# ------------------------------------------------------------------ seeking

def test_state_at_sends_bank_program_and_latest_controllers():
    ev = P.expand_program_changes([
        E(0, pc(1, 73)), E(0, cc(1, 7, 90)), E(0, cc(1, 11, 60)), E(1, cc(1, 11, 70)),
        E(1.5, cc(1, 64, 127)), E(2, cc(1, 11, 99)),     # at/after the seek point: not state
        E(0.5, bytes([0xE0, 0, 0x50])),
    ])
    ev.sort(key=lambda e: e.t)
    st = P.state_at(ev, 2.0)
    assert st[:3] == [cc(1, 0, 121), cc(1, 32, 0), pc(1, 73)]
    assert cc(1, 7, 90) in st and cc(1, 11, 70) in st and cc(1, 64, 127) in st
    assert cc(1, 11, 60) not in st and cc(1, 11, 99) not in st
    assert bytes([0xE0, 0, 0x50]) in st


def test_state_at_replays_rpn_in_order():
    ev = [E(0, cc(1, 101, 0)), E(0, cc(1, 100, 0)), E(0, cc(1, 6, 12)), E(0, cc(1, 101, 127)), E(0, cc(1, 100, 127))]
    st = P.state_at(ev, 1.0)
    assert st == [cc(1, 101, 0), cc(1, 100, 0), cc(1, 6, 12), cc(1, 101, 127), cc(1, 100, 127)]


def test_events_from_drops_offs_of_notes_struck_before_the_start_and_shifts_time():
    ev = [E(0, on(1, 60)), E(1, on(1, 64)), E(2.5, off(1, 60)), E(3, on(1, 67)), E(4, off(1, 64)), E(4, off(1, 67))]
    assert P.events_from(ev, 2.0) == [E(1.0, on(1, 67)), E(2.0, off(1, 67))]


def test_events_from_stops_at_until():
    ev = [E(0, on(1, 60)), E(1, off(1, 60)), E(5, on(1, 62))]
    assert P.events_from(ev, 0.0, 2.0) == [E(0, on(1, 60)), E(1, off(1, 60))]


def write_song(tmp_path, bars=True):
    mid = mido.MidiFile(type=1, ticks_per_beat=480)
    cond = mido.MidiTrack()
    cond.append(mido.MetaMessage("set_tempo", tempo=1_000_000, time=0))   # 60 qpm: 1 beat = 1 s
    if bars:
        cond.append(mido.MetaMessage("cue_marker", text="bar 1", time=0))
        cond.append(mido.MetaMessage("cue_marker", text="bar 2", time=4 * 480))
        cond.append(mido.MetaMessage("cue_marker", text="bar 3", time=3 * 480))   # a short bar
    cond.append(mido.MetaMessage("marker", text="B", time=0))
    mid.tracks.append(cond)
    tr = mido.MidiTrack()
    tr.append(mido.MetaMessage("track_name", name="Flute", time=0))
    tr.append(mido.Message("program_change", channel=0, program=73, time=0))
    tr.append(mido.Message("note_on", channel=0, note=72, velocity=80, time=0))
    tr.append(mido.Message("control_change", channel=0, control=11, value=100, time=480))
    tr.append(mido.Message("note_off", channel=0, note=72, velocity=0, time=8 * 480))
    mid.tracks.append(tr)
    path = tmp_path / "song.mid"
    mid.save(str(path))
    return path


def test_load_reads_times_bar_cues_and_track_names(tmp_path):
    song = P.load(write_song(tmp_path))
    assert song.bars == pytest.approx({1: 0.0, 2: 4.0, 3: 7.0})
    assert song.markers == [(pytest.approx(7.0), "B")]
    assert song.names == {1: "Flute"}
    assert song.programs() == {1: 73}
    assert [e.t for e in song.events] == pytest.approx([0, 0, 1, 9])


def test_parse_start_bars_seconds_and_minutes(tmp_path):
    song = P.load(write_song(tmp_path))
    assert P.parse_start("3", song) == (pytest.approx(7.0), "bar 3")
    assert P.parse_start("2.5s", song)[0] == 2.5
    assert P.parse_start("1:05", song)[0] == 65.0
    with pytest.raises(ValueError, match="no bar 9"):
        P.parse_start("9", song)
    with pytest.raises(ValueError):
        P.parse_start("soon", song)


def test_bar_start_needs_bar_cues(tmp_path):
    song = P.load(write_song(tmp_path, bars=False))
    with pytest.raises(ValueError, match="no 'bar N' cues"):
        P.parse_start("2", song)


def test_build_from_a_bar_sends_state_and_trims(tmp_path):
    song = P.load(write_song(tmp_path))
    plan = P.build(song, *(P.parse_start("2", song)[0],), duration=10)
    assert plan.setup[:6] == P.channel_setup(1, 73)
    assert plan.setup[6:] == [cc(1, 0, 121), cc(1, 32, 0), pc(1, 73), cc(1, 11, 100)]
    assert plan.groups == []                          # the only later event is the held note's off
    assert plan.end_at == pytest.approx(5.0)          # file ends at 9 s


# ------------------------------------------------------------------ cleanup

def test_cleanup_silences_and_resets_all_16_channels_then_restores_the_keys():
    msgs = P.cleanup_messages()
    for ch in range(1, 17):
        mine = [m for m in msgs if m[0] == 0xB0 | (ch - 1)]
        assert mine[:3] == [cc(ch, 120, 0), cc(ch, 121, 0), cc(ch, 123, 0)]
        assert cc(ch, 7, 100) in mine and cc(ch, 10, 64) in mine and cc(ch, 91, 40) in mine
    concert = next(t for t in TONES if t.name == "Concert Piano")
    assert msgs[-6:] == T.tone_messages(concert, 1) + T.tone_messages(concert, 4)
    assert msgs[-6:] == [cc(1, 0, 0), cc(1, 32, 68), pc(1, 0), cc(4, 0, 0), cc(4, 32, 68), pc(4, 0)]


# ---------------------------------------------------------------- scheduler

class FakeOut:
    def __init__(self, clock):
        self.clock, self.sent = clock, []

    async def send(self, msgs):
        self.sent.append((round(self.clock.now, 6), msgs))
        self.clock.now += 0.004                       # every send costs 4 ms


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_stream_schedules_against_absolute_times_so_cost_does_not_accumulate():
    clock = FakeClock()
    out = FakeOut(clock)

    async def wait(s):
        clock.now += s
        return False

    groups = [(i * 0.01, [on(1, 60)]) for i in range(1000)]   # 10 s of 10 ms events
    timing = asyncio.run(P.stream(out, groups, 12.0, clock=clock, wait=wait))
    assert timing.sent == 1000 and timing.stopped_at is None
    assert out.sent[-1][0] == pytest.approx(100.0 + 9.99)      # no drift after 1000 sends
    assert timing.max_late_ms < 1e-6
    assert clock.now == pytest.approx(112.0)                   # waits out the tail


def test_stream_stops_when_wait_reports_a_stop():
    clock = FakeClock()
    out = FakeOut(clock)
    calls = []

    async def wait(s):
        calls.append(s)
        clock.now += s
        return len(calls) == 3

    groups = [(float(i), [on(1, 60)]) for i in range(10)]
    timing = asyncio.run(P.stream(out, groups, 10.0, clock=clock, wait=wait))
    assert timing.sent == 3 and timing.stopped_at == pytest.approx(3.0)


# ------------------------------------------------------------- BLE packets

def test_ble_packets_fit_the_payload_and_keep_every_message():
    msgs = [on(1, 60 + i) for i in range(15)]
    pkts = T.encode_ble_midi_packets(msgs, 1234, max_len=20)
    assert all(len(p) <= 20 for p in pkts)
    assert [m for p in pkts for m in T.decode_ble_midi(p)] == msgs
    assert len(T.encode_ble_midi_packets(msgs, 0, max_len=182)) == 1


def test_dry_run_prints_the_tone_map_and_bandwidth(tmp_path, capsys):
    assert P.main([str(write_song(tmp_path)), "--dry-run", "--start", "2"]) == 0
    out = capsys.readouterr().out
    assert "Flute [gm2:149]" in out and "before thinning" in out and "start bar 2" in out
