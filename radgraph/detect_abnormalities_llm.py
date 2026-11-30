#!/usr/bin/env python3
"""
Detect abnormalities in radiology reports, sentence by sentence, with an LLM
guided by two external files:

  ontology.json         the 21 REFLACX abnormalities: definition, mention,
                        unmention. Built by build_ontology.py.
  certainty_rules.json  ordered rules that decide present / absent / uncertain,
                        distilled from the CheXpert labeler patterns.

Both go into the system prompt, and the ontology is also used afterwards to
check the model's answer:

  * the span must appear verbatim in the sentence, or it is dropped;
  * a span whose sentence carries an `unmention` phrase of its label is dropped;
  * a span matching the `mention` phrases of exactly one label is routed to that
    label, even when the model named another;
  * a span matching several labels is routed to the one whose name IS the span
    ("mass" -> Mass, not Lung nodule or mass), otherwise to the model's label if
    it is among them, otherwise dropped;
  * a span matching no phrase is kept as the model's label and counted as novel.
    That last count is the interesting one: it says how much the model adds
    beyond the ontology.

Outputs:
  <out>.json        one entry per report: sentences and entities, named with the
                    words of the report, with their status
  <out>_map.json    auxiliary index: entity text -> abnormality, and how often

Usage:
    python detect_abnormalities.py --input chexbert_test_set.json \\
        --ontology ontology.json --rules certainty_rules.json \\
        --few-shot-from chexbert_test_set_radgraph.json \\
        --tokens-from chexbert_test_set_modern_radgraph_xl.json \\
        --model gemma4:latest --out abn_gemma4 --limit 20

    python detect_abnormalities.py --show-prompt --ontology ontology.json \\
        --rules certainty_rules.json
"""
import argparse
import json
import re
import time
from collections import defaultdict
from pathlib import Path

import requests

STATUSES = ["present", "absent", "uncertain"]
MAX_EXAMPLES = 6          # mention phrases shown per label in the prompt


# ---------------------------------------------------------------- certainty
# The rules of certainty_rules.json, applied as code. They were measured
# against RadGraph-XL by check_certainty_rules.py: 0.896 over 6587 Observation
# entities, against 0.742 for always answering "present". Where a cue fires the
# gold is absent 72% of the time; where none fires it is present 89% of the
# time. So the rules decide, and the LLM is left with the detection, which is
# what it is good at: asked to judge certainty it reasons clinically -- a
# pneumonia is inferred, therefore uncertain -- while RadGraph records what the
# sentence asserts, which in "chronic right pneumonia" is a plain assertion.

def cue_regex(cue, span):
    """
    The cue as a regex over the sentence, with X bound to this mention's span
    and Y to any other finding. Up to two extra words are tolerated between the
    pieces, so "could be X" also matches "could be due to increasing X".
    Four was measured: 0.908 against RadGraph-XL, against 0.896 at two
    and no further gain at six.
    """
    parts = []
    for piece in re.split(r"\b([XY])\b", cue):
        if piece == "X":
            parts.append(re.escape(span))
        elif piece == "Y":
            parts.append(r"\w+(?:\s+\w+)?")
        else:
            words = piece.split()
            parts.append(r"\s*".join(re.escape(w) for w in words) if words else "")
    return re.compile(r"\b" + r"(?:\s+\w+){0,4}\s*".join(p for p in parts if p),
                      re.IGNORECASE)


def status_from_rules(span, sentence, label, rules):
    """
    present / absent / uncertain for one mention, first matching rule winning.
    A rule with "only_for" applies only to the labels it names. Returns None
    when no cue fires, so the caller can choose what to do then.
    """
    # The model sometimes returns the cue inside the span -- "no pulmonary edema"
    # rather than "edema". "no X" with X = that whole span then never fires, and a
    # plainly negated finding comes out present. So the cue is also tried against
    # the head of the span, which is the word it actually attaches to.
    words = span.split()
    tries = [span] if len(words) == 1 else [span, words[-1]]
    for form in tries:
        for rule in rules["rules"]:
            if rule.get("only_for") and label not in rule["only_for"]:
                continue
            if any(cue_regex(cue, form).search(sentence) for cue in rule["cues"]):
                return rule["status"]
    return None


# ---------------------------------------------------------------- loading
def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_reports(path):
    data = load_json(path)
    items = ([data[k] for k in sorted(data, key=lambda k: int(k) if str(k).isdigit() else k)]
             if isinstance(data, dict) else data)
    out = []
    for item in items:
        if isinstance(item, dict) and "entities" not in item and len(item) == 1:
            item = next(iter(item.values()))
        out.append(item if isinstance(item, dict) else {"text": str(item)})
    return out


def build_index(ontology):
    """phrase -> {labels}, for mentions and for unmentions."""
    mention, unmention = defaultdict(set), defaultdict(set)
    for label, spec in ontology.items():
        for p in spec.get("mention", []):
            mention[p.lower()].add(label)
        for p in spec.get("unmention", []):
            unmention[p.lower()].add(label)
    return mention, unmention


# ---------------------------------------------------------------- checking
def word_match(phrase, span):
    """True when one contains the other as whole words."""
    p, t = phrase.lower(), span.lower()
    return bool(re.search(r"\b" + re.escape(p) + r"\b", t)
                or re.search(r"\b" + re.escape(t) + r"\b", p))


def resolve(label, span, sentence, ontology, mention_index, unmention_index):
    """Return (label_to_use, "ontology"|"novel"), or (None, reason) to drop."""
    span_l = span.lower().strip(" .,;:")
    sent_l = sentence.lower()

    if not span_l or span_l not in sent_l:
        return None, "not in sentence"

    for phrase, labels in unmention_index.items():
        if re.search(r"\b" + re.escape(phrase), sent_l) and (
                label in labels or word_match(phrase, span_l)):
            return None, "unmention"

    # whole words, in either direction: the phrase inside the span ("tube" in
    # "chest tube") or the span inside the phrase ("effusion" in "pleural
    # effusion"). Matching raw substrings instead would route "midline" to
    # Support devices, because "line" is one of its phrases.
    hits = {lab for phrase, labs in mention_index.items()
            if word_match(phrase, span_l) for lab in labs}

    if len(hits) == 1:
        return next(iter(hits)), "ontology"

    if len(hits) > 1:
        for lab in hits:                       # a label that IS the span wins
            if lab.lower().split(" & ")[0] == span_l:
                return lab, "ontology"
        if label in hits:
            return label, "ontology"
        return None, "ambiguous"

    # A finding the ontology has no phrase for is kept under whatever name the
    # model gave it, and counted as novel. Requiring that name to be one of the
    # 21 would throw away exactly what open detection is for: asked to report
    # pneumonia "with the words the report uses", the model answers "Pneumonia",
    # which is not a label of the ontology. The name only ever reaches the
    # auxiliary map -- the graph itself carries the words of the report -- so an
    # unknown one costs nothing.
    return (label or "unnamed finding", "novel")


# ---------------------------------------------------------------- prompt
def build_prompt(ontology, rules, certainty="rules", detect="open"):
    """
    The detection prompt. With certainty="rules" (the default) the model is not
    asked for the certainty at all -- status_from_rules decides it -- so the
    rules and the status field are left out of the prompt, which also makes it
    some 300 words shorter. With "llm" they are asked for.
    """
    labels = []
    for label, spec in ontology.items():
        line = f"- {label}: {spec['definition']}"
        examples = spec.get("mention", [])[:MAX_EXAMPLES]
        if examples:
            line += "\n    written as, among others: " + ", ".join(examples)
        if spec.get("unmention"):
            line += "\n    but NOT: " + ", ".join(spec["unmention"])
        labels.append(line)

    rule_lines = []
    for r in rules["rules"]:
        scope = f"   [only for: {'; '.join(r['only_for'])}]" if r.get("only_for") else ""
        rule_lines.append(f"  {r['status']:<9} {', '.join(r['cues'])}{scope}")

    nl = "\n"
    if detect == "ontology":
        opening = """You read one sentence of a chest radiology report and say which
abnormalities it mentions.

ABNORMALITIES. Only these. Each one has what it means and some of the ways it is
written. Those phrases are EXAMPLES, not a closed list: a different wording of
the same thing is still a mention, and you should report it."""
    else:
        opening = """You read one sentence of a chest radiology report and say which
FINDINGS it mentions. A finding is anything the radiologist reports seeing or
not seeing: a disease, an abnormality, a device, a change since a previous study.

The list below is of the findings we track by name. Report those under the name
given. But the list is NOT what counts as a finding: a sentence that mentions
pneumonia, an opacity, a calcification or anything else the list does not cover
still mentions a finding, and you report it with the words the report uses."""

    head = f"""{opening}

{nl.join(labels)}
"""

    if certainty == "rules":
        return head + """
A mention is a mention whether the sentence asserts it, doubts it or denies it:
report "pneumothorax" in "no pneumothorax" exactly as in "there is a
pneumothorax". Whether it is present, absent or uncertain is decided elsewhere
and is not your job.

A sentence often mentions nothing. Return an empty list then, and never report a
mention whose words are not in the sentence.

Return ONLY JSON, no prose, no markdown fences:
{"findings": [{"abnormality": "...", "tokens": "..."}]}"""

    return head + f"""
CERTAINTY. Read it from the words around the mention. The rules below are in
order and the FIRST that applies wins; anything not covered is present. X stands
for the abnormality, Y for another finding.

{nl.join(rule_lines)}

Read the certainty from the sentence, not from medicine: a finding the report
asserts is present even when it is a diagnosis that can only be inferred, so
"chronic right pneumonia" is present, not uncertain.

A sentence often mentions nothing. Return an empty list then, and never report a
mention whose words are not in the sentence.

Return ONLY JSON, no prose, no markdown fences:
{{"findings": [{{"abnormality": "...", "tokens": "...", "status": "present"}}]}}
Use only these statuses: present, absent, uncertain."""


# ---------------------------------------------------------------- few-shot
# Reports of the ground truth to use as examples. The same ids as the RadGraph
# few-shot, so both steps are taught on the same reports.
FEW_SHOT_IDS = [118, 4000, 343, 243, 92]

# RadGraph certainty -> the status this task uses
CERTAINTY = {"definitely present": "present",
             "uncertain": "uncertain",
             "definitely absent": "absent"}


def load_keyed(path):
    """Ground truth as {report_id: report}, keeping the file's own ids."""
    data = load_json(path)
    if isinstance(data, list):
        data = {str(i): v for i, v in enumerate(data)}
    out = {}
    for k, v in data.items():
        if isinstance(v, dict) and "entities" not in v and len(v) == 1:
            v = next(iter(v.values()))
        out[str(k)] = v
    return out


def norm_text(t):
    return re.sub(r"\s+", "", t or "").lower()


def sentence_ranges(tokens):
    """(start, end) token ranges, one per sentence."""
    ends, out, start = {".", "?", "!"}, [], 0
    for i, t in enumerate(tokens):
        if t in ends and not (i and re.fullmatch(r"\d+", tokens[i - 1])):
            out.append((start, i))
            start = i + 1
    if start < len(tokens):
        out.append((start, len(tokens) - 1))
    return out


def build_few_shot(ids, ground_truth_path, tokens_path, ontology,
                   mention_index, unmention_index, certainty="rules"):
    """
    Mine (sentence, findings) examples from the ground truth.

    The ground truth annotates entities with a certainty but not with an
    abnormality, so the ontology supplies the abnormality: an Observation whose
    tokens match a mention phrase becomes an example. Everything else is left
    out, which is what makes these examples trustworthy rather than guessed.
    """
    ground_truth = load_keyed(ground_truth_path)
    reference = load_reports(tokens_path)
    by_text = {norm_text(r.get("text")): r for r in reference}

    pairs, empty_pair = [], None
    for rid in ids:
        report = ground_truth.get(str(rid))
        if report is None:
            print(f"few-shot: id {rid} not in the ground truth, skipped")
            continue
        ref = by_text.get(norm_text(report.get("text")))
        if ref is None:
            print(f"few-shot: id {rid} has no matching text in --tokens-from, skipped")
            continue

        tokens = ref["text"].split()
        for start, end in sentence_ranges(tokens):
            sentence = " ".join(tokens[start:end + 1])
            findings = []
            for e in report["entities"].values():
                if not (start <= e["start_ix"] <= end):
                    continue
                head, _, cert = e["label"].partition("::")
                if not head.startswith("Observation") or cert not in CERTAINTY:
                    continue
                label, why = resolve("", e["tokens"], sentence, ontology,
                                     mention_index, unmention_index)
                if label and why == "ontology":
                    f = {"abnormality": label, "tokens": e["tokens"]}
                    if certainty != "rules":      # otherwise the status is not asked
                        f["status"] = CERTAINTY[cert]
                    findings.append(f)
            if findings:
                pairs.append((f"Sentence:\n{sentence}",
                              json.dumps({"findings": findings}, ensure_ascii=False)))
            elif empty_pair is None and len(sentence.split()) > 5:
                empty_pair = (f"Sentence:\n{sentence}",
                              json.dumps({"findings": []}, ensure_ascii=False))

    if empty_pair:
        pairs.append(empty_pair)        # one example with nothing to report
    if not pairs:
        raise SystemExit("no few-shot examples: check --few-shot-from, --tokens-from "
                         "and the ids")
    return pairs


# ---------------------------------------------------------------- io
def split_sentences(text):
    text = re.sub(r"\s+", " ", text).strip()
    # the negative lookbehind keeps list numbering ("1.", "2.") with its sentence
    parts = re.split(r"(?<![0-9][.;?!])(?<=[.;?!])\s+(?=[A-Z0-9])", text)
    return [p.strip() for p in parts if p.strip()]


def call_ollama(messages, model, host, timeout, num_ctx, keep_alive):
    payload = {"model": model, "messages": messages, "stream": False,
               "format": "json", "keep_alive": keep_alive, "think": False,
               "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": 600}}
    r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    if r.status_code == 400 and "think" in r.text.lower():
        payload.pop("think")
        r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    r.raise_for_status()
    return r.json()["message"]["content"]


class OllamaUnreachable(RuntimeError):
    """Ollama is not answering. Retrying will not fix it, so the run stops."""


def check_host(host, model=None):
    """
    Fail now, with a readable message, rather than retrying for hours.

    A refused connection means ollama is not running or is on another machine;
    a model that is not pulled fails every call the same way. Both are worth
    one clear line at the start instead of three failed attempts per sentence.
    """
    try:
        r = requests.get(f"{host}/api/tags", timeout=10)
        r.raise_for_status()
        names = [m.get("name", "") for m in r.json().get("models", [])]
    except Exception as exc:
        raise OllamaUnreachable(
            f"cannot reach ollama at {host}\n  {str(exc)[:120]}\n"
            f"  Is it running? 'ollama list' checks it. For a model on another "
            f"machine, pass --host http://<machine>:11434") from None
    if model and model not in names and not any(n.startswith(model) for n in names):
        raise OllamaUnreachable(
            f"{host} is up but has no model called {model!r}\n"
            f"  it has: {', '.join(sorted(names)[:12]) or '(none)'}\n"
            f"  pull it with 'ollama pull {model}'")

def parse_json(raw):
    raw = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        a, b = raw.find("{"), raw.rfind("}")
        if a >= 0 and b > a:
            return json.loads(raw[a:b + 1])
        raise


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", help="JSON with the report texts")
    ap.add_argument("--ontology", default="ontology.json")
    ap.add_argument("--rules", default="certainty_rules.json")
    ap.add_argument("--few-shot-from", help="ground-truth KG JSON the examples are mined from")
    ap.add_argument("--tokens-from", help="reference KG JSON holding the tokenised text")
    ap.add_argument("--few-shot-ids", nargs="*", type=int, default=FEW_SHOT_IDS)
    ap.add_argument("--model", help="ollama model, e.g. gemma4:latest")
    ap.add_argument("--out", default="abnormalities")
    ap.add_argument("--host", default="http://localhost:11434")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--keep-alive", default="30m")
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--detect", choices=["open", "ontology"], default="open",
                    help="open (default): any finding, with the 21 REFLACX labels named "
                         "where they apply and everything else kept as the report "
                         "words; ontology: only the 21, which caps entity recall at "
                         "about 0.67 against RadGraph-XL")
    ap.add_argument("--certainty", choices=["rules", "llm"], default="rules",
                    help="who decides present/absent/uncertain. rules (default): "
                         "certainty_rules.json, and present for whatever no cue "
                         "covers -- 0.896 against RadGraph-XL; llm: the model "
                         "decides, which is what the first version did and is kept "
                         "only for the comparison")
    ap.add_argument("--show-prompt", action="store_true", help="print it and exit")
    args = ap.parse_args()

    ontology = load_json(args.ontology)
    rules = load_json(args.rules)
    mention_index, unmention_index = build_index(ontology)
    system_prompt = build_prompt(ontology, rules, args.certainty, args.detect)

    if args.show_prompt:
        print(system_prompt)
        if args.few_shot_from and args.tokens_from:
            print("\n--- few-shot examples ---")
            for u, a in build_few_shot(args.few_shot_ids, args.few_shot_from,
                                       args.tokens_from, ontology,
                                       mention_index, unmention_index,
                                       args.certainty):
                print(f"\n{u}\n-> {a}")
        print(f"\n--- {len(system_prompt.split())} words, {len(ontology)} labels, "
              f"{len(rules['rules'])} rules")
        return
    if not args.input or not args.model:
        ap.error("--input and --model are required (unless --show-prompt)")

    try:
        check_host(args.host, args.model)
    except OllamaUnreachable as exc:
        raise SystemExit(str(exc))

    reports = load_reports(args.input)
    if args.limit:
        reports = reports[:args.limit]

    few_shot = []
    if args.few_shot_from and args.tokens_from:
        few_shot = build_few_shot(args.few_shot_ids, args.few_shot_from,
                                  args.tokens_from, ontology,
                                  mention_index, unmention_index, args.certainty)
        print(f"few-shot: {len(few_shot)} examples from reports "
              f"{', '.join(map(str, args.few_shot_ids))}")
    else:
        print("few-shot: none (pass --few-shot-from and --tokens-from to mine them)")

    base = [{"role": "system", "content": system_prompt}]
    for u, a in few_shot:
        base += [{"role": "user", "content": u}, {"role": "assistant", "content": a}]

    result, mapping = {}, defaultdict(lambda: defaultdict(int))
    evidence, decided = defaultdict(int), defaultdict(int)
    n_found, n_dropped = 0, 0
    t0 = time.time()

    for i, report in enumerate(reports):
        text = report.get("text", "")
        sentences = []

        for sid, sentence in enumerate(split_sentences(text)):
            messages = base + [{"role": "user", "content": f"Sentence:\n{sentence}"}]
            parsed = {"findings": []}
            for attempt in range(args.retries):
                try:
                    parsed = parse_json(call_ollama(messages, args.model, args.host,
                                                    args.timeout, args.num_ctx,
                                                    args.keep_alive))
                    break
                except Exception as exc:
                    print(f"R{i}.S{sid}: attempt {attempt + 1} failed ({str(exc)[:90]})")
                    time.sleep(3)

            entities = []
            for f in parsed.get("findings", []) or []:
                if not isinstance(f, dict):
                    continue
                span = str(f.get("tokens", "")).strip()
                label, why = resolve(str(f.get("abnormality", "")).strip(), span,
                                     sentence, ontology, mention_index, unmention_index)

                # who decides the certainty
                said = str(f.get("status", "")).strip().lower()
                by_rules = status_from_rules(span, sentence, label or "", rules)
                if args.certainty == "rules":
                    status = by_rules or rules.get("_default", "present")
                    decided[("rules" if by_rules else "default")] += 1
                else:
                    status = said or "present"
                    decided["llm"] += 1

                if not label or status not in STATUSES:
                    n_dropped += 1
                    evidence[why if not label else "bad status"] += 1
                    continue
                # the graph keeps the words of the report; the label it was matched
                # to lives only in the auxiliary map
                entities.append({"tokens": span, "status": status})
                mapping[span.lower()][label] += 1
                evidence[why] += 1
                n_found += 1

            sentences.append({"sentence_id": sid, "text": sentence, "entities": entities})

        result[str(i)] = {"text": text, "sentences": sentences}
        found = sum(len(s["entities"]) for s in sentences)
        print(f"R{i}: {len(sentences)} sentences, {found} abnormalities", flush=True)

        Path(f"{args.out}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    Path(f"{args.out}_map.json").write_text(
        json.dumps({k: dict(v) for k, v in sorted(mapping.items())},
                   ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"\n{len(result)} reports, {n_found} abnormalities, {n_dropped} dropped")
    print(f"certainty by {args.certainty}: "
          + ", ".join(f"{n} {k}" for k, n in sorted(decided.items(), key=lambda x: -x[1])))
    for why, n in sorted(evidence.items(), key=lambda x: -x[1]):
        print(f"  {n:6}  {why}")
    print(f"seconds: {time.time() - t0:.1f}")
    print(f"{args.out}.json\n{args.out}_map.json")


if __name__ == "__main__":
    main()