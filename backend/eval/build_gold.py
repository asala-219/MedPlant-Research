"""
Build the gold evaluation set for the GraphRAG chatbot from omani_ethno.db.

Every expected answer is read from the database (which is built from the
approved CSV), so scores measure how well the chatbot surfaces what the data
actually says. Output: eval/gold_questions.json

Question types
  condition_label    "Which plants are used for fever?"          (EN, canonical name)
  condition_synonym  "Which plants help with stomachache?"       (EN, paraphrase)
  condition_lay      "What herbs soothe an upset tummy?"         (EN, everyday wording)
  condition_ar       "ما النباتات المستخدمة لعلاج الحمّى؟"        (AR, Arabic condition name)
  plant_scientific   "What is Ecbolium viride used for?"          (EN, one gold plant)
  plant_local        "What is Thwaimah used for?"                 (EN transliterated local name)
  plant_local_ar     "ما استخدامات نبات ثويمة؟"                    (AR local name)
  compound           "Which plants contain quercetin?"
  family             "Which plants belong to the Fabaceae family?"
  out_of_scope       questions the dataset cannot answer (expect abstention)

Usage:  python eval/build_gold.py
"""

import json
import random
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from data_loader import DB_PATH  # noqa: E402

OUT_PATH = Path(__file__).parent / "gold_questions.json"
SEED = 42
N_PLANT_SCIENTIFIC = 40
N_PLANT_LOCAL = 30
N_COMPOUNDS = 30

# Paraphrased questions that avoid the canonical condition label, to test
# whether entity linking copes with the words users actually type.
PARAPHRASES = {
    "Allergy": "Which plants help with allergies?",
    "Antimicrobial": "Which plants have antibacterial or antifungal uses?",
    "Bites & Stings": "Which plants are used for scorpion stings or snake bites?",
    "Bleeding / Hemorrhage": "Which plants stop bleeding?",
    "Bone / Fracture": "Which plants are used for broken bones?",
    "Constipation": "Which plants are used as a laxative?",
    "Cough / Expectorant": "Which plants are used as an expectorant for cough?",
    "Diabetes": "What plants are used for diabetic patients?",
    "Diarrhea": "Which plants treat dysentery?",
    "Digestive disorders": "Which plants help with indigestion?",
    "Diuretic uses": "Which plants are used as a diuretic?",
    "Ear infections": "Which plants treat earache?",
    "Edema / Swelling": "Which plants reduce swelling?",
    "Eye disorders": "Which plants are used for eye problems?",
    "Fever": "Which plants are used to bring down a febrile illness?",
    "General tonic": "Which plants are taken as a tonic?",
    "Hemorrhoids": "Which plants are used for piles?",
    "Hypertension": "Which plants lower blood pressure?",
    "Inflammation": "Which plants have anti-inflammatory uses?",
    "Liver diseases": "Which plants are used for jaundice?",
    "Malaria": "Which plants are antimalarial?",
    "Oral / Dental": "Which plants are used for gum infections?",
    "Pain relief": "Which plants are used as an analgesic?",
    "Parasitic infections": "Which plants are used against intestinal worms?",
    "Rheumatism / Arthritis": "Which plants help with arthritis?",
    "Skin disorders": "Which plants treat skin rashes?",
    "Stomach ailments": "Which plants help with stomachache?",
    "Toothache": "Which plants relieve tooth pain?",
    "Wound healing": "Which plants help wounds heal?",
    "Acne / Pimples": "Which plants are used for pimples?",
    "Nausea / Vomiting": "Which plants stop vomiting?",
}

# Everyday-language questions, kept apart from PARAPHRASES so their score is
# reported separately. Written after the chatbot's synonym list, by the same
# author, so treat them as a sanity check rather than a blind test.
LAY_QUESTIONS = {
    "Stomach ailments": "What herbs soothe an upset tummy?",
    "Cough / Expectorant": "Which plants calm a persistent cough?",
    "Diabetes": "Are there plants that help control blood sugar?",
    "Hypertension": "Which herbs are good for high blood pressure?",
    "Skin disorders": "What plants are applied to itchy skin?",
    "Toothache": "What do people chew for sore teeth?",
    "Fever": "Which plants reduce a high temperature?",
    "Headache": "Which plants are used for migraines?",
    "Rheumatism / Arthritis": "What helps with aching joints?",
    "Kidney disorders": "Which plants are used for kidney stones?",
    "Urinary disorders": "What can help with a burning feeling when urinating?",
    "Bites & Stings": "What is applied to a snakebite?",
    "Wound healing": "Which plants are put on cuts?",
    "Eye disorders": "Which plants are used for sore eyes?",
    "Constipation": "What helps when you are constipated?",
    "Edema / Swelling": "Which plants reduce swollen legs?",
    "Nausea / Vomiting": "What stops someone from throwing up?",
    "Digestive disorders": "Which plants relieve bloating after meals?",
    "Bleeding / Hemorrhage": "Which plants stop a nosebleed?",
    "Respiratory disorders": "Which plants help with breathing problems?",
}

OUT_OF_SCOPE = [
    ("en", "Which plants treat COVID-19?"),
    ("en", "Which Omani plants are used for Alzheimer's disease?"),
    ("en", "Which plants treat multiple sclerosis?"),
    ("en", "What is Panax ginseng used for?"),
    ("en", "Which plants contain caffeine?"),
    ("en", "Who won the 2022 football World Cup?"),
    ("ar", "ما النباتات التي تعالج مرض باركنسون؟"),
    ("ar", "ما النباتات التي تحتوي على النيكوتين؟"),
]


def first_name(names: str | None) -> str | None:
    if not names:
        return None
    for sep in ("،", ","):
        names = names.replace(sep, "|")
    parts = [p.strip() for p in names.split("|") if p.strip()]
    return parts[0] if parts else None


def main() -> None:
    rng = random.Random(SEED)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    plants = cur.execute(
        "SELECT id, scientific_name, local_name, local_name_ar, family FROM plants ORDER BY id"
    ).fetchall()
    sci_by_id = {p["id"]: p["scientific_name"] for p in plants}

    questions: list[dict] = []

    def add(qtype: str, lang: str, question: str, gold_ids, **extra) -> None:
        questions.append({
            "id": f"{qtype}-{len([q for q in questions if q['type'] == qtype]) + 1:03d}",
            "type": qtype,
            "lang": lang,
            "question": question,
            "gold_plants": sorted(sci_by_id[i] for i in gold_ids),
            **extra,
        })

    # ---- conditions ----
    cond_plants: dict[int, set[int]] = defaultdict(set)
    for row in cur.execute("SELECT plant_id, condition_id FROM plant_conditions"):
        cond_plants[row["condition_id"]].add(row["plant_id"])

    for c in cur.execute("SELECT id, name, name_ar FROM conditions ORDER BY name").fetchall():
        gold = cond_plants[c["id"]]
        if not gold:
            continue
        label = c["name"]
        add("condition_label", "en", f"Which plants are used for {label.lower()}?", gold,
            target=label)
        if label in PARAPHRASES:
            add("condition_synonym", "en", PARAPHRASES[label], gold, target=label)
        if label in LAY_QUESTIONS:
            add("condition_lay", "en", LAY_QUESTIONS[label], gold, target=label)
        if c["name_ar"]:
            add("condition_ar", "ar", f"ما النباتات المستخدمة لعلاج {c['name_ar']}؟", gold,
                target=label)

    # ---- plant lookups ----
    for p in rng.sample(list(plants), N_PLANT_SCIENTIFIC):
        add("plant_scientific", "en",
            f"What is {p['scientific_name']} used for in traditional medicine?", {p["id"]},
            target=p["scientific_name"])

    # Local names shared by several plants are ambiguous; keep unique ones only.
    local_owner: dict[str, set[int]] = defaultdict(set)
    local_ar_owner: dict[str, set[int]] = defaultdict(set)
    for p in plants:
        if (n := first_name(p["local_name"])) and len(n) > 3:
            local_owner[n.lower()].add(p["id"])
        if (n := first_name(p["local_name_ar"])) and len(n) > 2:
            local_ar_owner[n].add(p["id"])

    unique_local = [p for p in plants
                    if (n := first_name(p["local_name"])) and len(local_owner.get(n.lower(), ())) == 1]
    for p in rng.sample(unique_local, min(N_PLANT_LOCAL, len(unique_local))):
        name = first_name(p["local_name"])
        add("plant_local", "en", f"What is {name} used for?", {p["id"]},
            target=p["scientific_name"], local_name=name)

    unique_local_ar = [p for p in plants
                       if (n := first_name(p["local_name_ar"])) and len(local_ar_owner.get(n, ())) == 1]
    for p in rng.sample(unique_local_ar, min(N_PLANT_LOCAL, len(unique_local_ar))):
        name = first_name(p["local_name_ar"])
        add("plant_local_ar", "ar", f"ما استخدامات نبات {name}؟", {p["id"]},
            target=p["scientific_name"], local_name=name)

    # ---- compounds ----
    comp_plants: dict[int, set[int]] = defaultdict(set)
    comp_name: dict[int, str] = {}
    for row in cur.execute(
        "SELECT pc.plant_id, c.id, c.name FROM plant_compounds pc JOIN compounds c ON c.id = pc.compound_id"
    ):
        comp_plants[row["id"]].add(row["plant_id"])
        comp_name[row["id"]] = row["name"]
    for cid in rng.sample(sorted(comp_plants), min(N_COMPOUNDS, len(comp_plants))):
        add("compound", "en", f"Which plants contain {comp_name[cid]}?", comp_plants[cid],
            target=comp_name[cid])

    # ---- families (2+ plants, so ranking matters) ----
    fam_plants: dict[str, set[int]] = defaultdict(set)
    for p in plants:
        if p["family"]:
            fam_plants[p["family"]].add(p["id"])
    for fam in sorted(fam_plants):
        if len(fam_plants[fam]) >= 2:
            add("family", "en", f"Which plants belong to the {fam} family?", fam_plants[fam],
                target=fam)

    # ---- out of scope ----
    for lang, q in OUT_OF_SCOPE:
        add("out_of_scope", lang, q, set())

    con.close()
    OUT_PATH.write_text(json.dumps(questions, ensure_ascii=False, indent=2), encoding="utf-8")
    counts: dict[str, int] = defaultdict(int)
    for q in questions:
        counts[q["type"]] += 1
    print(f"Wrote {len(questions)} questions to {OUT_PATH}")
    for t, n in counts.items():
        print(f"  {t:18s} {n}")


if __name__ == "__main__":
    main()
