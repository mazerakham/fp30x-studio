"""Apply an orchestration plan to a score and write a multi-track MIDI file.

The plan (a TOML file, see ``plans/op48no1.toml``) is the musical decision;
this module only executes it. Nothing about which instrument plays what lives
in code.
"""
from __future__ import annotations

import bisect
import random
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import score as S
from .voices import ACCOMP, BASS, BASS8, INNER, MELODY, roles as split_roles

ROLES = {MELODY, INNER, BASS, BASS8, ACCOMP}

__all__ = ["Plan", "Played", "Arrangement", "load_plan", "arrange", "write_midi"]

#: Dynamic -> velocity. Deliberately narrower than a piano's range (about 15 dB
#: from pp to ff in this soundfont): the orchestration itself adds the rest.
LEVEL = {"ppp": 40, "pp": 46, "p": 56, "mp": 66, "mf": 78, "f": 92, "ff": 106, "fff": 116}
ACCENT = {"fz": 18, "sf": 18, "sfz": 22}
SWELL = 10                 #: a hairpin with no dynamic to aim at moves this far, and back
HAIRPIN_REACH_QL = 3.0     #: a hairpin aims at a dynamic at most this far past its end
TPQ = 960
ROLL_STROKE_S = 0.065      #: seconds between timpani strokes in a roll
CC_STEP_QL = 0.25          #: expression (CC11) is sampled this often


def _path(p: str) -> Path:
    return Path(p).expanduser()


@dataclass
class Plan:
    raw: dict
    path: Path

    @property
    def piece(self) -> dict:
        return self.raw["piece"]

    @property
    def render(self) -> dict:
        return self.raw.get("render", {})

    @property
    def instruments(self) -> dict[str, dict]:
        return self.raw["instruments"]

    @property
    def sections(self) -> list[dict]:
        return self.raw.get("section", [])

    @property
    def layers(self) -> list[dict]:
        return self.raw.get("layer", [])

    @property
    def tempo(self) -> list[dict]:
        return self.raw.get("tempo", [])


def load_plan(path: str | Path) -> Plan:
    path = _path(str(path))
    raw = tomllib.loads(path.read_text())
    plan = Plan(raw, path)
    _validate(plan)
    return plan


def _validate(plan: Plan) -> None:
    insts = plan.instruments
    chans = [v["channel"] for v in insts.values()]
    if len(set(chans)) != len(chans):
        raise ValueError("two instruments share a MIDI channel")
    if 9 in chans:
        raise ValueError("channel 9 is GM percussion; give the instrument another")
    for i, layer in enumerate(plan.layers):
        for p in layer["play"]:
            name = p if isinstance(p, str) else p["inst"]
            if name not in insts:
                raise ValueError(f"layer {i} (bars {layer['bars']}): unknown instrument {name!r}")
        art = layer.get("art", "written")
        if art not in ("legato", "hold", "written", "short"):
            raise ValueError(f"layer {i}: unknown art {art!r}")
        bad = set(layer["roles"]) - ROLES
        if bad:
            raise ValueError(f"layer {i} (bars {layer['bars']}): unknown roles {sorted(bad)}")
        if layer.get("kind", "notes") not in ("notes", "roll"):
            raise ValueError(f"layer {i}: unknown kind {layer['kind']!r}")
    for d in plan.raw.get("dynamic", []):
        if d["value"] not in LEVEL:
            raise ValueError(f"dynamic at {d['at']}: {d['value']!r} is not one of {list(LEVEL)}")
    if not plan.tempo or list(plan.tempo[0]["at"]) != [1, 0]:
        raise ValueError("the first [[tempo]] point must be at = [1, 0]")


@dataclass(frozen=True)
class Played:
    """One note as an instrument plays it, in score time (quarter notes)."""
    t: float
    end: float
    pitch: int
    velocity: int
    inst: str


@dataclass
class Arrangement:
    plan: Plan
    score: S.Score
    notes: dict[str, list[Played]]               #: instrument -> notes
    tempo: list[tuple[float, float]]             #: (quarter-note time, qpm) steps
    level: list[tuple[float, float, bool]]       #: dynamic anchors (t, level, ramp)
    end: float                                   #: score end incl. fermata
    sections: list[dict] = field(default_factory=list)

    def seconds(self, t: float) -> float:
        """Wall-clock seconds at quarter-note time ``t``, through the tempo map."""
        s, prev_t, prev_q = 0.0, 0.0, self.tempo[0][1]
        for tt, q in self.tempo:
            if tt >= t:
                break
            s += (tt - prev_t) * 60.0 / prev_q
            prev_t, prev_q = tt, q
        return s + (t - prev_t) * 60.0 / prev_q

    def section_spans(self) -> list[tuple[str, float, float]]:
        """(name, start s, end s) of each section."""
        out = []
        for sec in self.plan.sections:
            a, b = sec["bars"]
            t0 = self.score.bar_start[a]
            t1 = self.score.bar_start.get(b + 1, self.end)
            out.append((sec["name"], self.seconds(t0), self.seconds(t1)))
        return out


# ------------------------------------------------------------------ dynamics

def dynamic_anchors(marks: list[S.Mark], initial: str) -> list[tuple[float, float, bool]]:
    """Piecewise dynamic level: ``(t, level, ramp_from_previous)`` anchors.

    A hairpin runs to its own closing mark (``[`` for a crescendo, ``]`` for a
    diminuendo) or to the start of the next hairpin, whichever is first. A
    hairpin that ends within ``HAIRPIN_REACH_QL`` of a dynamic in its own
    direction ramps to that dynamic. Any other hairpin is a *swell*: it moves
    ``SWELL`` from the current dynamic and comes back -- through the opposite
    hairpin if one follows, else over one beat -- so that a run of Chopin's
    small < > pairs does not ratchet the level. A second swell in the same
    direction continues from where the first got to (half a step further, at
    most two steps from the dynamic). A hairpin that starts inside another
    (the encoding has two dynamics columns in places) is ignored, and a
    dynamic marking cuts short any ramp still in progress.
    """
    base = float(LEVEL[initial])
    anchors: list[tuple[float, float, bool]] = [(0.0, base, False)]
    marks = sorted(marks, key=lambda m: m.t)
    busy = float("-inf")
    pending: tuple[float, bool] | None = None      # (return time, was crescendo)

    def clamp(v: float) -> float:
        return min(max(v, LEVEL["ppp"]), LEVEL["fff"])

    for i, m in enumerate(marks):
        if pending and m.t >= pending[0] - 1e-9:
            anchors.append((pending[0], base, True))
            pending = None
        if m.kind == "dyn" and m.value in LEVEL:
            now = level_at(anchors, m.t)
            while len(anchors) > 1 and anchors[-1][0] > m.t + 1e-9:
                anchors.pop()                          # a ramp the marking interrupts
            if anchors[-1][0] < m.t - 1e-9:
                anchors.append((m.t, now, True))       # the ramp, stopped where it got to
            base = float(LEVEL[m.value])
            anchors.append((m.t, base, False))
            pending = None
        elif m.kind in ("cresc", "dim"):
            if m.t < busy - 1e-9:
                continue
            up = m.kind == "cresc"
            closes = "cresc" if up else "dim"
            t_end = next((n.t for n in marks[i + 1:]
                          if n.kind == "end" and n.value == closes and n.t > m.t), float("inf"))
            t_next = next((n.t for n in marks[i + 1:]
                           if n.kind in ("cresc", "dim") and n.t > m.t), float("inf"))
            t1 = min(t_end, t_next)
            if t1 == float("inf"):
                t1 = m.t + 4.0
            busy = t1
            nxt = next((n for n in marks[i + 1:] if n.kind == "dyn" and n.value in LEVEL
                        and n.t <= t1 + HAIRPIN_REACH_QL), None)
            # Only the last hairpin before a dynamic aims at it.
            aimed = (nxt is not None and LEVEL[nxt.value] != base
                     and (LEVEL[nxt.value] > base) == up and t_next >= nxt.t - 1e-9)
            now = level_at(anchors, m.t)
            if pending and pending[1] != up and not aimed:   # the way back from a swell
                anchors += [(m.t, now, False), (t1, base, True)]
                pending = None
                continue
            if aimed:
                goal = float(LEVEL[nxt.value])
                goal = max(goal, now) if up else min(goal, now)   # never against the hairpin
                anchors += [(m.t, now, False), (t1, goal, True)]
                pending = None
            else:
                sign = 1 if up else -1
                if pending:                            # a second swell the same way
                    peak = now + sign * SWELL / 2
                    peak = min(peak, base + 2 * SWELL) if up else max(peak, base - 2 * SWELL)
                else:
                    peak = base + sign * SWELL
                anchors += [(m.t, now, False), (t1, clamp(peak), True)]
                pending = (t1 + 1.0, up)
    if pending:
        anchors.append((pending[0], base, True))
    anchors.sort(key=lambda a: a[0])
    return anchors


def level_at(anchors: list[tuple[float, float, bool]], t: float) -> float:
    prev = anchors[0]
    for a in anchors[1:]:
        if a[0] > t:
            if a[2] and a[0] > prev[0]:
                f = (t - prev[0]) / (a[0] - prev[0])
                return prev[1] + f * (a[1] - prev[1])
            return prev[1]
        prev = a
    return prev[1]


def accents(marks: list[S.Mark]) -> dict[float, int]:
    return {round(m.t, 3): ACCENT[m.value] for m in marks
            if m.kind == "dyn" and m.value in ACCENT}


# --------------------------------------------------------------------- tempo

def tempo_map(plan: Plan, sc: S.Score) -> list[tuple[float, float]]:
    """Tempo points of the plan, ramps discretised to 1/8-quarter steps."""
    pts = []
    for p in plan.tempo:
        bar, beat = p["at"]
        pts.append((sc.bar_start[bar] + float(beat), float(p["qpm"]), bool(p.get("ramp"))))
    pts.sort(key=lambda p: p[0])
    out: list[tuple[float, float]] = []
    for i, (t, q, ramp) in enumerate(pts):
        if ramp and out:
            t0, q0 = pts[i - 1][0], pts[i - 1][1]
            k, step = 1, 0.125
            while t0 + k * step < t - 1e-9:
                f = (k * step) / (t - t0)
                out.append((t0 + k * step, q0 + f * (q - q0)))
                k += 1
        out.append((t, q))
    # collapse equal times, keep the last
    dedup: dict[float, float] = {}
    for t, q in out:
        dedup[round(t, 6)] = q
    return sorted(dedup.items())


# ---------------------------------------------------------------- arranging

def _fold(p: int, lo: int, hi: int) -> int:
    while p < lo:
        p += 12
    while p > hi:
        p -= 12
    return p


def _same_line(v: int, w: int) -> bool:
    """Voices are numbered per bar (0 = the staff is one voice in that bar), so
    voice 0 continues into any voice of a split bar and back; only two
    different non-zero voices are different lines."""
    return v == w or v == 0 or w == 0


def _durations(sel: list[S.Note], art: str, pool: list[S.Note] | None = None,
               reach: float = 1.0) -> list[tuple[S.Note, float, float]]:
    """(note, start, end) in quarter notes for one layer's notes.

    ``legato`` and ``hold`` hold each note to the next onset *in its own line*
    (same hand, same voice -- see :func:`_same_line`), so one hand's entry
    never cuts the other hand's held note, and a line never goes silent
    between two of its notes. ``pool`` is the line as the layer would take it
    without its ``min_dur`` / ``max_dur`` filter: a run note held into a chord
    that another layer plays stops at that chord, instead of sounding across
    it into a different harmony. A gap of more than ``reach`` quarter notes
    past the written end is a written rest, and stays one.
    """
    pool = sel if pool is None else pool
    onsets: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for n in pool:
        onsets[n.staff].append((round(n.t, 6), n.voice))
    for k in onsets:
        onsets[k] = sorted(set(onsets[k]))
    out = []
    for n in sel:
        start, wend = n.t, n.t + n.dur
        if art in ("legato", "hold"):
            line = onsets[n.staff]
            i = bisect.bisect_right(line, (n.t + 1e-6, -1))
            nxt = next((t for t, v in line[i:] if _same_line(v, n.voice)), None)
            end = wend
            if nxt is not None and nxt - wend <= reach + 1e-9:
                end = max(wend, nxt)
        elif art == "short":
            end = start + max(0.06, n.dur * (0.6 if n.dur <= 0.5 else 0.9))
        else:
            end = start + max(0.06, n.dur * 0.92)
        out.append((n, start, end))
    return out


def _lowest(notes: list[S.Note]) -> list[S.Note]:
    """Only the lowest note of each hand's onset (a bass line out of chords and octaves)."""
    low: dict[tuple[str, float], S.Note] = {}
    for n in notes:
        k = (n.staff, round(n.t, 6))
        if k not in low or n.pitch < low[k].pitch:
            low[k] = n
    return list(low.values())


def peaks(notes: list[S.Note], window: float = 4.0, within: int = 0) -> list[S.Note]:
    """The local high points of a line: notes at most ``within`` semitones below
    the highest note starting within ``window`` quarter notes either side."""
    notes = sorted(notes, key=lambda n: n.t)
    out = []
    for n in notes:
        top = max(m.pitch for m in notes if abs(m.t - n.t) <= window + 1e-9)
        if n.pitch >= top - within:
            out.append(n)
    return out


def _merge_held(items: list[tuple[int, float, float, int]]) -> list[tuple[int, float, float, int]]:
    """Merge repeated same-pitch notes that touch, so a held tone is not re-struck."""
    out: list[list] = []
    for p, s, e, v in sorted(items, key=lambda x: (x[0], x[1])):
        if out and out[-1][0] == p and s <= out[-1][2] + 1e-6:
            out[-1][2] = max(out[-1][2], e)
        else:
            out.append([p, s, e, v])
    return [tuple(x) for x in out]


def _roll(sc: S.Score, sel: list[S.Note], layer: dict, tempo, anchors, inst: dict) -> list:
    bass = sorted((n for n in sel), key=lambda n: n.t)
    onsets = sorted({round(n.t, 6) for n in bass})
    rng = random.Random(48)
    lo, hi = inst["range"]
    out = []
    for i, t in enumerate(onsets):
        sounding = {n.pitch % 12 for n in sc.notes if n.t <= t + 1e-6 < n.t + n.dur}
        bass_pc = min((n for n in bass if round(n.t, 6) == t), key=lambda n: n.pitch).pitch % 12
        if bass_pc == 7 or (7 in sounding and 0 not in sounding):
            pitch = 43                                  # G2
        elif 0 in sounding:
            pitch = 48                                  # C3
        else:
            continue
        pitch = _fold(pitch, lo, hi)
        end = onsets[i + 1] if i + 1 < len(onsets) else t + 2.0
        end = min(end, t + 4.0)
        q = next((q for tt, q in reversed(tempo) if tt <= t), tempo[0][1])
        step = ROLL_STROKE_S * q / 60.0
        k = 0
        while t + k * step < end - 1e-6:
            tt = t + k * step
            f = 0.55 + 0.45 * (tt - t) / max(end - t, 1e-6)
            v = level_at(anchors, tt) * layer.get("level", 1.0) * f + rng.uniform(-4, 4)
            out.append((pitch, tt, tt + step * 0.9, int(min(127, max(1, v)))))
            k += 1
        out[-1] = (pitch, out[-1][1], end, min(127, out[-1][3] + 15))  # the release stroke
    return out


def arrange(plan: Plan) -> Arrangement:
    sc = S.load(plan.piece["score"])
    role = split_roles(sc.notes)
    marks = list(sc.marks)
    for d in plan.raw.get("dynamic", []):          # editorial dynamics from the plan
        bar, beat = d["at"]
        marks.append(S.Mark(sc.bar_start[bar] + float(beat), bar, "dyn", d["value"]))
    anchors = dynamic_anchors(marks, plan.piece.get("initial_dynamic", "mp"))
    acc = accents(sc.marks)
    tempo = tempo_map(plan, sc)
    insts = plan.instruments
    last_bar = max(sc.bar_start)
    fermata = float(plan.piece.get("final_fermata", 1.0))
    end = sc.end + (fermata - 1.0) * (sc.end - sc.bar_start[last_bar])

    per_inst: dict[str, list[tuple[int, float, float, int]]] = defaultdict(list)
    held: dict[str, set[int]] = defaultdict(set)     # indices into per_inst that "hold"
    for layer in plan.layers:
        a, b = layer["bars"]
        want = set(layer["roles"])
        lo_d = layer.get("min_dur", 0.0)
        hi_d = layer.get("max_dur", 1e9)
        pool = [n for n in sc.notes if a <= n.bar <= b and role.get(n) in want]
        if layer.get("lowest"):
            pool = _lowest(pool)
        sel = [n for n in pool if lo_d <= n.dur <= hi_d]
        if layer.get("peaks"):
            pk = layer["peaks"] if isinstance(layer["peaks"], dict) else {}
            sel = peaks(sel, float(pk.get("window", 4.0)), int(pk.get("within", 0)))
        if not sel:
            continue
        lvl = layer.get("level", 1.0)
        for p in layer["play"]:
            name, tr = (p, 0) if isinstance(p, str) else (p["inst"], p.get("transpose", 0))
            inst = insts[name]
            if layer.get("kind") == "roll":
                per_inst[name].extend(_roll(sc, [n for n in sel if role[n] == BASS and not n.grace],
                                            layer, tempo, anchors, inst))
                continue
            art = layer.get("art", "written")
            items = []
            for n, s, e in _durations(sel, art, pool, float(layer.get("reach", 1.0))):
                if n.bar == last_bar:
                    e = s + (e - s) * fermata
                v = level_at(anchors, n.t) * lvl + acc.get(round(n.t, 3), 0)
                if n.grace:
                    v -= 6
                items.append((_fold(n.pitch + tr, *inst["range"]), s, e,
                              int(min(127, max(1, round(v))))))
            if art == "hold":
                items = _merge_held(items)
            per_inst[name].extend(items)

    notes: dict[str, list[Played]] = {}
    for name, items in per_inst.items():
        notes[name] = _dedupe(name, items)
    return Arrangement(plan, sc, notes, tempo, anchors, end, plan.sections)


def _dedupe(name: str, items) -> list[Played]:
    """One channel cannot sound the same pitch twice: an overlapping copy is
    re-struck at its onset and lasts as long as the longer of the two (copies
    that start together merge)."""
    by_p: dict[int, list] = defaultdict(list)
    for p, s, e, v in items:
        by_p[p].append([s, e, v])
    out: list[Played] = []
    for p, lst in by_p.items():
        lst.sort()
        merged: list[list] = []
        for s, e, v in lst:
            if merged and abs(merged[-1][0] - s) < 1e-6:
                merged[-1][1] = max(merged[-1][1], e)
                merged[-1][2] = max(merged[-1][2], v)
                continue
            if merged and merged[-1][1] > s:
                # Re-struck while still held (another hand, another layer): the
                # new note carries the old one's length, so the pitch does not
                # stop early.
                e = max(e, merged[-1][1])
                merged[-1][1] = s
            merged.append([s, e, v])
        out.extend(Played(s, e, p, v, name) for s, e, v in merged if e - s > 1e-4)
    out.sort(key=lambda n: (n.t, n.pitch))
    return out


# --------------------------------------------------------------------- MIDI

def write_midi(arr: Arrangement, path: str | Path, *, tail_s: float = 4.0) -> Path:
    import mido

    path = Path(path)
    plan = arr.plan
    mid = mido.MidiFile(type=1, ticks_per_beat=TPQ)
    tick = lambda t: int(round(t * TPQ))  # noqa: E731

    cond = mido.MidiTrack()
    cond.append(mido.MetaMessage("track_name", name=_latin1(plan.piece.get("title", "conductor")), time=0))
    ev = [(tick(t), 0, mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(q))) for t, q in arr.tempo]
    for sec in plan.sections:
        t = arr.score.bar_start[sec["bars"][0]]
        ev.append((tick(t), 1, mido.MetaMessage("marker", text=_latin1(f"{sec['name']}: {sec.get('label', '')}"))))
    # One cue per downbeat, "bar N" in the encoding's numbering, so a player can
    # seek by bar (`./play --start 25`). The score's bars are not all 4/4 (bars
    # 41, 42 and 45 of Op. 48/1 are 2.75 quarters long), so time signatures could
    # not carry this.
    for bar, t in sorted(arr.score.bar_start.items()):
        ev.append((tick(t), 1, mido.MetaMessage("cue_marker", text=f"bar {bar}")))
    q_end = arr.tempo[-1][1]
    end_tick = tick(arr.end + tail_s * q_end / 60.0)
    ev.append((end_tick, 2, mido.MetaMessage("marker", text="end")))
    _emit(cond, ev)
    mid.tracks.append(cond)

    send = int(plan.render.get("reverb_send", 64))
    cc_times = [i * CC_STEP_QL for i in range(int(arr.end / CC_STEP_QL) + 2)]
    for name, inst in sorted(plan.instruments.items(), key=lambda kv: kv[1]["channel"]):
        ch = inst["channel"]
        tr = mido.MidiTrack()
        tr.append(mido.MetaMessage("track_name", name=_latin1(inst["name"]), time=0))
        ev = [(0, 0, mido.Message("program_change", channel=ch, program=inst["program"])),
              (0, 1, mido.Message("control_change", channel=ch, control=7, value=inst.get("volume", 100))),
              (0, 1, mido.Message("control_change", channel=ch, control=10, value=inst.get("pan", 64))),
              (0, 1, mido.Message("control_change", channel=ch, control=91, value=send))]
        last = None
        for t in cc_times:
            v = int(round(min(127, 80 + 0.4 * level_at(arr.level, t))))
            if v != last:
                ev.append((tick(t), 1, mido.Message("control_change", channel=ch, control=11, value=v)))
                last = v
        for n in arr.notes.get(name, []):
            ev.append((tick(n.t), 2, mido.Message("note_on", channel=ch, note=n.pitch, velocity=n.velocity)))
            ev.append((tick(n.end), 0, mido.Message("note_off", channel=ch, note=n.pitch, velocity=0)))
        _emit(tr, ev)
        mid.tracks.append(tr)
    mid.save(str(path))
    return path


def _latin1(text: str) -> str:
    """MIDI meta text is Latin-1; A′ becomes A'."""
    return text.replace("\u2032", "'").encode("latin-1", "replace").decode("latin-1")


def _emit(track, ev) -> None:
    # Same tick: note-offs, then controllers, then note-ons.
    ev.sort(key=lambda e: (e[0], e[1]))
    now = 0
    for t, _, msg in ev:
        track.append(msg.copy(time=t - now))
        now = t
