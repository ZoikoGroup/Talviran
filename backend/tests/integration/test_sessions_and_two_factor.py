"""UAT-02 access and recovery, the parts not yet covered by test_auth_flow.py
(which proves sign-up, sign-in, logout revocation and password reset):
a session past its idle or absolute expiry is refused, and the whole
two-factor journey - set up, enable, a sign-in that needs the code, a
wrong code, the right one, disable - works over real HTTP. Two-factor
that is already on cannot be replaced by anyone who merely holds a
session: setting up a new authenticator needs it turned off first, with a
current code.
"""

from __future__ import annotations

import pyotp
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.modules.identity.tokens import hash_token
from tests.integration.test_auth_flow import (
    PASSWORD,
    _email,
    _session_token,
    _signup,
    client,  # noqa: F401 - fixture
)


async def _expire(token: str, column: str) -> None:
    """Moves one session's expiry into the past, as the admin role (the
    app role's row-level security hides identity.session)."""
    engine = create_async_engine(get_settings().test_admin_database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                text(
                    f"UPDATE identity.session SET {column} = now() - interval '1 minute' "  # noqa: S608
                    "WHERE token_hash = :h"
                ),
                {"h": hash_token(token)},
            )
            assert result.rowcount == 1
    finally:
        await engine.dispose()


async def test_a_session_idle_too_long_is_refused(client: AsyncClient) -> None:  # noqa: F811
    await _signup(client, _email())
    assert (await client.get("/api/v1/auth/me")).status_code == 200
    await _expire(_session_token(client), "idle_expires_at")
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (await client.get("/api/v1/chats")).status_code == 401


async def test_a_session_past_its_absolute_life_is_refused_even_if_active(
    client: AsyncClient,  # noqa: F811
) -> None:
    await _signup(client, _email())
    await _expire(_session_token(client), "expires_at")
    assert (await client.get("/api/v1/auth/me")).status_code == 401


async def _login(c: AsyncClient, email: str, code: str | None = None) -> int:
    body = {"email": email, "password": PASSWORD}
    if code is not None:
        body["totp_code"] = code
    return (await c.post("/api/v1/auth/login", json=body)).status_code


async def test_the_two_factor_journey_end_to_end(client: AsyncClient) -> None:  # noqa: F811
    email = _email()
    await _signup(client, email)

    setup = await client.post("/api/v1/auth/2fa/setup")
    assert setup.status_code == 200, setup.text
    totp = pyotp.TOTP(setup.json()["secret"])
    assert setup.json()["provisioning_uri"].startswith("otpauth://totp/Talvrin:")
    assert (await client.post("/api/v1/auth/2fa/enable", json={"code": "000000"})).status_code \
        in (400, 422)
    enabled = await client.post("/api/v1/auth/2fa/enable", json={"code": totp.now()})
    assert enabled.status_code == 200, enabled.text
    assert (await client.get("/api/v1/auth/me")).json()["totp_enabled"] is True

    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert await _login(client, email) == 412  # the code is required
    assert await _login(client, email, "000000") == 401
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert await _login(client, email, totp.now()) == 200
    assert (await client.get("/api/v1/auth/me")).status_code == 200

    disabled = await client.post("/api/v1/auth/2fa/disable", json={"code": totp.now()})
    assert disabled.status_code == 200, disabled.text
    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert await _login(client, email) == 200


async def test_two_factor_that_is_on_cannot_be_replaced_by_a_session_alone(
    client: AsyncClient,  # noqa: F811
) -> None:
    """Holding a signed-in session (a copied cookie) must not be enough to
    swap the user's authenticator for another one."""
    email = _email()
    await _signup(client, email)
    totp = pyotp.TOTP((await client.post("/api/v1/auth/2fa/setup")).json()["secret"])
    assert (
        await client.post("/api/v1/auth/2fa/enable", json={"code": totp.now()})
    ).status_code == 200

    again = await client.post("/api/v1/auth/2fa/setup")
    assert again.status_code == 409, again.text

    # The user's own authenticator still signs them in.
    assert (await client.post("/api/v1/auth/logout")).status_code == 204
    assert await _login(client, email, totp.now()) == 200
