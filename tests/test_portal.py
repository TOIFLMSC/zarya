import asyncio
import json
import secrets
import socket
import sqlite3
from contextlib import asynccontextmanager

import httpx
import pytest
from filelock import Timeout

from zarya import portal_auth
from zarya.app import COOKIE as LOCAL_COOKIE
from zarya.app import create_app
from zarya.backup import backup, restore, verify
from zarya.config import Config
from zarya.portal_auth import COOKIE, KEY_FILE, STEP_COOKIE, TRUST, Credentials, configure

HOST = "panel.example.org"
ORIGIN = "https://" + HOST
LOGIN = {"login": "owner", "password": "synthetic-test-password", "pin": "001234"}
PIN = {"pin": LOGIN["pin"]}
PASSWORD = {k: LOGIN[k] for k in ("login", "password")}
WINDOW = "X-Zarya-Window"


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app.state.portal),
        base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-Zarya": "1", WINDOW: secrets.token_urlsafe(32)},
    )


@asynccontextmanager
async def running(path, *, setup=True):
    if setup:
        await configure(path, Credentials(**LOGIN))
    app = create_app(Config(data_dir=path, web_dir=path / "web", portal_host=""))
    app.state.portal.host = HOST
    async with app.router.lifespan_context(app), client(app) as browser:
        yield app, browser


async def begin(browser):
    browser.headers[WINDOW] = secrets.token_urlsafe(32)
    response = await browser.post("/access/login", json=PASSWORD)
    assert response.status_code == 200
    assert set(response.json()) == {"step"}
    return response.json()


async def login(browser):
    step = await begin(browser)
    response = await browser.post("/access/confirm", json={**step, **PIN})
    assert response.status_code == 200
    browser.headers[WINDOW] = response.json()["window"]
    return response


async def test_password_step_is_bound_to_browser_and_consumed_once(tmp_path):
    async with running(tmp_path) as (app, first), client(app) as second:
        assert (await first.post("/access/login", json=LOGIN)).status_code == 400
        assert (
            await first.post("/access/login", json={**PASSWORD, "login": "bad"})
        ).status_code == 401
        assert (await first.post("/access/unlock", json=PIN)).status_code == 401
        step = await begin(first)
        assert set(first.cookies.keys()) == {STEP_COOKIE}
        assert (await first.get("/access/state")).json() == {"mode": "login"}
        assert (await first.get("/api/dialogues")).status_code == 401
        assert not app.state.portal.auth.windows
        assert await app.state.db.one("SELECT count(*) FROM portal_devices") == (0,)
        body = {**step, **PIN}
        assert (await second.post("/access/confirm", json=body)).status_code == 401
        second.cookies.set(STEP_COOKIE, first.cookies[STEP_COOKIE], domain=HOST)
        assert (await second.post("/access/confirm", json=body)).status_code == 401
        assert (await first.post("/access/confirm", json=PIN)).status_code == 400
        assert (
            await first.post("/access/confirm", json={**step, "pin": "999999"})
        ).status_code == 403
        binding = first.cookies[STEP_COOKIE]
        assert (await first.post("/access/confirm", json=body)).status_code == 200
        assert STEP_COOKIE not in first.cookies
        first.cookies.clear()
        first.cookies.set(STEP_COOKIE, binding, domain=HOST)
        assert (await first.post("/access/confirm", json=body)).status_code == 401


async def test_step_expiry_attempts_and_replacement(tmp_path):
    async with running(tmp_path) as (app, first):
        step = await begin(first)
        new = await begin(first)
        assert (await first.post("/access/confirm", json={**step, **PIN})).status_code == 401
        for status in (403, 403, 403, 403, 401):
            response = await first.post("/access/confirm", json={**new, "pin": "999999"})
            assert response.status_code == status
        assert (await first.post("/access/confirm", json={**new, **PIN})).status_code == 401
        step = await begin(first)
        auth = app.state.portal.auth
        auth.steps[portal_auth.Sessions.key(step["step"])].expires = 0
        assert (await first.post("/access/confirm", json={**step, **PIN})).status_code == 401
        assert not auth.windows


async def test_revoke_after_cookie_selection_cannot_create_new_device(tmp_path, monkeypatch):
    async with running(tmp_path) as (app, first):
        device = (await login(first)).json()["device"]
        step = await begin(first)
        auth = app.state.portal.auth
        select = auth.select_cookie

        async def revoke_after_selection(cookies):
            token = await select(cookies)
            assert token
            await auth.logout(token, device)
            return token

        monkeypatch.setattr(auth, "select_cookie", revoke_after_selection)
        result = await first.post("/access/confirm", json={**step, **PIN})
        assert result.status_code == 401
        assert "set-cookie" not in result.headers
        assert await app.state.db.one("SELECT count(*) FROM portal_devices") == (0,)


async def test_failed_login_in_another_tab_preserves_password_step(tmp_path, monkeypatch):
    now = 2000000000
    monkeypatch.setattr(portal_auth.time, "time", lambda: now)
    async with running(tmp_path) as (app, first), client(app) as second:
        step = await begin(first)
        second.cookies.set(STEP_COOKIE, first.cookies[STEP_COOKIE], domain=HOST)
        response = await second.post("/access/login", json={**PASSWORD, "login": "bad"})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
        async with app.state.db.transaction() as db:
            await db.executemany("INSERT INTO portal_attempts VALUES (?)", [(now,)] * 8)
        response = await second.post("/access/login", json=PASSWORD)
        assert response.status_code == 429
        assert "set-cookie" not in response.headers
        now += 61
        assert (await first.post("/access/confirm", json={**step, **PIN})).status_code == 200


async def test_step_after_device_revocation_and_concurrent_confirmation(tmp_path):
    async with running(tmp_path) as (app, first):
        device = (await login(first)).json()["device"]
        step = await begin(first)
        await first.post("/access/logout", json={"id": device})
        assert (await first.post("/access/confirm", json={**step, **PIN})).status_code == 401
        body = {**(await begin(first)), **PIN}
        replies = await asyncio.gather(
            *(first.post("/access/confirm", json=body) for _ in range(2))
        )
        assert [r.status_code for r in replies].count(200) == 1
        assert await app.state.db.one("SELECT count(*) FROM portal_devices") == (1,)


async def test_boundary_and_isolation(tmp_path):
    web = tmp_path / "web" / "portal"
    web.mkdir(parents=True)
    (web / "portal.html").write_text("shell")
    (web / "secret.js").write_text("private")
    async with running(tmp_path) as (app, browser):
        headers = {
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }
        shell = await browser.get("/", headers=headers)
        assert shell.text == "shell"
        assert "no-store" in shell.headers["cache-control"]
        assert "frame-ancestors 'none'" in shell.headers["content-security-policy"]
        assert (await browser.get("/api/dialogues", headers=headers)).status_code == 403
        assert (await browser.get("/api/dialogues")).status_code == 401
        for headers in (
            {"Host": "another.example.org", "X-Forwarded-Host": HOST},
            {"Origin": "https://another.example.org"},
            {"X-Zarya": "0"},
            {"Authorization": "test"},
        ):
            assert (
                await browser.post("/access/login", json=LOGIN, headers=headers)
            ).status_code == 403
        assert (await browser.post("/access/login", json={"pin": "0" * 5000})).status_code == 413
        assert (
            await browser.post("/access/login", json={**LOGIN, "pin": "１２３４５６"})
        ).status_code == 400
        assert (
            await browser.post("/access/login", json={**PASSWORD, "password": "short"})
        ).status_code == 400
        assert (await browser.get("/access/state")).json() == {"mode": "login"}
        browser.cookies.set(LOCAL_COOKIE, "test")
        assert (await browser.get("/api/dialogues")).status_code == 401
        response = await login(browser)
        cookie = response.headers["set-cookie"].lower()
        for required in ("secure", "httponly", "samesite=strict", "path=/", f"max-age={TRUST}"):
            assert required in cookie
        assert "domain=" not in cookie
        for route in (
            "/healthz",
            "/api/session",
            "/api/settings",
            "/api/status",
            "/api/photos/images/1",
            "/api/media/1/frames/1",
            "/api/dialogues/replay",
            "/api/configuration",
            "/secret.js",
            "/api/vpn/v1/exchange",
            "/api/telegram",
            "/api/memory",
            "/api/operations",
        ):
            assert (await browser.get(route)).status_code == 404
            assert (await browser.post(route, json={})).status_code == 404
        assert (await browser.post("/api/setup", json=LOGIN)).status_code == 404
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://127.0.0.1:8787"
        ) as local:
            assert (await local.get("/healthz")).status_code == 200
            assert (await local.get("/api/settings")).status_code == 401
            assert (await local.get("/access/state")).status_code == 404
        rows = await app.state.db.all(
            "SELECT * FROM portal_owner UNION SELECT id,name,"
            "token_hash,last_active FROM portal_devices"
        )
        for secret in (
            LOGIN["password"],
            LOGIN["pin"],
            browser.cookies[COOKIE + response.json()["device"]],
            browser.headers[WINDOW],
        ):
            assert secret not in repr(rows)


async def test_trust_boundary_and_two_devices(tmp_path, monkeypatch):
    now = 2000000000
    monkeypatch.setattr(portal_auth.time, "time", lambda: now)
    async with running(tmp_path) as (app, first), client(app) as second:
        await login(first)
        await login(second)
        now += TRUST - 60
        assert (await first.get("/access/state")).json()["mode"] == "open"
        assert (await first.get("/api/dialogues")).status_code == 200
        assert (await first.post("/access/active", json={})).status_code == 200
        now += 60
        assert (await second.post("/access/active", json={})).status_code == 401
        assert (await second.post("/access/unlock", json=PIN)).status_code == 401
        assert (await first.get("/api/dialogues")).status_code == 200
        now += TRUST - 61
        assert (await first.get("/api/dialogues")).status_code == 200
        now += 1
        assert (await first.get("/access/state")).json()["mode"] == "login"
        assert (await first.post("/access/active", json={})).status_code == 401


async def test_resume_lock_revoke_and_logout(tmp_path):
    async with running(tmp_path) as (app, first), client(app) as second:
        first_id = (await login(first)).json()["device"]
        await login(second)
        original = first.headers.pop(WINDOW)
        assert (await first.get("/access/state")).json()["mode"] == "pin"
        assert (await first.get("/api/dialogues")).status_code == 401
        first.headers[WINDOW] = original
        resume = await first.post("/access/resume", json={})
        assert resume.status_code == 200
        assert resume.json()["device"] == first_id
        assert "set-cookie" not in resume.headers
        assert (await first.post("/access/resume", json={})).status_code == 401
        first.headers[WINDOW] = resume.json()["window"]
        assert (await first.post("/access/lock", json={})).status_code == 200
        assert (await first.get("/api/dialogues")).status_code == 401
        first.headers[WINDOW] = (await first.post("/access/unlock", json=PIN)).json()["window"]
        devices = (await first.get("/access/devices")).json()
        other = next(d for d in devices if not d["current"])
        assert len(devices) == 2
        assert (await first.post("/access/revoke", json={"id": other["id"]})).status_code == 200
        assert (await second.get("/api/dialogues")).status_code == 401
        assert (await second.get("/access/state")).json()["mode"] == "login"
        assert (await first.get("/api/dialogues")).status_code == 200
        token = first.cookies[COOKIE + first_id]
        response = await first.post("/access/logout", json={"id": first_id})
        assert response.status_code == 200 and "set-cookie" not in response.headers
        assert first.cookies[COOKIE + first_id] == token
        assert (await first.post("/access/unlock", json=PIN)).status_code == 401


async def test_logout_after_restart_is_idempotent_and_uses_only_own_cookie(tmp_path):
    async with running(tmp_path) as (app, first), client(app) as second:
        logout = {"id": (await login(first)).json()["device"]}
        await login(second)
        token = first.cookies[COOKIE + logout["id"]]
        device = next(d for d in (await first.get("/access/devices")).json() if not d["current"])
        # The server has restarted while the browser is retrying a pending logout.
        app.state.portal.auth.windows.clear()
        assert (await first.post("/access/revoke", json={"id": device["id"]})).status_code == 401
        for headers in ({"Origin": "https://other.example.org"}, {"X-Zarya": "0"}):
            result = await first.post("/access/logout", headers=headers, json=logout)
            assert result.status_code == 403
        assert (await first.post("/access/logout", json={})).status_code == 400
        wrong = await first.post("/access/logout", json={"id": device["id"]})
        assert wrong.status_code == 200 and "set-cookie" not in wrong.headers
        response = await first.post("/access/logout", json=logout)
        assert response.status_code == 200 and "set-cookie" not in response.headers
        assert first.cookies[COOKIE + logout["id"]] == token
        first.headers.pop(WINDOW)
        assert (await first.post("/access/unlock", json=PIN)).status_code == 401
        for _ in range(2):
            response = await first.post("/access/logout", json=logout)
            assert response.status_code == 200 and "set-cookie" not in response.headers
        assert (await first.get("/access/state")).json() == {"mode": "login"}
        assert (await second.post("/access/unlock", json=PIN)).status_code == 200


@pytest.mark.parametrize("action", ["logout", "revoke"])
async def test_delayed_response_does_not_revoke_a_new_login_in_another_tab(tmp_path, action):
    async with running(tmp_path) as (app, first), client(app) as second:
        old = await login(first)
        old_id = old.json()["device"]
        old_cookie = first.cookies[COOKIE + old_id]
        # The server commits revocation before the other tab logs in. Keep the old
        # response until the browser has already replaced its shared cookie.
        delayed = await first.post(f"/access/{action}", json={"id": old_id})
        assert delayed.status_code == 200
        assert (await first.get("/api/dialogues")).status_code == 401
        assert (await first.post("/access/unlock", json=PIN)).status_code == 401
        second.cookies.set(COOKIE + old_id, old_cookie, domain=HOST)
        fresh = await login(second)
        assert fresh.json()["device"] != old_id
        assert "set-cookie" not in delayed.headers
        second.cookies.extract_cookies(delayed)
        new_name = COOKIE + fresh.json()["device"]
        assert second.cookies[new_name] != old_cookie
        first.cookies.set(new_name, second.cookies[new_name], domain=HOST)
        first.headers.pop(WINDOW)
        retry = await first.post("/access/logout", json={"id": old_id})
        assert retry.status_code == 200
        assert "set-cookie" not in retry.headers
        assert first.cookies[new_name] == second.cookies[new_name]
        assert (await first.get("/access/state")).json() == {"mode": "pin"}
        assert (await second.get("/api/dialogues")).status_code == 200
        assert (await first.post("/access/unlock", json=PIN)).status_code == 200


@pytest.mark.parametrize("action", ["active", "unlock"])
async def test_delayed_refresh_after_logout_and_login(tmp_path, action):
    async with running(tmp_path) as (_, browser):
        first = (await login(browser)).json()["device"]
        response = await browser.post(f"/access/{action}", json=PIN if action == "unlock" else {})
        assert response.status_code == 200
        assert response.headers["set-cookie"].startswith(COOKIE + first + "=")
        assert (await browser.post("/access/logout", json={"id": first})).status_code == 200
        fresh = (await login(browser)).json()["device"]
        assert fresh != first
        browser.cookies.extract_cookies(response)
        assert COOKIE + first in browser.cookies and COOKIE + fresh in browser.cookies
        assert (await browser.get("/api/dialogues")).status_code == 200
        assert (await browser.post("/access/logout", json={"id": fresh})).status_code == 200
        assert (await browser.get("/access/state")).json() == {"mode": "login"}
        assert (await browser.post("/access/unlock", json=PIN)).status_code == 401


async def test_new_login_revokes_all_devices_presented_by_same_browser(tmp_path):
    async with running(tmp_path) as (app, first), client(app) as second:
        old = (await login(first)).json()["device"]
        another = (await login(second)).json()["device"]
        first.cookies.set(COOKIE + another, second.cookies[COOKIE + another], domain=HOST)
        new = (await login(first)).json()["device"]
        assert COOKIE + old not in first.cookies and COOKIE + another not in first.cookies
        assert (await second.get("/api/dialogues")).status_code == 401
        assert (await first.post("/access/logout", json={"id": new})).status_code == 200
        assert (await first.get("/access/state")).json() == {"mode": "login"}


@pytest.mark.parametrize("late_logout", [True, False])
async def test_concurrent_first_logins_cannot_restore_earlier_device(tmp_path, late_logout):
    async with running(tmp_path) as (app, first), client(app) as second:
        delayed = await login(first)
        old = delayed.json()["device"]
        current = (await login(second)).json()["device"]
        # The second login was sent before the first response set its cookie.
        second.cookies.extract_cookies(delayed)
        if late_logout:
            await second.post("/access/logout", json={"id": old})
            assert (await second.get("/api/dialogues")).status_code == 200
        assert (await second.post("/access/logout", json={"id": current})).status_code == 200
        assert (await second.get("/access/state")).json() == {"mode": "login"}
        assert (await first.post("/access/unlock", json=PIN)).status_code == 401


async def test_auth_limits_and_rotation(tmp_path):
    async with running(tmp_path) as (app, browser):
        name = COOKIE + (await login(browser)).json()["device"]
        old = browser.cookies[name]
        for _ in range(5):
            assert (await browser.post("/access/unlock", json={"pin": "999999"})).status_code == 401
        assert (await browser.get("/access/state")).json()["mode"] == "login"
        for _ in range(3):
            assert (
                await browser.post("/access/login", json={**PASSWORD, "login": "bad"})
            ).status_code == 401
        assert (await browser.post("/access/login", json=PASSWORD)).status_code == 429
        with pytest.raises(Timeout):
            await configure(tmp_path, Credentials(**LOGIN))
        assert await app.state.db.one("SELECT count(*) FROM portal_attempts") == (10,)
    await configure(tmp_path, Credentials(**LOGIN))
    async with running(tmp_path, setup=False) as (_, browser):
        browser.cookies.set(name, old)
        assert (await browser.get("/access/state")).json()["mode"] == "login"
        (tmp_path / KEY_FILE).unlink()
        step = await begin(browser)
        assert (await browser.post("/access/confirm", json={**step, **PIN})).status_code == 503
        assert COOKIE not in (await browser.get("/access/state")).text


async def test_journal_projection_and_concurrent_lock(tmp_path, monkeypatch):
    async with running(tmp_path) as (app, browser):
        await login(browser)
        app.state.telegram.bot = {"id": "999"}
        async with app.state.db.transaction() as db:
            for bot, mode, invalidated in (
                ("999", "live", False),
                ("999", "live", True),
                ("888", "live", False),
                ("999", "recorded", False),
            ):
                snapshot = {
                    "incoming": {"text": "Тест"},
                    "invalidated": invalidated,
                    "instructions": "internal",
                    "current_messages": [{"text": "Вопрос"}],
                }
                await db.execute(
                    "INSERT INTO dialogue_runs(bot_id,chat_id,sender_id,message_id,trigger,"
                    "state,snapshot,response,created_at,mode) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        bot,
                        "42",
                        "42",
                        1,
                        "name",
                        "completed",
                        json.dumps(snapshot),
                        "Ответ",
                        "2026-01-01",
                        mode,
                    ),
                )
        listing = (await browser.post("/api/dialogues/search", json={"query": "ОТВЕТ"})).json()
        assert listing["total"] == 1
        assert listing["items"][0]["input"] == "Тест"
        assert (await browser.get("/api/dialogues/1")).json() == {
            "created_at": "2026-01-01",
            "messages": ["Вопрос"],
            "response": "Ответ",
        }
        for id_ in (2, 3, 4):
            assert (await browser.get(f"/api/dialogues/{id_}")).status_code == 404
        activity = (await browser.get("/api/overview/activity")).json()
        assert set(activity) == {"minutes"}
        assert set(activity["minutes"][0]) == {"time", "requests", "attachments"}
        started, done = asyncio.Event(), asyncio.Event()
        original = app.state.portal.read

        async def slow(*args):
            started.set()
            await done.wait()
            return await original(*args)

        monkeypatch.setattr(app.state.portal, "read", slow)
        request = asyncio.create_task(browser.get("/api/dialogues/1"))
        await started.wait()
        assert (await browser.post("/access/lock", json={})).status_code == 200
        done.set()
        assert (await request).status_code == 401


async def test_restore_removes_device_trust_only_in_recovery_copy(tmp_path):
    path = tmp_path / "data"
    async with running(path) as (_, browser):
        await login(browser)
    backup(path, tmp_path / "snapshot")
    restore(tmp_path / "snapshot", tmp_path / "recovered")
    for name, count in (("data", 1), ("snapshot", 1), ("recovered", 0)):
        with sqlite3.connect(tmp_path / name / "zarya.sqlite3") as db:
            assert db.execute("SELECT count(*) FROM portal_devices").fetchone() == (count,)
    verify(tmp_path / "recovered")
    assert not (tmp_path / "recovered" / KEY_FILE).exists()


async def test_listener(tmp_path):
    web = tmp_path / "web" / "portal"
    web.mkdir(parents=True)
    (web / "portal.html").write_text("shell")
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
    config = Config(data_dir=tmp_path, web_dir=web.parent, portal_host=HOST, portal_port=port)
    app = create_app(config)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Host": HOST},
        trust_env=False,
    ) as browser:
        for _ in range(2):
            async with app.router.lifespan_context(app):
                assert (await browser.get("/")).text == "shell"
                assert (await browser.get("/healthz")).status_code == 404
        with pytest.raises(httpx.ConnectError):
            await browser.get("/")
