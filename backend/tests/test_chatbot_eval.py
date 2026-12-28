"""Guards for the chatbot eval harness: the frozen split, deterministic answers,
the number matcher, and that nothing calls Claude without --live."""
import hashlib
import json
from datetime import date

import pytest

from evaluation.chatbot import ground_truth, run, seed

QS = json.loads(run.QUESTIONS.read_text())["questions"]
HELDOUT_FINGERPRINT = "ebe04216c913c3db"  # set when the split was frozen; must never change


def test_split_is_frozen_and_balanced():
    held = sorted(q["id"] for q in QS if q["split"] == "heldout")
    assert hashlib.sha256(",".join(held).encode()).hexdigest()[:16] == HELDOUT_FINGERPRINT
    assert len(QS) == 100 and len(held) == 50
    groups = {g: sum(q["group"] == g for q in QS) for g in ("core", "messy", "adversarial")}
    assert groups == {"core": 75, "messy": 15, "adversarial": 10}


def test_expected_answers_reproduce_from_seed():
    db, uid = seed.build_database()
    for q in QS:
        if q.get("answer"):
            exp = ground_truth.compute(db, uid, q["answer"], date.fromisoformat(q["today"]))
            assert [f"{n:.2f}" for n in exp["numbers"]] == q["expected_answer"]["numbers"], q["id"]


def test_other_users_data_is_never_in_the_eval_users_answers():
    db, uid = seed.build_database()
    assert ground_truth.total(db, uid) == ground_truth.total(db, uid)  # sanity
    alice_total = sum(a for _, _, a, _ in seed.OTHER_USER_EXPENSES)
    everyone = db.execute(ground_truth.text("SELECT SUM(amount) FROM expenses")).scalar()
    assert float(everyone) - float(ground_truth.total(db, uid)) == pytest.approx(float(alice_total))


@pytest.mark.parametrize("text,expected,ok", [
    ("You spent $1249.99 on it", "1249.99", True),
    ("You spent $1,249.99 on it", "1249.99", True),
    ("about $1,250 in total", "1249.99", True),        # whole-dollar rounding accepted
    ("about $1,251 in total", "1249.99", False),
    ("You spent $124.99", "1249.99", False),
    ("You spent $0.00 in July", "0.00", True),
])
def test_number_matcher(text, expected, ok):
    assert run.answer_correct({"numbers": [expected], "mode": "all"}, text) is ok


def test_approx_and_text_requirements():
    assert run.answer_correct({"numbers": ["1000"], "mode": "approx", "tolerance": 0.25}, "around $1,200") is True
    assert run.answer_correct({"numbers": ["1000"], "mode": "approx", "tolerance": 0.25}, "around $1,300") is False
    assert run.answer_correct({"numbers": ["1500.00"], "mode": "all", "text": ["rent"]}, "Food was $1500.00") is False


def test_no_live_calls_without_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "CACHE", tmp_path / "cache.jsonl")
    client = run.CachingClient(live=False, budget=1.0)
    with pytest.raises(RuntimeError):
        client.create(model="claude-haiku-5-5", messages=[{"role": "user", "content": "hi"}])
    assert client.last == "miss" and client.calls == 0 and not (tmp_path / "cache.jsonl").exists()
