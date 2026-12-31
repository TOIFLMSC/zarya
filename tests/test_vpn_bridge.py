import json
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from zarya.vpn_bridge import Event, Exchange, SwitchResult, VpnBridge, event_text, private_owner


def test_switch_notice_reports_reachability_once():
    event = Event(
        id=1,
        sequence=2,
        at=1_800_000_000,
        kind="switch.finished",
        reason="switch_verified",
        main="Warsaw",
        target="Warsaw",
        offer_id=1,
        result=SwitchResult(health="up", rollback=False, readback=True, restore_to="Frankfurt"),
    )
    assert event_text(event) == (
        "Проверила результат переключения VPN. Основной сервер — Warsaw. "
        "Telegram и YouTube доступны через MAIN."
    )
    assert "Telegram и YouTube доступны через новый маршрут." in (
        event_text(event.model_copy(update={"result": None})) or ""
    )

    rollback = event.model_copy(
        update={
            "reason": "rollback_unconfirmed",
            "main": "Frankfurt",
            "result": SwitchResult(
                health="unknown", rollback=True, readback=True, restore_to="Frankfurt"
            ),
        }
    )
    assert event_text(rollback) == (
        "Проверила результат переключения VPN. Основной сервер — Frankfurt. "
        "Откат не подтверждён. Цель отката: Frankfurt. "
        "Доступность Telegram и YouTube через MAIN не подтверждена."
    )


async def test_integrations_settings_and_preview(tmp_path):
    from test_app import running, setup

    async with running(tmp_path) as (_, client):
        assert (await client.get("/api/integrations")).status_code == 401
        await setup(client, tmp_path)
        rows = (await client.get("/api/integrations")).json()
        vpn = rows[0]
        assert vpn["id"] == "vpn-switcher" and vpn["enabled"]
        assert vpn["style"] == "zarya" and not vpn["configured"]
        body = {"revision": vpn["revision"], "enabled": False, "style": "short"}
        assert (await client.put("/api/integrations/vpn-switcher", json=body)).status_code == 200
        assert (await client.put("/api/integrations/vpn-switcher", json=body)).status_code == 409
        preview = await client.post(
            "/api/integrations/vpn-switcher/preview", json={"sample": "offer", "style": "short"}
        )
        assert preview.status_code == 200 and preview.json()["button"]


def offer_packet(now, owner):
    return json.dumps({
        "source": "stand", "owner": owner, "receipt": None, "events": [],
        "snapshot": {
            "sequence": 1, "event_head": 0, "observed": now, "valid_until": now + 120,
            "main": "Frankfurt", "health": "up", "writable": True,
            "offer": {"id": 1, "revision": "a" * 32, "from": "Frankfurt", "to": "Warsaw"},
        },
    }).encode()


@pytest.mark.parametrize("reply", ["ready", "expired", "contradiction", "timeout"])
async def test_offer_message_and_label_share_one_model_call(tmp_path, reply):
    from zarya.database import Database
    from zarya.models import Settings
    from zarya.openai_adapter import ModelResult
    from zarya.vpn_copy import VpnCopy

    now, owner = 1_800_000_000, "1234"
    clock = [now]
    db = Database(tmp_path / "state.sqlite")
    tg = Telegram()
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner, owner_name="Андрей").model_dump_json(),),
            )
        adapter = AsyncMock()
        text = (
            "Переход уже выполнен. {{facts}}" if reply == "contradiction" else "Андрей, {{facts}}"
        )
        adapter.generate.return_value = ModelResult(
            text=json.dumps({"text": text, "button": "Да, переключить"}),
            usage={"input_tokens": 80, "output_tokens": 20},
        )
        if reply == "timeout":
            adapter.generate.side_effect = TimeoutError
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: clock[0])
        bridge.copy = VpnCopy(db, adapter, lambda: clock[0])
        await bridge.exchange(offer_packet(now, owner))
        assert not await bridge.deliver("42", tg)
        if reply == "expired":
            clock[0] += 4
        else:
            assert await bridge.copy.work("42")
        assert await bridge.deliver("42", tg)
        assert await bridge.deliver("42", tg)
        assert not await bridge.copy.work()
        assert adapter.generate.await_count == (0 if reply == "expired" else 1)
        assert "Warsaw" in tg.sends[0][1]
        assert tg.edits[0][2] == tg.sends[0][1]
        assert tg.edits[0][3].startswith("vpn1:")
        assert tg.edits[0][4] == ("Да, переключить" if reply == "ready" else "Подтвердить переход")
        assert "уже выполнен" not in tg.sends[0][1]
        ledger = await db.one("SELECT state,cost_usd FROM model_calls WHERE operation='vpn_copy'")
        if reply == "expired":
            assert ledger is None
        elif reply == "timeout":
            assert ledger == ("unknown", None)
        else:
            assert ledger and ledger[0] == ("completed" if reply == "ready" else "invalid")
            assert ledger[1] > 0
        from zarya.operations import Operations

        summary = await Operations(db).overview(bot="42")
        assert summary["summary"]["calls"] == (0 if reply == "expired" else 1)
        if reply == "ready":
            snapshot = json.loads(offer_packet(now, owner))
            snapshot["snapshot"].update(sequence=2, writable=False)
            await bridge.exchange(json.dumps(snapshot).encode())
            assert await bridge.deliver("42", tg) and tg.edits[-1][3] is None
            assert not await bridge.copy.work("42")
            assert adapter.generate.await_count == 1
    finally:
        await db.close()


async def test_copy_worker_does_not_start_model_after_ledger_lock_delay(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from zarya.database import Database
    from zarya.models import Settings
    from zarya.openai_adapter import ModelResult
    from zarya.vpn_copy import VpnCopy

    now, owner = 1_800_000_000, "1234"
    clock = [now]
    db = Database(tmp_path / "vpn.sqlite")
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: clock[0])
        adapter = AsyncMock()
        adapter.generate.return_value = ModelResult(text='{"text":"{{facts}}","button":null}')
        bridge.copy = VpnCopy(db, adapter, lambda: clock[0])
        await bridge.exchange(offer_packet(now, owner))
        assert not await bridge.deliver("42", Telegram())
        original = db.transaction
        elapsed = iter((0, 4))

        @asynccontextmanager
        async def delayed():
            async with original() as conn:
                clock[0] += next(elapsed, 0)
                yield conn

        monkeypatch.setattr(db, "transaction", delayed)
        assert await bridge.copy.work("42")
        adapter.generate.assert_not_called()
        assert (await db.one("SELECT COUNT(*) FROM model_calls"))[0] == 0
    finally:
        await db.close()


@pytest.mark.parametrize("issued", [False, True])
async def test_pause_cannot_reactivate_an_old_button(tmp_path, issued):
    from test_app import running, setup

    from zarya.models import Settings
    from zarya.vpn_copy import preferences

    async with running(tmp_path) as (app, client):
        await setup(client, tmp_path)
        db = app.state.db
        now, owner = 1_800_000_000, "1234"
        tg = Telegram()
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: now)
        await bridge.exchange(offer_packet(now, owner))
        assert await bridge.deliver("42", tg)
        assert await bridge.deliver("42", tg)
        old_token = tg.edits[-1][3]
        q = {"data": old_token, "from": {"id": 1234},
             "message": {"chat": {"id": 1234, "type": "private"}, "message_id": 1}}
        async with db.transaction() as conn:
            assert "Передаю" in await bridge.callback(conn, "42", q)
        if issued:
            assert (await bridge.exchange(offer_packet(now, owner)))["command"]
        for revision, enabled in ((1, False), (2, True)):
            saved = await client.put("/api/integrations/vpn-switcher", json={
                "revision": revision, "enabled": enabled, "style": "short",
            })
            assert saved.status_code == 200
            async with db.transaction() as conn:
                assert "приостановлена" in await bridge.callback(conn, "42", q)
                assert (await bridge.connection(conn, await preferences(conn)))["fresh"]
        await bridge.exchange(offer_packet(now, owner))
        async with db.transaction() as conn:
            assert "неактуально" in await bridge.callback(conn, "42", q)
        assert await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == 1 and tg.edits[-1][3] != old_token
        assert len(tg.sends) == 1
        async with db.transaction() as conn:
            reply = await bridge.callback(conn, "42", dict(q, data=tg.edits[-1][3]))
        assert ("уже передаётся" if issued else "Передаю") in reply
        response = await bridge.exchange(offer_packet(now, owner))
        assert bool(response["command"]) is not issued


async def test_resume_suppression_does_not_cross_sources(tmp_path):
    from zarya.database import Database
    from zarya.models import Settings

    now, owner = 1_800_000_000, "1234"
    db = Database(tmp_path / "vpn.sqlite")
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )
            await conn.execute("UPDATE vpn_preferences SET awaiting_snapshot=1 WHERE id=1")
        packet = json.loads(offer_packet(now, owner))
        packet["snapshot"]["event_head"] = 500
        await VpnBridge(db, "stand", "x" * 32, lambda: now).exchange(
            json.dumps(packet).encode()
        )
        packet["source"] = "second"
        packet["snapshot"]["event_head"] = 1
        packet["events"] = [{
            "id": 1, "sequence": 1, "at": now, "kind": "incident.closed",
            "reason": "main_recovered", "main": "Frankfurt", "target": "Frankfurt", "offer_id": 0,
        }]
        bridge = VpnBridge(db, "second", "x" * 32, lambda: now)
        assert (await bridge.exchange(json.dumps(packet).encode()))["ack"] == 1
        assert await db.one("SELECT 1 FROM vpn_notices WHERE source='second' AND key='event:1'")
    finally:
        await db.close()


async def test_pause_during_rate_limit_does_not_requeue_notice(tmp_path):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage
    from test_app import running, setup

    from zarya.models import Settings

    async with running(tmp_path) as (app, client):
        await setup(client, tmp_path)
        db = app.state.db
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id="1234").model_dump_json(),),
            )
            await conn.execute(
                "INSERT INTO vpn_notices(source,key,owner,text) "
                "VALUES ('stand','event:1','1234','text')"
            )
        bridge = VpnBridge(db, "stand", "x" * 32)

        async def send(owner, text, thread):
            response = await client.put("/api/integrations/vpn-switcher", json={
                "revision": 1, "enabled": False, "style": "short",
            })
            assert response.status_code == 200
            raise TelegramRetryAfter(SendMessage(chat_id=int(owner), text=text), "pause", 1)

        tg = Telegram()
        tg.send = send
        with pytest.raises(TelegramRetryAfter):
            await bridge.deliver("42", tg)
        assert not await bridge.deliver("42", tg)
        assert (await db.one("SELECT attempted FROM vpn_notices"))[0] == 1


def test_owner_and_bounded_contract():
    now = int(time.time())
    request = {
        "source": "stand",
        "owner": "9007199254740993",
        "snapshot": {
            "sequence": 1,
            "event_head": 0,
            "observed": now,
            "valid_until": now + 1800,
            "main": "Frankfurt",
            "health": "up",
            "writable": True,
            "offer": None,
        },
        "events": [],
        "receipt": None,
    }
    assert Exchange.model_validate(request).owner == "9007199254740993"
    owner = request["owner"]
    msg = {"chat": {"id": int(owner), "type": "private"}}
    assert private_owner(msg, {"id": int(owner)}, owner)
    assert not private_owner(msg, {"id": 17}, owner)
    assert not private_owner(
        {"chat": {"id": int(owner), "type": "group"}}, {"id": int(owner)}, owner
    )
    assert VpnBridge


class Telegram:
    def __init__(self):
        self.sends = []
        self.edits = []
        self.unknown_send = False
        self.failed_edit = False

    async def send(self, chat_id, text, thread_id):
        self.sends.append((chat_id, text))
        if self.unknown_send:
            raise TimeoutError
        return len(self.sends)

    async def vpn_edit(self, chat, message, text, callback, label="Подтвердить переход"):
        if self.failed_edit:
            raise TimeoutError
        self.edits.append((chat, message, text, callback, label))

    async def vpn_answer(self, callback, text):
        pass


@pytest.fixture
async def incident_bridge(tmp_path):
    from zarya.database import Database
    from zarya.models import Settings

    db = Database(tmp_path / "vpn.sqlite")
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id="1234").model_dump_json(),),
            )
        yield VpnBridge(db, "stand", "x" * 32, lambda: 1_800_000_000)
    finally:
        await db.close()


def incident_packet(events, health, head=None):
    packet = json.loads(offer_packet(1_800_000_000, "1234"))
    head = head or events[-1][0]
    packet["snapshot"].update(sequence=head, health=health, event_head=head, offer=None)
    packet["events"] = [
        {
            "id": eid, "sequence": eid, "at": 1_800_000_000,
            "kind": kind, "reason": reason, "main": "Frankfurt", "target": "Не определён",
            "offer_id": incident,
        }
        for eid, kind, reason, incident in events
    ]
    return json.dumps(packet).encode()


@pytest.mark.parametrize("reason", ["route_unknown", "router_unavailable"])
@pytest.mark.parametrize("split", [False, True])
async def test_resolved_diagnostic_keeps_history_without_notices(incident_bridge, reason, split):
    bridge = incident_bridge
    tg = Telegram()
    opening = (1, "incident.opened", reason, 1)
    closing = (2, "incident.closed", "main_healthy", 1)
    if split:
        assert (await bridge.exchange(incident_packet([opening], "unknown")))["ack"] == 1
        packet = incident_packet([closing], "up")
    else:
        packet = incident_packet([opening, closing], "up")
    assert (await bridge.exchange(packet))["ack"] == 2
    assert (await bridge.exchange(packet))["ack"] == 2
    assert not await bridge.deliver("42", tg)
    assert not tg.sends
    assert (await bridge.db.one("SELECT COUNT(*) FROM vpn_events"))[0] == 2
    assert (await bridge.db.one("SELECT COUNT(*) FROM vpn_notices"))[0] == 0


@pytest.mark.parametrize("health", ["up", "unknown"])
async def test_diagnostic_awaits_batched_history_but_real_failure_does_not(incident_bridge, health):
    bridge = incident_bridge
    tg = Telegram()
    events = [(1, "incident.opened", "main_failed", 1), (2, "incident.closed", "main_healthy", 1)]
    events.extend((i, "offer.revoked", "main_changed", i) for i in range(3, 20))
    events.append((20, "incident.opened", "route_unknown", 20))
    assert (await bridge.exchange(incident_packet(events, health, head=21)))["ack"] == 20
    assert await bridge.deliver("42", tg)
    assert await bridge.deliver("42", tg)
    assert not await bridge.deliver("42", tg)
    assert "не прошёл проверку" in tg.sends[0][1]
    assert "снова работает" in tg.sends[1][1]
    closing = (21, "incident.closed", "main_healthy", 20)
    assert (await bridge.exchange(incident_packet([closing], health)))["ack"] == 21
    assert not await bridge.deliver("42", tg)
    assert (await bridge.db.one("SELECT COUNT(*) FROM vpn_notices WHERE attempted=0"))[0] == 0


@pytest.mark.parametrize("reason, detail", [
    ("route_unknown", "маршрут"),
    ("router_unavailable", "роутер"),
])
async def test_sent_diagnostic_gets_verification_recovery(incident_bridge, reason, detail):
    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", reason, 1)], "unknown"))
    assert await bridge.deliver("42", tg)
    assert detail in tg.sends[0][1].lower()
    assert "не прошёл проверку" not in tg.sends[0][1]
    await bridge.exchange(incident_packet([(2, "incident.closed", "main_healthy", 1)], "up"))
    assert await bridge.deliver("42", tg)
    assert "подтверждена" in tg.sends[1][1]
    assert "снова работает" not in tg.sends[1][1]
    assert not await bridge.deliver("42", tg)


@pytest.mark.parametrize("warned", [True, False])
async def test_confirmed_failure_survives_recovery_and_replay(incident_bridge, warned):
    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    if warned:
        assert await bridge.deliver("42", tg)
        tg.sends.clear()
    packet = incident_packet([
        (2, "incident.confirmed", "main_failed", 1),
        (3, "incident.confirmed", "main_failed", 1),
        (4, "incident.closed", "main_healthy", 1),
    ], "up")
    assert (await bridge.exchange(packet))["ack"] == 4
    assert (await bridge.exchange(packet))["ack"] == 4
    assert await bridge.deliver("42", tg)
    assert await bridge.deliver("42", tg)
    assert not await bridge.deliver("42", tg)
    assert "не прошёл проверку" in tg.sends[0][1]
    assert "снова работает" in tg.sends[1][1]


@pytest.mark.parametrize("error", [TelegramForbiddenError, TelegramBadRequest])
async def test_rejected_diagnostic_cannot_trigger_recovery(incident_bridge, error):
    from aiogram.methods import SendMessage

    bridge = incident_bridge
    tg = Telegram()
    opening = (1, "incident.opened", "route_unknown", 1)
    await bridge.exchange(incident_packet([opening], "unknown"))
    rejected = AsyncMock()
    rejected.send.side_effect = error(SendMessage(chat_id=1234, text="diagnostic"), "rejected")
    with pytest.raises(error):
        await bridge.deliver("42", rejected)
    assert not await bridge.deliver("42", tg)
    await bridge.exchange(incident_packet([(2, "incident.closed", "main_healthy", 1)], "up"))
    assert not await bridge.deliver("42", tg)
    assert not tg.sends
    assert (await bridge.db.one("SELECT COUNT(*) FROM vpn_events"))[0] == 2


async def test_ambiguous_diagnostic_keeps_claim_without_retry(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    tg.unknown_send = True
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    with pytest.raises(TimeoutError):
        await bridge.deliver("42", tg)
    tg.unknown_send = False
    assert not await bridge.deliver("42", tg)
    assert len(tg.sends) == 1
    assert (await bridge.db.one("SELECT attempted FROM vpn_notices"))[0] == 1


async def test_rate_limited_diagnostic_retries_if_still_active(incident_bridge):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    rejected = AsyncMock()
    rejected.send.side_effect = TelegramRetryAfter(
        SendMessage(chat_id=1234, text="diagnostic"), "retry", 1
    )
    with pytest.raises(TelegramRetryAfter):
        await bridge.deliver("42", rejected)
    assert await bridge.deliver("42", tg)
    assert not await bridge.deliver("42", tg)
    assert len(tg.sends) == 1


async def test_diagnostic_rate_limit_during_recovery_cancels_both(incident_bridge):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))

    async def reject(owner, text, thread):
        await bridge.exchange(incident_packet([(2, "incident.closed", "main_healthy", 1)], "up"))
        raise TelegramRetryAfter(SendMessage(chat_id=int(owner), text=text), "retry", 1)

    with pytest.raises(TelegramRetryAfter):
        await bridge.deliver("42", AsyncMock(send=reject))
    assert not await bridge.deliver("42", tg)
    assert not tg.sends


async def test_diagnostic_does_not_block_failure_in_unfinished_batch(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    events = [(1, "incident.opened", "route_unknown", 1)]
    events.extend((i, "offer.revoked", "main_changed", i) for i in range(2, 20))
    events.append((20, "incident.confirmed", "main_failed", 1))
    await bridge.exchange(incident_packet(events, "up", head=21))
    assert await bridge.deliver("42", tg)
    assert "не прошёл проверку" in tg.sends[0][1]
    assert not await bridge.deliver("42", tg)
    closing = (21, "incident.closed", "main_healthy", 1)
    await bridge.exchange(incident_packet([closing], "up"))
    assert await bridge.deliver("42", tg)
    assert "снова работает" in tg.sends[1][1]


async def test_diagnostic_resumed_after_pause_has_no_unpaired_recovery(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    async with bridge.db.transaction() as conn:
        await conn.execute("UPDATE vpn_notices SET attempted=1")
        await conn.execute("UPDATE vpn_preferences SET awaiting_snapshot=1,generation=2")
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    await bridge.exchange(incident_packet([(2, "incident.closed", "main_healthy", 1)], "up"))
    assert not await bridge.deliver("42", tg)
    assert not tg.sends


async def test_diagnostic_reconciles_legacy_queue_after_restart(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    await bridge.exchange(incident_packet([(1, "incident.opened", "route_unknown", 1)], "unknown"))
    async with bridge.db.transaction() as conn:
        await conn.execute("UPDATE vpn_notices SET text='Основной маршрут VPN не прошёл проверку.'")
    restarted = VpnBridge(bridge.db, "stand", "x" * 32, bridge.clock)
    assert await restarted.deliver("42", tg)
    assert "Не удалось проверить" in tg.sends[0][1]
    await restarted.exchange(incident_packet([(2, "incident.closed", "main_healthy", 1)], "up"))
    assert await restarted.deliver("42", tg)
    assert "подтверждена" in tg.sends[1][1]


async def test_legacy_down_without_confirmation_keeps_diagnostic(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    opening = (1, "incident.opened", "router_unavailable", 1)
    await bridge.exchange(incident_packet([opening], "down"))
    assert await bridge.deliver("42", tg)
    assert "данных" in tg.sends[0][1].lower()
    assert "роутер недоступен" not in tg.sends[0][1].lower()


async def test_waiting_diagnostic_delivered_when_history_catches_up(incident_bridge):
    bridge = incident_bridge
    tg = Telegram()
    opening = (1, "incident.opened", "route_unknown", 1)
    await bridge.exchange(incident_packet([opening], "unknown", head=2))
    assert not await bridge.deliver("42", tg)
    await bridge.exchange(incident_packet([(2, "offer.revoked", "main_changed", 2)], "unknown"))
    assert await bridge.deliver("42", tg)
    assert "Не удалось проверить" in tg.sends[0][1]


async def test_offer_reuses_message_after_restart_and_old_callback_is_stale(tmp_path):
    import json

    from zarya.database import Database
    from zarya.models import Settings
    from zarya.telegram_store import TelegramStore
    from zarya.vpn_bridge import ExchangeConflict

    owner = "9007199254740993"
    db = Database(tmp_path / "state.sqlite")
    tg = Telegram()
    now = 1_800_000_000
    tick = [now]
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )

        def payload(sequence, offer, events=(), receipt=None, *, writable=True, head=1):
            return json.dumps(
                {
                    "source": "stand",
                    "owner": owner,
                    "receipt": receipt,
                    "snapshot": {
                        "sequence": sequence,
                        "event_head": head,
                        "observed": now,
                        "valid_until": now + 1800,
                        "main": "Frankfurt",
                        "health": "up",
                        "writable": writable,
                        "offer": {
                            "id": 1,
                            "revision": "a" * 32,
                            "from": "Frankfurt",
                            "to": "Warsaw",
                        }
                        if offer
                        else None,
                    },
                    "events": list(events),
                }
            ).encode()

        opened = {
            "id": 1,
            "sequence": 1,
            "at": now,
            "kind": "offer.opened",
            "reason": "favorite_available",
            "main": "Frankfurt",
            "target": "Warsaw",
            "offer_id": 1,
        }
        revoked = dict(
            opened, id=2, sequence=3, kind="offer.revoked", reason="candidate_unavailable"
        )
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: tick[0])
        first = payload(1, True, [opened])
        assert await bridge.exchange(first) == {"ack": 1, "command": None}
        assert await bridge.exchange(first) == {"ack": 1, "command": None}
        assert await bridge.deliver("42", tg)
        assert len(tg.sends) == 1 and not tg.edits
        assert await bridge.deliver("42", tg)
        original = tg.edits[-1]
        assert original[1] == 1 and original[3].startswith("vpn1:")
        await bridge.exchange(payload(2, True))
        assert not await bridge.deliver("42", tg)
        assert len(tg.sends) == 1 and len(tg.edits) == 1
        await bridge.exchange(payload(3, True, writable=False))
        assert await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == original[1] and tg.edits[-1][3] is None
        await bridge.exchange(payload(4, True))
        assert await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == original[1] and tg.edits[-1][3] == original[3]

        def press(update_id, *, actor=owner, msg=1, chat_type="private"):
            return {
                "update_id": update_id,
                "callback_query": {
                    "id": str(update_id),
                    "from": {"id": int(actor)},
                    "data": original[3],
                    "message": {"message_id": msg, "chat": {"id": int(owner), "type": chat_type}},
                },
            }

        inbox = TelegramStore(db)
        for i, update in enumerate(
            [press(1, actor="24"), press(2, msg=7), press(3, chat_type="group")]
        ):
            assert await inbox.ingest("42", "test_bot", [update], bridge), i
        assert (await bridge.exchange(payload(4, True)))["command"] is None
        assert await inbox.ingest("42", "test_bot", [press(4)], bridge) == [
            ("4", "Передаю подтверждение на ПК.")
        ]
        assert not await inbox.ingest("42", "test_bot", [press(4)], bridge)
        response = await bridge.exchange(payload(4, True))
        command = response["command"]
        assert command and command["owner"] == owner
        assert (await bridge.exchange(payload(4, True)))["command"] == command
        receipt = {"id": command["id"], "status": "accepted"}
        assert (await bridge.exchange(payload(4, True, receipt=receipt)))["command"] is None
        assert (await bridge.exchange(payload(4, True, receipt=receipt)))["command"] is None
        assert await inbox.ingest("42", "test_bot", [press(5)], bridge)
        waiting = (await bridge.exchange(payload(4, True)))["command"]
        assert waiting
        tick[0] += 61
        assert (await bridge.exchange(payload(4, True)))["command"] is None
        assert await db.one("SELECT result FROM vpn_commands WHERE id=?", (waiting["id"],)) == (
            "stale",
        )

        # A fresh projection may arrive before its revocation event in a backlog.
        await bridge.exchange(payload(5, False, head=2))
        assert await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == original[1] and tg.edits[-1][3] is None
        assert "больше неактуально" in tg.edits[-1][2]

        tg.failed_edit = True
        await bridge.exchange(payload(5, False, [dict(revoked, sequence=5)], head=2))
        import pytest

        with pytest.raises(TimeoutError):
            await bridge.deliver("42", tg)
        await db.close()
        await db.open()
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: tick[0])
        with pytest.raises(ExchangeConflict):
            await bridge.exchange(first)
        tg.failed_edit = False
        assert await bridge.deliver("42", tg)
        edited = tg.edits[-1]
        assert edited[0:2] == original[0:2]
        assert edited[3] is None
        assert "Избранный узел Warsaw недоступен" in edited[2]
        assert len(tg.sends) == 1
        assert await TelegramStore(db).ingest("42", "test_bot", [press(6)], bridge) == [
            ("6", "Предложение уже неактуально.")
        ]
    finally:
        await db.close()


async def test_expiry_and_ambiguous_send_cannot_reanimate_old_offer(tmp_path):
    import json

    import pytest

    from zarya.database import Database
    from zarya.models import Settings

    owner = "1001"
    now = 1_800_000_000
    tick = [now]
    db = Database(tmp_path / "state.sqlite")
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )
        tg = Telegram()
        tg.unknown_send = True
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: tick[0])

        def body(seq, node):
            return json.dumps(
                {
                    "source": "stand",
                    "owner": owner,
                    "events": [],
                    "receipt": None,
                    "snapshot": {
                        "sequence": seq,
                        "event_head": 0,
                        "observed": now,
                        "valid_until": now + 1800,
                        "main": "Frankfurt",
                        "health": "up",
                        "writable": True,
                        "offer": {"id": seq, "revision": "a" * 32, "from": "Frankfurt", "to": node}
                        if node
                        else None,
                    },
                }
            ).encode()

        await bridge.exchange(body(1, "Warsaw"))
        with pytest.raises(TimeoutError):
            await bridge.deliver("42", tg)
        tg.unknown_send = False
        assert not await bridge.deliver("42", tg)
        assert len(tg.sends) == 1 and not tg.edits
        await bridge.exchange(body(2, None))
        assert not await bridge.deliver("42", tg)
        await bridge.exchange(body(3, "Amsterdam"))
        await bridge.deliver("42", tg)
        await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == 2 and tg.edits[-1][3]
        tick[0] += 46
        await bridge.deliver("42", tg)
        assert tg.edits[-1][1] == 2 and tg.edits[-1][3] is None
    finally:
        await db.close()


def test_machine_endpoint_keeps_panel_boundary(tmp_path):
    from fastapi.testclient import TestClient

    from zarya.app import create_app
    from zarya.config import Config
    from zarya.vpn_bridge import PATH

    token = "test-bearer-for-the-stand-only-000"
    remote = "https://zarya.invalid"
    app = create_app(Config(tmp_path, tmp_path / "web", vpn_source="stand", vpn_token=token))
    with TestClient(app, base_url=remote) as client:
        assert client.get("/healthz").status_code == 400
        assert client.post(PATH, json={}).status_code == 401
        auth = {"Authorization": "Bearer " + token}
        assert client.post(PATH, json={}, headers=auth | {"Origin": remote}).status_code == 401
        assert client.post(PATH, json={"untrusted": token}, headers=auth).json() == {
            "detail": "invalid payload"
        }
        assert (
            client.post(
                PATH, content=b"x" * 32769, headers=auth | {"Content-Type": "application/json"}
            ).status_code
            == 413
        )


async def test_durable_acceptance_wins_over_timeout_during_reconnect(tmp_path):
    import json

    from zarya.database import Database
    from zarya.models import Settings

    now = 1_800_000_000
    owner = "1234"
    db = Database(tmp_path / "zarya.sqlite")
    await db.open()
    try:
        async with db.transaction() as conn:
            await conn.execute(
                "UPDATE settings SET document=?",
                (Settings(owner_telegram_id=owner).model_dump_json(),),
            )
            await conn.execute(
                "INSERT INTO vpn_commands "
                "(id,source,bot,owner,offer_id,revision,expires) VALUES (?,?,?,?,?,?,?)",
                ("test_command", "stand", "42", owner, 1, "a" * 32, now - 1),
            )
        bridge = VpnBridge(db, "stand", "x" * 32, lambda: now)
        body = {
            "source": "stand",
            "owner": owner,
            "receipt": None,
            "events": [],
            "snapshot": {
                "sequence": 2,
                "event_head": 1,
                "observed": now,
                "valid_until": now + 1800,
                "main": "Warsaw",
                "health": "up",
                "writable": True,
                "offer": None,
            },
        }
        assert (await bridge.exchange(json.dumps(body).encode()))["command"] is None
        assert await db.one("SELECT result FROM vpn_commands", ()) == (None,)
        body["events"].append(
            {
                "id": 1,
                "sequence": 2,
                "at": now - 2,
                "kind": "offer.accepted",
                "reason": "owner_approved",
                "main": "Frankfurt",
                "target": "Warsaw",
                "offer_id": 1,
                "command": "test_command",
            }
        )
        assert (await bridge.exchange(json.dumps(body).encode()))["ack"] == 1
        assert await db.one("SELECT result FROM vpn_commands", ()) == ("accepted",)
    finally:
        await db.close()
