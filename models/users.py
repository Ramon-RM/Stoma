"""
models/user.py
--------------
Pydantic models for user auth and profile.
These are the shapes of data going IN and OUT of auth routes.
Supabase stores the actual rows — these just validate the HTTP layer.
"""

from pydantic import BaseModel, EmailStr, field_validator
from typing import Optional
from datetime import datetime
from config.constants import Plan


class UserSignup(BaseModel):
    """POST /auth/signup"""
    email: EmailStr
    password: str
    full_name: Optional[str] = None

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v


class UserLogin(BaseModel):
    """POST /auth/login"""
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    """Returned after login or signup — never includes password."""
    id: str                          # Supabase UUID
    email: str
    full_name: Optional[str] = None
    plan: Plan = Plan.STARTER
    credits: int = 0
    created_at: datetime


class TokenResponse(BaseModel):
    """JWT tokens returned on successful login/signup."""
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserResponse


class TokenRefresh(BaseModel):
    """POST /auth/refresh"""
    refresh_token: str


class PasswordChange(BaseModel):
    """POST /auth/change-password"""
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        return v