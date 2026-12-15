"""
First-login activation for seeded Mitanins.
"Activated" means mitanin_directory.field_worker_id is set.
"""
import re
from datetime import date
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_field_worker
from app.core.database import get_db
from app.core.exceptions import NotFoundException, success_envelope
from app.models.models import (
    Alert, AlertStatus, Beneficiary, FieldWorker, HealthFacility, MitaninDirectory, User, Village,
)

router = APIRouter(prefix="/mitanin", tags=["Field Worker (Mitanin)"])

BloodGroup = Literal["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]


class ActivateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    father_husband_name: Optional[str] = Field(None, max_length=100)
    dob: Optional[date] = None
    blood_group: Optional[BloodGroup] = None
    village_id: Optional[UUID] = None          # null = leave the village as it is
    preferred_language: str = Field("hi", pattern=r"^(hi|en)$")


async def _entry(user: User, db: AsyncSession) -> MitaninDirectory:
    m = (await db.execute(select(MitaninDirectory).where(
        MitaninDirectory.mobile == user.mobile, MitaninDirectory.is_active.is_(True)
    ))).scalar_one_or_none()
    if not m:
        raise NotFoundException("Mitanin")
    return m


async def _out(m: MitaninDirectory, lang: str, db: AsyncSession) -> dict:
    v = await db.get(Village, m.village_id) if m.village_id else None
    s = await db.get(HealthFacility, m.shc_id) if m.shc_id else None

    def pick(hi, en, fallback):
        return ((hi or en) if lang == "hi" else (en or hi)) or fallback

    return {
        "is_activated": m.field_worker_id is not None,
        "name": pick(m.name_hi, m.name, m.name),
        "mobile": m.mobile,
        "father_husband_name": m.father_husband_name,
        "dob": m.dob.isoformat() if m.dob else None,
        "blood_group": m.blood_group,
        "village_id": str(v.id) if v else None,
        "village": pick(v.name_hi, v.name_en, v.name) if v else m.village_text_raw,
        "shc": pick(s.name_hi, s.name_en, s.name) if s else m.shc_text_raw,
        "block": m.block,
    }


@router.get("/activation", summary="Pre-filled details and activation status")
async def get_activation(
    lang: str = Query("hi", pattern=r"^(hi|en)$"),
    user: User = Depends(get_current_field_worker),
    db: AsyncSession = Depends(get_db),
):
    return success_envelope(await _out(await _entry(user, db), lang, db))


@router.post("/activate", summary="Confirm details and activate (first login)")
async def activate(
    p: ActivateRequest,
    user: User = Depends(get_current_field_worker),
    db: AsyncSession = Depends(get_db),
):
    m = await _entry(user, db)
    if m.field_worker_id:                      # safe to retry
        return success_envelope({"is_activated": True})

    name = p.name.strip()
    if name not in (m.name, m.name_hi):
        if re.search(r"[\u0900-\u097F]", name):
            m.name_hi = name
        else:
            m.name, m.name_hi = name, None     # drop the stale Hindi name
    m.father_husband_name = (p.father_husband_name or "").strip() or None
    m.dob = p.dob
    m.blood_group = p.blood_group or m.blood_group

    if p.village_id and p.village_id != m.village_id:
        v = await db.get(Village, p.village_id)
        if not v:
            raise NotFoundException("Village")
        m.village_id, m.shc_id = v.id, v.shc_id

    village = await db.get(Village, m.village_id) if m.village_id else None
    shc = await db.get(HealthFacility, m.shc_id) if m.shc_id else None

    worker = (await db.execute(
        select(FieldWorker).where(FieldWorker.user_id == user.id))).scalar_one_or_none()
    if not worker:
        worker = FieldWorker(user_id=user.id, worker_role="asha", block=m.block, district="Raipur")
        db.add(worker)
    worker.village = village.name if village else m.village_text_raw
    worker.subcentre = shc.name if shc else m.shc_text_raw
    await db.flush()

    m.field_worker_id = worker.id
    user.name = m.name
    user.preferred_language = p.preferred_language

    # Women who picked her before she activated, and their open alerts
    await db.execute(update(Beneficiary).where(Beneficiary.mitanin_id == m.id).values(asha_id=worker.id))
    await db.execute(update(Alert).where(
        Alert.beneficiary_id.in_(select(Beneficiary.id).where(Beneficiary.mitanin_id == m.id)),
        Alert.status == AlertStatus.pending,
    ).values(assigned_to=worker.id))
    await db.commit()
    return success_envelope({"is_activated": True})