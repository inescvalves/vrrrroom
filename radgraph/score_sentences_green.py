import argparse
import csv
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sentences", required=True, help="CSV from kg_to_sentences.py")
    ap.add_argument("--out", help="CSV with the per-report scores and error analysis")
    ap.add_argument("--batch-size", type=int, help="lower it if the GPU runs out of memory")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--print", dest="show", action="store_true")
    args = ap.parse_args()

    import torch
    if not torch.cuda.is_available():
        sys.exit("GREEN needs a GPU: this is a 7B model and the library pins it to cuda.\n"
                 "Run this on the server, inside its virtualenv.")

    rows = list(csv.DictReader(open(args.sentences, encoding="utf-8")))
    if args.limit:
        rows = rows[:args.limit]

    originals = [r["text"] for r in rows]
    verbalisations = [r["sentences"] for r in rows]

    from green_score import GREEN
    model_name = "StanfordAIMI/GREEN-radllama2-7b"
    green_scorer = GREEN(model_name, output_dir=".")
    if args.batch_size:
        green_scorer.batch_size = args.batch_size

    mean, std, green_score_list, summary, result_df = green_scorer(
        refs=originals, hyps=verbalisations)

    print(f"\nreports: {len(rows)}")
    print(f"GREEN:   {mean:.4f} (std {std:.4f})")
    print(summary)

    if args.show:
        for index, row in result_df.iterrows():
            print(f"\nRow {index}:")
            for col_name in result_df.columns:
                print(f"{col_name}: {row[col_name]}")

    if args.out:
        result_df.insert(0, "report_id", [r["report_id"] for r in rows])
        result_df.to_csv(args.out, index=False)
        print(f"\nper-report scores -> {Path(args.out).resolve()}")


if __name__ == "__main__":
    main()