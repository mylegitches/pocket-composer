"""Recordings in: split into instrument stems, find which instruments play, write out the chosen ones.

1. decode()     any audio file -> 44.1 kHz stereo samples (ffmpeg).
2. separate()   Demucs htdemucs_6s splits the mix into bass, drums, vocals, guitar, piano and "other".
3. presence()   how loud each stem is and how much of the song it plays in -> which instruments are there.
4. beat_grid()  beat times from the mix, so notes can be placed in bars even when a live band drifts.
5. bass_notes() pYIN follows the bass stem's pitch; onsets split repeated notes.
6. to_project() the notes become a one-channel FL-style project, so the score builder that notates FL Studio
                projects (quantizing, key, bass written an octave up) writes the score.

Only the bass can be written out so far; the other stems are found and can be listened to.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .flp import Clip, Note, Pattern, Project
from .mapping import ChannelMap, Mapping

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".aif", ".aiff", ".wma", ".webm"}
SR = 44100
MODEL = "htdemucs_6s"
PPQ = 96
MIN_BEATS = 0.18  # shorter notes are slides and buzzes (a 16th is 0.25)
# Demucs source -> (shown name, MuseScore instrument, can be written out yet)
STEMS: dict[str, tuple[str, str, bool]] = {
    "bass": ("Bass", "electric-bass", True),
    "drums": ("Drums", "drumset", False),
    "vocals": ("Vocals / lead", "voice", False),
    "guitar": ("Guitar", "electric-guitar", False),
    "piano": ("Piano / keys", "piano", False),
    "other": ("Everything else (horns, strings, synths…)", "", False),
}
TRANSCRIBABLE = [s for s, (_n, _i, ok) in STEMS.items() if ok]
ANALYSIS = "audio.json"  # in the work folder: stems found, tempo
_model_lock = threading.Lock()
_model = None


# ---------------------------------------------------------------- reading audio

def ffmpeg() -> str:
    exe = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if not exe:
        raise RuntimeError("ffmpeg is not installed on this server")
    return exe


def decode(path: Path, sr: int = SR, channels: int = 2) -> np.ndarray:
    """-> float32 array (channels, samples)."""
    r = subprocess.run([ffmpeg(), "-v", "error", "-nostdin", "-i", str(path), "-f", "f32le", "-ac", str(channels),
                        "-ar", str(sr), "-"], capture_output=True, timeout=600)
    if r.returncode != 0 or not r.stdout:
        raise ValueError((r.stderr.decode(errors="ignore").strip().splitlines() or ["not an audio file"])[-1])
    a = np.frombuffer(r.stdout, dtype=np.float32)
    return a[: len(a) // channels * channels].reshape(-1, channels).T.copy()


def duration(path: Path) -> float:
    """Seconds of audio, or raises ValueError if ffmpeg can't read it."""
    return decode(path, sr=8000, channels=1).shape[1] / 8000


def write_mp3(samples: np.ndarray, sr: int, out: Path) -> None:
    """Mono 128 kbit/s preview of a stem."""
    mono = samples.mean(axis=0) if samples.ndim == 2 else samples
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([ffmpeg(), "-v", "error", "-nostdin", "-y", "-f", "f32le", "-ac", "1", "-ar", str(sr), "-i", "-",
                        "-b:a", "128k", str(out)], input=mono.astype(np.float32).tobytes(), capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg could not write " + out.name)


# ---------------------------------------------------------------- separating

def _get_model():
    global _model
    with _model_lock:
        if _model is None:
            import torch
            from demucs.pretrained import get_model

            torch.set_num_threads(max(1, os.cpu_count() or 1))
            _model = get_model(MODEL)
            _model.eval()
        return _model


def separate(mix: np.ndarray, log=print, progress=lambda f: None, chunk_s: float = 30.0) -> dict[str, np.ndarray]:
    """Mix (2, n) at 44.1 kHz -> {stem: (2, n)}. Done in overlapping chunks so progress can be shown."""
    import torch
    from demucs.apply import apply_model

    model = _get_model()
    n = mix.shape[1]
    ref = mix.mean(axis=0)
    mean, std = float(ref.mean()), float(ref.std()) or 1.0
    wav = torch.from_numpy((mix - mean) / std)
    hop, fade = int(chunk_s * SR), int(2 * SR)
    out = np.zeros((len(model.sources), 2, n), dtype=np.float32)
    weight = np.zeros(n, dtype=np.float32)
    starts = list(range(0, max(1, n - fade), hop)) or [0]
    for i, a in enumerate(starts):
        b = min(n, a + hop + fade)
        with torch.no_grad():
            part = apply_model(model, wav[None, :, a:b], device="cpu", split=True, overlap=0.25, progress=False,
                               num_workers=0)[0].numpy()
        w = np.ones(b - a, dtype=np.float32)
        if a > 0:
            w[:fade] = np.linspace(0, 1, fade, dtype=np.float32)[: b - a]
        if b < n:
            w[-fade:] = np.minimum(w[-fade:], np.linspace(1, 0, fade, dtype=np.float32))
        out[:, :, a:b] += part * w
        weight[a:b] += w
        progress((i + 1) / len(starts))
        log(f"Separating instruments: {min(b, n) / SR:.0f} of {n / SR:.0f} s")
    out /= np.maximum(weight, 1e-6)
    out = out * std + mean
    return {name: out[k] for k, name in enumerate(model.sources)}


def _frame_rms(x: np.ndarray, frame: int) -> np.ndarray:
    m = x.mean(axis=0) if x.ndim == 2 else x
    k = len(m) // frame
    if k == 0:
        return np.zeros(1)
    return np.sqrt((m[: k * frame].reshape(k, frame) ** 2).mean(axis=1))


def presence(stems: dict[str, np.ndarray], mix: np.ndarray) -> list[dict]:
    """How much each stem is there: level against the mix, and the share of the song it plays in."""
    frame = SR // 2
    mix_rms = _frame_rms(mix, frame)
    loud = mix_rms > max(1e-4, mix_rms.max() * 0.05)  # ignore silence at the ends
    total = float(np.sqrt((mix_rms[loud] ** 2).mean())) if loud.any() else 1e-9
    rows = []
    for stem, (label, ins, ok) in STEMS.items():
        if stem not in stems:
            continue
        r = _frame_rms(stems[stem], frame)[: len(mix_rms)]
        lv = float(np.sqrt((r[loud] ** 2).mean())) if loud.any() else 0.0
        level_db = 20 * np.log10(max(lv, 1e-9) / max(total, 1e-9))
        playing = float(((r > mix_rms * 0.12) & loud).sum() / max(1, loud.sum()))
        present = playing >= 0.12 and level_db > -26
        rows.append({"stem": stem, "name": label, "instrument": ins, "transcribable": ok,
                     "level_db": round(level_db, 1), "playing": round(playing, 2), "present": bool(present)})
    return rows


# ---------------------------------------------------------------- timing

def beat_grid(mix: np.ndarray, sr: int = SR) -> tuple[float, np.ndarray]:
    """-> (tempo in BPM, beat times in seconds)."""
    import librosa

    y = librosa.resample(mix.mean(axis=0), orig_sr=sr, target_sr=22050)
    tempo, beats = librosa.beat.beat_track(y=y, sr=22050, hop_length=512, units="time")
    beats = np.asarray(beats, dtype=float)
    if len(beats) < 4:
        bpm = float(np.atleast_1d(tempo)[0]) or 120.0
        beats = np.arange(0, len(y) / 22050 + 60 / bpm, 60 / bpm)
    bpm = 60.0 / float(np.median(np.diff(beats)))
    return round(bpm, 1), beats


def beat_position(times: np.ndarray, beats: np.ndarray) -> np.ndarray:
    """Seconds -> beats, following the tracked beats (and their average spacing past either end)."""
    idx = np.arange(len(beats), dtype=float)
    period = float(np.median(np.diff(beats)))
    pos = np.interp(times, beats, idx)
    pos = np.where(times < beats[0], (times - beats[0]) / period, pos)
    return np.where(times > beats[-1], idx[-1] + (times - beats[-1]) / period, pos)


def settle_tempo(beats: np.ndarray, onsets: np.ndarray) -> np.ndarray:
    """Beat trackers often lock onto double time (a march at 162 instead of 81). When the tempo is fast and the
    bass moves only every other beat, keep every other beat: the one more notes land on."""
    if len(beats) < 8 or len(onsets) < 8:
        return beats
    bpm = 60.0 / float(np.median(np.diff(beats)))
    gaps = np.diff(beat_position(onsets, beats))
    if bpm < 140 or float(np.median(gaps[gaps > 0.3])) < 1.7:
        return beats
    pos = beat_position(onsets, beats)
    on_beat = np.abs(pos - np.round(pos)) < 0.2
    odd = int(((np.round(pos[on_beat]) % 2) == 1).sum() > ((np.round(pos[on_beat]) % 2) == 0).sum())
    return beats[odd::2]


# ---------------------------------------------------------------- following the bass

def bass_onsets(stem: np.ndarray, sr: int = SR) -> np.ndarray:
    """Seconds where bass notes start (quick: no pitch tracking)."""
    import librosa

    y = librosa.resample(stem.mean(axis=0) if stem.ndim == 2 else stem, orig_sr=sr, target_sr=11025)
    return librosa.onset.onset_detect(y=y, sr=11025, hop_length=128, backtrack=True, units="time", delta=0.08)


@dataclass
class AudioNote:
    start: float  # seconds
    end: float
    key: int  # MIDI note
    velocity: int


def bass_notes(stem: np.ndarray, sr: int = SR, log=print) -> list[AudioNote]:
    """Single-line notes from a bass stem: pYIN pitch, split where the pitch changes or a new note is plucked."""
    import librosa
    from scipy.ndimage import median_filter

    tsr, hop = 11025, 128  # bass needs nothing above 5 kHz; 11.6 ms frames
    y = librosa.resample(stem.mean(axis=0) if stem.ndim == 2 else stem, orig_sr=sr, target_sr=tsr)
    log("Following the bass line's pitch…")
    f0, voiced, prob = librosa.pyin(y, fmin=librosa.note_to_hz("A0"), fmax=librosa.note_to_hz("D5"), sr=tsr,
                                    frame_length=1024, hop_length=hop, fill_na=np.nan)
    rms = librosa.feature.rms(y=y, frame_length=1024, hop_length=hop)[0][: len(f0)]
    floor = max(1e-4, float(np.percentile(rms, 95)) * 0.06)
    on = voiced & (prob > 0.2) & (rms > floor) & np.isfinite(f0)
    midi = np.where(on, np.round(librosa.hz_to_midi(np.where(on, f0, 440.0))), -1).astype(int)
    midi = median_filter(midi, size=5, mode="nearest")  # drop one-frame wobbles and octave slips
    onsets = set(librosa.onset.onset_detect(y=y, sr=tsr, hop_length=hop, backtrack=True, units="frames",
                                            delta=0.08).tolist())
    t = lambda f: f * hop / tsr  # noqa: E731
    notes: list[AudioNote] = []
    cur, start, peak = -1, 0, 0.0

    def close(end_f: int) -> None:
        if cur >= 0 and t(end_f) - t(start) >= 0.06:
            notes.append(AudioNote(t(start), t(end_f), int(cur), 0))
            notes[-1].velocity = peak  # type: ignore[assignment]

    for f in range(len(midi)):
        m = midi[f]
        if m != cur:
            # a pitch change only counts once it holds for 3 frames (35 ms)
            if m >= 0 and cur >= 0 and not (midi[f:f + 3] == m).all():
                continue
            close(f)
            cur, start, peak = m, f, float(rms[f])
        elif m >= 0 and f in onsets and f - start >= 4:
            close(f)  # the same note plucked again
            start, peak = f, float(rms[f])
        elif m >= 0:
            peak = max(peak, float(rms[f]))
    close(len(midi))
    top = max((n.velocity for n in notes), default=1.0) or 1.0
    for n in notes:
        n.velocity = int(np.clip(40 + 87 * (float(n.velocity) / top), 1, 127))
    return notes


# ---------------------------------------------------------------- into a score

def to_project(notes_by_stem: dict[str, list[AudioNote]], beats: np.ndarray, bpm: float, title: str,
               beats_per_bar: int = 4) -> tuple[Project, Mapping]:
    """A stand-in FL project: one channel per written-out stem, notes placed on the tracked beats."""
    all_on = np.array([n.start for ns in notes_by_stem.values() for n in ns]) if notes_by_stem else np.array([])
    if not len(all_on):
        raise RuntimeError("No notes were found in the chosen instrument(s).")
    # Which beat is beat 1: bass lines lean on the downbeat, so take the phase with the most (and loudest) notes.
    first = notes_by_stem.get("bass") or next(iter(notes_by_stem.values()))
    pos = beat_position(np.array([n.start for n in first]), beats)
    vel = np.array([n.velocity for n in first], dtype=float)
    near = np.abs(pos - np.round(pos)) < 0.15
    score = [float((vel * near * ((np.round(pos) % beats_per_bar) == p)).sum()) for p in range(beats_per_bar)]
    phase = int(np.argmax(score))
    lowest = float(beat_position(all_on, beats).min())
    # Beat `phase` (plus whole bars) lands on tick 0; anything earlier is a pickup in an extra first bar.
    shift = phase - beats_per_bar * int(np.ceil((phase - lowest) / beats_per_bar))

    proj = Project(path=Path(f"{title}.flp"), version="audio", ppq=PPQ, tempo=bpm, time_sig=(beats_per_bar, 4))
    m = Mapping(title=title)
    end = 0
    for ch, (stem, ns) in enumerate(notes_by_stem.items()):
        label, ins, _ok = STEMS[stem]
        on = beat_position(np.array([n.start for n in ns]), beats) - shift
        off = beat_position(np.array([n.end for n in ns]), beats) - shift
        pat = Pattern(id=ch + 1, name=label)
        # Played notes wobble around the beat: snap to 16ths (no stray triplets), one note per 16th.
        kept: dict[int, list] = {}
        for n, a, b in zip(ns, on, off):
            if b - a < MIN_BEATS:
                continue  # a slide or a fret buzz, not a note
            s16, e16 = int(round(a * 4)), int(round(b * 4))
            if s16 not in kept or n.velocity > kept[s16][2]:
                kept[s16] = [s16, max(e16, s16 + 1), n.velocity, n.key]
        line = [kept[k] for k in sorted(kept)]
        # Detached playing reads better written full length: a note lasts until the next one when the gap is short.
        for cur, nxt in zip(line, line[1:]):
            cur[1] = min(cur[1], nxt[0])
            if nxt[0] - cur[1] <= 2:
                cur[1] = nxt[0]
        for s16, e16, vel, key in line:
            pat.notes.append(Note(channel=ch, pos=max(0, s16 * PPQ // 4), length=(e16 - s16) * PPQ // 4,
                                  key=key, velocity=vel))
        end = max(end, max((x.pos + x.length for x in pat.notes), default=0))
        proj.channels[ch] = label.split(" ")[0]
        proj.patterns[pat.id] = pat
        m.channels[ch] = ChannelMap(channel=ch, instrument=ins, part=label.split(" ")[0])
    bar = PPQ * beats_per_bar
    end = -(-end // bar) * bar
    for pid in proj.patterns:
        proj.clips.append(Clip(pos=0, length=end, track=pid - 1, pattern=pid))
    return proj, m


# ---------------------------------------------------------------- the steps a job runs

def analysis(work: Path) -> dict | None:
    f = work / ANALYSIS
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stem_file(work: Path, stem: str) -> Path:
    return work / "stems" / f"{stem}.npy"


def analyze(src: Path, work: Path, preview_dir: Path, log=print, progress=lambda f: None) -> dict:
    """Separate the recording, save the stems (and mp3 previews), and note which instruments play."""
    log(f"Reading {src.name}…")
    mix = decode(src)
    secs = mix.shape[1] / SR
    log(f"{secs / 60:.1f} minutes of audio. Separating the instruments (the slow part)…")
    progress(0.02)
    stems = separate(mix, log, lambda f: progress(0.02 + 0.8 * f))
    (work / "stems").mkdir(parents=True, exist_ok=True)
    for name, a in stems.items():
        np.save(stem_file(work, name), a.astype(np.float16))  # half the size; plenty for pitch tracking
    log("Finding the beat…")
    bpm, beats = beat_grid(mix)
    if "bass" in stems:  # double time? the bass usually says (see settle_tempo)
        settled = settle_tempo(beats, bass_onsets(stems["bass"]))
        if len(settled) != len(beats):
            beats, bpm = settled, round(60.0 / float(np.median(np.diff(settled))))
    progress(0.88)
    found = presence(stems, mix)
    for row in found:
        if row["present"]:
            write_mp3(stems[row["stem"]], SR, preview_dir / f"{row['stem']}.mp3")
    progress(0.97)
    info = {"model": MODEL, "seconds": round(secs, 1), "tempo": bpm, "beats": [round(b, 4) for b in beats.tolist()],
            "stems": found}
    (work / ANALYSIS).write_text(json.dumps(info), encoding="utf-8")
    heard = [r["name"] for r in found if r["present"]]
    log(f"Heard: {', '.join(heard) or 'nothing clear'} · about {bpm:.0f} BPM.")
    return info


def transcribe(info: dict, work: Path, stems: list[str], title: str, log=print) -> tuple[Project, Mapping]:
    beats = np.array(info["beats"], dtype=float)
    heard = {r["stem"]: r for r in info.get("stems", [])}
    by_stem = {}
    for stem in stems:
        if stem not in TRANSCRIBABLE:
            raise RuntimeError(f"{STEMS[stem][0]} can't be written out yet; only the bass can.")
        if stem in heard and not heard[stem]["present"]:
            others = [r["name"] for r in heard.values() if r["present"]]
            raise RuntimeError(f"No {STEMS[stem][0].lower()} was heard in this recording"
                               + (f" (only {', '.join(others).lower()})" if others else "")
                               + ". Open the piece to listen to what was found.")
        a = np.load(stem_file(work, stem)).astype(np.float32)
        by_stem[stem] = bass_notes(a, SR, log)
        log(f"{STEMS[stem][0]}: {len(by_stem[stem])} notes.")
        if len(by_stem[stem]) < 8:
            raise RuntimeError(f"Only {len(by_stem[stem])} {STEMS[stem][0].lower()} notes could be followed: "
                               "too few for a score. Open the piece to listen to what was found.")
    if "bass" in by_stem:
        settled = settle_tempo(beats, np.array([n.start for n in by_stem["bass"]]))
        if len(settled) != len(beats):
            log(f"The beat was double time: writing it at about {info['tempo'] / 2:.0f} BPM.")
            beats = settled
    bpm = round(60.0 / float(np.median(np.diff(beats))))
    return to_project(by_stem, beats, bpm, title)
