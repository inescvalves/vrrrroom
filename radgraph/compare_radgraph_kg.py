#!/usr/bin/env python3
"""
Compare two RadGraph-style knowledge graphs (expected vs. predicted) and write CSVs.

Usage:
    python compare_radgraph_kg.py \
        --expected chexbert_test_set_modern_radgraph_xl.json \
        --mine chexbert_test_set_radgraph.json \
        --out results/

Outputs (in --out):
    kg_comparison_summary.csv     global totals, per-label and per-relation counts
    kg_comparison_per_report.csv  metrics for each report
    kg_entities_list.csv          every entity and whether it exists in the other KG
    kg_relations_list.csv         every relation (by elements) and whether it exists in the other KG

Accepted JSON layouts:
    - list of {"<id>": {report}}          (RadGraph-XL / modern radgraph output)
    - list of {report}
    - dict {"<id>": {report}}
"""
import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path


# ---------------------------------------------------------------- loading
def load_reports(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        items = [data[k] for k in sorted(data, key=lambda k: int(k) if str(k).isdigit() else k)]
    else:
        items = data
    reports = []
    for item in items:
        # unwrap {"0": {...}} wrappers
        if isinstance(item, dict) and "entities" not in item and len(item) == 1:
            item = next(iter(item.values()))
        reports.append(item)
    return reports


def norm_text(t):
    return re.sub(r"\s+", "", t or "").lower()


# ---------------------------------------------------------------- features
def entity_counter(report):
    return Counter((e["tokens"].lower(), e["label"]) for e in report["entities"].values())


def relation_counter(report):
    ents = report["entities"]
    c = Counter()
    for e in ents.values():
        for rel_type, target_id in e.get("relations", []):
            tgt = ents.get(str(target_id), {"tokens": "?", "label": "?"})
            c[(e["tokens"].lower(), e["label"], rel_type, tgt["tokens"].lower(), tgt["label"])] += 1
    return c


def count_type(report, prefix):
    return sum(e["label"].startswith(prefix) for e in report["entities"].values())


def status(n_expected, n_mine):
    if n_expected == 0:
        return "my_only"
    if n_mine >= n_expected:
        return "yes"
    return "partial" if n_mine else "no"


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--expected", required=True, help="expected KG JSON (e.g. *_modern_radgraph_xl.json)")
    ap.add_argument("--mine", required=True, help="your KG JSON")
    ap.add_argument("--out", default=".", help="output folder for the CSVs")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    expected = load_reports(args.expected)
    mine = load_reports(args.mine)
    if len(expected) != len(mine):
        print(f"WARNING: report counts differ ({len(expected)} vs {len(mine)}); comparing the first "
              f"{min(len(expected), len(mine))} by position.")

    misaligned = 0
    per_report, ent_rows, rel_rows = [], [], []
    totals = Counter()

    for i, (a, b) in enumerate(zip(expected, mine)):
        if norm_text(a.get("text")) != norm_text(b.get("text")):
            misaligned += 1

        ea, eb = entity_counter(a), entity_counter(b)
        ra, rb = relation_counter(a), relation_counter(b)

        row = {
            "report_id": i,
            "text_matches": norm_text(a.get("text")) == norm_text(b.get("text")),
            "expected_entities": sum(ea.values()),
            "my_entities": sum(eb.values()),
            "entities_both_common": sum((ea & eb).values()),
            "entities_expected_only": sum((ea - eb).values()),
            "entities_my_only": sum((eb - ea).values()),
            "expected_relations": sum(ra.values()),
            "my_relations": sum(rb.values()),
            "relations_both_common": sum((ra & rb).values()),
            "relations_expected_only": sum((ra - rb).values()),
            "relations_my_only": sum((rb - ra).values()),
            "expected_anatomy": count_type(a, "Anatomy"),
            "my_anatomy": count_type(b, "Anatomy"),
            "expected_observation": count_type(a, "Observation"),
            "my_observation": count_type(b, "Observation"),
        }
        per_report.append(row)
        totals.update({k: v for k, v in row.items() if k not in ("report_id", "text_matches")})

        for (tok, lab), n in ea.items():
            ent_rows.append([i, tok, lab, status(n, eb.get((tok, lab), 0))])
        for (tok, lab), n in (eb - ea).items():
            ent_rows.append([i, tok, lab, "my_only"])

        for key, n in ra.items():
            rel_rows.append([i, *key, status(n, rb.get(key, 0))])
        for key, n in (rb - ra).items():
            rel_rows.append([i, *key, "my_only"])

    # ---- write per-report
    with open(out / "kg_comparison_per_report.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(per_report[0]))
        w.writeheader()
        w.writerows(per_report)

    # ---- write entity list
    with open(out / "kg_entities_list.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["report_id", "tokens", "label", "in_my_kg"])
        w.writerows(ent_rows)

    # ---- write relation list
    with open(out / "kg_relations_list.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["report_id", "source_tokens", "source_label", "relation",
                    "target_tokens", "target_label", "in_my_kg"])
        w.writerows(rel_rows)

    # ---- write summary
    n = min(len(expected), len(mine))
    label_a = Counter(e["label"] for r in expected[:n] for e in r["entities"].values())
    label_b = Counter(e["label"] for r in mine[:n] for e in r["entities"].values())
    rtype_a = Counter(t for r in expected[:n] for e in r["entities"].values() for t, _ in e.get("relations", []))
    rtype_b = Counter(t for r in mine[:n] for e in r["entities"].values() for t, _ in e.get("relations", []))

    with open(out / "kg_comparison_summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "expected_kg", "my_kg"])
        w.writerow(["reports", len(expected), len(mine)])
        w.writerow(["reports_text_mismatch", misaligned, misaligned])
        for k in ("entities", "relations", "anatomy", "observation"):
            w.writerow([f"{k}_total", totals[f"xl_{k}"], totals[f"my_{k}"]])
        for k in ("entities_both_common", "entities_expected_only", "entities_my_only",
                  "relations_both_common", "relations_expected_only", "relations_my_only"):
            w.writerow([k, totals[k], totals[k]])
        for k in sorted(label_a | label_b):
            w.writerow([f"label: {k}", label_a[k], label_b[k]])
        for k in sorted(rtype_a | rtype_b):
            w.writerow([f"relation: {k}", rtype_a[k], rtype_b[k]])

    # ---- console report
    print(f"Reports compared: {n}  (text mismatches: {misaligned})")
    print(f"Entities  XL={totals['expected_entities']}  mine={totals['my_entities']}  "
          f"both={totals['entities_both_common']}  xl_only={totals['entities_expected_only']}  my_only={totals['entities_my_only']}")
    print(f"Relations XL={totals['expected_relations']}  mine={totals['my_relations']}  "
          f"both={totals['relations_both_common']}  xl_only={totals['relations_expected_only']}  my_only={totals['relations_my_only']}")
    print(f"CSVs written to: {out.resolve()}")


if __name__ == "__main__":
    main()