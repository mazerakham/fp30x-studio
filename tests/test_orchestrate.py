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
