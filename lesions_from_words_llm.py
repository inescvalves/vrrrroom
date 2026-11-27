"""
lesions_from_words_llm.py   (standalone — no lesions_from_words.py needed)
=========================================================================
Detect lesion mentions in the word-level transcription CSVs with an LLM
(qwen3 via Ollama), using the ontology and the certainty rules as ANCHORS:

  * the LLM reads each sentence of the transcription and reports the findings it
    mentions, with the report's own words  ({"findings":[{abnormality, tokens}]})
  * the ONTOLOGY (ontology_EN_PT.json) then anchors each finding: a span whose
    sentence carries an unmention phrase is dropped; a span is routed to the
    label its mention phrases name; a span the ontology does not know is kept as
    a novel finding
  * the CERTAINTY RULES (certainty_rules_EN_PT.json) decide present / absent /
    uncertain — the LLM is NOT asked for the certainty (its weakest point)

Each mention keeps the timestamp of the word it starts on, in the gaze frame.

Requirements: pip install requests ; Ollama running with the model, e.g.
    ollama pull qwen3
Usage:
    python lesions_from_words_llm.py "C:\\...\\AudioRecording" \\
        ontology_EN_PT.json certainty_rules_EN_PT.json lesion_mentions.csv \\
        --model qwen3 --host http://localhost:11434
"""

import sys, csv, json, re, argparse, time, unicodedata
from pathlib import Path

import requests

MAX_EXAMPLES = 5

# output shape
INCLUDE_ABNORMALITY_AND_CERTAINTY = True    # image, mention, abnormality, certainty, time
EXCLUDE_ABSENT = False                        # keep "absent" mentions too

# context window for the LLM. qwen3.6 fills ~23/24 GB; a large num_ctx grows the
# KV cache and can push part of it to CPU (check `ollama ps`). 4096 is the safe
# choice to keep the model 100% on GPU; 8192 if it still shows 100% GPU.
NUM_CTX = 8192


# ================================================================ helpers
# (these used to live in lesions_from_words.py; inlined so this file stands alone)

def norm(s: str) -> str:
    """Lowercase + strip accents, ONE char in -> ONE char out, so character
    offsets into norm(text) still line up with the raw text (needed to map a
    span back to the word it starts on)."""
    out = []
    for ch in s:
        lc = ch.lower()
        lc = lc[0] if lc else ch            # keep it length-preserving
        d = unicodedata.normalize("NFD", lc)
        out.append(d[0] if d else lc)
    return "".join(out)


def parse_name(stem: str):
    """Pull the image name out of  <userID>_<ImageName>_<Timestamp>[_words].
    Heuristic: drop a trailing '_words', drop the leading userID token, and drop
    trailing timestamp-looking tokens (all digits, or digits+'-'/':'/'.'.).
    Returns (image, user_id, timestamp)."""
    if stem.endswith("_words"):
        stem = stem[:-6]
    parts = stem.split("_")
    if len(parts) == 1:
        return stem, "", ""
    user = parts[0]
    rest = parts[1:]
    ts = []
    while len(rest) > 1 and re.fullmatch(r"[\d\-:.]+", rest[-1]):
        ts.insert(0, rest.pop())
    image = "_".join(rest) if rest else stem
    return image, user, "_".join(ts)


def load_rules(path):
    """Read certainty_rules*.json -> (rules_list, default_status)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data.get("rules", []), data.get("_default", "present")


def _cue_to_regex(cue: str, span_norm: str) -> str:
    """Turn a cue like 'no evidence of X' / 'no Y or X' into a regex over the
    normalised sentence. X = the finding in question; Y = some other finding."""
    rx = ""
    for tok in re.split(r"([XY])", cue):
        if tok == "X":
            rx += re.escape(span_norm)
        elif tok == "Y":
            rx += r"[\w][\w ]*?"                 # any other finding phrase
        else:
            rx += re.escape(norm(tok))
    return rx.replace(r"\ ", r"\s+")             # be lenient about whitespace


def status_from_rules(span_norm: str, sentence_norm: str, rules, default: str) -> str:
    """First matching rule wins (rules are already ordered absent -> uncertain);
    inside a rule the longer cues are tried first."""
    for rule in rules:
        for cue in sorted(rule.get("cues", []), key=len, reverse=True):
            if re.search(_cue_to_regex(cue, span_norm), sentence_norm):
                return rule["status"]
    return default


# ================================================================ ontology
def load_ontology_full(path):
    """Return (labels_for_prompt, phrase2labels, unmentions). Handles the
    EN_PT shape (mention/unmention as {en:[],pt:[]}) and the legacy list shape."""
    onto = json.loads(Path(path).read_text(encoding="utf-8"))
    prompt_lines, phrase2labels, unmentions = [], {}, {}
    for label, spec in onto.items():
        if label.startswith("_"):
            continue
        men = _flat(spec.get("mention"))
        unm = _flat(spec.get("unmention"))
        for p in men:
            phrase2labels.setdefault(norm(p), set()).add(label)
        if unm:
            unmentions[label] = [norm(p) for p in unm]
        line = f"- {label}: {spec.get('definition','')}"
        if men:
            line += "\n    e.g.: " + ", ".join(men[:MAX_EXAMPLES])
        if unm:
            line += "\n    but NOT: " + ", ".join(unm[:MAX_EXAMPLES])
        prompt_lines.append(line)
    return "\n".join(prompt_lines), phrase2labels, unmentions


def _flat(m):
    if m is None: return []
    if isinstance(m, list): return m
    if isinstance(m, dict):
        out = []
        for v in m.values():
            if isinstance(v, list): out += v
        return out
    return []


# ================================================================ LLM
SYSTEM_TMPL = """You read ONE sentence of a chest radiology report (English or
Portuguese) and classify the FINDINGS it mentions into the labels below. A
finding is anything the radiologist reports seeing or not seeing: a disease, an
abnormality, a device, a change since a previous study.

Every finding you report MUST be assigned to exactly ONE of these labels. The
"e.g." phrases are REFERENCE EXAMPLES of how each label is worded — NOT a closed
list: other wordings of the same thing still belong to that label, so classify by
meaning, not by exact phrase. If a finding does not fit ANY label below, DO NOT
report it (discard it).

{labels}

Put the label's EXACT name (as written above) in "abnormality", and the words
from the sentence that triggered it in "tokens".

A mention is a mention whether the sentence asserts it, doubts it or denies it:
report it in "no pneumothorax" / "sem pneumotórax" exactly as if asserted. Whether
it is present, absent or uncertain is decided elsewhere and is NOT your job.

A sentence often mentions nothing. Return an empty list then, and never report a
mention whose words are not in the sentence.

Return ONLY JSON, no prose, no markdown fences:
{{"findings": [{{"abnormality": "<one label name>", "tokens": "..."}}]}}"""


def call_ollama(messages, model, host, timeout=120):
    payload = {"model": model, "messages": messages, "stream": False,
               "format": "json", "think": False, "keep_alive": "30m",
               "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": 600}}
    r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    if r.status_code == 400 and "think" in r.text.lower():
        payload.pop("think")
        r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    # a 5xx is usually a transient load/OOM race — retry once after a short wait
    if r.status_code >= 500:
        time.sleep(3)
        r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    if r.status_code >= 500:
        raise RuntimeError(
            f"Ollama {r.status_code} at {host}. On an 8 GB GPU this is usually "
            f"out of memory: Parakeet and {model} don't fit together. "
            f"Transcribe first, then run detection on its own "
            f"(ollama stop {model} before, or use a smaller model).")
    r.raise_for_status()
    return r.json()["message"]["content"]


def parse_json(raw):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        a, b = raw.find("{"), raw.rfind("}")
        if a >= 0 and b > a:
            return json.loads(raw[a:b + 1])
        return {"findings": []}


def check_host(host, model):
    try:
        r = requests.get(f"{host}/api/tags", timeout=10); r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
    except Exception as exc:
        raise SystemExit(f"cannot reach Ollama at {host}: {str(exc)[:120]}\n"
                         f"  is it running? 'ollama list' checks it.")
    if model not in names and not any(n.startswith(model) for n in names):
        raise SystemExit(f"{host} has no model {model!r}. Pull it: ollama pull {model}\n"
                         f"  it has: {', '.join(sorted(names)[:10]) or '(none)'}")


# ================================================================ anchoring
def word_match(phrase_norm, span_norm):
    return bool(re.search(r"\b" + re.escape(phrase_norm) + r"\b", span_norm)
                or re.search(r"\b" + re.escape(span_norm) + r"\b", phrase_norm))


def resolve(model_label, span, sentence_norm, phrase2labels, unmentions, labels_norm):
    """Route a finding to an ontology label, or return None to DROP it.

    A finding must fall inside one of the defined labels. The mention phrases are
    only a reference, so when the span matches no phrase we still accept the LLM's
    label as long as it is one of the defined labels; anything else is discarded
    (no 'novel finding')."""
    sp = norm(span).strip(" .,;:")
    if not sp or sp not in sentence_norm:
        return None
    for label, phrases in unmentions.items():
        if any(u in sentence_norm for u in phrases) and \
           (label == model_label or any(word_match(u, sp) for u in phrases)):
            return None
    hits = {lab for ph, labs in phrase2labels.items() if word_match(ph, sp) for lab in labs}
    if len(hits) == 1:
        return next(iter(hits))
    if len(hits) > 1:
        for lab in hits:
            if norm(lab.split(" & ")[0]) == sp:
                return lab
        return model_label if model_label in labels_norm.values() else sorted(hits)[0]
    # no phrase hit: keep ONLY if the LLM's label is a defined label, else drop
    return labels_norm.get(norm(model_label))


# ================================================================ per file
def split_sentences(text):
    text = re.sub(r"\s+", " ", text).strip()
    parts = re.split(r"(?<=[.;?!])\s+", text)
    return [p.strip() for p in parts if p.strip()]


def process_file(words_csv, model, host, prompt_labels, p2l, unm, rules, default):
    with open(words_csv, newline="", encoding="utf-8") as f:
        W = list(csv.DictReader(f))
    if not W:
        return []
    text, starts = "", []
    for w in W:
        starts.append(len(text)); text += w["word"] + " "
    nt = norm(text)
    image, user, _ = parse_name(Path(words_csv).stem)

    def word_at(pos):
        lo, hi, ans = 0, len(starts) - 1, 0
        while lo <= hi:
            mid = (lo + hi) // 2
            if starts[mid] <= pos: ans = mid; lo = mid + 1
            else: hi = mid - 1
        return ans

    system = {"role": "system", "content": SYSTEM_TMPL.format(labels=prompt_labels)}
    # normalized name -> canonical label, for accepting the LLM's label (and dropping
    # anything that is not one of the defined labels).
    labels_norm = {norm(l): l for ls in p2l.values() for l in ls}
    rows, cursor = [], 0
    for sent in split_sentences(text):
        idx = nt.find(norm(sent), cursor)
        s0 = idx if idx >= 0 else cursor
        cursor = s0 + len(sent)
        sent_norm = norm(sent)

        try:
            parsed = parse_json(call_ollama(
                [system, {"role": "user", "content": f"Sentence:\n{sent}"}], model, host))
        except Exception as exc:
            print(f"   [sentence failed: {str(exc)[:80]}]"); continue

        for f in parsed.get("findings", []) or []:
            if not isinstance(f, dict):
                continue
            span = str(f.get("tokens", "")).strip()
            label = resolve(str(f.get("abnormality", "")).strip(), span,
                            sent_norm, p2l, unm, labels_norm)
            if not label:
                continue
            status = status_from_rules(norm(span), sent_norm, rules, default)
            if EXCLUDE_ABSENT and status == "absent":
                continue
            m = re.search(r"\b" + re.escape(norm(span)) + r"\b", nt[s0:s0 + len(sent_norm) + 2])
            pos = s0 + (m.start() if m else 0)
            wi = word_at(pos)
            row = [image, user, span]
            if INCLUDE_ABNORMALITY_AND_CERTAINTY:
                row += [label, status]
            row += [W[wi].get("session_time", ""), W[wi].get("wall_time", "")]
            rows.append(row)
    return rows


def header_row():
    return (["image_name", "user_id", "lesion_mention", "abnormality", "certainty",
             "session_time", "wall_time"] if INCLUDE_ABNORMALITY_AND_CERTAINTY
            else ["image_name", "user_id", "lesion_mention", "session_time", "wall_time"])


def main():
    global NUM_CTX
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("ontology", nargs="?", default="ontology_EN_PT.json")
    ap.add_argument("rules", nargs="?", default="certainty_rules_EN_PT.json")
    ap.add_argument("out", nargs="?", default="lesion_mentions.csv",
                    help="base name; one file per user is written as <UserID>_<out>")
    ap.add_argument("--model", default="qwen3")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--num-ctx", type=int, default=NUM_CTX,
                    help="LLM context window (4096 keeps qwen3.6 fully on GPU; 8192 if it fits)")
    a = ap.parse_args()

    NUM_CTX = a.num_ctx
    check_host(a.host, a.model)
    prompt_labels, p2l, unm = load_ontology_full(a.ontology)
    rules, default = load_rules(a.rules)

    folder = Path(a.folder).resolve()
    by_user = {}                      # user_id -> list of rows
    rows = []
    t_total = time.perf_counter()
    for wc in sorted(folder.rglob("*_words.csv")):
        user = parse_name(wc.stem)[1] or "unknown"
        by_user.setdefault(user, [])          # ensure a file even with 0 mentions
        t0 = time.perf_counter()
        r = process_file(wc, a.model, a.host, prompt_labels, p2l, unm, rules, default)
        by_user[user].extend(r)
        rows.extend(r)
        print(f"-> {wc.name}  detect {time.perf_counter()-t0:5.1f}s  (+{len(r)} mention(s))")

    # one CSV per participant:  <UserID>_<out>
    for user, urows in by_user.items():
        out_path = folder / f"{user}_{a.out}"
        with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f); w.writerow(header_row()); w.writerows(urows)
        print(f"   {out_path.name}: {len(urows)} mention(s)")
    print(f"{len(rows)} mentions total for {len(by_user)} user(s) "
          f"in {time.perf_counter()-t_total:.1f}s -> {folder}")


if __name__ == "__main__":
    main()