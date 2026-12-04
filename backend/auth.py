"""Real identity for AEGIS: accounts, roles, and server-side sessions.

Design notes (deliberate, not incidental):

* **Roles are a ladder, enforced server-side.** ``viewer < operator <
  approver < admin``. Every permission check goes through
  :func:`require_role`, so hiding a button in the UI is never the control.
* **The token lives only in an httpOnly cookie.** The database stores a
  SHA-256 of it. A stolen database dump yields no usable sessions, and
  frontend JavaScript cannot read the credential (no localStorage).
* **The approval record stores a display-name snapshot _and_ a user FK.**
  ``resolutions.approved_by`` is what the human was called at the time the
  decision was made and is never rewritten; ``approved_by_user_id`` is the
  live reference. That way "who approved this" survives a rename without
  rewriting history, and analytics can still join on the real user.
* **The very first registration becomes admin.** There is no admin yet to
  authorise it; every later registration requires an authenticated admin.
  This is the documented bootstrap path, not a back door — see
  ``POST /auth/register``.
"""

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import Depends, HTTPException, Request, Response

from db.models import Session, User
from db.session import async_session

COOKIE_NAME = os.getenv("AEGIS_SESSION_COOKIE", "aegis_session")
SESSION_TTL_HOURS = float(os.getenv("AEGIS_SESSION_TTL_HOURS", "12"))

#: Ordered permission ladder. Higher index == more privilege.
ROLE_ORDER = ("viewer", "operator", "approver", "admin")

#: bcrypt's own limit; reject rather than silently truncate.
MAX_PASSWORD_BYTES = 72
MIN_PASSWORD_CHARS = 8


# --------------------------------------------------------------------------- #
# Password hashing
# --------------------------------------------------------------------------- #


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_CHARS:
        raise ValueError(f"password must be at least {MIN_PASSWORD_CHARS} characters")
    encoded = password.encode("utf-8")
    if len(encoded) > MAX_PASSWORD_BYTES:
        raise ValueError(f"password must be at most {MAX_PASSWORD_BYTES} bytes")
    return bcrypt.hashpw(encoded, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Constant-time-ish verification; never raises on a malformed digest."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# --------------------------------------------------------------------------- #
# Roles
# --------------------------------------------------------------------------- #


def role_at_least(role: str, minimum: str) -> bool:
    """Whether ``role`` meets or exceeds ``minimum`` on the ladder.

    Unknown roles rank below everything, so a corrupted/None role fails
    closed rather than granting access.
    """
    try:
        return ROLE_ORDER.index(role) >= ROLE_ORDER.index(minimum)
    except ValueError:
        return False


def can_approve(role: str) -> bool:
    return role_at_least(role, "approver")


def can_run_scenarios(role: str) -> bool:
    return role_at_least(role, "operator")


def can_edit_inventory(role: str) -> bool:
    return role_at_least(role, "admin")


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def create_session(user_id: uuid.UUID) -> tuple[str, datetime]:
    """Mint a session; returns (raw_token, expires_at).

    The raw token is returned exactly once — it goes into the cookie and is
    never stored.
    """
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_TTL_HOURS)
    async with async_session() as session:
        session.add(
            Session(
                user_id=user_id,
                token_hash=_hash_token(token),
                expires_at=expires_at,
            )
        )
        await session.commit()
    return token, expires_at


async def get_user_by_token(token: str | None) -> User | None:
    """Resolve a raw cookie token to a live (unexpired) user, or None."""
    if not token:
        return None
    async with async_session() as session:
        row = (
            await session.execute(
                Session.__table__.select()
                .with_only_columns(Session.user_id, Session.expires_at)
                .where(Session.token_hash == _hash_token(token))
            )
        ).first()
        if row is None:
            return None
        expires_at = row.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            return None
        return await session.get(User, row.user_id)


async def delete_session(token: str | None) -> None:
    if not token:
        return
    async with async_session() as session:
        row = (
            await session.execute(
                Session.__table__.select()
                .with_only_columns(Session.id)
                .where(Session.token_hash == _hash_token(token))
            )
        ).first()
        if row is not None:
            await session.delete(await session.get(Session, row.id))
            await session.commit()


def set_session_cookie(response: Response, token: str, expires_at: datetime) -> None:
    """httpOnly session cookie so JavaScript cannot read the token.

    ``samesite`` and ``secure`` are env-tunable: local development runs over
    http on localhost (``lax``), while a cross-site deployment such as a Vercel
    frontend talking to a Render backend needs ``AEGIS_COOKIE_SAMESITE=none``
    together with ``AEGIS_COOKIE_SECURE=1``.
    """
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite=os.getenv("AEGIS_COOKIE_SAMESITE", "lax"),
        secure=os.getenv("AEGIS_COOKIE_SECURE", "0") == "1",
        expires=expires_at,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


# --------------------------------------------------------------------------- #
# Request dependencies
# --------------------------------------------------------------------------- #


async def get_current_user(request: Request) -> User | None:
    return await get_user_by_token(request.cookies.get(COOKIE_NAME))


async def require_user(request: Request) -> User:
    user = await get_current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="authentication required")
    return user


def require_role(minimum: str):
    """Dependency factory: authenticated AND at least ``minimum`` on the ladder.

    403 for an authenticated-but-unauthorised caller, 401 for no session at
    all — the two are different problems for the client and are reported
    differently.
    """

    async def _dep(request: Request) -> User:
        user = await get_current_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="authentication required")
        if not role_at_least(user.role, minimum):
            raise HTTPException(
                status_code=403,
                detail=f"role {user.role!r} may not perform this action "
                f"(requires {minimum!r} or higher)",
            )
        return user

    return _dep


#: Convenience alias used by the approval endpoints.
require_approver = require_role("approver")
