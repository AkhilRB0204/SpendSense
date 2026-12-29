"""Budget status in words, shared by the dashboard alert banners (GET /budgets/alerts) and the
AI assistant's budget check, so the two always classify and describe budgets the same way."""
import re
from typing import Dict, List, Optional


def pluralize(count, word: str, plural: Optional[str] = None) -> str:
    """pluralize(1, "category") -> "1 category"; pluralize(2, "category") -> "2 categories"."""
    if count == 1:
        return f"{count} {word}"
    if plural is None:
        if re.search(r"[^aeiou]y$", word):
            plural = word[:-1] + "ies"
        elif re.search(r"(s|x|z|ch|sh)$", word):
            plural = word + "es"
        else:
            plural = word + "s"
    return f"{count} {plural}"


def overall_line(overall: Dict) -> str:
    """"Overall: 82% used, $638.27 left" (or "$X over"), plus a note if upcoming bills would go over."""
    rem = overall["remaining_amount"]
    line = f"Overall: {overall['percentage_used']:.0f}% used, " + (
        f"${rem:.2f} left" if rem >= 0 else f"${abs(rem):.2f} over")
    if overall.get("projected_over_budget") and not overall["is_over_budget"]:
        line += (f"; upcoming bills of ${overall['upcoming_bills']:.2f} would take it to "
                 f"${overall['projected_amount']:.2f}, over the ${overall['budget_amount']:.2f} limit")
    return line


def summarize_budgets(statuses: List[Dict]) -> Dict:
    """Sort category budgets into over / going over with bills / approaching / on track, each with a
    ready-made message, and describe the overall budget (if any) on its own line."""
    overall = next((s for s in statuses if not s.get("category_id")), None)
    out = {"over_budget": [], "going_over_with_bills": [], "approaching_limit": [], "on_track": [],
           "overall": None}
    for s in statuses:
        if s is overall:
            continue
        name = s.get("category_name") or "Uncategorized"
        spent, budget, remaining = s["spent_amount"], s["budget_amount"], s["remaining_amount"]
        pct = s.get("percentage_used", 0)
        base = {"budget_id": s["budget_id"], "category": name, "budget": budget, "spent": spent}
        if s.get("is_over_budget"):
            out["over_budget"].append({**base, "over_by": abs(remaining),
                "message": f"{name}: ${spent:.2f} spent (budget: ${budget:.2f}, over by ${abs(remaining):.2f})"})
        elif s.get("projected_over_budget"):
            projected = s.get("projected_amount", spent)
            out["going_over_with_bills"].append({**base, "upcoming_bills": s.get("upcoming_bills", 0),
                "projected": projected, "over_by": projected - budget,
                "message": f"{name}: ${spent:.2f} spent + ${s.get('upcoming_bills', 0):.2f} in upcoming bills"
                           f" = ${projected:.2f} (budget: ${budget:.2f}, over by ${projected - budget:.2f})"})
        elif s.get("should_alert"):
            out["approaching_limit"].append({**base, "remaining": remaining, "percentage": pct,
                "message": f"{name}: ${spent:.2f} / ${budget:.2f} ({pct:.0f}% used, ${remaining:.2f} left)"})
        else:
            out["on_track"].append({"budget_id": s["budget_id"], "category": name, "percentage": pct,
                "remaining": remaining, "message": f"{name}: {pct:.0f}% used, ${remaining:.2f} remaining"})
    if overall:
        level = ("over" if overall["is_over_budget"] or overall.get("projected_over_budget")
                 else "warning" if overall.get("should_alert") else "ok")
        out["overall"] = {"budget_id": overall["budget_id"], "budget": overall["budget_amount"],
                          "spent": overall["spent_amount"], "remaining": overall["remaining_amount"],
                          "percentage": overall["percentage_used"], "is_over_budget": overall["is_over_budget"],
                          "level": level, "message": overall_line(overall)}
    return out


def dashboard_alerts(summary: Dict) -> Dict:
    """The dashboard banners: one per category needing attention, plus the overall line."""
    labels = (("over_budget", "over", "Over budget"),
              ("going_over_with_bills", "over", "Upcoming bills will put you over"),
              ("approaching_limit", "warning", "Approaching limit"))
    alerts = [{"budget_id": item["budget_id"], "level": level, "message": f"{label} - {item['message']}"}
              for key, level, label in labels for item in summary[key]]
    ov = summary["overall"]
    return {"alerts": alerts,
            "overall": {"budget_id": ov["budget_id"], "level": ov["level"], "message": ov["message"]} if ov else None}
