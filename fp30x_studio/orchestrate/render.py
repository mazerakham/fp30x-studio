"""MIDI -> WAV through fluidsynth, normalised; WAV -> MP3; and the level checks."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

__all__ = ["render_wav", "to_mp3", "levels", "stem_levels"]


def render_wav(midi: Path, wav: Path, render: dict, *, channels_only: set[int] | None = None) -> Path:
    """Render with fluidsynth's reverb on, to 32-bit float, then normalise the
    peak to ``render['peak_dbfs']`` and write 16-bit PCM."""
    import soundfile as sf

    sfont = Path(render["soundfont"]).expanduser()
    rate = int(render.get("sample_rate", 48000))
    raw = wav.with_suffix(".float.wav")
    cmd = ["fluidsynth", "-ni", "-q", "-r", str(rate), "-g", "0.5",
           "-o", "synth.polyphony=1024",
           "-o", "synth.reverb.active=1",
           "-o", f"synth.reverb.room-size={render.get('reverb_room', 0.8)}",
           "-o", f"synth.reverb.damp={render.get('reverb_damp', 0.3)}",
           "-o", f"synth.reverb.width={render.get('reverb_width', 1.0)}",
           "-o", f"synth.reverb.level={render.get('reverb_level', 0.7)}",
           "-o", "synth.chorus.active=0",
           "-o", "audio.file.format=float",
           "-F", str(raw), str(sfont), str(midi)]
    subprocess.run(cmd, check=True, capture_output=True)
    x, sr = sf.read(str(raw), dtype="float64", always_2d=True)
    raw.unlink()
    x = _trim_tail(x, sr)
    ceiling = float(render.get("peak_dbfs", -1.0))
    pk = float(np.abs(x).max())
    if pk > 0:
        x = x * (10 ** (ceiling / 20.0) / pk)
    comp = render.get("compress")
    if comp:
        # Gentle compression (fp30x_studio.loudness): one ff tutti bar should
        # not set the level of the whole piece.
        from ..loudness import compress
        x, _ = compress(x, sr, ratio=float(comp.get("ratio", 1.5)), pivot=float(comp.get("pivot", -26)),
                        max_boost=float(comp.get("max_boost", 6)), floor=float(comp.get("floor", -60)),
                        knee=float(comp.get("knee", 10)), ceiling=ceiling,
                        target_rms=float(comp.get("target_rms", -24)))
    # A short fade on the very end so the reverb tail does not click off.
    n = min(len(x), int(sr * 0.5))
    x[-n:] *= np.linspace(1.0, 0.0, n)[:, None]
    sf.write(str(wav), x, sr, subtype="PCM_16")
    return wav


def _trim_tail(x: np.ndarray, sr: int, floor_db: float = -70.0) -> np.ndarray:
    mono = np.abs(x).max(axis=1)
    thr = mono.max() * 10 ** (floor_db / 20.0)
    idx = np.nonzero(mono > thr)[0]
    if len(idx) == 0:
        return x
    return x[: min(len(x), idx[-1] + int(sr * 0.5))]


def to_mp3(wav: Path, mp3: Path, title: str = "") -> Path:
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(wav),
           "-codec:a", "libmp3lame", "-q:a", "2"]
    if title:
        cmd += ["-metadata", f"title={title}", "-metadata", "artist=Chopin, orchestral sketch"]
    subprocess.run(cmd + [str(mp3)], check=True)
    return mp3


def _db(v: float) -> float:
    return 20.0 * np.log10(max(v, 1e-12))


def levels(wav: Path, spans: list[tuple[str, float, float]]) -> list[dict]:
    """Peak and RMS (dBFS) of each span, plus the loudest and quietest 1-second window."""
    import soundfile as sf

    x, sr = sf.read(str(wav), dtype="float64", always_2d=True)
    mono = x.mean(axis=1)
    out = []
    for name, a, b in spans:
        seg = x[int(a * sr): int(b * sr)]
        m = mono[int(a * sr): int(b * sr)]
        win = sr
        if len(m) >= win:
            k = len(m) // win
            w = np.sqrt((m[: k * win].reshape(k, win) ** 2).mean(axis=1))
            loud, quiet = _db(float(w.max())), _db(float(w.min()))
        else:
            loud = quiet = float("nan")
        out.append({
            "section": name, "start_s": round(a, 1), "end_s": round(b, 1),
            "peak_dbfs": round(_db(float(np.abs(seg).max())), 1),
            "rms_dbfs": round(_db(float(np.sqrt((seg ** 2).mean()))), 1),
            "loudest_1s_dbfs": round(loud, 1), "quietest_1s_dbfs": round(quiet, 1),
        })
    return out


def _live_rms(mono: np.ndarray, block: int) -> float:
    """RMS (dBFS) over the blocks of ``mono`` that are above -60 dBFS."""
    k = len(mono) // block
    blocks = np.sqrt((mono[: k * block].reshape(k, block) ** 2).mean(axis=1)) if k else np.zeros(1)
    live = blocks[blocks > 10 ** (-60 / 20)]
    return round(_db(float(np.sqrt((live ** 2).mean()))) if len(live) else -120.0, 1)


def stem_levels(midi: Path, render: dict, channels: dict[str, int], workdir: Path,
                spans: list[tuple[str, float, float]] | None = None) -> dict[str, dict[str, float]]:
    """RMS (dBFS, over the time the stem is non-silent) of each instrument rendered alone,
    for the whole piece (``"whole"``) and for each of ``spans`` (name, start s, end s).

    Uses one fluidsynth pass per instrument with every other channel's notes
    removed, at the same gain as the full mix and without normalisation, so
    the numbers compare with each other. A span in which the instrument is
    silent reports -120.
    """
    import mido
    import soundfile as sf

    out = {}
    src = mido.MidiFile(str(midi))
    for name, ch in channels.items():
        m = mido.MidiFile(type=1, ticks_per_beat=src.ticks_per_beat)
        for tr in src.tracks:
            nt = mido.MidiTrack()
            pending = 0
            for msg in tr:
                if msg.type in ("note_on", "note_off") and msg.channel != ch:
                    pending += msg.time
                    continue
                nt.append(msg.copy(time=msg.time + pending))
                pending = 0
            m.tracks.append(nt)
        p = workdir / f"stem-{name}.mid"
        w = workdir / f"stem-{name}.wav"
        m.save(str(p))
        subprocess.run(["fluidsynth", "-ni", "-q", "-r", "22050", "-g", "0.5",
                        "-o", "synth.reverb.active=0", "-o", "audio.file.format=float",
                        "-F", str(w), str(Path(render["soundfont"]).expanduser()), str(p)],
                       check=True, capture_output=True)
        x, sr = sf.read(str(w), dtype="float64", always_2d=True)
        mono = x.mean(axis=1)
        block = sr // 10
        res = {"whole": _live_rms(mono, block)}
        for sec, a, b in spans or []:
            res[sec] = _live_rms(mono[int(a * sr): int(b * sr)], block)
        out[name] = res
        p.unlink()
        w.unlink()
    return out
