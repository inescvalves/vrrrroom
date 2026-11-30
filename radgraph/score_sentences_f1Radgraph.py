#!/usr/bin/env python3
"""
Score the verbalised sentences against the original reports with F1RadGraph.

Takes the CSV produced by kg_to_sentences.py, runs RadGraph-XL on both columns
and prints the three rewards of the RadGraph paper:

    RG_E        entities and their labels
    RG_ER       + whether each entity has any relation
    RG_ER_bar   + every relation in full (strictest)

    refs = the original report text
    hyps = the sentences built from the KG

so the score says how much of the report survived the extraction, without
comparing span by span with a reference annotation.

Usage:
    pip install radgraph
    python score_sentences_f1radgraph.py --sentences sentences.csv
    python score_sentences_f1radgraph.py --sentences sentences.csv --out scores.csv

The ceiling matters: run it on the sentences of the REFERENCE KG too. Whatever
is lost there is lost by verbalising alone, and no model can do better.
"""
import argparse
import csv
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sentences", required=True, help="CSV from kg_to_sentences.py")
    ap.add_argument("--out", help="optional CSV with the per-report RG_E")
    ap.add_argument("--limit", type=int)
    args = ap.parse_args()

    rows = list(csv.DictReader(open(args.sentences, encoding="utf-8")))
    if args.limit:
        rows = rows[:args.limit]

    originals = [r["text"] for r in rows]
    verbalisations = [r["sentences"] for r in rows]

    from radgraph import F1RadGraph
    scorer = F1RadGraph(reward_level="all", model_type="radgraph-xl")
    mean_reward, reward_list, _, _ = scorer(hyps=verbalisations, refs=originals)

    rg_e, rg_er, rg_er_bar = mean_reward
    print(f"\nreports:   {len(rows)}")
    print(f"RG_E:      {rg_e:.4f}")
    print(f"RG_ER:     {rg_er:.4f}")
    print(f"RG_ER_bar: {rg_er_bar:.4f}")

    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["report_id", "RG_E", "RG_ER", "RG_ER_bar"])
            for row, scores in zip(rows, zip(*reward_list)):
                w.writerow([row["report_id"]] + [round(s, 4) for s in scores])
        print(f"\nper-report scores -> {Path(args.out).resolve()}")


if __name__ == "__main__":
    main()