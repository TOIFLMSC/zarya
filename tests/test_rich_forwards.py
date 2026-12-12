"""Telegram forwards bind the author's question to the chosen post."""

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from test_dialogue import FakeModel, drain, private_ready
from test_photos import PhotoTransport, VisionModel, analyze, photo, ready
from test_research import Fetch, ResearchModel
from test_source_material import answer, deliver
from test_telegram import event, store_at

from zarya.dialogue import DialogueEngine
from zarya.memory import MemoryEngine
from zarya.openai_adapter import ModelResult
from zarya.photos import PhotoEngine
from zarya.research import ResearchEngine
from zarya.research_intent import expects_post_comment, needs_forwarded_text
from zarya.telegram_content import content_text
from zarya.telegram_runtime import AiogramTransport

ASK = "тут большой пост, можешь его содержание немного ужать"
BODY = "Новый пост про сюжет игры и её героев."
OLD = "Старый пост про Ялту"
UNREADABLE = "Не получилось прочитать пересланный пост"
USDT_QUESTION = "Реально будут брать НДС при покупке USDT? Я заплачу за 1000 как за 1220?"
GROUP_ASK = "Давай комментарии, Заря"
GROUP_NAMED_SUBJECT = "Дай комментарий, Заря, по поводу закрытия стадиона"
GROUP_CAPTION = "Тарифы биржи на вывод BTC. Подробности"
GROUP_URL = "https://example.org/tariffs"


class ForwardRelationModel:
    def __init__(self, relation, result=None, *, adapter=None):
        self.adapter = adapter or FakeModel(result or ModelResult(text="Ответ."))
        self.relation = relation
        self.relations = []

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    async def generate(self, request):
        if request.get("text", {}).get("format", {}).get("name") == "forward_relation":
            self.relations.append(request)
            return ModelResult(text=json.dumps({"relation": self.relation}))
        return await self.adapter.generate(request)


async def choose_forward_relation(dialogue):
    work = await dialogue.claim("999")
    assert work and work.get("route") == "forward_relation"
    await dialogue.execute(work)


@pytest.mark.parametrize(
    ("text", "post_text", "relation"),
    [
        ("Можешь кратенько тезисы из поста", BODY, "together"),
        ("Сколько стоит вывод BTC на этой бирже?", "Тарифы биржи на вывод BTC.", "together"),
        ("Сколько стоит вывод BTC на этой бирже?", "Правила провоза багажа.", "separate"),
    ],
    ids=["summary", "related", "unrelated"],
)
async def test_pending_private_forward_lets_model_decide_relation(
    tmp_path, text, post_text, relation
):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel(relation)
        engine = DialogueEngine(store, model)
        await store.ingest("999", "zarya_test", [event(2, text=OLD)])
        await drain(engine)
        model.calls.clear()
        date = int(time.time())
        await store.ingest("999", "zarya_test", [event(3, text=text, date=date)])
        await store.ingest(
            "999", "zarya_test",
            [event(4, text=post_text, date=date, forward_origin={"type": "channel"})],
        )
        await drain(engine)
        assert len(model.relations) == 1
        probe = model.relations[0]
        assert not probe.get("tools")
        body = json.loads(probe["input"])
        assert body == {
            "comment": {"message_id": 3, "text": text},
            "forward": {"message_id": 4, "text": post_text},
        }
        requests = [json.loads(call["input"]) for call in model.calls]
        if relation == "together":
            (request,) = requests
            assert request["current_message"]["text"] == text
            assert request["selected_material"]["messages"][0]["message_id"] == 4
        else:
            first, second = requests
            assert first["current_message"]["message_id"] == 3
            assert "selected_material" not in first
            assert second["selected_material"]["messages"][0]["message_id"] == 4
        replies = await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox "
            "WHERE json_extract(payload,'$.reply_id') IN (3,4) ORDER BY id"
        )
        assert replies == ([(3,)] if relation == "together" else [(3,), (4,)])


async def test_interrupted_forward_relation_is_not_retried(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel("together")
        engine = DialogueEngine(store, model)
        await store.ingest(
            "999", "zarya_test",
            [event(2, text=ASK), event(3, text=BODY, forward_origin={"type": "channel"})],
        )
        work = await engine.claim("999")
        assert work and work.get("route") == "forward_relation"
        await store.recover("999")
        await drain(engine)
        assert not model.relations
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox ORDER BY id"
        ) == [(2,), (3,)]
        assert await store.db.one(
            "SELECT state FROM model_calls WHERE operation='forward_relation'"
        ) == ("unknown",)


@pytest.mark.parametrize("stage", ["selecting", "separate"])
async def test_comment_edit_preserves_the_independent_forward(tmp_path, stage):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel("separate")
        engine = DialogueEngine(store, model)
        await store.ingest(
            "999",
            "zarya_test",
            [event(2, text="Сколько будет 2 + 2?"),
             event(3, text=BODY, forward_origin={"type": "channel"})],
        )
        if stage == "selecting":
            entered, release = asyncio.Event(), asyncio.Event()
            generate = model.generate

            async def pause(request):
                entered.set()
                await release.wait()
                return await generate(request)

            model.generate = pause
            selector = asyncio.create_task(choose_forward_relation(engine))
            await asyncio.wait_for(entered.wait(), 2)
        else:
            await choose_forward_relation(engine)
        edited = event(4, message_id=2, text="Сколько будет 2 + 3?")["message"]
        await store.ingest("999", "zarya_test", [{"update_id": 4, "edited_message": edited}])
        if stage == "selecting":
            release.set()
            await selector
            model.generate = generate
        await drain(engine)
        assert len(model.relations) == 1
        received = {
            body["current_message"]["message_id"]: body
            for call in model.calls
            for body in (json.loads(call["input"]),)
        }
        assert set(received) == {2, 3}
        assert received[2]["current_message"]["text"] == edited["text"]
        assert "selected_material" not in received[2]
        assert received[3]["selected_material"]["messages"][0]["text"] == BODY
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox ORDER BY id"
        ) == [(2,), (3,)]


@pytest.mark.parametrize("relation", ["together", "separate"])
async def test_private_comment_waits_for_forward_delivered_in_a_later_poll(
    tmp_path, monkeypatch, relation
):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel(relation, ModelResult(text="Тезисы выбранного поста."))
        dialogue = DialogueEngine(store, model)
        await store.ingest("999", "zarya_test", [event(2, text=OLD)])
        await drain(dialogue)
        model.calls.clear()

        received = time.time()
        clock = [received]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        sent = int(received) - 7
        await store.ingest("999", "zarya_test", [event(3, text="саммари плз", date=sent)])
        clock[0] = received + 7.25
        assert await dialogue.claim("999") is None
        assert not model.relations and not model.calls

        clock[0] = received + 7.303
        await store.ingest("999", "zarya_test", [
            event(4, text=BODY, date=sent, forward_origin={"type": "channel"}),
        ])
        await drain(dialogue)
        (classification,) = model.relations
        assert json.loads(classification["input"])["forward"]["text"] == BODY
        requests = [json.loads(request["input"]) for request in model.calls]
        question = requests[0]
        assert question["current_message"]["text"] == "саммари плз"
        if relation == "together":
            (answer,) = requests
        else:
            assert "selected_material" not in question
            _, answer = requests
        assert [item["message_id"] for item in answer["selected_material"]["messages"]] == [4]
        rows = await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox "
            "WHERE json_extract(payload,'$.reply_id') IN (3,4)"
        )
        assert rows == ([(3,)] if relation == "together" else [(3,), (4,)])


@pytest.mark.parametrize("first_stage", ["queued", "generating", "edited_twice"])
async def test_two_private_pairs_answer_their_own_comments(tmp_path, first_stage):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel("together")
        dialogue = DialogueEngine(store, model)
        sent = int(time.time())
        await store.ingest("999", "zarya_test", [
            event(2, text="Кратко?", date=sent),
            event(3, text=BODY, date=sent, forward_origin={"type": "channel"}),
        ])
        await choose_forward_relation(dialogue)
        first_question = "Кратко?"
        if first_stage == "edited_twice":
            for update_id, text in [(4, "Кратко, пожалуйста?"), (5, "В двух словах?")]:
                revised = event(update_id, message_id=2, text=text, date=sent)["message"]
                await store.ingest("999", "zarya_test", [
                    {"update_id": update_id, "edited_message": revised},
                ])
                first_question = text
        work = await dialogue.claim("999") if first_stage == "generating" else None
        await store.ingest("999", "zarya_test", [
            event(6, message_id=4, text="О чём этот пост?", date=sent),
            event(7, message_id=5, text="Состав орбитальной станции.", date=sent,
                  forward_origin={"type": "channel"}),
        ])
        if work:
            await dialogue.execute(work)
        await drain(dialogue)
        requests = [json.loads(request["input"]) for request in model.calls]
        assert [
            (r["current_message"]["text"], r["selected_material"]["messages"][0]["message_id"])
            for r in requests
        ] == [(first_question, 3), ("О чём этот пост?", 5)]
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox ORDER BY id"
        ) == [(2,), (4,)]


async def test_private_wait_expires_after_restart(tmp_path, monkeypatch):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        received = time.time()
        clock = [received]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        await store.ingest("999", "zarya_test", [
            event(2, text="Обычный вопрос.", date=int(received)),
        ])
        await store.recover("999")
        dialogue = DialogueEngine(store, FakeModel())
        clock[0] = received + 11.9
        assert await dialogue.claim("999") is None
        clock[0] = received + 12.01
        assert (await dialogue.claim("999"))["reply_id"] == 2


async def test_edit_keeps_original_private_wait(tmp_path, monkeypatch):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        received = time.time()
        clock = [received]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        sent = int(received)
        await store.ingest("999", "zarya_test", [event(2, text="Тезисы?", date=sent)])
        clock[0] = received + 3
        revised = event(3, message_id=2, text="Тезисы, пожалуйста.", date=sent)["message"]
        await store.ingest("999", "zarya_test", [{"update_id": 3, "edited_message": revised}])
        clock[0] = received + 7.3
        model = ForwardRelationModel("together")
        dialogue = DialogueEngine(store, model)
        assert await dialogue.claim("999") is None
        await store.ingest("999", "zarya_test", [
            event(4, message_id=3, text=BODY, date=sent, forward_origin={"type": "channel"}),
        ])
        await drain(dialogue)
        (request,) = model.calls
        body = json.loads(request["input"])
        assert body["current_message"]["text"] == revised["text"]
        assert body["selected_material"]["messages"][0]["message_id"] == 3


async def test_private_edit_with_direct_link_releases_candidate_pair(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel("together")
        dialogue = DialogueEngine(store, model)
        sent = int(time.time())
        await store.ingest("999", "zarya_test", [
            event(2, text="Тезисы?", date=sent),
            event(3, text=BODY, date=sent, forward_origin={"type": "channel"}),
        ])
        question = "Объясни содержание https://example.org/article"
        revised = event(4, message_id=2, text=question, date=sent)["message"]
        await store.ingest("999", "zarya_test", [{"update_id": 4, "edited_message": revised}])
        await drain(dialogue)
        assert not model.relations
        first, second = [json.loads(request["input"]) for request in model.calls]
        assert first["current_message"]["text"] == question
        assert all(
            m["message_id"] != 3
            for m in first.get("selected_material", {}).get("messages", [])
        )
        assert second["selected_material"]["messages"][0]["message_id"] == 3
        assert await store.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox ORDER BY id"
        ) == [(2,), (3,)]


@pytest.mark.parametrize("extra", [
    {"text": "Что здесь? https://example.org/article"},
    {"text": "Тезисы?", "reply_to_message": {"message_id": 1, "from": {"id": 42}}},
])
async def test_private_selected_source_skips_wait(tmp_path, extra):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        await store.ingest("999", "zarya_test", [event(2, date=int(time.time()), **extra)])
        assert (await DialogueEngine(store, FakeModel()).claim("999"))["reply_id"] == 2


async def test_backlog_private_comment_is_ready_without_waiting_for_a_forward(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        await store.ingest("999", "zarya_test", [event(2, text="Суммируй этот пост")])
        assert await DialogueEngine(store, FakeModel()).claim("999") is not None


def group_post(number, date, **extra):
    post = photo(number, -100, caption=GROUP_CAPTION, file="timetable")
    post["message"].update(
        date=date,
        forward_origin={"type": "channel"},
        caption_entities=[{"type": "text_link", "offset": 0, "length": 1, "url": GROUP_URL}],
        **extra,
    )
    return post


@pytest.mark.parametrize(
    "delivery",
    [
        "one_poll",
        "two_polls",
        "without_batch",
        "edited",
        "edited_after_delivery",
        "mention",
        "related_subject",
    ],
)
async def test_addressed_group_question_binds_forward_with_photo_and_link(tmp_path, delivery):
    date = int(time.time())
    question_text = GROUP_ASK
    question_extra = {}
    caption = GROUP_CAPTION
    if delivery == "mention":
        mention = "@zarya_test"
        question_text = f"{mention}, прокомментируй"
        question_extra["entities"] = [{"type": "mention", "offset": 0, "length": len(mention)}]
    if delivery == "related_subject":
        question_text = GROUP_NAMED_SUBJECT
        caption = "Стала известна причина закрытия стадиона. Подробности"
    question = event(2, -100, question_text, date=date, **question_extra)
    post = group_post(3, date, caption=caption)
    async with store_at(tmp_path) as store:
        await ready(store, -100, message_batches=delivery != "without_batch")
        model = FakeModel(ModelResult(text="Подробности в публикации."))
        fetch = Fetch()
        transport = PhotoTransport()
        dialogue = DialogueEngine(store, model)
        dialogue.photos = photos = PhotoEngine(store, VisionModel(), tmp_path)
        dialogue.research = research = ResearchEngine(store, ResearchModel(), fetch)
        if delivery == "one_poll":
            await store.ingest("999", "zarya_test", [question, post])
        else:
            await store.ingest("999", "zarya_test", [question])
            assert await dialogue.claim("999") is None
            await store.ingest("999", "zarya_test", [post])
        jobs = await store.db.all("SELECT state,payload FROM jobs ORDER BY id")
        assert [(state, json.loads(p)["message_id"]) for state, p in jobs] == [
            ("cancelled", 2),
            ("pending", 3),
        ]
        assert json.loads(jobs[-1][1])["post_question"]["message_id"] == 2
        if delivery == "edited":
            question_text = "Заря, поясни, что меняется в тарифах"
            edited = event(4, -100, question_text, date=date, message_id=2)
            await store.ingest(
                "999", "zarya_test", [{"update_id": 4, "edited_message": edited["message"]}]
            )
        assert await dialogue.claim("999") == {"skip": True}
        await analyze(photos, transport)
        work = await answer(dialogue, research, 2)
        await drain(dialogue)
        body = json.loads(work["request"]["input"])
        assert body["current_message"]["text"] == question_text
        assert caption in body["selected_material"]["messages"][0]["text"]
        assert {r["message_id"] for r in work["snapshot"]["source_manifest"]} == (
            {3} if delivery == "edited" else {2, 3}
        )
        assert transport.downloads == ["timetable"]
        assert fetch.calls == [GROUP_URL] and len(model.calls) == 1
        (payload,) = await store.db.one("SELECT payload FROM outbox")
        assert json.loads(payload)["reply_id"] == 2
        if delivery in {"edited", "edited_after_delivery"}:
            await deliver(store, work, 100)
            if delivery == "edited_after_delivery":
                edited = event(4, -100, "Заря, про тарифы биржи", date=date, message_id=2)
                await store.ingest(
                    "999", "zarya_test", [{"update_id": 4, "edited_message": edited["message"]}]
                )
            followup_text = "Сколько стоит вывод BTC на этой бирже?"
            followup = event(
                5,
                -100,
                followup_text,
                date=date,
                reply_to_message={"message_id": 100, "from": {"id": 999, "is_bot": True}},
            )
            await store.ingest("999", "zarya_test", [followup])
            work = await answer(dialogue, research, 5)
            selected = json.loads(work["request"]["input"])["selected_material"]
            assert selected["messages"][0]["message_id"] == 3
            assert selected["messages"][0]["urls"] == [GROUP_URL]
            stored = await store.db.one(
                "SELECT question,sources FROM research_runs WHERE job_id=?", (work["job_id"],)
            )
            assert stored[0] == followup_text
            assert GROUP_URL in stored[1] and fetch.calls.count(GROUP_URL) == 2


async def test_group_pair_adds_album_tail_to_open_photo_batch(tmp_path):
    date = int(time.time())
    first = group_post(3, date, media_group_id="tariffs")
    tail = photo(4, -100, album="tariffs", file="tariffs-tail")
    async with store_at(tmp_path) as store:
        await ready(store, -100, message_batches=True)
        model = FakeModel(ModelResult(text="Тарифы указаны в посте."))
        vision = VisionModel()
        dialogue = DialogueEngine(store, model)
        dialogue.photos = photos = PhotoEngine(store, vision, tmp_path)
        await store.ingest("999", "zarya_test", [event(2, -100, GROUP_ASK, date=date), first])
        assert await dialogue.claim("999") == {"skip": True}
        await store.ingest("999", "zarya_test", [tail])
        transport = PhotoTransport()
        await analyze(photos, transport)
        assert transport.downloads == ["timetable", "tariffs-tail"] and len(vision.calls) == 1
        work = await answer(dialogue, None, 2)
        assert {r["message_id"] for r in work["snapshot"]["photo_refs"]} == {3, 4}
        assert len(model.calls) == 1
        assert await dialogue.claim("999") is None


@pytest.mark.parametrize(
    "boundary",
    [
        "other_author",
        "other_topic",
        "two_texts",
        "unaddressed",
        "unrelated",
        "named_subject",
        "inline_quote",
        "blockquote_entity",
        "late",
    ],
)
async def test_group_question_does_not_capture_unrelated_forward(tmp_path, boundary):
    date = int(time.time())
    text = {
        "unaddressed": "Давай комментарии",
        "unrelated": "Как пожарить кабачки, Заря?",
        "named_subject": GROUP_NAMED_SUBJECT,
        "inline_quote": f"{GROUP_ASK}\n«Стадион закрывают на ремонт»",
        "blockquote_entity": f"{GROUP_ASK}\nСтадион закрывают на ремонт",
    }.get(boundary, GROUP_ASK)
    question_extra = {"message_thread_id": 8} if boundary == "other_topic" else {}
    if boundary == "blockquote_entity":
        offset = len(GROUP_ASK) + 1
        question_extra["entities"] = [
            {"type": "blockquote", "offset": offset, "length": len(text) - offset}
        ]
    question = event(2, -100, text, date=date, **question_extra)
    post = group_post(4 if boundary == "two_texts" else 3, date + (3 if boundary == "late" else 0))
    if boundary == "other_author":
        post["message"]["from"]["id"] = 43
    if boundary == "other_topic":
        post["message"]["chat"]["is_forum"] = True
        post["message"]["message_thread_id"] = 9
    updates = [question]
    if boundary == "two_texts":
        updates.append(event(3, -100, "Заря, назови цвет неба", date=date))
    updates.append(post)
    async with store_at(tmp_path) as store:
        await ready(store, -100, message_batches=True)
        await store.ingest("999", "zarya_test", updates)
        jobs = await store.db.all("SELECT state,payload FROM jobs ORDER BY id")
        assert all(
            state == "pending" and not json.loads(p).get("post_question") for state, p in jobs
        )
        assert json.loads(jobs[-1][1])["trigger"] == "forwarded"
        if boundary == "two_texts":
            assert await store.db.all(
                "SELECT message_id FROM text_batch_members ORDER BY message_id"
            ) == [(2,), (3,)]


def rich_post(number, *, readable=True):
    blocks = [
        {"type": "heading", "size": 2, "text": {"type": "bold", "text": "Сюжет игры"}},
        {
            "type": "paragraph",
            "text": [
                "Новый пост про ",
                {"type": "italic", "text": ["сюжет игры"]},
                " и ",
                {"type": "url", "text": "её героев", "url": "https://example.org/private"},
                ".",
            ],
        },
        {
            "type": "photo",
            "photo": [
                {"file_id": "UNREAD_IMAGE_ID", "file_unique_id": "image", "width": 1, "height": 1}
            ],
        },
    ]
    post = event(
        number,
        forward_origin={
            "type": "channel",
            "chat": {"id": -100, "type": "channel", "title": "Синтетический канал"},
            "date": 1,
            "message_id": 10,
        },
        rich_message={"blocks": blocks if readable else blocks[-1:]},
    )
    del post["message"]["text"]
    return post


@pytest.mark.parametrize("delivery", ["one_poll", "two_polls", "edited"])
@pytest.mark.parametrize(
    ("question_text", "post_text"),
    [
        (USDT_QUESTION, "Мосбиржа будет взимать НДС 22% со сделок с USDT."),
        ("Сколько стоит вывод BTC на этой бирже?", "Тарифы биржи на вывод BTC."),
        (
            "Когда откроют новую станцию метро?",
            "Открытие новой станции метрополитена состоится в декабре.",
        ),
    ],
)
async def test_private_question_and_forward_read_public_link_and_reply_once(
    tmp_path, delivery, question_text, post_text
):
    article = "https://example.org/exchange-fee"
    date = int(time.time())
    question = event(2, text=question_text, date=date)
    post = event(
        3,
        text=post_text,
        date=date,
        forward_origin={"type": "channel"},
        entities=[{"type": "text_link", "offset": 0, "length": 8, "url": article}],
    )
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel(
            "together", ModelResult(text="Расчёт зависит от условий сделки.")
        )
        fetch = Fetch()
        dialogue = DialogueEngine(store, model)
        dialogue.research = research = ResearchEngine(store, ResearchModel(), fetch)
        if delivery == "one_poll":
            await store.ingest("999", "zarya_test", [question, post])
        else:
            await store.ingest("999", "zarya_test", [question])
            assert await research.claim("999") is None
            await store.ingest("999", "zarya_test", [post])
        if delivery == "edited":
            question_text += " В рублях."
            edited = event(4, message_id=2, text=question_text)
            await store.ingest(
                "999", "zarya_test", [{"update_id": 4, "edited_message": edited["message"]}]
            )
        await choose_forward_relation(dialogue)
        assert await dialogue.claim("999") == {"skip": True}
        lookup = await research.claim("999")
        assert lookup["question"] == question_text and post_text in lookup["material"]
        await research.execute(lookup)
        await answer(dialogue, research, 2)
        await drain(dialogue)
        assert fetch.calls == [article] and len(model.calls) == 1
        body = json.loads(model.calls[0]["input"])
        assert body["current_message"]["text"] == question_text
        assert body["selected_material"]["messages"][0]["text"] == post_text
        (payload,) = await store.db.one("SELECT payload FROM outbox")
        assert json.loads(payload)["reply_id"] == 2
        assert await store.db.all("SELECT message_id FROM dialogue_runs") == [(3,)]


@pytest.mark.parametrize("delivery", ["adjacent", "reply"])
@pytest.mark.parametrize("origin", ["photo", "x_post"])
async def test_selected_post_can_open_a_link_from_its_contents(tmp_path, delivery, origin):
    x_url = "https://x.com/i/status/213060000000000001"
    project_url = "https://example.net/agent-inbox"
    question = "Че там по ссылке Заря?"
    date = int(time.time())
    post = photo(3, caption=x_url)
    post["message"].update(date=date, forward_origin={"type": "channel"})
    x_text = "Новый инструмент для персональных агентов."
    image_text = "Photon\nНовый инструмент для персональных агентов."
    if origin == "photo":
        image_text += "\n" + project_url
    else:
        x_text += "\n" + "\n".join(
            f"https://x.com/i/status/{number}"
            for number in (213060000000000002, 213060000000000003, 213060000000000004)
        ) + "\n" + project_url

    class ProjectFetch(Fetch):
        async def fetch(self, url):
            source = await super().fetch(url)
            if url == x_url:
                return {**source, "coverage": "x_post_text", "text": x_text}
            return {**source, "text": "Agent Inbox даёт агенту телефонный номер."}

    class ChooseLink(ResearchModel):
        async def generate(self, request):
            assert not request.get("tools")
            data = json.loads(request["input"])
            candidate = {"id": 1, "url": project_url, "origin": origin}
            choices = data.get("candidate_links", [])
            return ModelResult(text=json.dumps({
                "mode": "read", "public_question": "",
                **({"link_id": candidate["id"]} if candidate in choices else {}),
            }))

    async with store_at(tmp_path) as store:
        await ready(store)
        model = ForwardRelationModel("together", ModelResult(text="У агента будет номер."))
        fetch = ProjectFetch()
        vision = VisionModel()
        vision.result = ModelResult(text=json.dumps({
            "observations": "Скриншот обсуждения", "visible_text": image_text,
            "interpretation": "", "uncertainty": "",
        }))
        dialogue = DialogueEngine(store, model)
        dialogue.photos = photos = PhotoEngine(store, vision, tmp_path)
        dialogue.research = research = ResearchEngine(store, ChooseLink(), fetch)
        if delivery == "adjacent":
            await store.ingest("999", "zarya_test", [event(2, text=question, date=date), post])
            await choose_forward_relation(dialogue)
            assert await dialogue.claim("999") == {"skip": True}
            await analyze(photos, PhotoTransport())
            question_id = 2
        else:
            await store.ingest("999", "zarya_test", [post])
            await analyze(photos, PhotoTransport())
            await answer(dialogue, research, 3)
            model.calls.clear()
            fetch.calls.clear()
            await store.ingest("999", "zarya_test", [
                event(4, text=question, date=date, reply_to_message=post["message"]),
            ])
            question_id = 4
        assert await dialogue.claim("999") == {"skip": True}
        lookup = await research.claim("999")
        await research.execute(lookup)
        assert fetch.calls == [x_url, project_url]
        work = await answer(dialogue, research, question_id)
        request = json.loads(work["request"]["input"])
        assert len(model.calls) == 1
        assert "телефонный номер" in request["research"]["sources"][1]["text"]
        assert await store.db.all(
            "SELECT json_extract(payload, '$.reply_id') FROM outbox WHERE job_id=?",
            (work["job_id"],),
        ) == [(question_id,)]


@pytest.mark.parametrize(
    "operation", [
        "reuse", "refresh", "hosted_refresh", "search", "search_injection", "offline", "expired",
        "expired_during_fetch", "expired_after_refresh", "expired_after_search", "own_photo",
        "study", "source", "short_pricing",
    ],
)
async def test_reply_to_a_delivered_post_answer_uses_validated_sources(tmp_path, operation):
    from zarya import reply_research
    from zarya.research_logic import purge

    x_url = "https://x.com/i/status/213060000000000001"
    project = "https://example.net/agents"
    excerpt = "Agent Inbox подключает агентов к SMS. RETAINED_DETAIL_TEST."
    photo_url = "https://example.org/second"
    standalone = {
        "study": "Проведи исследование и сравни цены Agent Inbox и Twilio.",
        "source": "Найди официальный документ Twilio о сроке хранения SMS.",
    }
    sent_text = "Agent Inbox работает с SMS."
    fresh_text = "Agent Inbox теперь поддерживает звонки."
    if operation == "search_injection":
        sent_text += " PRIVATE_TEST_17"

    class ProjectFetch(Fetch):
        refreshed = False

        async def fetch(self, url):
            source = await super().fetch(url)
            if url == x_url:
                return {**source, "coverage": "x_post_text", "text": f"Agent Inbox: {project}"}
            if operation == "hosted_refresh" and self.refreshed:
                return {**source, "verified_url": url, "url": None, "text": "",
                        "coverage": "unavailable", "error": "http_403"}
            if operation == "expired_during_fetch" and self.refreshed:
                async with store.db.transaction() as conn:
                    await purge(conn, "id=?", (first["snapshot"]["research_id"],))
            return {
                **source, "coverage": "metadata_only",
                "text": fresh_text if self.refreshed else excerpt,
                "title": "Agent Inbox",
            }

    class Choose(ResearchModel):
        def __init__(self):
            super().__init__()
            self.selection = operation
            self.retained = []

        async def generate(self, request):
            if request.get("tools"):
                if operation == "hosted_refresh":
                    self.calls.append(request)
                    return ModelResult(text=json.dumps({
                        "summary": fresh_text,
                        "direct_content_urls": [project],
                        "claims": [{"text": fresh_text, "kind": "fact", "verdict": "supported",
                                    "urls": [project]}],
                    }), search_actions=[
                        {"type": "open_page", "status": "completed", "url": project},
                    ])
                return await super().generate(request)
            data = json.loads(request["input"])
            retained = data.get("retained_sources")
            if retained is not None:
                assert data["previous_answer"] == sent_text
                self.retained.append(retained)
                if operation == "search_injection":
                    return ModelResult(text=json.dumps({
                        "mode": "search", "public_question": data["previous_answer"],
                        "link_id": None,
                    }))
                choice = self.selection
                target = next(source for source in retained if source["url"] == project)
                if choice == "expired":
                    async with store.db.transaction() as conn:
                        await purge(conn, "id=?", (first["snapshot"]["research_id"],))
                search = choice in {
                    "search", "expired_during_fetch", "expired_after_search", "short_pricing",
                }
                focus = "pricing" if choice == "short_pricing" else "channels"
                refresh = choice in {"refresh", "hosted_refresh", "expired", "expired_during_fetch",
                                     "expired_after_refresh", "own_photo"}
                decision = {
                    "mode": "search" if search else "read" if refresh else "reuse",
                    "search_focus": focus if search else None,
                    "search_source_id": target["id"] if search else None,
                    "link_id": target["id"] if refresh else None,
                }
            else:
                link_id = 1
                if operation in standalone and saw_parent:
                    question = standalone[operation]
                    assert data["question"] == question and "previous_answer" not in data
                    return ModelResult(text=json.dumps({
                        "mode": "search", "public_question": question, "link_id": None,
                    }))
                if operation == "own_photo" and saw_parent:
                    link_id = next(
                        (entry["id"] for entry in data["candidate_links"]
                         if entry["url"] == photo_url), None,
                    )
                decision = {"mode": "read", "public_question": "", "link_id": link_id}
            return ModelResult(text=json.dumps(decision))

    async with store_at(tmp_path) as store:
        await ready(store)
        model = ForwardRelationModel("together", ModelResult(text=sent_text))
        saw_parent = False
        fetch, choose = ProjectFetch(), Choose()
        dialogue = DialogueEngine(store, model)
        dialogue.research = research = ResearchEngine(store, choose, fetch)
        date = int(time.time())
        await store.ingest("999", "zarya_test", [
            event(2, text="Заря, что там по ссылке?", date=date),
            event(3, text=x_url, date=date, forward_origin={"type": "channel"}),
        ])
        first = await answer(dialogue, research, 2)
        assert fetch.calls == [x_url, project]
        await deliver(store, first, 4)
        saw_parent = True
        fetch.calls.clear()
        fetch.refreshed = True
        question = {
            "reuse": "А что она делает?",
            "refresh": "Открой сайт ещё раз и скажи, что она делает.",
            "hosted_refresh": "Открой сайт ещё раз и скажи, что она делает.",
            "search": "А какие каналы поддерживает сейчас? Проверь.",
            "search_injection": "А что говорят в независимых источниках?",
            "short_pricing": "А тарифы?",
            **standalone,
            "expired_after_refresh": "Открой сайт ещё раз.",
            "expired_after_search": "А какие каналы поддерживает сейчас? Проверь.",
            "own_photo": "Заря, что по ссылке на этой фотографии?",
            "offline": "Без интернета скажи, что она делает.",
            "expired": "Перечитай сайт, что там нового?",
            "expired_during_fetch": "Открой сайт и проверь, какие каналы сейчас поддерживаются.",
        }[operation]
        reply = {"message_id": 4, "from": {"id": 999}}
        if operation == "own_photo":
            current = photo(5, caption=question)
            current["message"]["reply_to_message"] = reply
            vision = VisionModel()
            vision.result = ModelResult(text=json.dumps({
                "observations": "Новый скриншот", "visible_text": photo_url,
                "interpretation": "", "uncertainty": "",
            }))
            dialogue.photos = photos = PhotoEngine(store, vision, tmp_path)
            await store.ingest("999", "zarya_test", [current])
            if not (await store.db.all("SELECT id FROM photo_batches")):
                assert await dialogue.claim("999") == {"skip": True}
            await analyze(photos, PhotoTransport())
            await answer(dialogue, research, 5)
            assert fetch.calls == [photo_url]
            assert not choose.retained
            return
        await store.ingest("999", "zarya_test", [
            event(5, text=question, reply_to_message=reply),
        ])
        if operation.startswith("expired_after"):
            from zarya.group_history import previous_current

            assert await dialogue.claim("999") == {"skip": True}
            lookup = await research.claim("999")
            assert lookup
            await research.execute(lookup)
            assert await store.db.all(
                "SELECT state FROM research_runs WHERE id=?", (lookup["id"],),
            ) == [("completed",)]
            proof = lookup["research_reply"]["proof"]
            async with store.db.transaction() as conn:
                await conn.execute(
                    "UPDATE recent_messages SET received_at=0 WHERE bot_id='999' AND chat_id='42' "
                    "AND message_id=4 AND role='assistant'",
                )
                assert not await previous_current(conn, "999", "42", first["access_version"], proof)
                assert await research.valid(conn, lookup["id"])
            assert await dialogue.claim("999") == {"skip": True}
            assert await store.db.all(
                "SELECT state,sources,result FROM research_runs WHERE id=?", (lookup["id"],),
            ) == [("cancelled", "[]", None)]
            return
        if operation in {"expired", "expired_during_fetch"}:
            assert await dialogue.claim("999") == {"skip": True}
            lookup = await research.claim("999")
            assert lookup
            await research.execute(lookup)
            assert await dialogue.claim("999") is None
            assert fetch.calls == ([project] if operation == "expired_during_fetch" else [])
            assert not choose.calls and len(model.calls) == 1
            ((state, sources),) = await store.db.all(
                "SELECT state,sources FROM research_runs WHERE id=?", (lookup["id"],),
            )
            assert (state, sources) == ("cancelled", "[]")
            return
        follow = await answer(dialogue, research, 5)
        body = json.loads(follow["request"]["input"])
        if operation in standalone:
            initial, *_ = choose.calls
            assert standalone[operation] == json.loads(initial["input"])["question"]
            assert all("RETAINED_DETAIL_TEST" not in call["input"] for call in choose.calls)
            assert not choose.retained
            return
        assert fetch.calls == ([project] if operation in {"refresh", "hosted_refresh"} else [])
        if operation == "short_pricing":
            (search,) = choose.calls
            (retained,) = choose.retained
            assert any(s["url"] == project for s in retained)
            assert "цены и условия оплаты" in json.loads(search["input"])["question"]
            return
        if operation != "offline":
            (provided,) = choose.retained
            assert any(s["excerpt"] == excerpt and s["coverage"] == "metadata_only"
                       for s in provided)
        else:
            assert not choose.retained
        if operation == "hosted_refresh":
            (hosted,) = choose.calls
            data = json.loads(hosted["input"])
            assert data["direct_open_urls"] == [project]
            assert "RETAINED_DETAIL_TEST" not in hosted["input"]
            assert sent_text not in hosted["input"]
            assert all(s["url"] != project for s in body["assistant_reply"]["research"])
            fresh_source = next(s for s in body["research"]["sources"] if s["url"] == project)
            assert fresh_source["linked_from"] == "reply" and fresh_source["hosted_direct"] is True
            assert body["research"]["analysis"]["claims"][0]["text"] == fresh_text
            await deliver(store, follow, 6)
            choose.selection = "reuse"
            await store.ingest("999", "zarya_test", [event(
                7, text="А что именно поддерживает?", reply_to_message={"message_id": 6,
                                                                      "from": {"id": 999}},
            )])
            later = await answer(dialogue, research, 7)
            current = next(s for s in later["snapshot"]["reply_evidence"] if s["url"] == project)
            assert current["excerpt"] == "" and current["findings"][0]["text"] == fresh_text
            assert fetch.calls == [project] and len(choose.calls) == 1
            return
        if operation == "search_injection":
            assert not choose.calls
            assert await store.db.all(
                "SELECT public_question FROM research_runs WHERE job_id=?", (follow["job_id"],),
            ) == [(None,)]
        elif operation == "search":
            (search,) = choose.calls
            assert search["max_tool_calls"] == 3
            assert "RETAINED_DETAIL_TEST" not in search["input"]
            assert json.loads(search["input"]) == {
                "question": f"Проверь, какие каналы связи поддерживает проект с этой страницы."
                f" Страница: {project}",
                "provided_material": "",
                "sources": [],
            }
        else:
            assert not choose.calls
        if operation == "refresh":
            refreshed_source = body["research"]["sources"][0]
            assert refreshed_source["text"] == fresh_text
            assert all(s["url"] != project for s in body["assistant_reply"]["research"])
            assert "повторном открытии для текущего вопроса" in follow["request"]["instructions"]
            await deliver(store, follow, 6)
            async with store.db.transaction() as conn:
                async with conn.execute("SELECT id FROM outbox WHERE message_id=6") as cursor:
                    (sent_id,) = await cursor.fetchone()
                inherited = await reply_research.load(
                    conn, "999", "42", follow["access_version"],
                    {"run_id": follow["run_id"], "outbox_id": sent_id},
                )
                assert inherited
                assert {s["url"]: s["excerpt"] for s in inherited[1]} == {
                    x_url: f"Agent Inbox: {project}",
                    project: fresh_text,
                }
            choose.selection = "reuse"
            for question_id in (7, 9):
                await store.ingest("999", "zarya_test", [
                    event(question_id, text="А что именно поддерживает?", reply_to_message={
                        "message_id": question_id - 1, "from": {"id": 999},
                    }),
                ])
                later = await answer(dialogue, research, question_id)
                later_evidence = later["snapshot"]["reply_evidence"]
                current = next(source for source in later_evidence if source["url"] == project)
                assert current["excerpt"] == fresh_text
                await deliver(store, later, question_id + 1)
            assert fetch.calls == [project]
            async with store.db.transaction() as conn:
                await purge(conn, "id=?", (first["snapshot"]["research_id"],))
                erased = await research.context(conn, follow["snapshot"]["research_id"])
                assert erased["state"] == "cancelled" and not erased["sources"]
        if operation in {"reuse", "offline"}:
            assert any(s["excerpt"] == excerpt for s in body["assistant_reply"]["research"])
            assert "не дополняй его примерами из памяти" in follow["request"]["instructions"]
            assert follow["snapshot"]["reply_research_ids"] == [first["snapshot"]["research_id"]]
        if operation == "reuse":
            await deliver(store, follow, 6)
            await store.ingest("999", "zarya_test", [
                event(7, text="А с SMS работает?", reply_to_message={
                    "message_id": 6, "from": {"id": 999},
                }),
            ])
            later = await answer(dialogue, research, 7)
            assert later["snapshot"]["reply_research_ids"] == [first["snapshot"]["research_id"]]
            recorded = await dialogue.replay(later["run_id"], "recorded")
            assert recorded["response"]
            assert not fetch.calls and len(choose.retained) == 2
            async with store.db.transaction() as conn:
                await purge(conn, "id=?", (first["snapshot"]["research_id"],))
            assert (await dialogue.details(later["run_id"]))["snapshot"]["invalidated"]
            assert (await dialogue.details(recorded["id"]))["snapshot"]["invalidated"]


@pytest.mark.parametrize("scenario", ["alone", "comment", "same_poll_comment", "reply"])
async def test_rich_forward_supplies_the_exact_post_and_separate_question(tmp_path, scenario):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel("together", ModelResult(text="Ответ по посту"))
        dialogue = DialogueEngine(store, model)
        search = ResearchModel()
        dialogue.research = research = ResearchEngine(store, search, Fetch())
        if scenario == "comment":
            await store.ingest("999", "zarya_test", [event(2, text=ASK)])
            await store.ingest("999", "zarya_test", [rich_post(3)])
        elif scenario == "same_poll_comment":
            await store.ingest("999", "zarya_test", [event(2, text="Как тебе?"), rich_post(3)])
        else:
            post = rich_post(2)
            await store.ingest("999", "zarya_test", [post])
            if scenario == "reply":
                await answer(dialogue, research, 2)
                post["message"]["rich_message"]["blocks"] = []
                await store.ingest(
                    "999",
                    "zarya_test",
                    [event(3, text=ASK, reply_to_message=post["message"])],
                )
        number = 3 if scenario == "reply" else 2
        work = await answer(dialogue, research, number)
        snapshot = work["snapshot"]
        request = json.loads(snapshot["request"]["input"])
        assert request["selected_material"]["messages"][0]["content_incomplete"] is True
        assert "часть содержимого недоступна" in snapshot["request"]["instructions"]
        selected = request["selected_material"]["messages"]
        assert len(selected) == 1 and BODY in selected[0]["text"]
        assert sorted(ref["message_id"] for ref in snapshot["source_manifest"]) == (
            [2] if scenario in {"alone", "reply"} else [2, 3]
        )
        if scenario != "alone":
            expected = "Как тебе?" if scenario == "same_poll_comment" else ASK
            assert request["current_message"]["text"] == expected
        if scenario in {"comment", "same_poll_comment"}:
            assert len(model.calls) == 1 and work["reply_id"] == 2
        assert not search.calls
        assert "https://example.org/private" not in snapshot["request"]["input"]
        assert "UNREAD_IMAGE_ID" not in snapshot["request"]["input"]


@pytest.mark.parametrize("scenario", ["alone", "comment", "reply", "missing"])
async def test_unreadable_post_never_summarizes_an_old_post(tmp_path, scenario):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        model = ForwardRelationModel(
            "together", ModelResult(text="Чужой ответ, который не должен уйти")
        )
        dialogue = DialogueEngine(store, model)
        search = ResearchModel()
        dialogue.research = ResearchEngine(store, search, Fetch())
        await store.ingest("999", "zarya_test", [event(2, text=OLD)])
        await answer(dialogue, dialogue.research, 2)
        model.calls.clear()
        post = rich_post(3 if scenario == "alone" else 4, readable=False)
        if scenario == "alone":
            updates = [post]
            reply_id = 3
        elif scenario == "comment":
            updates = [event(3, text=ASK), post]
            reply_id = 4
        elif scenario == "reply":
            post = rich_post(3, readable=False)
            updates = [post, event(4, text=ASK, reply_to_message=post["message"])]
            reply_id = 4
        else:
            updates = [event(3, text=ASK)]
            reply_id = 3
        await store.ingest("999", "zarya_test", updates)
        async with store.db.transaction() as conn:
            await conn.execute(
                "UPDATE jobs SET payload=json_set(payload,'$.post_wait_until',0) "
                "WHERE json_extract(payload,'$.message_id')=?",
                (reply_id,),
            )
        for _ in range(8):
            work = await dialogue.claim("999")
            if work and not work.get("skip"):
                await dialogue.execute(work)
        (payload,) = await store.db.one(
            "SELECT o.payload FROM outbox o JOIN dialogue_runs r ON r.job_id=o.job_id "
            "WHERE r.message_id=?",
            (reply_id,),
        )
        assert json.loads(payload)["text"].startswith(UNREADABLE)
        assert json.loads(payload)["reply_id"] == (3 if scenario == "comment" else reply_id)
        assert not model.calls and not search.calls
        (snapshot,) = await store.db.one(
            "SELECT snapshot FROM dialogue_runs WHERE message_id=?", (reply_id,)
        )
        assert OLD not in snapshot
        if scenario == "reply":
            (run_id,) = await store.db.one(
                "SELECT id FROM dialogue_runs WHERE message_id=?", (reply_id,)
            )
            with pytest.raises(ValueError, match="Текст пересланного поста недоступен"):
                await dialogue.replay(run_id, "paid")
            replay = await dialogue.replay(run_id, "recorded")
            assert replay["response"].startswith(UNREADABLE)
            assert not model.calls


async def test_unrelated_question_and_forward_do_not_share_search_material(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(
            store, ForwardRelationModel("separate", ModelResult(text="Погода"))
        )
        dialogue.research = research = ResearchEngine(store, ResearchModel(), Fetch())
        question = "Как сейчас с погодой в Казани?"
        now = int(time.time())
        post = event(
            3,
            text="Как изменились правила провоза багажа",
            date=now,
            forward_origin={"type": "channel"},
        )
        await store.ingest("999", "zarya_test", [event(2, text=question, date=now), post])
        await choose_forward_relation(dialogue)
        assert await dialogue.claim("999") == {"skip": True}
        work = await research.claim("999")
        assert work["question"] == question
        assert work["material"] == "" and work["sources"] == []


@pytest.mark.parametrize("before_forward", ["generating", "waiting_delivery"])
async def test_standalone_forward_does_not_cancel_an_unrelated_answer(tmp_path, before_forward):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(store, FakeModel(ModelResult(text="Ответ на отдельный вопрос")))
        await store.ingest("999", "zarya_test", [event(2, text="Сколько будет 2 + 2?")])
        work = await dialogue.claim("999")
        assert work and not work.get("skip")
        if before_forward == "waiting_delivery":
            await dialogue.execute(work)
        await store.ingest("999", "zarya_test", [rich_post(3)])
        if before_forward == "generating":
            await dialogue.execute(work)
        (state, payload) = await store.db.one(
            "SELECT state,payload FROM outbox WHERE job_id=?", (work["job_id"],)
        )
        assert state == "pending"
        assert json.loads(payload)["text"] == "Ответ на отдельный вопрос"


@pytest.mark.parametrize(
    "question", ["Проверь этот пост по новостям", "О чём пост и сверь по СМИ дату?"]
)
async def test_comment_can_request_web_search_about_the_selected_post(tmp_path, question):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(store, ForwardRelationModel("together"))
        dialogue.research = research = ResearchEngine(store, ResearchModel(), Fetch())
        await store.ingest("999", "zarya_test", [event(2, text=question)])
        await store.ingest("999", "zarya_test", [rich_post(3)])
        await choose_forward_relation(dialogue)
        assert await dialogue.claim("999") == {"skip": True}
        work = await research.claim("999")
        assert work["question"] == question
        assert BODY in work["material"]
        await research.execute(work)
        assert research.adapter.calls[0]["tools"][0]["type"] == "web_search"


@pytest.mark.parametrize(
    "edit_at", ["before_forward", "after_forward", "queued_search", "after_delivery"]
)
async def test_news_comment_edit_keeps_post_and_link_through_replies(tmp_path, edit_at):
    question = "Объясни смысл этой новости. Сколько заплачу за покупку?"
    revised = "Объясни смысл этой новости. Посчитай для 80 000 рублей."
    body = "На бирже объявили новый сбор. Подробности"
    label = "Подробности"
    article = "https://example.org/exchange-fee"
    forward = event(
        3,
        text=body,
        forward_origin=rich_post(3)["message"]["forward_origin"],
        entities=[
            {
                "type": "text_link",
                "offset": body.index(label),
                "length": len(label),
                "url": article,
            }
        ],
    )
    edit = event(4 if edit_at != "before_forward" else 3, text=revised, message_id=2)
    edit["edited_message"] = edit.pop("message")
    if edit_at == "before_forward":
        forward["update_id"] = 4
    async with store_at(tmp_path) as store:
        await private_ready(store)
        search = ResearchModel()
        dialogue = DialogueEngine(
            store, ForwardRelationModel("together", ModelResult(text="Ответ по источнику"))
        )
        dialogue.research = research = ResearchEngine(store, search, Fetch())
        await store.ingest("999", "zarya_test", [event(2, text=question)])
        if edit_at == "before_forward":
            await store.ingest("999", "zarya_test", [edit, forward])
        else:
            await store.ingest("999", "zarya_test", [forward])
            if edit_at == "queued_search":
                await choose_forward_relation(dialogue)
                assert await dialogue.claim("999") == {"skip": True}
            if edit_at == "after_delivery":
                work = await answer(dialogue, research, 2)
                await deliver(store, work, 100)
            await store.ingest("999", "zarya_test", [edit])
        if edit_at == "after_delivery":
            edited_work = await dialogue.claim("999")
            if edited_work and not edited_work.get("skip"):
                await dialogue.execute(edited_work)
            assert len(dialogue.adapter.calls) == 1
            assert await store.db.one(
                "SELECT state,response FROM dialogue_runs WHERE id=?", (work["run_id"],)
            ) == ("cancelled", None)
        else:
            work = await answer(dialogue, research, 2)
            await deliver(store, work, 100)
        assert len(search.calls) == 1
        first = json.loads(search.calls[0]["input"])
        assert first["question"] == (question if edit_at == "after_delivery" else revised)
        assert body in search.intent_calls[0]["input"]
        assert first["provided_material"] == "" and article in str(first)
        assert await dialogue.claim("999") is None

        for question_id, reply_id in ((5, 100), (6, 101)):
            await store.ingest(
                "999",
                "zarya_test",
                [
                    event(
                        question_id,
                        text="Поищи по ссылке и проверь",
                        reply_to_message={
                            "message_id": reply_id,
                            "from": {"id": 999, "is_bot": True},
                        },
                    )
                ],
            )
            followup = await answer(dialogue, research, question_id)
            if question_id == 5:
                await deliver(store, followup, 101)
            selected = str(
                json.loads(followup["snapshot"]["request"]["input"])["selected_material"]
            )
            hosted = search.calls[-1]["input"]
            assert body in selected and article in selected
            assert body in search.intent_calls[-1]["input"]
            assert body not in hosted and article in hosted

        if edit_at == "after_delivery":
            changed_post = event(
                7,
                message_id=3,
                text="Новая редакция поста. https://example.org/updated",
                forward_origin=forward["message"]["forward_origin"],
            )
            changed_post["edited_message"] = changed_post.pop("message")
            await store.ingest(
                "999",
                "zarya_test",
                [
                    changed_post,
                    event(
                        8,
                        text="Поищи по ссылке и проверь",
                        reply_to_message={"message_id": 100, "from": {"id": 999, "is_bot": True}},
                    ),
                ],
            )
            call_counts = len(search.calls), len(dialogue.adapter.calls)
            await drain(dialogue)
            (delivery,) = await store.db.one(
                "SELECT o.payload FROM outbox o JOIN dialogue_runs r USING(job_id) "
                "WHERE r.message_id=8 AND r.state='service'"
            )
            assert json.loads(delivery)["text"].startswith(UNREADABLE)
            assert await research.claim("999") is None
            assert (len(search.calls), len(dialogue.adapter.calls)) == call_counts


async def test_followup_edit_recovers_post_without_using_erased_reply_text(tmp_path):
    article = "https://example.org/post"
    question = "Поищи по ссылке и проверь"
    erased = "Текст уже аннулированного ответа"

    def reply(number, parent, **extra):
        return event(
            number,
            text=question,
            reply_to_message={"message_id": parent, "from": {"id": 999, "is_bot": True}, **extra},
        )

    async with store_at(tmp_path) as store:
        await private_ready(store)
        search = ResearchModel()
        dialogue = DialogueEngine(
            store, ForwardRelationModel("together", ModelResult(text="Ответ по посту"))
        )
        dialogue.research = research = ResearchEngine(store, search, Fetch())
        post = rich_post(3)
        post["message"]["rich_message"]["blocks"].append({"type": "paragraph", "text": article})
        await store.ingest("999", "zarya_test", [event(2, text="Проверь этот пост"), post])
        initial = await answer(dialogue, research, 2)
        await deliver(store, initial, 100)
        await store.ingest("999", "zarya_test", [reply(4, 100)])
        followup = await answer(dialogue, research, 4)
        await deliver(store, followup, 101)

        edit = event(5, message_id=4, text="Проверь точную дату в источнике")
        edit["edited_message"] = edit.pop("message")
        await store.ingest("999", "zarya_test", [edit, reply(6, 101, text=erased)])
        memory = MemoryEngine(store, FakeModel(), tmp_path)
        memory.context = AsyncMock(wraps=memory.context)
        dialogue.memory = memory
        continued = await answer(dialogue, research, 6)
        assert article in search.calls[-1]["input"]
        assert erased not in continued["snapshot"]["request"]["input"]
        assert erased not in memory.context.await_args.kwargs["query"]


async def test_recovering_edited_question_does_not_read_revised_album_sibling(tmp_path):
    article = "https://example.org/album-original"
    updated = "https://example.org/album-edited"

    def album(number, text, **extra):
        return event(
            number,
            text=text,
            forward_origin=rich_post(number)["message"]["forward_origin"],
            media_group_id="album",
            **extra,
        )

    async with store_at(tmp_path) as store:
        await private_ready(store)
        search = ResearchModel()
        dialogue = DialogueEngine(
            store, ForwardRelationModel("together", ModelResult(text="Ответ по альбому"))
        )
        dialogue.research = research = ResearchEngine(store, search, Fetch())
        await store.ingest(
            "999",
            "zarya_test",
            [event(2, text="Проверь этот пост"), album(3, "Первый элемент"), album(4, article)],
        )
        initial = await answer(dialogue, research, 2)
        assert article in search.calls[-1]["input"]
        await deliver(store, initial, 100)
        question = event(5, message_id=2, text="Уточни дату в этом посте")
        sibling = album(6, updated, message_id=4)
        for edit in (question, sibling):
            edit["edited_message"] = edit.pop("message")
        await store.ingest(
            "999",
            "zarya_test",
            [
                question,
                sibling,
                event(
                    7,
                    text="Поищи по ссылке и проверь",
                    reply_to_message={"message_id": 100, "from": {"id": 999, "is_bot": True}},
                ),
            ],
        )
        call_counts = len(search.calls), len(dialogue.adapter.calls)
        await drain(dialogue)
        (delivery,) = await store.db.one(
            "SELECT o.payload FROM outbox o JOIN dialogue_runs r USING(job_id) "
            "WHERE r.message_id=7 AND r.state='service'"
        )
        assert json.loads(delivery)["text"].startswith(UNREADABLE)
        assert await research.claim("999") is None
        assert (len(search.calls), len(dialogue.adapter.calls)) == call_counts


async def test_visible_rich_post_link_reaches_the_fetcher_without_hidden_targets(tmp_path):
    public = "https://x.com/i/status/1234567890123456789"
    hidden = "https://example.org/hidden-target"
    async with store_at(tmp_path) as store:
        await private_ready(store)
        dialogue = DialogueEngine(store, ForwardRelationModel("together"))
        model, fetch = ResearchModel(), Fetch()
        dialogue.research = research = ResearchEngine(store, model, fetch)
        post = rich_post(3)
        post["message"]["rich_message"]["blocks"] = [
            {
                "type": "paragraph",
                "text": [public, " ", {"type": "url", "text": "см.", "url": hidden}],
            }
        ]
        await store.ingest(
            "999", "zarya_test", [event(2, text="Проверь этот пост по новостям"), post]
        )
        await choose_forward_relation(dialogue)
        assert await dialogue.claim("999") == {"skip": True}
        await research.execute(await research.claim("999"))
        assert fetch.calls == [public]
        payload = json.loads(model.calls[0]["input"])
        assert public in model.intent_calls[0]["input"]
        assert payload["provided_material"] == ""
        assert public in {source["url"] for source in payload["sources"]}
        assert hidden not in model.calls[0]["input"]


async def test_private_topics_do_not_share_waiting_forward_comment(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        first = event(2, text=ASK, message_thread_id=71, is_topic_message=True)
        second = rich_post(3)
        second["message"].update(message_thread_id=72, is_topic_message=True)
        await store.ingest("999", "zarya_test", [first, second])
        payloads = await store.db.all(
            "SELECT payload FROM jobs WHERE json_extract(payload,'$.message_id') IN (2,3) "
            "ORDER BY id"
        )
        first_payload, second_payload = [json.loads(payload) for (payload,) in payloads]
        assert first_payload["thread_id"] == 71
        assert not first_payload.get("forward_relation_id")
        assert second_payload["thread_id"] == 72 and not second_payload.get("post_question")


async def test_attachment_caption_is_not_the_comment_for_a_subsequent_forward(tmp_path):
    async with store_at(tmp_path) as store:
        await private_ready(store)
        own_document = event(
            2, caption="Как тебе?", document={"file_id": "synthetic", "file_unique_id": "doc"}
        )
        del own_document["message"]["text"]
        await store.ingest("999", "zarya_test", [own_document])
        await store.ingest("999", "zarya_test", [rich_post(3)])
        (first,), (second,) = await store.db.all(
            "SELECT payload FROM jobs WHERE json_extract(payload,'$.message_id') IN (2,3) "
            "ORDER BY id"
        )
        assert not json.loads(first).get("post_wait_until")
        assert not json.loads(second).get("post_question")


@pytest.mark.parametrize("question", ["О чём статья 228 УК РФ?", "Сократи текст «Можно короче»"])
def test_other_local_requests_do_not_wait_for_a_forward(question):
    message = {"text": question}
    assert not expects_post_comment(message)
    assert not needs_forwarded_text(message)


def test_rich_text_extracts_nested_blocks_without_metadata():
    message = {
        "rich_message": {
            "blocks": [
                {
                    "type": "details",
                    "summary": "Подробности",
                    "blocks": [
                        {
                            "type": "list",
                            "items": [{"blocks": [{"type": "paragraph", "text": "Первый пункт"}]}],
                        }
                    ],
                },
                {"type": "table", "cells": [[{"text": "Ячейка"}]], "caption": "Таблица"},
                {"type": "photo", "photo": [{"file_id": "hidden"}], "caption": {"text": "Подпись"}},
                {"type": "buttons", "buttons": [{"text": "Кнопка"}]},
            ],
        }
    }
    text = content_text(message)
    assert all(v in text for v in ("Подробности", "Первый пункт", "Ячейка", "Таблица", "Подпись"))
    assert "hidden" not in text and "Кнопка" not in text
    assert len(content_text(message, 10)) <= 10


async def test_aiogram_serialization_keeps_rich_blocks():
    transport = AiogramTransport("1:fake")
    try:
        transport.bot.get_updates = AsyncMock(return_value=[Update.model_validate(rich_post(2))])
        (received,) = await transport.updates(None)
        assert received["message"]["rich_message"] == rich_post(2)["message"]["rich_message"]
        assert "text" not in received["message"]
    finally:
        await transport.bot.session.close()
