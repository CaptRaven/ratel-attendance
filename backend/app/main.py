from contextlib import asynccontextmanager
from fastapi import FastAPI, Response, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from redis.asyncio import Redis
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from app.config import get_settings
from app.core.logging import setup_logging, logger
from fastapi.templating import Jinja2Templates  
from app.api.v1 import auth, employees, sessions, checkin, websocket, mobile, reports, department, analytics, jobs, staff, academy, media, overtime
from app.database import get_db
from app.redis_client import get_redis

settings = get_settings()

def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"

limiter = Limiter(key_func=get_client_ip)


import asyncio
import os
from app.seed_jobs import seed_jobs
from app.seed_academy import seed_academy
from app.seed_media import seed_media
from app.core.auto_session import auto_session_loop

@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    os.makedirs("app/static/uploads/resumes", exist_ok=True)
    os.makedirs("app/static/uploads/referees", exist_ok=True)
    os.makedirs("app/static/uploads/avatars", exist_ok=True)
    os.makedirs("app/static/uploads/media", exist_ok=True)
    try:
        await seed_jobs()
    except Exception as e:
        logger.warning("auto_seed_jobs_failed", error=str(e))
    try:
        await seed_academy()
    except Exception as e:
        logger.warning("auto_seed_academy_failed", error=str(e))
    try:
        await seed_media()
    except Exception as e:
        logger.warning("auto_seed_media_failed", error=str(e))

    asyncio.create_task(auto_session_loop())
    logger.info("startup", app=settings.APP_NAME, env=settings.ENVIRONMENT)
    yield
    logger.info("shutdown", app=settings.APP_NAME)




app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    docs_url="/docs" if settings.DEBUG else None,
    lifespan=lifespan,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

@app.get("/.well-known/apple-app-site-association")
async def get_apple_association():
    with open("app/static/.well-known/apple-app-site-association", "r") as f:
        content = f.read()
    return Response(content=content, media_type="application/json")

@app.get("/.well-known/assetlinks.json")
async def get_android_association():
    with open("app/static/.well-known/assetlinks.json", "r") as f:
        content = f.read()
    return Response(content=content, media_type="application/json")

@app.get("/manifest.json")
async def get_manifest():
    with open("app/static/manifest.json", "r") as f:
        content = f.read()
    return Response(content=content, media_type="application/json")

@app.get("/static/manifest.json")
async def get_static_manifest():
    with open("app/static/manifest.json", "r") as f:
        content = f.read()
    return Response(content=content, media_type="application/json")

@app.middleware("http")
async def force_download_uploads(request, call_next):
    # Uploaded files are applicant-controlled; never let a browser render them inline (pentest F-019).
    response = await call_next(request)
    if request.url.path.startswith("/static/uploads/"):
        response.headers["Content-Disposition"] = "attachment"
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response

app.mount("/static", StaticFiles(directory="app/static"), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://attendance.ratelplus.net.ng",
        "https://www.attendance.ratelplus.net.ng",
        "https://portal.ratelplus.net.ng",
        "https://www.portal.ratelplus.net.ng",
        "https://ratelplus.net.ng",
        "https://www.ratelplus.net.ng",
        "http://localhost:3000",
        "http://localhost:3001",
        "http://localhost:1420",
        "http://localhost:8000",
        "tauri://localhost",
    ],
    allow_origin_regex=r"https://.*\.ratelplus\.net\.ng",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(auth.router, prefix="/api/v1")
app.include_router(employees.router, prefix="/api/v1")
app.include_router(sessions.router, prefix="/api/v1")
app.include_router(checkin.router, prefix="/api/v1")
app.include_router(websocket.router)
app.include_router(mobile.router)
app.include_router(reports.router, prefix="/api/v1")
app.include_router(department.router, prefix="/api/v1")
app.include_router(analytics.router, prefix="/api/v1")
app.include_router(jobs.router, prefix="/api/v1")
app.include_router(academy.router, prefix="/api/v1")
app.include_router(media.router, prefix="/api/v1")
app.include_router(staff.router)
app.include_router(overtime.router)


async def check_database_health(db: AsyncSession) -> bool:
    try:
        await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False

async def check_redis_health(redis: Redis) -> bool:
    try:
        await redis.ping()
        return True
    except Exception:
        return False

@app.get("/health")
async def health(
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    db_status = await check_database_health(db)
    redis_status = await check_redis_health(redis)
    overall_status = "ok" if db_status and redis_status else "degraded"
    return {
        "status": overall_status,
        "version": settings.APP_VERSION,
        "checks": {
            "database": "ok" if db_status else "error",
            "redis": "ok" if redis_status else "error",
        }
    }

@app.get("/kiosk/sw.js")
async def kiosk_service_worker():
    with open("app/static/sw.js", "r") as f:
        content = f.read()
    return Response(content=content, media_type="application/javascript")

@app.get("/api/v1/health")
async def health_v1(
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    db_status = await check_database_health(db)
    redis_status = await check_redis_health(redis)
    overall_status = "ok" if db_status and redis_status else "degraded"
    return {
        "status": overall_status,
        "version": settings.APP_VERSION,
        "checks": {
            "database": "ok" if db_status else "error",
            "redis": "ok" if redis_status else "error",
        }
    }
