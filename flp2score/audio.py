"""Recordings in: split into instrument stems, find which instruments play, write out the chosen ones.

1. decode()     any audio file -> 44.1 kHz stereo samples (ffmpeg).
2. separate()   Demucs htdemucs_6s splits the mix into bass, drums, vocals, guitar, piano and "other".
3. presence()   how loud each stem is and how much of the song it plays in -> which instruments are there.
4. beat_grid()  beat times from the mix, so notes can be placed in bars even when a live band drifts.
5. Notes, by the kind of part:
   line_notes()  single lines (bass, vocals, a lead): pYIN follows the pitch; onsets split repeated notes.
   chord_notes() chords and several lines at once (guitar, piano, horns, strings): Spotify's Basic Pitch.
   drum_hits()   drums: onsets in the low, middle and high bands become kick, snare and hi-hat.
6. to_project() the notes become an FL-style project with one channel per instrument, so the score builder that
                notates FL Studio projects (quantizing, key, bass written an octave up, drum staves) writes the score.

Notes are saved per instrument in the work folder, so changing instruments or part names doesn't redo them.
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
# Demucs source -> (shown name, MuseScore instrument, how it's written out by default)
STEMS: dict[str, tuple[str, str, str]] = {
    "bass": ("Bass", "electric-bass", "line"),
    "drums": ("Drums", "drumset", "drums"),
    "vocals": ("Vocals / lead", "voice", "line"),
    "guitar": ("Guitar", "electric-guitar", "chords"),
    "piano": ("Piano / keys", "piano", "chords"),
    "other": ("Everything else (horns, strings, synths…)", "strings", "auto"),
}
TRANSCRIBABLE = list(STEMS)
# Single line or chords: "auto" writes chords, then keeps only the top line if there are hardly any chords.
STYLES = {"auto": "Auto", "line": "Single line", "chords": "Chords"}
FIXED_STYLE = {"bass": "line", "drums": "drums"}
# MIDI range each stem's notes may fall in (anything outside is bleed from another instrument)
RANGE = {"bass": (21, 74), "vocals": (40, 84), "guitar": (40, 88), "piano": (21, 108), "other": (36, 100)}
PART_NAME = {"bass": "Bass", "drums": "Drums", "vocals": "Voice", "guitar": "Guitar", "piano": "Piano",
             "other": "Strings"}
NOTES_DIR = "notes"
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
    for stem, (label, ins, _style) in STEMS.items():
        if stem not in stems:
            continue
        r = _frame_rms(stems[stem], frame)[: len(mix_rms)]
        lv = float(np.sqrt((r[loud] ** 2).mean())) if loud.any() else 0.0
        level_db = 20 * np.log10(max(lv, 1e-9) / max(total, 1e-9))
        playing = float(((r > mix_rms * 0.12) & loud).sum() / max(1, loud.sum()))
        present = playing >= 0.12 and level_db > -26
        rows.append({"stem": stem, "name": label, "instrument": ins, "transcribable": True,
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


# ---------------------------------------------------------------- notes

def _mono(stem: np.ndarray) -> np.ndarray:
    return stem.mean(axis=0) if stem.ndim == 2 else stem


def bass_onsets(stem: np.ndarray, sr: int = SR) -> np.ndarray:
    """Seconds where bass notes start (quick: no pitch tracking)."""
    import librosa

    y = librosa.resample(_mono(stem), orig_sr=sr, target_sr=11025)
    return librosa.onset.onset_detect(y=y, sr=11025, hop_length=128, backtrack=True, units="time", delta=0.08)


@dataclass
class AudioNote:
    start: float  # seconds
    end: float
    key: int  # MIDI note (a General MIDI drum sound for drums)
    velocity: int


def line_notes(stem: np.ndarray, lo: int = 21, hi: int = 74, sr: int = SR, log=print,
               label: str = "the line") -> list[AudioNote]:
    """One note at a time: pYIN pitch, split where the pitch changes or a new note is played."""
    import librosa
    from scipy.ndimage import median_filter

    # pYIN needs a few periods of the lowest note per frame; high lines can use a faster rate.
    tsr, hop, frame = (11025, 128, 1024) if lo < 40 else (22050, 256, 2048)
    y = librosa.resample(_mono(stem), orig_sr=sr, target_sr=tsr)
    log(f"Following {label}'s pitch…")
    f0, voiced, prob = librosa.pyin(y, fmin=librosa.midi_to_hz(lo), fmax=librosa.midi_to_hz(hi), sr=tsr,
                                    frame_length=frame, hop_length=hop, fill_na=np.nan)
    rms = librosa.feature.rms(y=y, frame_length=frame, hop_length=hop)[0][: len(f0)]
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
            # a pitch change only counts once it holds for 3 frames
            if m >= 0 and cur >= 0 and not (midi[f:f + 3] == m).all():
                continue
            close(f)
            cur, start, peak = m, f, float(rms[f])
        elif m >= 0 and f in onsets and f - start >= 4:
            close(f)  # the same note played again
            start, peak = f, float(rms[f])
        elif m >= 0:
            peak = max(peak, float(rms[f]))
    close(len(midi))
    top = max((n.velocity for n in notes), default=1.0) or 1.0
    for n in notes:
        n.velocity = int(np.clip(40 + 87 * (float(n.velocity) / top), 1, 127))
    return notes


def bass_notes(stem: np.ndarray, sr: int = SR, log=print) -> list[AudioNote]:
    return line_notes(stem, *RANGE["bass"], sr=sr, log=log, label="the bass line")


_bp_lock = threading.Lock()
_bp_model = None


def chord_notes(stem: np.ndarray, lo: int = 21, hi: int = 108, sr: int = SR, log=print,
                label: str = "the part") -> list[AudioNote]:
    """Several notes at once, with Basic Pitch (Spotify's note transcription model, run with ONNX Runtime)."""
    import tempfile

    import librosa
    import soundfile as sf
    from basic_pitch import ICASSP_2022_MODEL_PATH
    from basic_pitch.inference import Model, predict

    global _bp_model
    with _bp_lock:
        if _bp_model is None:
            _bp_model = Model(ICASSP_2022_MODEL_PATH)
    log(f"Writing out {label} (notes and chords)…")
    y = librosa.resample(_mono(stem), orig_sr=sr, target_sr=22050)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "stem.wav"
        sf.write(wav, y, 22050)
        _out, _midi, events = predict(wav, _bp_model, onset_threshold=0.5, frame_threshold=0.3,
                                      minimum_note_length=80, minimum_frequency=float(librosa.midi_to_hz(lo)),
                                      maximum_frequency=float(librosa.midi_to_hz(hi)), melodia_trick=True)
    notes = [AudioNote(float(a), float(b), int(k), int(np.clip(30 + 97 * float(amp), 1, 127)))
             for a, b, k, amp, *_ in events if lo <= int(k) <= hi]
    return sorted(notes, key=lambda n: (n.start, n.key))


def polyphony(notes: list[AudioNote]) -> float:
    """Share of the sounding time when more than one note sounds."""
    if not notes:
        return 0.0
    ev = sorted([(n.start, 1) for n in notes] + [(n.end, -1) for n in notes])
    depth, last, multi, total = 0, ev[0][0], 0.0, 0.0
    for t, d in ev:
        if depth >= 1:
            total += t - last
        if depth >= 2:
            multi += t - last
        depth, last = depth + d, t
    return multi / total if total else 0.0


def top_line(notes: list[AudioNote]) -> list[AudioNote]:
    """The highest note at each moment: a melody from chords (a note under a higher one is dropped or cut)."""
    out: list[AudioNote] = []
    for n in sorted(notes, key=lambda n: (n.start, -n.key)):
        if out and n.start < out[-1].end - 0.03:
            if n.key <= out[-1].key:
                continue
            out[-1].end = n.start
            if out[-1].end - out[-1].start < 0.06:
                out.pop()
        out.append(AudioNote(n.start, n.end, n.key, n.velocity))
    return out


def drop_bleed(notes: list[AudioNote], bass: list[AudioNote]) -> list[AudioNote]:
    """Separation leaves a little bass in the other stems: drop quiet notes that copy a bass note."""
    if not bass:
        return notes
    starts = np.array([b.start for b in bass])
    keep = []
    for n in notes:
        i = int(np.searchsorted(starts, n.start))
        # the same note, or (low down, where the model slips octaves) the same note an octave or two away
        same = (lambda b: b.key == n.key) if n.key >= 52 else (lambda b: (b.key - n.key) % 12 == 0)
        near = [b for b in bass[max(0, i - 4): i + 4] if same(b)
                and min(b.end, n.end) - max(b.start, n.start) > 0.4 * (n.end - n.start)]
        if not (near and n.velocity < 100):
            keep.append(n)
    return keep


# General MIDI drum sounds for the three bands
KICK, SNARE, HIHAT = 36, 38, 42


def drum_hits(stem: np.ndarray, sr: int = SR, log=print) -> list[AudioNote]:
    """Kick, snare and hi-hat hits: onsets in the low, middle and high bands of the drum stem."""
    import librosa

    log("Finding the drum hits…")
    tsr, hop = 22050, 256
    y = librosa.resample(_mono(stem), orig_sr=sr, target_sr=tsr)
    S = np.abs(librosa.stft(y, n_fft=1024, hop_length=hop))
    freqs = librosa.fft_frequencies(sr=tsr, n_fft=1024)
    logS = librosa.amplitude_to_db(S, ref=np.max)
    bands = {KICK: (30, 150), SNARE: (180, 4000), HIHAT: (6000, 11000)}
    envs = {}
    for gm, (a, b) in bands.items():
        rows = (freqs >= a) & (freqs < b)
        env = librosa.onset.onset_strength(S=logS[rows], sr=tsr, hop_length=hop)
        envs[gm] = env / (np.percentile(env, 99.5) or 1.0)
    hits: list[AudioNote] = []
    kick_frames: set[int] = set()
    for gm in (KICK, SNARE, HIHAT):
        env = envs[gm]
        frames = librosa.onset.onset_detect(onset_envelope=env, sr=tsr, hop_length=hop, units="frames",
                                            delta={KICK: 0.25, SNARE: 0.3, HIHAT: 0.2}[gm], wait=4)
        for f in frames:
            strength = float(env[f])
            if gm == SNARE and any(abs(f - k) <= 2 for k in kick_frames) and strength < 0.6:
                continue  # a kick's attack reaching into the middle band, not a snare
            if gm == KICK:
                kick_frames.add(int(f))
            t = f * hop / tsr
            hits.append(AudioNote(t, t + 0.1, gm, int(np.clip(40 + 87 * min(strength, 1.0), 1, 127))))
    return sorted(hits, key=lambda n: (n.start, n.key))


# ---------------------------------------------------------------- into a score

def channel_of(stem: str) -> int:
    return list(STEMS).index(stem)


def default_mapping(title: str, resolved: dict[str, str]) -> Mapping:
    """MuseScore instrument and part name for each written-out stem; the Review step can change them."""
    m = Mapping(title=title)
    for stem, style in resolved.items():
        ins = STEMS[stem][1]
        part = PART_NAME[stem]
        if stem == "other" and style == "line":
            ins, part = "violin", "Violin"
        m.channels[channel_of(stem)] = ChannelMap(channel=channel_of(stem), instrument=ins, part=part,
                                                  drum_sound="keys" if stem == "drums" else "auto")
    return m


def _place(ns: list[AudioNote], beats: np.ndarray, shift: float, style: str) -> list[list[int]]:
    """Notes -> [start16, end16, velocity, key], snapped to 16ths on the tracked beats."""
    if not ns:
        return []
    on = beat_position(np.array([n.start for n in ns]), beats) - shift
    off = beat_position(np.array([n.end for n in ns]), beats) - shift
    if style == "drums":
        hits: dict[tuple[int, int], list[int]] = {}
        for n, a in zip(ns, on):
            s16 = int(round(a * 4))
            if (s16, n.key) not in hits or n.velocity > hits[(s16, n.key)][2]:
                hits[(s16, n.key)] = [s16, s16 + 1, n.velocity, n.key]
        return sorted(hits.values())
    if style == "line":
        # Played notes wobble around the beat: snap to 16ths (no stray triplets), one note per 16th.
        kept: dict[int, list[int]] = {}
        for n, a, b in zip(ns, on, off):
            if b - a < MIN_BEATS:
                continue  # a slide or a buzz, not a note
            s16, e16 = int(round(a * 4)), int(round(b * 4))
            if s16 not in kept or n.velocity > kept[s16][2]:
                kept[s16] = [s16, max(e16, s16 + 1), n.velocity, n.key]
        line = [kept[k] for k in sorted(kept)]
        # Detached playing reads better written full length: a note lasts until the next one when the gap is short.
        for cur, nxt in zip(line, line[1:]):
            cur[1] = min(cur[1], nxt[0])
            if nxt[0] - cur[1] <= 2:
                cur[1] = nxt[0]
        return line
    # chords: one note per pitch per 16th; chord notes end together at the next chord when the gap is short
    kept2: dict[tuple[int, int], list[int]] = {}
    for n, a, b in zip(ns, on, off):
        if b - a < MIN_BEATS:
            continue
        s16, e16 = int(round(a * 4)), int(round(b * 4))
        k = (s16, n.key)
        if k in kept2:
            kept2[k][1] = max(kept2[k][1], e16)
            kept2[k][2] = max(kept2[k][2], n.velocity)
        else:
            kept2[k] = [s16, max(e16, s16 + 1), n.velocity, n.key]
    notes = sorted(kept2.values())
    starts = sorted({x[0] for x in notes})
    by_key: dict[int, list[int]] = {}
    for x in notes:
        by_key.setdefault(x[3], []).append(x[0])
    import bisect
    for x in notes:
        same = by_key[x[3]]
        j = bisect.bisect_right(same, x[0])
        if j < len(same):
            x[1] = min(x[1], same[j])  # never overlaps its own next note
        i = bisect.bisect_right(starts, x[0])
        if i < len(starts) and 0 < starts[i] - x[1] <= 1:
            x[1] = starts[i]  # close a one-16th gap before the next chord
        x[1] = max(x[1], x[0] + 1)
    return notes


def to_project(parts: dict[str, tuple[str, list[AudioNote]]], beats: np.ndarray, bpm: float, title: str,
               beats_per_bar: int = 4) -> Project:
    """A stand-in FL project: one channel per written-out stem, notes placed on the tracked beats.
    parts: stem -> (style it was written out as, notes)."""
    all_on = np.array([n.start for _s, ns in parts.values() for n in ns])
    if not len(all_on):
        raise RuntimeError("No notes were found in the chosen instrument(s).")
    # Which beat is beat 1: bass lines and kick drums lean on the downbeat, so take the phase with the most
    # (and loudest) of their notes.
    if "bass" in parts and parts["bass"][1]:
        first = parts["bass"][1]
    elif "drums" in parts and any(n.key == KICK for n in parts["drums"][1]):
        first = [n for n in parts["drums"][1] if n.key == KICK]
    else:
        first = max((ns for _s, ns in parts.values()), key=len)
    pos = beat_position(np.array([n.start for n in first]), beats)
    vel = np.array([n.velocity for n in first], dtype=float)
    near = np.abs(pos - np.round(pos)) < 0.15
    score = [float((vel * near * ((np.round(pos) % beats_per_bar) == p)).sum()) for p in range(beats_per_bar)]
    phase = int(np.argmax(score))
    lowest = float(beat_position(all_on, beats).min())
    # Beat `phase` (plus whole bars) lands on tick 0; anything earlier is a pickup in an extra first bar.
    shift = phase - beats_per_bar * int(np.ceil((phase - lowest) / beats_per_bar))

    proj = Project(path=Path(f"{title}.flp"), version="audio", ppq=PPQ, tempo=bpm, time_sig=(beats_per_bar, 4))
    end = 0
    for stem, (style, ns) in parts.items():
        ch = channel_of(stem)
        pat = Pattern(id=ch + 1, name=STEMS[stem][0])
        for s16, e16, v, key in _place(ns, beats, shift, style):
            pat.notes.append(Note(channel=ch, pos=max(0, s16 * PPQ // 4), length=(e16 - s16) * PPQ // 4,
                                  key=key, velocity=v))
        end = max(end, max((x.pos + x.length for x in pat.notes), default=0))
        proj.channels[ch] = PART_NAME[stem]
        proj.patterns[pat.id] = pat
    bar = PPQ * beats_per_bar
    end = -(-end // bar) * bar
    for pid in proj.patterns:
        proj.clips.append(Clip(pos=0, length=end, track=pid - 1, pattern=pid))
    return proj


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


def notes_file(work: Path, stem: str) -> Path:
    return work / NOTES_DIR / f"{stem}.json"


def saved_notes(work: Path, stem: str) -> dict | None:
    """{"style": asked for, "as": written out as, "notes": [[start, end, key, velocity], ...]} or None."""
    try:
        return json.loads(notes_file(work, stem).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def style_for(stem: str, asked: str | None) -> str:
    return FIXED_STYLE.get(stem) or (asked if asked in STYLES else STEMS[stem][2])


def stem_notes(work: Path, stem: str, style: str, log=print, bass: list[AudioNote] | None = None
               ) -> tuple[str, list[AudioNote]]:
    """Write out one stem (or reuse what was written last time with the same style) -> (written as, notes)."""
    style = style_for(stem, style)
    old = saved_notes(work, stem)
    if old and old.get("style") == style:
        return old["as"], [AudioNote(*x) for x in old["notes"]]
    a = np.load(stem_file(work, stem)).astype(np.float32)
    label = {"other": "other instruments"}.get(stem, PART_NAME[stem].lower())
    lo, hi = RANGE.get(stem, (21, 108))
    if style == "drums":
        written, notes = "drums", drum_hits(a, SR, log)
    elif style == "line" and stem == "bass":
        written, notes = "line", bass_notes(a, SR, log)
    elif style == "line":
        written, notes = "line", line_notes(a, lo, hi, SR, log, label=f"the {label}")
    else:
        notes = drop_bleed(chord_notes(a, lo, hi, SR, log, label=f"the {label}"), bass or [])
        written = "chords"
        if style == "auto" and polyphony(notes) < 0.15:
            written, notes = "line", top_line(notes)  # hardly any chords: a melody reads better
    f = notes_file(work, stem)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"style": style, "as": written,
                             "notes": [[round(n.start, 4), round(n.end, 4), n.key, n.velocity] for n in notes]}),
                 encoding="utf-8")
    return written, notes


def transcribe(info: dict, work: Path, stems: list[str], styles: dict[str, str] | None = None, log=print,
               progress=lambda f: None) -> dict[str, tuple[str, list[AudioNote]]]:
    """Write out the chosen stems -> {stem: (written as, notes)}. Stems with (almost) nothing in them are left out."""
    styles = styles or {}
    heard = {r["stem"]: r for r in info.get("stems", [])}
    stems = [s for s in STEMS if s in stems]  # score order
    bass: list[AudioNote] = []
    if any(style_for(s, styles.get(s)) != "line" and s not in ("bass", "drums") for s in stems) and \
            heard.get("bass", {}).get("present"):
        bass = stem_notes(work, "bass", "line", log)[1]  # to clean bass bleed out of the other stems
    parts: dict[str, tuple[str, list[AudioNote]]] = {}
    skipped = []
    for i, stem in enumerate(stems):
        name = STEMS[stem][0].split(" (")[0]
        if stem in heard and not heard[stem]["present"]:
            skipped.append(f"{name} (not heard in this recording)")
            continue
        written, notes = stem_notes(work, stem, styles.get(stem, ""), log, bass)
        log(f"{name}: {len(notes)} {'hits' if written == 'drums' else 'notes'}"
            + (" (written as a single line)" if written == "line" and stem not in ("bass", "vocals") else "") + ".")
        if len(notes) < 8:
            skipped.append(f"{name} (only {len(notes)} notes)")
            continue
        parts[stem] = (written, notes)
        progress((i + 1) / len(stems))
    if skipped:
        log("Left out: " + ", ".join(skipped) + ".")
    if not parts:
        others = [r["name"] for r in heard.values() if r["present"]]
        raise RuntimeError("Nothing to write out: " + "; ".join(skipped)
                           + (f". This recording has: {', '.join(others).lower()}." if others else ".")
                           + " Open the piece to listen to what was found.")
    return parts


def score_project(info: dict, work: Path, stems: list[str], styles: dict[str, str] | None, title: str,
                  log=print, progress=lambda f: None) -> tuple[Project, Mapping]:
    """Write out the stems and lay them out on the beat -> (project, default instruments)."""
    parts = transcribe(info, work, stems, styles, log, progress)
    beats = np.array(info["beats"], dtype=float)
    if "bass" in parts:
        settled = settle_tempo(beats, np.array([n.start for n in parts["bass"][1]]))
        if len(settled) != len(beats):
            log(f"The beat was double time: writing it at about {info['tempo'] / 2:.0f} BPM.")
            beats = settled
    bpm = round(60.0 / float(np.median(np.diff(beats))))
    proj = to_project(parts, beats, bpm, title)
    return proj, default_mapping(title, {s: w for s, (w, _n) in parts.items()})
