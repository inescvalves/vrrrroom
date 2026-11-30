#!/usr/bin/env python3
"""
Build ontology.json: the 21 REFLACX abnormalities, each with a definition, the
English phrases inherited from the CheXpert labeler, and an empty Portuguese
slot for you to fill.

    REFLACX is canonical (it is what the ellipse annotations use).
    CheXpert is a mapping, kept so results can also be reported on its 14
    observations and so its phrase files can be reused.

What the script does:
  * reads phrases/mention/*.txt and phrases/unmention/*.txt;
  * expands the CheXpert stems into readable words ("atelecta" -> atelectasis,
    atelectatic), because those files are written for substring matching;
  * resolves the underscore convention (_line_ = whole word, drain_ = prefix);
  * merges them with the hand-written table below;
  * writes ontology.json and prints where each label's phrases came from.

Each entry has three fields: definition, mention, unmention. Portuguese terms go
into the same mention list -- the matcher does not care which language a phrase
is in, and keeping one list avoids having to decide the language up front.

no_finding.txt is NOT a list of abnormalities -- it marks findings that stop a
report being "no finding" -- so it is never inherited wholesale. A few of its
entries name REFLACX labels that CheXpert has no class for (emphysema, hernia);
those appear in EXTRA_EN below, picked by hand.

Usage:
    python build_ontology.py --phrases phrases --out ontology.json
"""
import argparse
import json
import re
from pathlib import Path


# --------------------------------------------------------------- hand-written
# Everything that needs human judgement lives here. Edit this, not the code.
#
#   definition    one line, the criterion that decides a mention; it is what
#                 transfers to Portuguese, unlike the phrases
#   chexpert      the CheXpert observation this maps to, or None when CheXpert
#                 has no equivalent; not written to the JSON, but kept here so
#                 results can also be reported on the CheXpert 14
#   from_files    phrase files inherited whole (only where the mapping is close)
#   unmention_from  extra files whose unmention list applies here as well; used
#                 when several REFLACX labels share one CheXpert class
#   extra_en      English phrases added by hand, including ones cherry-picked
#                 from no_finding.txt and lung_opacity.txt

REFLACX = {
    "Airway wall thickening": dict(
        definition="thickened bronchial walls",
        chexpert=None, from_files=[],
        extra_en=["airway wall thickening", "bronchial wall thickening",
                  "peribronchial thickening", "bronchial cuffing"]),

    "Atelectasis": dict(
        definition="collapse or incomplete expansion of lung tissue",
        chexpert="Atelectasis", from_files=["atelectasis"], extra_en=[]),

    "Consolidation": dict(
        definition="alveolar air replaced by fluid or tissue, opacifying the lung",
        chexpert="Consolidation", from_files=["consolidation"], extra_en=[]),

    "Emphysema & High lung volume/emphysema": dict(
        definition="destruction of alveolar walls, or lungs expanded beyond normal volume",
        chexpert=None, from_files=[],
        extra_en=["emphysema", "hyperinflation", "hyperinflated", "hyperexpansion",
                  "high lung volumes", "increased lung volumes"]),

    "Enlarged cardiac silhouette": dict(
        definition="the heart shadow is larger than normal",
        chexpert="Cardiomegaly", from_files=["cardiomegaly"],
        extra_en=["enlarged cardiac silhouette"]),

    "Enlarged hilum": dict(
        definition="one or both hila are larger or denser than normal",
        chexpert=None, from_files=[],
        extra_en=["enlarged hilum", "hilar enlargement", "hilar prominence",
                  "prominent hila", "hilar fullness"]),

    "Fibrosis & Interstitial lung disease": dict(
        definition="scarring or chronic interstitial change in the lung parenchyma",
        chexpert=None, from_files=[],
        extra_en=["fibrosis", "interstitial lung disease", "interstitial markings",
                  "interstitial pattern", "reticular pattern", "reticulation",
                  "parenchymal scarring", "honeycombing"]),

    "Fracture & Acute fracture": dict(
        definition="a break in a bone, acute or old",
        chexpert="Fracture", from_files=["fracture"],
        extra_en=["acute fracture"]),

    "Groundglass opacity": dict(
        definition="hazy increased attenuation that does not obscure the vessels",
        chexpert=None, from_files=[],
        extra_en=["groundglass opacity", "ground glass opacity",
                  "ground-glass opacity", "ground glass"]),

    "Hiatal hernia": dict(
        definition="stomach herniating through the oesophageal hiatus",
        chexpert=None, from_files=[],
        extra_en=["hiatal hernia", "hiatus hernia"]),

    "Mass": dict(
        definition="a lesion larger than 3 cm",
        chexpert="Lung Lesion", from_files=[], unmention_from=["lung_lesion"],
        extra_en=["mass", "tumor", "neoplasm", "carcinoma"]),

    "Nodule": dict(
        definition="a rounded lesion up to 3 cm",
        chexpert="Lung Lesion", from_files=[], unmention_from=["lung_lesion"],
        extra_en=["nodule", "nodular opacity", "nodular density", "lump"]),

    "Lung nodule or mass": dict(
        definition="a nodule or a mass, when the report does not separate the two",
        chexpert="Lung Lesion", from_files=["lung_lesion"], extra_en=[]),

    "Pleural abnormality": dict(
        definition="any pleural change other than an effusion or thickening",
        chexpert="Pleural Other", from_files=[],
        extra_en=["pleural abnormality", "pleural plaque", "pleural calcification"]),

    "Pleural effusion": dict(
        definition="fluid in the pleural space",
        chexpert="Pleural Effusion", from_files=["pleural_effusion"],
        extra_en=["blunting of the costophrenic angle", "fluid layering"]),

    "Pleural thickening": dict(
        definition="thickened pleura, without fluid",
        chexpert="Pleural Other", from_files=[],
        extra_en=["pleural thickening", "pleural scar", "fibrothorax",
                  "pleuro-parenchymal scar"]),

    "Pneumothorax": dict(
        definition="air in the pleural space",
        chexpert="Pneumothorax", from_files=["pneumothorax"], extra_en=[]),

    "Pulmonary edema": dict(
        definition="fluid in the lung interstitium or alveoli",
        chexpert="Edema", from_files=["edema"], extra_en=[]),

    "Quality issue": dict(
        definition="the image itself limits interpretation: positioning, penetration, motion",
        chexpert=None, from_files=[],
        extra_en=["rotated", "underpenetrated", "overpenetrated", "motion artifact",
                  "poor inspiration", "low lung volumes", "limited study",
                  "suboptimal", "technically limited"]),

    "Support devices": dict(
        definition="any tube, line, catheter, lead or implanted hardware",
        chexpert="Support Devices", from_files=["support_devices"], extra_en=[]),

    "Wide mediastinum & Abnormal mediastinal contour": dict(
        definition="the mediastinum is widened or its contour is abnormal",
        chexpert="Enlarged Cardiomediastinum", from_files=["enlarged_cardiomediastinum"],
        extra_en=["wide mediastinum", "widened mediastinum",
                  "abnormal mediastinal contour"]),
}

# CheXpert files are written for substring matching, so several entries are
# stems. These are the readable words each stem stands for.
STEMS = {
    "atelecta": ["atelectasis", "atelectatic"],
    "consolidat": ["consolidation", "consolidative"],
    "opaci": ["opacity", "opacities", "opacification"],
    "calcifi": ["calcification", "calcified"],
    "degenera": ["degenerative", "degeneration"],
    "hyperinflat": ["hyperinflation", "hyperinflated"],
    "atherosclero": ["atherosclerosis", "atherosclerotic"],
    "prominen": ["prominent", "prominence"],
    "reticula": ["reticular", "reticulation"],
    "inflam": ["inflammation", "inflammatory"],
    "arthroplast": ["arthroplasty"],
    "calcified nodul": ["calcified nodule", "calcified nodules"],
    "pacer": ["pacer", "pacemaker"],
}


# --------------------------------------------------------------- reading
def read_phrases(path):
    """
    One phrase per line. The underscore marks a boundary in the original
    substring matcher: '_line_' is the whole word, 'drain_' a prefix,
    '_mediastinum' a suffix. Stems are expanded through STEMS.
    """
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        phrase = line.strip().lower()
        if not phrase or phrase.startswith("#"):
            continue
        phrase = phrase.strip("_").replace("_", " ").strip()
        if not phrase:
            continue
        out += STEMS.get(phrase, [phrase])
    return out


def dedupe(phrases):
    """Keep order, drop repeats, drop a phrase already contained in a shorter one."""
    seen, out = set(), []
    for p in sorted(set(phrases), key=len):
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
    return sorted(out)


# --------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--phrases", default="phrases",
                    help="folder holding mention/ and unmention/ (default: phrases)")
    ap.add_argument("--out", default="ontology.json")
    args = ap.parse_args()

    base = Path(args.phrases)
    mention_dir, unmention_dir = base / "mention", base / "unmention"
    if not mention_dir.is_dir():
        raise SystemExit(f"not found: {mention_dir}")

    ontology, report = {}, []
    for label, spec in REFLACX.items():
        inherited, excludes = [], []
        for name in spec["from_files"]:
            inherited += read_phrases(mention_dir / f"{name}.txt")
            excludes += read_phrases(unmention_dir / f"{name}.txt")
        for name in spec.get("unmention_from", []):
            excludes += read_phrases(unmention_dir / f"{name}.txt")

        mention = dedupe(inherited + spec["extra_en"] + [label.split(" & ")[0].lower()])
        unmention = dedupe(excludes)
        ontology[label] = {
            "definition": spec["definition"],
            "mention": mention,
            "unmention": unmention,
        }
        report.append((label, len(mention), len(dedupe(inherited)),
                       len(spec["extra_en"]), len(unmention)))

    Path(args.out).write_text(
        json.dumps(ontology, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"{'label':<48}{'mention':>9}{'inherit':>9}{'hand':>6}{'unment':>8}")
    print("-" * 80)
    for label, n_men, n_inh, n_hand, n_unm in report:
        print(f"{label:<48}{n_men:>9}{n_inh:>9}{n_hand:>6}{n_unm:>8}")

    no_chexpert = [l for l, s in REFLACX.items() if s["chexpert"] is None]
    print(f"\n{len(ontology)} labels -> {Path(args.out).resolve()}")
    print(f"{len(no_chexpert)} with no CheXpert equivalent, written from scratch: "
          f"{', '.join(no_chexpert)}")
    print("\nNext: add the Portuguese terms to the same mention lists, then have a "
          "radiologist review the file.")


if __name__ == "__main__":
    main()