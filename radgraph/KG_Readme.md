# RadGraph

**Knowledge graphs from dictated radiology reports**

This folder turns a radiology report — typed, or dictated and transcribed — into a **RadGraph‑style knowledge graph**: the findings, the anatomy they sit in, how certain each one is, and the links between them. It runs a local LLM through [Ollama](https://ollama.com), and it is built so that the model decides as little as possible: the model says *which words are findings* and *what the report says about each one*, while the anatomy, the certainty and every link are decided by explicit, measured rules in three JSON files you can read and edit.

The output is the same JSON schema as RadGraph, so it can be scored directly against RadGraph‑XL annotations, and turned back into sentences to check how much of the report survived.

---

## Table of contents

- [How the pipeline works](#how-the-pipeline-works)
- [Who decides what](#who-decides-what)
- [Folder structure](#folder-structure)
- [Requirements](#requirements)
- [Getting started](#getting-started)
- [The three configuration files](#the-three-configuration-files)
- [Step 1 — finding the abnormalities](#step-1--finding-the-abnormalities)
- [Step 2 — building the graph](#step-2--building-the-graph)
- [How the links are made](#how-the-links-are-made)
- [Evaluation](#evaluation)
- [Diagnostics](#diagnostics)
- [Results](#results)
- [Portuguese](#portuguese)
- [Data files and the PhysioNet DUA](#data-files-and-the-physionet-dua)
- [Acknowledgements](#acknowledgements)

---

## How the pipeline works

```
report text ──► step 1: detect_abnormalities_llm.py ──► findings + certainty
                   (ontology.json, certainty_rules.json)            │
                                                                 ▼
                 step 2: generate_KG_LLM_json_lesion_relation_IDs.py ──────► knowledge graph (JSON)
                   (relation_schema.json)                        │
                                                                 ├─► kg_precision_recall.py  (vs RadGraph-XL)
                                                                 │
                                                                 └─► kgs_to_sentences.py ──► sentences.csv
                                                                          ├─► score_sentences_f1Radgraph.py
                                                                          └─► score_sentences_green.py
```

**Step 1** reads the report one sentence at a time and asks the model which spans name an abnormality. An ontology of the 21 REFLACX labels tells it what counts as one; a set of linguistic rules then decides whether each finding is *definitely present*, *uncertain* or *definitely absent*.

**Step 2** takes each finding of step 1 and asks the model four questions about it — how much, where, which side, what it suggests — answered with words that must appear in the sentence. The script turns those answers into entities and links.

Splitting the work this way exists for one reason: in a single pass the model has to decide what is a finding, how certain it is, and how everything connects at the same time, and **certainty is what it gets wrong most**. Step 1 settles that one question against an explicit ontology, so step 2 cannot silently negate a finding, and the list of findings also stops the model inventing abnormalities that are not in the text.

---

## Who decides what

This is the design in one table, and it is worth reading before the rest.

| Decision | Decided by | Where it lives |
|---|---|---|
| Which words are findings | **the model** | step 1, guided by `ontology.json` |
| Whether a finding is present / absent / uncertain | **rules** | `certainty_rules.json` |
| Which words are anatomy | **a word list** | `relation_schema.json` → `_anatomy` |
| What characterises each finding | **the model** | four questions in `relation_schema.json` |
| Which link each answer becomes, and in which direction | **the script** | `assemble()` in `generate_KG_LLM_json_lesion_relation_IDs.py` |

The model never says "link A to B". It only returns words. Which arrow a word becomes is fixed by the question it answered.

Measured on the reference, the share of the final graph that each side produces:

| | entities | links | link precision |
|---|---|---|---|
| decided by the model | 54.5% | 54.3% | 0.370 |
| decided by the script and the rules | 45.5% | 45.7% | 0.620 |

---

## Folder structure

```
radgraph/
├── ontology.json                  # the 21 REFLACX abnormalities and the phrases that name them
├── relation_schema.json           # the four questions, the anatomy word list, the word order
├── certainty_rules.json           # linguistic cues -> present / absent / uncertain
│
├── detect_abnormalities_llm.py    # STEP 1  (LLM + ontology + rules)
├── generate_KG_LLM_json_lesion_relation_IDs.py   # STEP 2 + orchestration (imports step 1)
├── build_ontology.py              # rebuilds the English side from the CheXpert phrase files
│
├── kg_precision_recall.py         # RG_E / RG_ER / RG_ĒR against the ground truth
├── kgs_to_sentences.py            # KG -> sentences (no model, no scoring)
├── score_sentences_f1Radgraph.py  # those sentences vs the report, with F1RadGraph
├── score_sentences_green.py       # those sentences vs the report, with GREEN
├── verbalize_kg_eval.py           # verbalise and score in one pass
│
├── check_certainty_rules.py       # measures every cue against RadGraph-XL, --fix rewrites
├── diagnose_relations.py          # is the loss in the entities or in the links?
├── compare_radgraph_kg.py         # two graphs -> entity and relation CSVs
├── plot_LLM_kg.py                 # one PNG per sentence, reference next to the model
│
└── chexbert_test_set*.json        # reference annotations — NOT for version control, see below
```

The one‑pass baseline — the model shown the schema and asked to write the whole graph itself — is not in this folder. The two‑step results in [Results](#results) are reported against it, so keep a copy wherever it lives.

---

## Requirements

- **Python 3.10+**
- **[Ollama](https://ollama.com)** running locally, with the model pulled:

```bash
ollama pull qwen3.6          # or gemma4:31b
ollama serve
```

```bash
pip install requests numpy pandas
# evaluation only
pip install radgraph                 # F1RadGraph (Delbrouck et al.)
pip install green-score              # GREEN (Ostmeier et al.), downloads a 7B model
# plots only
pip install matplotlib networkx
```

Everything else is the standard library. No GPU is needed for the pipeline itself; the model runs wherever Ollama runs.

---

## Getting started

> The ontology must be a **flat list of phrases** per label — that is what `detect_abnormalities_llm.py` expects, since it reads the file with a plain `load_json`. Use `ontology.json`. The bilingual `{"en": [...], "pt": [...]}` shape needs `ontology_io.py` and a `--lang` flag, which this version of the script does not have; see [Portuguese](#portuguese).

```bash
# 1. the graph, two steps in one command
python generate_KG_LLM_json_lesion_relation_IDs.py \
    --input reports.json \
    --tokens-from chexbert_test_set_modern_radgraph_xl.json \
    --few-shot-from chexbert_test_set_modern_radgraph_xl.json \
        --model qwen3.6 \
    --out llm_kg_qwen3_6.json

# 2. score it against the reference
python kg_precision_recall.py \
    --ground-truth chexbert_test_set_modern_radgraph_xl.json \
    --model-kg llm_kg_qwen3_6.json --model qwen3.6

# 3. turn the graph back into sentences and score those too
python kgs_to_sentences.py --kg llm_kg_qwen3_6.json --out sentences.csv
python score_sentences_f1Radgraph.py --sentences sentences.csv
python score_sentences_green.py --sentences sentences.csv
```

Step 2 writes three files: the graph, plus `<out>_step1.json` and `<out>_step1_map.json` with what step 1 found, so the two steps can be inspected separately without running the model again.

`--tokens-from` supplies the tokenisation the reference uses, so that `start_ix` and `end_ix` line up. Without it, every span is compared against a different tokenisation and nothing matches.

**`--resume`** continues an interrupted run from the output file. **`--limit N`** stops after N reports. **`--show-prompt`** prints the prompt and exits, which is the quickest way to see what the model is actually being asked.

---

## The three configuration files

Everything the pipeline knows about radiology is in these three files, not in the code. They are configuration and belong in version control.

### `ontology.json` — what counts as a finding

One entry per REFLACX abnormality: a definition, the phrases that name it, and the phrases that must **not** be matched even though they contain one.

```json
"Pleural effusion": {
  "definition": "fluid in the pleural space",
  "mention":   ["blunting of the costophrenic angle", "effusion",
                "fluid layering", "pleural effusion", "pleural fluid"],
  "unmention": ["pericardial effusion"]
}
```

Matching is by **whole word in either direction**, so a phrase is matched inside a longer span and a span inside a longer phrase. That is why `unmention` matters: without it, "linha" matches inside "linha média" and is read as a support device.

`build_ontology.py` regenerates this file from the CheXpert labeler phrase files.

### Phrases that had to be removed

Two labels must not share a phrase. Because matching is whole‑word in either direction, a span that hits two labels is **ambiguous and silently dropped** — it does not fall back to one of them, it disappears. Three phrases did this and were removed; they are recorded in the file's `_dropped` block so nobody puts them back:

| Removed from | Phrase | What it was breaking |
|---|---|---|
| Enlarged cardiac silhouette | `cardiac contour` | collided with `contour` |
| Wide mediastinum | `contour` | collided with `cardiac contour` |
| Wide mediastinum | `cardiac silhouette and vascularity` | **`cardiac silhouette` was dropped, losing cardiomegaly** |

The third one is worth remembering: a single overlapping phrase removed one of the commonest findings in chest radiography, with no error and nothing in the logs. After editing the phrase lists, check for new collisions before trusting a score.

> `unmention` is sparse — CheXpert only ships unmention files for a few labels. Unlike everything else here, **unmentions cannot be measured**: RadGraph‑XL carries no REFLACX labels, so there is no way to check whether a span was routed to the right one. They are clinical judgement, and belong with the radiologist review.

### `certainty_rules.json` — present, absent or uncertain

An ordered list of rules, first match wins. Each cue is a pattern where `X` stands for the finding and `Y` for any short phrase, and up to four words may sit between the parts:

```json
{ "status": "uncertain", "cues": ["no new X", "cannot exclude X", "possible X"] },
{ "status": "absent",    "cues": ["no X", "no evidence of X", "X is normal"] }
```

Narrow rules come before broad ones, so `no new X` is not read as `no X`. The default is `present`.

**The statuses are not guessed — they were measured.** `check_certainty_rules.py` matches every cue against RadGraph‑XL, reports what the gold actually says for the spans it caught, and `--fix` rewrites the file so each cue takes the status its own matches show. Cues that fire too rarely, or that disagree with themselves, are moved to a `_review` block rather than deleted.

```bash
python check_certainty_rules.py \
    --ground-truth chexbert_test_set_modern_radgraph_xl.json \
    --fix certainty_rules_measured.json --out rule_report.csv

# why one rule fires, sentence by sentence
python check_certainty_rules.py --ground-truth ... --show "no new X"
```

The script also prints the rules **as an engine** — first match wins, against the gold, as a confusion matrix — next to the "everything is present" baseline. That comparison is the number that says whether the rules earn their place.

> This measurement is **in sample**: the rules were fitted on the same file they are scored on. Split the reports in two before quoting an accuracy.

### `relation_schema.json` — the questions, the anatomy, the word order

Three things live here.

**The four questions** put to the model in step 2, each with example answers:

| Slot | Question | Becomes |
|---|---|---|
| `modifiers` | how much, what kind, how many, how changed? | word → **modify** → finding |
| `location` | where is it? | finding → **located_at** → word |
| `location_modifiers` | which one of that structure: which side, level, position? | word → **modify** → anatomy |
| `suggests` | what does it point at, as a cause or diagnosis? | finding → **suggestive_of** → word |

**`_anatomy.words`** — the anatomy lexicon, per language. This is the only place anatomy words are listed, and it does two jobs: any word on the list is an Anatomy entity whatever slot it came from, and the script sweeps each sentence for these words and emits them even when no finding points at them, so "the lungs are clear" still produces a graph.

**`_word_order`** — how the language writes a noun phrase, which decides how the links are drawn:

| | `located_at_offset` | `phrase_head` | |
|---|---|---|---|
| English | `-1` | `last` | "pleural EFFUSION", "right lower LOBE" |
| Portuguese | `+1` | `first` | "DERRAME pleural", "LOBO inferior direito" |

---

## Step 1 — finding the abnormalities

```bash
python detect_abnormalities_llm.py \
    --input reports.json --model qwen3.6 \
    --rules certainty_rules.json \
    --out abn_qwen3_6
```

Writes `abn_qwen3_6.json` (one entry per sentence with the spans found) and `abn_qwen3_6_map.json` (each span resolved to its REFLACX label).

| Option | Meaning |
|---|---|
| `--few-shot-from`, `--few-shot-ids` | reference file and report ids used as worked examples |
| `--num-ctx`, `--keep-alive`, `--timeout`, `--retries` | Ollama settings |
| `--show-prompt` | print the prompt and stop |
| `--limit N` | first N reports only |

The host is checked once at start‑up, so an unreachable Ollama fails immediately instead of retrying three times per sentence.

---

## Step 2 — building the graph

```bash
python generate_KG_LLM_json_lesion_relation_IDs.py \
    --input reports.json --tokens-from <reference>.json \
    --few-shot-from <reference>.json \
    --model qwen3.6 --out llm_kg_qwen3_6.json
```

| Option | Default | Meaning |
|---|---|---|
| `--mode` | `slots` | `slots`: the model answers the four questions and the script builds the graph. `graph`: the model writes the RadGraph JSON itself, kept for comparison |
| `--detect` | `open` | what step 1 may find: any finding, or only the 21 ontology labels |
| `--certainty` | `rules` | who decides present/absent/uncertain: the measured rules, or the model |
| `--anatomy` | `sweep` | `sweep`: the script scans each sentence for anatomy words. `slots`: only the anatomy the model named |
| `--no-link-anatomy` | off | drop the two positional rules below. For the ablation, not for normal use |
| `--no-step1` | off | reuse an existing step‑1 output (`--abnormalities`, `--abnormalities-map`) |
| `--step1-model` | = `--model` | run step 1 with a different model |
| `--resume` | off | continue from an existing output file |

In `slots` mode the few‑shot examples are **the reference graphs read backwards** — each example is the reference itself, inverted into the four answers it implies — so the model is shown exactly the behaviour it is scored against.

---

## How the links are made

Take `There is a small left pleural effusion .` Step 1 returns the finding `effusion`, present. Step 2 returns:

```json
{ "tokens": "effusion",
  "modifiers": ["small"],
  "location": [{"anatomy": "pleural", "modifiers": ["left"]}],
  "suggests": [] }
```

The script then does four things, in order.

**1. Each answer becomes its fixed link.** The table in [the three configuration files](#the-three-configuration-files) is the whole mapping. Note the directions are not symmetric: `modify` points *at* the finding, `located_at` points *away* from it. That is the RadGraph convention, not a design choice.

**2. Every answer must exist in the sentence.** The word is located inside that sentence, at the occurrence nearest the finding; if the model returned a word that is not there, the answer is dropped, and a word cannot be both the finding and what describes it. This is why the pipeline cannot invent findings or comparisons that the report does not contain.

**3. A finding of several words is split.** `pleural effusion` is two entities. The head is chosen by `phrase_head`, and the rest attach to it — but *how* depends on the classes: an anatomy word in front of a finding is not a modifier of it.

```
pleural effusion   ->   effusion --located_at--> pleural     ✓
                        pleural  --modify-----> effusion     ✗
```

**4. Two positional rules sweep the sentence.** These come from no model answer at all:

| Rule | Holds in the reference |
|---|---|
| every word of a run of adjacent anatomy words modifies the head of the run | **64.6%** (2065 cases) |
| a finding is `located_at` the anatomy word immediately beside it (`located_at_offset`) | **92.5%** (1590 cases) |

The second rule's restriction is the point: at two words away the rate falls to 22.6%. There is no gradual decay, there is a cliff.

A rule is only kept when its precision is **above what the pipeline already achieves** — otherwise adding links lowers the score. Duplicate links are ignored, so the same arrow arriving from a model answer and from a positional rule counts once.

### Checking the rules

The obvious objection is that these rules were read off the same file they are scored on. They were checked against it:

| Check | Result (English) |
|---|---|
| split‑half: fitted on A, scored on B | 0.924 / **0.925** |
| bootstrap, 400 resamples | 0.925, 95% CI [0.910, 0.938] |
| a second, independent annotation of the same reports | **0.908** |

`validate_word_order.py` performs these three checks and is **not in this folder**. It reads the rules from `_word_order` rather than from its own code, so it measures whatever the pipeline is configured to do — including Portuguese, with `--lang pt`, as soon as there is a Portuguese reference. Keep it: it is the evidence for the largest claim here.

---

## Evaluation

Two different questions, and they are not interchangeable.

### Against a reference graph

```bash
python kg_precision_recall.py --ground-truth <reference>.json \
    --model-kg llm_kg_qwen3_6.json --model qwen3.6 --append --out results.csv
```

Precision, recall and F1 at the three RadGraph reward levels: **RG_E** (entities), **RG_ER** (entities and relations), **RG_ĒR** (relations with the certainty ignored).

> Reports are matched **by id**, never by position. The pipeline skips the few‑shot reports, so a positional comparison lines every later report up against the wrong one and the scores come out roughly five times too low.

### Round trip: does the graph still carry the report?

```bash
python kgs_to_sentences.py --kg llm_kg_qwen3_6.json --out sentences.csv
python score_sentences_f1Radgraph.py --sentences sentences.csv
python score_sentences_green.py --sentences sentences.csv
```

`kgs_to_sentences.py` rebuilds a sentence from each finding and its links, with fixed rules and **no model**, so it cannot put back anything the graph lost. The sentences are then compared with the original report.

> Always score the **reference graph itself** through the same round trip, as the ceiling. It gets RG_E 0.59 and GREEN 0.61 — the verbaliser alone loses about 40%, and a model's 0.45 means nothing until it is read against that.

---

## Diagnostics

Run these before changing anything. Each one answers a question the headline score cannot.

| Script | Question it answers |
|---|---|
| `diagnose_relations.py` | Is the loss in the entities or in the links? Its **conditional recall** — of the links whose both entities were found, how many were emitted — separates the two |
| `compare_radgraph_kg.py` | The two graphs side by side, as entity and relation CSVs |
| `plot_LLM_kg.py` | One PNG per sentence, reference beside the model — often faster than reading a table |

```bash
python diagnose_relations.py --ground-truth <reference>.json --model-kg llm_kg_qwen3_6.json
python compare_radgraph_kg.py --expected <reference>.json --mine llm_kg_qwen3_6.json --out cmp
```

> `diagnose_2step.py`, `diagnose_edges.py` and `diagnose_certainty.py` are not in this folder. They answer questions this one cannot — tokenisation alignment, which assembly rule is wrong, which certainty cues are missing — and are worth keeping to hand when a score moves unexpectedly.

---

## Results

682 reports, two‑step pipeline, `--mode slots`.

| | entity P | entity R | relation P | relation R | RG_E | RG_ER | RG_ĒR | GREEN | s / report |
|---|---|---|---|---|---|---|---|---|---|
| **oracle** (reference graph through the round trip) | 1.00 | 1.00 | 1.00 | 1.00 | 0.59 | 0.51 | 0.45 | 0.61 | — |
| gemma4:31b | 0.72 | 0.64 | 0.46 | 0.44 | 0.45 | 0.41 | 0.35 | 0.49 | 21.3 |
| qwen3.6 | 0.71 | 0.62 | 0.46 | 0.43 | 0.46 | 0.41 | 0.35 | 0.51 | 8.3 |

Both models produced valid JSON for all 682 reports.

**The two models are equivalent.** They agree to within 0.01 on every column, and their GREEN error profiles differ by 0.001 on the two largest categories. qwen3.6 is 2.6× faster, which is the reason to prefer it — not a quality difference, which has not been demonstrated.

**What this says.** The relation scores rose from 0.33/0.27 to 0.46/0.44 through deterministic rules alone, with no change to the model or the prompt. That two very different models land on the same number, and that the gain came from rules, suggests the graph structure in RadGraph is largely **annotation convention** rather than clinical understanding — which is what justifies the hybrid design.

**Where the limit is now.** About a quarter of the entities produced are not in the reference, and every link touching one dies with it: the `located_at` rule measures 0.925 against reference entities but delivers 0.509 against ours. Further positional rules were measured and do not pay. 73% of the missed entities are Observations, so step‑1 detection is where the remaining margin is.

---

## Portuguese

**The graph is built on the Portuguese text, never on a translation** — each entity is a position in the transcript, and that position carries the word timestamp from the ASR, which is what lets a node be matched with the eye‑tracking. Translate first and the node points at no moment of the dictation.

> **This is prepared, not wired up.** The Portuguese terms, the anatomy list and the word order are written, but the version of `detect_abnormalities_llm.py` in this folder has no `--lang` and reads the ontology with a plain `load_json`. Running Portuguese reports today searches the English phrases against Portuguese text. To switch the pipeline on, bring back `ontology_io.py`, the bilingual ontology, and the `--lang` flag in both steps.

What is shared, and what is per language:

| Shared | Per language |
|---|---|
| the 21 concepts | how each concept is written (the ontology's `mention` lists) |
| the four questions of step 2 | the anatomy word list (`_anatomy.words`) |
| the code that builds the links | the certainty cues (`certainty_rules.json`) |
| | the word order (`_word_order`) |

```bash
python ontology_io.py ontology_bilingual.json relation_schema.json   # what each language has
```

### Status

| | |
|---|---|
| ontology surfaces | **164** Portuguese terms, both pt‑PT and pt‑BR where they differ (*fractura/fratura*, *condensação/consolidação*, *vidro despolido/vidro fosco*) — in the bilingual ontology, not in the `ontology.json` this folder uses |
| anatomy lexicon | **143** words, in `relation_schema.json` |
| word order | configured in `_word_order`, **not measured** |
| certainty rules | **not written** — still English only |
| wired into the scripts | **no** — needs `ontology_io.py` and `--lang` |

> The Portuguese `_word_order` values are a linguistic prediction, not a measurement: there is no annotated Portuguese report to measure against. Annotate a few dozen sentences and run `validate_word_order.py --lang pt` before trusting any Portuguese number. The certainty cues are the larger job — Portuguese negation and hedging are structurally different ("não se observam", "sem evidência de", "poderá corresponder a"), so they must be written and measured, not translated.

The Portuguese terms were written for this project and have **not** been checked against the Brazil–Portugal consensus on thoracic radiology terminology (see [Acknowledgements](#acknowledgements)).

---

## Data files and the PhysioNet DUA

The four `chexbert_test_set*.json` files **are in this folder**, and so are the model outputs (`llm_kg_*.json`) and the step-1 outputs (`abn_*.json`) once you run the pipeline. They all derive from **MIMIC-CXR**, which is distributed under a PhysioNet data use agreement with credentialed access, and they carry the report text in their `text` field.

**Add them to `.gitignore` before the first commit.** Once a file with report text is in the history it cannot be removed by deleting it in a later commit.

```gitignore
chexbert_test_set*.json
llm_kg_*.json
abn_*.json
sentences*.csv
```

The three JSON configuration files — `ontology.json`, `certainty_rules.json`, `relation_schema.json` — contain no report text. They are code and belong in version control.

---

## Acknowledgements

This work was developed within the project **XAVIER** – eXplainable Artificial intelligence and Virtual reality for Enhanced Radiology (INESC‑ID Lisboa), funded by FCT – Fundação para a Ciência e a Tecnologia, in collaboration with Instituto Superior Técnico and the University of Technology Sydney.

The graph schema, the reward levels and the reference annotations follow **RadGraph** and **RadGraph‑XL**:

> Jain, S., Agrawal, A., Saporta, A., et al. *RadGraph: Extracting Clinical Entities and Relations from Radiology Reports.* NeurIPS Datasets and Benchmarks, 2021.

> Delbrouck, J.-B., Chambon, P., Bluethgen, C., et al. *Improving the Factual Correctness of Radiology Report Generation with Semantic Rewards.* Findings of EMNLP 2022. https://doi.org/10.18653/v1/2022.findings-emnlp.319

The abnormality labels are those of **REFLACX**, and the English surfaces are inherited from the **CheXpert** labeler phrase files:

> Bigolin Lanfredi, R., Zhang, M., Auffermann, W. F., et al. *REFLACX, a dataset of reports and eye‑tracking data for localization of abnormalities in chest x‑rays.* Scientific Data 9, 350 (2022). https://doi.org/10.1038/s41597-022-01441-z

> Irvin, J., Rajpurkar, P., Ko, M., et al. *CheXpert: A Large Chest Radiograph Dataset with Uncertainty Labels and Expert Comparison.* AAAI 2019.

The round‑trip evaluation uses **GREEN**:

> Ostmeier, S., Xu, J., Chen, Z., et al. *GREEN: Generative Radiology Report Evaluation and Error Notation.* Findings of EMNLP 2024. https://arxiv.org/abs/2405.03595

Portuguese terminology should be checked against:

> Consensus statement on thoracic radiology terminology in Portuguese used in Brazil and in Portugal. *Jornal Brasileiro de Pneumologia*, 2021.