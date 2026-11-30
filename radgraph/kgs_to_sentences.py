#!/usr/bin/env python3
"""
Turn a RadGraph-style KG into sentences. Nothing else: no models, no scoring.

The rules, applied to every entity that is a finding (an OBS that no other
entity points at with modify):

    certainty       definitely present -> "There is ..."
                    uncertain          -> "There may be ..."
                    definitely absent  -> "There is no ..."
    modify          the descriptors are placed before the finding
    located_at      -> "... in the <anatomy>"
    suggestive_of   -> "..., suggestive of <finding>"

Usage:
    python kg_to_sentences.py --kg llm_kg_mistral.json --out sentences.csv
    python kg_to_sentences.py --kg llm_kg_mistral.json --out sentences.csv --limit 10 --print

Output CSV: report_id, text (the original), sentences (the verbalisation).
"""
import argparse
import csv
import json
import re
from pathlib import Path


def load_reports(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = ([data[k] for k in sorted(data, key=lambda k: int(k) if str(k).isdigit() else k)]
             if isinstance(data, dict) else data)
    out = []
    for item in items:
        if isinstance(item, dict) and "entities" not in item and len(item) == 1:
            item = next(iter(item.values()))
        out.append(item)
    return out


def verbalise(report):
    ents = report.get("entities", {})
    if not ents:
        return "The report contains no findings."

    def rels_of(eid, kind):
        return [str(t) for r, t in ents[eid].get("relations", []) if r == kind and str(t) in ents]

    # a descriptor points at something with modify; the finding is what it points at
    descriptors = {eid for eid in ents if rels_of(eid, "modify")}

    def modifiers_of(eid):
        return [ents[m]["tokens"] for m in ents if eid in rels_of(m, "modify")]

    def phrase(eid):
        return " ".join(modifiers_of(eid) + [ents[eid]["tokens"]])

    sentences = []
    for eid, e in ents.items():
        if e["label"].startswith("Anatomy") or eid in descriptors:
            continue                                    # folded into the finding

        certainty = e["label"].split("::")[-1]
        opening = {"definitely absent": "There is no",
                   "uncertain": "There may be"}.get(certainty, "There is")
        s = f"{opening} {phrase(eid)}"

        where = [phrase(a) for a in rels_of(eid, "located_at")]
        if where:
            s += " in the " + " and the ".join(where)

        suggests = [ents[t]["tokens"] for t in rels_of(eid, "suggestive_of")]
        if suggests:
            s += ", suggestive of " + " or ".join(suggests)

        sentences.append(s + ".")

    return " ".join(sentences) if sentences else "The report contains no findings."


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kg", required=True)
    ap.add_argument("--out", default="sentences.csv")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--print", dest="show", action="store_true", help="also print to the screen")
    args = ap.parse_args()

    reports = load_reports(args.kg)
    if args.limit:
        reports = reports[:args.limit]

    rows = []
    for i, r in enumerate(reports):
        original = re.sub(r"\s+", " ", r.get("text", "")).strip()
        rows.append({"report_id": i, "text": original, "sentences": verbalise(r)})
        if args.show:
            print(f"\n--- {i}\n{original}\n-> {rows[-1]['sentences']}")

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["report_id", "text", "sentences"])
        w.writeheader()
        w.writerows(rows)

    print(f"\n{len(rows)} reports -> {Path(args.out).resolve()}")


if __name__ == "__main__":
    main()