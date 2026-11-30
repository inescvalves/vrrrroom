#!/usr/bin/env python3
"""
Which assembly rule is wrong? Cross-tabulate the bad edges by the TYPE of their
two endpoints.

diagnose_relations.py says the pipeline loses relations between entities it
already has, and emits 3683 modify edges that the reference does not have. Both
numbers are aggregates, and an aggregate cannot name a rule. But every edge in
llm_radgraph_kg_2step.py is produced by exactly one rule, and each rule has a
signature in the types of the two entities it connects:

  Observation -> Anatomy      the `location` slot, which should give located_at
  Anatomy     -> Anatomy      the location_modifiers slot, and the span split
  Observation -> Observation  the `modifiers` slot, and the span split
  anything    -> nothing      the anatomy sweep, which emits an entity and no edge

So a cross-tab of the missing edges and of the invented ones, by endpoint type,
points at a single rule rather than at "the assembly".

It prints, for the edges whose BOTH endpoints are right in both files:

  1. MISSING    reference edges the pipeline did not emit, by (source type,
                target type, relation). A large Observation->Anatomy located_at
                cell means anatomy is reaching the graph unconnected -- the
                sweep emitting entities without edges.

  2. INVENTED   emitted edges the reference does not have, by the same key. A
                large Anatomy->Observation or Observation->Observation modify
                cell means the multi-word span split is chaining tokens that
                the reference keeps as one entity, or as no edge at all.

  3. ORPHANS    entities the pipeline emitted with no edge at all, next to how
                many of them the reference does connect. This is the sweep's
                bill, and it is the cheapest recall left on the table.

  4. DISTANCE   for the missing Observation->Anatomy edges, how far apart the
                two entities are in tokens, and whether they share a sentence.
                If nearly all are in the same sentence, a sentence-local rule
                recovers them; if not, the slot answer is genuinely needed.

Usage:
    python diagnose_edges.py --ground-truth chexbert_test_set_modern_radgraph_xl.json \\
        --model-kg llm_kg_gemma_2step.json

    python diagnose_edges.py ... --examples 20   # print sample edges per cell
"""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path


def load(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {str(i): v for i, v in enumerate(data)}
    out = {}
    for k, v in data.items():
        if isinstance(v, dict) and "entities" not in v and "sentences" not in v \
                and len(v) == 1:
            v = next(iter(v.values()))
        out[str(k)] = v
    return out


def head(label):
    """Anatomy / Observation, dropping the certainty and the measurement part."""
    h = (label or "").partition("::")[0]
    return "Anatomy" if h.startswith("Anatomy") else \
           "Observation" if h.startswith("Observation") else "?"


def index(report):
    """span -> (label, tokens); and the edge list as (src span, rel, tgt span)."""
    es = (report.get("entities") or {})
    spans, edges = {}, []
    for e in es.values():
        spans[(e["start_ix"], e["end_ix"])] = (e["label"], e.get("tokens", ""))
    for e in es.values():
        src = (e["start_ix"], e["end_ix"])
        for r in e.get("relations", []) or []:
            if not isinstance(r, (list, tuple)) or len(r) < 2:
                continue
            tgt_e = es.get(str(r[1]))
            if tgt_e:
                edges.append((src, str(r[0]), (tgt_e["start_ix"], tgt_e["end_ix"])))
    return spans, edges


def sentence_bounds(tokens):
    """ix -> sentence number."""
    out, n = {}, 0
    for i, t in enumerate(tokens):
        out[i] = n
        if t.strip() in {".", "?", "!", ";"} or t.endswith((".", ";")):
            n += 1
    return out


def show(counter, title, total_note="", examples=None, limit=14):
    print("\n" + "=" * 72)
    print(title)
    tot = sum(counter.values())
    print(f"  {'source':<14}{'relation':<16}{'target':<14}{'n':>7}{'share':>8}")
    for (s, rel, t), n in counter.most_common(limit):
        print(f"  {s:<14}{rel:<16}{t:<14}{n:>7}{n / (tot or 1):>8.1%}")
    print(f"  {'':<44}{tot:>7}   total")
    if total_note:
        print(f"\n  {total_note}")
    if examples:
        for key, rows in list(examples.items())[:4]:
            if not rows:
                continue
            print(f"\n  examples of {key[0]} --{key[1]}-> {key[2]}:")
            for a, b, txt in rows:
                print(f"    {a:<20} -> {b:<20}   {txt[:70]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ground-truth", required=True)
    ap.add_argument("--model-kg", required=True)
    ap.add_argument("--examples", type=int, default=0,
                    help="print this many sample edges for the biggest cells")
    args = ap.parse_args()

    gt, mine = load(args.ground_truth), load(args.model_kg)
    keys = sorted(set(gt) & set(mine), key=lambda k: int(k) if k.isdigit() else 0)
    print(f"{len(keys)} reports in common")

    missing, invented = Counter(), Counter()
    ex_missing, ex_invented = defaultdict(list), defaultdict(list)
    orphan_mine = Counter()       # entity type the pipeline emitted with no edge
    orphan_but_connected = Counter()   # ...and the reference does connect it
    dist = Counter()
    same_sentence = Counter()

    for k in keys:
        g_spans, g_edges = index(gt[k])
        m_spans, m_edges = index(mine[k])
        words = (gt[k].get("text") or "").split()
        sent = sentence_bounds(words)

        g_pairs = {(s, t): rel for s, rel, t in g_edges}
        m_pairs = {(s, t): rel for s, rel, t in m_edges}
        both = set(g_spans) & set(m_spans)

        # ---- 1. reference edges not emitted, endpoints present in both
        for (s, t), rel in g_pairs.items():
            if s in both and t in both and (s, t) not in m_pairs:
                key = (head(g_spans[s][0]), rel, head(g_spans[t][0]))
                missing[key] += 1
                if args.examples and len(ex_missing[key]) < args.examples:
                    ex_missing[key].append(
                        (g_spans[s][1], g_spans[t][1],
                         " ".join(words[min(s[0], t[0]):max(s[1], t[1]) + 1])))
                if rel == "located_at":
                    d = abs(t[0] - s[0])
                    dist["0-2" if d <= 2 else "3-5" if d <= 5 else
                         "6-10" if d <= 10 else ">10"] += 1
                    same_sentence["same sentence" if sent.get(s[0]) == sent.get(t[0])
                                   else "different sentence"] += 1

        # ---- 2. emitted edges the reference does not have, endpoints real
        for (s, t), rel in m_pairs.items():
            if s in g_spans and t in g_spans and (s, t) not in g_pairs:
                key = (head(g_spans[s][0]), rel, head(g_spans[t][0]))
                invented[key] += 1
                if args.examples and len(ex_invented[key]) < args.examples:
                    ex_invented[key].append(
                        (g_spans[s][1], g_spans[t][1],
                         " ".join(words[min(s[0], t[0]):max(s[1], t[1]) + 1])))

        # ---- 3. orphans
        touched_mine = {e for s, _r, t in m_edges for e in (s, t)}
        touched_gt = {e for s, _r, t in g_edges for e in (s, t)}
        for span, (label, _tok) in m_spans.items():
            if span not in touched_mine:
                orphan_mine[head(label)] += 1
                if span in g_spans and span in touched_gt:
                    orphan_but_connected[head(label)] += 1

    show(missing, "1. REFERENCE EDGES NOT EMITTED (both endpoints were found)",
         "Observation --located_at--> Anatomy here is anatomy that reached the graph\n"
         "  with no edge: the sweep emits the entity, nothing connects it.",
         ex_missing if args.examples else None)

    show(invented, "2. EMITTED EDGES THE REFERENCE DOES NOT HAVE (both endpoints real)",
         "A big modify cell is the multi-word span split chaining tokens the\n"
         "  reference keeps as one entity, or does not connect at all.",
         ex_invented if args.examples else None)

    print("\n" + "=" * 72)
    print("3. ORPHANS — entities the pipeline emitted with no edge at all")
    print(f"  {'type':<16}{'orphaned':>10}{'of those, the reference connects':>36}")
    for h in sorted(orphan_mine):
        print(f"  {h:<16}{orphan_mine[h]:>10}{orphan_but_connected[h]:>36}")
    tot_fix = sum(orphan_but_connected.values())
    print(f"\n  {tot_fix} orphaned entities are connected in the reference. Each one is at")
    print("  least one relation the pipeline could have had for free: the entity is")
    print("  already right, only the edge is missing.")

    if dist:
        print("\n" + "=" * 72)
        print("4. THE MISSING located_at EDGES — how far apart are the two entities?")
        for bucket in ("0-2", "3-5", "6-10", ">10"):
            if dist[bucket]:
                print(f"  {bucket:>6} tokens apart{dist[bucket]:>8}"
                      f"{dist[bucket] / sum(dist.values()):>8.1%}")
        for key, n in same_sentence.most_common():
            print(f"  {key:<22}{n:>8}{n / sum(same_sentence.values()):>8.1%}")
        share = same_sentence["same sentence"] / (sum(same_sentence.values()) or 1)
        if share > 0.85:
            print(f"\n  {share:.0%} are inside one sentence. A sentence-local rule -- every")
            print("  observation links to the anatomy of its own sentence -- recovers them")
            print("  without the model answering anything. Measure the precision cost")
            print("  before keeping it: the rule also fires where the reference has no edge.")


if __name__ == "__main__":
    main()