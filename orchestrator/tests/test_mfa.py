"""Two-factor authentication with TOTP (auth/mfa.py, BUILD_SPEC 14)."""

import base64
import re
import time
import pytest
from sqlalchemy import select

from conftest import MASTER_KEY
from taskpod import vault
from taskpod.auth import mfa
from taskpod.db.models import User
import test_web
from test_web import PASSWORD, csrf, login

KEY = vault.load_master_key(MASTER_KEY)
web = test_web.web  # the shared app fixture


# Unit: TOTP and recovery codes

def test_rfc6238_sha1_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    # RFC 6238 appendix B, last 6 digits of the 8-digit values.
    for t, code in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (2000000000, "279037")):
        assert mfa.code_at(secret, t // 30) == code


def test_provisioning_uri_and_qr():
    uri = mfa.provisioning_uri("JBSWY3DPEHPK3PXP", "ann")
    assert uri.startswith("otpauth://totp/Taskpod:ann?secret=JBSWY3DPEHPK3PXP&issuer=Taskpod")
    assert mfa.qr_svg(uri).startswith("<svg")
    assert mfa.format_secret("ABCDEFGH") == "ABCD EFGH"


def _user() -> User:
    import uuid
    return User(id=uuid.uuid4(), subject="ann", mfa_failures=0)


def _enable(user, now=1_000_000.0) -> tuple[str, list[str]]:
    secret = mfa.start_setup(KEY, user)
    codes = mfa.confirm_setup(KEY, user, mfa.code_at(secret, int(now // 30)), now=now)
    return secret, codes


def test_setup_needs_a_right_code_and_stores_the_secret_encrypted():
    user = _user()
    secret = mfa.start_setup(KEY, user)
    assert secret not in user.mfa_secret and mfa.pending_secret(KEY, user) == secret
    with pytest.raises(mfa.MfaError):
        mfa.confirm_setup(KEY, user, "000000" if mfa.code_at(secret, mfa.current_step()) != "000000" else "111111")
    with pytest.raises(mfa.MfaError):
        mfa.confirm_setup(KEY, user, "not a code ü")
    assert not mfa.enabled(user)
    codes = mfa.confirm_setup(KEY, user, mfa.code_at(secret, mfa.current_step()))
    assert mfa.enabled(user) and len(codes) == mfa.RECOVERY_COUNT and len(set(codes)) == mfa.RECOVERY_COUNT
    assert all(re.fullmatch(r"[a-z2-9]{5}-[a-z2-9]{5}", c) for c in codes)
    assert codes[0] not in user.mfa_recovery
    with pytest.raises(mfa.MfaError):
        mfa.start_setup(KEY, user)


def test_code_drift_and_replay():
    user = _user()
    now = 1_000_000.0
    secret, _ = _enable(user, now)
    step = int(now // 30)
    with pytest.raises(mfa.MfaError):  # the setup code was used already
        mfa.verify(KEY, user, mfa.code_at(secret, step), now=now)
    mfa.verify(KEY, user, mfa.code_at(secret, step + 1), now=now)  # one step ahead is fine
    with pytest.raises(mfa.MfaError):  # older than the last one used
        mfa.verify(KEY, user, mfa.code_at(secret, step), now=now + 30)
    with pytest.raises(mfa.MfaError):  # too far ahead
        mfa.verify(KEY, user, mfa.code_at(secret, step + 5), now=now + 30)
    mfa.verify(KEY, user, mfa.code_at(secret, step + 3), now=now + 90)
    assert user.mfa_failures == 0  # a success resets the counter


def test_recovery_codes_work_once():
    user = _user()
    _, codes = _enable(user)
    mfa.verify(KEY, user, codes[0].upper().replace("-", " "))
    assert mfa.recovery_left(user) == mfa.RECOVERY_COUNT - 1
    with pytest.raises(mfa.MfaError):
        mfa.verify(KEY, user, codes[0])
    new = mfa.regenerate_recovery(user)
    with pytest.raises(mfa.MfaError):
        mfa.verify(KEY, user, codes[1])
    mfa.verify(KEY, user, new[1])


def test_lockout_after_too_many_wrong_codes():
    user = _user()
    now = 1_000_000.0
    secret, _ = _enable(user, now)
    wrong = "123456" if mfa.code_at(secret, int(now // 30) + 1) != "123456" else "654321"
    for _ in range(mfa.MAX_FAILURES - 1):
        with pytest.raises(mfa.MfaError) as exc:
            mfa.verify(KEY, user, wrong, now=now)
        assert not isinstance(exc.value, mfa.MfaLocked)
    with pytest.raises(mfa.MfaLocked):
        mfa.verify(KEY, user, wrong, now=now)
    with pytest.raises(mfa.MfaLocked):  # even the right code, while locked
        mfa.verify(KEY, user, mfa.code_at(secret, int(now // 30) + 1), now=now + 60)
    later = now + mfa.LOCK_MINUTES * 60 + 1
    mfa.verify(KEY, user, mfa.code_at(secret, int(later // 30)), now=later)


def test_disable_clears_everything():
    user = _user()
    _enable(user)
    mfa.disable(user)
    assert not mfa.enabled(user) and user.mfa_secret is None and user.mfa_recovery is None


# Web: setup on My token, the login's second step, admin reset

def _csrf_of(html: str) -> str:
    return html.split('name="csrf_token" value="')[1].split('"')[0]


def _codes_of(html: str) -> list[str]:
    return html.split('<pre class="recovery-codes">')[1].split("</pre>")[0].split()


async def _turn_on(c) -> tuple[str, list[str]]:
    assert (await c.post("/token/mfa/setup", headers=csrf(c))).status_code == 303
    page = (await c.get("/token")).text
    secret = page.split('id="mfa-secret">')[1].split("<")[0].replace(" ", "")
    assert "<svg" in page
    r = await c.post("/token/mfa/enable", data={"code": mfa.code_at(secret, mfa.current_step())}, headers=csrf(c))
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    codes = _codes_of(r.text)
    assert len(codes) == mfa.RECOVERY_COUNT
    c.csrf = _csrf_of(r.text)  # the session was renewed
    return secret, codes


def _next_step(monkeypatch):
    """The code of the current step was used to turn two-factor on; logins need a newer one."""
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 30)


async def test_turn_on_ends_other_sessions_and_keeps_this_one(web):
    client, app, _ = web
    c = await client("ann")
    other = await client()
    await login(other, "ann")
    await _turn_on(c)
    assert (await c.get("/token")).status_code == 200
    assert (await other.get("/api/me")).status_code == 401
    assert (await c.get("/api/me")).json()["mfa"] is True


async def test_form_login_asks_for_the_code(web):
    client, app, _ = web
    c = await client("ann")
    secret, codes = await _turn_on(c)

    b = await client()
    token = _csrf_of((await b.get("/login")).text)
    r = await b.post("/login", data={"username": "ann", "password": PASSWORD, "csrf_token": token})
    assert r.headers["location"] == "/login/mfa"
    assert (await b.get("/")).headers["location"] == "/login"  # not logged in yet
    page = await b.get("/login/mfa")
    token = _csrf_of(page.text)
    r = await b.post("/login/mfa", data={"code": "000000", "csrf_token": token})
    assert r.status_code == 401 and "not right" in r.text
    r = await b.post("/login/mfa", data={"code": codes[0], "csrf_token": token})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert (await b.get("/")).status_code == 200


async def test_login_mfa_page_without_password_step(web):
    client, *_ = web
    c = await client()
    assert (await c.get("/login/mfa")).headers["location"] == "/login"


async def test_json_login_needs_totp(web, monkeypatch):
    client, app, _ = web
    c = await client("ann")
    secret, codes = await _turn_on(c)
    b = await client()
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD})
    assert r.status_code == 401 and r.json()["code"] == "mfa_required"
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD, "totp": "12"})
    assert r.status_code == 401 and r.json()["code"] == "bad_mfa_code"
    _next_step(monkeypatch)
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD,
                                                "totp": mfa.code_at(secret, mfa.current_step())})
    assert r.status_code == 200, r.text


async def test_json_login_locks_after_wrong_codes(web):
    client, app, _ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    b = await client()
    for _ in range(mfa.MAX_FAILURES - 1):
        r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD, "totp": "aaaaa-aaaaa"})
        assert r.json()["code"] == "bad_mfa_code"
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD, "totp": "aaaaa-aaaaa"})
    assert r.status_code == 429
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD, "totp": codes[0]})
    assert r.status_code == 429  # the counter was committed
    async with app.state.sessions() as s:
        user = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
        assert user.mfa_locked_until is not None and mfa.recovery_left(user) == mfa.RECOVERY_COUNT


async def test_turn_off_needs_password_and_code(web):
    client, *_ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    r = await c.post("/token/mfa/disable", data={"password": "wrong password!", "code": codes[0]}, headers=csrf(c))
    assert r.status_code == 422 and "Wrong password" in r.text
    r = await c.post("/token/mfa/disable", data={"password": PASSWORD, "code": codes[0]}, headers=csrf(c))
    assert r.status_code == 303
    assert (await c.get("/api/me")).json()["mfa"] is False


async def test_new_recovery_codes(web):
    client, *_ = web
    c = await client("ann")
    _, codes = await _turn_on(c)
    r = await c.post("/token/mfa/recovery", data={"code": codes[0]}, headers=csrf(c))
    new = _codes_of(r.text)
    assert len(new) == mfa.RECOVERY_COUNT and not set(new) & set(codes)


async def test_api_tokens_cannot_change_mfa(web):
    client, *_ = web
    c = await client("ann")
    r = await c.post("/api/me/tokens", json={"name": "cli", "days": 30}, headers=csrf(c))
    token = r.json()["token"]
    b = await client()
    r = await b.post("/token/mfa/setup", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403


async def test_admin_resets_mfa(web):
    client, app, _ = web
    admin = await client("root", admin=True)
    c = await client("ann")
    await _turn_on(c)
    page = (await admin.get("/admin")).text
    async with app.state.sessions() as s:
        ann = (await s.execute(select(User).where(User.subject == "ann"))).scalar_one()
    assert f"/admin/users/{ann.id}/mfa/reset" in page
    assert (await c.post(f"/admin/users/{ann.id}/mfa/reset", headers=csrf(c))).status_code == 403
    url = f"/admin/users/{ann.id}/mfa/reset"
    for data in ({}, {"own_password": "wrong password!"}):
        r = await admin.post(url, data=data, headers=csrf(admin))
        assert r.status_code == 422 and "Your own password is wrong" in r.text
    assert (await c.get("/api/me")).json()["mfa"] is True
    assert (await admin.post(url, data={"own_password": PASSWORD}, headers=csrf(admin))).status_code == 303
    b = await client()
    r = await b.post("/auth/local/login", json={"username": "ann", "password": PASSWORD})
    assert r.status_code == 200
