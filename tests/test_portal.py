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
async def running(path, *, setup=True, permissions=""):
    if setup:
        await configure(path, Credentials(**LOGIN))
    app = create_app(Config(
        data_dir=path, web_dir=path / "web", portal_permissions=frozenset(permissions.split())
    ))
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


async def test_originals_and_export_use_same_handlers_and_review_access(tmp_path):
    from test_graph import populated
    from test_media import engines, media_event, process
    from test_photos import PhotoTransport, VisionModel, analyze, photo, picture, ready

    async with running(tmp_path, permissions="originals export") as (app, browser):
        store = app.state.telegram_store
        app.state.telegram.bot = {"id": "999", "username": "test"}
        await populated(store, tmp_path)
        await ready(store)
        app.state.photos.adapter = VisionModel()
        await store.ingest("999", "zarya_test", [photo(6, caption="Что на вывеске?")])
        await analyze(app.state.photos, PhotoTransport())
        dialogue, media, _, _ = engines(store, tmp_path)
        await store.ingest("999", "zarya_test", [media_event(7, "video")])
        for _ in range(5):
            if await store.db.one("SELECT id FROM media_runs"):
                break
            await dialogue.claim("999")
        work = await process(media)
        frame = f"/panel/media/{work['id']}/frames/0"
        image = "/panel/photos/images/1"
        vault = "/panel/memory/chats/-100/graph/vault"
        for path in (frame, image, vault):
            assert (await browser.get(path)).status_code == 401
        await login(browser)
        for path in (frame, image, vault):
            result = await browser.get(path)
            assert result.status_code == 200, path
            assert result.headers["cache-control"] == "private, no-store"
            assert not result.headers.get("set-cookie")
            assert (await browser.get(path.replace("/panel/", "/api/"))).status_code == 404
        assert (await browser.get(image)).content == picture()
        assert (await browser.get(frame)).content == picture()
        assert (await browser.get(vault)).content.startswith(b"PK")
        assert (await browser.get(vault.removesuffix("/vault"))).status_code == 404
        assert (await browser.get(image, headers={"X-Zarya": ""})).status_code == 403
        assert (await browser.get("/panel/media/1/frames/-1")).status_code == 404
        async with store.db.transaction() as conn:
            await conn.execute("UPDATE photo_items SET raw_path='portal-token.txt' WHERE id=1")
        assert (await browser.get(image)).status_code in (400, 404)
        access = await store.db.one("SELECT version FROM telegram_access WHERE subject_id='42'")
        await store.decide("999", "private", "42", "revoked", access[0])
        assert (await browser.get(frame)).status_code == 404
        app.state.telegram.bot = {"id": "111"}
        for path in (frame, image, vault):
            assert (await browser.get(path)).status_code in (403, 404)
        app.state.telegram.bot = {"id": "999"}
        await browser.post("/access/lock", json={})
        for path in (frame, image, vault):
            assert (await browser.get(path)).status_code == 401


async def test_configuration_drafts_cannot_restore_owner_or_disable_dialogue(tmp_path):
    from zarya.models import Settings

    permissions = "settings configuration configuration_apply"
    async with running(tmp_path, permissions=permissions) as (app, browser):
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        db = app.state.db
        saved = await db.settings()
        await db.update_settings(saved.version, Settings(owner_telegram_id="12345"))
        current = await db.settings()
        rollback = {"version": saved.version, "expected_version": current.version}
        denied = await browser.post("/panel/configuration/rollback", json=rollback)
        assert denied.status_code == 403
        assert await db.one("SELECT COUNT(*) FROM configuration_drafts") == (0,)
        draft = await app.state.configuration_bridge.rollback(saved.version, current.version)
        detail = await app.state.configuration_bridge.details(draft)
        path = "/panel/configuration/drafts/" + draft
        assert (await browser.get(path)).status_code == 403
        result = await browser.post(path, json={
            "action": "apply", "expected_version": current.version, "hash": detail["hash"],
        })
        assert result.status_code == 403
        assert (await db.settings()) == current
        assert (await browser.post("/panel/configuration/scan", json={})).status_code == 404
        result = await browser.get("/panel/configuration/prompts")
        assert result.status_code == 200
        prompts = result.json()["fragments"]
        key = next(iter(prompts))
        prompts[key] += "\nСинтетическая проверка."
        saved_prompt = await browser.post("/panel/configuration/prompts", json={
            "expected_version": current.version, "fragments": prompts,
        })
        assert saved_prompt.status_code == 200
        data = saved_prompt.json()
        path = "/panel/configuration/drafts/" + data["id"]
        assert (await browser.get(path)).status_code == 200
        result = await browser.post(path, json={
            "action": "apply", "expected_version": current.version, "hash": data["hash"],
        })
        assert result.status_code == 200
        assert (await db.settings()).settings.owner_telegram_id == "12345"
        assert (await browser.get("/panel/configuration/prompts")).json()["fragments"] == prompts


async def test_obsidian_edit_uses_registered_changes_without_paths(tmp_path):
    from test_obsidian import bridge_at, edit

    permissions = "memory obsidian obsidian_edit"
    async with running(tmp_path, permissions=permissions) as (app, browser):
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        app.state.telegram.bot = {"id": "999", "username": "test"}
        bridge, _ = await bridge_at(app.state.telegram_store, tmp_path)
        app.state.obsidian.root = bridge.root
        app.state.obsidian.project_path = bridge.project_path
        app.state.obsidian.epoch = bridge.epoch
        change, _ = await edit(bridge)
        result = await browser.get("/panel/obsidian")
        assert result.status_code == 200
        data = result.json()
        assert data["path"] is None and "path" not in data["changes"][0]
        assert "file_hash" not in data["changes"][0]
        async with app.state.db.transaction() as conn:
            await conn.execute(
                "UPDATE obsidian_changes SET reason=? WHERE id=?",
                ("Запись изменилась после выгрузки", change["id"]),
            )
        result = await browser.get("/panel/obsidian")
        assert result.json()["changes"][0]["reason"] == "Запись изменилась после выгрузки"
        async with app.state.db.transaction() as conn:
            await conn.execute(
                "UPDATE obsidian_changes SET state='conflict', reason=? WHERE id=?",
                ("Запись изменилась", change["id"]),
            )
        result = await browser.get("/panel/obsidian")
        assert result.json()["changes"][0]["reason"] == "Запись изменилась"
        async with app.state.db.transaction() as conn:
            await conn.execute(
                "UPDATE obsidian_changes SET state='pending', reason=? WHERE id=?",
                ("PRIVATE_CANARY", change["id"]),
            )
        assert "PRIVATE_CANARY" not in (await browser.get("/panel/obsidian")).text
        assert (await browser.post("/panel/obsidian/scan", json={})).status_code == 404
        path = "/panel/obsidian/changes/" + change["id"]
        assert (await browser.post(path, json={"action": "apply", "path": "x"})).status_code == 422
        assert (await browser.post(path, json={"action": "apply"})).status_code == 200
        result = (await browser.get("/panel/obsidian")).json()
        assert result["history"][0]["current_text"] == "Любит Rust"
        undo = "/panel/obsidian/history/" + result["history"][0]["id"] + "/undo"
        assert (await browser.post(undo, json={"operation_id": "a" * 36})).status_code == 200
        assert await app.state.db.one("SELECT text FROM memory_facts") == ("Любит Python",)


async def test_notification_preview_respects_owner_permission(tmp_path, monkeypatch):
    from zarya.vpn_copy import Copy, VpnCopy

    async def generate(self, sample, settings, *args):
        return Copy(settings.owner_name or "Общее обращение", sample.button)

    monkeypatch.setattr(VpnCopy, "generate", generate)
    async with running(tmp_path, permissions="notifications_paid") as (app, browser):
        saved = await app.state.db.settings()
        await app.state.db.update_settings(
            saved.version, saved.settings.model_copy(update={"owner_name": "PRIVATE_CANARY"})
        )
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        response = await browser.post(
            "/panel/integrations/vpn-switcher/preview", json={"sample": "status", "style": "zarya"}
        )
        assert response.status_code == 200
        assert response.json()["text"] == "Общее обращение"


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


async def test_shared_panel_only_after_pin_and_only_for_approved_reads(tmp_path):
    async with running(tmp_path) as (app, browser), client(app) as other:
        routes = (
            "status", "settings", "telegram", "telegram/access?scope=private",
            "overview/activity", "dialogues", "operations", "behavior", "memory",
            "research", "media-library", "integrations",
        )
        for path in routes:
            assert (await browser.get("/panel/" + path)).status_code == 401
        step = await begin(browser)
        assert (await browser.get("/panel/settings")).status_code == 401
        response = await browser.post("/access/confirm", json={**step, **PIN})
        assert response.status_code == 200
        browser.headers[WINDOW] = response.json()["window"]
        for path in routes:
            response = await browser.get("/panel/" + path)
            assert response.status_code == 200, path
            assert response.headers["cache-control"] == "private, no-store"
            assert "set-cookie" not in response.headers
        for path in (
            "session", "login", "setup", "logout", "configuration", "configuration/prompts",
            "vpn/v1/exchange", "dialogues/replay", "memory/chats/1/graph/vault",
            "memory/chats/1/graph",
            "photos/images/1", "media/1/frames/0", "obsidian", "telegram/dismiss",
            "settings/../session", "status/", "settings%2F..%2Fsession",
        ):
            assert (await browser.get("/panel/" + path)).status_code == 404
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            for path in ("settings", "telegram/access", "behavior/stop", "dialogues/replay"):
                response = await browser.request(method, "/panel/" + path, json={})
                assert response.status_code == 404
        for headers in (
            {"Host": "wrong.example.org"}, {"Origin": "https://wrong.example.org"},
            {"X-Zarya": "0"}, {"Sec-Fetch-Site": "same-site"},
        ):
            assert (await browser.get("/panel/settings", headers=headers)).status_code == 403
        response = await other.get("/panel/settings", headers={WINDOW: browser.headers[WINDOW]})
        assert response.status_code == 401
        assert (await browser.post("/access/lock", json={})).status_code == 200
        assert (await browser.get("/panel/settings")).status_code == 401
        assert not app.state.sessions.get(browser.headers[WINDOW])


async def test_management_requires_opt_in_current_device_and_window_csrf(tmp_path):
    async with running(tmp_path, permissions="settings") as (app, browser), client(app) as other:
        assert (await browser.get("/access/state")).json() == {"mode": "login"}
        step = await begin(browser)
        assert (await browser.put("/panel/settings", json={})).status_code == 401
        response = await browser.post("/access/confirm", json={**step, **PIN})
        browser.headers[WINDOW] = response.json()["window"]
        state = (await browser.get("/access/state")).json()
        assert state["mode"] == "open" and len(state["csrf"]) == 64
        before = (await browser.get("/panel/settings")).json()
        payload = {
            "expected_version": before["version"],
            "settings": {**before["settings"], "display_name": "Проверка"},
        }
        assert (await browser.put("/panel/settings", json=payload)).status_code == 403
        browser.headers["X-CSRF-Token"] = state["csrf"]
        denied = await other.put("/panel/settings", json=payload, headers=browser.headers)
        assert denied.status_code == 401
        for headers in (
            {"X-CSRF-Token": "bad"}, {"Origin": "https://other.example.org"},
            {"X-Zarya": "0"}, {"Host": "other.example.org"}, {"Sec-Fetch-Site": "cross-site"},
        ):
            result = await browser.put("/panel/settings", json=payload, headers=headers)
            assert result.status_code == 403
        denied = await browser.put("/panel/settings", json={
            **payload, "settings": {**payload["settings"], "dialogue_enabled": False},
        })
        assert denied.status_code == 403
        assert (await app.state.db.settings()).settings.dialogue_enabled
        assert (await browser.put("/panel/settings", json=payload)).status_code == 200
        assert (await app.state.db.settings()).settings.display_name == "Проверка"
        assert (await browser.put("/panel/settings", json=payload)).status_code == 409
        for path in ("setup", "login", "configuration/scan", "obsidian/scan", "vpn/v1/exchange"):
            assert (await browser.post("/panel/" + path, json={})).status_code == 404
        assert (await browser.put("/api/settings", json=payload)).status_code == 404
        assert (await browser.post("/access/lock", json={})).status_code == 200
        assert (await browser.put("/panel/settings", json=payload)).status_code == 401
        response = await browser.post("/access/unlock", json=PIN)
        browser.headers[WINDOW] = response.json()["window"]
        assert (await browser.put("/panel/settings", json=payload)).status_code == 403
        assert not app.state.sessions.get(browser.headers[WINDOW])


def test_explicit_permissions_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ZARYA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ZARYA_PORTAL_MANAGE", "1")
    monkeypatch.delenv("ZARYA_PORTAL_PERMISSIONS", raising=False)
    assert not Config.from_env().portal_permissions
    for invalid in ("owner", "memory,memory", "memory,", "unknown", "settings, owner"):
        monkeypatch.setenv("ZARYA_PORTAL_PERMISSIONS", invalid)
        with pytest.raises(ValueError):
            Config.from_env()
    monkeypatch.setenv("ZARYA_PORTAL_PERMISSIONS", "memory,behavior")
    assert Config.from_env().portal_permissions == {"memory", "behavior"}


async def test_panel_permissions_and_restart_preserve_owner(tmp_path):
    permissions = "behavior memory recorded notifications"
    async with running(tmp_path, permissions=permissions) as (app, browser):
        saved = await app.state.db.settings()
        original = saved.settings.model_copy(update={
            "owner_telegram_id": "12345", "owner_username": "owner", "owner_name": "Тест",
            "persona": "PERSONA_CANARY", "participant_summary_prompt": "SUMMARY_CANARY",
        })
        await app.state.db.update_settings(saved.version, original)
        await login(browser)
        state = (await browser.get("/access/state")).json()
        assert state["permissions"] == sorted(permissions.split())
        browser.headers["X-CSRF-Token"] = state["csrf"]
        snapshot = (await browser.get("/panel/behavior")).json()
        visible = snapshot["settings"]
        assert visible["owner_telegram_id"] == "" and "CANARY" not in str(visible)
        payload = {"expected_version": snapshot["settings_version"], "settings": visible}
        for key, value in (("owner_telegram_id", "999"), ("owner_username", "different"),
                           ("owner_name", "Изменение"), ("persona", "Другое"),
                           ("display_name", "Изменение"), ("dialogue_enabled", False)):
            denied = await browser.put(
                "/panel/settings", json={**payload, "settings": {**visible, key: value}}
            )
            assert denied.status_code == 403
        visible["behavior_enabled"] = True
        result = await browser.put("/panel/settings", json=payload)
        assert result.status_code == 200 and "CANARY" not in result.text
        assert (await app.state.db.settings()).settings == original.model_copy(
            update={"behavior_enabled": True}
        )
        for action in ("delete", "share", "unshare"):
            denied = await browser.post("/panel/memory/facts/1", json={
                "action": action, "expected_version": 1, "bot_id": "999",
            })
            assert denied.status_code == 403
        assert (await browser.post("/panel/dialogues/replay", json={
            "mode": "paid", "run_id": 1, "expected_settings_version": 1,
        })).status_code == 403
        assert (await browser.post("/panel/integrations/vpn-switcher/preview", json={
            "sample": "status", "style": "zarya",
        })).status_code == 403
        for path in ("telegram/access", "behavior/stop"):
            assert (await browser.post("/panel/" + path, json={})).status_code == 404
        assert (await browser.put("/panel/integrations/vpn-switcher", json={})).status_code == 404
        assert await app.state.db.one("SELECT COUNT(*) FROM model_calls") == (0,)
        cookies = httpx.Cookies(browser.cookies)
        headers = dict(browser.headers)
        key = (tmp_path / "portal-token.txt").read_bytes()
    async with running(tmp_path, setup=False) as (app, browser):
        browser.cookies.update(cookies)
        browser.headers.update(headers)
        assert (await browser.get("/panel/settings")).status_code == 401
        assert (await browser.get("/access/state")).status_code == 401
        del browser.headers[WINDOW]
        assert (await browser.get("/access/state")).json() == {"mode": "pin"}
        result = await browser.post("/access/unlock", json=PIN)
        assert result.status_code == 200
        browser.headers[WINDOW] = result.json()["window"]
        assert (await browser.get("/access/state")).json() == {"mode": "open"}
        assert (await browser.put("/panel/settings", json=payload)).status_code == 404
        assert (tmp_path / "portal-token.txt").read_bytes() == key
        assert (await app.state.db.settings()).settings.owner_telegram_id == "12345"


async def test_owner_management_operations_and_access_fences(tmp_path):
    permissions = "memory memory_share recorded integration notifications telegram"
    async with running(tmp_path, permissions=permissions) as (app, browser):
        app.state.telegram.bot = {"id": "999", "username": "synthetic_bot"}
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        async with app.state.db.transaction() as db:
            await db.execute(
                "INSERT INTO telegram_access(bot_id,scope,subject_id,title,state,updated_at) "
                "VALUES('999','private','42','Тест','approved','2026-01-01')"
            )
            await db.execute(
                "INSERT INTO memory_facts(bot_id,chat_id,scope,access_version,sender_id,category,"
                "fact_key,text,provenance,state,created_at,updated_at,reviewed_at) "
                "VALUES('999','42','private',1,'42','interest','test','Рисует','manual',"
                "'active','2026-01-01','2026-01-01',1)"
            )
            await db.execute(
                "INSERT INTO dialogue_runs(bot_id,chat_id,sender_id,message_id,trigger,state,"
                "snapshot,response,created_at) VALUES('999','42','42',1,'name','completed',"
                "?, 'Ответ', '2026-01-01')",
                (json.dumps({"incoming": {"text": "Вопрос", "sender_id": "42", "message_id": 1},
                             "context": [], "instructions": "PRIVATE_CANARY"}),),
            )
        response = await browser.post("/panel/dialogues/replay", json={"run_id": 1})
        assert response.status_code == 200 and response.json()["mode"] == "recorded"
        replayed = await browser.post("/panel/dialogues/replay", json={"run_id": 2})
        assert replayed.status_code == 200 and replayed.json()["mode"] == "recorded"
        assert "PRIVATE_CANARY" not in response.text
        history = (await browser.get("/panel/dialogues")).json()["items"]
        assert {item["mode"] for item in history} == {"recorded", "live"}
        assert (await browser.get("/panel/dialogues/2")).status_code == 200
        assert (await browser.get("/api/dialogues/2")).status_code == 404
        assert (await browser.get("/api/dialogues")).json()["total"] == 1
        mutation = {"bot_id": "999", "expected_version": 1, "action": "share"}
        assert (await browser.post("/panel/memory/facts/1", json=mutation)).status_code == 409
        mutation.update(action="edit", text="Рисует акварелью")
        assert (await browser.post("/panel/memory/facts/1", json=mutation)).status_code == 200
        assert (await browser.post("/panel/memory/facts/1", json=mutation)).status_code == 409
        assert await app.state.db.one("SELECT text FROM memory_facts") == ("Рисует акварелью",)
        assert (await browser.get("/panel/dialogues/1")).status_code == 404
        denied = await browser.post("/panel/dialogues/replay", json={"run_id": 1})
        assert denied.status_code == 404
        integration = (await browser.get("/panel/integrations")).json()[0]
        value = {"revision": integration["revision"], "enabled": False, "style": "short"}
        response = await browser.put("/panel/integrations/vpn-switcher", json=value)
        assert response.status_code == 200 and response.json()["style"] == "short"
        stale = await browser.put("/panel/integrations/vpn-switcher", json=value)
        assert stale.status_code == 409
        response = await browser.post(
            "/panel/integrations/vpn-switcher/preview", json={"sample": "status", "style": "short"}
        )
        assert response.status_code == 200 and response.json()["text"]
        decision = {"bot_id": "999", "scope": "private", "subject_id": "42",
                    "state": "revoked", "expected_version": 1}
        assert (await browser.post("/panel/telegram/access", json=decision)).status_code == 200
        assert (await browser.post("/panel/telegram/access", json=decision)).status_code == 409
        assert await app.state.db.one("SELECT state FROM telegram_access") == ("revoked",)
        assert await app.state.db.one("SELECT COUNT(*) FROM outbox") == (0,)
        assert await app.state.db.one("SELECT COUNT(*) FROM model_calls") == (0,)


async def test_owner_group_controls_and_pilot(tmp_path):
    async with running(tmp_path, permissions="behavior operations telegram stop") as (app, browser):
        app.state.telegram.bot = {"id": "999", "username": "synthetic_bot"}
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        async with app.state.db.transaction() as db:
            await db.execute(
                "INSERT INTO telegram_access(bot_id,scope,subject_id,title,state,updated_at,"
                "message_batches_enabled) VALUES('999','group','-42','Тест','approved',"
                "'2026-01-01',0)"
            )
            await db.execute(
                "INSERT INTO conversation_moods(bot_id,chat_id,tone,intensity,updated_at) "
                "VALUES('999','-42','warm',0.5,1)"
            )
            await db.execute(
                "INSERT INTO outbox(bot_id,chat_id,state,payload,created_at) "
                "VALUES('999','-42','unknown','{}','2026-01-01')"
            )
        batches = {"bot_id": "999", "subject_id": "-42", "expected_version": 1,
                   "expected_enabled": False, "enabled": True}
        result = await browser.put("/panel/telegram/message-batches", json=batches)
        assert result.status_code == 200
        result = await browser.post("/panel/telegram/dismiss", json={"bot_id": "999", "id": 1})
        assert result.status_code == 200
        assert await app.state.db.one("SELECT state FROM outbox") == ("dismissed",)
        group = {"expected_version": 0, "mode": "shadow", "chance_percent": 10}
        result = await browser.put("/panel/behavior/groups/-42", json=group)
        assert result.status_code == 200 and result.json()["chance_percent"] == 10
        result = await browser.post("/panel/behavior/moods/-42/reset", json={"expected_version": 1})
        assert result.status_code == 200
        assert await app.state.db.one("SELECT intensity FROM conversation_moods") == (0,)
        result = await browser.put(
            "/panel/operations/preferences", json={"expected_version": 1, "warning_usd": 2.5}
        )
        assert result.status_code == 200
        result = await browser.put(
            "/panel/operations/reviews/conversation",
            json={"expected_version": 0, "status": "passed", "note": "Тест"},
        )
        assert result.status_code == 200
        saved = await app.state.db.settings()
        await app.state.db.update_settings(saved.version, saved.settings.model_copy(update={
            "owner_telegram_id": "12345", "persona": "PRIVATE_CANARY",
            "participant_summary_prompt": "PRIVATE_CANARY",
        }))
        result = await browser.post("/panel/behavior/stop", json={})
        assert result.status_code == 200
        assert "PRIVATE_CANARY" not in result.text and "12345" not in result.text
        assert not (await app.state.db.settings()).settings.dialogue_enabled


async def test_owner_paid_replay_is_versioned_and_uses_only_fake_model(tmp_path):
    from test_dialogue import FakeModel, private_ready, run_one
    from test_telegram import event

    async with running(tmp_path, permissions="paid") as (app, browser):
        app.state.telegram.bot = {"id": "999", "username": "synthetic_bot"}
        await login(browser)
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        model = FakeModel()
        app.state.dialogue.adapter = model
        store = app.state.telegram_store
        await private_ready(store)
        await store.ingest("999", "zarya_test", [event(2, text="Тестовый вопрос")])
        work = await run_one(app.state.dialogue)
        version = (await app.state.db.settings()).version
        action = {"run_id": work["run_id"], "mode": "paid", "expected_settings_version": version}
        before = await app.state.db.one("SELECT COUNT(*) FROM outbox")
        count = len(model.calls)
        stale = await browser.post(
            "/panel/dialogues/replay", json={**action, "expected_settings_version": version + 1}
        )
        assert stale.status_code == 409 and len(model.calls) == count
        result = await browser.post("/panel/dialogues/replay", json=action)
        assert result.status_code == 200 and result.json()["mode"] == "paid"
        assert len(model.calls) == count + 1
        assert "instructions" not in result.text and "request_id" not in result.text
        assert result.json()["snapshot"]["settings"] == {"reasoning": "low"}
        run = result.json()["id"]
        assert (await browser.get(f"/panel/dialogues/{run}")).status_code == 200
        assert (await browser.get(f"/api/dialogues/{run}")).status_code == 404
        search = await browser.post("/panel/dialogues/search", json={"run_id": run})
        assert search.json()["items"][0]["mode"] == "paid"
        assert await app.state.db.one("SELECT COUNT(*) FROM outbox") == before


def test_diagnostics_only_include_client_fields():
    from zarya.portal import diagnostics

    snapshot = {
        "context_budget": {
            "estimate": 119, "profile_source": "file:///private", "input": "PRIVATE_CANARY",
            "sections": [{"kind": "input", "raw": "PRIVATE_CANARY"}],
        },
        "retrieval": {
            "mode": "graph", "legacy": {
                "facts": [{"id": 1, "version": 2, "reasons": ["recent"], "raw": "PRIVATE_CANARY"}],
            },
        },
        "task_state": {"fields": [{"kind": "question", "raw": "PRIVATE_CANARY"}]},
        "avatar_profile": {"name": "Тест", "path": "PRIVATE_CANARY"},
        "participant_context": {"participants": [{"summaries": {"blocks": [{
            "latency_ms": 300, "usage": {"input_tokens": 6, "raw": "PRIVATE_CANARY"},
        }]}}]},
        "request": "PRIVATE_CANARY",
    }
    visible = diagnostics(snapshot)
    assert "PRIVATE_CANARY" not in str(visible)
    assert "profile_source" not in visible["context_budget"]
    assert visible["context_budget"]["estimate"] == 119
    block = visible["participant_context"]["participants"][0]["summaries"]["blocks"][0]
    assert block["latency_ms"] == 300 and block["usage"] == {"input_tokens": 6}
    assert visible["retrieval"]["legacy"]["facts"][0]["id"] == 1


async def test_panel_preserves_replay_safety_flags_without_private_context(tmp_path):
    async with running(tmp_path, permissions="recorded") as (app, browser):
        await login(browser)
        app.state.telegram.bot = {"id": "999"}
        async with app.state.db.transaction() as db:
            snapshot = {
                "incoming": {"text": "Вопрос"},
                "settings": {"reasoning": "high", "persona": "PRIVATE_CANARY"},
                "group_history": {"messages": ["PRIVATE_CANARY"]},
                "owner": True,
                "context": [
                    {"role": "user", "text": "Ранее", "raw": "PRIVATE_CANARY"},
                    {"role": "system", "text": "PRIVATE_CANARY"},
                ],
                "verbatim_quote": True,
            }
            await db.execute(
                "INSERT INTO dialogue_runs(bot_id,chat_id,sender_id,message_id,trigger,state,"
                "snapshot,response,created_at) VALUES('999','-42','42',1,'name','completed',"
                "?, 'Ответ', '2026-01-01')",
                (json.dumps(snapshot),),
            )
        result = await browser.get("/panel/dialogues/1")
        assert result.status_code == 200 and "PRIVATE_CANARY" not in result.text
        safe = result.json()["snapshot"]
        assert safe["settings"] == {"reasoning": "high"}
        assert safe["uses_group_history"] and safe["verbatim_quote"]
        assert not safe["owner"]
        assert safe["context"] == [{"role": "user", "text": "Ранее"}]
        browser.headers["X-CSRF-Token"] = (await browser.get("/access/state")).json()["csrf"]
        result = await browser.post("/panel/dialogues/replay", json={"run_id": 1})
        assert result.status_code == 409


async def test_panel_research_checks_access_and_sources_before_page_and_detail(tmp_path):
    async with running(tmp_path) as (app, browser):
        await login(browser)
        app.state.telegram.bot = {"id": "999"}
        async with app.state.db.transaction() as db:
            await db.execute(
                "INSERT INTO telegram_access(bot_id,scope,subject_id,title,state,updated_at) "
                "VALUES('999','private','42','Тест','approved','2026-01-01')"
            )
            for state, version, manifest in (
                ("completed", 1, []), ("cancelled", 1, []), ("completed", 2, []),
                ("completed", 1, [{"event_id": 55, "message_id": 42}]),
            ):
                await db.execute(
                    "INSERT INTO research_runs(bot_id,chat_id,scope,access_version,state,mode,"
                    "question,material,manifest,settings_version,model,reasoning,created_at) "
                    "VALUES('999','42','private',?,?,'search','Вопрос','Содержание',?,"
                    "1,'test','low','2026-01-01')",
                    (version, state, json.dumps(manifest)),
                )
        response = await browser.get("/panel/research")
        assert response.status_code == 200 and response.json()["total"] == 1
        assert (await browser.get("/panel/research/1")).status_code == 200
        for ident in (2, 3, 4):
            assert (await browser.get(f"/panel/research/{ident}")).status_code == 404
        async with app.state.db.transaction() as db:
            await db.execute("UPDATE telegram_access SET state='revoked'")
        result = (await browser.get("/panel/research")).json()
        assert result["total"] == 0 and result["chats"] == []
        assert (await browser.get("/panel/research/1")).status_code == 404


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
                ("999", "live", False),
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
            await db.execute("UPDATE dialogue_runs SET state='cancelled' WHERE id=5")
        listing = (await browser.post("/api/dialogues/search", json={"query": "ОТВЕТ"})).json()
        assert listing["total"] == 1
        assert listing["items"][0]["input"] == "Тест"
        assert (await browser.get("/api/dialogues/1")).json() == {
            "created_at": "2026-01-01",
            "messages": ["Вопрос"],
            "response": "Ответ",
        }
        for id_ in (2, 3, 4, 5):
            assert (await browser.get(f"/api/dialogues/{id_}")).status_code == 404
            assert (await browser.get(f"/panel/dialogues/{id_}")).status_code == 404
        result = await browser.get("/panel/dialogues/1")
        assert result.status_code == 200
        assert result.json()["snapshot"]["incoming"]["text"] == "Тест"
        assert "instructions" not in result.text and "internal" not in result.text
        result = await browser.post("/panel/dialogues/search", json={"query": "ОТВЕТ"})
        assert result.json()["total"] == 1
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
    (web.parent / "index.html").write_text(
        '<script src="/assets/index-fixture.js"></script><link href="/assets/index-fixture.css">'
    )
    (web.parent / "assets").mkdir()
    for ext in ("js", "css"):
        (web.parent / "assets" / f"index-fixture.{ext}").write_text(ext)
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
