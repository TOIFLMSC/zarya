import json
import time

import pytest
from test_behavior import enable, result
from test_dialogue import drain
from test_group_history import HistoryModel, chat_message, ready
from test_source_material import answer, deliver
from test_telegram import store_at

from zarya.behavior import BehaviorEngine, policy
from zarya.dialogue import DialogueEngine
from zarya.models import GroupBehaviorUpdate
from zarya.openai_adapter import ModelResult


class Router(HistoryModel):
    audience = "group"
    related = True
    previous = False
    name_audience = "zarya"
    series = ()

    async def generate(self, request):
        if request["text"]["format"]["name"] == "group_history_intent":
            self.calls.append(request)
            data = dict(self.plan, use_history=False, period=None, limit=None)
            body = json.loads(request["input"])
            if "conversation" in body:
                named = body["conversation"]["trigger"] in ("name", "mention")
                data.update(audience=self.name_audience if named else self.audience,
                            related=self.related, previous=self.previous, series=self.series)
            if "question_ids" in body:
                data["addressed_ids"] = body["question_ids"]
            return ModelResult(text=json.dumps(data))
        self.calls.append(request)
        return result(text="Ответ по предыдущей теме")


def post(n, when, text="Новая публикация о поддержке студий и разработчиков игр.", **kwargs):
    return chat_message(n, text, when, forward_origin={"type": "channel"}, **kwargs)


async def setup_group(store, *, batches=True, mode="off"):
    await ready(store, message_batches=batches)
    await enable(store)
    router = Router()
    engine = DialogueEngine(store, router, group_history_offset="+03:00")
    if mode:
        await BehaviorEngine(store).update_policy(
            "999", "-100", GroupBehaviorUpdate(expected_version=0, mode=mode)
        )
    now = int(time.time())
    await store.ingest(
        "999",
        "zarya_test",
        [
            post(2, now, "Первая новость о регулировании блогеров."),
            chat_message(3, "Заря, какие критерии?", now, reply_to_message={"message_id": 2}),
        ],
    )
    await deliver(store, await answer(engine, None, 3), 4)
    router.calls.clear()
    return engine, router


@pytest.mark.parametrize("batches", [True, False])
async def test_two_group_comments_are_not_automatically_addressed(tmp_path, batches):

    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=batches)
        now = int(time.time())
        for n, text, topic in [(5, "Хорошая идея", "Образование"), (8, "Тоже отлично", "Игры")]:
            await store.ingest("999", "zarya_test", [chat_message(n, text, now)])
            await store.ingest(
                "999",
                "zarya_test",
                [
                    chat_message(n + 1, "Чужое сообщение", now, sender=56),
                    post(n + 2, now, topic + ". Отдельный материал из канала."),
                ],
            )
        await drain(engine)
        assert len(router.calls) == 2
        for request, topic in zip(router.calls, ["Образование", "Игры"], strict=True):
            data = json.loads(request["input"])["conversation"]
            assert topic in data["forward"]["text"]
            assert data["last_answer"]["text"] == "Ответ по предыдущей теме"
        assert not await store.db.one("SELECT 1 FROM outbox WHERE state='pending'")
        assert not await store.claim_typing("999")


@pytest.mark.parametrize("related", [True, False])
async def test_same_words_can_address_different_material(tmp_path, related):

    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        router.audience, router.related, router.previous = "zarya", related, not related
        now = int(time.time())
        await store.ingest(
            "999", "zarya_test", [chat_message(5, "Тоже отлично", now), post(6, now)]
        )
        work = await answer(engine, None, 5)
        body = json.loads(work["request"]["input"])
        assert work["reply_id"] == 5
        if related:
            assert "студий" in body["selected_material"]["messages"][0]["text"]
            assert {x["message_id"] for x in work["snapshot"]["source_manifest"]} == {5, 6}
            assert not body["recent_chat"]
        else:
            assert not body.get("selected_material")
            assert "предыдущей теме" in str(body["recent_chat"])


async def test_default_initiative_single_draw_for_pair(tmp_path, monkeypatch):

    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, mode=None)
        async with store.db.transaction() as conn:
            assert (await policy(conn, "999", "-100"))["mode"] == "live"
            await conn.execute("DELETE FROM active_dialogues")
        monkeypatch.setattr("zarya.behavior.random.random", lambda: 0.01)
        now = int(time.time())
        await store.ingest(
            "999", "zarya_test", [chat_message(5, "Тоже отлично", now), post(6, now)]
        )
        work = await answer(engine, None, 5)
        assert work["snapshot"]["behavior"]["mode"] == "live"
        assert (
            "студий"
            in json.loads(work["request"]["input"])["selected_material"]["messages"][0]["text"]
        )
        assert (await store.db.one("SELECT count(*) FROM outbox WHERE state='pending'")) == (1,)
        await drain(engine)
        assert len(router.calls) == 2


@pytest.mark.parametrize("phase", ["intent", "generating", "outbox", "sent", "uncertain"])
async def test_late_forward_replaces_only_a_known_unsent_result(tmp_path, phase):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=False)
        router.audience = "zarya"
        now = int(time.time())
        await store.ingest("999", "zarya_test", [chat_message(5, "Можешь оценить?", now)])
        first = await engine.claim("999")
        assert first["route"] == "group_history_intent"
        if phase == "generating":
            await engine.execute(first)
            started = await engine.claim("999")
            assert started and "run_id" in started
        if phase in {"outbox", "sent"}:
            await engine.execute(first)
            work = await answer(engine, None, 5)
            if phase == "sent":
                await deliver(store, work, 7)
        await store.ingest("999", "zarya_test", [post(6, now)])
        if phase == "intent":
            await engine.execute(first)
        if phase == "generating":
            await engine.finish(started, ModelResult(text="Уже не актуально"), 7)
        if phase == "uncertain":
            from zarya.group_history import finish_intent

            async with store.db.transaction() as conn:
                await finish_intent(conn, first, ModelResult(state="unknown"), 1)
        await drain(engine)
        pending = await store.db.all(
            "SELECT r.snapshot FROM outbox o JOIN dialogue_runs r ON r.job_id=o.job_id "
            "WHERE o.state='pending'"
        )
        if phase in {"sent", "uncertain"}:
            assert pending == []
        else:
            assert len(pending) == 1
            assert {m["message_id"] for m in json.loads(pending[0][0])["source_manifest"]} == {5, 6}


@pytest.mark.parametrize("boundary", ["topic", "author", "late", "own", "reply"])
async def test_forward_does_not_cross_group_boundaries(tmp_path, boundary):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=False)
        now = int(time.time())
        kwargs = {}
        if boundary == "topic":
            kwargs["message_thread_id"] = 123
        if boundary == "author":
            kwargs["sender"] = 88
        if boundary == "reply":
            kwargs["reply_to_message"] = {"message_id": 2}
        items = [chat_message(5, "Очень интересно", now)]
        if boundary == "own":
            items.append(chat_message(6, "Другая тема", now, reply_to_message={"message_id": 2}))
        items.append(post(7, now + (3 if boundary == "late" else 0), **kwargs))
        await store.ingest("999", "zarya_test", items)
        await drain(engine)
        for req in router.calls:
            assert not (json.loads(req["input"]).get("conversation") or {}).get("forward")


async def test_explicit_group_pairs_keep_both_answers_and_revision_checks(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Заря, что думаешь?", now),
                post(6, now),
                chat_message(7, "Заря, а тут?", now),
                post(8, now, "Другой пост про музыку."),
            ],
        )
        first = await answer(engine, None, 5)
        second = await answer(engine, None, 7)
        for work, ids in [(first, {5, 6}), (second, {7, 8})]:
            assert {m["message_id"] for m in work["snapshot"]["source_manifest"]} == ids
        edit = post(8, now, "Отредактированный пост")
        await store.ingest(
            "999", "zarya_test", [{"update_id": 9, "edited_message": edit["message"]}]
        )
        assert not await store.db.one(
            "SELECT 1 FROM outbox WHERE job_id=? AND state='pending'", (second["job_id"],)
        )


async def test_group_router_error_is_quiet(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=False)
        router.audience = "invalid"
        now = int(time.time())
        await store.ingest("999", "zarya_test", [chat_message(5, "А про это?", now), post(6, now)])
        await drain(engine)
        assert len(router.calls) == 1
        assert not await store.db.one("SELECT 1 FROM outbox WHERE state='pending'")


@pytest.mark.parametrize("phase", ["queued", "search_started", "completed", "unknown", "legacy"])
async def test_late_post_never_reuses_research_for_other_material(tmp_path, phase):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=False)
        router.audience = "zarya"
        now = int(time.time())
        await store.ingest("999", "zarya_test", [chat_message(5, "Заря, проверь", now)])
        first = await engine.claim("999")
        await engine.execute(first)
        prior = first["job_id"]
        async with store.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO research_runs(job_id,bot_id,chat_id,scope,access_version,state,"
                "mode,question,material,manifest,settings_version,model,reasoning,created_at) "
                "VALUES (?,'999','-100','group',?,?, 'auto','old','old','[]',1,'gpt-6.2-sol',"
                "'low',datetime('now'))",
                (prior, first["access_version"], "unknown" if phase == "legacy" else phase),
            )
            if phase in {"unknown", "search_started"}:
                await conn.execute(
                    "INSERT INTO model_calls(job_id,provider,model,state,created_at,operation) "
                    "VALUES (?,'openai','gpt-6.2-sol',?,datetime('now'),'research_initial')",
                    (prior, "started" if phase == "search_started" else "unknown"),
                )
        await store.ingest("999", "zarya_test", [post(6, now)])
        if phase == "search_started":
            assert not await engine.claim("999")
            async with store.db.transaction() as conn:
                await conn.execute(
                    "UPDATE model_calls SET state='completed' WHERE job_id=? AND state='started'",
                    (prior,),
                )
        await drain(engine)
        assert (await store.db.one("SELECT state FROM jobs WHERE id=?", (prior,))) == ("cancelled",)
        out = await store.db.one("SELECT job_id FROM outbox WHERE state='pending'")
        if phase in {"unknown", "legacy"}:
            assert not out
        else:
            assert out and out[0] != prior
            assert not await store.db.one("SELECT 1 FROM research_runs WHERE job_id=?", out)


@pytest.mark.parametrize("order", ["direct_first", "implicit_first"])
async def test_mixed_series_does_not_hide_an_explicit_request(tmp_path, order):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        now = int(time.time())
        items = ["Заря, другой вопрос", "Просто делюсь"]
        if order == "implicit_first":
            items.reverse()
        await store.ingest(
            "999", "zarya_test", [chat_message(i, t, now) for i, t in enumerate(items, 5)]
        )
        async with store.db.transaction() as conn:
            await conn.execute("UPDATE text_batches SET ready_at=0")
        await drain(engine)
        rows = await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE state='pending'"
        )
        assert rows == [(5 if order == "direct_first" else 6,)]


@pytest.mark.parametrize("decision", ["group", "unclear", "other"])
async def test_late_material_can_disambiguate_a_quiet_turn(tmp_path, decision):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=False)
        now = int(time.time())
        router.audience = decision
        await store.ingest("999", "zarya_test", [chat_message(5, "Вот ещё пример", now)])
        await drain(engine)
        assert not await store.db.one("SELECT 1 FROM outbox WHERE state='pending'")
        router.audience = "zarya"
        await store.ingest("999", "zarya_test", [post(6, now)])
        work = await answer(engine, None, 5)
        assert {x["message_id"] for x in work["snapshot"]["source_manifest"]} == {5, 6}


async def test_edit_of_comment_before_group_claim_keeps_pair(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        now = int(time.time())
        await store.ingest(
            "999", "zarya_test", [chat_message(5, "Заря, привет", now), post(6, now)]
        )
        assert await store.db.one("SELECT 1 FROM text_batch_members WHERE message_id=5")
        edit = chat_message(5, "Заря, другой вопрос", now)
        await store.ingest(
            "999", "zarya_test", [{"update_id": 7, "edited_message": edit["message"]}]
        )
        work = await answer(engine, None, 5)
        body = json.loads(work["request"]["input"])
        assert "другой вопрос" in body["current_message"]["text"]
        assert body["selected_material"]["messages"][0]["message_id"] == 6


@pytest.mark.parametrize("paired", [False, True])
async def test_edit_leaving_batch_preserves_implicit_audience_and_material(tmp_path, paired):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        now = int(time.time())
        events = [chat_message(5, "Просто делюсь", now)]
        if paired:
            events.append(post(6, now))
        await store.ingest("999", "zarya_test", events)
        assert await store.db.one("SELECT 1 FROM text_batch_members WHERE message_id=5")
        edit = chat_message(5, "Просто делюсь https://example.org", now)
        await store.ingest(
            "999", "zarya_test", [{"update_id": 7, "edited_message": edit["message"]}]
        )
        assert not await store.db.one("SELECT 1 FROM text_batch_members WHERE message_id=5")
        await drain(engine)
        assert not await store.db.one("SELECT 1 FROM outbox WHERE state='pending'")
        assert len(router.calls) == 1
        body = json.loads(router.calls[0]["input"])
        assert "example.org" in body["question"]
        forward = body["conversation"]["forward"]
        if paired:
            assert forward["id"] == 6
        else:
            assert forward is None
