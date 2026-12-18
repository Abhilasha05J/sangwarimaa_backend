"""
app/services/bpcr_assessment_service.py — DB side of the new BPCR assessment.

The rules live in bpcr_engine.py (pure). This file only gathers facts from the
database and stores the frozen snapshots in bpcr_assessment_records.
"""
from datetime import date, datetime, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import ValidationException
from app.models.models import Beneficiary, BPCRAssessmentRecord, BPCRBloodDonor, PregnancyRegistration
from app.services.bpcr_engine import (
    DANGER_SIGNS, EXPLICIT_NO_ALLOWED, INDICATOR_IDS, TIMEPOINTS, build_recommendations,
    carry_historical, compare, compute_indicators, summarize, valid_signs, window_state,
)
from app.services.bpcr_service import get_answers


def gestational_week(b: Beneficiary) -> Optional[int]:
    if not b.lmp:
        return None
    return max(0, min((date.today() - b.lmp).days // 7, 42))


async def get_records(beneficiary_id: UUID, db: AsyncSession) -> dict:
    rows = (await db.execute(
        select(BPCRAssessmentRecord).where(BPCRAssessmentRecord.beneficiary_id == beneficiary_id)
    )).scalars().all()
    return {r.timepoint: r for r in rows}


async def gather_facts(b: Beneficiary, db: AsyncSession, knowledge: Optional[dict] = None,
                       explicit_no: Optional[list] = None) -> dict:
    reg = (await db.execute(
        select(PregnancyRegistration).where(PregnancyRegistration.beneficiary_id == b.id)
    )).scalar_one_or_none()
    answers = await get_answers(b.id, db)
    donors = (await db.execute(
        select(BPCRBloodDonor).where(BPCRBloodDonor.beneficiary_id == b.id)
    )).scalars().all()
    return {
        "first_anc_timing": getattr(reg, "first_anc_timing", None),
        "anc_visits_count": getattr(reg, "anc_visits_count", None),
        "anc_visits_dont_remember": bool(getattr(reg, "anc_visits_dont_remember", False)),
        "transport": answers.get("transport", {}),
        "saved_money": answers.get("saved_money", {}),
        "community": answers.get("community_financial_support", {}),
        "delivery": answers.get("delivery_facility", {}),
        "donors": [{"name": d.name, "phone": d.phone} for d in donors],
        "knowledge": knowledge or {},
        "explicit_no": list(explicit_no or []),
    }


def _record_out(r: Optional[BPCRAssessmentRecord]) -> Optional[dict]:
    if r is None:
        return None
    return {
        "timepoint": r.timepoint,
        "status": r.status,                       # in_progress | incomplete | completed
        "gestational_week": r.gestational_week,
        "in_ideal_window": r.in_ideal_window,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        "indicators": r.indicators or {},
        "knowledge": r.knowledge or {},
        "answered": r.answered, "fulfilled": r.fulfilled,
        "is_complete": bool(r.is_complete),
        "score": r.score,                         # 0-100, only when all 10 answered
    }


async def start_assessment(b: Beneficiary, timepoint: str, db: AsyncSession) -> BPCRAssessmentRecord:
    if timepoint not in TIMEPOINTS:
        raise ValidationException(f"timepoint must be one of {list(TIMEPOINTS)}")
    week = gestational_week(b)
    records = await get_records(b.id, db)
    existing = records.get(timepoint)
    if existing and existing.status == "completed":
        raise ValidationException(f"{timepoint} assessment is already completed")
    win = window_state(timepoint, week, existing.status if existing else None)
    if win["state"] != "open":
        raise ValidationException(f"{timepoint} assessment is not open now ({win['state']}, week {week})")
    if existing:
        return existing
    rec = BPCRAssessmentRecord(
        beneficiary_id=b.id, timepoint=timepoint, status="in_progress",
        gestational_week=week, in_ideal_window=win["in_ideal_window"],
        knowledge={}, indicators={}, answers_snapshot={},
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    return rec


async def save_knowledge(b: Beneficiary, timepoint: str, category: str, signs: list,
                         db: AsyncSession) -> BPCRAssessmentRecord:
    if category not in DANGER_SIGNS:
        raise ValidationException(f"category must be one of {list(DANGER_SIGNS)}")
    bad = [s for s in signs if s not in DANGER_SIGNS[category]]
    if bad:
        raise ValidationException(f"Unknown {category} danger signs: {bad}")
    rec = (await get_records(b.id, db)).get(timepoint)
    if rec is None or rec.status == "completed":
        raise ValidationException("Start the assessment first (or it is already completed)")
    knowledge = dict(rec.knowledge or {})
    knowledge[category] = valid_signs(category, signs)      # [] = "I do not know any"
    rec.knowledge = knowledge
    flag_modified(rec, "knowledge")
    await db.commit()
    await db.refresh(rec)
    return rec


async def submit_assessment(b: Beneficiary, timepoint: str, explicit_no: list,
                            db: AsyncSession) -> BPCRAssessmentRecord:
    bad = [i for i in explicit_no if i not in EXPLICIT_NO_ALLOWED]
    if bad:
        raise ValidationException(f"explicit_no may only contain {list(EXPLICIT_NO_ALLOWED)}")
    records = await get_records(b.id, db)
    rec = records.get(timepoint)
    if rec is None or rec.status == "completed":
        raise ValidationException("Start the assessment first (or it is already completed)")

    facts = await gather_facts(b, db, knowledge=rec.knowledge or {}, explicit_no=explicit_no)
    indicators = compute_indicators(facts)
    previous = None
    if timepoint == "T1" and records.get("T0") and records["T0"].indicators:
        previous = records["T0"].indicators
    indicators = carry_historical(indicators, previous)
    summary = summarize(indicators)

    rec.indicators = indicators
    rec.answers_snapshot = {k: v for k, v in facts.items() if k != "knowledge"}
    rec.answered, rec.fulfilled = summary["answered"], summary["fulfilled"]
    rec.is_complete, rec.score = summary["is_complete"], summary["score"]
    rec.status = "completed" if summary["is_complete"] else "incomplete"
    rec.completed_at = datetime.now(timezone.utc) if summary["is_complete"] else None
    flag_modified(rec, "indicators")
    flag_modified(rec, "answers_snapshot")
    await db.commit()
    await db.refresh(rec)
    return rec


async def dashboard(b: Beneficiary, db: AsyncSession) -> dict:
    week = gestational_week(b)
    records = await get_records(b.id, db)

    # Danger-sign knowledge is only recorded inside an assessment, so the live view
    # uses the most recent assessment's ticks (T1 over T0); no ticks yet = unknown.
    knowledge_src = records.get("T1") or records.get("T0")
    facts = await gather_facts(b, db, knowledge=(knowledge_src.knowledge if knowledge_src else {}))
    live = compute_indicators(facts)
    live = carry_historical(live, records["T0"].indicators if records.get("T0") and records["T0"].indicators else None)
    live_summary = summarize(live)

    prev = records["T0"].indicators if records.get("T0") and records["T0"].indicators else None
    changes = compare(prev, live) if (prev and records.get("T1")) else None
    recs = build_recommendations(live, week, changes)
    top = [r for r in recs if r["priority"] < 3][:3]

    timepoints = {}
    for tp in TIMEPOINTS:
        rec = records.get(tp)
        timepoints[tp] = {
            "window": window_state(tp, week, rec.status if rec else None),
            "record": _record_out(rec),
        }
    latest = records.get("T1") or records.get("T0")
    return {
        "gestational_week": week,
        "timepoints": timepoints,
        "live": {"indicators": live, "summary": live_summary},
        "latest_assessment": _record_out(latest),
        "comparison": compare(records["T0"].indicators, records["T1"].indicators)
        if records.get("T0") and records.get("T1") and records["T0"].indicators and records["T1"].indicators else None,
        "recommendations": recs,
        "top_recommendations": top,
        "indicator_ids": list(INDICATOR_IDS),
    }


async def latest_bpcr_summary(beneficiary_id: UUID, db: AsyncSession) -> dict:
    """Latest COMPLETED assessment: used by the ANC header card and the ASHA list."""
    records = await get_records(beneficiary_id, db)
    for tp in ("T1", "T0"):
        r = records.get(tp)
        if r and r.status == "completed":
            return {"timepoint": tp, "score_percent": r.score, "fulfilled": r.fulfilled}
    return {"timepoint": None, "score_percent": None, "fulfilled": None}
