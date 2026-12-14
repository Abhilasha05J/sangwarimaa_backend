"""
app/api/v1/routes/bpcr_routes.py

GET  /api/v1/women/bpcr/facilities?q=        her catchment (SHC/PHC/CHC) + search of the 2 blocks
GET  /api/v1/women/bpcr/facilities/nearest   nearest facility of each type (GPS or village)
GET  /api/v1/women/bpcr/facilities/{id}/route road route to one facility
PUT  /api/v1/women/bpcr/facilities/selection  replace her selected facilities
GET  /api/v1/women/bpcr/sba                   staff for the facilities she selected (+ ASHA, TBA placeholder)
GET  /api/v1/women/bpcr/answers/{component}   saved answers for one component
PUT  /api/v1/women/bpcr/answers/{component}   save answers (whole set, replaces previous)
GET  /api/v1/women/bpcr/blood-donors
POST /api/v1/women/bpcr/blood-donors
DELETE /api/v1/women/bpcr/blood-donors/{id}
GET  /api/v1/women/bpcr/score                 100-point score, per-domain breakdown
PATCH /api/v1/women/bpcr/blood-donors/{id}     set "has the donor agreed?" (yes / no / not_confirmed)
GET  /api/v1/women/bpcr/emergency-hub         ambulance, husband, family contact, ASHA,
                                              all confirmed donors, transport contacts

Include it the same way as the women router.
"""
import json
import re
from datetime import datetime, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_woman
from app.api.v1.routes.women import get_beneficiary_or_404
from app.core.database import get_db
from app.core.exceptions import NotFoundException, ValidationException, success_envelope
from app.models.models import BPCRAnswer, BPCRBloodDonor, BPCRSelectedFacility, HealthFacility, User
from app.schemas.women import (
    BPCR_ANSWER_COMPONENTS, BloodDonorAgreementUpdate, BloodDonorCreate, BPCRAnswersRequest,
    FacilitySelectionRequest,
)
from app.services.bpcr_service import (
    BPCR_FACILITY_TYPES, compute_score, facility_out, get_answers, get_asha_contact, get_catchment,
    get_selected_facilities, is_selectable, nearby_facility_out, nearest_facilities, resolve_origin,
    sba_for_selected, search_facilities,
)

from app.api.v1.routes.women import fetch_route

router = APIRouter(prefix="/women/bpcr", tags=["BPCR"])

MAX_DONORS_PER_TYPE = 10
MAX_ANSWERS_BYTES = 10_000


# ── Facilities ──────────────────────────────────────────────────────────────

@router.get("/facilities", summary="Her catchment facilities + search")
async def list_facilities(
    q: str = Query("", max_length=100),
    limit: int = Query(50, le=200),
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    selected = await get_selected_facilities(b.id, db)
    selected_ids = {f.id for f in selected}
    catchment = await get_catchment(b, db)
    catchment_ids = {f.id for f in catchment}
    # Default view is the catchment only; results appear once she searches.
    results = await search_facilities(q, limit, db) if q.strip() else []
    return success_envelope({
        "catchment": [facility_out(f, selected_ids, catchment_ids) for f in catchment],
        "results": [facility_out(f, selected_ids, catchment_ids) for f in results],
        "selected": [facility_out(f, selected_ids, catchment_ids) for f in selected],
    })


@router.put("/facilities/selection", summary="Replace her selected facilities")
async def save_facility_selection(
    payload: FacilitySelectionRequest,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    wanted = set(payload.facility_ids)

    if wanted:
        found = (await db.execute(select(HealthFacility).where(HealthFacility.id.in_(wanted)))).scalars().all()
        if len(found) != len(wanted):
            raise ValidationException("One or more facilities were not found")
        catchment_ids = {f.id for f in await get_catchment(b, db)}
        for f in found:
            if f.id not in catchment_ids and not is_selectable(f):
                raise ValidationException(f"Facility not available for selection: {f.name}")

    rows = (await db.execute(
        select(BPCRSelectedFacility).where(BPCRSelectedFacility.beneficiary_id == b.id)
    )).scalars().all()
    have = {r.facility_id for r in rows}
    for r in rows:
        if r.facility_id not in wanted:
            await db.delete(r)
    for fid in wanted - have:
        db.add(BPCRSelectedFacility(beneficiary_id=b.id, facility_id=fid))
    await db.commit()
    return success_envelope({"selected_ids": [str(i) for i in wanted]})


@router.get("/facilities/nearest", summary="Nearest facilities to her GPS position or her village")
async def nearest_facilities_route(
    source: Literal["gps", "village"] = Query("village"),
    lat: Optional[float] = Query(None, ge=-90, le=90),
    lng: Optional[float] = Query(None, ge=-180, le=180),
    limit: int = Query(4, ge=1, le=10),   # max cards: one per type
    types: str = Query("CHC,PHC,SHC,SDH", max_length=40),   # all four levels by default
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    if source == "gps" and (lat is None or lng is None):
        raise ValidationException("lat and lng are required when source=gps")
    b = await get_beneficiary_or_404(user, db)

    wanted = [t for t in (x.strip().upper() for x in types.split(",")) if t in BPCR_FACILITY_TYPES] \
        or list(BPCR_FACILITY_TYPES)

    origin, reason = await resolve_origin(b, source, lat, lng, db)
    if origin is None:
        return success_envelope({"origin": None, "reason": reason, "facilities": []})

    near = await nearest_facilities(origin["latitude"], origin["longitude"], limit, wanted, db)
    selected_ids = {f.id for f in await get_selected_facilities(b.id, db)}
    catchment_ids = {f.id for f in await get_catchment(b, db)}
    return success_envelope({
        "origin": origin,
        "reason": None if near else "no_located_facilities",
        "facilities": [nearby_facility_out(f, d, selected_ids, catchment_ids) for f, d in near],
    })


@router.get("/facilities/{facility_id}/route", summary="Road route from her origin to one facility")
async def facility_route(
    facility_id: UUID,
    source: Literal["gps", "village"] = Query("village"),
    lat: Optional[float] = Query(None, ge=-90, le=90),
    lng: Optional[float] = Query(None, ge=-180, le=180),
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    if source == "gps" and (lat is None or lng is None):
        raise ValidationException("lat and lng are required when source=gps")
    b = await get_beneficiary_or_404(user, db)
    f = (await db.execute(select(HealthFacility).where(HealthFacility.id == facility_id))).scalar_one_or_none()
    if not f or f.geo_lat is None or f.geo_lng is None or not is_selectable(f):
        raise NotFoundException("Facility")
    origin, reason = await resolve_origin(b, source, lat, lng, db)
    if origin is None:
        return success_envelope({"available": False, "reason": reason})
    route = await fetch_route(origin["latitude"], origin["longitude"], f.geo_lat, f.geo_lng)
    if route is None:
        return success_envelope({"available": False, "reason": "route_unavailable"})
    return success_envelope({"available": True, **route})


# ── SBA ─────────────────────────────────────────────────────────────────────

@router.get("/sba", summary="SBA staff for the facilities she selected")
async def get_sba(
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    selected = await get_selected_facilities(b.id, db)
    return success_envelope({
        "facilities": await sba_for_selected(b, selected, db),
        "asha": await get_asha_contact(b, db),   # null until ASHA data is loaded
        "tba": [],                               # no TBA data source yet
    })


# ── Answers (transport, saved_money, community_financial_support, delivery_bag) ──

def _check_component(component: str):
    if component not in BPCR_ANSWER_COMPONENTS:
        raise ValidationException(f"component must be one of {list(BPCR_ANSWER_COMPONENTS)}")


@router.get("/answers/{component}", summary="Saved answers for one BPCR component")
async def get_component_answers(
    component: str,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    _check_component(component)
    b = await get_beneficiary_or_404(user, db)
    answers = await get_answers(b.id, db)
    return success_envelope({"component": component, "answers": answers.get(component, {})})


@router.put("/answers/{component}", summary="Save answers for one BPCR component")
async def save_component_answers(
    component: str,
    payload: BPCRAnswersRequest,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    _check_component(component)
    if len(json.dumps(payload.answers)) > MAX_ANSWERS_BYTES:
        raise ValidationException("Answers payload too large")
    b = await get_beneficiary_or_404(user, db)

    row = (await db.execute(
        select(BPCRAnswer).where(BPCRAnswer.beneficiary_id == b.id, BPCRAnswer.component == component)
    )).scalar_one_or_none()
    if row:
        row.answers = payload.answers
        row.updated_at = datetime.now(timezone.utc)
    else:
        db.add(BPCRAnswer(beneficiary_id=b.id, component=component, answers=payload.answers))
    await db.commit()
    return success_envelope({"component": component, "answers": payload.answers})


# ── Blood donors ────────────────────────────────────────────────────────────

def _donor_out(d: BPCRBloodDonor) -> dict:
    return {"id": str(d.id), "donor_type": d.donor_type, "name": d.name, "blood_group": d.blood_group,
            "relation": d.relation, "address": d.address, "phone": d.phone,
            "donor_agreed": d.donor_agreed or "not_confirmed"}


@router.get("/blood-donors", summary="Her blood group + family and community donors")
async def list_blood_donors(
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    donors = (await db.execute(
        select(BPCRBloodDonor).where(BPCRBloodDonor.beneficiary_id == b.id).order_by(BPCRBloodDonor.created_at)
    )).scalars().all()
    return success_envelope({
        "self_blood_group": b.blood_group,
        "family": [_donor_out(d) for d in donors if d.donor_type == "family"],
        "community": [_donor_out(d) for d in donors if d.donor_type == "community"],
    })


@router.post("/blood-donors", summary="Add a blood donor")
async def add_blood_donor(
    payload: BloodDonorCreate,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    count = (await db.execute(
        select(func.count(BPCRBloodDonor.id)).where(
            BPCRBloodDonor.beneficiary_id == b.id, BPCRBloodDonor.donor_type == payload.donor_type)
    )).scalar() or 0
    if count >= MAX_DONORS_PER_TYPE:
        raise ValidationException(f"You can add up to {MAX_DONORS_PER_TYPE} {payload.donor_type} donors")

    donor = BPCRBloodDonor(beneficiary_id=b.id, **payload.model_dump())
    db.add(donor)
    await db.commit()
    await db.refresh(donor)
    return success_envelope(_donor_out(donor))


@router.delete("/blood-donors/{donor_id}", summary="Remove a blood donor")
async def delete_blood_donor(
    donor_id: UUID,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    donor = (await db.execute(
        select(BPCRBloodDonor).where(BPCRBloodDonor.id == donor_id, BPCRBloodDonor.beneficiary_id == b.id)
    )).scalar_one_or_none()
    if not donor:
        raise NotFoundException("Blood donor")
    await db.delete(donor)
    await db.commit()
    return success_envelope({"deleted": str(donor_id)})


@router.patch("/blood-donors/{donor_id}", summary="Update whether a donor has agreed to donate")
async def update_blood_donor_agreement(
    donor_id: UUID,
    payload: BloodDonorAgreementUpdate,
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    donor = (await db.execute(
        select(BPCRBloodDonor).where(BPCRBloodDonor.id == donor_id, BPCRBloodDonor.beneficiary_id == b.id)
    )).scalar_one_or_none()
    if not donor:
        raise NotFoundException("Blood donor")
    donor.donor_agreed = payload.donor_agreed
    await db.commit()
    await db.refresh(donor)
    return success_envelope(_donor_out(donor))


# ── Score + emergency hub ───────────────────────────────────────────────────

@router.get("/score", summary="BPCR readiness score (100-point, 14 domains)")
async def get_bpcr_score(
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    return success_envelope(await compute_score(b, db))


def _dial(v) -> Optional[str]:
    """Digits only (keeps a leading +). None if it is not a dialable number."""
    raw = (v or "").strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) < 10:
        return None
    return ("+" if raw.startswith("+") and len(digits) > 10 else "") + digits


def _transport_contacts(transport: dict) -> list:
    """Every transport number she saved, so the SOS sheet can offer them."""
    t = transport or {}
    out = []

    def add(kind, name, phone, label=None):
        number = _dial(phone)
        if number:
            out.append({"kind": kind, "name": (name or "").strip() or None, "phone": number,
                        "label": (label or "").strip() or None})

    p = t.get("private_ambulance") or {}
    add("private_ambulance", p.get("name"), p.get("phone"))
    o = t.get("own_vehicle") or {}
    add("own_vehicle_driver", o.get("driver_name"), o.get("driver_phone"))
    g = t.get("other_govt_transport") or {}
    add("other_govt_transport", g.get("name"), g.get("phone"))
    fv = t.get("family_neighbour_vehicle") or {}
    add("family_neighbour_vehicle", fv.get("owner_name"), fv.get("phone"))
    tx = t.get("taxi_auto") or {}
    add("taxi_auto", tx.get("name"), tx.get("phone"))
    ot = t.get("other") or {}
    add("other", ot.get("name"), ot.get("phone"), label=ot.get("label"))
    c = t.get("contact_person") or {}
    add("contact_person", c.get("name"), c.get("phone"))
    seen, unique = set(), []
    for item in out:                       # same number saved twice -> show once
        if item["phone"] not in seen:
            seen.add(item["phone"])
            unique.append(item)
    return unique


@router.get("/emergency-hub", summary="Emergency preparedness hub contacts")
async def get_emergency_hub(
    user: User = Depends(get_current_woman),
    db: AsyncSession = Depends(get_db),
):
    b = await get_beneficiary_or_404(user, db)
    donors = (await db.execute(
        select(BPCRBloodDonor)
        .where(BPCRBloodDonor.beneficiary_id == b.id, BPCRBloodDonor.donor_agreed == "yes")
        .order_by(BPCRBloodDonor.created_at)
    )).scalars().all()
    answers = await get_answers(b.id, db)
    donor_list = [_donor_out(d) for d in donors]
    return success_envelope({
        "ambulance_numbers": ["108", "102"],
        "husband": {"name": b.husband_name, "phone": b.husband_contact_no} if b.husband_contact_no else None,
        "family_contact": {
            "name": b.other_family_member_name,
            "relation": b.other_family_member_relation,
            "phone": b.family_contact_no,
        } if b.family_contact_no else None,
        "asha": await get_asha_contact(b, db),
        # Only donors who confirmed they will donate ("yes") are offered in an emergency.
        "blood_donors": donor_list,
        "blood_donor": donor_list[0] if donor_list else None,   # kept for older app builds
        "transport_contacts": _transport_contacts(answers.get("transport", {})),
    })