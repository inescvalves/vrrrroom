#!/usr/bin/env python3
"""
Turn a RadGraph-style KG back into sentences, and score how much of the report
survived the extraction — without comparing span by span with a reference.

Two scores, per report:

  embedding similarity   cosine between the verbalisation and the original
                         report text. High = the graph carries the same meaning.
                         Beware: embeddings are weak at negation, which is why
                         --perturb exists (see below).

  F1RadGraph round-trip  (--f1radgraph) RadGraph-XL is run again on the
                         verbalisation and on the original text, and the two
                         graphs are compared with the paper's RG_E, RG_ER and
                         RG_ER_bar rewards. This one IS sensitive to negation,
                         because the labels carry it.

Sanity check before trusting any of this (--perturb): every OBS entity has its
certainty flipped (present <-> absent) and left/right are swapped, then the same
scores are computed. A metric that barely moves cannot see the thing that
matters most in a radiology report, and should not be reported.

Usage:
    pip install sentence-transformers          # and radgraph for --f1radgraph

    python verbalize_kg_eval.py --kg llm_kg_mistral.json --model "mistral:7b" \
        --out verbalisation/ --perturb

    # round-trip as well (slower: runs RadGraph-XL twice per report)
    python verbalize_kg_eval.py --kg llm_kg_mistral.json --model "mistral:7b" \
        --out verbalisation/ --f1radgraph

Outputs:
    verbalisations.csv   report_id, original text, verbalisation, scores
    summary.csv          one line per model, ready for the results table
"""
import argparse
import csv
import json
import re
from pathlib import Path


# ---------------------------------------------------------------- loading
def load_reports(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        items = [data[k] for k in sorted(data, key=lambda k: int(k) if str(k).isdigit() else k)]
    else:
        items = data
    out = []
    for item in items:
        if isinstance(item, dict) and "entities" not in item and len(item) == 1:
            item = next(iter(item.values()))
        out.append(item)
    return out


def certainty(label):
    return label.split("::")[-1]


def is_anatomy(label):
    return label.startswith("Anatomy")


# ---------------------------------------------------------------- verbalising
def verbalise(report):
    """
    One sentence per finding, built from the graph alone.

    A finding is an OBS entity that nothing else points at with modify, so
    descriptors are folded into the sentence of what they describe instead of
    becoming sentences of their own.
    """
    ents = report.get("entities", {})
    if not ents:
        return "The report contains no findings."

    # a descriptor is an entity that POINTS AT something with modify;
    # the head of the phrase is the entity being pointed at
    descriptors = {eid for eid, e in ents.items()
                   if any(rel == "modify" and str(tgt) in ents
                          for rel, tgt in e.get("relations", []))}

    def modifiers_of(eid):
        return [ents[m]["tokens"] for m in ents
                if any(r == "modify" and str(t) == eid for r, t in ents[m].get("relations", []))]

    def anatomy_phrase(aid):
        """'lobe' with its ANAT modifiers: 'right lower lobe'."""
        parts = modifiers_of(aid) + [ents[aid]["tokens"]]
        return " ".join(parts)

    sentences = []
    for eid, e in ents.items():
        if is_anatomy(e["label"]) or eid in descriptors:
            continue                                   # anatomy or descriptor: folded in

        phrase = " ".join(modifiers_of(eid) + [e["tokens"]])
        rels = e.get("relations", [])
        where = [anatomy_phrase(str(t)) for r, t in rels
                 if r == "located_at" and str(t) in ents]
        suggests = [ents[str(t)]["tokens"] for r, t in rels
                    if r == "suggestive_of" and str(t) in ents]

        cert = certainty(e["label"])
        if cert == "definitely absent":
            s = f"There is no {phrase}"
        elif cert == "uncertain":
            s = f"There may be {phrase}"
        else:
            s = f"There is {phrase}"
        if where:
            s += " in the " + " and the ".join(where)
        if suggests:
            s += ", suggestive of " + " or ".join(suggests)
        sentences.append(s + ".")

    # anatomy mentioned but attached to no finding still carries information
    mentioned = {str(t) for e in ents.values() for r, t in e.get("relations", []) if r == "located_at"}
    loose = [anatomy_phrase(a) for a, e in ents.items()
             if is_anatomy(e["label"]) and a not in mentioned and a not in descriptors]
    if loose:
        sentences.append("The " + ", the ".join(loose) + " is described.")

    return " ".join(sentences) if sentences else "The report contains no findings."


# ---------------------------------------------------------------- perturbation
FLIP = {"definitely present": "definitely absent",
        "definitely absent": "definitely present"}
SWAP = {"left": "right", "right": "left", "Left": "Right", "Right": "Left"}


def perturb(report):
    """Flip OBS certainty and swap laterality: a metric must notice this."""
    out = {"text": report.get("text", ""), "entities": {}}
    for eid, e in report.get("entities", {}).items():
        e2 = dict(e)
        head, cert = e["label"].rsplit("::", 1)
        if not is_anatomy(e["label"]) and cert in FLIP:
            e2["label"] = f"{head}::{FLIP[cert]}"
        e2["tokens"] = SWAP.get(e["tokens"], e["tokens"])
        out["entities"][eid] = e2
    return out


# ---------------------------------------------------------------- scoring
def embed_similarities(model_name, originals, verbalisations, batch_size=64):
    from sentence_transformers import SentenceTransformer
    import numpy as np

    model = SentenceTransformer(model_name, trust_remote_code=True)
    a = model.encode(originals, batch_size=batch_size, normalize_embeddings=True,
                     show_progress_bar=True)
    b = model.encode(verbalisations, batch_size=batch_size, normalize_embeddings=True,
                     show_progress_bar=True)
    return (np.asarray(a) * np.asarray(b)).sum(axis=1).tolist()

def bertscore(originals, verbalisations,
              model="microsoft/BiomedNLP-PubMedBERT-base-uncased-abstract-fulltext"):
    """Token-level alignment score; returns the means plus per-report F1."""
    from bert_score import BERTScorer

    scorer = BERTScorer(model_type=model, lang="en", num_layers=9,
                        batch_size=32, rescale_with_baseline=False)
    scorer._tokenizer.model_max_length = 512      # the transformers/bert-score mismatch
    P, R, F = scorer.score(verbalisations, originals, verbose=True)
    return P.mean().item(), R.mean().item(), F.mean().item(), F.tolist()


def radgraph_roundtrip(originals, verbalisations):
    """RG_E, RG_ER, RG_ER_bar between the verbalisation and the original text."""
    from radgraph import F1RadGraph
    scorer = F1RadGraph(reward_level="all", model_type="radgraph-xl")
    mean_reward, reward_list, _, _ = scorer(hyps=verbalisations, refs=originals)
    return mean_reward, reward_list


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0

def green_scores(originals, verbalisations, model_id="StanfordAIMI/GREEN-radllama2-7b"):
    from green_score import GREEN
    green = GREEN(model_id, output_dir=".")
    green.batch_size = 2          # the constructor of this version does not take it
    mean_score, per_report, _, summary_text, _ = green(refs=originals, hyps=verbalisations)
    return mean_score, per_report, summary_text

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kg", required=True, help="KG JSON to verbalise and score")
    ap.add_argument("--model", default="model", help="name for the summary table")
    ap.add_argument("--out", default="verbalisation")
    ap.add_argument("--embedding-model", default="Qwen/Qwen3-Embedding-0.6B",
                    help="any sentence-transformers model; "
                         "try also FremyCompany/BioLORD-2023 for a clinical one")
    ap.add_argument("--no-embeddings", action="store_true")
    ap.add_argument("--bertscore", action="store_true",
                        help="also compute BERTScore with a biomedical encoder")
    ap.add_argument("--bertscore-model",
                        default="microsoft/BiomedNLP-PubMedBERT-base-uncased-abstract-fulltext")
    ap.add_argument("--f1radgraph", action="store_true", help="also run the RadGraph round-trip")
    ap.add_argument("--perturb", action="store_true",
                    help="also score a corrupted copy (flipped certainty, swapped laterality)")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--green", action="store_true")
    
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    reports = load_reports(args.kg)
    if args.limit:
        reports = reports[:args.limit]
    originals = [re.sub(r"\s+", " ", r.get("text", "")).strip() for r in reports]
    verbalisations = [verbalise(r) for r in reports]
    rows = [{"report_id": i, "text": originals[i], "verbalisation": verbalisations[i]}
            for i in range(len(reports))]

    summary = {"model": args.model, "reports": len(reports)}

    if not args.no_embeddings:
        sims = embed_similarities(args.embedding_model, originals, verbalisations)
        for i, s in enumerate(sims):
            rows[i]["embedding_similarity"] = round(s, 4)
        summary["embedding_similarity"] = round(mean(sims), 4)

        if args.perturb:
            bad = [verbalise(perturb(r)) for r in reports]
            bad_sims = embed_similarities(args.embedding_model, originals, bad)
            for i, s in enumerate(bad_sims):
                rows[i]["embedding_similarity_perturbed"] = round(s, 4)
            summary["embedding_similarity_perturbed"] = round(mean(bad_sims), 4)
            summary["embedding_drop"] = round(mean(sims) - mean(bad_sims), 4)

    if args.bertscore:
        p, r, f, per_report = bertscore(originals, verbalisations, args.bertscore_model)
        summary.update({"bertscore_precision": round(p, 4),
                        "bertscore_recall": round(r, 4),
                        "bertscore_f1": round(f, 4)})
        for i, v in enumerate(per_report):
            rows[i]["bertscore_f1"] = round(v, 4)

        if args.perturb:
            bad = [verbalise(perturb(rep)) for rep in reports]
            _, _, f_bad, _ = bertscore(originals, bad, args.bertscore_model)
            summary["bertscore_f1_perturbed"] = round(f_bad, 4)
            summary["bertscore_drop"] = round(f - f_bad, 4)

    if args.f1radgraph:
        (rg_e, rg_er, rg_er_bar), per_report = radgraph_roundtrip(originals, verbalisations)
        summary.update({"RG_E_roundtrip": round(rg_e, 4),
                        "RG_ER_roundtrip": round(rg_er, 4),
                        "RG_ER_bar_roundtrip": round(rg_er_bar, 4)})
        for i, triple in enumerate(zip(*per_report)):
            rows[i]["RG_E_roundtrip"] = round(triple[0], 4)

        if args.perturb:
            bad = [verbalise(perturb(r)) for r in reports]
            (b_e, b_er, b_bar), _ = radgraph_roundtrip(originals, bad)
            summary.update({"RG_E_roundtrip_perturbed": round(b_e, 4),
                            "RG_E_roundtrip_drop": round(rg_e - b_e, 4)})
    if args.green:
        g_mean, g_list, g_summary = green_scores(originals, verbalisations)
        summary["GREEN"] = round(g_mean, 4)
        for i, g in enumerate(g_list):
            rows[i]["GREEN"] = round(g, 4)
        (out / "green_summary.txt").write_text(g_summary, encoding="utf-8")

    with open(out / "verbalisations.csv", "w", newline="", encoding="utf-8") as f:
        fields = sorted({k for r in rows for k in r}, key=lambda k: (k != "report_id", k))
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    with open(out / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(summary))
        w.writeheader()
        w.writerow(summary)

    print(json.dumps(summary, indent=2))
    print(f"\nexample verbalisation (report 0):\n  {originals[0][:150]}\n  -> {verbalisations[0][:150]}")
    print(f"\nCSVs written to: {out.resolve()}")


if __name__ == "__main__":
    main()