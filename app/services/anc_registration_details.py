"""
app/services/anc_registration_details.py
Handles the NON-boolean ANC self-report fields the new indicators 1 and 2 need.
"""
from app.core.exceptions import ValidationException

FIRST_ANC_TIMING_VALUES = ("within_12_weeks", "after_12_weeks", "none", "dont_remember")
REGISTRATION_DETAIL_FIELDS = ("first_anc_timing", "anc_visits_count", "anc_visits_dont_remember", "anc_verified_from_card")


def apply_registration_details(reg, details: dict) -> None:
    """Validate and apply {first_anc_timing, anc_visits_count, anc_visits_dont_remember, anc_verified_from_card}."""
    for key in details:
        if key not in REGISTRATION_DETAIL_FIELDS:
            raise ValidationException(f"Invalid registration detail: {key}")

    if "first_anc_timing" in details:
        v = details["first_anc_timing"]
        if v is not None and v not in FIRST_ANC_TIMING_VALUES:
            raise ValidationException(f"first_anc_timing must be one of {list(FIRST_ANC_TIMING_VALUES)}")
        reg.first_anc_timing = v

    if "anc_visits_count" in details:
        v = details["anc_visits_count"]
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 15:
                raise ValidationException("anc_visits_count must be a whole number from 0 to 15")
            reg.anc_visits_dont_remember = False
        reg.anc_visits_count = v

    if "anc_visits_dont_remember" in details:
        v = details["anc_visits_dont_remember"]
        if not isinstance(v, bool):
            raise ValidationException("anc_visits_dont_remember must be true or false")
        reg.anc_visits_dont_remember = v
        if v:
            reg.anc_visits_count = None          # "don't remember" and a number cannot both be true

    if "anc_verified_from_card" in details:
        v = details["anc_verified_from_card"]
        if v is not None and not isinstance(v, bool):
            raise ValidationException("anc_verified_from_card must be true, false or null")
        reg.anc_verified_from_card = v
