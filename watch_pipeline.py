"""
watch_pipeline.py   (LLM detector — qwen3.6:latest via Ollama)
=====================================================
Runs the transcription + lesion extraction LIVE: it watches the AudioRecording
folder and, as soon as an image's .wav is finalised (which happens when the
participant enters the annotation phase of that image), it:

    1. transcribes it with word-level timestamps  -> <name>_words.csv
    2. maps the times to the gaze frame via <name>.sync.csv
    3. detects the lesion mentions with the LLM and appends them to the master
       lesion CSV -> lesion_mentions.csv
       (image, mention, abnormality, certainty, session_time, wall_time)

Needs, in the same folder:
    transcribe_timestamps.py, lesions_from_words_llm.py,
    ontology_EN_PT.json, certainty_rules_EN_PT.json
And Ollama running with the model:  ollama pull qwen3.6:latest

Local test (Editor / Quest Link):
    python watch_pipeline.py "C:\\GitProjects\\vrrrroom\\AudioRecording"
    python watch_pipeline.py "C:\\GitProjects\\vrrrroom\\AudioRecording" --model qwen3.6:latest

NOTE: the LLM makes one Ollama call per sentence, so "detect" is seconds, not
sub-second. On an 8 GB GPU qwen3.6:latest and Parakeet compete for memory; if detection
is slow or errors, run it AFTER recording instead:
    python transcribe_timestamps.py "...\\AudioRecording"
    python lesions_from_words_llm.py "...\\AudioRecording" --model qwen3.6:latest
"""

import sys, time, csv, argparse
from pathlib import Path

import transcribe_timestamps as tt
import lesions_from_words_llm as ld

INTERVAL  = 2.0     # seconds between folder checks
STABLE_S  = 1.5     # wait until a .wav stops growing before reading it
ONTOLOGY  = "ontology_EN_PT.json"
RULES     = "certainty_rules_EN_PT.json"
OUT_CSV   = "lesion_mentions.csv"


def stable(p: Path) -> bool:
    try:
        s = p.stat().st_size
        time.sleep(STABLE_S)
        return p.exists() and p.stat().st_size == s and s > 0
    except FileNotFoundError:
        return False


def write_words_csv(model, wav: Path) -> Path:
    """Transcribe with timestamps, map to the gaze frame, write <name>_words.csv."""
    words = tt.words_with_times(model, wav)
    marks = tt.load_sync(wav)
    out = wav.with_name(wav.stem + "_words.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["word", "audio_start", "audio_end", "session_time", "wall_time"])
        for word, s, e in words:
            sess, wall = tt.map_time(s, marks)
            w.writerow([word, f"{s:.3f}", f"{e:.3f}", sess, wall])
    if marks is None:
        print(f"   [no {wav.stem}.sync.csv — session/wall blank]")
    return out


def append_lesions(words_csv, llm_model, host, prompt_labels, p2l, unm,
                   rules, default, folder: Path):
    rows = ld.process_file(words_csv, llm_model, host, prompt_labels,
                           p2l, unm, rules, default)
    # one file per participant:  <UserID>_lesion_mentions.csv
    user = ld.parse_name(Path(words_csv).stem)[1] or "unknown"
    out_path = folder / f"{user}_{OUT_CSV}"
    new = not out_path.exists()
    with open(out_path, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if new:
            w.writerow(ld.header_row())
        w.writerows(rows)
    return len(rows), out_path.name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--model", default="qwen3.6:latest", help="Ollama model for detection")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--num-ctx", type=int, default=ld.NUM_CTX,
                    help="LLM context window (4096 keeps qwen3.6:latest.6 fully on GPU)")
    a = ap.parse_args()

    ld.NUM_CTX = a.num_ctx

    folder = Path(a.folder).expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)

    print("Loading model + ontology ...")
    ld.check_host(a.host, a.model)
    asr = tt.load_model()
    prompt_labels, p2l, unm = ld.load_ontology_full(ONTOLOGY)
    rules, default = ld.load_rules(RULES)

    print(f"Watching {folder}\n(detector: LLM {a.model})\n(Ctrl+C to stop.)\n")
    done = {w.stem for w in folder.rglob("*_words.csv")}
    done = {s[:-6] if s.endswith("_words") else s for s in done}

    n_files = 0
    t_transcribe_total = 0.0
    t_detect_total = 0.0

    try:
        while True:
            for wav in sorted(folder.rglob("*.wav")):
                if wav.stem in done:
                    continue
                if wav.with_name(wav.stem + "_words.csv").exists():
                    done.add(wav.stem); continue
                if not stable(wav):
                    continue
                print(f"-> {wav.name}", flush=True)

                t0 = time.perf_counter()
                wc = write_words_csv(asr, wav)
                t_tr = time.perf_counter() - t0

                t1 = time.perf_counter()
                n, out_name = append_lesions(wc, a.model, a.host, prompt_labels,
                                             p2l, unm, rules, default, folder)
                t_de = time.perf_counter() - t1

                done.add(wav.stem)
                n_files += 1
                t_transcribe_total += t_tr
                t_detect_total += t_de

                print(f"   {wc.name}  |  +{n} lesion mention(s) -> {out_name}")
                print(f"   time: transcribe {t_tr:5.1f}s | detect {t_de:5.1f}s"
                      f"  (total {t_tr + t_de:5.1f}s)")
                print(f"   session so far: {n_files} file(s) · "
                      f"transcribe {t_transcribe_total:.1f}s · "
                      f"detect {t_detect_total:.1f}s", flush=True)
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        print(f"\nStopped. {n_files} file(s) · "
              f"transcribe {t_transcribe_total:.1f}s · "
              f"detect {t_detect_total:.1f}s")


if __name__ == "__main__":
    main()