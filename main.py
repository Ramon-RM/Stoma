"""
main.py
-------
FastAPI application entry point.
Run locally:  uvicorn main:app --reload --port 8000
"""

import os
import sys
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from config.settings import settings
from config.database import health_check
from routes import auth, product_finder, billing, competitor
from logs.logger import get_logger

try:
    from routes import debug_scraper
    _debug_enabled = True
except ImportError:
    _debug_enabled = False

logger = get_logger(__name__)

app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    docs_url="/docs" if not settings.is_production else None,
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(product_finder.router)
app.include_router(billing.router)
app.include_router(competitor.router)

if _debug_enabled:
    app.include_router(debug_scraper.router)

# Uncomment as built:
# from routes import margin
# app.include_router(margin.router)


@app.get("/health", tags=["system"])
def health():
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