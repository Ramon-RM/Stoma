"""
services/auth/jwt_handler.py
-----------------------------
Creates and verifies JWT access + refresh tokens.
Used by routes/auth.py to issue tokens on login/signup.
Used by services/auth/dependencies.py to verify on every protected request.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional
from jose import JWTError, jwt
from config.settings import settings


# ── Token creation ─────────────────────────────────────────────────────────

def create_access_token(user_id: str, email: str) -> str:
    """
    Creates a short-lived JWT access token (1 hour by default).
    Embedded claims: sub (user_id), email, type, exp.
    """
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES
    )
    payload = {
        "sub":   user_id,
        "email": email,
        "type":  "access",
        "exp":   expire,
        "iat":   datetime.now(timezone.utc),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(user_id: str) -> str:
    """
    Creates a long-lived refresh token (30 days by default).
    Only carries user_id — no sensitive data.
    Frontend stores this and sends it to /auth/refresh to get a new access token.
    """
    expire = datetime.now(timezone.utc) + timedelta(
        days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS
    )
    payload = {
        "sub":  user_id,
        "type": "refresh",
        "exp":  expire,
        "iat":  datetime.now(timezone.utc),
    }
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


# ── Token verification ─────────────────────────────────────────────────────

def verify_access_token(token: str) -> Optional[dict]:
    """
    Verifies an access token. Returns the decoded payload dict or None.
    Returns None (not raises) so the caller decides how to handle failure.
    Checks: signature, expiry, token type.
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM]
        )
        if payload.get("type") != "access":
            return None
        if not payload.get("sub"):
            return None
        return payload
    except JWTError:
        return None


def verify_refresh_token(token: str) -> Optional[str]:
    """
    Verifies a refresh token. Returns user_id string or None.
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.JWT_ALGORITHM]
        )
        if payload.get("type") != "refresh":
            return None
        return payload.get("sub")
    except JWTError:
        return None