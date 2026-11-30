#!/usr/bin/env python3
"""
Plot RadGraph-style knowledge graphs PER SENTENCE, with the ground truth and a
given model's KG written to separate folders.

Output layout (the model folder is named after --model):
    <out>/ground_truth/transcript_0000/sentence_00.png
    <out>/mistral_7b/transcript_0000/sentence_00.png
    <out>/sentences_index.csv   (transcript_id, sentence_id, text, counts per KG)

Usage:
    python plot_LLM_kg.py \
        --ground-truth chexbert_test_set_modern_radgraph_xl.json \
        --model-kg llm_kg_mistral.json --model "mistral:7b" \
        --out kg_sentences/

    # only some transcripts
    python plot_radgraph_kg_sentences.py --ground-truth ... --model-kg ... --transcripts 0 1 2

    # also plot sentences without entities
    python plot_radgraph_kg_sentences.py ... --keep-empty

Entities are assigned to sentences by their token indices (start_ix / end_ix).
Relations are drawn only when both ends fall in the same sentence; relations
that cross sentences are counted in the CSV (cross_sentence_relations).

Requirements: pip install networkx matplotlib
"""
import argparse
import csv
import json
import re
import textwrap
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
import networkx as nx


def slug(name):
    """Folder-safe version of a model name: 'mistral:7b' -> 'mistral_7b'."""
    return re.sub(r"[^0-9A-Za-z._-]+", "_", name).strip("_") or "model"


# ---------------------------------------------------------------- loading
def load_reports(path):
    """
    {report_id: report}, keeping the file's own keys.

    A run that skips reports -- the few-shot ones -- gives a shorter file whose
    keys are still right. Lining the two files up by position would then plot the
    model's transcript 7 beside the reference's transcript 6.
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


# ---------------------------------------------------------------- tokens
def tokens_fit(tokens, report):
    """True if the entities' start_ix/end_ix point at their own tokens."""
    for e in report["entities"].values():
        span = " ".join(tokens[e["start_ix"]:e["end_ix"] + 1]).lower()
        if span != e["tokens"].lower():
            return False
    return True


def get_tokens(report, reference=None):
    """
    Find the tokenisation the entity indices refer to:
      1) whitespace split of the report's own text (RadGraph-XL pre-tokenised)
      2) the reference report's tokens, if it is the same text
      3) a regex tokeniser (fallback, may be slightly off)
    """
    # prefer the reference tokenisation so sentence ids line up across both KGs
    if reference is not None and norm_text(reference.get("text")) == norm_text(report.get("text")):
        ref = reference["text"].split()
        if tokens_fit(ref, report):
            return ref, "reference"
    own = (report.get("text") or "").split()
    if tokens_fit(own, report):
        return own, "own"
    rx = re.findall(r"\w+|[^\w\s]", report.get("text") or "")
    return rx, "regex"


SENT_END = {".", "?", "!"}


def split_sentences(tokens):
    """
    Return list of (start, end_inclusive) token ranges.

    A "." ends a sentence only when it is followed by the end of the text, a
    capitalised word, or list numbering ("2 ."). This keeps abbreviations
    tokenised as "p . m ." or "e . g ." inside their sentence.
    """
    def is_end(i):
        t = tokens[i]
        if t in ("?", "!"):
            return True
        if not (t == "." or (t.endswith(".") and len(t) > 1)):
            return False
        # "1 ." list numbering at the start of a sentence
        if t == "." and i >= 1 and re.fullmatch(r"\d+", tokens[i - 1]) and (i == 1 or tokens[i - 2] in (".", "?", "!") or tokens[i - 2].endswith(".")):
            return False
        # single-letter abbreviation piece: "p . m ."
        if t == "." and i >= 1 and re.fullmatch(r"[A-Za-z]", tokens[i - 1]):
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            if re.fullmatch(r"[a-z]", nxt) or nxt == ".":
                return False
        if i + 1 >= len(tokens):
            return True
        nxt = tokens[i + 1]
        return nxt[:1].isupper() or re.fullmatch(r"\d+", nxt) is not None and i + 2 < len(tokens) and tokens[i + 2] == "."

    sents, start = [], 0
    for i in range(len(tokens)):
        if is_end(i):
            sents.append((start, i))
            start = i + 1
    if start < len(tokens):
        sents.append((start, len(tokens) - 1))
    return sents


def sentence_of(ix, sents):
    for sid, (s, e) in enumerate(sents):
        if s <= ix <= e:
            return sid
    return len(sents) - 1


# ---------------------------------------------------------------- styling
NODE_COLORS = {
    ("Anatomy", "definitely present"): "#4C9BE8",
    ("Observation", "definitely present"): "#E8744C",
    ("Observation", "uncertain"): "#F2C14C",
    ("Observation", "definitely absent"): "#9B59B6",
}
EDGE_STYLES = {
    "modify": dict(color="#555555", style="solid"),
    "located_at": dict(color="#2E8B57", style="solid"),
    "suggestive_of": dict(color="#C0392B", style="dashed"),
}


def node_color(label):
    parts = label.split("::")
    return NODE_COLORS.get((parts[0], parts[-1]), "#BBBBBB")


def legend_handles():
    nodes = [Patch(facecolor=c, edgecolor="black",
                   label=f"{'ANAT' if a == 'Anatomy' else 'OBS'} · {s}")
             for (a, s), c in NODE_COLORS.items()]
    edges = [Line2D([0], [0], color=st["color"], linestyle=st["style"], label=rel)
             for rel, st in EDGE_STYLES.items()]
    return nodes + edges


# ---------------------------------------------------------------- graphs
def sentence_graphs(report, tokens):
    """Split a report's KG into one MultiDiGraph per sentence."""
    sents = split_sentences(tokens)
    graphs = [nx.MultiDiGraph() for _ in sents]
    cross = [0] * len(sents)
    ents = report["entities"]
    where = {}
    for eid, e in ents.items():
        sid = sentence_of(e["start_ix"], sents)
        where[eid] = sid
        graphs[sid].add_node(eid, tokens=e["tokens"], label=e["label"],
                             ix=e["start_ix"])
    for eid, e in ents.items():
        for rel_type, tgt in e.get("relations", []):
            tgt = str(tgt)
            if tgt not in ents:
                continue
            if where[eid] == where[tgt]:
                graphs[where[eid]].add_edge(eid, tgt, relation=rel_type)
            else:
                cross[where[eid]] += 1
    texts = [" ".join(tokens[s:e + 1]) for s, e in sents]
    return graphs, texts, cross


def draw(g, title, sentence_text, path, dpi):
    fig, ax = plt.subplots(figsize=(10, 7))
    ax.set_title(f"{title}\n{g.number_of_nodes()} entities · {g.number_of_edges()} relations", fontsize=11)
    ax.axis("off")

    if g.number_of_nodes() == 0:
        ax.text(0.5, 0.5, "(no entities)", ha="center", va="center", transform=ax.transAxes)
    else:
        und = nx.Graph(g)
        try:
            pos = nx.kamada_kawai_layout(und) if g.number_of_nodes() > 1 else {n: (0, 0) for n in g}
        except Exception:
            pos = nx.spring_layout(und, seed=42, k=1.2)
        nx.draw_networkx_nodes(g, pos, ax=ax, node_color=[node_color(g.nodes[n]["label"]) for n in g],
                               node_size=1000, edgecolors="black", linewidths=0.6)
        # Two entities can carry the same word -- "chronic right pneumonia , could
        # be exogenous lipoid pneumonia" has two -- and they are different nodes
        # with different ids. They are drawn with the word alone; their position
        # in the sentence is in the CSV if you need to tell them apart.
        nx.draw_networkx_labels(g, pos, ax=ax, font_size=8,
                                labels={n: textwrap.fill(g.nodes[n]["tokens"], 14)
                                        for n in g})
        for rel, st in EDGE_STYLES.items():
            edges = [(u, v) for u, v, d in g.edges(data=True) if d["relation"] == rel]
            if edges:
                nx.draw_networkx_edges(g, pos, ax=ax, edgelist=edges, edge_color=st["color"],
                                       style=st["style"], arrows=True, arrowsize=14, width=1.4,
                                       node_size=1000, connectionstyle="arc3,rad=0.08")
        other = [(u, v) for u, v, d in g.edges(data=True) if d["relation"] not in EDGE_STYLES]
        if other:
            nx.draw_networkx_edges(g, pos, ax=ax, edgelist=other, edge_color="#999999",
                                   arrows=True, node_size=1000)
        if g.number_of_edges():
            nx.draw_networkx_edge_labels(
                g, pos, ax=ax, font_size=7,
                edge_labels={(u, v): d["relation"] for u, v, d in g.edges(data=True)},
                bbox=dict(boxstyle="round,pad=0.1", fc="white", ec="none", alpha=0.7))
        ax.margins(0.2)

    fig.text(0.5, 0.02, textwrap.fill(sentence_text, 120), ha="center", va="bottom", fontsize=9)
    fig.legend(handles=legend_handles(), loc="upper right", fontsize=7, frameon=False)
    fig.tight_layout(rect=(0, 0.08, 1, 1))
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=dpi)
    plt.close(fig)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ground-truth", help="optional ground-truth KG JSON; when given, its graphs are "
                                           "plotted too and its tokenisation defines the sentences")
    ap.add_argument("--model-kg", required=True, help="KG JSON produced by the model")
    ap.add_argument("--model", help="model name, used in titles and as the folder name "
                                    "(default: the --model-kg file name)")
    ap.add_argument("--transcripts", nargs="*", type=int, help="transcript ids to plot (default: all)")
    ap.add_argument("--out", default="kg_sentences", help="output folder")
    ap.add_argument("--keep-empty", action="store_true", help="also plot sentences with no entities in either KG")
    ap.add_argument("--dpi", type=int, default=130)
    args = ap.parse_args()

    model_name = args.model or Path(args.model_kg).stem
    out = Path(args.out)
    model_dir = out / slug(model_name)
    model_dir.mkdir(parents=True, exist_ok=True)
    gt_dir = out / "ground_truth"

    my_reports = load_reports(args.model_kg)
    gt_reports = load_reports(args.ground_truth) if args.ground_truth else None
    if gt_reports is None:
        keys = sorted(my_reports, key=lambda k: int(k) if k.isdigit() else k)
    else:
        gt_dir.mkdir(parents=True, exist_ok=True)
        keys = [k for k in sorted(my_reports, key=lambda k: int(k) if k.isdigit() else k)
                if k in gt_reports]
        skipped = len(my_reports) - len(keys)
        if skipped:
            print(f"WARNING: {skipped} transcripts of {model_name} are not in the "
                  f"ground truth and are not plotted.")
    ids = [str(t) for t in args.transcripts] if args.transcripts else keys

    index_rows, n_png = [], 0
    for tid in ids:
        if tid not in my_reports:
            print(f"skip transcript {tid}: not in {model_name}")
            continue
        my = my_reports[tid]
        gt = gt_reports.get(tid) if gt_reports else None

        my_tokens, my_src = get_tokens(my, reference=gt)
        if my_src == "regex":
            print(f"transcript {tid}: token indices could not be matched exactly "
                  f"({model_name}={my_src}); sentence assignment may be approximate")
        my_graphs, my_texts, my_cross = sentence_graphs(my, my_tokens)

        if gt is None:
            gt_graphs, sent_texts, gt_cross = [], my_texts, []
        else:
            gt_tokens, _ = get_tokens(gt)
            # sentences are defined on the ground-truth text so ids line up in both folders
            gt_graphs, sent_texts, gt_cross = sentence_graphs(gt, gt_tokens)
            if len(my_graphs) != len(gt_graphs):
                print(f"transcript {tid}: sentence counts differ "
                      f"(ground truth={len(gt_graphs)}, {model_name}={len(my_graphs)})")

        for sid in range(max(len(gt_graphs), len(my_graphs))):
            g_gt = gt_graphs[sid] if sid < len(gt_graphs) else nx.MultiDiGraph()
            g_my = my_graphs[sid] if sid < len(my_graphs) else nx.MultiDiGraph()
            text = sent_texts[sid] if sid < len(sent_texts) else my_texts[sid]

            empty = g_my.number_of_nodes() == 0 and g_gt.number_of_nodes() == 0
            row = {
                "transcript_id": tid,
                "sentence_id": sid,
                "sentence_text": text,
                "model": model_name,
                "model_entities": g_my.number_of_nodes(),
                "model_relations": g_my.number_of_edges(),
                "model_cross_sentence_relations": my_cross[sid] if sid < len(my_cross) else 0,
                "model_png": "",
            }
            if gt_reports:
                row.update({
                    "gt_entities": g_gt.number_of_nodes(),
                    "gt_relations": g_gt.number_of_edges(),
                    "gt_cross_sentence_relations": gt_cross[sid] if sid < len(gt_cross) else 0,
                    "gt_png": "",
                })
            if not empty or args.keep_empty:
                folder = f"transcript_{int(tid):04d}" if str(tid).isdigit() else f"transcript_{slug(str(tid))}"
                name = Path(folder) / f"sentence_{sid:02d}.png"
                title = f"Transcript {tid} · Sentence {sid}"
                draw(g_my, f"{model_name} · {title}", text, model_dir / name, args.dpi)
                row["model_png"] = str(Path(slug(model_name)) / name)
                n_png += 1
                if gt_reports:
                    draw(g_gt, f"Ground truth · {title}", text, gt_dir / name, args.dpi)
                    row["gt_png"] = str(Path("ground_truth") / name)
                    n_png += 1
            index_rows.append(row)
        print(f"transcript {tid}: {len(my_graphs)} sentences")

    with open(out / "sentences_index.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(index_rows[0]))
        w.writeheader()
        w.writerows(index_rows)

    print(f"\n{len(index_rows)} sentences, {n_png} PNGs for {model_name} -> {out.resolve()}")


if __name__ == "__main__":
    main()