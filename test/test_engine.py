from app.services.bpcr_engine import *
from app.services.bpcr_engine import window_state

full = {
 "first_anc_timing": "within_12_weeks", "anc_visits_count": 4, "anc_visits_dont_remember": False,
 "transport": {"modes": ["private_ambulance"], "private_ambulance": {"name": "A", "phone": "9876543210"}},
 "saved_money": {"self_saving": True}, "community": {},
 "delivery": {"decision": "yes", "facility_ids": ["f1"], "hospital_names": []},
 "donors": [{"name": "R", "phone": "9876543210"}],
 "knowledge": {"pregnancy": ["fever"], "labour": ["heavy_bleeding"], "postpartum": ["fever"], "newborn": ["convulsions"]},
 "explicit_no": [],
}
ind = compute_indicators(full); s = summarize(ind)
assert s == {"answered": 10, "fulfilled": 10, "needs_attention": 0, "unknown": 0, "is_complete": True, "score": 100}, s

# i1/i2
f = {**full, "first_anc_timing": "after_12_weeks", "anc_visits_count": 3}
i = compute_indicators(f); assert i["i1"]["value"] == 0 and i["i2"] == {"value": 0, "state": "lt4"}
f = {**full, "first_anc_timing": "dont_remember", "anc_visits_dont_remember": True}
i = compute_indicators(f); assert i["i1"]["value"] is None and i["i2"]["value"] is None
assert summarize(i)["score"] is None and summarize(i)["answered"] == 8     # unknown is not 0, no total

# i3: three states
for d, want in [({"decision":"no"}, (0,"no")), ({"decision":"not_decided"}, (0,"not_decided")),
                ({"decision":"yes","hospital_names":["City Hospital"]}, (1,"yes")),
                ({"decision":"yes"}, (None,"unknown")), ({}, (None,"unknown"))]:
    r = compute_indicators({**full, "delivery": d})["i3"]; assert (r["value"], r["state"]) == want, (d, r)
assert compute_indicators({**full, "delivery": {}, "explicit_no": ["i3"]})["i3"]["value"] == 0

# i4: bare community Yes does not count; with details it does; answered No -> 0
f = {**full, "saved_money": {}, "community": {"panch": {"selected": True}}}
assert compute_indicators(f)["i4"]["value"] == 0                 # answered but nothing valid
f = {**full, "saved_money": {}, "community": {"panch": {"selected": True, "name": "X", "phone": "9000000000"}}}
assert compute_indicators(f)["i4"]["value"] == 1
assert compute_indicators({**full, "saved_money": {}, "community": {}})["i4"]["value"] is None
assert compute_indicators({**full, "saved_money": {"bank_savings": {"selected": True}}})["i4"]["value"] == 1

# i5 / i6
assert compute_indicators({**full, "transport": {}})["i5"]["value"] is None
assert compute_indicators({**full, "transport": {}, "explicit_no": ["i5"]})["i5"]["value"] == 0
assert compute_indicators({**full, "transport": {"modes": ["government_ambulance"]}})["i5"]["value"] == 1
assert compute_indicators({**full, "donors": []})["i6"]["value"] is None
assert compute_indicators({**full, "donors": [], "explicit_no": ["i6"]})["i6"]["value"] == 0

# i7-10: step not done = unknown; done with none = 0; a wrong key never counts
k = compute_indicators({**full, "knowledge": {"pregnancy": [], "labour": None}})
assert k["i7"]["value"] == 0 and k["i8"]["value"] is None and k["i9"]["value"] is None
assert valid_signs("pregnancy", ["fever", "nonsense", "fever"]) == ["fever"]
assert compute_indicators({**full, "knowledge": {"pregnancy": ["nonsense"]}})["i7"]["value"] == 0

# 7 of 10 -> 70
f = {**full, "transport": {}, "explicit_no": ["i5"], "donors": [], "knowledge": {**full["knowledge"], "newborn": []}}
f["explicit_no"] = ["i5", "i6"]
s = summarize(compute_indicators(f)); assert (s["fulfilled"], s["score"]) == (7, 70), s

# historical carry: T0 said first ANC within 12 weeks; T1 cannot lose it
t0 = compute_indicators(full)
t1 = compute_indicators({**full, "first_anc_timing": "dont_remember"})
assert carry_historical(t1, t0)["i1"]["value"] == 1

# comparison
a = compute_indicators({**full, "donors": [], "explicit_no": ["i6"]}); b = compute_indicators(full)
assert compare(a, b)["i6"]["change"] == "no_to_yes"
assert compare(b, a)["i6"] == {"change": "yes_to_no", "reassess_prompt": True}

# recommendations: critical gap first even with a high total; unknown after known gaps; maintain last
f = {**full, "transport": {}, "explicit_no": ["i5"]}
recs = build_recommendations(compute_indicators(f), 33)
assert recs[0]["indicator"] == "i5" and recs[0]["priority"] == 1 and "व्यवस्था" in recs[0]["text_hi"]
assert [r["priority"] for r in recs] == sorted(r["priority"] for r in recs)
lt4 = build_recommendations(compute_indicators({**full, "anc_visits_count": 2}), 33)
r2 = next(r for r in lt4 if r["indicator"] == "i2"); assert "asha_review" in r2["flags"]
r2b = next(r for r in build_recommendations(compute_indicators({**full, "anc_visits_count": 2}), 21) if r["indicator"] == "i2")
assert r2b["flags"] == [] and r2b["text_hi"] != r2["text_hi"]          # 20-week vs 32-week text

# windows
W = window_state
assert W("T0", 19, None)["state"] == "not_yet"
assert W("T0", 20, None) == {"state": "open", "in_ideal_window": True}
assert W("T0", 22, None)["in_ideal_window"] and not W("T0", 23, None)["in_ideal_window"]
assert W("T0", 27, None)["state"] == "open" and W("T0", 28, None)["state"] == "closed"   # registers at 28 -> no T0
assert W("T0", 30, "incomplete")["state"] == "open" and W("T0", 32, "incomplete")["state"] == "closed"
assert W("T1", 31, None)["state"] == "not_yet" and W("T1", 32, None)["state"] == "open"
assert W("T1", 34, None)["in_ideal_window"] and not W("T1", 35, None)["in_ideal_window"]
assert W("T1", 38, "in_progress")["state"] == "open" and W("T0", 21, "completed")["state"] == "done"
print("engine tests passed")
