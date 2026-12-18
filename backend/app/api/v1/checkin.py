from fastapi import APIRouter, Depends, HTTPException, status, Response, Cookie, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_, and_
from sqlalchemy.exc import IntegrityError
from redis.asyncio import Redis
from pydantic import BaseModel, Field
from datetime import datetime, timezone, timedelta
from typing import Optional
import uuid
import base64
import io
import json

import numpy as np
from PIL import Image
from app.core.face_engine import (
    INSIGHTFACE_AVAILABLE,
    encode_face,
    encode_face_multi,
    detect_face_only,
    embedding_to_json,
    embeddings_to_json,
    json_to_embeddings,
    find_best_match,
)

from app.database import get_db
from app.redis_client import get_redis
from app.core.qr_token import (
    decode_qr_token,
    decode_scan_ticket,
    is_token_active,
    consume_token,
    QR_TYPE,
)
from app.core.session_manager import get_session
from app.core.business_day import get_business_day_start, get_night_shift_lookback_start
from app.models.user import User, UserRole
from app.models.attendance import Attendance, AttendanceStatus, CheckStatus
from app.models.device import DeviceBinding
from app.core.events import publish_checkin_event
from app.core.logging import logger
from app.config import get_settings
from app.api.deps import require_admin
from fastapi import Header
from slowapi import Limiter
from slowapi.util import get_remote_address

router = APIRouter(prefix="/checkin", tags=["Check-in"])
limiter = Limiter(key_func=get_remote_address)

CHECKIN_DEDUP_KEY = "checkin:{session_id}:{employee_id}"
DEVICE_COOKIE_NAME = "ratel_device"
COOKIE_MAX_AGE = 60 * 60 * 24 * 365  # 1 year
settings = get_settings()


class CheckInRequest(BaseModel):
    qr_token: str = Field(..., min_length=10)
    scan_ticket: Optional[str] = Field(None, max_length=2000)
    employee_id: Optional[str] = Field(None, min_length=2, max_length=50)
    fingerprint: Optional[str] = Field(None, max_length=255)
    work_report: Optional[str] = Field(None, max_length=2000)


class EnrollFaceRequest(BaseModel):
    user_id: uuid.UUID
    face_image: str  # Base64 encoded image


@router.post("/enroll", status_code=200)
@limiter.limit("50/minute")
async def enroll_face(
    request: Request,
    payload: EnrollFaceRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Capture and store a face encoding for an employee."""
    if not INSIGHTFACE_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face recognition not available on this server")

    result = await db.execute(select(User).where(User.id == payload.user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        image_data = payload.face_image
        if "," in image_data:
            image_data = image_data.split(",")[1]
        image_bytes = base64.b64decode(image_data)
        pil_image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img_array = np.array(pil_image)
        embedding, face_count = encode_face(img_array)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to process image: {e}")

    if face_count == 0:
        raise HTTPException(status_code=400, detail="No face detected. Please look directly at the camera.")
    if face_count > 1:
        raise HTTPException(status_code=400, detail="Multiple faces detected. Please ensure only your face is visible.")

    user.face_encoding = embedding_to_json(embedding)
    user.is_face_enrolled = True
    await db.flush()

    logger.info("face_enrolled", user_id=str(user.id), employee_id=user.employee_id)
    return {"message": f"Face enrolled successfully for {user.full_name}"}


@router.delete("/enroll/{user_id}", status_code=200)
async def clear_face_enrollment(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Clear face enrollment for an employee."""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.face_encoding = None
    user.is_face_enrolled = False
    await db.flush()

    logger.info("face_enrollment_cleared", user_id=str(user.id), employee_id=user.employee_id)
    return {"message": f"Face enrollment cleared for {user.full_name}"}


class KioskEnrollRequest(BaseModel):
    user_id: uuid.UUID
    face_image: str  # Base64 encoded image
    qr_token: str   # Active session token — proves request comes from a live kiosk


@router.post("/enroll-kiosk", status_code=200)
@limiter.limit("10/minute")
async def enroll_face_kiosk(
    request: Request,
    payload: KioskEnrollRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Kiosk-side face enrollment — no admin token needed.
    The active QR session token acts as proof the request originates from
    a live, on-premise kiosk, not an arbitrary internet caller.
    """
    if not INSIGHTFACE_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face recognition not available on this server")

    # Validate the session token as the kiosk's credential
    token_data = decode_qr_token(payload.qr_token)
    if not token_data or token_data.get("type") != QR_TYPE:
        raise HTTPException(status_code=400, detail="Invalid session token")
    if not await is_token_active(redis, payload.qr_token):
        raise HTTPException(status_code=400, detail="Session token has expired")
    session = await get_session(redis, token_data["session_id"])
    if not session or not session.get("is_active"):
        raise HTTPException(status_code=400, detail="No active attendance session")

    result = await db.execute(select(User).where(User.id == payload.user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    try:
        image_data = payload.face_image
        if "," in image_data:
            image_data = image_data.split(",")[1]
        image_bytes = base64.b64decode(image_data)
        pil_image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        img_array = np.array(pil_image)
        embedding, face_count = encode_face(img_array)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to process image: {e}")

    if face_count == 0:
        raise HTTPException(status_code=400, detail="No face detected. Please look directly at the camera.")
    if face_count > 1:
        raise HTTPException(status_code=400, detail="Multiple faces detected. Please ensure only your face is visible.")

    user.face_encoding = embedding_to_json(embedding)
    user.is_face_enrolled = True
    await db.flush()

    logger.info("face_enrolled_kiosk", user_id=str(user.id), employee_id=user.employee_id)
    return {"message": f"Face enrolled for {user.full_name}"}


class DetectFaceRequest(BaseModel):
    qr_token: str = Field(..., min_length=10)
    face_image: str  # base64 JPEG (send small, e.g. 320×320 for speed)


@router.post("/detect-face", status_code=200)
@limiter.limit("120/minute")
async def detect_face_endpoint(
    request: Request,
    payload: DetectFaceRequest,
    redis: Redis = Depends(get_redis),
):
    """
    Fast face-presence check for enrollment guidance polling.
    Returns {detected, face_count} without running recognition.
    """
    if not INSIGHTFACE_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face recognition not available")

    token_data = decode_qr_token(payload.qr_token)
    if not token_data or token_data.get("type") != QR_TYPE:
        raise HTTPException(status_code=400, detail="Invalid session token")
    if not await is_token_active(redis, payload.qr_token):
        raise HTTPException(status_code=400, detail="Session token expired")

    try:
        image_data = payload.face_image
        if "," in image_data:
            image_data = image_data.split(",")[1]
        image_bytes = base64.b64decode(image_data)
        pil_image = Image.open(io.BytesIO(image_bytes)).convert("RGB").resize((320, 320))
        img_array = np.array(pil_image)
        detected, face_count = detect_face_only(img_array)
    except Exception:
        return {"detected": False, "face_count": 0}

    return {"detected": detected, "face_count": face_count}


class GuidedKioskEnrollRequest(BaseModel):
    user_id: uuid.UUID
    face_images: list[str] = Field(..., min_length=1, max_length=5)
    qr_token: str


@router.post("/enroll-kiosk-guided", status_code=200)
@limiter.limit("10/minute")
async def enroll_face_kiosk_guided(
    request: Request,
    payload: GuidedKioskEnrollRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Guided multi-angle kiosk enrollment — stores multiple embeddings per employee
    for better recognition across head positions.
    Requires 1–5 images; at least one must contain a detectable face.
    """
    if not INSIGHTFACE_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face recognition not available")

    token_data = decode_qr_token(payload.qr_token)
    if not token_data or token_data.get("type") != QR_TYPE:
        raise HTTPException(status_code=400, detail="Invalid session token")
    if not await is_token_active(redis, payload.qr_token):
        raise HTTPException(status_code=400, detail="Session token expired")
    session = await get_session(redis, token_data["session_id"])
    if not session or not session.get("is_active"):
        raise HTTPException(status_code=400, detail="No active attendance session")

    result = await db.execute(select(User).where(User.id == payload.user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    images = []
    for b64 in payload.face_images:
        try:
            raw = b64.split(",")[1] if "," in b64 else b64
            pil = Image.open(io.BytesIO(base64.b64decode(raw))).convert("RGB")
            images.append(np.array(pil))
        except Exception:
            pass

    if not images:
        raise HTTPException(status_code=400, detail="Could not decode any image")

    embeddings = encode_face_multi(images)
    if not embeddings:
        raise HTTPException(
            status_code=400,
            detail="No face detected in any of the captured images. Please try again.",
        )

    user.face_encoding = embeddings_to_json(embeddings)
    user.is_face_enrolled = True
    await db.flush()

    logger.info(
        "face_enrolled_kiosk_guided",
        user_id=str(user.id),
        employee_id=user.employee_id,
        angles=len(embeddings),
    )
    return {
        "message": f"Face ID set up for {user.full_name} ({len(embeddings)} angle(s) captured)",
        "angles": len(embeddings),
    }


class FaceCheckinRequest(BaseModel):
    qr_token: str = Field(..., min_length=10)
    face_image: str  # base64 JPEG
    work_report: Optional[str] = Field(None, max_length=2000)


@router.post("/face", status_code=200)
@limiter.limit("60/minute")
async def face_check_in(
    request: Request,
    payload: FaceCheckinRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Kiosk face check-in: capture a frame, match against enrolled faces,
    and run the same check-in/out logic as a QR scan.
    Returns {matched: false} when no face is recognised (not an error).
    """
    if not INSIGHTFACE_AVAILABLE:
        raise HTTPException(status_code=503, detail="Face recognition not available")

    # ── 1. Validate QR token (proves request comes from a live kiosk session) ──
    qr_token = payload.qr_token
    token_data = decode_qr_token(qr_token)
    if not token_data or token_data.get("type") != QR_TYPE:
        raise HTTPException(status_code=400, detail="Invalid or expired QR code")

    if not await is_token_active(redis, qr_token):
        raise HTTPException(status_code=400, detail="QR code has expired")

    session_id = token_data["session_id"]
    location_id = token_data["location_id"]
    shift = token_data.get("shift")

    session = await get_session(redis, session_id)
    if not session or not session.get("is_active"):
        raise HTTPException(status_code=400, detail="Attendance session is closed")

    # ── 2. Decode and encode incoming face ────────────────────────────────────
    try:
        image_data = payload.face_image
        if "," in image_data:
            image_data = image_data.split(",")[1]
        image_bytes = base64.b64decode(image_data)
        pil_image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        incoming_array = np.array(pil_image)
        incoming_emb, face_count = encode_face(incoming_array)
    except Exception as e:
        logger.warning("face_scan_decode_failed", error=str(e))
        return {"matched": False}

    if incoming_emb is None:
        return {"matched": False}

    # ── 3. Load all enrolled active employees ─────────────────────────────────
    enrolled_result = await db.execute(
        select(User).where(
            User.is_face_enrolled == True,  # noqa: E712
            User.is_active == True,         # noqa: E712
            User.face_encoding != None,     # noqa: E711
        )
    )
    enrolled_users = enrolled_result.scalars().all()

    if not enrolled_users:
        return {"matched": False}

    # ── 4. Match against all enrolled embeddings ──────────────────────────────
    candidates = []
    for emp in enrolled_users:
        embs = json_to_embeddings(emp.face_encoding)
        if embs:
            candidates.append((emp, embs))

    matched_user, score = find_best_match(incoming_emb, candidates)
    if matched_user is None:
        return {"matched": False}

    logger.info("face_match_found", employee_id=matched_user.employee_id, score=round(score, 3))

    # ── 5. Check-in / Check-out logic (mirrors normal scan) ──────────────────
    employee = matched_user
    now = datetime.now(timezone.utc)

    existing = await db.execute(
        select(Attendance)
        .where(
            Attendance.employee_id == employee.id,
            Attendance.session_id == session_id,
        )
        .limit(1)
    )
    attendance = existing.scalar_one_or_none()

    if not attendance:
        cutoff = get_business_day_start(now)
        night_cutoff = get_night_shift_lookback_start(now)
        recent_result = await db.execute(
            select(Attendance)
            .where(
                Attendance.employee_id == employee.id,
                Attendance.check_status == CheckStatus.CHECKED_IN,
                or_(
                    Attendance.checked_in_at >= cutoff,
                    and_(Attendance.shift == "night", Attendance.checked_in_at >= night_cutoff),
                ),
            )
            .order_by(Attendance.checked_in_at.desc())
            .limit(1)
        )
        attendance = recent_result.scalar_one_or_none()

    if not attendance:
        WAT = timezone(timedelta(hours=1))
        now_wat = now.astimezone(WAT)
        _late_thresholds = {"morning": (8, 15), "afternoon": (15, 15), "night": (22, 15)}
        _th = _late_thresholds.get(shift or "morning")
        _face_status = AttendanceStatus.LATE if (_th and (now_wat.hour, now_wat.minute) > _th) else AttendanceStatus.PRESENT
        attendance = Attendance(
            employee_id=employee.id,
            session_id=session_id,
            location_id=location_id,
            status=_face_status,
            check_status=CheckStatus.CHECKED_IN,
            shift=shift,
            token_used="face-recognition",
        )
        db.add(attendance)
        try:
            await db.flush()
            await db.refresh(attendance)
            action = "checked_in"
        except IntegrityError:
            # Another concurrent request already created this check-in
            # (e.g. a double scan) — treat as already checked in instead
            # of a hard 500 error.
            await db.rollback()
            retry = await db.execute(
                select(Attendance)
                .where(Attendance.employee_id == employee.id, Attendance.session_id == session_id)
                .limit(1)
            )
            attendance = retry.scalar_one_or_none()
            if attendance is None:
                raise
            action = "checked_in"

    elif attendance.check_status == CheckStatus.CHECKED_IN:
        hours = round((now - attendance.checked_in_at).total_seconds() / 3600, 2)
        attendance.checked_out_at = now
        attendance.hours_clocked = hours
        if payload.work_report:
            attendance.work_report = payload.work_report.strip()
        attendance.check_status = CheckStatus.CHECKED_OUT
        await db.flush()
        action = "checked_out"

    else:
        # Already fully checked out — acknowledge silently so the kiosk doesn't alarm
        return {
            "matched": True,
            "already_done": True,
            "employee": employee.full_name,
            "action": "already_checked_out",
        }

    # ── 6. Broadcast via WebSocket ────────────────────────────────────────────
    await publish_checkin_event(
        redis=redis,
        session_id=session_id,
        event={
            "employee": employee.full_name,
            "employee_id": employee.employee_id,
            "user_id": str(employee.id),
            "session_id": session_id,
            "status": attendance.status,
            "action": action,
            "checked_in_at": attendance.checked_in_at.isoformat(),
            "checked_out_at": attendance.checked_out_at.isoformat() if attendance.checked_out_at else None,
            "work_report": attendance.work_report,
            "needs_enrollment": False,
        },
    )

    logger.info("face_checkin_success", employee_id=employee.employee_id, action=action)

    return {
        "matched": True,
        "action": action,
        "employee": employee.full_name,
        "employee_id": employee.employee_id,
        "user_id": str(employee.id),
        "session": session["name"],
        "status": attendance.status,
        "checked_in_at": attendance.checked_in_at.isoformat(),
        "checked_out_at": attendance.checked_out_at.isoformat() if attendance.checked_out_at else None,
        "hours_clocked": attendance.hours_clocked,
    }


class IDCardCheckinRequest(BaseModel):
    id_card_token: str = Field(..., min_length=10)  # full QR content: "ratel:{token}"
    qr_token: str = Field(..., min_length=10)        # kiosk session token


@router.post("/id-card", status_code=200)
@limiter.limit("60/minute")
async def id_card_check_in(
    request: Request,
    payload: IDCardCheckinRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Kiosk ID-card check-in: scan the QR code printed on an employee's ID card.
    Uses the current session qr_token as proof the request comes from a live kiosk.
    No work report required (same as face check-in).
    """
    token_data = decode_qr_token(payload.qr_token)
    if not token_data or token_data.get("type") != QR_TYPE:
        raise HTTPException(status_code=400, detail="Invalid session token")
    if not await is_token_active(redis, payload.qr_token):
        raise HTTPException(status_code=400, detail="Session token expired")

    session_id = token_data["session_id"]
    location_id = token_data["location_id"]
    shift = token_data.get("shift")

    session = await get_session(redis, session_id)
    if not session or not session.get("is_active"):
        raise HTTPException(status_code=400, detail="Attendance session is closed")

    # Strip "ratel:" or "RATEL:" prefix and normalise to lowercase for DB lookup
    raw_token = payload.id_card_token
    if raw_token.upper().startswith("RATEL:"):
        raw_token = raw_token[6:].lower()

    result = await db.execute(
        select(User).where(
            User.id_card_token == raw_token,
            User.is_active == True,  # noqa: E712
        )
    )
    employee = result.scalar_one_or_none()
    if not employee:
        return {"matched": False, "reason": "id_card_not_recognized"}

    now = datetime.now(timezone.utc)

    existing = await db.execute(
        select(Attendance)
        .where(
            Attendance.employee_id == employee.id,
            Attendance.session_id == session_id,
        )
        .limit(1)
    )
    attendance = existing.scalar_one_or_none()

    if not attendance:
        cutoff = get_business_day_start(now)
        night_cutoff = get_night_shift_lookback_start(now)
        recent_result = await db.execute(
            select(Attendance)
            .where(
                Attendance.employee_id == employee.id,
                Attendance.check_status == CheckStatus.CHECKED_IN,
                or_(
                    Attendance.checked_in_at >= cutoff,
                    and_(Attendance.shift == "night", Attendance.checked_in_at >= night_cutoff),
                ),
            )
            .order_by(Attendance.checked_in_at.desc())
            .limit(1)
        )
        attendance = recent_result.scalar_one_or_none()

    if not attendance:
        WAT = timezone(timedelta(hours=1))
        now_wat = now.astimezone(WAT)
        _late_thresholds = {"morning": (8, 15), "afternoon": (15, 15), "night": (22, 15)}
        _th = _late_thresholds.get(shift or "morning")
        _id_status = AttendanceStatus.LATE if (_th and (now_wat.hour, now_wat.minute) > _th) else AttendanceStatus.PRESENT
        attendance = Attendance(
            employee_id=employee.id,
            session_id=session_id,
            location_id=location_id,
            status=_id_status,
            check_status=CheckStatus.CHECKED_IN,
            shift=shift,
            token_used="id-card",
        )
        db.add(attendance)
        try:
            await db.flush()
            await db.refresh(attendance)
            action = "checked_in"
        except IntegrityError:
            await db.rollback()
            retry = await db.execute(
                select(Attendance)
                .where(Attendance.employee_id == employee.id, Attendance.session_id == session_id)
                .limit(1)
            )
            attendance = retry.scalar_one_or_none()
            if attendance is None:
                raise
            action = "checked_in"

    elif attendance.check_status == CheckStatus.CHECKED_IN:
        hours = round((now - attendance.checked_in_at).total_seconds() / 3600, 2)
        attendance.checked_out_at = now
        attendance.hours_clocked = hours
        attendance.check_status = CheckStatus.CHECKED_OUT
        await db.flush()
        action = "checked_out"

    else:
        return {
            "matched": True,
            "already_done": True,
            "employee": employee.full_name,
            "action": "already_checked_out",
        }

    await publish_checkin_event(
        redis=redis,
        session_id=session_id,
        event={
            "employee": employee.full_name,
            "employee_id": employee.employee_id,
            "user_id": str(employee.id),
            "session_id": session_id,
            "status": attendance.status,
            "action": action,
            "checked_in_at": attendance.checked_in_at.isoformat(),
            "checked_out_at": attendance.checked_out_at.isoformat() if attendance.checked_out_at else None,
            "needs_enrollment": False,
        },
    )

    logger.info("id_card_checkin", employee_id=employee.employee_id, action=action)

    return {
        "matched": True,
        "action": action,
        "employee": employee.full_name,
        "employee_id": employee.employee_id,
        "user_id": str(employee.id),
        "session": session["name"],
        "status": attendance.status,
        "checked_in_at": attendance.checked_in_at.isoformat(),
        "checked_out_at": attendance.checked_out_at.isoformat() if attendance.checked_out_at else None,
        "hours_clocked": attendance.hours_clocked,
    }


@router.get("/resolve-fingerprint")
@limiter.limit("100/minute")
async def resolve_fingerprint(
    request: Request,
    fingerprint: str = Query(..., min_length=5),
    db: AsyncSession = Depends(get_db),
):
    """
    Try to resolve an employee name from a browser fingerprint.
    Used for 'consistency' when moving between App and Safari.
    """
    # Look for a device binding with this fingerprint
    # We take the most recent one if multiple exist (though ideally they shouldn't)
    result = await db.execute(
        select(DeviceBinding)
        .where(DeviceBinding.fingerprint == fingerprint)
        .order_by(DeviceBinding.last_seen_at.desc())
        .limit(1)
    )
    binding = result.scalar_one_or_none()
    
    if not binding:
        return {"found": False}
        
    # Get employee details
    emp_result = await db.execute(
        select(User).where(User.id == binding.employee_id)
    )
    employee = emp_result.scalar_one_or_none()
    
    if not employee or not employee.is_active:
        return {"found": False}
        
    return {
        "found": True,
        "full_name": employee.full_name,
        "employee_id": employee.employee_id,
    }


@router.post("/", status_code=201)
@limiter.limit("100/minute")
async def check_in_or_out(
    request: Request,
    payload: CheckInRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    device_token: Optional[str] = Cookie(default=None, alias=DEVICE_COOKIE_NAME),
    authorization: Optional[str] = Header(default=None),
):
    """
    Smart check-in / check-out endpoint.
    - First scan in session → CHECK IN
    - Second scan in session → CHECK OUT
    - Device binding: cookie identifies employee after first scan
    """
    try:
        # ── 1. Decode and validate QR token ──────────────────────────────────
        # First, extract token from URL if Android app sent a full URL
        qr_token = payload.qr_token
        if "token=" in qr_token:
            try:
                qr_token = qr_token.split("token=")[-1].split("&")[0]
            except Exception:
                pass

        scanned_at_override = None
        token_data = decode_qr_token(qr_token)

        if not token_data and payload.scan_ticket:
            ticket_data = decode_scan_ticket(payload.scan_ticket)
            if ticket_data:
                token_data = ticket_data
                if ticket_data.get("scanned_at"):
                    try:
                        scanned_at_override = datetime.fromisoformat(ticket_data["scanned_at"])
                    except Exception:
                        pass

        if not token_data or token_data.get("type") not in (QR_TYPE, "scan_ticket"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired QR code. Please scan the latest code.",
            )

        session_id = token_data["session_id"]
        location_id = token_data["location_id"]
        shift = token_data.get("shift")

        # ── 2. Verify token is active in Redis ───────────────────────────────
        # Skip redis active check if validated via signed scan ticket issued during scan
        if not scanned_at_override and not await is_token_active(redis, qr_token):
            # Redis key missing or expired — scan_ticket can still save the request
            # (covers Redis restarts, TTL race conditions, and tokens that expired
            # between the JWT max_age and the Redis TTL)
            if payload.scan_ticket:
                ticket_data = decode_scan_ticket(payload.scan_ticket)
                if ticket_data:
                    token_data = ticket_data
                    if ticket_data.get("scanned_at"):
                        try:
                            scanned_at_override = datetime.fromisoformat(ticket_data["scanned_at"])
                        except Exception:
                            pass

            if not scanned_at_override:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="QR code has expired. Please scan the latest code.",
                )

        # ── 3. Verify session is open ────────────────────────────────────────
        session = await get_session(redis, session_id)
        if not session or not session.get("is_active"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Attendance session is closed.",
            )

        # ── 4. Resolve employee via JWT (mobile app) or device binding / employee_id (kiosk) ──
        # If a valid JWT is supplied, extract the employee from it and ignore the client-supplied
        # employee_id — prevents a mobile-app user from checking in as someone else (pentest F-016).
        jwt_employee_id: Optional[str] = None
        if authorization and authorization.startswith("Bearer "):
            from app.core.security import decode_access_token
            token_payload = decode_access_token(authorization[7:])
            if token_payload and token_payload.get("sub"):
                jwt_result = await db.execute(select(User).where(User.id == token_payload["sub"]))
                jwt_user = jwt_result.scalar_one_or_none()
                if jwt_user and jwt_user.is_active:
                    jwt_employee_id = jwt_user.employee_id

        employee = await _resolve_employee(
            db=db,
            device_token=device_token,
            employee_id=jwt_employee_id if jwt_employee_id else payload.employee_id,
        )

        if not employee:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Employee not found. Please enter your Employee ID.",
            )

        # ── 5. Device binding — bind or verify ───────────────────────────────
        new_device_token = await _handle_device_binding(
            db=db,
            employee=employee,
            device_token=device_token,
            fingerprint=payload.fingerprint,
            authenticated=bool(jwt_employee_id),
        )

        # ── 6. Check existing attendance record for this session ──────────────
        existing = await db.execute(
            select(Attendance)
            .where(
                Attendance.employee_id == employee.id,
                Attendance.session_id == session_id,
            )
            .limit(1)
        )
        attendance = existing.scalar_one_or_none()

        # ── 6b. Cross-Session Checkout Support ────────────────────────────────
        # If no record in current session, look for an active "In" record from
        # earlier in the SAME business day (rolls over at 06:00 WAT). Bounding
        # by business day — not a flat time window — means a forgotten checkout
        # from a previous day is never mistaken for today's check-in; once the
        # rollover passes, a fresh check-in is created instead.
        if not attendance:
            cutoff = get_business_day_start()
            night_cutoff = get_night_shift_lookback_start()

            recent_in = await db.execute(
                select(Attendance)
                .where(
                    Attendance.employee_id == employee.id,
                    Attendance.check_status == CheckStatus.CHECKED_IN,
                    or_(
                        Attendance.checked_in_at >= cutoff,
                        and_(Attendance.shift == "night", Attendance.checked_in_at >= night_cutoff),
                    ),
                )
                .order_by(Attendance.checked_in_at.desc())
                .limit(1)
            )
            attendance = recent_in.scalar_one_or_none()
            
            if attendance:
                logger.info("cross_session_checkout_detected", 
                            employee_id=employee.employee_id,
                            old_session_id=attendance.session_id,
                            new_session_id=session_id)

        # Use current time
        now = datetime.now(timezone.utc)

        if not attendance:
            # ── 7a. No record → CHECK IN ──────────────────────────────────────
            # Determine lateness based on shift and WAT check-in time.
            WAT = timezone(timedelta(hours=1))
            now_wat = now.astimezone(WAT)
            _late_thresholds = {
                "morning":   (8, 15),   # 08:15 WAT
                "afternoon": (15, 15),  # 15:15 WAT
                "night":     (22, 15),  # 22:15 WAT
            }
            _th = _late_thresholds.get(shift or "morning")
            if _th and (now_wat.hour, now_wat.minute) > _th:
                attendance_status = AttendanceStatus.LATE
            else:
                attendance_status = AttendanceStatus.PRESENT

            attendance = Attendance(
                employee_id=employee.id,
                session_id=session_id,
                location_id=location_id,
                status=attendance_status,
                check_status=CheckStatus.CHECKED_IN,
                shift=shift,
                token_used=qr_token[:64],
            )
            db.add(attendance)
            try:
                await db.flush()
                await db.refresh(attendance)
            except IntegrityError:
                # Another concurrent request (e.g. a double-tap) already
                # created this check-in — fall back to it instead of a 500.
                await db.rollback()
                retry = await db.execute(
                    select(Attendance)
                    .where(Attendance.employee_id == employee.id, Attendance.session_id == session_id)
                    .limit(1)
                )
                attendance = retry.scalar_one_or_none()
                if attendance is None:
                    raise

            # Cache check-in in Redis
            dedup_key = CHECKIN_DEDUP_KEY.format(
                session_id=session_id, employee_id=str(employee.id)
            )
            await redis.setex(dedup_key, 60 * 60 * 8, "checked_in")

            action = "checked_in"
            message = f"Welcome, {employee.full_name}! You are checked in."

            logger.info("checkin_success", employee_id=employee.employee_id,
                        session_id=session_id, status=attendance_status)

        elif attendance.check_status == CheckStatus.CHECKED_IN:
            # ── 7b. Already checked in → CHECK OUT ───────────────────────────
            if not attendance.work_report or not attendance.work_report.strip():
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="REPORT_REQUIRED",
                )
            checkout_time = scanned_at_override or now
            hours = max(round((checkout_time - attendance.checked_in_at).total_seconds() / 3600, 2), 0.0)
            attendance.checked_out_at = checkout_time
            attendance.hours_clocked = hours
            attendance.check_status = CheckStatus.CHECKED_OUT
            await db.flush()

            # Update Redis
            dedup_key = CHECKIN_DEDUP_KEY.format(
                session_id=session_id, employee_id=str(employee.id)
            )
            await redis.setex(dedup_key, 60 * 60 * 8, "checked_out")

            action = "checked_out"
            message = f"Goodbye, {employee.full_name}! Hours clocked: {hours}h"

            logger.info("checkout_success", employee_id=employee.employee_id,
                        session_id=session_id, hours=hours)

        else:
            # ── 7c. Already checked out → BLOCK ──────────────────────────────
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="You have already checked in and out for this session.",
            )

        # ── 8. Publish WebSocket event ────────────────────────────────────────
        await publish_checkin_event(
            redis=redis,
            session_id=session_id,
            event={
                "employee": employee.full_name,
                "employee_id": employee.employee_id,
                "user_id": str(employee.id),
                "session_id": session_id,
                "status": attendance.status,
                "action": action,
                "checked_in_at": attendance.checked_in_at.isoformat(),
                "checked_out_at": attendance.checked_out_at.isoformat()
                if attendance.checked_out_at else None,
                "work_report": attendance.work_report,
                "needs_enrollment": not employee.is_face_enrolled,
            },
        )

        # ── 9. Set device cookie ──────────────────────────────────────────────
        if new_device_token:
            response.set_cookie(
                key=DEVICE_COOKIE_NAME,
                value=new_device_token,
                max_age=COOKIE_MAX_AGE,
                httponly=True,
                secure=not settings.DEBUG,
                samesite="none" if not settings.DEBUG else "lax",
                domain=None,  # Let browser handle domain scoping
                path="/",
            )

        return {
            "action": action,
            "message": message,
            "employee": employee.full_name,
            "employee_id": employee.employee_id,
            "session": session["name"],
            "status": attendance.status,
            "checked_in_at": attendance.checked_in_at,
            "checked_out_at": attendance.checked_out_at,
            "hours_clocked": attendance.hours_clocked,
            "work_report": attendance.work_report,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("checkin_error", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal Server Error"
        )


@router.get("/session/{session_id}")
@limiter.limit("100/minute")
async def get_session_attendance(
    request: Request,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    authorization: Optional[str] = Header(default=None),
):
    # The kiosk wall display calls this without a login, so anonymous callers get only what the
    # live feed shows; hours, check-out times and work reports need an admin token (pentest F-017).
    is_admin = False
    if authorization and authorization.startswith("Bearer "):
        from app.core.security import decode_access_token
        token_payload = decode_access_token(authorization[7:])
        if token_payload and token_payload.get("sub"):
            caller_result = await db.execute(select(User).where(User.id == token_payload["sub"]))
            caller = caller_result.scalar_one_or_none()
            is_admin = bool(caller and caller.is_active and caller.role == UserRole.ADMIN)

    try:
        result = await db.execute(
            select(Attendance).where(Attendance.session_id == session_id)
        )
        records = result.scalars().all()

        def row(r):
            data = {
                "employee": r.employee.full_name if r.employee else "Unknown",
                "employee_id": r.employee.employee_id if r.employee else "Unknown",
                "status": r.status,
                "check_status": r.check_status,
                "checked_in_at": r.checked_in_at,
            }
            if is_admin:
                data.update({
                    "checked_out_at": r.checked_out_at,
                    "hours_clocked": r.hours_clocked,
                    "shift": r.shift,
                    "work_report": r.work_report,
                })
            return data

        return {
            "session_id": session_id,
            "total": len(records),
            "records": [row(r) for r in records],
        }
    except Exception as e:
        logger.error("get_session_attendance_failed", session_id=session_id, error=str(e))
        raise HTTPException(status_code=500, detail="Internal Server Error")


class ManualCheckinRequest(BaseModel):
    employee_id: str = Field(..., min_length=1)
    session_id: str = Field(..., min_length=5)


@router.post("/manual", status_code=201)
@limiter.limit("100/minute")
async def manual_checkin(
    request: Request,
    payload: ManualCheckinRequest,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
    admin: User = Depends(require_admin),
):
    """
    Admin manually clocks an employee in or out for a session.
    Used when an employee has no device to scan the QR code.
    Follows the same check-in / check-out logic as a normal scan.
    """
    result = await db.execute(
        select(User).where(
            User.employee_id == payload.employee_id,
            User.is_active == True,  # noqa: E712
        )
    )
    employee = result.scalar_one_or_none()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    session = await get_session(redis, payload.session_id)
    if not session or not session.get("is_active"):
        raise HTTPException(status_code=400, detail="Session is not active")

    now = datetime.now(timezone.utc)

    # Check current session first
    existing = await db.execute(
        select(Attendance)
        .where(
            Attendance.employee_id == employee.id,
            Attendance.session_id == payload.session_id,
        )
        .limit(1)
    )
    attendance = existing.scalar_one_or_none()

    # Cross-session checkout (same business day only, see get_business_day_start)
    if not attendance:
        cutoff = get_business_day_start(now)
        night_cutoff = get_night_shift_lookback_start(now)
        recent_result = await db.execute(
            select(Attendance)
            .where(
                Attendance.employee_id == employee.id,
                Attendance.check_status == CheckStatus.CHECKED_IN,
                or_(
                    Attendance.checked_in_at >= cutoff,
                    and_(Attendance.shift == "night", Attendance.checked_in_at >= night_cutoff),
                ),
            )
            .order_by(Attendance.checked_in_at.desc())
            .limit(1)
        )
        attendance = recent_result.scalar_one_or_none()

    if not attendance:
        attendance = Attendance(
            employee_id=employee.id,
            session_id=payload.session_id,
            location_id=session.get("location_id", "ratel-hq"),
            status=AttendanceStatus.PRESENT,
            check_status=CheckStatus.CHECKED_IN,
            token_used="manual-admin",
        )
        db.add(attendance)
        try:
            await db.flush()
            await db.refresh(attendance)
        except IntegrityError:
            await db.rollback()
            retry = await db.execute(
                select(Attendance)
                .where(Attendance.employee_id == employee.id, Attendance.session_id == payload.session_id)
                .limit(1)
            )
            attendance = retry.scalar_one_or_none()
            if attendance is None:
                raise
        action = "checked_in"

    elif attendance.check_status == CheckStatus.CHECKED_IN:
        hours = round((now - attendance.checked_in_at).total_seconds() / 3600, 2)
        attendance.checked_out_at = now
        attendance.hours_clocked = hours
        attendance.check_status = CheckStatus.CHECKED_OUT
        await db.flush()
        action = "checked_out"

    else:
        raise HTTPException(
            status_code=409,
            detail=f"{employee.full_name} has already checked in and out for this session",
        )

    await publish_checkin_event(
        redis=redis,
        session_id=payload.session_id,
        event={
            "employee": employee.full_name,
            "employee_id": employee.employee_id,
            "user_id": str(employee.id),
            "session_id": payload.session_id,
            "status": attendance.status,
            "action": action,
            "checked_in_at": attendance.checked_in_at.isoformat(),
            "checked_out_at": attendance.checked_out_at.isoformat() if attendance.checked_out_at else None,
            "needs_enrollment": not employee.is_face_enrolled,
        },
    )

    logger.info("manual_checkin", employee_id=employee.employee_id, action=action, admin=str(admin.id))
    return {
        "action": action,
        "employee": employee.full_name,
        "employee_id": employee.employee_id,
        "checked_in_at": attendance.checked_in_at,
        "checked_out_at": attendance.checked_out_at,
        "hours_clocked": attendance.hours_clocked,
    }


@router.get("/status")
@limiter.limit("300/minute")
async def get_employee_status(
    request: Request,
    employee_id: str = Query(..., min_length=1),
    session_id: str = Query(..., min_length=5),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns the current attendance status for an employee in the given session.
    Called client-side when an employee types their ID, so the button label can
    show the correct action (Clock In vs Clock Out) before they submit.
    """
    employee_id = employee_id.strip().upper().replace(" ", "-")
    result = await db.execute(
        select(User).where(
            User.employee_id == employee_id,
            User.is_active == True,  # noqa: E712
        )
    )
    employee = result.scalar_one_or_none()

    if not employee:
        return {"check_status": "none", "employee": None, "found": False}

    # Check current session first
    att_result = await db.execute(
        select(Attendance)
        .where(
            Attendance.employee_id == employee.id,
            Attendance.session_id == session_id,
        )
        .limit(1)
    )
    attendance = att_result.scalar_one_or_none()

    if attendance:
        return {
            "check_status": attendance.check_status.value,
            "employee": employee.full_name,
            "user_id": str(employee.id),
            "is_face_enrolled": employee.is_face_enrolled,
            "found": True,
        }

    # Cross-session check (same business day only, matching the check-in logic)
    cutoff = get_business_day_start()
    night_cutoff = get_night_shift_lookback_start()
    recent_result = await db.execute(
        select(Attendance)
        .where(
            Attendance.employee_id == employee.id,
            Attendance.check_status == CheckStatus.CHECKED_IN,
            or_(
                Attendance.checked_in_at >= cutoff,
                and_(Attendance.shift == "night", Attendance.checked_in_at >= night_cutoff),
            ),
        )
        .order_by(Attendance.checked_in_at.desc())
        .limit(1)
    )
    recent = recent_result.scalar_one_or_none()

    return {
        "check_status": "checked_in" if recent else "none",
        "employee": employee.full_name,
        "user_id": str(employee.id),
        "is_face_enrolled": employee.is_face_enrolled,
        "found": True,
    }


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _resolve_employee(
    db: AsyncSession,
    device_token: Optional[str],
    employee_id: Optional[str],
) -> Optional[User]:
    """
    Resolve employee from employee_id first (priority), then fall back to device cookie.
    """
    # First prioritize employee_id if provided (override device)
    if employee_id:
        # Normalize: "EMP 009" → "EMP-009"
        employee_id = employee_id.strip().upper().replace(" ", "-")
        result = await db.execute(
            select(User).where(
                User.employee_id == employee_id,
                User.is_active == True,  # noqa: E712
            )
        )
        return result.scalar_one_or_none()

    # Fall back to device cookie only if no employee_id
    if device_token:
        result = await db.execute(
            select(DeviceBinding).where(
                DeviceBinding.device_token == device_token
            )
        )
        binding = result.scalar_one_or_none()
        if binding:
            binding.last_seen_at = datetime.now(timezone.utc)
            emp_result = await db.execute(
                select(User).where(
                    User.id == binding.employee_id,
                    User.is_active == True,  # noqa: E712
                )
            )
            return emp_result.scalar_one_or_none()

    return None


async def _handle_device_binding(
    db: AsyncSession,
    employee: User,
    device_token: Optional[str],
    fingerprint: Optional[str],
    authenticated: bool = False,
) -> Optional[str]:
    """
    Bind device to employee on first scan. A bound device only ever checks in its own employee,
    and an employee already bound elsewhere can't be claimed by another phone by typing their ID
    (buddy punching, pentest F-018) — both need an admin device reset. A JWT login proves identity,
    so it may bind a new device.
    Returns new device token if binding created, None if already bound.
    """
    if device_token:
        result = await db.execute(
            select(DeviceBinding).where(
                DeviceBinding.device_token == device_token
            )
        )
        binding = result.scalar_one_or_none()

        if binding and binding.employee_id != employee.id:
            logger.warning(
                "device_binding_mismatch",
                device_token=device_token,
                bound_to=str(binding.employee_id),
                attempted_by=str(employee.id),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This device is registered to a different employee. Ask an admin to reset it.",
            )
        if binding:
            binding.last_seen_at = datetime.now(timezone.utc)
            if fingerprint:
                binding.fingerprint = fingerprint
            return None  # Already bound correctly
        logger.info(
            "device_binding_missing_rebinding",
            employee_id=employee.employee_id,
            device_token=device_token,
        )

    if not authenticated:
        other = await db.execute(
            select(DeviceBinding).where(DeviceBinding.employee_id == employee.id).limit(1)
        )
        if other.scalar_one_or_none():
            logger.warning("device_bind_refused_employee_bound_elsewhere", employee_id=employee.employee_id)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This Employee ID is already registered to another device. Ask an admin to reset it.",
            )

    # No cookie — create new binding
    new_token = str(uuid.uuid4())
    binding = DeviceBinding(
        employee_id=employee.id,
        device_token=new_token,
        fingerprint=fingerprint,
    )
    db.add(binding)
    await db.flush()

    logger.info("device_bound", employee_id=employee.employee_id,
                device_token=new_token)
    return new_token
