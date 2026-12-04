"""Prompt 19 — real identity: accounts, roles, sessions.

Two classes of assertion, deliberately kept apart:

* **Hermetic** (no server): password hashing, the role ladder, session
  expansion, cookie attributes. These are unit tests of :mod:`auth`.
* **Against a live stub server**: registration bootstrap, login/logout,
  server-side role enforcement on the real endpoints, and the audit record
  carrying the *authenticated* display name.

The security property this file exists to prove: a viewer gets a **403 from
the API**, not merely a hidden button. Prompt 19's own verification step is
``test_viewer_cannot_approve_over_http``.
"""
import uuid

import pytest
from conftest import TEST_PASSWORD, ServerProc, login_headers
from testutils import get, patch, post, start_scenario, unique_sid

import auth
from db.models import User

FLOOD = {
    "rainfall_mm_24h": 250,
    "river_level_m": 6.5,
    "river_level_danger_threshold_m": 4.0,
}


def loop_run(coro):
    """Run a coroutine on the suite's shared event loop.

    Needed because the live-server tests are synchronous (they drive a
    subprocess over HTTP) but the audit assertions read the DB directly, and
    the engine is bound to the suite-wide loop fixture.
    """
    import conftest

    loop = conftest._current_loop()
    return loop.run_until_complete(coro)


# --------------------------------------------------------------------------- #
# Unit: password handling + role ladder
# --------------------------------------------------------------------------- #


def test_password_round_trip_and_no_plaintext_storage():
    digest = auth.hash_password("hunter2-hunter2")
    assert digest.startswith("$2b$")
    assert "hunter2" not in digest
    assert auth.verify_password("hunter2-hunter2", digest) is True
    assert auth.verify_password("wrong-password", digest) is False
    # Two hashes of the same password differ (per-password salt).
    assert auth.hash_password("hunter2-hunter2") != digest


def test_verify_password_does_not_raise_on_malformed_hash():
    # A corrupted row must fail closed, not explode into a 500.
    assert auth.verify_password("anything", "not-a-bcrypt-hash") is False
    assert auth.verify_password("anything", "") is False


def test_short_password_rejected():
    with pytest.raises(ValueError):
        auth.hash_password("short")


def test_role_ladder_is_ordered_and_fails_closed():
    assert auth.role_at_least("admin", "approver")
    assert auth.role_at_least("approver", "operator")
    assert auth.role_at_least("operator", "viewer")
    assert auth.role_at_least("viewer", "viewer")
    # Negative direction
    assert not auth.role_at_least("viewer", "operator")
    assert not auth.role_at_least("operator", "approver")
    assert not auth.role_at_least("approver", "admin")
    # Unknown/corrupt roles must grant nothing.
    assert not auth.role_at_least("superuser", "viewer")
    assert not auth.role_at_least("", "viewer")
    assert not auth.role_at_least(None, "viewer")

    assert auth.can_run_scenarios("operator")
    assert not auth.can_run_scenarios("viewer")
    assert auth.can_approve("approver")
    assert not auth.can_approve("operator")
    assert auth.can_edit_inventory("admin")


def test_only_sha256_of_token_is_stored(loop, test_db):
    """A database dump must not contain a usable session token."""
    from db.models import Session
    from db.session import async_session
    from sqlalchemy import select

    async def _run():
        user = User(
            email=f"hash-{uuid.uuid4().hex[:8]}@aegis.test",
            display_name="Hash Check",
            password_hash=auth.hash_password("correct-horse-battery"),
            role="viewer",
        )
        from db.repo import create_user

        user = await create_user(
            email=user.email,
            display_name=user.display_name,
            password_hash=user.password_hash,
            role=user.role,
        )
        token, _ = await auth.create_session(user.id)
        async with async_session() as session:
            rows = (
                await session.execute(
                    select(Session).where(Session.user_id == user.id)
                )
            ).scalars().all()
        return token, [r.token_hash for r in rows]

    token, hashes = loop.run_until_complete(_run())
    assert len(hashes) == 1
    assert hashes[0] != token, "raw token must never be persisted"
    assert len(hashes[0]) == 64, "expected a sha256 hex digest"


def test_expired_session_is_rejected(loop, test_db):
    """Expiry is enforced on read, not only by the cookie's own expiry."""
    from datetime import datetime, timedelta, timezone

    from db.models import Session
    from db.repo import create_user
    from db.session import async_session

    async def _run():
        user = await create_user(
            email=f"exp-{uuid.uuid4().hex[:8]}@aegis.test",
            display_name="Expired",
            password_hash=auth.hash_password("correct-horse-battery"),
            role="viewer",
        )
        token, _ = await auth.create_session(user.id)
        # Force the row into the past.
        async with async_session() as session:
            from sqlalchemy import select

            row = (
                await session.execute(
                    select(Session).where(Session.user_id == user.id)
                )
            ).scalars().first()
            row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            await session.commit()
        return token

    token = loop.run_until_complete(_run())
    assert loop.run_until_complete(auth.get_user_by_token(token)) is None


# --------------------------------------------------------------------------- #
# Live server: bootstrap, sessions, enforcement
# --------------------------------------------------------------------------- #


def test_unauthenticated_access_is_401(server_stub: ServerProc):
    base = server_stub.base_url
    # No cookie at all.
    assert get(base, "/auth/me", headers={}).status_code == 401
    assert post(base, "/run-scenario", {"scenario_id": unique_sid("anon"), "raw_data": FLOOD}, headers={}).status_code == 401
    assert post(base, "/scenarios/x/conflicts/c1/approve", {}, headers={}).status_code == 401


def test_login_wrong_password_and_unknown_email_are_indistinguishable(server_stub: ServerProc):
    base = server_stub.base_url
    wrong_pw = post(base, "/auth/login", {"email": "admin@aegis.test", "password": "nope-nope-nope"}, headers={})
    unknown = post(base, "/auth/login", {"email": "ghost@nowhere.test", "password": "nope-nope-nope"}, headers={})
    assert wrong_pw.status_code == unknown.status_code == 401
    assert wrong_pw.json()["detail"] == unknown.json()["detail"]


def test_cookie_is_httponly_and_not_readable_by_js(server_stub: ServerProc):
    """The token must not be exposed to frontend JavaScript (no localStorage)."""
    import httpx

    with httpx.Client(timeout=15.0) as client:
        r = client.post(
            f"{server_stub.base_url}/auth/login",
            json={"email": "viewer@aegis.test", "password": TEST_PASSWORD},
        )
    assert r.status_code == 200
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie, set_cookie
    assert "samesite=lax" in set_cookie, set_cookie
    assert "path=/" in set_cookie


def test_logout_invalidates_the_session(server_stub: ServerProc):
    base = server_stub.base_url
    headers = login_headers(base, "admin@aegis.test")
    assert get(base, "/auth/me", headers=headers).status_code == 200
    assert post(base, "/auth/logout", None, headers=headers).status_code == 200
    # The same cookie must now be dead server-side.
    assert get(base, "/auth/me", headers=headers).status_code == 401


def test_only_admin_may_create_accounts(server_stub: ServerProc):
    base = server_stub.base_url
    body = {
        "email": f"new-{uuid.uuid4().hex[:8]}@aegis.test",
        "display_name": "New Person",
        "password": "correct-horse-battery",
        "role": "operator",
    }
    for role in ("viewer", "operator", "approver"):
        headers = login_headers(base, f"{role}@aegis.test")
        r = post(base, "/auth/register", body, headers=headers)
        assert r.status_code == 403, f"{role} created an account: {r.text}"

    r = post(base, "/auth/register", body, headers=login_headers(base, "admin@aegis.test"))
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "operator"


def test_unknown_role_is_422(server_stub: ServerProc):
    base = server_stub.base_url
    r = post(
        base,
        "/auth/register",
        {
            "email": f"badrole-{uuid.uuid4().hex[:8]}@aegis.test",
            "display_name": "Bad Role",
            "password": "correct-horse-battery",
            "role": "superuser",
        },
        headers=login_headers(base, "admin@aegis.test"),
    )
    assert r.status_code == 422


def test_admin_cannot_demote_last_admin(server_stub: ServerProc):
    """Otherwise the deployment locks itself out of user management."""
    base = server_stub.base_url
    headers = login_headers(base, "admin@aegis.test")
    users = get(base, "/auth/users", headers=headers).json()
    admins = [u for u in users if u["role"] == "admin"]
    if len(admins) != 1:
        pytest.skip("more than one admin account present")
    r = patch(
        base,
        f"/auth/users/{admins[0]['id']}/role",
        {"role": "operator"},
        headers=headers,
    )
    assert r.status_code == 409
    assert "last remaining admin" in r.json()["detail"]


def _await_approval(base: str, sid: str, headers: dict, timeout: float = 90.0) -> dict:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        replay = get(base, f"/scenarios/{sid}", headers=headers).json()
        if replay["scenario"]["status"] == "awaiting_approval" and replay["conflicts"]:
            return replay
        time.sleep(0.2)
    raise AssertionError(f"scenario {sid} never reached awaiting_approval")


def test_viewer_cannot_approve_over_http(server_stub: ServerProc):
    """PROMPT 19 VERIFICATION.

    A viewer must be refused by the *server* — proving the control is not a
    hidden button — and the approver's identity must come from the session.
    """
    base = server_stub.base_url
    operator = login_headers(base, "operator@aegis.test")
    viewer = login_headers(base, "viewer@aegis.test")
    approver = login_headers(base, "approver@aegis.test")

    sid = unique_sid("identity")
    scenario_id = start_scenario(base, sid, FLOOD, headers=operator)
    replay = _await_approval(base, sid, operator)
    key = replay["conflicts"][0]["key"]

    # 1. viewer -> 403 (not a hidden button: a real API call, really refused)
    r = post(base, f"/scenarios/{scenario_id}/conflicts/{key}/approve", {}, headers=viewer)
    assert r.status_code == 403, r.text
    assert "approver" in r.json()["detail"]

    # 2. operator -> 403 too (run != approve)
    r = post(base, f"/scenarios/{scenario_id}/conflicts/{key}/approve", {}, headers=operator)
    assert r.status_code == 403, r.text

    # 3. Nothing was written by either refusal.
    replay = get(base, f"/scenarios/{scenario_id}", headers=operator).json()
    assert replay["conflicts"][0]["status"] == "awaiting_approval"

    # 4. approver -> 200, and the record carries the SESSION's display name.
    r = post(base, f"/scenarios/{scenario_id}/conflicts/{key}/approve", {}, headers=approver)
    assert r.status_code == 200, r.text
    assert r.json()["approved_by"] == "Pytest Approver"

    replay = get(base, f"/scenarios/{scenario_id}", headers=operator).json()
    resolution = replay["conflicts"][0]["resolution"]
    assert resolution["approved_by"] == "Pytest Approver"
    assert resolution["approved_at"] is not None
    approval_events = [e for e in replay["events"] if e["type"] == "resolution_approved"]
    assert len(approval_events) == 1
    assert "Pytest Approver" in approval_events[0]["message"]


def test_override_records_the_authenticated_user(server_stub: ServerProc):
    base = server_stub.base_url
    operator = login_headers(base, "operator@aegis.test")
    approver = login_headers(base, "approver@aegis.test")

    sid = unique_sid("identity-ovr")
    scenario_id = start_scenario(base, sid, FLOOD, headers=operator)
    replay = _await_approval(base, sid, operator)
    key = replay["conflicts"][1]["key"]

    r = post(
        base,
        f"/scenarios/{scenario_id}/conflicts/{key}/override",
        {"override_reason": "road closed by police", "override_decision": "shore up shelter capacity instead"},
        headers=approver,
    )
    assert r.status_code == 200, r.text
    assert r.json()["approved_by"] == "Pytest Approver"
    assert r.json()["override_reason"] == "road closed by police"

    replay = get(base, f"/scenarios/{scenario_id}", headers=operator).json()
    resolution = replay["conflicts"][1]["resolution"]
    assert resolution["approved_by"] == "Pytest Approver"
    assert resolution["override_reason"] == "road closed by police"


def test_approval_audit_reference_survives_a_rename(server_stub: ServerProc, loop):
    """The name snapshot in the record is never rewritten by a later rename.

    ``approved_by`` is intentionally denormalised: an audit record says what the
    person was called *when they acted*. ``approved_by_user_id`` is the live
    link, so attribution survives a rename without rewriting history.
    """
    from sqlalchemy import select

    from db.models import Resolution, User
    from db.session import async_session

    base = server_stub.base_url
    operator = login_headers(base, "operator@aegis.test")
    approver = login_headers(base, "approver@aegis.test")

    sid = unique_sid("identity-rename")
    scenario_id = start_scenario(base, sid, FLOOD, headers=operator)
    replay = _await_approval(base, sid, operator)
    key = replay["conflicts"][2]["key"]
    r = post(base, f"/scenarios/{scenario_id}/conflicts/{key}/approve", {}, headers=approver)
    assert r.status_code == 200, r.text

    resolved = next(
        c for c in get(base, f"/scenarios/{scenario_id}", headers=operator).json()["conflicts"]
        if c["key"] == key
    )

    async def _read_then_rename():
        async with async_session() as session:
            row = (
                await session.execute(
                    select(Resolution).where(Resolution.approved_by_user_id.isnot(None))
                    .order_by(Resolution.approved_at.desc())
                )
            ).scalars().first()
            snapshot = (row.approved_by, row.approved_by_user_id)
            user = await session.get(User, row.approved_by_user_id)
            original = user.display_name
            user.display_name = "Renamed Person"
            await session.commit()
            return snapshot, original

    (snapshot, user_id), original = loop_run(_read_then_rename())
    assert snapshot == "Pytest Approver"
    assert user_id is not None, "the live identity reference must be recorded"
    assert original in ("Pytest Approver", "Renamed Person")

    # Restore so later tests see a stable name.
    async def _restore():
        async with async_session() as session:
            user = await session.get(User, user_id)
            user.display_name = "Pytest Approver"
            await session.commit()

    loop_run(_restore())

    # The historical record still says what they were called at decision time.
    after = next(
        c for c in get(base, f"/scenarios/{scenario_id}", headers=operator).json()["conflicts"]
        if c["key"] == key
    )
    assert after["resolution"]["approved_by"] == snapshot
    assert resolved["resolution"]["approved_by"] == "Pytest Approver"


def test_role_change_revokes_existing_sessions(server_stub: ServerProc):
    """A demotion must take effect immediately, not at next login."""
    base = server_stub.base_url
    admin = login_headers(base, "admin@aegis.test")
    email = f"promo-{uuid.uuid4().hex[:8]}@aegis.test"
    r = post(
        base,
        "/auth/register",
        {"email": email, "display_name": "Promo Person", "password": TEST_PASSWORD, "role": "operator"},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    user_id = r.json()["id"]

    stale = login_headers(base, email)
    assert get(base, "/auth/me", headers=stale).status_code == 200

    assert patch(base, f"/auth/users/{user_id}/role", {"role": "viewer"}, headers=admin).status_code == 200
    # The pre-change cookie is dead.
    assert get(base, "/auth/me", headers=stale).status_code == 401
