"""
Overtime request flow.
Staff submit requests in advance (up to 7 days ahead or 7 days back).
Admin approves BEFORE staff commences overtime.
"""
from __future__ import annotations
import uuid
from datetime import datetime, timezone, timedelta, date as date_type, time as time_type
from typing import Optional
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, and_

from app.database import get_db
from app.models.user import User
from app.models.overtime import OvertimeRequest, OvertimeStatus
from app.api.deps import require_admin
from app.core.logging import logger
from slowapi import Limiter
from slowapi.util import get_remote_address

# Reuse the staff portal auth helpers from staff.py
from app.api.v1.staff import _require_employee, templates as staff_templates

router = APIRouter(tags=["Overtime"])
limiter = Limiter(key_func=get_remote_address)

WAT = timezone(timedelta(hours=1))
templates = Jinja2Templates(directory="app/templates")

# Jinja2 filters (same as staff.py)
def _to_wat(dt, fmt: str = "%I:%M %p") -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WAT).strftime(fmt)

templates.env.filters["wat"] = _to_wat
templates.env.filters["wat_date"] = lambda dt: _to_wat(dt, "%a, %d %b %Y")


def _calc_hours(start: time_type, end: time_type) -> float:
    from datetime import datetime, date
    s = datetime.combine(date.today(), start)
    e = datetime.combine(date.today(), end)
    if e <= s:
        raise ValueError("End time must be after start time.")
    return round((e - s).total_seconds() / 3600, 2)


def _today_wat() -> date_type:
    return datetime.now(WAT).date()


# ── Schemas ───────────────────────────────────────────────────────────────────

class OvertimeSubmitRequest(BaseModel):
    date: date_type
    start_time: time_type
    end_time: time_type
    reason: str = Field(..., min_length=10, max_length=500)

    @model_validator(mode="after")
    def validate_times_and_date(self):
        today = _today_wat()
        past_cutoff = today - timedelta(days=7)
        future_cutoff = today + timedelta(days=7)
        if self.date < past_cutoff:
            raise ValueError("Overtime requests cannot be submitted more than 7 days in the past.")
        if self.date > future_cutoff:
            raise ValueError("Overtime requests cannot be scheduled more than 7 days ahead.")
        if self.end_time <= self.start_time:
            raise ValueError("End time must be after start time.")
        return self


class OvertimeRejectRequest(BaseModel):
    rejection_reason: Optional[str] = Field(None, max_length=500)


# ── Staff routes ──────────────────────────────────────────────────────────────

@router.get("/staff/overtime", response_class=HTMLResponse)
async def staff_overtime_page(
    request: Request,
    db: AsyncSession = Depends(get_db),
    employee: User = Depends(_require_employee),
):
    result = await db.execute(
        select(OvertimeRequest)
        .where(OvertimeRequest.employee_id == employee.id)
        .order_by(desc(OvertimeRequest.requested_at))
        .limit(60)
    )
    requests = result.scalars().all()
    return templates.TemplateResponse(
        request=request,
        name="staff_overtime.html",
        context={"employee": employee, "overtime_requests": requests},
    )


@router.post("/api/v1/staff/overtime")
@limiter.limit("20/minute")
async def submit_overtime(
    request: Request,
    payload: OvertimeSubmitRequest,
    db: AsyncSession = Depends(get_db),
    employee: User = Depends(_require_employee),
):
    # Block if there's already a pending or approved request for this date
    existing = (await db.execute(
        select(OvertimeRequest).where(
            OvertimeRequest.employee_id == employee.id,
            OvertimeRequest.date == payload.date,
            OvertimeRequest.status.in_([OvertimeStatus.PENDING, OvertimeStatus.APPROVED]),
        )
    )).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=409,
            detail="You already have a pending or approved overtime request for this date.",
        )

    try:
        hours = _calc_hours(payload.start_time, payload.end_time)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    ot = OvertimeRequest(
        employee_id=employee.id,
        date=payload.date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        hours=hours,
        reason=payload.reason.strip(),
        status=OvertimeStatus.PENDING,
        requested_at=datetime.now(timezone.utc),
    )
    db.add(ot)
    await db.flush()
    logger.info("overtime_submitted", employee_id=employee.employee_id, date=str(payload.date), hours=hours)
    return {"ok": True, "id": str(ot.id), "hours": hours}


@router.get("/api/v1/staff/overtime")
async def list_my_overtime(
    db: AsyncSession = Depends(get_db),
    employee: User = Depends(_require_employee),
):
    result = await db.execute(
        select(OvertimeRequest)
        .where(OvertimeRequest.employee_id == employee.id)
        .order_by(desc(OvertimeRequest.requested_at))
        .limit(60)
    )
    rows = result.scalars().all()
    return [_serialize(r) for r in rows]


# ── Admin page ────────────────────────────────────────────────────────────────

@router.get("/admin/overtime", response_class=HTMLResponse)
async def admin_overtime_page(request: Request):
    return templates.TemplateResponse(
        request=request, name="admin_overtime.html", context={}
    )


# ── Admin API ─────────────────────────────────────────────────────────────────

@router.get("/api/v1/admin/overtime")
async def admin_list_overtime(
    status: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    filters = []
    if status and status in ("pending", "approved", "rejected"):
        filters.append(OvertimeRequest.status == OvertimeStatus(status))

    result = await db.execute(
        select(OvertimeRequest)
        .where(*filters)
        .order_by(
            # pending first, then by requested_at descending
            desc(OvertimeRequest.status == OvertimeStatus.PENDING),
            desc(OvertimeRequest.requested_at),
        )
        .limit(200)
    )
    rows = result.scalars().all()
    return [_serialize_admin(r) for r in rows]


@router.post("/api/v1/admin/overtime/approve/{overtime_id}")
async def admin_approve_overtime(
    overtime_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    ot = await _get_overtime(db, overtime_id)
    if ot.status != OvertimeStatus.PENDING:
        raise HTTPException(status_code=409, detail="Request is no longer pending.")
    ot.status = OvertimeStatus.APPROVED
    ot.reviewed_by_id = admin.id
    ot.reviewed_at = datetime.now(timezone.utc)
    ot.rejection_reason = None
    await db.flush()
    logger.info("overtime_approved", admin=admin.employee_id, overtime_id=str(overtime_id))
    return {"ok": True}


@router.post("/api/v1/admin/overtime/reject/{overtime_id}")
async def admin_reject_overtime(
    overtime_id: uuid.UUID,
    payload: OvertimeRejectRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    ot = await _get_overtime(db, overtime_id)
    if ot.status != OvertimeStatus.PENDING:
        raise HTTPException(status_code=409, detail="Request is no longer pending.")
    ot.status = OvertimeStatus.REJECTED
    ot.reviewed_by_id = admin.id
    ot.reviewed_at = datetime.now(timezone.utc)
    ot.rejection_reason = payload.rejection_reason.strip() if payload.rejection_reason else None
    await db.flush()
    logger.info("overtime_rejected", admin=admin.employee_id, overtime_id=str(overtime_id))
    return {"ok": True}


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _get_overtime(db: AsyncSession, overtime_id: uuid.UUID) -> OvertimeRequest:
    ot = (await db.execute(
        select(OvertimeRequest).where(OvertimeRequest.id == overtime_id)
    )).scalar_one_or_none()
    if not ot:
        raise HTTPException(status_code=404, detail="Overtime request not found.")
    return ot


def _fmt_time(t: time_type) -> str:
    return t.strftime("%H:%M:%S") if t else "—"


def _serialize(r: OvertimeRequest) -> dict:
    return {
        "id": str(r.id),
        "date": str(r.date),
        "start_time": _fmt_time(r.start_time),
        "end_time": _fmt_time(r.end_time),
        "hours": float(r.hours),
        "reason": r.reason,
        "status": r.status.value,
        "requested_at": r.requested_at.isoformat(),
        "rejection_reason": r.rejection_reason,
    }


def _serialize_admin(r: OvertimeRequest) -> dict:
    return {
        **_serialize(r),
        "employee_id": r.employee.employee_id,
        "employee_name": r.employee.full_name,
        "department": r.employee.department.name if r.employee.department else None,
        "reviewed_by": r.reviewed_by.full_name if r.reviewed_by else None,
        "reviewed_at": r.reviewed_at.isoformat() if r.reviewed_at else None,
    }
