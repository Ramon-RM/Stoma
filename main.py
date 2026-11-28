"""
main.py — Stoma API entry point
Run: uvicorn main:app --host 0.0.0.0 --port $PORT
"""

import os
import sys
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from config.settings import settings
from config.database import health_check
from routes import auth, product_finder, billing, competitor, margin, goldmine, keywords, internal, trending, listing_optimizer, global_product_finder, global_competitor, global_keywords, global_listing_optimizer, global_billing, global_margin, scale_intel
from logs.logger import get_logger
from routes import admin
from routes import partners
from routes import pro_intel
from routes import analytics
from routes import partner_commission, partner_portal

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
app.include_router(margin.router)
app.include_router(goldmine.router)
app.include_router(keywords.router)
app.include_router(internal.router)
app.include_router(trending.router)
app.include_router(listing_optimizer.router)
app.include_router(global_product_finder.router)
app.include_router(global_competitor.router)
app.include_router(global_keywords.router)
app.include_router(global_listing_optimizer.router)
app.include_router(global_billing.router)
app.include_router(global_margin.router) 
app.include_router(scale_intel.router)
app.include_router(admin.router)
app.include_router(partners.public_router)
app.include_router(partners.admin_router)
app.include_router(pro_intel.router)
app.include_router(analytics.public_router)   
app.include_router(analytics.admin_router)
app.include_router(partner_commission.router)
app.include_router(partner_portal.router)

@app.get("/health", tags=["system"])
def health():
    db_status = health_check()
    return {"status": "ok", "version": settings.APP_VERSION, "env": settings.ENVIRONMENT, **db_status}


@app.on_event("startup")
def on_startup():
    logger.info(f"Stoma API v{settings.APP_VERSION} starting — env: {settings.ENVIRONMENT}")


@app.on_event("shutdown")
def on_shutdown():
    logger.info("Stoma API shutting down")