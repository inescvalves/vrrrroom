#!/usr/bin/env python3
"""
Two-step RadGraph-style KG generation with an LLM.

    step 1   find the abnormality MENTIONS of each sentence, guided by
             ontology.json and certainty_rules.json
             (this is detect_abnormalities_llm.py, imported, not copied)

    step 2   for each lesion of step 1, find the relations that characterise it,
             guided by relation_schema.json

Step 2 has two modes.

  --mode slots   (default) the model is not asked for a graph at all. For each
                 lesion it answers the four questions of relation_schema.json --
                 how much / what kind (modifiers), where (location), which one
                 of that structure (location_modifiers), what it points at
                 (suggests) -- with words of the report, and the script turns the
                 answers into entities and relations. The relation names, the
                 directions, the entity classes and the certainties are then
                 fixed by the schema, not by the model, and a word that is not in
                 the report is dropped. The few-shot examples are the reference
                 graphs read backwards, so they are the reference itself.

  --mode graph   the model writes the RadGraph JSON itself, with the lesions
                 given as anchors it must keep. Kept for comparison: it is freer
                 and it is where the ids, the relation names and the certainties
                 go wrong.

Why two steps. In one shot the model has to decide what is a finding, how certain
it is, and how everything connects, and the certainty is what it gets wrong most.
Step 1 decides that one question against an explicit ontology, so step 2 cannot
silently negate a finding, and the lesions also stop it from inventing findings
that are not in the text. Step 2 is then only asked what the report says ABOUT
each lesion.

The output is the same schema as RadGraph, so it goes straight into
kg_precision_recall.py as --model-kg:

    {"0": {"text": "...", "entities": {"1": {"tokens": "...",
                                             "label": "Observation::definitely present",
                                             "start_ix": 4, "end_ix": 4,
                                             "relations": [["located_at", "3"]]}}}}

Every span is validated against the report: indices are trusted only when the
tokens at those positions really are the span, otherwise the span is re-located,
and a span that is nowhere in the report is dropped. Anchors that step 2 forgets
are added back as isolated Observation entities, so a finding found in step 1 is
never lost in step 2.

Usage:
    # both steps, one command
    python llm_radgraph_kg_2step.py --input chexbert_test_set.json \
        --tokens-from chexbert_test_set_modern_radgraph_xl.json \
        --few-shot-from chexbert_test_set_radgraph.json \
        --ontology ontology.json --rules certainty_rules.json \
        --model qwen3:8b --out llm_kg_qwen_2step.json --limit 20

    # step 1 already run with detect_abnormalities_llm.py: reuse it
    python llm_radgraph_kg_2step.py --input chexbert_test_set.json \
        --tokens-from chexbert_test_set_modern_radgraph_xl.json \
        --few-shot-from chexbert_test_set_radgraph.json \
        --abnormalities abn_qwen.json --abnormalities-map abn_qwen_map.json \
        --model qwen3:8b --out llm_kg_qwen_2step.json

    # see what step 2 is actually asked, for one report
    python llm_radgraph_kg_2step.py ... --show-prompt --limit 1

Requirements: pip install requests
    The step-1 detector (detect_abnormalities_llm.py) must sit in the same
    folder. If you renamed it, this script finds it anyway, or you can point at
    it with --step1-module.
"""
import argparse
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests

# ---------------------------------------------------------------- step 1 module
# Step 1 lives in its own file, which this script imports. Renaming that file is
# easy to do and hard to remember, so instead of failing on the import we go and
# look for it: by name, then by content anywhere next to this script.

STEP1_NEEDS = ["FEW_SHOT_IDS", "build_prompt", "build_index", "resolve",
               "status_from_rules", "check_host", "call_ollama", "parse_json",
               "split_sentences", "load_json", "load_reports", "load_keyed",
               "build_few_shot"]


def _load_module(path):
    """Import a .py file by path, without it having to be on sys.path."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = mod
    spec.loader.exec_module(mod)
    return mod


def load_step1(explicit=None):
    """
    The step-1 module: the LLM detector, whatever it has been renamed to.

    Tried in order: the file named on the command line, the usual name, then
    every .py file beside this script, keeping the first that defines what step 2
    actually calls. A file that is missing something is reported with the names
    it lacks, which is how the keyword-only matcher gets caught when it is saved
    under the LLM one's name.
    """
    here = Path(__file__).resolve().parent
    tried = []

    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    candidates.append(here / "detect_abnormalities_llm.py")
    candidates += sorted(p for p in here.glob("*.py")
                         if p.name not in {Path(__file__).name,
                                           "detect_abnormalities_llm.py"})

    for path in candidates:
        if not path.exists():
            continue
        try:
            mod = _load_module(path)
        except Exception as exc:                 # not importable: not our file
            tried.append(f"  {path.name}: could not be imported ({str(exc)[:60]})")
            continue
        missing = [n for n in STEP1_NEEDS if not hasattr(mod, n)]
        # the names can all be there and the module still be an older version, so
        # the arguments this script passes are checked too
        if not missing:
            import inspect
            for fn, params in (("build_prompt", ["certainty", "detect"]),
                               ("build_few_shot", ["certainty"])):
                try:
                    sig = inspect.signature(getattr(mod, fn))
                except (TypeError, ValueError):
                    continue
                missing += [f"{fn}() has no '{a}' argument" for a in params
                            if a not in sig.parameters]
        if not missing:
            if path.name != "detect_abnormalities_llm.py":
                print(f"step 1 module: {path.name}")
            return mod
        tried.append(f"  {path.name}: missing {', '.join(missing[:4])}"
                     + (" ..." if len(missing) > 4 else ""))

    # when the usual file is there but out of date, that is the whole story: the
    # other .py files beside it were never meant to be the step-1 module, and
    # listing them buries the one line that matters
    named = [t for t in tried if t.lstrip().startswith("detect_abnormalities_llm.py")]
    if named:
        sys.exit(f"detect_abnormalities_llm.py is out of date.\n{named[0]}\n\n"
                 f"  {(here / 'detect_abnormalities_llm.py')}\n"
                 f"  Replace it with the current version.")
    sys.exit("could not find the step-1 module (the LLM abnormality detector).\n"
             + ("\n".join(tried[:6]) if tried else f"  no .py files beside {here}")
             + (f"\n  ... and {len(tried) - 6} other files" if len(tried) > 6 else "")
             + "\n\nPut detect_abnormalities_llm.py next to this script, or point at "
               "it with --step1-module path/to/file.py")


step1 = load_step1(next((sys.argv[i + 1] for i, a in enumerate(sys.argv)
                         if a == "--step1-module" and i + 1 < len(sys.argv)), None))


# ---------------------------------------------------------------- schema
LABELS = [
    "Anatomy::definitely present",
    "Observation::definitely present",
    "Observation::uncertain",
    "Observation::definitely absent",
]
RELATIONS = ["modify", "located_at", "suggestive_of"]

# step 1 says present / absent / uncertain; RadGraph wants the long form
STATUS_TO_LABEL = {"present": "Observation::definitely present",
                   "uncertain": "Observation::uncertain",
                   "absent": "Observation::definitely absent"}

SYSTEM_PROMPT = """You annotate radiology reports with the RadGraph schema.

The findings of the report have already been identified for you, together with
how certain each one is. They are given with the report, as ANCHORS. Your job is
the rest of the graph: the anatomy each finding sits in, the words that qualify
it, and the relations between them.

ANCHORS. Each anchor is a span of the report and a certainty. Keep every anchor
as an Observation entity, with exactly the certainty given: do not re-judge it,
do not drop it, do not merge two anchors into one. The certainty is already
decided, so a negation or a hedge in the sentence changes nothing.

OTHER ENTITIES. Beyond the anchors, an entity is a span of the report, copied
exactly as written, of one of two kinds:

- Anatomy (ANAT). Two kinds of word qualify:
  (a) the name of a body part, structure, space or cavity: "lung", "lobe",
      "pleural", "rib", "mediastinum", "bases", "diaphragm";
  (b) a word that says WHICH one, of side, level or position: "left", "right",
      "bilateral", "upper", "lower", "basilar", "retrocardiac".

- Observation (OBS). Beyond the anchors, the words that say HOW MUCH, WHAT KIND,
  HOW MANY or HOW CHANGED a finding is: "mild", "moderate", "severe", "patchy",
  "focal", "chronic", "multiple", "stable", "unchanged", "increased",
  "improvement". Each of them is an entity of its own, and carries a modify
  relation to the finding it qualifies. An OBS word that qualifies an anchor
  takes the SAME certainty as that anchor: in "no displaced rib fracture", with
  "fracture" anchored as definitely absent, "displaced" is definitely absent too.

A word that fits neither kind is left out, and most of the report is left out: a
report of 40 tokens gives 6 to 12 entities.

CERTAINTY. ANAT entities are ALWAYS definitely present: an anatomical structure
is part of the patient whatever the report says about the findings in it. So in
"no pleural effusion", "pleural" is definitely present and the anchor
"effusion" keeps the certainty it was given.

SPANS. One entity is ONE WORD, always. A phrase becomes several entities
linked by modify. "right lower lobe" is three ANAT entities: "right" modify
"lobe", "lower" modify "lobe". "progressive chronic right pneumonia" is four
entities: "progressive" modify "pneumonia", "chronic" modify "pneumonia",
"right" as ANAT, "pneumonia" located_at "right". A hyphenated word is three
tokens and therefore three entities ("right - sided"). A name of several words
is its last word, with the earlier ones modifying it: "Dobbhoff tube" is "tube"
modified by "Dobbhoff".

RELATIONS, from source to target.
- modify: (OBS, OBS) or (ANAT, ANAT) - "mild" -> "cardiomegaly", "left" -> "lung".
- located_at: (OBS, ANAT) - "opacity" -> "lobe".
- suggestive_of: (OBS, OBS) - "opacity" -> "pneumonia".
An entity may have no relation at all, and one entity may have several.

OUTPUT. Return ONLY a JSON object in the RadGraph format, no prose, no markdown
fences. The top level is "entities": a dictionary whose keys are entity ids as
strings, starting at "1" and increasing by one:
{"entities": {
   "1": {"tokens": "...", "label": "...", "start_ix": 0, "end_ix": 0,
         "relations": [["modify", "4"]]},
   "2": {"tokens": "...", "label": "...", "start_ix": 1, "end_ix": 1,
         "relations": []}}}
- "tokens": the span exactly as written in the report.
- "start_ix" / "end_ix": the index of the first and of the last token of the
  span, counting the whitespace-separated tokens of the report from 0.
  Punctuation is already separated into its own tokens. For a one-token span,
  start_ix equals end_ix.
- "relations": a list of [relation, target_entity_id] pairs, where the target id
  is a key of this same dictionary, as a string. Use an empty list when the
  entity has no outgoing relation.

Use only these labels: Anatomy::definitely present for ANAT; and
Observation::definitely present, Observation::uncertain or
Observation::definitely absent for OBS. Use only these relations: %s.
""" % ", ".join(RELATIONS)

# Report ids of the ground truth used as few-shot examples, the same ones step 1
# is taught on, so both steps see the same reports.
FEW_SHOT_IDS = [118, 4000, 343, 243, 92]


# ================================================================ slots mode
# The default. Instead of the whole graph, step 2 is asked one question per
# lesion: what characterises it. The slots come from relation_schema.json, the
# model fills them with words of the report, and the script turns them into
# entities and relations. The model therefore never writes a graph, never
# invents an id and never chooses a relation name.

def sentence_windows(tokens):
    """(sentence, first token index, last token index), one per sentence."""
    out, cursor = [], 0
    for s in step1.split_sentences(" ".join(tokens)):
        n = len(s.split())
        out.append((s, cursor, cursor + n - 1))
        cursor += n
    return out


def build_slot_prompt(schema):
    """
    The slots prompt, built on the RadGraph prompt used for the one-shot graph,
    so the model is given the same schema in the same words: the ENTITIES,
    SPANS, CERTAINTY and RELATIONS sections are the original ones, narrowed to
    the step-2 task, and only the last section differs -- it asks for the slots
    of relation_schema.json instead of a graph.

    The file holds the question and some example words per slot. Which relation
    a slot becomes, in which direction, with which entity class and which
    certainty is fixed in assemble(), because that is a decision of the schema,
    not of the model.
    """
    ANATOMY.update(w.lower() for w in schema.get("_anatomy", {}).get("words", []))

    slots = []
    for name, spec in schema.items():
        if name.startswith("_"):            # "_what" and friends are comments
            continue
        line = (f"- {name}: {spec['question']}\n"
                f"    for example: {', '.join(spec.get('examples', [])[:14])}")
        if spec.get("note"):
            line += f"\n    note: {spec['note']}"
        slots.append(line)

    nl = "\n"
    return f"""You annotate ONE SENTENCE of a radiology report with the RadGraph
schema. The findings of the sentence have already been identified, and so has
how certain each one is. You are not asked for either again: you are asked what
the sentence says ABOUT each finding.

ENTITIES. An entity is a word of the sentence, copied exactly as written. There
are exactly two kinds, and a word is an entity only if it fits one of them:

- Anatomy (ANAT). Two kinds of word qualify:
  (a) the name of a body part, structure, space or cavity: "lung", "lobe",
      "pleural", "rib", "mediastinum", "bases", "diaphragm";
  (b) a word that says WHICH one, of side, level or position: "left", "right",
      "bilateral", "upper", "lower", "basilar", "retrocardiac".

- Observation (OBS). The findings are given to you; beyond them, what qualifies
  is a word that says HOW MUCH, WHAT KIND, HOW MANY or HOW CHANGED a finding is:
  "mild", "moderate", "severe", "patchy", "focal", "chronic", "multiple",
  "stable", "unchanged", "increased", "improvement".

A word that fits neither kind is left out, and most of the sentence is left out.

SPANS. One entity is ONE WORD, always. A phrase becomes several entities: "left
lower lobe" is the anatomy "lobe" with the modifiers "left" and "lower", not one
entry. A name of several words is its last word, with the earlier ones
modifying it: "costophrenic angle" is "angle" modified by "costophrenic".

CERTAINTY. Already decided, for every finding, and given with it. Do not
re-judge it: a negation or a hedge in the sentence changes nothing here. ANAT
entities are ALWAYS definitely present - an anatomical structure is part of the
patient whatever the report says about the findings in it - and a word that
qualifies a finding takes that finding's certainty, so neither is yours to
choose either.

RELATIONS. You do not write them. You answer, per finding, the questions below,
and each answer becomes the relation the schema fixes for it: modify,
located_at or suggestive_of, in the direction the schema fixes.

{nl.join(slots)}

A slot you cannot fill from the sentence is left empty - that is a normal
answer, and far better than a guess.

RULES.
- Every word you write must appear in THIS SENTENCE, copied exactly as written.
  Not in the rest of the report: in this sentence. If a word is not in it, leave
  the slot empty instead.
- When the sentence holds more than one finding, each word belongs to the
  finding the sentence attaches it to, and to that one only. In "small left
  pleural effusion and patchy opacity in the right lower lobe", "small" and
  "pleural" are the effusion's, "patchy" and "lobe" are the opacity's. A word
  that applies to both ("bilateral apical scarring and thickening") is given to
  both.
- Never put a finding in its own slots.
- Do not add a diagnosis of your own: suggests is only for a link the sentence
  itself makes.
- Answer for every finding given, in the same order, and for no other.

OUTPUT. Return ONLY a JSON object, no prose, no markdown fences. The top level
is "lesions": a list with one entry per finding given, with the fields tokens,
modifiers, location and suggests; the location_modifiers of a structure go
inside its own entry of "location":
{{"lesions": [{{"tokens": "<the finding, as given>",
              "modifiers": ["..."],
              "location": [{{"anatomy": "...", "modifiers": ["..."]}}],
              "suggests": ["..."]}}]}}
- "tokens": the finding exactly as it was given to you.
- "modifiers" and "suggests": a list of single words of the sentence.
- "location": one entry per structure, each with its own "modifiers"."""


def slot_user_turn(sentence, anchors):
    """The slots-mode user message: one sentence and the lesions found in it."""
    if not anchors:
        return f"Sentence:\n{sentence}\n\nLesions: none. Return {{\"lesions\": []}}."
    lines = "\n".join(f"- \"{a['tokens']}\"  ({a['status']})" for a in anchors)
    return f"Sentence:\n{sentence}\n\nLesions to characterise:\n{lines}"


def slots_from_reference(report, tokens):
    """
    Invert a reference graph into slot answers, to use as few-shot examples.

    What the model is asked to produce is exactly what the reference graph
    already contains, read from the other side: for each Observation, the
    Observations that modify it, the Anatomy it is located_at (with the Anatomy
    words that modify it) and what it is suggestive_of. So the examples are the
    reference itself, not something written by hand.
    """
    ents = report["entities"]
    incoming = defaultdict(list)                   # target id -> [(rel, source id)]
    for eid, e in ents.items():
        for rel in e.get("relations", []) or []:
            incoming[str(rel[1])].append((rel[0], eid))

    def is_obs(eid):
        return ents[eid]["label"].startswith("Observation")

    lesions, anchors = [], []
    for eid, e in sorted(ents.items(), key=lambda kv: kv[1]["start_ix"]):
        if not is_obs(eid):
            continue
        # a lesion is an Observation that is not itself a modifier of another one
        if any(rel == "modify" for rel, _ in
               [(r[0], r[1]) for r in e.get("relations", []) or []]):
            continue

        modifiers = [ents[s]["tokens"] for rel, s in incoming.get(eid, [])
                     if rel == "modify" and is_obs(s)]
        location = []
        for rel in e.get("relations", []) or []:
            if rel[0] != "located_at":
                continue
            tgt = str(rel[1])
            if tgt not in ents:
                continue
            location.append({
                "anatomy": ents[tgt]["tokens"],
                "modifiers": [ents[s]["tokens"] for r, s in incoming.get(tgt, [])
                              if r == "modify" and not is_obs(s)]})
        suggests = [ents[str(rel[1])]["tokens"] for rel in e.get("relations", []) or []
                    if rel[0] == "suggestive_of" and str(rel[1]) in ents]

        lesions.append({"tokens": e["tokens"], "modifiers": modifiers,
                        "location": location, "suggests": suggests})
        anchors.append({"tokens": e["tokens"],
                        "status": {"definitely present": "present",
                                   "uncertain": "uncertain",
                                   "definitely absent": "absent"}.get(
                            e["label"].partition("::")[2], "present"),
                        "start_ix": e["start_ix"]})
    return anchors, lesions


def build_slot_few_shot(ground_truth, reference, ids, max_pairs=8):
    """
    Few-shot pairs for slots mode, mined from the reference graphs, ONE PER
    SENTENCE: the same shape as the real turn, so the examples also teach that
    the words come from the sentence at hand.

    A sentence with two or more lesions is worth more than one with a single
    lesion, because that is where the association goes wrong, so those come
    first.
    """
    by_text = {norm_text(r.get("text")): pos for pos, r in enumerate(reference)}
    candidates, positions = [], set()
    for rid in ids:
        report = ground_truth.get(str(rid))
        if report is None:
            print(f"few-shot: id {rid} not in the ground truth, skipped")
            continue
        pos = by_text.get(norm_text(report.get("text")))
        if pos is None:
            print(f"few-shot: id {rid} has no matching text in --tokens-from, skipped")
            continue
        tokens = reference[pos]["text"].split()
        anchors, lesions = slots_from_reference(report, tokens)
        positions.add(pos)

        for sentence, start, end in sentence_windows(tokens):
            keep = [(a, l) for a, l in zip(anchors, lesions)
                    if start <= a["start_ix"] <= end]
            if not keep:
                continue
            candidates.append((len(keep),
                               slot_user_turn(sentence, [a for a, _ in keep]),
                               json.dumps({"lesions": [l for _, l in keep]},
                                          ensure_ascii=False)))

    if not candidates:
        sys.exit("no usable few-shot examples for slots mode: check --few-shot-from, "
                 "--tokens-from and --few-shot-ids")
    candidates.sort(key=lambda c: -c[0])          # several lesions first
    return [(u, a) for _n, u, a in candidates[:max_pairs]], positions


ANATOMY = set()          # filled from relation_schema.json by build_slot_prompt


def is_anatomy(word):
    return word.lower().strip(" .,;:") in ANATOMY


def assemble(tokens, batches, sweep_anatomy=True, link_anatomy=True):
    """
    Turn the filled slots into one RadGraph graph for the whole report.

    `batches` is one entry per sentence: (window, anchors, filled), where window
    is the (first, last) token index of that sentence. A slot word is looked for
    INSIDE that window only, so a lesion can never be given an anatomy from
    another sentence, and the occurrence chosen is the one closest to the lesion.
    A word that is not in the sentence is dropped.

    Each distinct span becomes one entity, reused when two lesions in the same
    sentence point at the same anatomy, and the relations are the ones the schema
    fixes -- so no relation here comes from the model.

    Returns (entities, dropped, added) where `added` counts the lesions step 2
    did not answer for and that were kept as isolated nodes.
    """
    entities, by_span = {}, {}
    dropped = added = 0

    def place(surface, near_ix, window):
        """The occurrence of `surface` inside the sentence, closest to the lesion."""
        target = [t.lower().strip(".,;:") for t in str(surface).split()]
        if not target:
            return None
        lo, hi = window
        low = [t.lower().strip(".,;:") for t in tokens]
        hits = [i for i in range(lo, min(hi + 1, len(low)) - len(target) + 1)
                if low[i:i + len(target)] == target]
        if not hits:
            return None
        start = min(hits, key=lambda h: abs(h - near_ix))
        return start, start + len(target) - 1

    def overlaps(a, b):
        """True when two spans share a token: the same word cannot be both the
        lesion and something that characterises it."""
        return a[0] <= b[1] and b[0] <= a[1]

    def token_entity(ix, label, head=False):
        """
        One entity per token position, created once.

        A word of the anatomy list is Anatomy whatever slot it came from: when a
        finding of several words is split -- "pleural effusion" -- the words
        before the head are anatomy, not observations. The head itself keeps the
        label it was given, or a finding would become an Anatomy entity with
        located_at edges coming out of it.
        """
        if not head and is_anatomy(tokens[ix]):
            label = "Anatomy::definitely present"
        if ix in by_span:
            return by_span[ix]
        eid = str(len(entities) + 1)
        entities[eid] = {"tokens": tokens[ix], "label": label,
                         "start_ix": ix, "end_ix": ix, "relations": []}
        by_span[ix] = eid
        return eid

    def entity(span, label):
        """
        One entity per WORD. A span of several tokens becomes one entity per
        token: the last one is the head, the ones before it attach to it, which
        is how RadGraph writes "right lower lobe" -- three entities, not one.
        Returns the head id.

        WHICH edge depends on the two labels, and getting it wrong was the
        largest single error of this script. A word of the anatomy lexicon in
        front of an observation -- "pleural effusion", "right pneumonia" -- is
        NOT a modifier of the finding: the reference writes
        effusion --located_at--> pleural. Measured over the whole of
        chexbert_test_set_modern_radgraph_xl.json:

            ANAT --modify-----> OBS         2 edges of 8138   ( 0.0%)
            OBS  --located_at-> ANAT     2795 edges           (34.3%)

        and of the 1590 pairs "anatomy word immediately followed by observation
        word", 92.5% carry OBS --located_at--> ANAT and none carry the reverse.
        Emitting modify here cost 1105 false edges and 1299 missing ones at the
        same time -- one mistake paid for twice.
        """
        head = token_entity(span[1], label, head=True)
        head_is_obs = entities[head]["label"].startswith("Observation")
        for ix in range(span[1] - 1, span[0] - 1, -1):
            sub = token_entity(ix, label)
            if head_is_obs and entities[sub]["label"].startswith("Anatomy"):
                link(head, "located_at", sub)
            else:
                link(sub, "modify", head)
        return head

    def link(src, rel, tgt):
        if src and tgt and src != tgt and [rel, tgt] not in entities[src]["relations"]:
            entities[src]["relations"].append([rel, tgt])

    for window, anchors, filled in batches:
        # The answers are matched to the lesions BY ORDER, which is the order the
        # question was asked in, falling back to the text when the model answers
        # out of order or skips one. Keying them by the lesion's words instead
        # would collapse a finding the sentence states twice -- "chronic right
        # pneumonia , could be exogenous lipoid pneumonia" -- so both lesions
        # would read the second answer and share its modifiers.
        answers = [l for l in ((filled or {}).get("lesions", []) or [])
                   if isinstance(l, dict)]
        spent = set()

        def answer_for(i, anchor):
            want = anchor["tokens"].lower().strip()
            if i < len(answers) and i not in spent and \
                    str(answers[i].get("tokens", "")).lower().strip() == want:
                spent.add(i)
                return answers[i]
            for j, cand in enumerate(answers):       # out of order: by the words
                if j not in spent and \
                        str(cand.get("tokens", "")).lower().strip() == want:
                    spent.add(j)
                    return cand
            if i < len(answers) and i not in spent:  # one was renamed: by position
                spent.add(i)
                return answers[i]
            return None

        for n_a, a in enumerate(anchors):
            span = place(a["tokens"], a.get("start_ix") or window[0], window)
            if span is None:
                dropped += 1
                continue
            obs_label = STATUS_TO_LABEL[a["status"]]
            lesion_id = entity(span, obs_label)

            answer = answer_for(n_a, a)
            if answer is None:
                added += 1                  # the lesion stays, with nothing on it
                continue

            # modifiers of the lesion: same certainty as the lesion
            for w in answer.get("modifiers", []) or []:
                s = place(w, span[0], window)
                if s is None or overlaps(s, span):
                    dropped += 1
                    continue
                link(entity(s, obs_label), "modify", lesion_id)

            # where it is, and which one of that structure
            for loc in answer.get("location", []) or []:
                if isinstance(loc, str):
                    loc = {"anatomy": loc, "modifiers": []}
                if not isinstance(loc, dict):
                    dropped += 1
                    continue
                s = place(loc.get("anatomy", ""), span[0], window)
                if s is None or overlaps(s, span):
                    dropped += 1
                    continue
                anat_id = entity(s, "Anatomy::definitely present")
                link(lesion_id, "located_at", anat_id)
                for w in loc.get("modifiers", []) or []:
                    sm = place(w, s[0], window)
                    if sm is None or overlaps(sm, s):
                        dropped += 1
                        continue
                    link(entity(sm, "Anatomy::definitely present"), "modify", anat_id)

            # what it points at: uncertain, because the report is reading evidence
            for w in answer.get("suggests", []) or []:
                s = place(w, span[0], window)
                if s is None or overlaps(s, span):
                    dropped += 1
                    continue
                link(lesion_id, "suggestive_of", entity(s, "Observation::uncertain"))

    # The anatomy the model was never asked about. Step 2 only ever names the
    # anatomy a finding sits in, so a sentence with no finding -- "the lungs are
    # clear", "the cardiomediastinal silhouette is normal" -- reaches the graph
    # empty, and anatomy is 46% of what the reference annotates. Sweeping the
    # sentence for the words of the lexicon costs nothing in precision (measured:
    # 0.760 -> 0.767) and takes entity recall from 0.471 to 0.662, because a word
    # of that list in a radiology sentence is almost always annotated as anatomy.
    if sweep_anatomy and ANATOMY:
        for window, _anchors, _filled in batches:
            for ix in range(window[0], min(window[1] + 1, len(tokens))):
                if ix not in by_span and is_anatomy(tokens[ix]):
                    token_entity(ix, "Anatomy::definitely present", head=True)

    # The sweep put the anatomy in the graph and left it there, unconnected:
    # 1660 anatomy entities with no edge at all, 1174 of which the reference
    # does connect. In the reference 94.6% of anatomy entities carry an edge.
    # Two positional rules recover most of that, and both were measured on
    # RadGraph-XL before being put here, because a rule that adds edges below
    # the pipeline's current relation precision (0.35) makes the score worse.

    def is_anat_entity(ix):
        return ix in by_span and entities[by_span[ix]]["label"].startswith("Anatomy")

    def is_obs_entity(ix):
        return ix in by_span and entities[by_span[ix]]["label"].startswith("Observation")

    if link_anatomy:
        # (1) a run of adjacent anatomy words: every word modifies the LAST one.
        # "left lower lobe" is left --modify--> lobe and lower --modify--> lobe.
        # Measured on the 2065 non-final words of such runs: 64.6% point at the
        # last word of the run, 6.8% at another word of it, 27.6% carry no edge.
        # So the rule is right about two times in three -- well above the 0.35
        # it is being averaged into. An earlier test rejected this chaining
        # because precision fell 0.36 -> 0.31, but that test ran with the
        # ANAT--modify-->OBS bug still in place, so its denominator was full of
        # false edges; the measurement above replaces it.
        ix = 0
        while ix < len(tokens):
            if not is_anat_entity(ix):
                ix += 1
                continue
            run = [ix]
            while ix + 1 < len(tokens) and is_anat_entity(ix + 1):
                ix += 1
                run.append(ix)
            ix += 1
            for j in run[:-1]:
                link(by_span[j], "modify", by_span[run[-1]])

        # (2) anatomy IMMEDIATELY BEFORE an observation: the observation is
        # located_at it. Only offset -1, and that restriction is the whole
        # point. Measured by offset, over same-sentence pairs of an observation
        # and the head of an anatomy run:
        #
        #     offset -1   1590 pairs   92.5% carry located_at
        #     offset -2    381 pairs   22.6%
        #     offset -3    571 pairs   14.9%
        #     offset +1    508 pairs    5.9%
        #
        # There is no gradual decay, there is a cliff. As whole rules over the
        # 2798 gold located_at edges: offset -1 alone gives P 0.925 / R 0.525,
        # "nearest head before, within 3" P 0.651 / R 0.582, and "nearest head
        # anywhere in the sentence" P 0.388 / R 0.713. Only the first is worth
        # having at this stage; the others buy recall at a precision the
        # pipeline cannot afford yet.
        #
        # An anatomy word at offset -1 from an observation is necessarily the
        # head of its run -- the token after it is the observation, not more
        # anatomy -- so no extra check is needed here.
        for ix in range(1, len(tokens)):
            if is_obs_entity(ix) and is_anat_entity(ix - 1):
                link(by_span[ix], "located_at", by_span[ix - 1])

    return entities, dropped, added


# ---------------------------------------------------------------- loading
def load_reports(path):
    return step1.load_reports(path)


def norm_text(t):
    return re.sub(r"\s+", "", t or "").lower()


def load_keyed(path):
    return step1.load_keyed(path)


# ---------------------------------------------------------------- few-shot
def anchors_of_reference(report, tokens):
    """
    The anchors a perfect step 1 would have produced for a reference report:
    its Observation entities, with their certainty. Used to build few-shot
    examples whose anchors look exactly like the ones step 2 will be given.
    """
    out = []
    for e in report["entities"].values():
        head, _, certainty = e["label"].partition("::")
        if head.startswith("Observation") and certainty in (
                "definitely present", "uncertain", "definitely absent"):
            out.append({"tokens": e["tokens"],
                        "status": {"definitely present": "present",
                                   "uncertain": "uncertain",
                                   "definitely absent": "absent"}[certainty],
                        "start_ix": e["start_ix"]})
    return sorted(out, key=lambda a: a["start_ix"])


def build_few_shot(ground_truth, reference, ids):
    """
    Few-shot pairs from the ground truth, looked up by REPORT ID.

    The user turn has the same shape as the real one: the report plus its
    anchors. The assistant turn is the reference graph, so the examples teach
    exactly the step-2 task -- fill the anatomy and the relations around anchors
    that are already decided.

    Returns the pairs and the positions of those reports in the reference, so
    they can be skipped during the run.
    """
    by_text = {norm_text(r.get("text")): pos for pos, r in enumerate(reference)}
    pairs, positions = [], set()
    for rid in ids:
        report = ground_truth.get(str(rid))
        if report is None:
            print(f"few-shot: id {rid} not in the ground truth, skipped")
            continue
        pos = by_text.get(norm_text(report.get("text")))
        if pos is None:
            print(f"few-shot: id {rid} has no matching text in --tokens-from, skipped")
            continue

        tokens = reference[pos]["text"].split()
        entities, ok = {}, True
        for eid, e in report["entities"].items():
            span = " ".join(tokens[e["start_ix"]:e["end_ix"] + 1])
            if span.lower() != e["tokens"].lower():
                print(f"few-shot: id {rid} entity {eid} '{e['tokens']}' "
                      f"does not match '{span}', report skipped")
                ok = False
                break
            entities[eid] = {"tokens": e["tokens"], "label": e["label"],
                             "start_ix": e["start_ix"], "end_ix": e["end_ix"],
                             "relations": [[r[0], str(r[1])] for r in e.get("relations", [])]}
        if not ok or not entities:
            continue

        pairs.append((user_turn(" ".join(tokens), anchors_of_reference(report, tokens)),
                      json.dumps({"entities": entities}, ensure_ascii=False)))
        positions.add(pos)

    if not pairs:
        sys.exit("no usable few-shot examples: check --few-shot-from, --tokens-from "
                 "and --few-shot-ids")
    return pairs, positions


def user_turn(text, anchors):
    """The step-2 user message: the report, then the anchors step 1 found."""
    if anchors:
        lines = "\n".join(f"- \"{a['tokens']}\"  ->  {a['status']}" for a in anchors)
        block = f"\n\nAnchors (span -> certainty), keep every one of them:\n{lines}"
    else:
        block = ("\n\nAnchors: none were found in this report. Annotate the "
                 "anatomy and any finding you see yourself.")
    return f"Report:\n{text}{block}"


# ---------------------------------------------------------------- step 1
def detect_anchors(text, tokens, base_messages, args, ontology,
                   mention_index, unmention_index, rules):
    """
    Run step 1 over the sentences of one report and return its anchors, each
    with the token index where its span starts, so the order is the report's.
    """
    anchors = []
    for sid, (sentence, start, end) in enumerate(sentence_windows(tokens)):
        # positions already taken in this sentence, so a finding the report
        # states twice -- "chronic right pneumonia , could be exogenous lipoid
        # pneumonia" -- lands on its own token each time instead of both
        # collapsing onto the first occurrence and being deduplicated into one
        taken = set()
        messages = base_messages + [{"role": "user", "content": f"Sentence:\n{sentence}"}]
        parsed = {"findings": []}
        for attempt in range(args.retries):
            try:
                parsed = step1.parse_json(step1.call_ollama(
                    messages, args.step1_model or args.model, args.host,
                    args.timeout, args.num_ctx, args.keep_alive))
                break
            except Exception as exc:
                print(f"  step1 S{sid}: attempt {attempt + 1} failed ({str(exc)[:90]})")
                time.sleep(3)

        for f in parsed.get("findings", []) or []:
            if not isinstance(f, dict):
                continue
            span = str(f.get("tokens", "")).strip()
            label, _why = step1.resolve(str(f.get("abnormality", "")).strip(), span,
                                        sentence, ontology, mention_index,
                                        unmention_index)
            said = str(f.get("status", "")).strip().lower()
            by_rules = step1.status_from_rules(span, sentence, label or "", rules)
            if args.certainty == "rules":
                status = by_rules or rules.get("_default", "present")
            else:
                status = said or "present"
            if not label or status not in STATUS_TO_LABEL:
                continue
            span_ix = find_span(tokens[start:end + 1], span, 1, taken)
            here = start + span_ix[0] if span_ix else start
            taken.add(span_ix[0] if span_ix else 0)
            anchors.append({"tokens": span, "status": status, "label": label,
                            "sentence_id": sid, "start_ix": here})

    # one anchor per span: if two sentences report the same words, keep both,
    # but never the same span twice in the same sentence
    seen, out = set(), []
    for a in sorted(anchors, key=lambda a: a["start_ix"]):
        key = (a["start_ix"], a["tokens"].lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out


def anchors_from_file(path, map_path):
    """
    Anchors from a detect_abnormalities_llm.py run: {report_index: [anchor]}.

    That file stores the span and the status but not the label, which lives in
    the <out>_map.json; the label is only used for reporting here, so a missing
    map is not a problem.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    labels = {}
    if map_path and Path(map_path).exists():
        for span, counts in json.loads(Path(map_path).read_text(encoding="utf-8")).items():
            labels[span] = max(counts, key=counts.get)

    out = {}
    for key, report in data.items():
        anchors = []
        for sid, s in enumerate(report.get("sentences", [])):
            for e in s.get("entities", []):
                anchors.append({"tokens": e["tokens"], "status": e["status"],
                                "label": labels.get(e["tokens"].lower(), ""),
                                "sentence_id": s.get("sentence_id", sid),
                                "start_ix": None})
        out[str(key)] = anchors
    return out


# ---------------------------------------------------------------- backends
def call_ollama(messages, model, host, timeout, num_ctx, num_predict, keep_alive):
    payload = {
        "model": model, "messages": messages, "stream": False,
        "format": "json", "keep_alive": keep_alive,
        "think": False,          # reasoning models: no chain of thought before the JSON
        "options": {"temperature": 0, "num_ctx": num_ctx, "num_predict": num_predict},
    }
    r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    if r.status_code == 400 and "think" in r.text.lower():
        payload.pop("think")     # model does not support the flag
        r = requests.post(f"{host}/api/chat", timeout=timeout, json=payload)
    r.raise_for_status()
    return r.json()["message"]["content"]


def parse_json(raw):
    return step1.parse_json(raw)


# ---------------------------------------------------------------- alignment
def find_span(tokens, surface, occurrence, used):
    """
    Locate the nth occurrence of `surface` in `tokens`, returning
    (start_ix, end_ix) or None. Falls back to the first unused occurrence.
    """
    target = [t.lower().strip(".,;:") for t in surface.split()]
    if not target:
        return None
    lowered = [t.lower().strip(".,;:") for t in tokens]
    hits = [i for i in range(len(lowered) - len(target) + 1)
            if lowered[i:i + len(target)] == target]
    if not hits:
        return None
    idx = occurrence - 1 if 0 <= occurrence - 1 < len(hits) else 0
    if hits[idx] in used:
        for h in hits:
            if h not in used:
                idx = hits.index(h)
                break
    start = hits[idx]
    return start, start + len(target) - 1


def normalise_entities(parsed):
    """Accept the dict the prompt asks for, and a plain list as a fallback."""
    ents = parsed.get("entities", parsed) if isinstance(parsed, dict) else parsed
    if isinstance(ents, dict):
        return [(str(k), v) for k, v in ents.items() if isinstance(v, dict)]
    if isinstance(ents, list):
        return [(str(i + 1), v) for i, v in enumerate(ents) if isinstance(v, dict)]
    return []


def to_radgraph(tokens, parsed, anchors):
    """
    Validate the model's RadGraph JSON against the report, then enforce step 1.

    * indices are trusted only when the tokens at those positions really are the
      span the model reported; otherwise the span is re-located, and a span that
      is nowhere in the report is dropped, with the relations pointing at it;
    * an entity whose span is an anchor gets the anchor's certainty, whatever the
      model said: that is what makes step 1 binding;
    * an anchor the model left out is added as an isolated Observation entity, so
      step 2 cannot lose a finding step 1 found.

    Returns (entities, dropped, fixed, forced, added).
    """
    raw = normalise_entities(parsed)
    by_pos = {}
    for a in anchors:
        span = find_span(tokens, a["tokens"], 1, set())
        if span:
            by_pos[span] = a["status"]

    entities, mapping, used = {}, {}, set()
    dropped = fixed = forced = added = 0

    for old_id, e in raw:
        surface = str(e.get("tokens", "")).strip()
        label = str(e.get("label", "")).strip()
        if not surface or label not in LABELS:
            dropped += 1
            continue

        span = None
        try:
            s_ix, e_ix = int(e["start_ix"]), int(e["end_ix"])
            if 0 <= s_ix <= e_ix < len(tokens):
                got = " ".join(t.lower().strip(".,;:") for t in tokens[s_ix:e_ix + 1])
                want = " ".join(t.lower().strip(".,;:") for t in surface.split())
                if got == want:
                    span = (s_ix, e_ix)
        except (KeyError, TypeError, ValueError):
            pass

        if span is None:                       # the model miscounted: re-locate
            span = find_span(tokens, surface, int(e.get("occurrence", 1) or 1), used)
            if span is None:
                dropped += 1                   # span is not in the report at all
                continue
            fixed += 1

        if span in by_pos:                     # step 1 decided this certainty
            want = STATUS_TO_LABEL[by_pos[span]]
            if label != want:
                label = want
                forced += 1

        used.add(span[0])
        # one entity per WORD: a multi-token span becomes its last token as the
        # head, with the earlier ones modifying it
        head_id = None
        for ix in range(span[1], span[0] - 1, -1):
            eid = str(len(entities) + 1)
            entities[eid] = {"tokens": tokens[ix], "label": label,
                             "start_ix": ix, "end_ix": ix, "relations": []}
            if head_id is None:
                head_id = eid
            else:
                entities[eid]["relations"].append(["modify", head_id])
        mapping[old_id] = head_id

    for old_id, e in raw:
        src = mapping.get(old_id)
        if not src:
            continue
        for rel in e.get("relations", []) or []:
            try:
                rel_type, target = str(rel[0]).strip(), mapping.get(str(rel[1]))
            except (IndexError, TypeError):
                dropped += 1
                continue
            if rel_type in RELATIONS and target and target != src:
                entities[src]["relations"].append([rel_type, target])
            else:
                dropped += 1

    # anchors the model forgot: add them, unconnected
    present = {(e["start_ix"], e["end_ix"]) for e in entities.values()}
    for span, status in by_pos.items():
        if span in present:
            continue
        new_id = str(len(entities) + 1)
        entities[new_id] = {"tokens": " ".join(tokens[span[0]:span[1] + 1]),
                            "label": STATUS_TO_LABEL[status],
                            "start_ix": span[0], "end_ix": span[1], "relations": []}
        added += 1

    return entities, dropped, fixed, forced, added


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="JSON with the report texts")
    ap.add_argument("--tokens-from", required=True,
                    help="reference KG JSON whose tokenisation to reuse")
    ap.add_argument("--out", required=True, help="output JSON, same schema as RadGraph")
    ap.add_argument("--model", required=True, help="ollama model for step 2")
    ap.add_argument("--step1-model", help="a different model for step 1 (default: --model)")
    ap.add_argument("--host", default="http://localhost:11434")

    ap.add_argument("--mode", choices=["slots", "graph"], default="slots",
                    help="slots: ask what characterises each lesion and assemble the "
                         "graph here (default); graph: ask the model for the graph itself")
    ap.add_argument("--step1-module",
                    help="path to the step-1 detector, if it is not beside this script")
    ap.add_argument("--ontology", default="ontology.json")
    ap.add_argument("--rules", default="certainty_rules.json")
    ap.add_argument("--relation-schema", default="relation_schema.json",
                    help="the slots a lesion is characterised by (slots mode)")
    ap.add_argument("--abnormalities",
                    help="step-1 output to reuse instead of running it again")
    ap.add_argument("--abnormalities-map",
                    help="the <out>_map.json of that run (optional, for reporting)")
    ap.add_argument("--anatomy", choices=["sweep", "slots"], default="sweep",
                    help="sweep (default): the script also emits every anatomy word "
                         "of the sentence, not only the ones a finding points at; "
                         "slots: only what step 2 named")
    ap.add_argument("--no-link-anatomy", action="store_true",
                    help="do not connect the swept anatomy: no modify inside a run "
                         "of adjacent anatomy words, and no located_at from an "
                         "observation to the anatomy word just before it. Both rules "
                         "are on by default and were measured against RadGraph-XL "
                         "(0.646 and 0.925 precision); this flag is for reproducing "
                         "the ablation, not for normal use")
    ap.add_argument("--detect", choices=["open", "ontology"], default="open",
                    help="what step 1 may detect: any finding (default) or only the "
                         "21 REFLACX labels")
    ap.add_argument("--certainty", choices=["rules", "llm"], default="rules",
                    help="who decides the certainty in step 1: the measured rules "
                         "(default, 0.896) or the model (kept for the comparison)")
    ap.add_argument("--no-step1", action="store_true",
                    help="run step 2 with no anchors at all, for the ablation")

    ap.add_argument("--few-shot-from", required=True,
                    help="ground-truth JSON the few-shot examples are taken from")
    ap.add_argument("--few-shot-ids", nargs="*", type=int, default=FEW_SHOT_IDS)
    ap.add_argument("--step1-few-shot-ids", nargs="*", type=int, default=step1.FEW_SHOT_IDS)

    ap.add_argument("--limit", type=int, help="only the first N reports")
    ap.add_argument("--skip", nargs="*", type=int, default=[], help="report ids to skip")
    ap.add_argument("--num-ctx", type=int, default=8192)
    ap.add_argument("--num-predict", type=int, default=3000)
    ap.add_argument("--keep-alive", default="30m")
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--resume", action="store_true", help="keep reports already in --out")
    ap.add_argument("--show-prompt", action="store_true",
                    help="print the step-2 prompt, the examples and the first report, then exit")
    args = ap.parse_args()

    try:
        step1.check_host(args.host, args.model)
        if args.step1_model and args.step1_model != args.model:
            step1.check_host(args.host, args.step1_model)
    except step1.OllamaUnreachable as exc:
        raise SystemExit(str(exc))

    reports = load_reports(args.input)
    reference = load_reports(args.tokens_from)

    # ---- step 1 setup
    ontology = step1.load_json(args.ontology)
    rules = step1.load_json(args.rules)
    mention_index, unmention_index = step1.build_index(ontology)
    step1_base, precomputed = [], None
    if args.no_step1:
        print("step 1: disabled (--no-step1), step 2 runs without anchors")
    elif args.abnormalities:
        precomputed = anchors_from_file(args.abnormalities, args.abnormalities_map)
        print(f"step 1: reusing {args.abnormalities} "
              f"({sum(len(v) for v in precomputed.values())} anchors)")
    else:
        step1_base = [{"role": "system",
                       "content": step1.build_prompt(ontology, rules, args.certainty,
                                                     args.detect)}]
        for u, a in step1.build_few_shot(args.step1_few_shot_ids, args.few_shot_from,
                                         args.tokens_from, ontology,
                                         mention_index, unmention_index,
                                         args.certainty):
            step1_base += [{"role": "user", "content": u},
                           {"role": "assistant", "content": a}]
        print(f"step 1: {args.step1_model or args.model}, "
              f"{(len(step1_base) - 1) // 2} few-shot examples")

    # ---- step 2 setup
    ground_truth = load_keyed(args.few_shot_from)
    if args.mode == "slots":
        schema = step1.load_json(args.relation_schema)
        system_prompt = build_slot_prompt(schema)
        few_shot, few_shot_positions = build_slot_few_shot(
            ground_truth, reference, args.few_shot_ids)
    else:
        system_prompt = SYSTEM_PROMPT
        few_shot, few_shot_positions = build_few_shot(
            ground_truth, reference, args.few_shot_ids)
    print(f"step 2: {args.model}, mode {args.mode}, "
          f"{len(few_shot)} few-shot examples")
    base_messages = [{"role": "system", "content": system_prompt}]
    for u, a in few_shot:
        base_messages += [{"role": "user", "content": u},
                          {"role": "assistant", "content": a}]

    skip = set(args.skip) | few_shot_positions
    if args.limit:
        reports = reports[:args.limit]

    out_path = Path(args.out)
    result = {}
    if args.resume and out_path.exists():
        result = json.loads(out_path.read_text(encoding="utf-8"))
        print(f"resuming: {len(result)} reports already done")

    # step 1 is written out as it runs, in the same shape detect_abnormalities_llm
    # produces, so it can be inspected, evaluated on its own, or fed back with
    # --abnormalities instead of being computed again
    step1_path = out_path.with_name(out_path.stem + "_step1.json")
    step1_out = {} if (precomputed is None and not args.no_step1) else None
    step1_map = defaultdict(lambda: defaultdict(int))

    totals = defaultdict(int)
    transcript_fails = 0
    t_start = time.time()

    for i, report in enumerate(reports):
        if str(i) in result or i in skip:
            continue
        text = report.get("text", "")

        # tokenisation: reuse the reference's, so the spans are comparable
        tokens = text.split()
        text_out = text
        if i < len(reference) and norm_text(reference[i].get("text")) == norm_text(text):
            tokens = reference[i]["text"].split()
            text_out = reference[i]["text"]
        else:
            print(f"R{i}: text differs from the reference, using whitespace tokens")

        t0 = time.time()

        # ---- step 1
        if args.no_step1:
            anchors = []
        elif precomputed is not None:
            anchors = precomputed.get(str(i), [])
        else:
            anchors = detect_anchors(text_out, tokens, step1_base, args, ontology,
                                     mention_index, unmention_index, rules)
        totals["anchors"] += len(anchors)
        if step1_out is not None:                  # o passo 1, gravado tal como corre
            step1_out[str(i)] = {
                "text": text_out,
                "sentences": [
                    {"sentence_id": sid, "text": sent,
                     "entities": [{"tokens": a["tokens"], "status": a["status"]}
                                  for a in anchors if a.get("sentence_id") == sid]}
                    for sid, (sent, _s, _e) in enumerate(sentence_windows(tokens))]}
            for a in anchors:
                if a.get("label"):
                    step1_map[a["tokens"].lower()][a["label"]] += 1

        # ---- step 2: one call per sentence in slots mode, one per report in
        # graph mode. Per sentence is what keeps each word with its own lesion:
        # the model only ever sees the sentence the lesion is in.
        windows = sentence_windows(tokens)
        if args.mode == "slots":
            calls = []
            for sid, (sentence, start, end) in enumerate(windows):
                here = [a for a in anchors if a.get("sentence_id") == sid
                        or (a.get("sentence_id") is None
                            and start <= (a.get("start_ix") or -1) <= end)]
                if here:
                    calls.append(((start, end), here,
                                  slot_user_turn(sentence, here)))
        else:
            calls = [((0, len(tokens) - 1), anchors,
                      user_turn(" ".join(tokens), anchors))]

        if args.show_prompt:
            print(system_prompt)
            print("\n--- few-shot ---")
            for u, a in few_shot:
                print(f"\n{u}\n-> {a[:400]}{'...' if len(a) > 400 else ''}")
            print(f"\n--- this report, {len(calls)} call(s) ---")
            for _w, _a, content in calls:
                print(f"\n{content}")
            return

        batches = []
        for n, (window, here, content) in enumerate(calls):
            messages = base_messages + [{"role": "user", "content": content}]
            parsed, raw = None, ""
            for attempt in range(args.retries):
                try:
                    raw = call_ollama(messages, args.model, args.host, args.timeout,
                                      args.num_ctx, args.num_predict, args.keep_alive)
                    parsed = parse_json(raw)
                    break
                except Exception as exc:
                    if raw:
                        Path(f"debug_R{i}_S{n}_attempt{attempt + 1}.txt").write_text(
                            raw, encoding="utf-8")
                    wait = 30 if "rate" in str(exc).lower() else 5
                    print(f"R{i}.S{n}: attempt {attempt + 1} failed "
                          f"({str(exc)[:110]}), waiting {wait}s")
                    time.sleep(wait)
            if parsed is None:
                print(f"R{i}.S{n}: FAILED after {args.retries} attempts")
                transcript_fails += 1
                parsed = {"entities": {}} if args.mode == "graph" else {"lesions": []}
            batches.append((window, here, parsed))

        if args.mode == "slots":
            entities, dropped, added = assemble(
                tokens, batches,
                sweep_anatomy=args.anatomy == "sweep",
                link_anatomy=not args.no_link_anatomy)
            fixed = forced = 0
        else:
            _w, _a, parsed = batches[0]
            entities, dropped, fixed, forced, added = to_radgraph(tokens, parsed, anchors)
        totals["dropped"] += dropped
        totals["fixed"] += fixed
        totals["forced"] += forced
        totals["added"] += added
        result[str(i)] = {"text": text_out, "entities": entities}

        n_rel = sum(len(e["relations"]) for e in entities.values())
        extra = "".join(
            f", {n} {name}" for n, name in
            [(dropped, "dropped"), (fixed, "re-located"),
             (forced, "certainty forced"),
             (added, "lesions unanswered" if args.mode == "slots"
                     else "anchors restored")] if n)
        print(f"R{i}: {len(anchors)} anchors, {len(entities)} entities, "
              f"{n_rel} relations, {time.time() - t0:.1f}s{extra}", flush=True)

        if i % 10 == 0 or i == len(reports) - 1:
            out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                                encoding="utf-8")
            if step1_out is not None:
                step1_path.write_text(json.dumps(step1_out, ensure_ascii=False, indent=1),
                                      encoding="utf-8")

    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1),
                        encoding="utf-8")
    if step1_out is not None:
        step1_path.write_text(json.dumps(step1_out, ensure_ascii=False, indent=1),
                              encoding="utf-8")
        step1_path.with_name(step1_path.stem + "_map.json").write_text(
            json.dumps({k: dict(v) for k, v in sorted(step1_map.items())},
                       ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"step 1 written to {step1_path.resolve()}")
    print(f"\n{len(result)} reports written to {out_path.resolve()}")
    print(f"  lesions from step 1       {totals['anchors']}")
    if args.mode == "slots":
        print(f"  lesions step 2 left bare  {totals['added']}")
        print(f"  slot words not in report  {totals['dropped']}")
    else:
        print(f"  certainty forced by it    {totals['forced']}")
        print(f"  anchors step 2 forgot     {totals['added']}")
        print(f"  spans re-located          {totals['fixed']}")
        print(f"  items dropped             {totals['dropped']}")
    print(f"seconds: {time.time() - t_start:.1f}")
    print(f"transcript_fails: {transcript_fails}")


if __name__ == "__main__":
    main()