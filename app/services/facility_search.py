"""
app/services/facility_search.py — typo-tolerant facility search (English + Hindi).

Why this is done in Python and not with pg_trgm:
  * pg_trgm splits words on characters the DB locale does not call "alphanumeric".
    On many locales Devanagari vowel signs (matras) are not, so Hindi trigrams
    are unreliable. Behaviour would differ between your local DB and Neon.
  * The pilot catchment is only the CHC/PHC/SHC/SDH of 2 blocks (a few hundred
    rows), so ranking in memory per request is cheap and locale-independent.

Pure functions only: no DB, no app imports, so they can be unit-tested alone.
"""
import re
import unicodedata
from difflib import SequenceMatcher

# Facility-type words people may or may not type. Dropped before comparing so
# "Dharsiwa" matches "SHC Dharsiwa" and "धरसींवा" matches "उप स्वास्थ्य केंद्र धरसींवा".
_STOP_LATIN = {
    "shc", "phc", "chc", "sdh", "dh", "mc", "hsc", "hwc", "aam", "sc",
    "sub", "centre", "center", "health", "subcentre", "subcenter",
    "community", "primary", "hospital", "urban", "rural",
}
_STOP_DEVANAGARI = {
    "उप", "स्वास्थ्य", "केंद्र", "केन्द्र", "सामुदायिक", "प्राथमिक", "अस्पताल",
}

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_TOKEN_SPLIT = re.compile(r"[^0-9a-z\u0900-\u097F]+")

# Devanagari folding: the usual spelling slips, not a transliteration scheme.
_DEV_FOLD = str.maketrans({
    "\u093c": None,   # nukta
    "\u0901": None,   # chandrabindu
    "\u0902": None,   # anusvara
    "\u0940": "\u093f",  # ी -> ि
    "\u0942": "\u0941",  # ू -> ु
    "\u0908": "\u0907",  # ई -> इ
    "\u090a": "\u0909",  # ऊ -> उ
    "\u0937": "\u0938",  # ष -> स
    "\u0936": "\u0938",  # श -> स
    "\u0923": "\u0928",  # ण -> न
    "\u0935": "\u092c",  # व -> ब  (व/ब are swapped constantly in Hindi typing)
})

# Latin folding: common Indian-English spelling variants of the same sound.
_LATIN_REPLACEMENTS = (
    ("ph", "f"), ("sh", "s"), ("chh", "c"), ("ch", "c"),
    ("ee", "i"), ("oo", "u"), ("ou", "u"),
    ("w", "v"), ("z", "j"), ("y", "i"), ("q", "k"),
)


def _fold_latin(word: str) -> str:
    for a, b in _LATIN_REPLACEMENTS:
        word = word.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", word)  # collapse repeated letters: aa->a, ll->l


def _fold_devanagari(word: str) -> str:
    word = unicodedata.normalize("NFC", word).translate(_DEV_FOLD)
    return re.sub(r"(.)\1+", r"\1", word)


def tokens(text: str) -> list:
    """Normalised, stop-word-free tokens of a name or a query."""
    text = unicodedata.normalize("NFC", (text or "").lower())
    out = []
    for raw in _TOKEN_SPLIT.split(text):
        if not raw:
            continue
        if _DEVANAGARI.search(raw):
            if raw in _STOP_DEVANAGARI:
                continue
            out.append(_fold_devanagari(raw))
        else:
            if raw in _STOP_LATIN:
                continue
            out.append(_fold_latin(raw))
    return out


def _token_score(q: str, cand: str) -> float:
    if not q or not cand:
        return 0.0
    if q == cand:
        return 1.0
    if len(q) >= 2 and cand.startswith(q):
        return 0.95                      # typing the start of a name
    if len(q) >= 3 and q in cand:
        return 0.85                      # typing a middle part ("pur" in "abhanpur")
    if len(q) < 3:
        return 0.0                       # too short to fuzz safely
    return SequenceMatcher(None, q, cand).ratio()


def score_name(query_tokens: list, name: str) -> float:
    """0..1. Every query token must find a good partner among the name's tokens."""
    name_tokens = tokens(name)
    if not query_tokens or not name_tokens:
        return 0.0
    best_each = [max(_token_score(q, c) for c in name_tokens) for q in query_tokens]
    if min(best_each) < MIN_TOKEN_SCORE:
        return 0.0
    return sum(best_each) / len(best_each)


MIN_TOKEN_SCORE = 0.72   # one token below this and the facility is not a match
MIN_SCORE = 0.72


def facility_score(query: str, facility) -> float:
    """Best score over the facility's English and Hindi names."""
    q = tokens(query)
    if not q:
        return 0.0
    names = [getattr(facility, "name", None), getattr(facility, "name_en", None),
             getattr(facility, "name_hi", None)]
    return max((score_name(q, n) for n in names if n), default=0.0)


def rank_facilities(query: str, facilities: list) -> list:
    """[(score, facility)] best first, only real matches. Ties: type order, then name."""
    type_order = {"CHC": 0, "SDH": 1, "PHC": 2, "SHC": 3}
    scored = []
    for f in facilities:
        s = facility_score(query, f)
        if s >= MIN_SCORE:
            scored.append((s, f))
    scored.sort(key=lambda x: (-x[0], type_order.get(getattr(x[1], "facility_type", ""), 9),
                               getattr(x[1], "name", "") or ""))
    return scored
