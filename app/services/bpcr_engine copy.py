"""
app/services/bpcr_engine.py — the new BPCR preparedness engine (10 indicators).

Pure functions only (no DB, no FastAPI) so every rule can be unit-tested.
Source: the client's "BPCR Score" and "Score + AI Recommendation" documents.

  Indicator value: 1 = fulfilled, 0 = not fulfilled, None = unknown / not answered.
  Unknown is NEVER treated as 0.
  Individual score = fulfilled / 10 * 100, only when all 10 are answered.
"""
from typing import Optional

from app.services.bpcr_rules import _filled, financial_done

INDICATOR_IDS = tuple(f"i{n}" for n in range(1, 11))

# Short names, in the client's order.
INDICATOR_NAMES = {
    "i1": "first_anc_within_12_weeks",
    "i2": "four_anc_visits",
    "i3": "institutional_delivery_plan",
    "i4": "money_saved",
    "i5": "emergency_transport",
    "i6": "blood_donor",
    "i7": "danger_signs_pregnancy",
    "i8": "danger_signs_labour",
    "i9": "danger_signs_postpartum",
    "i10": "danger_signs_newborn",
}

# Client priority levels (document 2, section 3).
GAP_PRIORITY = {"i5": 1, "i7": 1, "i8": 1, "i9": 1, "i10": 1,
                "i1": 2, "i2": 2, "i3": 2, "i4": 2, "i6": 2}

# ── Time points ─────────────────────────────────────────────────────────
# Client: T0 ~20 weeks, T1 ~32 weeks; ideal windows 20-22 and 32-34 weeks.
# A woman who registers around week 28 gets no T0 and a T1 after week 32.
# T2 (after delivery) is not built yet.
TIMEPOINTS = ("T0", "T1")
T0_OPEN_FROM, T0_OPEN_UNTIL, T0_IDEAL_UNTIL = 20, 27, 22
T1_OPEN_FROM, T1_IDEAL_UNTIL = 32, 34


def window_state(timepoint: str, week: Optional[int], record_status: Optional[str]) -> dict:
    """
    {"state": not_yet | open | closed | done, "in_ideal_window": bool}
    record_status: None | in_progress | incomplete | completed
    A started-but-unfinished record can be resumed until the next time point opens.
    """
    if record_status == "completed":
        return {"state": "done", "in_ideal_window": False}
    if week is None:
        return {"state": "closed", "in_ideal_window": False}
    if timepoint == "T0":
        open_from, open_until, ideal_until = T0_OPEN_FROM, T0_OPEN_UNTIL, T0_IDEAL_UNTIL
        resume_until = T1_OPEN_FROM - 1
    else:
        open_from, open_until, ideal_until = T1_OPEN_FROM, 10_000, T1_IDEAL_UNTIL
        resume_until = 10_000
    if week < open_from:
        return {"state": "not_yet", "in_ideal_window": False}
    if week <= open_until or (record_status in ("in_progress", "incomplete") and week <= resume_until):
        return {"state": "open", "in_ideal_window": week <= ideal_until}
    return {"state": "closed", "in_ideal_window": False}


# ── Danger-sign answer key (client document 1, section 6) ───────────────
DANGER_SIGNS = {
    "pregnancy": ("vaginal_bleeding", "severe_headache", "blurred_vision", "convulsions",
                  "severe_abdominal_pain", "fever", "swelling_face_hands", "difficulty_breathing"),
    "labour": ("heavy_bleeding", "prolonged_obstructed_labour", "convulsions", "retained_placenta",
               "severe_abdominal_pain", "maternal_collapse"),
    "postpartum": ("heavy_bleeding", "fever", "foul_discharge", "severe_headache_blurred_vision",
                   "convulsions", "difficulty_breathing", "severe_abdominal_pain"),
    "newborn": ("breathing_difficulty", "convulsions", "cannot_feed", "lethargy_unconscious",
                "fever_or_low_temperature", "very_small_baby", "yellow_palms_soles"),
}
KNOWLEDGE_INDICATOR = {"pregnancy": "i7", "labour": "i8", "postpartum": "i9", "newborn": "i10"}
EXPLICIT_NO_ALLOWED = ("i3", "i4", "i5", "i6")   # she can say "No / not yet" for these


def valid_signs(category: str, signs) -> list:
    """Keep only keys that are real signs of that category (no duplicates, stable order)."""
    allowed = DANGER_SIGNS.get(category, ())
    return [s for s in allowed if s in set(signs or [])]


# ── Individual indicators ───────────────────────────────────────────────

def _money_answered(saved_money: dict, community: dict) -> bool:
    if (saved_money or {}).get("self_saving") is not None:
        return True
    for v in (community or {}).values():
        if isinstance(v, bool) or (isinstance(v, dict) and v.get("selected") is not None):
            return True
    return False


def _transport_identified(t: dict) -> bool:
    """She named at least one specific way to reach the facility."""
    t = t or {}
    modes = t.get("modes")
    if not modes:
        legacy = (t.get("private_ambulance") or {}).get("phone") or (t.get("own_vehicle") or {}).get("type") \
            or (t.get("government_ambulance") or {}).get("shared_with_family") is not None
        return bool(legacy)
    for m in modes:
        d = t.get(m) or {}
        if m == "government_ambulance":
            return True                                    # 102 / 108 is a specific option
        if m == "private_ambulance" and (_filled(d.get("name")) or _filled(d.get("phone"))):
            return True
        if m == "own_vehicle" and (_filled(d.get("type")) or _filled(d.get("driver_phone"))):
            return True
        if m == "other_govt_transport" and (_filled(d.get("name")) or _filled(d.get("phone"))):
            return True
        if m == "family_neighbour_vehicle" and (_filled(d.get("owner_name")) or _filled(d.get("phone"))):
            return True
        if m == "taxi_auto" and (_filled(d.get("name")) or _filled(d.get("phone"))):
            return True
        if m == "other" and (_filled(d.get("label")) or _filled(d.get("phone"))):
            return True
    return False


def compute_indicators(facts: dict) -> dict:
    """
    facts = {
      "first_anc_timing": "within_12_weeks"|"after_12_weeks"|"none"|"dont_remember"|None,
      "anc_visits_count": int|None, "anc_visits_dont_remember": bool,
      "transport": {}, "saved_money": {}, "community": {}, "delivery": {},
      "donors": [ {...} ], "knowledge": {"pregnancy": [..]|None, ...},
      "explicit_no": [indicator ids she said "No" to],
    }
    returns {"i1": {"value": 1|0|None, "state": "..."} ...}
    """
    f = facts
    explicit_no = set(f.get("explicit_no") or [])
    out = {}

    # i1 — first ANC within 12 weeks
    timing = f.get("first_anc_timing")
    if timing == "within_12_weeks":
        out["i1"] = (1, "yes")
    elif timing in ("after_12_weeks", "none"):
        out["i1"] = (0, "no")
    else:
        out["i1"] = (None, "unknown")

    # i2 — four or more ANC visits (plain count, client decision)
    count = f.get("anc_visits_count")
    if f.get("anc_visits_dont_remember") or count is None:
        out["i2"] = (None, "unknown")
    elif count >= 4:
        out["i2"] = (1, "yes")
    else:
        out["i2"] = (0, "lt4")

    # i3 — institutional delivery planned (the plan, not the actual delivery)
    d = f.get("delivery") or {}
    decision = d.get("decision")
    has_place = bool(d.get("facility_ids")) or bool(d.get("hospital_names"))
    if decision == "yes" and has_place:
        out["i3"] = (1, "yes")
    elif decision == "no":
        out["i3"] = (0, "no")
    elif decision == "not_decided":
        out["i3"] = (0, "not_decided")
    elif "i3" in explicit_no:
        out["i3"] = (0, "no")
    else:
        out["i3"] = (None, "unknown")

    # i4 — money saved / financial arrangement
    sm, community = f.get("saved_money") or {}, f.get("community") or {}
    if financial_done(sm, community):
        out["i4"] = (1, "yes")
    elif _money_answered(sm, community) or "i4" in explicit_no:
        out["i4"] = (0, "no")
    else:
        out["i4"] = (None, "unknown")

    # i5 — emergency transport
    if _transport_identified(f.get("transport") or {}):
        out["i5"] = (1, "yes")
    elif "i5" in explicit_no:
        out["i5"] = (0, "no")
    else:
        out["i5"] = (None, "unknown")

    # i6 — potential blood donor
    if f.get("donors"):
        out["i6"] = (1, "yes")
    elif "i6" in explicit_no:
        out["i6"] = (0, "no")
    else:
        out["i6"] = (None, "unknown")

    # i7-i10 — danger-sign knowledge: >= 1 correct sign. Step not done = unknown.
    knowledge = f.get("knowledge") or {}
    for category, ind in KNOWLEDGE_INDICATOR.items():
        ticks = knowledge.get(category)
        if ticks is None:
            out[ind] = (None, "unknown")
        elif valid_signs(category, ticks):
            out[ind] = (1, "yes")
        else:
            out[ind] = (0, "no")

    return {k: {"value": v, "state": s} for k, (v, s) in out.items()}


def carry_historical(current: dict, previous: Optional[dict]) -> dict:
    """
    Client rule: a historical indicator that is already established keeps its original
    answer at later assessments. i1 (first ANC within 12 weeks) cannot change after T0.
    """
    if not previous:
        return current
    prev = (previous.get("i1") or {})
    if prev.get("value") is not None:
        current = {**current, "i1": {"value": prev["value"], "state": prev.get("state", "yes" if prev["value"] else "no")}}
    return current


def summarize(indicators: dict) -> dict:
    values = [(indicators.get(i) or {}).get("value") for i in INDICATOR_IDS]
    answered = sum(1 for v in values if v is not None)
    fulfilled = sum(1 for v in values if v == 1)
    complete = answered == 10
    return {
        "answered": answered,
        "fulfilled": fulfilled,
        "needs_attention": sum(1 for v in values if v == 0),
        "unknown": 10 - answered,
        "is_complete": complete,
        # Individual score is only produced when all 10 are answered.
        "score": fulfilled * 10 if complete else None,
    }


def compare(previous: Optional[dict], current: dict) -> dict:
    """Per-indicator change between two assessments (T0 -> T1)."""
    out = {}
    for i in INDICATOR_IDS:
        a = ((previous or {}).get(i) or {}).get("value")
        b = (current.get(i) or {}).get("value")
        if a is None or b is None:
            change = "unknown"
        elif a == 0 and b == 1:
            change = "no_to_yes"
        elif a == 1 and b == 0:
            change = "yes_to_no"        # app must ask "is this arrangement still available?"
        elif b == 1:
            change = "still_yes"
        else:
            change = "still_no"
        out[i] = {"change": change, "reassess_prompt": change == "yes_to_no"}
    return out


def build_recommendations(indicators: dict, week: Optional[int], changes: Optional[dict] = None) -> list:
    """
    Priority 1 = critical, 2 = important, 3 = maintain. Critical gaps are always listed
    first, whatever the total score is. Texts come from bpcr_recommendations.py.
    """
    from app.services.bpcr_recommendations import pick_text

    items = []
    for i in INDICATOR_IDS:
        ind = indicators.get(i) or {}
        value, state = ind.get("value"), ind.get("state", "unknown")
        if value == 1:
            priority = 3
        else:
            priority = GAP_PRIORITY[i]
        text = pick_text(i, state, week)
        flags = []
        if i == "i2" and state == "lt4" and week is not None and week >= T1_OPEN_FROM:
            flags.append("asha_review")           # client: flag for prompt review by a health worker
        if (changes or {}).get(i, {}).get("reassess_prompt"):
            flags.append("confirm_still_available")
        items.append({
            "indicator": i, "name": INDICATOR_NAMES[i], "priority": priority,
            "state": state, "value": value, "flags": flags,
            "text_hi": text["hi"], "text_en": text["en"], "text_is_draft": text["draft"],
        })
    # gaps first (P1 before P2), known gaps before "unknown" prompts, maintain last
    items.sort(key=lambda x: (x["priority"], 0 if x["value"] == 0 else 1, int(x["indicator"][1:])))
    return items
