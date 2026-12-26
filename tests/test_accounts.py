import pyotp
import pytest
from conftest import PW, sign_in

from kopyo.config import Config, merge_secrets, redact, service_url
from kopyo.security import LoginThrottle, TotpReplay


def test_first_user_is_admin_then_setup_closes(client):
    c = client()
    s = c.get("/api/session").json()
    assert s["setup_needed"] and s["setup_problem"] == ""
    assert c.post("/api/setup", json={"username": "alex", "password": "short"}).status_code == 422
    assert c.post("/api/setup", json={"username": "alex", "password": PW}).status_code == 200
    s = c.get("/api/session").json()
    assert s["user"]["role"] == "admin" and not s["setup_needed"]
    assert client().post("/api/setup", json={"username": "x", "password": PW}).status_code == 409


@pytest.mark.parametrize("peer,headers", [("8.8.8.8", {}), ("192.168.1.2", {"X-Forwarded-For": "8.8.8.8"}),
                                          ("172.18.0.2", {"Via": "1.1 proxy"}), ("192.168.1.2", {"X-Forwarded-For": "10.0.0.9"})])
def test_setup_only_from_the_home_network(client, peer, headers):
    c = client(peer)
    assert c.get("/api/session", headers=headers).json()["setup_problem"]
    assert c.post("/api/setup", json={"username": "x", "password": PW}, headers=headers).status_code == 403


def test_setup_through_a_trusted_proxy(client, settings):
    settings.trusted_proxies = ["192.168.1.2"]
    c = client("192.168.1.2")
    body = {"username": "x", "password": PW}
    assert c.post("/api/setup", json=body, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 403
    assert c.post("/api/setup", json=body, headers={"X-Forwarded-For": "10.0.0.9"}).status_code == 200


def test_every_route_is_private_by_default(app, client):
    c = client()
    for r in app.routes:
        path = getattr(r, "path", "")
        if path in ("/", "/tv", "/ca.pem", "/manifest.webmanifest", "/static/{name}", "/mcp") or path.startswith("/upload"):
            continue
        for m in r.methods - {"HEAD", "OPTIONS"}:
            code = c.request(m, path.replace("{", "").replace("}", "")).status_code
            if path in ("/api/health", "/api/session", "/api/setup", "/api/login", "/api/login/totp", "/api/logout"):
                continue
            assert code == 401, (m, path, code)
    assert c.get("/nope").status_code == 401


def test_member_is_not_admin(app, member):
    for r in app.routes:
        path = getattr(r, "path", "")
        if path.startswith("/api/admin"):
            for m in r.methods - {"HEAD", "OPTIONS"}:
                assert member.request(m, path.replace("{", "").replace("}", "")).status_code == 403, path


def test_csrf(admin):
    body = {"username": "bob", "password": PW}
    assert admin.post("/api/admin/users", json=body, headers={"X-CSRF-Token": "x"}).status_code == 403
    assert admin.post("/api/admin/users", json=body, headers={"X-CSRF-Token": ""}).status_code == 403
    assert admin.post("/api/admin/users", json=body, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert admin.post("/api/admin/users", json=body).status_code == 200


def test_wrong_password_then_lockout(admin, client):
    c = client("192.168.1.99")
    codes = [c.post("/api/login", json={"username": "alex", "password": f"wrong {i}"}).status_code for i in range(7)]
    assert codes[:5] == [401] * 5 and codes[-1] == 429
    assert c.post("/api/login", json={"username": "alex", "password": PW}).status_code == 429
    r = client("192.168.1.98").post("/api/login", json={"username": "nobody", "password": "wrong"})
    assert r.status_code == 401 and r.json()["detail"] == "Wrong username or password."


def test_logout_and_timeouts(admin, client, ctx):
    c = sign_in(client())
    cookie = dict(c.cookies)
    assert c.post("/api/logout").status_code == 200
    c.cookies.update(cookie)
    assert c.get("/api/admin/users").status_code == 401
    now = ctx.sessions._clock
    c = sign_in(client())
    ctx.sessions._clock = lambda: now() + 15 * 86400          # idle
    assert c.get("/api/admin/users").status_code == 401
    ctx.sessions._clock = now
    c = sign_in(client())
    for d in range(1, 61, 10):                                 # active all the time, but past the absolute limit
        ctx.sessions._clock = lambda d=d: now() + d * 86400
        assert c.get("/api/admin/users").status_code == 200
    ctx.sessions._clock = lambda: now() + 61 * 86400
    assert c.get("/api/admin/users").status_code == 401


def test_two_step_sign_in(admin, client, ctx):
    assert admin.post("/api/account/totp/setup", json={"password": "nope nope nope"}).status_code == 401
    secret = admin.post("/api/account/totp/setup", json={"password": PW}).json()["secret"]
    assert admin.post("/api/account/totp/enable", json={"code": "000000"}).status_code == 401
    assert admin.post("/api/account/totp/enable", json={"code": pyotp.TOTP(secret).now()}).status_code == 200
    c = client()
    assert c.post("/api/login", json={"username": "alex", "password": PW}).json()["totp_needed"]
    assert c.get("/api/admin/users").status_code == 401        # password alone is not enough
    assert c.post("/api/login/totp", json={"code": pyotp.TOTP(secret).now()}).status_code == 401   # replay
    ctx.db.x("DELETE FROM totp_used")
    assert c.post("/api/login/totp", json={"code": pyotp.TOTP(secret).now()}).status_code == 200
    assert c.get("/api/admin/users").status_code == 200


def test_managing_people(admin, member, client):
    uid = next(u["id"] for u in admin.get("/api/admin/users").json()["users"] if u["username"] == "deniz")
    assert admin.post("/api/admin/users", json={"username": "DENIZ", "password": PW}).status_code == 409
    assert admin.patch("/api/admin/users/1", json={"role": "member"}).status_code == 409      # the last admin
    assert admin.patch("/api/admin/users/1", json={"disabled": True}).status_code == 409
    assert admin.delete("/api/admin/users/1").status_code == 409
    assert member.get("/api/home").status_code == 200
    assert admin.patch(f"/api/admin/users/{uid}", json={"password": "another good one"}).status_code == 200
    assert member.get("/api/home").status_code == 401       # a reset signs them out
    sign_in(client(), "deniz", "another good one")
    assert admin.patch(f"/api/admin/users/{uid}", json={"disabled": True}).status_code == 200
    assert client().post("/api/login", json={"username": "deniz", "password": "another good one"}).status_code == 401
    assert admin.delete(f"/api/admin/users/{uid}").status_code == 200


def test_password_change_signs_out_other_devices(admin, client):
    other = sign_in(client())
    assert admin.post("/api/account/password", json={"current": PW, "new": "a different phrase"}).status_code == 200
    assert other.get("/api/admin/users").status_code == 401
    assert admin.get("/api/admin/users").status_code == 200


def test_headers_and_body_limit(admin):
    r = admin.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"] and r.headers["x-frame-options"] == "DENY"
    assert admin.get("/api/session").headers["cache-control"] == "no-store"
    assert admin.post("/api/admin/users", content=b"x" * 300_000).status_code == 413
    assert admin.get("/static/..%2fweb.py").status_code == 404


def test_secrets_and_urls():
    old = Config().radarr.model_copy(update={"url": "http://192.168.1.2:7878", "api_key": "a" * 32}).model_dump()
    assert redact(old)["api_key_set"] is True and "api_key" not in redact(old)
    assert merge_secrets({"url": old["url"], "api_key": ""}, old)["api_key"] == "a" * 32
    assert merge_secrets({"url": "http://192.168.1.66", "api_key": ""}, old)["api_key"] == ""      # never to a new address
    assert service_url("http://radarr:7878/") == "http://radarr:7878"
    for bad in ("http://example.com", "ftp://x", "http://u:p@radarr", "http://radarr/?a=1", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            service_url(bad)


def test_trusted_proxy_must_name_the_client(client, settings):
    settings.trusted_proxies = ["192.168.1.2"]
    c = client("192.168.1.2")
    for h in ({}, {"X-Forwarded-For": "garbage"}, {"X-Forwarded-For": "192.168.1.2"}):
        assert c.post("/api/setup", json={"username": "x", "password": PW}, headers=h).status_code == 403


def test_validation_errors_do_not_repeat_the_input(client):
    secret = "hunter2-" * 60
    r = client().post("/api/login", json={"username": "x", "password": secret})
    assert r.status_code == 422 and "hunter2" not in r.text
    assert "hunter2" not in client().post("/api/login", json={"username": {"hunter2": 1}, "password": "x"}).text


def _during(monkeypatch, ctx, method, action):
    """Run `action` once while a password is being checked/hashed, like a second admin acting at that moment."""
    real, done = getattr(ctx, method), []

    async def slow(*a):
        out = await real(*a)
        if not done:
            done.append(1)
            action()
        return out
    monkeypatch.setattr(ctx, method, slow)


def test_reset_during_login_wins(admin, member, client, ctx, monkeypatch):
    _during(monkeypatch, ctx, "check_password", lambda: ctx.db.x("UPDATE users SET password_hash='x' WHERE username='deniz'"))
    assert client().post("/api/login", json={"username": "deniz", "password": PW}).status_code == 401


def test_totp_turned_on_during_login_counts(admin, member, client, ctx, monkeypatch):
    _during(monkeypatch, ctx, "check_password", lambda: ctx.db.x("UPDATE users SET totp_enabled=1, totp_secret='A' WHERE username='deniz'"))
    assert client().post("/api/login", json={"username": "deniz", "password": PW}).json()["totp_needed"]


def test_last_admin_is_checked_against_the_current_rows(admin, member, ctx, monkeypatch):
    uid = ctx.db.one("SELECT id FROM users WHERE username='deniz'")["id"]

    def swap():                                    # meanwhile: deniz became the only admin
        ctx.db.x("UPDATE users SET role='admin' WHERE id=?", (uid,))
        ctx.db.x("UPDATE users SET role='member' WHERE id=1")
    _during(monkeypatch, ctx, "hash_password", swap)
    r = admin.patch(f"/api/admin/users/{uid}", json={"password": "another good one", "disabled": True})
    assert r.status_code == 403
    assert ctx.db.one("SELECT disabled FROM users WHERE id=?", (uid,))["disabled"] == 0


def test_throttle_never_overflows_and_recovers():
    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(3000):
        now[0] += 4000
        t.begin("ip:x")
    t._global_fails = 10_000
    now[0] += 10
    t._global_locked_until = 0
    t.begin("ip:y")
    now[0] += 2000
    t.begin("ip:z")
    assert t._global_fails == 1


def test_totp_odd_input_and_restart(ctx):
    secret = "JBSWY3DPEHPK3PXP"
    assert not ctx.totp_replay.verify(secret, "\u0661\u0662\u0663\u0664\u0665\u0666")
    code = pyotp.TOTP(secret).now()
    assert ctx.totp_replay.verify(secret, code)
    assert not TotpReplay(ctx.db).verify(secret, code)
