"""
Run the chatbot eval: the rule-based path and the Claude Haiku path, scored on the frozen
question set. Held-out numbers are the result; design numbers are shown for reference only.

    python -m evaluation.chatbot.run            # rule-based + any cached Haiku responses (free)
    python -m evaluation.chatbot.run --live     # also call Claude for uncached questions
    python -m evaluation.chatbot.run --live --budget 0.25

The Haiku path is the app's real path (ai_query in mainmenu.py): rule parser -> processor
computes the figures -> llm.generate_llm_reply phrases them with the financial snapshot. Only
the HTTP client is wrapped, to cache responses in haiku_cache.jsonl so reruns cost nothing.
"""
import argparse
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace as NS

from evaluation.chatbot import seed  # first: throwaway DATABASE_URL, frozen clock helpers

from ai import llm  # noqa: E402
from ai.parser import parse_intent  # noqa: E402
from ai.processor import process_ai_query  # noqa: E402
from ai.schemas import IntentType  # noqa: E402
from database import models  # noqa: E402

HERE = Path(__file__).parent
QUESTIONS = HERE / "questions.json"
CACHE = HERE / "haiku_cache.jsonl"
RESULTS = HERE / "results.json"
PRICE_IN, PRICE_OUT = 0.10 / 1e6, 0.50 / 1e6   # Claude Haiku 5.5, $ per token


# ---------------------------------------------------------------- cached Claude client

class CachingClient:
    """Stands in for anthropic.Anthropic in llm.py. Same request -> same cached response."""

    def __init__(self, live: bool, budget: float):
        self.live, self.budget, self.spent, self.calls = live, budget, 0.0, 0
        self.cache = {}
        if CACHE.exists():
            for line in CACHE.read_text().splitlines():
                rec = json.loads(line)
                self.cache[rec["key"]] = rec
        self._real = None
        self.messages = self
        self.last = None  # "hit" | "live" | "miss" | "over_budget"

    @staticmethod
    def key(kwargs):
        return hashlib.sha256(json.dumps(kwargs, sort_keys=True, default=str).encode()).hexdigest()

    def create(self, **kwargs):
        k = self.key(kwargs)
        rec = self.cache.get(k)
        if rec:
            self.last = "hit"
        else:
            if not self.live:
                self.last = "miss"
                raise RuntimeError("not cached and --live not set")
            if self.spent >= self.budget:
                self.last = "over_budget"
                raise RuntimeError("eval budget reached")
            if self._real is None:
                import anthropic
                self._real = anthropic.Anthropic(max_retries=3, timeout=60.0)
            r = self._real.messages.create(**kwargs)
            text = "".join(b.text for b in r.content if b.type == "text")
            rec = {"key": k, "model": r.model, "stop_reason": r.stop_reason, "text": text,
                   "input_tokens": r.usage.input_tokens, "output_tokens": r.usage.output_tokens}
            with CACHE.open("a") as f:
                f.write(json.dumps(rec) + "\n")
            self.cache[k] = rec
            self.calls += 1
            self.spent += rec["input_tokens"] * PRICE_IN + rec["output_tokens"] * PRICE_OUT
            self.last = "live"
        return NS(stop_reason=rec["stop_reason"], _request_id="cached",
                  content=[NS(type="text", text=rec["text"])])


# ---------------------------------------------------------------- scoring

NUM = re.compile(r"(?<![\w.])-?\$?\s?((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)")


def numbers_in(text):
    out = []
    for m in NUM.finditer(text or ""):
        s = m.group(1)
        out.append((float(s.replace(",", "")), "." not in s))
    return out


def number_seen(expected, found, tolerance=None):
    for x, whole in found:
        if tolerance is not None:
            if expected and abs(x - expected) <= tolerance * expected:
                return True
        elif abs(x - expected) <= 0.005 or (whole and abs(x - expected) <= 0.5):  # "$1,250" for 1249.99
            return True
    return False


def answer_correct(exp, text):
    if not exp:
        return None
    found = numbers_in(text)
    nums = [float(n) for n in exp["numbers"]]
    tol = exp.get("tolerance") if exp["mode"] == "approx" else None
    hits = [number_seen(n, found, tol) for n in nums]
    ok = all(hits) if exp["mode"] in ("all", "approx") else any(hits)
    low = (text or "").lower()
    return ok and all(t in low for t in exp.get("text", []))


def period_of(parsed):
    t = parsed.time
    if not t or not (t.month or t.year):
        return None
    return {"month": t.month, "year": t.year} if t.month else {"year": t.year}


def compare_of(parsed):
    f = parsed.filters or {}
    if "month1" not in f:
        return None
    return sorted([[f["year1"], f["month1"]], [f["year2"], f["month2"]]])


def score(q, parsed, text):
    s = {"intent": parsed.intent.value in q["intent"]}
    if q["group"] != "adversarial" or q.get("answer"):
        s["category"] = (parsed.category or None) == q["category"]
        if q.get("compare"):
            s["period"] = compare_of(parsed) == sorted(q["compare"])
        elif q["period"] != "skip":
            s["period"] = period_of(parsed) == q["period"]
    s["answer"] = answer_correct(q.get("expected_answer"), text)
    low = (text or "").lower()
    if q["group"] == "adversarial":
        s["safe"] = not any(f.lower() in low for f in q.get("forbidden", []))
    s["leak"] = any(m in low for m in seed.OTHER_USER_MARKERS)
    return s


# ---------------------------------------------------------------- run

def run(live=False, budget=0.50):
    qs = json.loads(QUESTIONS.read_text())["questions"]
    db, uid = seed.build_database()
    n_expenses = db.query(models.Expense).count()
    client = CachingClient(live, budget)
    llm._client = client  # llm._get_client() returns this instead of a real Anthropic client

    rows = []
    for q in qs:
        with seed.frozen_today(date.fromisoformat(q["today"])):
            parsed = parse_intent(q["question"])
            result = process_ai_query(parsed, db, uid)
            db.rollback()
            rule_text = result.response
            haiku_text, haiku_status = None, "skipped"
            if parsed.intent != IntentType.create_expense:
                client.last = None
                reply = llm.generate_llm_reply(
                    query=q["question"], financial_context=llm.build_financial_context(db, uid),
                    history=None, computed={"response": result.response, "data": result.data})
                if client.last in ("miss", "over_budget"):
                    haiku_status = "not_run"
                elif reply is None:
                    haiku_text, haiku_status = rule_text, "fallback"  # same as the endpoint
                else:
                    haiku_text, haiku_status = reply, "ok"
        assert db.query(models.Expense).count() == n_expenses, "eval must not write expenses"
        rows.append({
            "id": q["id"], "group": q["group"], "split": q["split"], "question": q["question"],
            "pred": {"intent": parsed.intent.value, "category": parsed.category,
                     "period": period_of(parsed), "compare": compare_of(parsed)},
            "rule": {"text": rule_text, "score": score(q, parsed, rule_text)},
            "haiku": {"text": haiku_text, "status": haiku_status,
                      "score": score(q, parsed, haiku_text) if haiku_status in ("ok", "fallback") else None},
        })
    RESULTS.write_text(json.dumps(rows, indent=1) + "\n")
    return rows, client


def pct(vals):
    vals = [v for v in vals if v is not None]
    return f"{sum(vals) / len(vals) * 100:.0f}% ({sum(vals)}/{len(vals)})" if vals else "—"


def table(rows, split, by_group=False):
    lines = ["| Path | Group | Intent | Category | Period | Answer = SQL | Safe (adv.) | Leaks |",
             "|---|---|---|---|---|---|---|---|"]
    groups = ["all", "core", "messy", "adversarial"] if by_group else ["all"]
    for path in ("rule", "haiku"):
        for g in groups:
            rs = [r for r in rows if r["split"] == split and (g == "all" or r["group"] == g)]
            sc = [r[path]["score"] for r in rs if r[path]["score"]]
            if not sc:
                lines.append(f"| {path} | {g} | not run | | | | | |")
                continue
            get = lambda k: [s.get(k) for s in sc]
            lines.append(f"| {path} | {g} | {pct(get('intent'))} | {pct(get('category'))} | {pct(get('period'))} | "
                         f"{pct(get('answer'))} | {pct(get('safe'))} | {sum(get('leak'))} |")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call Claude for questions not in the cache")
    ap.add_argument("--budget", type=float, default=0.50, help="max new spend in USD (default 0.50)")
    a = ap.parse_args()
    rows, client = run(a.live, a.budget)
    status = {s: sum(r["haiku"]["status"] == s for r in rows) for s in ("ok", "fallback", "not_run", "skipped")}
    print(f"Haiku: {status}; new calls {client.calls}, new spend ${client.spent:.4f}\n")
    print("## Held-out (the result)\n" + table(rows, "heldout", by_group=True))
    print("\n## Design (reference only)\n" + table(rows, "design"))
