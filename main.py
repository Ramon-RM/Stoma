"""
main.py
-------
FastAPI application entry point.
All routers are registered here. Middleware is applied here.
Run locally:  uvicorn main:app --reload --port 8000
"""

import os
import sys

sys.path.append(os.path.dirname(os.path.abspath(__file__)))


from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from config.settings import settings
from config.database import health_check
from routes import auth, product_finder
from logs.logger import get_logger

logger = get_logger(__name__)

app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    docs_url="/docs" if not settings.is_production else None,   # hide Swagger in prod
    redoc_url=None,
)

# ── CORS ───────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ────────────────────────────────────────────────────────────────
app.include_router(auth.router)
app.include_router(product_finder.router)
# Add more routers here as features are built:
# app.include_router(competitor.router)
# app.include_router(margin.router)
# app.include_router(billing.router)


# ── Health check ───────────────────────────────────────────────────────────
@app.get("/health", tags=["system"])
def health():
    """
    Used by Railway/Render to check the app is alive.
    Also verifies Supabase connectivity.
    """
    db_status = health_check()
    return {
        "status":  "ok",
        "version": settings.APP_VERSION,
        "env":     settings.ENVIRONMENT,
        **db_status,
    }


@app.on_event("startup")
def on_startup():
    logger.info(f"Stoma API v{settings.APP_VERSION} starting — env: {settings.ENVIRONMENT}")


@app.on_event("shutdown")
def on_shutdown():
    logger.info("Stoma API shutting down")