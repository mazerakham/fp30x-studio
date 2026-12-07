"""Render an orchestration plan: score -> multi-track MIDI -> WAV + MP3, with checks.

    python -m fp30x_studio.orchestrate                 # the Op. 48 No. 1 plan
    python -m fp30x_studio.orchestrate my-plan.toml --out DIR
    python -m fp30x_studio.orchestrate --midi-only     # skip audio
    python -m fp30x_studio.orchestrate --stems         # also measure each instrument alone
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from .arrange import arrange, load_plan, write_midi

DEFAULT_PLAN = Path(__file__).parent / "plans" / "op48no1.toml"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m fp30x_studio.orchestrate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plan", nargs="?", default=str(DEFAULT_PLAN))
    ap.add_argument("--out", help="output directory (default: the plan's out_dir)")
    ap.add_argument("--midi-only", action="store_true")
    ap.add_argument("--stems", action="store_true", help="render each instrument alone and report its level")
    a = ap.parse_args(argv)
    # run.sh changes into the repo; resolve paths against where it was called from.
    import os
    here = Path(os.environ.get("FP30X_CALLER_DIR", "."))
    a.plan = str(here / Path(a.plan).expanduser())
    if a.out:
        a.out = str(here / Path(a.out).expanduser())

    plan = load_plan(a.plan)
    out = Path(a.out or plan.piece["out_dir"]).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    name = plan.piece["name"]

    arr = arrange(plan)
    midi = write_midi(arr, out / f"{name}.mid")
    counts = {plan.instruments[k]["name"]: len(arr.notes.get(k, [])) for k in plan.instruments}
    empty = [k for k, v in counts.items() if v == 0]
    dur = arr.seconds(arr.end)
    print(f"MIDI  {midi}")
    print(f"      {sum(counts.values())} notes on {len(counts)} instruments; score length {dur:.1f} s "
          f"({dur / 60:.2f} min) before the reverb tail")
    for k, v in counts.items():
        print(f"      {k:<20} {v:>5} notes")
    if empty:
        print(f"WARNING: no notes for {', '.join(empty)}", file=sys.stderr)

    report = {"plan": str(plan.path), "midi": str(midi), "notes": counts,
              "score_seconds": round(dur, 1),
              "sections": [{"name": n, "start_s": round(s, 1), "end_s": round(e, 1)}
                           for n, s, e in arr.section_spans()]}
    if not a.midi_only:
        if not shutil.which("fluidsynth"):
            print("fluidsynth is required: brew install fluid-synth", file=sys.stderr)
            return 1
        from .render import levels, render_wav, stem_levels, to_mp3
        wav = render_wav(midi, out / f"{name}.wav", plan.render)
        mp3 = to_mp3(wav, out / f"{name}.mp3", plan.piece.get("title", ""))
        import soundfile as sf
        info = sf.info(str(wav))
        report.update(wav=str(wav), mp3=str(mp3), audio_seconds=round(info.duration, 1))
        spans = arr.section_spans()
        spans[-1] = (spans[-1][0], spans[-1][1], info.duration)
        report["levels"] = levels(wav, spans)
        print(f"WAV   {wav}  ({info.duration:.1f} s = {info.duration / 60:.2f} min)")
        print(f"MP3   {mp3}")
        print("      section       start    end   peak dBFS   RMS dBFS   loudest 1s   quietest 1s")
        for r in report["levels"]:
            print(f"      {r['section']:<10} {r['start_s']:>7} {r['end_s']:>6} {r['peak_dbfs']:>10} "
                  f"{r['rms_dbfs']:>10} {r['loudest_1s_dbfs']:>12} {r['quietest_1s_dbfs']:>13}")
        if a.stems:
            chans = {plan.instruments[k]["name"]: plan.instruments[k]["channel"] for k in plan.instruments}
            with tempfile.TemporaryDirectory() as td:
                report["stem_rms_dbfs"] = stem_levels(midi, plan.render, chans, Path(td), spans)
            secs = ["whole"] + [n for n, _, _ in spans]
            print("      instrument alone (RMS while sounding, dBFS, pre-normalisation; -120 = silent):")
            print("      " + " " * 20 + "".join(f"{s:>9}" for s in secs))
            for k, v in report["stem_rms_dbfs"].items():
                print(f"      {k:<20}" + "".join(f"{v[s]:>9}" for s in secs))
    (out / f"{name}.report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"REPORT {out / f'{name}.report.json'}")
    return 1 if empty else 0


if __name__ == "__main__":
    raise SystemExit(main())
