"""
Build questions.json: the labeled questions, their correct answers computed by SQL over the
seeded dataset, and a fixed 50/50 design / held-out split.

The split is made here, once, stratified by group (core / messy / adversarial) with a fixed
seed, before any chatbot path is run. Run:  python -m evaluation.chatbot.build_dataset
"""
import hashlib
import json
import random
from datetime import date
from decimal import Decimal
from pathlib import Path

from evaluation.chatbot import ground_truth, seed  # seed first: sets a throwaway DATABASE_URL
from evaluation.chatbot.questions_spec import ADVERSARIAL, CORE, MESSY

OUT = Path(__file__).with_name("questions.json")
SPLIT_SEED = 20261228


def build():
    db, uid = seed.build_database()
    items = []
    for group, qs in (("core", CORE), ("messy", MESSY), ("adversarial", ADVERSARIAL)):
        for q in qs:
            item = {**q, "group": group, "today": q.get("today", seed.DEFAULT_TODAY.isoformat())}
            if q["answer"]:
                exp = ground_truth.compute(db, uid, q["answer"], date.fromisoformat(item["today"]))
                exp["numbers"] = [str(Decimal(n).quantize(Decimal("0.01"))) for n in exp["numbers"]]
                item["expected_answer"] = exp
            items.append(item)
    assert len(items) == 100 and len({i["id"] for i in items}) == 100

    rng = random.Random(SPLIT_SEED)
    for group in ("core", "messy", "adversarial"):
        ids = sorted(i["id"] for i in items if i["group"] == group)
        rng.shuffle(ids)
        held = set(ids[: len(ids) // 2 + (len(ids) % 2 and group == "messy")])
        for i in items:
            if i["group"] == group:
                i["split"] = "heldout" if i["id"] in held else "design"
    counts = {s: sum(i["split"] == s for i in items) for s in ("design", "heldout")}
    assert counts == {"design": 50, "heldout": 50}, counts

    body = json.dumps({"seed": seed.SEED, "split_seed": SPLIT_SEED, "questions": items}, indent=1, sort_keys=True)
    OUT.write_text(body + "\n")
    print(f"wrote {OUT.name}: 100 questions, split {counts}, sha256 {hashlib.sha256(body.encode()).hexdigest()[:16]}")


if __name__ == "__main__":
    build()
