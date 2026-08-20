"""
routes/auth.py
--------------
Authentication endpoints. Thin wrapper around Supabase Auth.
Supabase handles: password hashing, user storage, email verification.
We handle: issuing our own JWTs after Supabase confirms the user.

Endpoints:
  POST /auth/signup   → create account
  POST /auth/login    → get tokens
  POST /auth/refresh  → new access token from refresh token
  GET  /auth/me       → current user profile

NOTE: db.auth.* calls (sign_up, sign_in_with_password) stay on the anon client —
that's the correct client for actual credential verification. Reads of profiles/
credits tables use get_service_client(), for the same RLS reason documented in
services/auth/dependencies.py.
"""

from fastapi import APIRouter, HTTPException, status, Depends
from config.database import get_anon_client, get_service_client
from services.auth.jwt_handler import create_access_token, create_refresh_token, verify_refresh_token
from services.auth.dependencies import get_current_user
from models.user import UserSignup, UserLogin, TokenResponse, TokenRefresh, UserResponse
from datetime import datetime
from logs.logger import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/signup", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def signup(body: UserSignup):
    """
    Creates a new user via Supabase Auth.
    Supabase automatically fires the on_auth_user_created trigger
    which creates the profiles + credits rows.
    Returns JWT tokens immediately — no email verification required for MVP.
    """
    db = get_anon_client()
    try:
        res = db.auth.sign_up({
            "email":    body.email,
            "password": body.password,
            "options":  {
                "data": {"full_name": body.full_name or ""}
            }
        })
    except Exception as e:
        logger.error(f"Supabase signup error: {e}")
        raise HTTPException(status_code=400, detail="Signup failed. Please try again.")

    if not res.user:
        raise HTTPException(status_code=400, detail="Signup failed. Email may already be registered.")

    user_id = res.user.id
    email   = res.user.email

    access_token  = create_access_token(user_id, email)
    refresh_token = create_refresh_token(user_id)

    logger.info(f"New user signed up: {email}")

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        user=UserResponse(
            id=user_id,
            email=email,
            full_name=body.full_name,
            plan="starter",
            credits=0,
            created_at=datetime.utcnow(),
        )
    )


@router.post("/login", response_model=TokenResponse)
async def login(body: UserLogin):
    """
    Authenticates with Supabase, returns JWT tokens.
    Supabase verifies email + password — we never see the password.
    """
    auth_db = get_anon_client()
    try:
        res = auth_db.auth.sign_in_with_password({
            "email":    body.email,
            "password": body.password,
        })
    except Exception as e:
        logger.warning(f"Login failed for {body.email}: {e}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )

    if not res.user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )

    user_id = res.user.id
    email   = res.user.email

    # Fetch plan + credits from our profiles table (service client — see file header note)
    db = get_service_client()
    try:
        profile_res = (
            db.table("profiles")
            .select("plan, full_name, created_at")
            .eq("id", user_id)
            .single()
            .execute()
        )
        credit_res = (
            db.table("credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
        plan       = profile_res.data.get("plan", "starter") if profile_res.data else "starter"
        full_name  = profile_res.data.get("full_name") if profile_res.data else None
        credits    = credit_res.data.get("balance", 0) if credit_res.data else 0
        created_at = profile_res.data.get("created_at", datetime.utcnow().isoformat()) if profile_res.data else datetime.utcnow().isoformat()
    except Exception:
        plan, credits, full_name, created_at = "starter", 0, None, datetime.utcnow().isoformat()

    access_token  = create_access_token(user_id, email)
    refresh_token = create_refresh_token(user_id)

    logger.info(f"User logged in: {email}")

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        user=UserResponse(
            id=user_id,
            email=email,
            full_name=full_name,
            plan=plan,
            credits=credits,
            created_at=created_at,
        )
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(body: TokenRefresh):
    """
    Issues a new access token from a valid refresh token.
    Call this when the frontend gets a 401 — transparent re-auth.
    """
    user_id = verify_refresh_token(body.refresh_token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token is invalid or expired. Please log in again."
        )

    db = get_service_client()
    try:
        profile_res = (
            db.table("profiles")
            .select("email, plan, full_name, created_at")
            .eq("id", user_id)
            .single()
            .execute()
        )
        credit_res = (
            db.table("credits")
            .select("balance")
            .eq("user_id", user_id)
            .single()
            .execute()
        )
    except Exception:
        raise HTTPException(status_code=401, detail="User not found.")

    profile = profile_res.data or {}
    email   = profile.get("email", "")

    return TokenResponse(
        access_token=create_access_token(user_id, email),
        refresh_token=create_refresh_token(user_id),
        user=UserResponse(
            id=user_id,
            email=email,
            full_name=profile.get("full_name"),
            plan=profile.get("plan", "starter"),
            credits=credit_res.data.get("balance", 0) if credit_res.data else 0,
            created_at=profile.get("created_at", datetime.utcnow().isoformat()),
        )
    )


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: dict = Depends(get_current_user)):
    """Returns the currently authenticated user's profile."""
    return UserResponse(
        id=current_user["id"],
        email=current_user["email"],
        full_name=current_user.get("full_name"),
        plan=current_user["plan"],
        credits=current_user["credits"],
        created_at=datetime.utcnow(),
    )