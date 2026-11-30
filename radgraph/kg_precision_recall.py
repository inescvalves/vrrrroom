#!/usr/bin/env python3
"""
Precision, recall and F1 of a KG against the ground truth, at the three
RadGraph reward levels (Delbrouck et al., EMNLP Findings 2022).

    TP = items in the model's KG that are also in the ground truth
    FP = items in the model's KG that are NOT in the ground truth
    FN = items in the ground truth that the model missed

    precision = TP / (TP + FP)      recall = TP / (TP + FN)
    F1 = 2 * precision * recall / (precision + recall)

Levels — each one changes what counts as a single item:
    RG_E       (span, label)                          entities and their labels
    RG_ER      (span, label, has_relation)            + does the entity have any relation?
    RG_ER_bar  (span, label, target span, relation)   + every relation in full (strictest);
                                                      entities with no relation enter as
                                                      (span, label), as in the paper

Two extra levels are reported alongside them, because they say WHERE the errors are:
    entity_mention  (span)                            the span alone, label ignored
    relation_only   (span, label, target span, relation) relations only, no isolated nodes

Usage (the evaluated model first, then any others, as name=path):
    python kg_precision_recall.py \
        --ground-truth chexbert_test_set_radgraph.json \
        --model-kg llm_kg_mistral.json --model "mistral:7b" \
        --models gemma4=llm_kg_gemma4.json qwen3.6=llm_kg_qwen36.json \
        --out metrics/

Re-running with --append adds the new models as extra lines to the results
table instead of overwriting it.

Outputs:
    kg_metrics_results.csv     the simple table: one line per model
    kg_metrics_overall.csv     micro and macro metrics for every level
    kg_metrics_per_label.csv   per entity label and per relation type
    kg_metrics_per_report.csv  metrics for each report
"""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path


# ---------------------------------------------------------------- loading
def load_reports(path):
    """
    {report_id: report}, keeping the file's own keys.

    Keeping them matters: a run that skips reports -- the few-shot ones, say --
    produces a shorter file whose keys are still right. Comparing the two files
    position by position would then line report 7 of one up against report 6 of
    the other, and every span after the first gap would count as wrong. That is
    worth a 5x difference in the score, and it looks exactly like a bad model.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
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


# ---------------------------------------------------------------- items
LEVELS = ["RG_E", "RG_ER", "RG_ER_bar", "entity_mention", "relation_only"]


def span(e):
    return (e["start_ix"], e["end_ix"])


def valid_relations(e, ents):
    return [r for r in e.get("relations", []) if str(r[1]) in ents]


def items(report, level):
    """Multiset of comparable items at the given level."""
    ents = report["entities"]
    c = Counter()

    if level == "entity_mention":
        for e in ents.values():
            c[(span(e),)] += 1

    elif level == "RG_E":
        for e in ents.values():
            c[(span(e), e["label"])] += 1

    elif level == "RG_ER":
        for e in ents.values():
            c[(span(e), e["label"], 1 if valid_relations(e, ents) else 0)] += 1

    elif level in ("RG_ER_bar", "relation_only"):
        for e in ents.values():
            rels = valid_relations(e, ents)
            if not rels and level == "RG_ER_bar":
                c[(span(e), e["label"])] += 1              # isolated node
            for rel, tgt in rels:
                t = ents[str(tgt)]
                c[(span(e), e["label"], span(t), rel)] += 1

    return c


def prf(tp, fp, fn):
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def counts(gold, pred):
    tp = sum((gold & pred).values())
    return tp, sum(pred.values()) - tp, sum(gold.values()) - tp  # tp, fp, fn


# ---------------------------------------------------------------- grouping
def group_key(item, level):
    """
    The label an item is counted under in the per-label table:
    the entity label for entity items, the relation type for relation items.
    """
    if level == "entity_mention":
        return "all spans"
    if level in ("RG_E", "RG_ER"):
        return item[1]                      # (span, label[, has_rel])
    # RG_ER_bar / relation_only
    if len(item) == 4:
        return item[3]                      # relation type
    return item[1] + " (no relation)"       # isolated node


# ---------------------------------------------------------------- evaluation
def evaluate(gold_reports, pred_reports, name):
    """Return (results_row, overall_rows, per_label_rows, per_report_rows)."""
    keys = [k for k in sorted(gold_reports, key=lambda k: int(k) if k.isdigit() else k)
            if k in pred_reports]
    n = len(keys)
    missing = len(gold_reports) - n
    if missing:
        print(f"[{name}] {missing} of {len(gold_reports)} reports are absent from the "
              f"model file and are NOT counted (skipped few-shot reports, or an "
              f"unfinished run); scoring the {n} they have in common.")
    extra = [k for k in pred_reports if k not in gold_reports]
    if extra:
        print(f"[{name}] WARNING: {len(extra)} reports of the model are not in the "
              f"reference at all and are ignored.")
    mismatch = sum(norm_text(gold_reports[k].get("text")) != norm_text(pred_reports[k].get("text"))
                   for k in keys)
    if mismatch:
        print(f"[{name}] WARNING: {mismatch} reports have different text; spans are "
              f"not comparable. Check --tokens-from.")

    micro = {lvl: [0, 0, 0] for lvl in LEVELS}
    by_label = {lvl: defaultdict(lambda: [0, 0, 0]) for lvl in LEVELS}
    macro = {lvl: [0.0, 0.0, 0.0] for lvl in LEVELS}
    per_report_rows = []

    for i in keys:
        row = {"model": name, "report_id": i}
        for lvl in LEVELS:
            gold, pred = items(gold_reports[i], lvl), items(pred_reports[i], lvl)
            tp, fp, fn = counts(gold, pred)
            micro[lvl][0] += tp
            micro[lvl][1] += fp
            micro[lvl][2] += fn
            for item, k in (gold & pred).items():
                by_label[lvl][group_key(item, lvl)][0] += k
            for item, k in (pred - gold).items():
                by_label[lvl][group_key(item, lvl)][1] += k
            for item, k in (gold - pred).items():
                by_label[lvl][group_key(item, lvl)][2] += k
            p, r, f = prf(tp, fp, fn)
            macro[lvl][0] += p
            macro[lvl][1] += r
            macro[lvl][2] += f
            row.update({f"{lvl}_tp": tp, f"{lvl}_fp": fp, f"{lvl}_fn": fn,
                        f"{lvl}_precision": round(p, 4), f"{lvl}_recall": round(r, 4),
                        f"{lvl}_f1": round(f, 4)})
        per_report_rows.append(row)

    overall_rows, per_label_rows = [], []
    for lvl in LEVELS:
        tp, fp, fn = micro[lvl]
        p, r, f1 = prf(tp, fp, fn)
        overall_rows.append([name, lvl, "micro", tp, fp, fn, round(p, 4), round(r, 4), round(f1, 4)])
        mp, mr, mf = (v / n if n else 0.0 for v in macro[lvl])
        overall_rows.append([name, lvl, "macro", "", "", "", round(mp, 4), round(mr, 4), round(mf, 4)])
        if lvl == "entity_mention":
            continue
        for label in sorted(by_label[lvl]):
            tp_l, fp_l, fn_l = by_label[lvl][label]
            p_l, r_l, f_l = prf(tp_l, fp_l, fn_l)
            per_label_rows.append([name, lvl, label, tp_l, fp_l, fn_l, tp_l + fn_l,
                                   round(p_l, 4), round(r_l, 4), round(f_l, 4)])

    ent_p, ent_r, rg_e = prf(*micro["RG_E"])
    rel_p, rel_r, _ = prf(*micro["relation_only"])
    _, _, rg_er = prf(*micro["RG_ER"])
    _, _, rg_er_bar = prf(*micro["RG_ER_bar"])
    results_row = {
        "model": name,
        "entity_precision": round(ent_p, 4),
        "entity_recall": round(ent_r, 4),
        "relation_precision": round(rel_p, 4),
        "relation_recall": round(rel_r, 4),
        "RG_E": round(rg_e, 4),
        "RG_ER": round(rg_er, 4),
        "RG_ER_bar": round(rg_er_bar, 4),
    }
    return results_row, overall_rows, per_label_rows, per_report_rows


RESULTS_FIELDS = ["model", "entity_precision", "entity_recall",
                  "relation_precision", "relation_recall",
                  "RG_E", "RG_ER", "RG_ER_bar"]


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ground-truth", required=True)
    ap.add_argument("--model-kg", required=True, help="KG JSON to evaluate (first line of the table)")
    ap.add_argument("--model", default="model", help="name of that model in the table")
    ap.add_argument("--models", nargs="*", default=[],
                    help="other models as name=path.json (one extra line each)")
    ap.add_argument("--append", action="store_true",
                    help="append to an existing kg_metrics_results.csv instead of overwriting")
    ap.add_argument("--out", default="metrics")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    gold_reports = load_reports(args.ground_truth)

    systems = [(args.model, args.model_kg)]
    for spec in args.models:
        if "=" not in spec:
            ap.error(f"--models expects name=path.json, got: {spec}")
        name, path = spec.split("=", 1)
        systems.append((name, path))

    results, overall, per_label, per_report = [], [], [], []
    for name, path in systems:
        row, o, l, r = evaluate(gold_reports, load_reports(path), name)
        results.append(row)
        overall += o
        per_label += l
        per_report += r

    # ---- results table (one line per model)
    results_path = out / "kg_metrics_results.csv"
    existing = []
    if args.append and results_path.exists():
        with open(results_path, newline="", encoding="utf-8") as f:
            existing = [r for r in csv.DictReader(f) if r["model"] not in {x["model"] for x in results}]
    with open(results_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RESULTS_FIELDS)
        w.writeheader()
        w.writerows(results + existing)

    with open(out / "kg_metrics_overall.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["model", "level", "averaging", "tp", "fp", "fn", "precision", "recall", "f1"])
        w.writerows(overall)

    with open(out / "kg_metrics_per_label.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["model", "level", "label", "tp", "fp", "fn", "support_gt", "precision", "recall", "f1"])
        w.writerows(per_label)

    with open(out / "kg_metrics_per_report.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(per_report[0]))
        w.writeheader()
        w.writerows(per_report)

    head = (f"{'model':<22}{'ent P':>8}{'ent R':>8}{'rel P':>8}{'rel R':>8}"
            f"{'RG_E':>8}{'RG_ER':>8}{'RG_ER-':>8}")
    print("\n" + head + "\n" + "-" * len(head))
    for r in results:
        print(f"{r['model']:<22}{r['entity_precision']:>8.4f}{r['entity_recall']:>8.4f}"
              f"{r['relation_precision']:>8.4f}{r['relation_recall']:>8.4f}"
              f"{r['RG_E']:>8.4f}{r['RG_ER']:>8.4f}{r['RG_ER_bar']:>8.4f}")
    print(f"\nCSVs written to: {out.resolve()}")


if __name__ == "__main__":
    main()