"""Split each hand into orchestral roles.

Right hand: **skyline**. A note is ``melody`` when, at its onset, it is the
highest note starting there *and* no right-hand note already sounding is
higher. Everything else in the right hand is ``inner``. The "already sounding"
clause is what keeps a held melody note on top while repeated chords move
underneath it; without it every chord top under a long melody note would be
read as melody.

Where the encoding splits the right-hand staff into voices (Humdrum
sub-spines), the skyline runs over the highest voice only, and the other
voices are ``inner``. Without that, the repeated chords of the *doppio
movimento* would hand their top note to the melody every time the melody
voice rests.

Left hand: the **lowest note** of each onset is ``bass`` — but only at onsets
that carry the bass. A nocturne left hand alternates a low bass note with
off-beat chords an octave or more above it, and the lowest note of an off-beat
chord is a chord tone, not the bass line. An onset carries the bass when any
of these holds:

* it is the first left-hand onset;
* every note in it has the same pitch class and its lowest note is at most
  ``OCTAVE_REACH`` semitones above the last bass note (so the octave on the
  third triplet of a broken chord is not read as a bass leap);
* its lowest note is at or below the last bass note;
* at least ``BASS_GAP_QL`` has passed since the last bass onset.

At a bass onset, notes an exact octave (or octaves) above the bass are
``bass8``; every other left-hand note is ``accomp``.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .score import LH, RH, Note

__all__ = ["MELODY", "INNER", "BASS", "BASS8", "ACCOMP", "roles", "split_rh", "split_lh"]

MELODY, INNER, BASS, BASS8, ACCOMP = "melody", "inner", "bass", "bass8", "accomp"

#: Quarter notes without a bass onset after which the next onset's lowest
#: note is taken as bass whatever it looks like.
BASS_GAP_QL = 2.0

#: An octave (or single-note) onset carries the bass if it is no more than
#: this many semitones above the last bass note.
OCTAVE_REACH = 7

EPS = 1e-6


def _groups(notes: Iterable[Note]) -> list[tuple[float, list[Note]]]:
    by_t: dict[float, list[Note]] = defaultdict(list)
    for n in notes:
        by_t[round(n.t, 6)].append(n)
    return sorted(by_t.items())


def lead_voices(notes: Iterable[Note]) -> dict[int, int]:
    """Bar -> the right-hand voice with the highest mean pitch, in bars with two or more voices."""
    by: dict[int, dict[int, list[int]]] = defaultdict(lambda: defaultdict(list))
    for n in notes:
        if n.staff == RH and n.voice:
            by[n.bar][n.voice].append(n.pitch)
    return {bar: max(vs, key=lambda v: (sum(vs[v]) / len(vs[v]), -v))
            for bar, vs in by.items() if len(vs) >= 2}


def split_rh(notes: Iterable[Note]) -> dict[Note, str]:
    notes = list(notes)
    lead = lead_voices(notes)
    out: dict[Note, str] = {}
    rh = []
    for n in notes:
        if n.staff != RH:
            continue
        if n.bar in lead and n.voice != lead[n.bar]:
            out[n] = INNER
        else:
            rh.append(n)
    started: list[Note] = []
    for t, grp in _groups(rh):
        sounding = [n for n in started if n.t < t - EPS and n.t + n.dur > t + EPS]
        ceiling = max((n.pitch for n in sounding), default=-1)
        top = max(grp, key=lambda n: n.pitch)
        for n in grp:
            out[n] = MELODY if (n is top and n.pitch > ceiling) else INNER
        started.extend(grp)
    return out


def split_lh(notes: Iterable[Note]) -> dict[Note, str]:
    lh = [n for n in notes if n.staff == LH]
    out: dict[Note, str] = {}
    ref: int | None = None
    last_t = float("-inf")
    for t, grp in _groups(lh):
        low = min(n.pitch for n in grp)
        carries = (ref is None
                   or (len({n.pitch % 12 for n in grp}) == 1 and low <= ref + OCTAVE_REACH)
                   or low <= ref
                   or t - last_t >= BASS_GAP_QL - EPS)
        if carries:
            ref, last_t = low, t
            bass = min(grp, key=lambda n: n.pitch)
            for n in grp:
                if n is bass:
                    out[n] = BASS
                elif (n.pitch - low) % 12 == 0:
                    out[n] = BASS8
                else:
                    out[n] = ACCOMP
        else:
            for n in grp:
                out[n] = ACCOMP
    return out


def roles(notes: list[Note]) -> dict[Note, str]:
    """Role of every note, both hands. Grace notes are split with their hand."""
    r = split_rh(notes)
    r.update(split_lh(notes))
    return r
