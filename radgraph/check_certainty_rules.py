#!/usr/bin/env python3
"""
Check certainty_rules.json against the RadGraph-XL annotations, and rewrite it
from what the data says.

The rules were distilled from the CheXpert labeler patterns, which label a
REPORT, not a span. RadGraph-XL labels spans, and its conventions are not
CheXpert's, so a rule can be perfectly good CheXpert and wrong here. This
script measures each one.

How. For every Observation entity of the reference file, the sentence it sits in
is matched against each cue, with X standing for that entity's span (and Y for
any short phrase). When a cue matches, the entity's REAL certainty is recorded.
A cue whose matches are mostly "definitely absent" belongs to an absent rule,
whatever the file currently says.

What it prints:
  1. per rule and per cue: how many times it fired and what the gold was,
     with the agreement with the status the file claims;
  2. the engine as a whole: first-match-wins over the ordered rules, against
     the gold, as a confusion matrix, next to the "everything is present"
     baseline -- that is the number that says whether the rules earn their place;
  3. the gaps: absent and uncertain entities that NO cue matched, with the most
     frequent sentences, which is where new cues come from.

With --fix it writes a new certainty_rules.json: every cue keeps the status its
own matches show, cues that never fired or that disagree with themselves are
moved to "_review" instead of being deleted, and the order is recomputed so the
narrow rules come before the broad ones ("no new X" before "no X").

Usage:
    python check_certainty_rules.py --ground-truth chexbert_test_set_modern_radgraph_xl.json
    python check_certainty_rules.py --ground-truth chexbert_test_set_modern_radgraph_xl.json \
        --rules certainty_rules.json --fix certainty_rules_measured.json --out rule_report.csv

    # the cues of one rule, sentence by sentence, to see why it fires
    python check_certainty_rules.py --ground-truth ... --show "no new X"
"""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

CERTAINTY = {"definitely present": "present",
             "uncertain": "uncertain",
             "definitely absent": "absent"}
MIN_MATCHES = 3          # fewer than this and a cue proves nothing
MIN_AGREEMENT = 0.60     # a cue below this does not have one status


# ---------------------------------------------------------------- loading
def load_reports(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = ([data[k] for k in sorted(data, key=lambda k: int(k) if str(k).isdigit() else k)]
             if isinstance(data, dict) else data)
    out = []
    for item in items:
        if isinstance(item, dict) and "entities" not in item and len(item) == 1:
            item = next(iter(item.values()))
        if isinstance(item, dict) and item.get("entities") is not None:
            out.append(item)
    return out


def sentence_of(tokens, ix):
    """The sentence containing token `ix`, as text."""
    ends = {".", "?", "!", ";"}
    start = 0
    for i, t in enumerate(tokens):
        if t in ends:
            if start <= ix <= i:
                return " ".join(tokens[start:i + 1])
            start = i + 1
    return " ".join(tokens[start:])


def cue_regex(cue, span):
    """
    The cue as a regex over the sentence, with X bound to this entity's span.

    X is the entity, Y any other finding (one or two words). Everything else is
    literal, and a space allows the extra words a report slips in: "no evidence
    of X" also matches "no evidence of a X", "no definite evidence of X".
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
    pattern = r"(?:\s+\w+){0,2}\s*".join(p for p in parts if p)
    return re.compile(r"\b" + pattern, re.IGNORECASE)


# ---------------------------------------------------------------- measuring
def collect(reports, rules):
    """
    One row per (entity, cue that matched it): the gold certainty, the status
    the rule claims, the sentence. Plus the entities no cue matched at all.
    """
    rows, unmatched = [], []
    for rid, report in enumerate(reports):
        tokens = report["text"].split()
        for eid, e in report["entities"].items():
            head, _, certainty = e["label"].partition("::")
            if not head.startswith("Observation") or certainty not in CERTAINTY:
                continue
            gold = CERTAINTY[certainty]
            span = e["tokens"]
            sentence = sentence_of(tokens, e["start_ix"])

            hit_any = False
            for n, rule in enumerate(rules["rules"]):
                for cue in rule["cues"]:
                    if cue_regex(cue, span).search(sentence):
                        rows.append({"report": rid, "entity": eid, "span": span,
                                     "gold": gold, "rule": n, "cue": cue,
                                     "claims": rule["status"],
                                     "only_for": "; ".join(rule.get("only_for", [])),
                                     "sentence": sentence})
                        hit_any = True
            if not hit_any and gold != "present":
                unmatched.append({"gold": gold, "span": span, "sentence": sentence})
    return rows, unmatched


def engine(reports, rules):
    """First-match-wins over the ordered rules: predicted vs gold."""
    pairs = []
    for report in reports:
        tokens = report["text"].split()
        for e in report["entities"].values():
            head, _, certainty = e["label"].partition("::")
            if not head.startswith("Observation") or certainty not in CERTAINTY:
                continue
            sentence = sentence_of(tokens, e["start_ix"])
            predicted = rules.get("_default", "present")
            for rule in rules["rules"]:
                if any(cue_regex(c, e["tokens"]).search(sentence) for c in rule["cues"]):
                    predicted = rule["status"]
                    break
            pairs.append((CERTAINTY[certainty], predicted))
    return pairs


def summarise(rows, key):
    """key -> Counter of gold labels, and the status the file claims."""
    gold = defaultdict(Counter)
    claims = {}
    for r in rows:
        gold[r[key]][r["gold"]] += 1
        claims[r[key]] = r["claims"]
    return gold, claims


def table(gold, claims, title, label_width=58):
    print(f"\n{title}")
    print(f"{'':<{label_width}}{'n':>6}{'present':>9}{'uncert':>8}{'absent':>8}"
          f"{'majority':>11}{'agree':>7}")
    print("-" * (label_width + 49))
    rows = sorted(gold.items(), key=lambda kv: -sum(kv[1].values()))
    for key, counts in rows:
        n = sum(counts.values())
        best, best_n = counts.most_common(1)[0]
        flag = "" if best == claims[key] else "  <-- says " + claims[key]
        print(f"{str(key)[:label_width]:<{label_width}}{n:>6}"
              f"{counts['present']:>9}{counts['uncertain']:>8}{counts['absent']:>8}"
              f"{best:>11}{best_n / n:>7.2f}{flag}")


# ---------------------------------------------------------------- rewriting
def rebuild(rules, rows):
    """
    A new rules file from the measurements: each cue takes the status its own
    matches show. Cues that fired too rarely, or that do not agree with
    themselves, go to "_review" rather than being thrown away -- they may be
    right and simply rare in this corpus.
    """
    gold, _claims = summarise(rows, "cue")
    only_for = {r["cue"]: r["only_for"] for r in rows if r["only_for"]}

    by_status, review = defaultdict(list), {}
    for rule in rules["rules"]:
        for cue in rule["cues"]:
            counts = gold.get(cue)
            if not counts:
                review[cue] = "never matched in this corpus"
                continue
            n = sum(counts.values())
            best, best_n = counts.most_common(1)[0]
            if n < MIN_MATCHES:
                review[cue] = f"only {n} matches ({best})"
            elif best_n / n < MIN_AGREEMENT:
                review[cue] = (f"{n} matches, no clear status "
                               f"({dict(counts)})")
            else:
                key = (best, only_for.get(cue, ""))
                by_status[key].append((cue, n, best_n / n))

    # narrow cues first: more words before fewer, so "no new X" beats "no X"
    out = []
    for (status, scope), cues in sorted(
            by_status.items(), key=lambda kv: (kv[0][0] != "uncertain", kv[0][0])):
        cues.sort(key=lambda c: (-len(c[0].split()), -c[1]))
        rule = {"status": status, "cues": [c for c, _n, _a in cues]}
        if scope:
            rule["only_for"] = scope.split("; ")
        out.append(rule)

    return {
        "_order": "first match wins; cues are ordered longest first inside each "
                  "rule, and uncertainty rules come before absence, so "
                  "'no new X' is not read as 'no X'",
        "_default": rules.get("_default", "present"),
        "_measured": "statuses set from RadGraph-XL by check_certainty_rules.py; "
                     "see _review for cues it could not confirm",
        "_review": review,
        "rules": out,
    }


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ground-truth", required=True,
                    help="the reference KG, e.g. chexbert_test_set_modern_radgraph_xl.json")
    ap.add_argument("--rules", default="certainty_rules.json")
    ap.add_argument("--out", help="CSV with one row per (entity, cue) match")
    ap.add_argument("--fix", nargs="?", const="certainty_rules_measured.json",
                    help="write the rules back with the measured statuses")
    ap.add_argument("--show", help="print the sentences one cue matched")
    ap.add_argument("--gaps", type=int, default=15,
                    help="how many unmatched absent/uncertain sentences to print")
    args = ap.parse_args()

    reports = load_reports(args.ground_truth)
    rules = json.loads(Path(args.rules).read_text(encoding="utf-8"))
    print(f"{len(reports)} reports, {len(rules['rules'])} rules, "
          f"{sum(len(r['cues']) for r in rules['rules'])} cues")

    rows, unmatched = collect(reports, rules)
    print(f"{len(rows)} (entity, cue) matches")

    if args.show:
        hits = [r for r in rows if args.show.lower() in r["cue"].lower()]
        print(f"\n--- {len(hits)} matches for cues containing {args.show!r} ---")
        for r in hits[:60]:
            print(f"  {r['gold']:<9} {r['span']:<22} {r['sentence'][:110]}")
        return

    # 1. the cues and the rules
    gold, claims = summarise(rows, "cue")
    table(gold, claims, "PER CUE (majority is what the data says; agree is how "
                        "pure that majority is)")
    gold_r, claims_r = summarise(rows, "rule")
    labels = {n: f"[{n}] {r['status']}: {r['cues'][0]}"
              for n, r in enumerate(rules["rules"])}
    table({labels[k]: v for k, v in gold_r.items()},
          {labels[k]: v for k, v in claims_r.items()}, "PER RULE")

    # 2. the engine against the gold
    pairs = engine(reports, rules)
    order = ["present", "uncertain", "absent"]
    matrix = Counter(pairs)
    total = len(pairs)
    right = sum(n for (g, p), n in matrix.items() if g == p)
    base = max(Counter(g for g, _ in pairs).values())
    print(f"\nTHE RULES AS AN ENGINE, on {total} Observation entities")
    print("gold / predicted".ljust(20) + "".join(f"{p:>11}" for p in order))
    for g in order:
        print(f"{g:<20}" + "".join(f"{matrix[(g, p)]:>11}" for p in order))
    print(f"\naccuracy {right / total:.3f}   "
          f"baseline (always the commonest) {base / total:.3f}")

    # 3. what no cue caught
    if unmatched:
        print(f"\nNOT CAUGHT: {len(unmatched)} absent/uncertain entities matched "
              f"no cue at all")
        common = Counter((u["gold"], u["sentence"][:100]) for u in unmatched)
        for (g, s), n in common.most_common(args.gaps):
            print(f"  {n:>4}x  {g:<9} {s}")

    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"\n{args.out}")

    if args.fix:
        new = rebuild(rules, rows)
        Path(args.fix).write_text(json.dumps(new, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        print(f"{args.fix}: {len(new['rules'])} rules, "
              f"{sum(len(r['cues']) for r in new['rules'])} cues kept, "
              f"{len(new['_review'])} moved to _review")


if __name__ == "__main__":
    main()