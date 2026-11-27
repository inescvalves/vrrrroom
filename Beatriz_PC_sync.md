# VRRROOM — speech transcription & lesion detection pipeline

Turns the per-image think-aloud audio recorded in Unity into word-level
transcriptions and a lesion-mention table, in Portuguese and English.

```
.wav  ──(Parakeet)──>  _words.csv  ──(qwen3.6 / Ollama)──>  lesion_mentions.csv
                       (word + timestamps)                  (image, UserID, lesion,
                                                             abnormality, certainty, time)
```

## Files
| File | What it does |
|------|--------------|
| `transcribe_timestamps.py` | Transcribes each `.wav` with word-level timestamps → `<name>_words.csv`; maps times to the gaze frame via `<name>.sync.csv`. |
| `lesions_from_words_llm.py` | Detects lesion mentions with the LLM (qwen3.6), anchored by the ontology + certainty rules → `lesion_mentions.csv`. Standalone. |
| `watch_pipeline.py` | Live: watches the folder and runs transcription + detection on each `.wav` as it appears. |
| `ontology_EN_PT.json` | Finding labels + mention/unmention phrases (EN & PT). |
| `certainty_rules_EN_PT.json` | Rules that decide present / absent / uncertain. |
| `sync_beatriz.ps1` | (PC, PowerShell) mirrors the AudioRecording folder PC ↔ Beatriz. |

Keep the four Python/JSON files together in the folder you run from.

## Setup (once)
```bash
python3 -m venv .venv
source .venv/bin/activate                      # ALWAYS activate before running
pip install torch --index-url https://download.pytorch.org/whl/cu124
pip install -U "nemo_toolkit[asr]" requests soundfile
```
Ollama (for detection): the model must be available —
```bash
ollama list                 # look for qwen3.6:latest
# if missing:  ollama pull qwen3.6
```

## Running

### Key constraint (Beatriz GPU)
qwen3.6 fills ~23 of the 24 GB GPU, so **Parakeet and qwen3.6 cannot be on the
GPU at the same time**. Two ways to avoid the clash:

### A) Two-step (best quality, simplest)
```bash
source .venv/bin/activate
# 1) transcribe (Parakeet on GPU). Frees the GPU on exit.
python transcribe_timestamps.py ~/vrrroom/AudioRecording
# 2) detect (qwen3.6 on GPU)
ollama stop qwen3.6
python lesions_from_words_llm.py ~/vrrroom/AudioRecording --model qwen3.6:latest --num-ctx 4096
```

### B) Live watcher (process while annotating)
Run Parakeet on **CPU** so qwen3.6 keeps the GPU to itself:
```bash
source .venv/bin/activate
CUDA_VISIBLE_DEVICES="" python watch_pipeline.py ~/vrrroom/AudioRecording \
    --model qwen3.6:latest --num-ctx 4096
```
Check in another terminal that the model stays on the GPU:
```bash
ollama ps        # PROCESSOR should read 100% GPU
```
Typical times on Beatriz: transcribe ~1.5 s (CPU) + detect ~5 s per image.

## PC ↔ Beatriz folder sync (for the live watcher)
Unity records on the PC; the models run on Beatriz. Beatriz can't reach the PC,
so the PC pushes audio up and pulls results back.

1. SSH key (once, no password afterwards):
   ```powershell
   ssh-keygen -t ed25519                         # Enter for everything
   type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh -p 46643 inesv@beatriz.tecnico.ulisboa.pt "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"
   ```
2. Run the sync loop on the PC (PowerShell):
   ```powershell
   .\sync_beatriz.ps1
   ```
   It sends new `.wav`/`.sync.csv` to Beatriz and pulls back `*_words.csv` and
   `lesion_mentions.csv`. Adjust `$Local` inside the script if your path differs.

## Troubleshooting
- **`ModuleNotFoundError: No module named 'nemo'`** — the venv isn't active. Run
  `source .venv/bin/activate` (prompt must show `(.venv)`).
- **`CUDA out of memory` loading Parakeet** — qwen3.6 is resident on the GPU.
  Use the live watcher with `CUDA_VISIBLE_DEVICES=""`, or `ollama stop qwen3.6`
  before transcribing (two-step).
- **`illegal memory access` during transcription** — the GPU was shared with
  Ollama; same fix as above (free the GPU / Parakeet on CPU).
- **GPU shows `Driver/library version mismatch` (NVML)** — the driver needs a
  reload/reboot (admin). CUDA won't start until then.
- **scp copies nothing / "No such file"** — modern scp uses SFTP, which does
  **not** expand `~`. Use the absolute remote path (`/home/inesv/vrrroom/...`),
  as `sync_beatriz.ps1` already does.
- **`session_time` / `wall_time` empty in `_words.csv`** — there is no
  `<name>.sync.csv` next to the audio yet (Unity must write it during recording).
  The audio timestamps are fine; only the gaze-frame mapping is missing.

## Notes
- The detection is done by the LLM; the ontology routes each finding to a label
  and the rules set the certainty (the LLM is not asked for certainty).
- The Portuguese certainty cues are not yet validated against a radiology corpus.