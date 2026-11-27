"""
transcribe_timestamps.py
========================
Like transcribe_parakeet.py, but writes WORD-LEVEL timestamps mapped to the SAME
time frame as the gaze CSV (SessionTime seconds and the wall-clock Timestamp).

For each <name>.wav it writes <name>_words.csv with columns:
    word, audio_start, audio_end, session_time, wall_time

How the mapping works
---------------------
Parakeet gives each word a time relative to the START of the .wav. The Unity
recorder writes a sidecar <name>.sync.csv with one row per recording start/resume:
    audio_offset_s, session_time, wall_time
For a word at audio time t, we take the last sync mark whose audio_offset_s <= t
and add (t - audio_offset_s) to its session_time and wall_time. This stays
correct even when the recording was paused (segments concatenated).

If the sidecar is missing, session_time / wall_time are left blank and only the
audio times are written.

Install: same as transcribe_parakeet.py (torch cu124 + nemo_toolkit[asr]).
Usage:   python transcribe_timestamps.py "C:\\...\\AudioRecording"
"""

import sys
import csv
import datetime
from pathlib import Path

MODEL = "nvidia/parakeet-tdt-0.6b-v3"
CHUNK_S = 30          # chunk length (keeps GPU memory low); word times get the chunk offset


def load_model():
    import nemo.collections.asr as nemo_asr
    print(f"Loading {MODEL} ...")
    return nemo_asr.models.ASRModel.from_pretrained(model_name=MODEL)


def words_with_times(model, wav: Path):
    """Return [(word, start_s, end_s)] in absolute audio seconds, mono 16 kHz,
    transcribed in CHUNK_S pieces with the chunk offset added back."""
    import tempfile, soundfile as sf
    data, sr = sf.read(str(wav), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    if sr != 16000:
        import librosa
        data = librosa.resample(data, orig_sr=sr, target_sr=16000); sr = 16000

    out = []
    chunk = int(CHUNK_S * sr)
    for start in range(0, len(data), chunk):
        seg = data[start:start + chunk]
        if len(seg) < int(0.2 * sr):
            continue
        offset = start / sr
        tmp = Path(tempfile.gettempdir()) / f"{wav.stem}_seg.wav"
        sf.write(str(tmp), seg, sr, subtype="PCM_16")
        try:
            try:
                res = model.transcribe([str(tmp)], timestamps=True,
                                       num_workers=0, batch_size=1)
            except TypeError:
                res = model.transcribe([str(tmp)], timestamps=True)
        finally:
            try: tmp.unlink()
            except OSError: pass
        h = res[0]
        stamp = getattr(h, "timestamp", None) or {}
        for w in stamp.get("word", []) or []:
            out.append((str(w.get("word", "")).strip(),
                        float(w.get("start", 0.0)) + offset,
                        float(w.get("end", 0.0)) + offset))
        try:
            import torch; torch.cuda.empty_cache()
        except Exception:
            pass
    return out


def load_sync(wav: Path):
    """Read <name>.sync.csv -> sorted list of (audio_offset_s, session_time, wall_dt)."""
    p = wav.with_suffix(".sync.csv")
    if not p.exists():
        return None
    marks = []
    with open(p, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                off = float(row["audio_offset_s"])
                sess = float(row["session_time"])
                wall = datetime.datetime.strptime(row["wall_time"].strip(),
                                                  "%Y-%m-%d %H:%M:%S.%f")
            except (KeyError, ValueError):
                continue
            marks.append((off, sess, wall))
    marks.sort(key=lambda m: m[0])
    return marks or None


def map_time(t, marks):
    """Map audio time t -> (session_time, wall_time_string) using the sync marks."""
    if not marks:
        return "", ""
    base = marks[0]
    for m in marks:
        if m[0] <= t:
            base = m
        else:
            break
    off, sess, wall = base
    d = t - off
    session_time = sess + d
    wall_time = (wall + datetime.timedelta(seconds=d)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    return f"{session_time:.4f}", wall_time


def main():
    if len(sys.argv) < 2:
        print("Usage: python transcribe_timestamps.py <folder_with_wavs>")
        sys.exit(1)
    folder = Path(sys.argv[1]).expanduser().resolve()
    model = load_model()

    for wav in sorted(folder.rglob("*.wav")):
        out_csv = wav.with_name(wav.stem + "_words.csv")
        if out_csv.exists():
            print(f"skip (exists): {out_csv.name}")
            continue
        print(f"-> {wav.name}")
        words = words_with_times(model, wav)
        marks = load_sync(wav)
        if marks is None:
            print(f"   [no {wav.stem}.sync.csv — session/wall columns left blank]")
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["word", "audio_start", "audio_end", "session_time", "wall_time"])
            for word, s, e in words:
                sess, wall = map_time(s, marks)
                w.writerow([word, f"{s:.3f}", f"{e:.3f}", sess, wall])
        print(f"   {out_csv.name}  ({len(words)} words)")

    print("Done.")


if __name__ == "__main__":
    main()