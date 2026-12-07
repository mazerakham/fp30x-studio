"""Orchestration: voice splitting on tiny synthetic scores, dynamics, and the real plan."""
from pathlib import Path

import pytest

from fp30x_studio.orchestrate import score as S
from fp30x_studio.orchestrate.arrange import LEVEL, SWELL, dynamic_anchors, level_at
from fp30x_studio.orchestrate.voices import (ACCOMP, BASS, BASS8, INNER, MELODY,
                                             split_lh, split_rh)

KERN = Path("~/workspace/audio/corpus/raw/humdrum-chopin-first-editions/kern/048-1-BH-001.krn").expanduser()
PLAN = Path(__file__).resolve().parents[1] / "fp30x_studio" / "orchestrate" / "plans" / "op48no1.toml"


def rh(t, dur, pitch, bar=1, voice=0):
    return S.Note(t, dur, pitch, S.RH, bar, voice=voice)


def lh(t, dur, pitch, bar=1):
    return S.Note(t, dur, pitch, S.LH, bar)


# ------------------------------------------------------------------ skyline

def test_skyline_top_of_each_chord_is_melody():
    notes = [rh(0, 1, 72), rh(0, 1, 64), rh(0, 1, 67),      # C5 over E4 G4
             rh(1, 1, 74), rh(1, 1, 65)]                     # D5 over F4
    r = split_rh(notes)
    assert [n.pitch for n in notes if r[n] == MELODY] == [72, 74]
    assert {n.pitch for n in notes if r[n] == INNER} == {64, 67, 65}


def test_held_melody_keeps_lower_moving_notes_inner():
    # A half-note G5 held while E4/E5 repeat underneath: the repeats are not melody,
    # even the E5 that starts alone at beat 1.
    notes = [rh(0, 2, 79), rh(0, 0.5, 64), rh(0.5, 0.5, 76), rh(1, 0.5, 76), rh(2, 1, 77)]
    r = split_rh(notes)
    assert [n.pitch for n in notes if r[n] == MELODY] == [79, 77]
    assert all(r[n] == INNER for n in notes[1:4])


def test_note_above_a_held_melody_takes_over():
    notes = [rh(0, 2, 72), rh(1, 1, 76)]
    r = split_rh(notes)
    assert r[notes[0]] == MELODY and r[notes[1]] == MELODY


def test_lower_voice_never_supplies_the_melody():
    # Two voices in one bar: melody voice rests on beat 1, the chord voice's top
    # (E-flat 5) must still be inner.
    notes = [rh(1, 1, 79, voice=1), rh(3, 1, 80, voice=1),
             rh(0.33, 0.33, 75, voice=2), rh(0.33, 0.33, 72, voice=2),
             rh(1, 0.33, 75, voice=2), rh(1, 0.33, 72, voice=2)]
    r = split_rh(notes)
    assert [n.pitch for n in notes if r[n] == MELODY] == [79, 80]


# ------------------------------------------------------------------ bass

def test_lowest_note_of_the_bass_onset_is_bass_and_offbeat_chord_is_accomp():
    # Bar 1 of Op. 48/1: C2+C3, then G3 E-flat4 G4, then C2+C3, then A-flat chord.
    notes = [lh(0, 1, 36), lh(0, 1, 48),
             lh(1, 1, 55), lh(1, 1, 63), lh(1, 1, 67),
             lh(2, 1, 36), lh(2, 1, 48),
             lh(3, 1, 56), lh(3, 1, 63), lh(3, 1, 68)]
    r = split_lh(notes)
    assert [n.pitch for n in notes if r[n] == BASS] == [36, 36]
    assert [n.pitch for n in notes if r[n] == BASS8] == [48, 48]
    assert all(r[n] == ACCOMP for n in notes if n.t in (1, 3))


def test_octave_far_above_the_bass_is_not_a_bass_leap():
    # Broken-chord triplets: B1+B2, G3+B2, D4+D3 -- the D octave is accompaniment.
    notes = [lh(0, 1 / 3, 35), lh(0, 1 / 3, 47),
             lh(1 / 3, 1 / 3, 55), lh(1 / 3, 1 / 3, 47),
             lh(2 / 3, 1 / 3, 62), lh(2 / 3, 1 / 3, 50)]
    r = split_lh(notes)
    assert [n.pitch for n in notes if r[n] == BASS] == [35]


def test_chord_reaching_below_the_bass_carries_it():
    notes = [lh(0, 1, 43), lh(1, 1, 55), lh(1, 1, 60), lh(1.5, 1, 41), lh(1.5, 1, 57)]
    r = split_lh(notes)
    assert [n.pitch for n in notes if r[n] == BASS] == [43, 41]


def test_bass_returns_after_a_gap():
    notes = [lh(0, 1, 36), lh(1, 1, 55), lh(1, 1, 60), lh(2, 1, 55), lh(2, 1, 60)]
    r = split_lh(notes)
    assert [(n.t, n.pitch) for n in notes if r[n] == BASS] == [(0, 36), (2, 55)]


# ------------------------------------------------------------------ dynamics

def test_unaimed_swell_returns_to_the_marked_dynamic():
    marks = [S.Mark(0, 1, "dyn", "p"), S.Mark(4, 2, "cresc"), S.Mark(6, 2, "end", "cresc"),
             S.Mark(6, 2, "dim"), S.Mark(8, 3, "end", "dim")]
    a = dynamic_anchors(marks, "mp")
    assert level_at(a, 5) == pytest.approx(LEVEL["p"] + SWELL / 2)
    assert level_at(a, 6) == pytest.approx(LEVEL["p"] + SWELL)
    assert level_at(a, 9) == pytest.approx(LEVEL["p"])


def test_hairpin_aims_at_the_dynamic_that_follows_it():
    marks = [S.Mark(0, 1, "dyn", "pp"), S.Mark(4, 2, "cresc"), S.Mark(8, 3, "end", "cresc"),
             S.Mark(9, 3, "dyn", "f")]
    a = dynamic_anchors(marks, "mp")
    assert level_at(a, 6) == pytest.approx((LEVEL["pp"] + LEVEL["f"]) / 2)
    assert level_at(a, 10) == LEVEL["f"]


def test_unclosed_crescendo_does_not_swallow_the_diminuendo_after_it():
    # Bar 58-60 of the encoding: "<" never closed by "[", then ">" ... "]".
    marks = [S.Mark(0, 1, "dyn", "p"), S.Mark(2, 1, "cresc"), S.Mark(8, 3, "dim"),
             S.Mark(12, 4, "end", "dim")]
    a = dynamic_anchors(marks, "mp")
    assert level_at(a, 8) == pytest.approx(LEVEL["p"] + SWELL)
    assert level_at(a, 12) == pytest.approx(LEVEL["p"])


def test_repeated_crescendos_never_step_down():
    marks = [S.Mark(0, 1, "dyn", "f"), S.Mark(1, 1, "cresc"), S.Mark(2, 1, "end", "cresc"),
             S.Mark(2.5, 1, "cresc"), S.Mark(3.5, 1, "end", "cresc")]
    a = dynamic_anchors(marks, "mp")
    ts = [i / 20 for i in range(0, 71)]
    lv = [level_at(a, t) for t in ts]
    assert all(b >= a_ - 1e-9 for a_, b in zip(lv, lv[1:]))
    assert max(lv) <= LEVEL["f"] + 2 * SWELL


def test_dynamic_inside_a_swell_ends_it():
    marks = [S.Mark(0, 1, "dyn", "p"), S.Mark(4, 2, "cresc"), S.Mark(6, 2, "dyn", "pp"),
             S.Mark(8, 3, "end", "cresc")]
    a = dynamic_anchors(marks, "mp")
    assert level_at(a, 7) == LEVEL["pp"]
    assert level_at(a, 20) == LEVEL["pp"]


# ------------------------------------------------------------------ the real score and plan

needs_score = pytest.mark.skipif(not KERN.exists(), reason="Chopin first-edition corpus not on this machine")


@needs_score
def test_dynam_spine_timing_agrees_with_music21_bars():
    sc = S.load(KERN)
    assert len(sc.bar_start) == 79 and sc.bar_start[25] == 96.0 and sc.bar_start[51] == 195.25
    # The spine timer's own clock must put every mark inside the bar music21 says it is in.
    for m in sc.marks:
        assert sc.bar_start[m.bar] - 1e-6 <= m.t < sc.bar_start.get(m.bar + 1, sc.end) + 1e-6
    # The section texts sit on the downbeats the sections are defined by.
    at = {txt.split()[-1].strip("."): t for t, _, txt in sc.texts}
    assert at["lento"] == sc.bar_start[25] and at["movimento"] == sc.bar_start[51]


@needs_score
def test_plan_gives_every_instrument_notes():
    from fp30x_studio.orchestrate.arrange import arrange, load_plan
    plan = load_plan(PLAN)
    arr = arrange(plan)
    assert all(arr.notes.get(k) for k in plan.instruments), \
        [k for k in plan.instruments if not arr.notes.get(k)]
    # The chorale opens in clarinets, bassoons and horns -- and no strings.
    t25, t26 = arr.score.bar_start[25], arr.score.bar_start[26]
    at25 = {k for k, ns in arr.notes.items() if any(t25 <= n.t < t26 for n in ns)}
    assert {"clarinet", "bassoon", "horn"} <= at25
    assert not at25 & {"violins1", "violins2", "violas", "cellos"}
    assert 300 < arr.seconds(arr.end) < 420


@needs_score
def test_grace_runs_in_two_voices_sound_together():
    # Bar 47: the left hand splits and each voice has an F-sharp, G grace pair;
    # they are octaves, struck together, not one run of four.
    sc = S.load(KERN)
    g = sorted((n.t, n.pitch) for n in sc.notes if n.grace and n.bar == 47 and n.staff == S.LH
               and n.t < sc.bar_start[47] + 0.5)
    times = sorted({t for t, _ in g})
    assert len(g) == 4 and len(times) == 2


@needs_score
def test_midi_carries_a_cue_per_bar_that_play_can_seek_to(tmp_path):
    from fp30x_studio import play as P
    from fp30x_studio.orchestrate.arrange import arrange, load_plan, write_midi
    arr = arrange(load_plan(PLAN))
    song = P.load(write_midi(arr, tmp_path / "x.mid"))
    assert sorted(song.bars) == sorted(arr.score.bar_start)
    # The B-section marker and the bar 25 cue are the same instant.
    b = next(t for t, text in song.markers if text.startswith("B:"))
    assert song.bars[25] == pytest.approx(b)
    assert song.bars[25] == pytest.approx(arr.seconds(arr.score.bar_start[25]), abs=1e-3)


# ------------------------------------------------------------------ legato lines

def test_legato_holds_to_the_next_onset_in_the_same_hand_only():
    # A left-hand eighth at 0, a right-hand note entering at 0.25, the next
    # left-hand note at 1: the right hand's entry must not cut the left hand.
    from fp30x_studio.orchestrate.arrange import _durations
    notes = [lh(0, 0.5, 48), rh(0.25, 0.5, 72), lh(1, 0.5, 50), rh(1.5, 0.5, 74)]
    ends = {(n.staff, n.pitch): e for n, _, e in _durations(notes, "legato")}
    assert ends[(S.LH, 48)] == 1.0
    assert ends[(S.RH, 72)] == 1.5


def test_legato_run_stops_at_a_chord_another_layer_plays():
    # A run of sixteenths, then an eighth chord taken by another layer (min_dur):
    # the last run note joins the chord, it is not held across it.
    from fp30x_studio.orchestrate.arrange import _durations
    run = [lh(i * 0.25, 0.25, 36 + i) for i in range(4)]
    chord = [lh(1.0, 0.5, 50), lh(1.0, 0.5, 57)]
    after = [lh(1.5, 0.25, 40)]
    pool = run + chord + after
    sel = [n for n in pool if n.dur < 0.3]
    ends = [e for _, _, e in _durations(sel, "legato", pool)]
    assert ends == [0.25, 0.5, 0.75, 1.0, 1.75]


def test_restruck_held_note_keeps_sounding():
    # One channel, one pitch: a held note (another hand, another layer) is
    # re-struck by a short note; the pitch sounds to the held note's end.
    from fp30x_studio.orchestrate.arrange import _dedupe
    out = _dedupe("x", [(60, 0.0, 2.0, 80), (60, 1.0, 1.25, 70)])
    assert [(n.t, n.end) for n in out] == [(0.0, 1.0), (1.0, 2.0)]


def test_peaks_are_the_local_high_points():
    from fp30x_studio.orchestrate.arrange import peaks
    line = [rh(i, 1, p) for i, p in enumerate([60, 62, 64, 67, 65, 64, 62, 60, 62, 64, 72, 71])]
    assert [n.pitch for n in peaks(line, window=4.0)] == [67, 72]


# ------------------------------------------------------------------ revision 1 (Jake's notes)

@pytest.fixture(scope="module")
def arr():
    if not KERN.exists():
        pytest.skip("Chopin first-edition corpus not on this machine")
    from fp30x_studio.orchestrate.arrange import arrange, load_plan
    return arrange(load_plan(PLAN))


def _sounding(notes, t):
    return any(n.t <= t + 1e-6 and n.end > t + 1e-6 for n in notes)


def _fold(p, lo, hi):
    while p < lo:
        p += 12
    while p > hi:
        p -= 12
    return p


def test_b_section_low_strings_never_drop_out(arr):
    # Bars 39-46 ("3:23" in the first render): octave runs alternate with
    # chords. The cellos and basses carry the left hand through both, with no
    # gap: at every moment from bar 39 to bar 47 they are sounding.
    sc = arr.score
    t0, t1 = sc.bar_start[39], sc.bar_start[47]
    for inst in ("cellos", "basses"):
        ns = [n for n in arr.notes[inst] if n.t < t1 and n.end > t0]
        t = t0
        while t < t1 - 1e-6:
            assert _sounding(ns, t), (inst, sc.bar_at(t), t)
            t += 1 / 48
    # And every left-hand note in those bars is played by the cellos, to the
    # next left-hand onset at least.
    lh_on = sorted({round(n.t, 6) for n in sc.notes if n.staff == S.LH and 39 <= n.bar <= 46})
    cel = {(round(n.t, 6), n.pitch): n for n in arr.notes["cellos"]}
    for n in sc.notes:
        if n.staff == S.LH and 39 <= n.bar <= 46 and not n.grace:
            nxt = next((o for o in lh_on if o > n.t + 1e-6), t1)
            c = cel.get((round(n.t, 6), _fold(n.pitch, 36, 76)))
            assert c is not None, (n.bar, n.t, n.pitch)
            assert c.end >= min(nxt, n.t + n.dur) - 1e-6, (n.bar, n.t, n.pitch, c.end, nxt)


def _qpm(arr, t):
    return next((q for tt, q in reversed(arr.tempo) if tt <= t + 1e-9), arr.tempo[0][1])


def test_a_prime_tempo(arr):
    bs = arr.score.bar_start
    # Accelerando through bar 50 into the doppio movimento, arriving at 66.
    assert _qpm(arr, bs[50] + 2.5) == pytest.approx(36)
    assert _qpm(arr, bs[51]) == pytest.approx(66)
    ramp = [_qpm(arr, bs[50] + 2.5 + k / 8) for k in range(13)]
    assert all(b >= a for a, b in zip(ramp, ramp[1:]))
    # Quarter = 66 through the agitato, not the 100 of the first render.
    for bar in range(51, 74):
        assert _qpm(arr, bs[bar] + 1) == pytest.approx(66)
    # Bars 74-79: a gradual ritardando to 44 at the final chord.
    rit = [_qpm(arr, bs[74] + k / 2) for k in range(int((bs[79] - bs[74]) * 2) + 1)]
    assert all(b <= a + 1e-9 for a, b in zip(rit, rit[1:]))
    assert max(a - b for a, b in zip(rit, rit[1:])) < 1.0      # gradual, no step
    assert _qpm(arr, bs[79]) == pytest.approx(44)


def test_a_prime_cellos_play_every_left_hand_onset(arr):
    sc = arr.score
    t51 = sc.bar_start[51]
    onsets = {round(n.t, 6) for n in sc.notes if n.staff == S.LH and 51 <= n.bar <= 78 and not n.grace}
    cel = {round(n.t, 6) for n in arr.notes["cellos"] if n.t >= t51 - 1e-6}
    assert onsets <= cel, sorted(onsets - cel)[:5]
    # The cellos are the loudest accompanying line: louder on average than the
    # right-hand pad and the melody.
    def mean_v(k):
        v = [n.velocity for n in arr.notes[k] if sc.bar_start[51] <= n.t < sc.bar_start[79]]
        return sum(v) / len(v)
    assert mean_v("cellos") > mean_v("violins1") + 10
    assert mean_v("cellos") > mean_v("violins2") + 20


def test_a_prime_right_hand_chords_are_a_held_pad(arr):
    sc = arr.score
    t0, t1 = sc.bar_start[51], sc.bar_start[79]
    rh_chord_notes = [n for n in sc.notes if n.staff == S.RH and 51 <= n.bar <= 78
                      and n.voice == 2]
    pad = [n for n in arr.notes["violins2"] if t0 <= n.t < t1]
    # First render: 760 Violins II notes in A' (every chord re-struck three times a beat).
    assert len(pad) < 200 < len(rh_chord_notes)
    # Flute and Oboe double only the melody's high points, not the line.
    mel = [n for n in arr.notes["violins1"] if t0 <= n.t < t1]
    fl = [n for n in arr.notes["flute"] if t0 <= n.t < t1]
    assert 0 < len(fl) < 0.15 * len(mel)
    mel_at = {(round(n.t, 6), n.pitch) for n in mel}
    assert all((round(n.t, 6), n.pitch) in mel_at for n in fl)


def test_legato_line_continues_into_a_bar_split_into_voices():
    # Voices are numbered per bar: a one-voice bar's note (voice 0) continues
    # into voice 1 of the next, split bar; voices 1 and 2 stay separate lines.
    from fp30x_studio.orchestrate.arrange import _durations
    a = S.Note(0, 1 / 3, 36, S.LH, 1, voice=0)
    b = S.Note(2, 1 / 3, 41, S.LH, 2, voice=1)
    c = S.Note(2.5, 1 / 3, 60, S.LH, 2, voice=2)
    d = S.Note(4, 1 / 3, 43, S.LH, 2, voice=1)
    ends = {n.pitch: e for n, _, e in _durations([a, b, c, d], "legato", reach=2.0)}
    assert ends[36] == 2 and ends[41] == 4 and ends[60] == pytest.approx(2.5 + 1 / 3)
