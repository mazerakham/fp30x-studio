"""Read a two-staff ``**kern`` score into notes with durations, bars and dynamics.

:func:`fp30x_studio.align.score.load_score` clusters onsets and drops
durations, which is right for alignment and wrong for orchestration: a held
violin note needs its length. So this reads the notes again through music21,
ties merged, keeping offset, duration, pitch, staff and bar.

music21 does not read the ``**dynam`` spine, so :func:`dynamics_of` times that
spine itself, with the standard Humdrum rule: a data line lasts until the
earliest moment any ``**kern`` column's current note ends. It is checked
against music21's bar offsets in the tests.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

__all__ = ["Note", "Mark", "Score", "load", "dynamics_of"]

RH, LH = "rh", "lh"

#: Grace notes take this much score time each, stolen from before the beat
#: they decorate, capped at GRACE_MAX_QL for the whole run.
GRACE_QL = 0.08
GRACE_MAX_QL = 0.5


@dataclass(frozen=True)
class Note:
    t: float          #: onset, quarter notes from the start
    dur: float        #: written duration, quarter notes (ties merged)
    pitch: int        #: MIDI
    staff: str        #: RH or LH
    bar: int          #: bar number as printed (the encoding's numbering)
    grace: bool = False
    voice: int = 0    #: 1-based voice (Humdrum sub-spine) within the bar; 0 if the staff is one voice


@dataclass(frozen=True)
class Mark:
    """One token of the ``**dynam`` spine: a dynamic or a hairpin edge."""
    t: float
    bar: int
    kind: str         #: "dyn", "cresc", "dim", "end"
    value: str = ""   #: the dynamic word for "dyn"; for "end", which hairpin it closes


@dataclass
class Score:
    notes: list[Note]
    bar_start: dict[int, float]      #: bar number -> offset of its downbeat
    end: float                       #: offset of the final barline
    marks: list[Mark]
    texts: list[tuple[float, int, str]]

    def bar_at(self, t: float) -> int:
        best = 1
        for b, s in self.bar_start.items():
            if s <= t + 1e-9 and s >= self.bar_start[best] - 1e-9:
                best = b
        return best


def load(path: str | Path) -> Score:
    from music21 import converter

    path = Path(path).expanduser()
    s = converter.parse(str(path)).stripTies()
    parts = list(s.parts)
    if len(parts) < 2:
        raise ValueError(f"{path}: need two staves, found {len(parts)}")
    # Lower median pitch is the left hand (the encoding lists the bass staff first).
    import statistics
    med = [statistics.median([p.midi for n in part.recurse().notes
                              for p in n.pitches] or [0]) for part in parts]
    order = sorted(range(len(parts)), key=lambda i: med[i])
    staff_of = {order[0]: LH, order[-1]: RH}

    bar_start: dict[int, float] = {}
    end = 0.0
    notes: list[Note] = []
    for i, part in enumerate(parts):
        if i not in staff_of:
            continue
        last = 1
        for m in part.getElementsByClass("Measure"):
            # "=-" invisible barlines are numbered 0: they continue the bar before.
            num = m.number if m.number else last
            last = num
            mo = float(m.offset)
            bar_start.setdefault(num, mo)
            bar_start[num] = min(bar_start[num], mo)
            end = max(end, mo + float(m.duration.quarterLength))
            graces: list = []
            voice_of = {id(el): vi for vi, v in enumerate(m.voices, 1) for el in v.recurse().notes}
            for el in m.recurse().notes:
                off = float(el.getOffsetInHierarchy(s))
                if el.duration.isGrace:
                    graces.append((off, el))
                    continue
                dur = float(el.duration.quarterLength)
                for p in el.pitches:
                    notes.append(Note(off, dur, int(p.midi), staff_of[i], num,
                                      voice=voice_of.get(id(el), 0)))
            # A grace run sits just before the note it decorates. Runs in two
            # voices at one offset sound together, so each voice is its own run.
            by_off: dict[tuple[float, int], list] = {}
            for off, el in graces:
                by_off.setdefault((off, voice_of.get(id(el), 0)), []).append(el)
            for (off, _), run in by_off.items():
                step = min(GRACE_QL, GRACE_MAX_QL / len(run))
                for k, el in enumerate(run):
                    t = off - (len(run) - k) * step
                    for p in el.pitches:
                        notes.append(Note(t, step, int(p.midi), staff_of[i], num, grace=True,
                                          voice=voice_of.get(id(el), 0)))
    notes.sort(key=lambda n: (n.t, n.staff, n.pitch))
    marks, texts = dynamics_of(path, bar_start)
    return Score(notes, bar_start, end, marks, texts)


# ------------------------------------------------------------ the dynam spine

_REC = re.compile(r"^(\d+)(?:%(\d+))?(\.*)")
_DYN = re.compile(r"(fff|ff|fz|sfz|sf|mf|mp|ppp|pp|p|f)")


def _kern_dur(tok: str) -> Fraction | None:
    """Duration of one kern token in quarter notes; None for a null token."""
    if tok in (".", "") or tok.startswith(("!", "*", "=")):
        return None
    sub = tok.split(" ")[0]
    if "q" in sub or "Q" in sub:
        return Fraction(0)
    m = _REC.search(re.sub(r"^[^0-9]*", "", sub))
    if not m:
        return Fraction(0)
    n = int(m.group(1))
    base = Fraction(8) if n == 0 else Fraction(4, n)
    if m.group(2):
        base *= int(m.group(2))
    dots = len(m.group(3))
    return base * (2 - Fraction(1, 2 ** dots))


def dynamics_of(path: str | Path, bar_start: dict[int, float] | None = None):
    """Time every ``**dynam`` token and every ``LO:TX`` text in the file.

    Returns ``(marks, texts)``. Bars come from the ``=N`` lines; an
    unnumbered ``=-`` barline continues the bar before it.
    """
    lines = Path(path).expanduser().read_text().splitlines()
    types: list[str] = []
    end: list[Fraction] = []
    T = Fraction(0)
    bar = 1
    marks: list[Mark] = []
    texts: list[tuple[float, int, str]] = []
    for line in lines:
        if not line or line.startswith("!!"):
            continue
        cols = line.split("\t")
        if line.startswith("**"):
            types = cols
            end = [Fraction(0)] * len(cols)
            continue
        if line.startswith("*"):
            if "*^" in cols or "*v" in cols or "*-" in cols:
                nt, ne = [], []
                i = 0
                while i < len(cols):
                    c = cols[i]
                    if c == "*^":
                        nt += [types[i], types[i]]
                        ne += [end[i], end[i]]
                        i += 1
                    elif c == "*v":
                        j = i
                        while j < len(cols) and cols[j] == "*v":
                            j += 1
                        nt.append(types[i])
                        ne.append(max(end[i:j]))
                        i = j
                    elif c == "*-":
                        i += 1
                    else:
                        nt.append(types[i])
                        ne.append(end[i])
                        i += 1
                types, end = nt, ne
            continue
        if line.startswith("="):
            m = re.match(r"=(\d+)", cols[0])
            if m:
                bar = int(m.group(1))
            continue
        if line.startswith("!"):
            for c in cols:
                tm = re.search(r"LO:TX:.*?t=([^:]+)", c)
                if tm and ":problem" not in c:
                    texts.append((float(T), bar, tm.group(1).strip()))
            continue
        # A data line.
        for i, c in enumerate(cols):
            if i >= len(types):
                break
            if types[i] == "**kern":
                d = _kern_dur(c)
                if d is not None:
                    end[i] = T + d
            elif types[i] == "**dynam" and c != ".":
                for w in _DYN.findall(c):
                    marks.append(Mark(float(T), bar, "dyn", w))
                if "<" in c:
                    marks.append(Mark(float(T), bar, "cresc"))
                if ">" in c:
                    marks.append(Mark(float(T), bar, "dim"))
                # "[" closes a crescendo, "]" a diminuendo.
                for _ in range(c.count("[")):
                    marks.append(Mark(float(T), bar, "end", "cresc"))
                for _ in range(c.count("]")):
                    marks.append(Mark(float(T), bar, "end", "dim"))
        kern_ends = [end[i] for i in range(len(types)) if types[i] == "**kern"]
        # The line lasts until the first column's note ends; a grace note
        # ends where it starts, so a line of graces takes no time.
        T = max(T, min(kern_ends, default=T))
    return marks, texts
