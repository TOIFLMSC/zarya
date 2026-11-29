import time

from zarya.vpn_bridge import Exchange, VpnBridge, private_owner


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

    async def vpn_edit(self, chat, message, text, callback):
        if self.failed_edit:
            raise TimeoutError
        self.edits.append((chat, message, text, callback))

    async def vpn_answer(self, callback, text):
        pass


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
                "INSERT INTO vpn_commands VALUES (?,?,?,?,?,?,?,NULL)",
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
