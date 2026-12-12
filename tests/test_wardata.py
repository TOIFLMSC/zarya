import json
import os
from uuid import uuid4

import pytest
from test_dialogue import FakeModel, private_ready, run_one
from test_telegram import event, store_at

from zarya.dialogue import DialogueEngine
from zarya.dialogue_logic import direct_trigger
from zarya.openai_adapter import ModelResult
from zarya.research import ResearchEngine
from zarya.research_intent import archive_command
from zarya.wardata import Archive, Intent


async def test_group_command_has_priority(tmp_path, monkeypatch):
    from test_group_history import make_ready, ready

    monkeypatch.delenv("ZARYA_WARDATA", raising=False)
    async with store_at(tmp_path) as store:
        await ready(store)
        await make_ready(store)
        model = FakeModel()
        engine = DialogueEngine(store, model, group_history_offset="+03:00")
        engine.research = ResearchEngine(store, model)
        await store.ingest("999", "zarya_test", [event(2, -100, "/archive@zarya_test 2025-05-23")])
        assert await engine.claim("999") == {"skip": True}
        work = await engine.research.claim("999")
        assert work and work["mode"] == "archive"
        await engine.research.execute(work)
        assert not model.calls


async def test_command_does_not_send_handles(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    configure(tmp_path, monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(Archive, "send", send)
    async with store_at(tmp_path) as store:
        _, research, _, work = await start(store, "/archive 2025-05-23 @private")
        await research.execute(work)
        send.assert_not_called()


@pytest.mark.parametrize("status", [429, 503, 403, 410])
async def test_transport_status(tmp_path, monkeypatch, status):
    from unittest.mock import MagicMock

    import aiohttp

    from zarya.wardata import Expired

    configure(tmp_path, monkeypatch)
    (tmp_path / "service").write_text("synthetic")
    request = MagicMock()
    request.return_value.__aenter__.return_value.status = status
    monkeypatch.setattr(aiohttp.ClientSession, "request", request)
    archive = Archive(tmp_path, "a" * 32, 1)
    expected = OSError if status in {429, 503} else Expired if status == 410 else ValueError
    with pytest.raises(expected):
        await archive.send("GET", "/v1/years", "test")


def test_bot_at_end_is_not_a_private_mention():
    from zarya.archive_research import addressed_data

    msg = {"text": "🌿 @zarya_test", "entities": [{"offset": 3, "length": 11, "type": "mention"}]}
    assert not addressed_data(msg, "Zarya_test")
    assert addressed_data(msg, "other")


async def test_telegram_entities_are_private(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    configure(tmp_path, monkeypatch)
    send = AsyncMock()
    monkeypatch.setattr(Archive, "send", send)
    async with store_at(tmp_path) as store:
        await private_ready(store)
        await store.ingest(
            "999",
            "zarya_test",
            [
                event(
                    2,
                    text="/archive 2025-05-23 Алексей Участник",
                    entities=[
                        {"type": "text_mention", "offset": 20, "length": 16, "user": {"id": 42}}
                    ],
                )
            ],
        )
        model = FakeModel()
        engine = DialogueEngine(store, model)
        engine.research = ResearchEngine(store, model)
        assert await engine.claim("999") == {"skip": True}
        await engine.research.execute(await engine.research.claim("999"))
        send.assert_not_called()


@pytest.mark.parametrize("date_field", ["published", "event", "mentioned"])
async def test_resume_after_classification(tmp_path, monkeypatch, date_field):
    import asyncio

    configure(tmp_path, monkeypatch)
    attempts = 0

    async def years(self, method, path, key, body=None):
        nonlocal attempts
        assert path == "/v1/years?date_field=" + date_field
        attempts += 1
        if attempts == 1:
            raise asyncio.CancelledError
        return [2025]

    monkeypatch.setattr(Archive, "send", years)
    async with store_at(tmp_path) as store:
        _, research, model, work = await start(store, "/archive каждый год 29 февраля")
        model.result = ModelResult(
            text=json.dumps(
                dict(
                    route="archive",
                    subject="",
                    dates=["02-29"],
                    date_field=date_field,
                    modality=None,
                    all_years=True,
                    mode="selection",
                    missing="",
                )
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await research.execute(work)
        await research.recover("999")
        await research.execute(await research.claim("999"))
        assert len(model.calls) == 1 and attempts == 2
        assert (await store.db.one("SELECT state FROM research_runs"))[0] == "completed"


def test_address_and_dates():
    def trigger(text):
        return direct_trigger(event(1, -100, text)["message"], "999", "zarya_test", "Заря")

    assert trigger("/archive@Zarya_test 2025-05-23") == "mention"
    assert trigger("/archive@other Заря") == "other_addressee"
    assert not archive_command({"text": "/archive", "forward_date": 123})
    assert not archive_command(
        {"text": "/archive", "entities": [{"offset": 0, "length": 8, "type": "code"}]}
    )
    assert not archive_command({"caption": "/archive"})
    query = Intent(
        route="archive",
        dates=["02-29"],
        all_years=True,
        subject="",
        mode="selection",
        date_field="published",
        modality=None,
        missing="",
    ).query([2023, 2024, 2025])
    assert query["scope"]["dates"] == [{"from": "2024-02-29", "until": "2024-03-01"}]
    event_query = Intent(
        route="archive",
        dates=["2025-05-23"],
        all_years=False,
        subject="выставка",
        mode="selection",
        date_field="event",
        modality="reported",
        missing="",
    ).query([])
    assert event_query["match"]["same_event"] and event_query["match"]["modality"] == "reported"


def configure(tmp_path, monkeypatch):
    cfg = tmp_path / "test-config.json"
    cfg.write_text(
        json.dumps(
            {"directory": str(tmp_path), "contextual": True, "recipients": {"999/42/2": "a" * 32}}
        )
    )
    (tmp_path / "bridge").write_text("fixture")
    monkeypatch.setenv("ZARYA_WARDATA", str(cfg))


async def start(store, question):
    await private_ready(store)
    await store.ingest("999", "zarya_test", [event(2, text=question)])
    model = FakeModel(ModelResult(text="Выставка открыта."))
    dialogue = DialogueEngine(store, model)
    research = ResearchEngine(store, model)
    dialogue.research = research
    assert await dialogue.claim("999") == {"skip": True}
    work = await research.claim("999")
    assert work and work["mode"] == "archive"
    return dialogue, research, model, work


@pytest.mark.parametrize(
    "failure", ["", "missing", "timeout", "edit", "long", "interrupted", "expired", "empty"]
)
async def test_pages(tmp_path, monkeypatch, failure):
    configure(tmp_path, monkeypatch)
    rid = str(uuid4())
    ack = set()
    total = 521 if failure == "long" else 0 if failure == "empty" else 101
    status = {"state": "ready", "counts": {"yes": total, "uncertain": 0}, "id": rid}
    if failure == "empty":
        status.update(state="partial", coverage={"history_gaps": [1]})
    keys = set()

    async def send(self, method, path, key, body=None):
        if path == "/v1/selections":
            keys.add(key)
            assert body["match"]["text"] == "выставка"
            assert body["scope"]["dates"] == [{"from": "2025-05-23", "until": "2025-05-24"}]
            assert "999" not in json.dumps(body)
            if failure == "timeout":
                raise TimeoutError
            return status
        if method == "DELETE":
            return {}
        if "/items?" in path:
            pos = int(path.split("=")[-1] or "0")
            if failure == "edit" and not pos:
                msg = event(2, text="исправлено")["message"]
                await store.ingest("999", "zarya_test", [{"update_id": 3, "edited_message": msg}])
            if failure == "interrupted" and pos == 80:
                raise TimeoutError
            if failure == "expired" and pos == 20 and len(keys) == 1:
                from zarya.wardata import Expired

                ack.clear()
                status["id"] = str(uuid4())
                raise Expired
            end = min(total, pos + 10)
            return {
                **status,
                "items": [
                    dict(
                        ordinal=i,
                        revision=i,
                        post_id=i,
                        source="Афиша",
                        published_at="2025-05-23",
                        excerpt="Пост" + str(i if failure == "long" else i // 2),
                        url="https://t.me/c/12/123",
                    )
                    for i in range(pos + 1, end + 1)
                ],
                "next_cursor": str(end) if end < total and failure != "missing" else None,
            }
        if path.endswith("/ack"):
            ack.update(body["ordinals"])
            return {}
        return {**status, "acknowledged": len(ack)}

    monkeypatch.setattr(Archive, "send", send)
    async with store_at(tmp_path) as store:
        dialogue, research, model, work = await start(store, "/archive 2025-05-23 «выставка»")
        await research.execute(work)
        if failure == "edit":
            assert not ack
            assert (await store.db.one("SELECT state FROM research_runs"))[0] == "cancelled"
            return
        await run_one(dialogue)
        research_data = json.loads(model.calls[-1]["input"])["research"]
        assert not model.calls[-1].get("tools")
        analysis = research_data["analysis"]
        if failure == "timeout":
            assert "недоступен" in analysis["notice"]
        elif failure == "long":
            assert len(ack) == analysis["read"] == 521
            assert analysis["sampled"] and len(research_data["sources"]) == 500
        elif failure == "expired":
            assert len(keys) == 2
            assert len(ack) == analysis["read"] == 101
        elif failure == "empty":
            assert (
                "истории"
                in json.loads((await store.db.one("SELECT payload FROM outbox"))[0])["text"]
            )
        elif failure == "interrupted":
            assert (
                analysis["partial"]
                and analysis["read"] == 80
                and "80 из 101" in analysis["summary"]
            )
        elif failure == "missing":
            assert analysis["partial"] and analysis["read"] == 10
        else:
            assert len(ack) == analysis["read"] == 101
            assert len(research_data["sources"]) == 51
            assert "t.me/c/" not in json.dumps(research_data)
            assert "101 из 101" in (await store.db.one("SELECT payload FROM outbox"))[0]
            sent = await store.claim_delivery("999")
            await store.delivery_result(sent["id"], "sent", message_id=3)
            monkeypatch.delenv("ZARYA_WARDATA")
            assert not await store.db.one("SELECT 1 FROM recent_messages WHERE role='assistant'")
            await store.ingest("999", "zarya_test", [event(4, text="Привет")])
            await run_one(dialogue)
            assert "Выставка открыта" not in json.dumps(
                json.loads(model.calls[-1]["input"]), ensure_ascii=False
            )


def test_repost_citations_and_match():
    from zarya.research_logic import research_answer_text
    from zarya.wardata import reduce_page

    state = {"seen": {}, "groups": {}, "last": 0, "sources": [], "truncated": False}
    rows = [
        dict(
            ordinal=i,
            post_id=i,
            revision=i,
            published_at="2025-05-23",
            url=f"https://t.me/newsitem/{i}",
            excerpt="пост",
        )
        for i in [1, 2]
    ]
    reduce_page(state, rows)
    assert len(state["sources"]) == 1
    text = research_answer_text(
        "[S1] [S2]",
        dict(
            mode="archive",
            sources=state["sources"],
            analysis=dict(selection="abc", summary="Публикации"),
        ),
        True,
    )
    assert all(r["url"] in text for r in rows)


@pytest.mark.parametrize("route", ["clarify", "normal", "invalid", "unknown", "unbound"])
async def test_context(tmp_path, monkeypatch, route):
    configure(tmp_path, monkeypatch)
    async with store_at(tmp_path) as store:
        dialogue, research, model, work = await start(
            store, "Что было 23 мая?" if route == "clarify" else "Привет, Заря"
        )
        model.result = ModelResult(
            text=json.dumps(
                dict(
                    route=route,
                    subject="",
                    dates=[],
                    date_field="published",
                    modality=None,
                    all_years=False,
                    mode="selection",
                    missing="год",
                )
            )
        )
        if route == "unknown":
            model.result = ModelResult(state="unknown", error="timeout")
        if route == "unbound":
            monkeypatch.delenv("ZARYA_WARDATA")
        await research.execute(work)
        if route != "unbound":
            assert not model.calls[0].get("tools")
        model.result = ModelResult(text="Комментарий")
        await run_one(dialogue)
        data = json.loads(model.calls[-1]["input"])
        if route != "clarify":
            assert "research" not in data
            assert not await store.db.one("SELECT 1 FROM research_runs WHERE mode='archive'")
            assert (
                await store.db.one(
                    "SELECT count(*) FROM model_calls WHERE operation='archive_route'"
                )
            )[0] == (0 if route == "unbound" else 1)
        else:
            assert "год" in data["research"]["analysis"]["notice"]
            await store.ingest("999", "zarya_test", [event(3, text="2024 и 2025")])
            assert await dialogue.claim("999") == {"skip": True}
            next_job = await research.claim("999")
            assert json.loads(next_job["material"])["previous"] == "Что было 23 мая?"


@pytest.mark.skipif(not os.getenv("WARDATA_TEST_CONFIG"), reason="requires isolated WarData")
async def test_two_services(tmp_path, monkeypatch):
    monkeypatch.setenv("ZARYA_WARDATA", os.environ["WARDATA_TEST_CONFIG"])
    async with store_at(tmp_path) as store:
        dialogue, research, model, work = await start(store, "/archive 2025-05-24 экспозиция")
        await research.execute(work)
        await run_one(dialogue)
        result = json.loads(model.calls[-1]["input"])["research"]
        assert result["analysis"]["read"] == 1 and "Север" in result["sources"][0]["text"]
        assert "1 из 1" in (await store.db.one("SELECT payload FROM outbox"))[0]
