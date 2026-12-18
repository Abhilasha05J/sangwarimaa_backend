"""
ASHA (Mitanin) Routes
=====================
GET    /api/v1/mitanin/profile        → Own profile + counts
PATCH  /api/v1/mitanin/profile        → Update profile
GET    /api/v1/mitanin/home           → Header, counts, assigned mothers (primary + backup)
GET    /api/v1/mitanin/my-alerts      → Open alerts of her mothers
PATCH  /api/v1/mitanin/my-alerts/{id} → Record visit outcome (visited | referred | pending)
GET    /api/v1/mitanin/due-anc        → Women with overdue / due-this-week ANC visits
GET    /api/v1/mitanin/facilities     → Facility list with distance
(Activation lives in asha_activation.py)
"""
import math
from datetime import date, datetime, timezone
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_field_worker
from app.core.database import get_db
from app.core.exceptions import ConflictException, NotFoundException, success_envelope
from app.models.models import (
    ANCVisit, Alert, AlertStatus, Beneficiary, BeneficiaryBackupAsha, FieldWorker,
    HealthFacility, MitaninDirectory, User, Village,
)
from app.schemas.asha import ASHAProfileUpdate
from app.schemas.women import ANC_VISIT_TEMPLATE

router = APIRouter(prefix="/mitanin", tags=["Field Worker (Mitanin)"])

OPEN_ALERTS = [AlertStatus.pending, AlertStatus.contacted, AlertStatus.referred]
# Week windows from the ANC template: visit 1 before 12 weeks, 2 = 14-26, 3 = 28-34, 4 = 36+
ANC_WINDOWS = {1: (0, 12), 2: (14, 26), 3: (28, 34), 4: (36, 40)}
_ORDER = {"overdue": 0, "due_now": 1, "opens_soon": 2, "not_recorded": 3}


# ── Helpers ────────────────────────────────────────────────────────────────────

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    a = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return r * 2 * math.asin(math.sqrt(a))


async def _me(user: User, db: AsyncSession):
    """(field worker, directory entry) of an activated Mitanin."""
    w = (await db.execute(select(FieldWorker).where(FieldWorker.user_id == user.id))).scalar_one_or_none()
    m = (await db.execute(select(MitaninDirectory).where(
        MitaninDirectory.field_worker_id == w.id))).scalar_one_or_none() if w else None
    if not (w and m):
        raise NotFoundException("Mitanin")
    return w, m


def _mine(m: MitaninDirectory, w: FieldWorker):
    """SQL filter: women who chose her as primary, or as backup."""
    backup = select(BeneficiaryBackupAsha.beneficiary_id).where(BeneficiaryBackupAsha.mitanin_id == m.id)
    return or_(Beneficiary.mitanin_id == m.id, Beneficiary.asha_id == w.id, Beneficiary.id.in_(backup))


def _tag(b: Beneficiary, m: MitaninDirectory, w: FieldWorker) -> str:
    return "primary" if (b.mitanin_id == m.id or b.asha_id == w.id) else "backup"


def _digits(mobile: Optional[str]) -> Optional[str]:
    d = "".join(c for c in (mobile or "") if c.isdigit())
    return d[-10:] if len(d) >= 10 else None


def _mother(b: Beneficiary, mobile: Optional[str], tag: str) -> dict:
    week = min((date.today() - b.lmp).days // 7, 42)
    return {
        "id": str(b.id), "name": b.name, "age": b.age, "mobile": _digits(mobile),
        "village": b.village, "block": b.block, "gestational_week": week,
        "trimester": 1 if week < 14 else (2 if week < 28 else 3),
        "role": tag,       # "primary" | "backup": show "She selected you as backup ASHA"
        "assigned_since": (getattr(b, "mitanin_selected_at", None) or b.created_at).isoformat(),
    }


class AlertOutcome(BaseModel):
    outcome: Literal["visited", "referred", "pending"]
    note: Optional[str] = Field(None, max_length=500)


# ── Profile ────────────────────────────────────────────────────────────────────

@router.get("/profile", summary="Get Mitanin profile with counts", operation_id="get_asha_profile")
async def get_asha_profile(user: User = Depends(get_current_field_worker), db: AsyncSession = Depends(get_db)):
    w, m = await _me(user, db)
    ids = select(Beneficiary.id).where(_mine(m, w))
    mothers = (await db.execute(select(func.count()).select_from(Beneficiary).where(_mine(m, w)))).scalar() or 0
    alerts = (await db.execute(select(func.count(Alert.id)).where(
        Alert.beneficiary_id.in_(ids), Alert.status == AlertStatus.pending))).scalar() or 0
    return success_envelope({
        "id": str(w.id), "name": user.name, "mobile": user.mobile, "worker_role": w.worker_role,
        "unique_id": w.unique_id, "subcentre": w.subcentre, "village": w.village,
        "block": w.block, "district": w.district,
        "preferred_language": user.preferred_language.value if user.preferred_language else "hi",
        "total_beneficiaries": mothers, "pending_alerts": alerts,
    })


@router.patch("/profile", summary="Update Mitanin profile")
async def update_asha_profile(
    payload: ASHAProfileUpdate,
    user: User = Depends(get_current_field_worker),
    db: AsyncSession = Depends(get_db),
):
    w, _m = await _me(user, db)
    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        user.name = data.pop("name")
    if "preferred_language" in data:
        user.preferred_language = data.pop("preferred_language")  # type: ignore
    if "fcm_token" in data:
        user.fcm_token = data.pop("fcm_token")
    for field, value in data.items():
        if hasattr(w, field):
            setattr(w, field, value)
    await db.commit()
    return success_envelope({"message": "Profile updated successfully"})


# ── Home ───────────────────────────────────────────────────────────────────────

@router.get("/home", summary="Header, counts and assigned mothers")
async def home(user: User = Depends(get_current_field_worker), db: AsyncSession = Depends(get_db)):
    w, m = await _me(user, db)
    rows = (await db.execute(
        select(Beneficiary, User.mobile).join(User, User.id == Beneficiary.user_id)
        .where(_mine(m, w)).order_by(Beneficiary.created_at.desc())
    )).all()
    ids = [b.id for b, _ in rows]
    active = (await db.execute(select(func.count(Alert.id)).where(
        Alert.beneficiary_id.in_(ids), Alert.status == AlertStatus.pending))).scalar() or 0 if ids else 0
    total = (await db.execute(select(func.count(Beneficiary.id)).where(
        Beneficiary.village_id == m.village_id))).scalar() or 0 if m.village_id else 0
    v = await db.get(Village, m.village_id) if m.village_id else None
    s = await db.get(HealthFacility, m.shc_id) if m.shc_id else None
    return success_envelope({
        "name": m.name, "worker_role": "asha",
        "shc": (s.name_en or s.name) if s else m.shc_text_raw,
        "village": (v.name_en or v.name) if v else m.village_text_raw,
        "active_alerts": active,
        "assigned_count": len(rows),
        "total_mothers": total,       # every registered woman in her village
        "mothers": [_mother(b, mob, _tag(b, m, w)) for b, mob in rows],
    })


# ── Alerts ─────────────────────────────────────────────────────────────────────

def _alert_out(a: Alert, b: Beneficiary, mobile, tag: str) -> dict:
    now = datetime.now(timezone.utc)
    t = a.triggered_at if a.triggered_at.tzinfo else a.triggered_at.replace(tzinfo=timezone.utc)
    signs = (a.symptoms or {}).get("symptoms") or []
    title = ", ".join(str(s).replace("_", " ").title() for s in signs) or a.alert_type.value.replace("_", " ").title()
    return {
        "id": str(a.id), "title": title, "severity": a.severity.value, "status": a.status.value,
        "alert_type": a.alert_type.value, "notes": a.notes,
        "minutes_ago": int((now - t).total_seconds() // 60),
        "mother": _mother(b, mobile, tag),
    }


@router.get("/my-alerts", summary="Open alerts of her primary and backup mothers")
async def my_alerts(user: User = Depends(get_current_field_worker), db: AsyncSession = Depends(get_db)):
    w, m = await _me(user, db)
    rows = (await db.execute(
        select(Alert, Beneficiary, User.mobile)
        .join(Beneficiary, Beneficiary.id == Alert.beneficiary_id)
        .join(User, User.id == Beneficiary.user_id)
        .where(_mine(m, w), Alert.status.in_(OPEN_ALERTS))
        .order_by(Alert.triggered_at.desc())
    )).all()
    return success_envelope({"alerts": [_alert_out(a, b, mob, _tag(b, m, w)) for a, b, mob in rows],
                             "total": len(rows)})


@router.patch("/my-alerts/{alert_id}", summary="Record the visit outcome")
async def update_my_alert(alert_id: UUID, p: AlertOutcome,
                          user: User = Depends(get_current_field_worker), db: AsyncSession = Depends(get_db)):
    w, m = await _me(user, db)
    row = (await db.execute(
        select(Alert).join(Beneficiary, Beneficiary.id == Alert.beneficiary_id)
        .where(Alert.id == alert_id, _mine(m, w)))).scalar_one_or_none()
    if not row:
        raise NotFoundException("Alert")
    if row.status in (AlertStatus.resolved, AlertStatus.closed):
        raise ConflictException("Alert is already closed")
    now = datetime.now(timezone.utc)
    if p.outcome != "pending" and not row.responded_at:
        row.responded_at = now
    if p.outcome == "visited":
        row.status, row.closed_at = AlertStatus.resolved, now
    elif p.outcome == "referred":
        row.status = AlertStatus.referred          # stays open until she records "visited"
    if p.note and p.note.strip():
        row.notes = (row.notes or "") + f"\n[{now.strftime('%d/%m %H:%M')}] {p.note.strip()}"
    await db.commit()
    return success_envelope({"id": str(row.id), "status": row.status.value})


# ── Due ANC ────────────────────────────────────────────────────────────────────

@router.get("/due-anc", summary="Women whose next ANC visit is overdue or due this week")
async def due_anc(user: User = Depends(get_current_field_worker), db: AsyncSession = Depends(get_db)):
    """
    One row per woman: her earliest visit that is not completed. Completed = every checklist item
    ticked (self-reported by the woman). Visits whose window closed before she registered are skipped.
      overdue       window passed and she has started ticking that visit
      not_recorded  window passed and nothing was ever recorded (not counted as overdue)
      due_now       window is open
      opens_soon    window opens within 7 days
    """
    w, m = await _me(user, db)
    rows = (await db.execute(
        select(Beneficiary, User.mobile).join(User, User.id == Beneficiary.user_id).where(_mine(m, w))
    )).all()
    ids = [b.id for b, _ in rows]
    visits: dict = {}
    if ids:
        for v in (await db.execute(select(ANCVisit).where(ANCVisit.beneficiary_id.in_(ids)))).scalars():
            if v.visit_number:
                visits.setdefault((v.beneficiary_id, v.visit_number), []).append(v)

    today, items = date.today(), []
    for b, mobile in rows:
        days = (today - b.lmp).days
        week = days // 7
        reg_week = ((b.created_at.date() if b.created_at else today) - b.lmp).days // 7
        for n, (start, end) in ANC_WINDOWS.items():
            if end < reg_week:
                continue                                  # window closed before she enrolled
            ticked = {}
            for v in visits.get((b.id, n), []):
                ticked.update({k: x for k, x in (v.checklist or {}).items() if x})
            pending = [en for key, _hi, en in ANC_VISIT_TEMPLATE[n]["items"] if not ticked.get(key)]
            if not pending:
                continue                                  # completed
            opens_in = start * 7 - days
            late = 0
            if week > end:
                status = "overdue" if visits.get((b.id, n)) else "not_recorded"
                late = days - (end + 1) * 7
            elif opens_in <= 0:
                status = "due_now"
            elif opens_in <= 7:
                status = "opens_soon"
            else:
                break                                     # later visits are further away
            items.append({**_mother(b, mobile, _tag(b, m, w)), "visit_number": n, "status": status,
                          "days_late": late, "opens_in_days": max(opens_in, 0),
                          "window": f"{start}-{end} weeks", "pending_items": pending[:4],
                          "source": "self_reported"})
            break                                         # one visit per woman: the earliest unmet
    items.sort(key=lambda x: (_ORDER[x["status"]], -x["days_late"]))
    count = lambda *s: sum(1 for i in items if i["status"] in s)
    return success_envelope({
        "overdue": count("overdue"), "due_this_week": count("due_now", "opens_soon"),
        "not_recorded": count("not_recorded"), "items": items,
    })


# ── Facilities ─────────────────────────────────────────────────────────────────

@router.get("/facilities", summary="Facility list with distance from her village",
            operation_id="asha_facilities")
async def get_facilities(
    latitude: Optional[float] = Query(None, description="Current latitude (default: her village)"),
    longitude: Optional[float] = Query(None, description="Current longitude"),
    facility_type: Optional[str] = Query(None, description="MC|DH|SDH|CHC|PHC|SHC"),
    has_labour_room: Optional[bool] = Query(None),
    is_24x7: Optional[bool] = Query(None),
    is_functional: Optional[bool] = Query(None, description="None = complete list"),
    district: Optional[str] = Query(None),
    sub_district: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Search by facility name"),
    user: User = Depends(get_current_field_worker),
    db: AsyncSession = Depends(get_db),
):
    w, m = await _me(user, db)

    query = select(HealthFacility)
    if facility_type:
        query = query.where(HealthFacility.facility_type == facility_type.upper())
    if has_labour_room is not None:
        query = query.where(HealthFacility.has_labour_room == has_labour_room)
    if is_24x7 is not None:
        query = query.where(HealthFacility.is_24x7 == is_24x7)
    if is_functional is not None:
        query = query.where(HealthFacility.is_functional == is_functional)
    if district:
        query = query.where(HealthFacility.district.ilike(f"%{district}%"))
    if sub_district:
        query = query.where(HealthFacility.sub_district.ilike(f"%{sub_district}%"))
    if search:
        query = query.where(or_(HealthFacility.name.ilike(f"%{search}%"),
                                HealthFacility.name_en.ilike(f"%{search}%")))
    facilities = (await db.execute(query)).scalars().all()

    # Distances are measured from her village unless the app sends her GPS position.
    ref_lat, ref_lon = latitude, longitude
    if ref_lat is None or ref_lon is None:
        v = await db.get(Village, m.village_id) if m.village_id else None
        ref_lat, ref_lon = (v.geo_lat, v.geo_lng) if v else (None, None)

    items = []
    for f in facilities:
        distance_km = estimated_time_min = None
        # geo_lat / geo_lng are the real coordinates; latitude / longitude are sub-district placeholders
        if None not in (ref_lat, ref_lon, f.geo_lat, f.geo_lng):
            dist = haversine_km(ref_lat, ref_lon, f.geo_lat, f.geo_lng)
            distance_km = round(dist, 1)
            estimated_time_min = int(dist * 3)            # about 20 km/h rural speed
        items.append({
            "id": str(f.id),
            "name": f.name_en or f.name,
            "facility_type": f.facility_type,
            "district": f.district,
            "sub_district": f.sub_district,
            "block": f.block,
            "rural_urban": f.rural_urban,
            "is_fru": f.is_fru,
            "is_24x7": f.is_24x7,
            "has_labour_room": f.has_labour_room,
            "has_blood_bank": f.has_blood_bank,
            "is_functional": f.is_functional,
            "phone": f.phone,
            "category": f.category,
            "latitude": f.geo_lat,
            "longitude": f.geo_lng,
            "distance_km": distance_km,
            "estimated_time_min": estimated_time_min,
        })

    type_order = {"MC": 1, "DH": 2, "SDH": 3, "CHC": 4, "PHC": 5, "SHC": 6}
    items.sort(key=lambda x: (type_order.get(x["facility_type"], 9),
                              x["distance_km"] if x["distance_km"] is not None else 9999, x["name"]))

    return success_envelope({
        "facilities": items,
        "total": len(items),
        "reference_location": {"latitude": ref_lat, "longitude": ref_lon},
        "emergency_numbers": {"ambulance_102": "102", "ambulance_108": "108", "women_helpline": "181"},
    })