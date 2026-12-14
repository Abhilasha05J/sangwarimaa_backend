from types import SimpleNamespace as NS
from facility_search import rank_facilities, tokens

# Made-up sample rows in the shape of health_facilities. Real names must be re-tested on your data.
F = [
 NS(name="SHC Dharsiwa",      name_en="SHC Dharsiwa",  name_hi="उप स्वास्थ्य केंद्र धरसींवा", facility_type="SHC"),
 NS(name="PHC Dharsiwa",      name_en=None,            name_hi="प्राथमिक स्वास्थ्य केंद्र धरसींवा", facility_type="PHC"),
 NS(name="CHC Abhanpur",      name_en="CHC Abhanpur",  name_hi="सामुदायिक स्वास्थ्य केंद्र अभनपुर", facility_type="CHC"),
 NS(name="SHC Kharora",       name_en="SHC Kharora",   name_hi="उप स्वास्थ्य केंद्र खरोरा", facility_type="SHC"),
 NS(name="SHC Mandir Hasaud", name_en=None,            name_hi=None, facility_type="SHC"),
 NS(name="SHC Tuman",         name_en=None,            name_hi="तुमान", facility_type="SHC"),
]
def names(q): return [f.name for _, f in rank_facilities(q, F)]

cases = [
 ("dharsiwa", "SHC Dharsiwa"), ("Dharsiva", "SHC Dharsiwa"), ("dharseewa", "SHC Dharsiwa"),
 ("dharsva", "SHC Dharsiwa"), ("dharsiwaa", "SHC Dharsiwa"), ("shc dharsiwa", "SHC Dharsiwa"),
 ("abhanpoor", "CHC Abhanpur"), ("abanpur", "CHC Abhanpur"), ("pur", "CHC Abhanpur"),
 ("kharora", "SHC Kharora"), ("karora", "SHC Kharora"), ("mandir hasod", "SHC Mandir Hasaud"),
 ("hasaud mandir", "SHC Mandir Hasaud"),
 ("धरसींवा", "SHC Dharsiwa"), ("धरसिवा", "SHC Dharsiwa"), ("धरसीवां", "SHC Dharsiwa"),
 ("धरसींवा", "PHC Dharsiwa"), ("अभनपुर", "CHC Abhanpur"), ("अभनपूर", "CHC Abhanpur"),
 ("खरोरा", "SHC Kharora"), ("तुमान", "SHC Tuman"), ("tuman", "SHC Tuman"),
]
bad = 0
for q, want in cases:
    got = names(q)
    ok = want in got
    bad += (not ok)
    print(("OK  " if ok else "FAIL"), repr(q), "->", got)

# False positives: these must NOT match anything
for q in ["xyz", "hospital", "zzzzzz", "रायपुर", "q"]:
    got = names(q)
    ok = got == []
    bad += (not ok)
    print(("OK  " if ok else "FAIL"), "no-match", repr(q), "->", got)
# Typing only the start of a name is a match on purpose
assert "CHC Abhanpur" in names("ab") and "SHC Kharora" in names("kha")
# Ranking: exact first
assert names("dharsiwa")[0] in ("SHC Dharsiwa", "PHC Dharsiwa")
assert names("abhanpur")[0] == "CHC Abhanpur"
print("\nfailures:", bad)