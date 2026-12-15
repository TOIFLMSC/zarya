import json
import time

import pytest
from test_dialogue import drain
from test_group_history import HistoryModel, answer_group, chat_message, make_ready, ready
from test_group_routing import post, setup_group
from test_source_material import deliver
from test_telegram import store_at

from zarya.dialogue import DialogueEngine
from zarya.openai_adapter import ModelResult


@pytest.mark.parametrize("audience", ["group", "unclear", "zarya"])
async def test_same_name_needs_audience_before_answer(tmp_path, audience):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        router.name_audience = audience
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Как Заря", now),
                chat_message(6, "А дальше разберёмся", now + 3),
            ],
        )
        await make_ready(store)
        await drain(engine)
        body = json.loads(router.calls[0]["input"])
        assert body["conversation"]["neighbours"][-1]["id"] == 6
        replies = await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE state='pending'"
        )
        assert replies == ([(5,)] if audience == "zarya" else [])


async def test_later_words_go_to_both_models_and_are_revision_bound(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        router.audience = "zarya"
        router.series = [6, 7, 8]
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Я читаю", now),
                chat_message(6, "и пытаюсь понять", now + 3),
                chat_message(7, "чужая фраза", now + 4, sender=66),
                chat_message(8, "какой из них?", now + 11),
            ],
        )
        work = await answer_group(store, engine, None, 5)
        data = json.loads(work["request"]["input"])
        assert [m["id"] for m in data["conversation_neighbours"] if m["in_series"]] == [6, 8]
        assert data["current_message"]["message_id"] == 5
        assert work["reply_id"] == 5
        edit = chat_message(6, "Изменилось", now + 3)
        await store.ingest(
            "999", "zarya_test", [{"update_id": 9, "edited_message": edit["message"]}]
        )
        assert not await store.claim_delivery("999")


class Discussion(HistoryModel):
    def __init__(self):
        super().__init__()
        self.plan.update(assessment=True, attribution=False, period="recent", limit=None)
        self.sources = [{"message_id": 2, "speaker": 1}, {"message_id": 3, "speaker": 2}]

    async def generate(self, request):
        if request["text"]["format"]["name"] == "group_history_assessment":
            self.calls.append(request)
            return ModelResult(
                text=json.dumps(
                    {"sources": self.sources, "opinion": "Аня убедительнее, она проверила."}
                )
            )
        return await super().generate(request)


async def exchange(store, model, *, same=False):
    await ready(store)
    engine = DialogueEngine(store, model, group_history_offset="+03:00")
    now = int(time.time())
    await store.ingest(
        "999",
        "zarya_test",
        [
            chat_message(2, "Проверила на тесте, работает.", now, sender=71, name="Аня"),
            chat_message(
                3,
                "Уверен, что не заработает.",
                now,
                sender=72,
                name="Аня" if same else "Илья",
                reply_to_message={"message_id": 2},
            ),
            chat_message(4, "Заря, кто из них убедительнее?", now),
        ],
    )
    work = await answer_group(store, engine, None, 4)
    text = await store.db.all(
        "SELECT json_extract(payload,'$.text') FROM outbox WHERE job_id=? ORDER BY part_index",
        (work["job_id"],),
    )
    return engine, work, " ".join(item[0] for item in text)


async def test_assessment_has_names_replies_and_independent_verification(tmp_path):
    async with store_at(tmp_path) as store:
        model = Discussion()
        engine, work, text = await exchange(store, model)
        req = json.loads(work["request"]["input"])
        assert req["participants"] == {"1": "Аня", "2": "Илья"}
        assert req["messages"][1]["reply_to"] == 2
        assert text.startswith("Аня убедительнее")
        assert model.calls[-1]["text"]["format"]["name"] == "group_history_audit"
        assert "Аня убедительнее" in model.calls[-1]["input"]
        snap = await store.db.settings()
        replay = await engine.replay(work["run_id"], "paid", snap.version)
        assert replay["state"] == "completed"
        assert model.calls[-2]["text"]["format"]["name"] == "group_history_assessment"


@pytest.mark.parametrize("problem", ["ambiguous", "rejected", "one_side"])
async def test_no_unsupported_verdict(tmp_path, problem):
    async with store_at(tmp_path) as store:
        model = Discussion()
        if problem == "rejected":
            model.approved = []
        if problem == "one_side":
            model.sources = model.sources[:1]
        _, _, text = await exchange(store, model, same=problem == "ambiguous")
        assert "убедительнее" not in text


async def test_bad_quote_has_one_bounded_repair_and_separate_ledger(tmp_path):
    async with store_at(tmp_path) as store:
        model = HistoryModel()
        model.quote = "Неверная цитата"
        original = model.generate

        async def fix(request):
            if request["text"]["format"]["name"] == "group_history_answer" and any(
                r["text"]["format"]["name"] == "group_history_answer" for r in model.calls
            ):
                model.quote = "Проверила на тесте"
            return await original(request)

        model.generate = fix
        _, work, text = await exchange(store, model)
        assert "Проверила на тесте" in text
        rows = await store.db.all(
            "SELECT operation,state FROM model_calls WHERE job_id=? ORDER BY id", (work["job_id"],)
        )
        assert rows[-2:] == [
            ("group_history_repair", "completed"),
            ("group_history_audit", "completed"),
        ]
        assert await store.db.one(
            "SELECT json_extract(snapshot,'$.group_history.diagnostics.draft_error') "
            "FROM dialogue_runs WHERE id=?",
            (work["run_id"],),
        ) == ("quote",)


@pytest.mark.parametrize("unknown", [True, False])
async def test_failed_correction_is_bounded_and_not_replayed_on_restart(tmp_path, unknown):
    async with store_at(tmp_path) as store:
        model = HistoryModel()
        model.forge_author = True
        original = model.generate

        async def broken(request):
            if unknown and "repair" in json.loads(request["input"]):
                raise TimeoutError
            return await original(request)

        model.generate = broken
        engine, work, text = await exchange(store, model)
        assert "сверить" in text
        await store.recover("999")
        await drain(engine)
        assert await store.db.all(
            "SELECT operation,state FROM model_calls WHERE job_id=? "
            "AND operation IN ('group_history_repair','group_history_audit')",
            (work["job_id"],),
        ) == [("group_history_repair", "unknown" if unknown else "invalid")]


async def test_one_answer_for_two_fragments_but_not_for_a_new_direct_question(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        router.audience = "zarya"
        router.series = [6, 7]
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Что ты думаешь", now),
                chat_message(6, "про вторую часть?", now + 3),
                chat_message(7, "Заря, а что с первой?", now + 6),
            ],
        )
        await make_ready(store)
        await drain(engine)
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE state='pending' "
            "ORDER BY id"
        ) == [(5,), (7,)]


async def test_new_fragment_during_positive_continuation_can_change_audience(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        now = int(time.time())
        await store.ingest("999", "zarya_test", [chat_message(5, "Я про это", now)])
        await make_ready(store)
        work = await engine.claim("999")
        router.audience = "zarya"
        await store.ingest("999", "zarya_test", [chat_message(6, "Вам ребята", now + 3)])
        await engine.execute(work)
        router.audience = "other"
        await make_ready(store)
        await drain(engine)
        assert json.loads(router.calls[1]["input"])["conversation"]["neighbours"][-1]["id"] == 6
        assert not await store.db.one("SELECT 1 FROM outbox WHERE state='pending'")


async def test_mixed_series_only_replies_to_selected_question(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        settings = await store.db.settings()
        await store.db.update_settings(
            settings.version, settings.settings.model_copy(update={"research_enabled": False})
        )
        now = int(time.time())
        original = router.generate

        async def choose(request):
            if request["text"]["format"]["name"] == "message_batch":
                assert [
                    x["message_id"] for x in json.loads(request["input"])["current_messages"]
                ] == [6]
                return ModelResult(
                    text=json.dumps(
                        {"answers": [{"reply_to": 6, "covers": [6], "text": "Второй ответ"}]}
                    )
                )
            result = await original(request)
            return ModelResult(text=json.dumps({**json.loads(result.text), "addressed_ids": [6]}))

        router.generate = choose
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Как Заря вчера", now),
                chat_message(6, "Заря, что скажешь?", now + 1),
            ],
        )
        await make_ready(store)
        await drain(engine)
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE state='pending'"
        ) == [(6,)]


async def test_explicit_quote_stays_local_with_group_router_enabled(tmp_path):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store)
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(
                    5,
                    "Заря, процитируй это сообщение дословно.",
                    int(time.time()),
                    reply_to_message={"message_id": 3},
                ),
            ],
        )
        await make_ready(store)
        await drain(engine)
        assert not router.calls
        assert await store.db.one(
            "SELECT json_extract(payload,'$.text') FROM outbox WHERE state='pending'"
        ) == ("Заря, какие критерии?",)


@pytest.mark.parametrize("phase", ["sent", "pending", "preflight", "generating"])
@pytest.mark.parametrize("batches", [True, False])
async def test_late_post_on_covered_fragment_preserves_one_reply(tmp_path, phase, batches):
    async with store_at(tmp_path) as store:
        engine, router = await setup_group(store, batches=batches)
        router.audience, router.series = "zarya", [6]
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(5, "Как тебе", now - 3),
                chat_message(6, "вот это?", now),
            ],
        )
        if phase in {"preflight", "generating"}:
            await make_ready(store)
            await engine.execute(await engine.claim("999"))
            started = await engine.claim("999")
            assert started["series_events"]
            if phase == "preflight":
                await store.ingest("999", "zarya_test", [post(7, now)])
            else:
                original = router.generate

                async def arrive_during_call(request):
                    router.generate = original
                    await store.ingest("999", "zarya_test", [post(7, now)])
                    return await original(request)

                router.generate = arrive_during_call
            await engine.execute(started)
        else:
            work = await answer_group(store, engine, None, 5)
            if phase == "sent":
                await deliver(store, work, 8)
            await store.ingest("999", "zarya_test", [post(7, now)])
        await drain(engine)
        rows = await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE state='pending'"
        )
        assert rows == ([] if phase == "sent" else [(6,)])
        if phase != "sent":
            assert "студий" in router.calls[-1]["input"]


async def test_assessment_audit_sees_reply_anchor_outside_claimed_sources(tmp_path):
    async with store_at(tmp_path) as store:
        await ready(store)
        model = Discussion()
        model.approved = []
        engine = DialogueEngine(store, model, group_history_offset="+03:00")
        now = int(time.time())
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "В первый раз прошло", now, sender=71, name="Аня"),
                chat_message(
                    3,
                    "Я сомневаюсь",
                    now,
                    sender=72,
                    name="Илья",
                    reply_to_message={"message_id": 2},
                ),
                chat_message(4, "А теперь нет", now, sender=71, name="Аня"),
                chat_message(
                    5,
                    "У меня стабильно",
                    now,
                    sender=72,
                    name="Илья",
                    reply_to_message={"message_id": 4},
                ),
                chat_message(6, "Заря, кто тут прав?", now, reply_to_message={"message_id": 5}),
            ],
        )
        await answer_group(store, engine, None, 6)
        audit = json.loads(model.calls[-1]["input"])
        assert audit["anchor_id"] == 5
        assert audit["anchor"]["text"] == "У меня стабильно"
        assert audit["anchor"]["reply_to"] == 4
        assert audit["anchor"]["speaker_name"] == "Илья"
        assert audit["anchor_parent"]["text"] == "А теперь нет"
