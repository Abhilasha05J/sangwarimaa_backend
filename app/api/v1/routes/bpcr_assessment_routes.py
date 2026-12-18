"""
app/api/v1/routes/bpcr_assessment.py

GET   /api/v1/women/bpcr/assessment/dashboard           everything the new BPCR dashboard shows
POST  /api/v1/women/bpcr/assessment/start               {"timepoint": "T0" | "T1"}
PUT   /api/v1/women/bpcr/assessment/{tp}/knowledge      {"category": "...", "signs": ["..."]}
POST  /api/v1/women/bpcr/assessment/{tp}/submit         {"explicit_no": ["i5", ...]}
GET   /api/v1/women/bpcr/assessment/{tp}                one stored assessment

Include it the same way as the other women routers.
"""
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.dependencies import get_current_woman
from app.api.v1.routes.women import get_beneficiary_or_404
from app.core.database import get_db
from app.core.exceptions import NotFoundException, success_envelope
from app.models.models import User
from app.services import bpcr_assessment_service as svc
from app.services.bpcr_engine import DANGER_SIGNS

router = APIRouter(prefix="/women/bpcr/assessment", tags=["BPCR assessment"])

Timepoint = Literal["T0", "T1"]


class StartRequest(BaseModel):
    timepoint: Timepoint


class KnowledgeRequest(BaseModel):
    category: Literal["pregnancy", "labour", "postpartum", "newborn"]
    signs: list[str] = Field(default_factory=list, max_length=20)   # [] = "I do not know any"


class SubmitRequest(BaseModel):
    explicit_no: list[str] = Field(default_factory=list, max_length=4)


@router.get("/dashboard", summary="BPCR dashboard: windows, live indicators, recommendations")
async def get_dashboard(user: User = Depends(get_current_woman), db: AsyncSession = Depends(get_db)):
    b = await get_beneficiary_or_404(user, db)
    return success_envelope(await svc.dashboard(b, db))


@router.get("/danger-signs", summary="The valid danger-sign keys per category")
async def get_danger_signs(user: User = Depends(get_current_woman)):
    return success_envelope({k: list(v) for k, v in DANGER_SIGNS.items()})


@router.post("/start", summary="Start (or resume) the T0 / T1 assessment")
async def start(payload: StartRequest, user: User = Depends(get_current_woman), db: AsyncSession = Depends(get_db)):
    b = await get_beneficiary_or_404(user, db)
    rec = await svc.start_assessment(b, payload.timepoint, db)
    return success_envelope(svc._record_out(rec))


@router.put("/{timepoint}/knowledge", summary="Save the danger signs she ticked for one category")
async def put_knowledge(timepoint: Timepoint, payload: KnowledgeRequest,
                        user: User = Depends(get_current_woman), db: AsyncSession = Depends(get_db)):
    b = await get_beneficiary_or_404(user, db)
    rec = await svc.save_knowledge(b, timepoint, payload.category, payload.signs, db)
    return success_envelope(svc._record_out(rec))


@router.post("/{timepoint}/submit", summary="Freeze the assessment")
async def submit(timepoint: Timepoint, payload: SubmitRequest,
                 user: User = Depends(get_current_woman), db: AsyncSession = Depends(get_db)):
    b = await get_beneficiary_or_404(user, db)
    rec = await svc.submit_assessment(b, timepoint, payload.explicit_no, db)
    return success_envelope(svc._record_out(rec))


@router.get("/{timepoint}", summary="One stored assessment")
async def get_one(timepoint: Timepoint, user: User = Depends(get_current_woman), db: AsyncSession = Depends(get_db)):
    b = await get_beneficiary_or_404(user, db)
    rec = (await svc.get_records(b.id, db)).get(timepoint)
    if rec is None:
        raise NotFoundException("Assessment")
    return success_envelope(svc._record_out(rec))
