import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_dialogue import FakeModel
from test_source_material import answer, deliver
from test_telegram import approve, event, store_at

from zarya import context_budget, group_history, message_links, reply_research
from zarya.dialogue import DialogueEngine
from zarya.openai_adapter import ModelResult, TokenCountResult
from zarya.research import ResearchEngine
from zarya.research_logic import purge as purge_research


class HistoryModel(FakeModel):
    def __init__(self):
        super().__init__(ModelResult(text="Обычный ответ."))
        self.plan = {
            "assessment": False,
            "use_history": True,
            "follow_up": False,
            "period": "today",
            "limit": 350,
            "focus": "",
            "attribution": False,
            "reply_only": False,
        }
        self.forge_author = False
        self.quote = None
        self.prose = "Обсуждали лимиты."
        self.approved = [0]
        self.scope = {"source": "reply", "evidence": None}

    async def generate(self, request):
        self.calls.append(request)
        name = request.get("text", {}).get("format", {}).get("name")
        if name == "group_history_intent":
            data = dict(self.plan)
            body = json.loads(request["input"])
            if "conversation" in body:
                data.update(audience="zarya", related=False, previous=False, series=[])
            if "question_ids" in body:
                data["addressed_ids"] = body["question_ids"]
            return ModelResult(text=json.dumps(data))
        if name == "group_history_scope":
            return ModelResult(text=json.dumps(self.scope))
        if name == "group_history_audit":
            return ModelResult(text=json.dumps({"approved": self.approved}))
        if name == "group_history_answer":
            item = json.loads(request["input"])["messages"][0]
            return ModelResult(
                text=json.dumps(
                    {
                        "points": [
                            {
                                "text": self.prose,
                                "quote": self.quote,
                                "sources": [
                                    {
                                        "message_id": item["message_id"],
                                        "speaker": 1000 if self.forge_author else item["speaker"],
                                    }
                                ],
                            }
                        ]
                    }
                )
            )
        return self.result


def chat_message(number, text, date, sender=42, *, name="Собеседник", chat=-100, **extra):
    update = event(number, chat, text, date=date, **extra)
    update["message"]["from"].update(id=sender, first_name=name)
    return update


async def ready(store, *, message_batches=False, chat=-100):
    await store.ingest("999", "zarya_test", [event(1, chat)])
    await approve(store, "group", str(chat), message_batches=message_batches)


async def make_ready(store):
    async with store.db.transaction() as conn:
        await conn.execute(
            "UPDATE jobs SET state='done' WHERE json_extract(payload,'$.trigger')='ambient'"
        )
        await conn.execute(
            "UPDATE jobs SET payload=json_set(payload,'$.post_wait_until',0) WHERE state='pending'"
        )
        await conn.execute("UPDATE text_batches SET ready_at=0")


async def answer_group(store, dialogue, research, number):
    await make_ready(store)
    return await answer(dialogue, research, number)


@pytest.mark.parametrize("question,attribution,links,lookup", [
    ("Кто советует?", True, True, True),
    ("Кто советует начать новым персонажем? Без ссылок.", True, False, True),
    ("Кто советует? " + " " * 4000 + "Без интернета.", True, True, False),
    ("Спасибо!", False, False, False),
    ("Дай ссылку на твой ответ", False, False, False),
    ("Скинь ссылку на твой ответ", False, False, False),
])
async def test_research_attribution_in_reply_uses_delivered_faq(
    tmp_path, question, attribution, links, lookup
):
    faq = "https://store.steampowered.com/news/app/2694490/view/698783137904199598"
    chat = -1001234567890
    async with store_at(tmp_path) as store:
        await ready(store, chat=chat)
        model = HistoryModel()
        model.plan.update(use_history=False, period=None, limit=None)
        model.result = ModelResult(text="Для новой лиги советуют начать новым персонажем.")
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        now = int(time.time())
        await store.ingest(
            "999", "zarya_test", [chat_message(2, "Заря, что с PoE 2?", now, chat=chat)]
        )
        prior = await answer_group(store, dialogue, None, 2)
        async with store.db.transaction() as conn:
            research = await conn.execute(
                "INSERT INTO research_runs(job_id,bot_id,chat_id,scope,access_version,state,mode,"
                "question,material,manifest,sources,result,settings_version,model,"
                "reasoning,created_at) "
                "SELECT id,'999',?,'group',access_version,'completed','search','','','[]',"
                "?,?,1,'gpt-6-luna','low',created_at FROM jobs WHERE id=?",
                (
                    str(chat),
                    json.dumps([
                        {"id": 49, "url": faq, "title": faq, "coverage": "search_source"},
                        {"id": 50, "url": "https://example.org/unrelated"},
                    ]),
                    json.dumps({"claims": [{
                        "text": "Официальный FAQ рекомендует создать нового персонажа.",
                        "verdict": "supported", "source_ids": [49],
                    }]}),
                    prior["job_id"],
                ),
            )
            await conn.execute(
                "UPDATE dialogue_runs SET snapshot=json_set(snapshot,'$.research_id',?) WHERE id=?",
                (research.lastrowid, prior["run_id"]),
            )
        await deliver(store, prior, 10)
        model.plan.update(reply_only=not attribution, attribution=attribution)
        permalink = question == "Дай ссылку на твой ответ"
        wrong_marker = question == "Скинь ссылку на твой ответ"
        if attribution:
            text = "Grinding Gear Games советует это в официальном FAQ [R1]."
        elif permalink:
            text = "Вот сообщение [M1]. Лишний источник [R1]."
        elif wrong_marker:
            text = "[R1]"
        else:
            text = "Пожалуйста!"
        model.result = ModelResult(text=text)
        app_url = "https://store.steampowered.com/app/2694490/"
        fetch = AsyncMock(return_value={
            "url": app_url + "Path_of_Exile_2/",
            "text": "Developer: Grinding Gear Games\nPublisher: Grinding Gear Games",
        })
        dialogue.research = ResearchEngine(store, model, fetcher=SimpleNamespace(fetch=fetch))
        await store.ingest("999", "zarya_test", [chat_message(
            11, question, now, chat=chat,
            reply_to_message={"message_id": 10, "from": {"id": 999}},
        )])
        reply = await answer_group(store, dialogue, None, 11)
        evidence = json.loads(reply["request"]["input"])["assistant_reply"]["research"]
        assert [item["url"] for item in evidence] == [faq]
        request_sent = json.loads(model.calls[-1]["input"])
        publication = request_sent["assistant_reply"]["research"][0].get("publication_context")
        if lookup:
            fetch.assert_awaited_once_with(app_url)
            assert publication == {"developer": "Grinding Gear Games", "url": app_url}
        else:
            fetch.assert_not_awaited()
            assert publication is None
        (response,) = await store.db.one(
            "SELECT response FROM dialogue_runs WHERE id=?", (reply["run_id"],)
        )
        assert "[R1]" not in response
        assert ("Grinding Gear Games" in response) is attribution
        assert (faq in response) is links
        if permalink:
            assert response == "https://t.me/c/1234567890/10"
        if wrong_marker:
            assert response == message_links.FALLBACK
        assert await store.db.one("SELECT count(*) FROM research_runs") == (1,)
        recorded = await dialogue.replay(reply["run_id"], "recorded")
        assert recorded["response"] == response
        if question == "Кто советует?":
            await deliver(store, reply, 12)
            async with store.db.transaction() as conn:
                sources = [{"id": n, "url": f"https://example.org/{n}"} for n in range(10)]
                second = await conn.execute(
                    "INSERT INTO research_runs(job_id,bot_id,chat_id,scope,access_version,state,"
                    "mode,question,material,manifest,sources,result,settings_version,model,"
                    "reasoning,created_at) SELECT id,'999',?,'group',access_version,'completed',"
                    "'search','','','[]',?,?,1,'gpt-6-luna','low',created_at FROM jobs WHERE id=?",
                    (str(chat), json.dumps(sources), json.dumps({"claims": [{
                        "text": "Опровергнутый тезис.", "verdict": "refuted",
                        "source_ids": list(range(10)),
                    }]}), reply["job_id"]),
                )
                await conn.execute(
                    "UPDATE dialogue_runs SET snapshot=json_set(snapshot,'$.research_id',?) "
                    "WHERE id=?", (second.lastrowid, reply["run_id"]),
                )
                async with conn.execute(
                    "SELECT id FROM outbox WHERE job_id=? AND message_id=12", (reply["job_id"],)
                ) as cursor:
                    outbox = await cursor.fetchone()
                assert outbox is not None
                proof = {"run_id": reply["run_id"], "outbox_id": outbox[0]}
                joined = await reply_research.load(
                    conn, "999", str(chat), reply["access_version"], proof,
                )
                assert joined and joined[0] == [research.lastrowid, second.lastrowid]
                assert [s["url"] for s in joined[1]] == [faq, *[s["url"] for s in sources[:9]]]
                assert joined[1][1]["findings"][0]["verdict"] == "refuted"
        async with store.db.transaction() as conn:
            await purge_research(conn, "id=?", (research.lastrowid,))
        assert (await dialogue.details(reply["run_id"]))["snapshot"]["invalidated"]
        assert (await dialogue.details(recorded["id"]))["snapshot"]["invalidated"]


@pytest.mark.parametrize(("state", "text", "reply", "attribution"), [
    ("completed", '{"source":"reply","evidence":null}', True, True),
    ("completed", '{"source":"dialogue","evidence":null}', False, False),
    ("completed", '{"source":"dialogue","evidence":"invented"}', True, False),
    ("unknown", "", True, False),
])
def test_scope_verifies_previous_attribution(state, text, reply, attribution):
    previous = {"use_history": True, "follow_up": True, "attribution": True}
    verdict = ModelResult(state=state, text=text)
    final = group_history.checked_scope({"scope_plan": previous}, verdict)
    assert final["reply_only"] is reply
    assert final["attribution"] is attribution


@pytest.mark.parametrize(
    ("subject", "source", "evidence", "history", "external"),
    [
        ("Могу показать, где в кабинете управляют ключами API.", "reply", None, False, False),
        (
            "Могу показать последние реплики участников о настройке API.",
            "history", "последние реплики участников", True, False,
        ),
        ("Могу показать настройки API.", "history", "несуществующие слова", False, False),
        ("Могу показать настройки API.", "history", "?", False, False),
        ("Могу показать внешнюю документацию о методе API.", "dialogue", None, False, True),
        ("Могу показать настройки API.", "dialogue", "лишнее поле", False, False),
    ],
    ids=[
        "own-reply", "accepted-offer-to-read", "invented-evidence", "punctuation-only",
        "external-dialogue", "inconsistent-dialogue",
    ],
)
async def test_check_history_scope_before_loading_messages(
    tmp_path, subject, source, evidence, history, external
):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.result = ModelResult(text=subject)
        model.plan.update(use_history=False, period=None, limit=None)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest("999", "zarya_test", [
            chat_message(2, "Заря, расскажи про API", now),
        ])
        prior = await answer_group(store, dialogue, None, 2)
        await deliver(store, prior, 10)
        fetch = AsyncMock(return_value=(False, None))
        dialogue.research = SimpleNamespace(prepare=fetch)
        model.plan.update(use_history=True, focus="API")
        model.scope = {"source": source, "evidence": evidence}
        model.result = ModelResult(text="Уточнение по реплаю.")
        await store.ingest("999", "zarya_test", [
            chat_message(11, "Покажешь?", now, reply_to_message={
                "message_id": 10, "from": {"id": 999, "is_bot": True},
            }),
        ])
        result = await answer_group(store, dialogue, None, 11)
        schemas = [request.get("text", {}).get("format", {}).get("name") for request in model.calls]
        assert schemas.count("group_history_scope") == 1
        assert ("group_history_answer" in schemas) is history
        assert ("group_history_audit" in schemas) is history
        assert bool(result["snapshot"].get("group_history")) is history
        assert fetch.await_count == int(external)
        if not history:
            body = json.loads(result["request"]["input"])
            assert body["assistant_reply"]["text"] == subject
            assert result["snapshot"]["assistant_reply_only"] == (not external)
            assert subject not in json.dumps(fetch.call_args_list, default=str, ensure_ascii=False)


async def test_restart_during_scope_check_does_not_repeat_call_or_read_history(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(use_history=False, period=None, limit=None)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest("999", "zarya_test", [chat_message(2, "Заря, разбери API", now)])
        prior = await answer_group(store, dialogue, None, 2)
        await deliver(store, prior, 10)
        model.plan.update(use_history=True, focus="API")
        await store.ingest("999", "zarya_test", [
            chat_message(11, "Покажешь?", now, reply_to_message={
                "message_id": 10, "from": {"id": 999, "is_bot": True},
            }),
        ])
        first = await dialogue.claim("999")
        assert first and first["route"] == "group_history_intent"
        await dialogue.execute(first)
        pending = await dialogue.claim("999")
        assert pending and pending["route"] == "group_history_scope"
        await store.recover("999")
        await dialogue.execute(pending)
        assert not await dialogue.claim("999")
        assert await store.db.one(
            "SELECT state,error_code FROM model_calls WHERE operation='group_history_scope'"
        ) == ("unknown", "interrupted")
        assert not await store.db.one(
            "SELECT 1 FROM outbox WHERE json_extract(payload,'$.reply_id')=11"
        )


@pytest.mark.parametrize("withdraw_reply", [False, True], ids=["proof-current", "proof-withdrawn"])
async def test_own_reply_uses_verified_answer_and_recipient(tmp_path, withdraw_reply):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(use_history=False, period=None, limit=None)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest("999", "zarya_test", [
            chat_message(2, "Заря, расскажи про тариф", now, sender=53, name="Собеседник"),
        ])
        original = await answer_group(store, dialogue, None, 2)
        await deliver(store, original, 10)

        model.plan.update(reply_only=True)
        dialogue.research = ResearchEngine(store, model)
        await store.ingest("999", "zarya_test", [
            chat_message(11, "А за кого ты тогда ответила?", now, sender=53, name="Собеседник",
                         reply_to_message={"message_id": 10, "from": {"id": 999, "is_bot": True}}),
        ])
        intent_work = await dialogue.claim("999")
        assert intent_work and intent_work["route"] == "group_history_intent"
        assert json.loads(intent_work["request"]["input"])["reply"] is not None
        await dialogue.execute(intent_work)
        if withdraw_reply:
            async with store.db.transaction() as conn:
                await conn.execute(
                    "DELETE FROM recent_messages WHERE role='assistant' AND message_id=10"
                )
            dropped = await dialogue.claim("999")
            assert dropped and dropped["skip"] and len(model.calls) == 3
            assert not await store.db.one(
                "SELECT 1 FROM outbox WHERE json_extract(payload,'$.reply_id')=11"
            )
            return
        result = await answer_group(store, dialogue, None, 11)
        intent = json.loads(model.calls[-2]["input"])
        context = json.loads(result["request"]["input"])
        assert intent["reply"] == context["assistant_reply"]
        assert context["assistant_reply"]["text"] == "Обычный ответ."
        assert context["assistant_reply"]["recipient"] == {
            "name": "Собеседник", "message_id": 2, "text": "Заря, расскажи про тариф",
        }
        assert result["snapshot"]["context_refs"]["assistants"]
        assert not await store.db.one("SELECT 1 FROM research_runs")
        assert not result["snapshot"].get("group_history")


async def test_reply_to_second_part_keeps_its_text_and_original_recipient(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(use_history=False, period=None, limit=None)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest("999", "zarya_test", [
            chat_message(2, "Заря, расскажи про тариф", now, sender=53, name="Собеседник"),
        ])
        original = await answer_group(store, dialogue, None, 2)
        await deliver(store, original, 10)
        async with store.db.transaction() as conn:
            second = await conn.execute(
                "INSERT INTO outbox(job_id,bot_id,scope,chat_id,state,payload,created_at,"
                "access_version,part_index) SELECT job_id,bot_id,scope,chat_id,'sending',?,"
                "created_at,access_version,1 FROM outbox WHERE job_id=? AND part_index=0",
                (json.dumps({"text": "Вторая часть.", "reply_id": None}), original["job_id"]),
            )
        await store.delivery_result(second.lastrowid, "sent", message_id=11)
        model.plan.update(reply_only=True)
        await store.ingest("999", "zarya_test", [
            chat_message(12, "Кому ты это объяснила?", now, sender=53,
                         reply_to_message={"message_id": 11, "from": {"id": 999, "is_bot": True}}),
        ])
        reply = await answer_group(store, dialogue, None, 12)
        context = json.loads(reply["request"]["input"])["assistant_reply"]
        assert context["text"] == "Вторая часть."
        assert context["recipient"]["message_id"] == 2
        assert context["recipient"]["name"] == "Собеседник"


@pytest.mark.parametrize("audit_fails", [False, True], ids=["denied", "unavailable"])
async def test_attribution_does_not_use_unrelated_verbatim_quote(tmp_path, audit_fails):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        generate = model.generate

        async def assess(request):
            result = await generate(request)
            if audit_fails and request.get("text", {}).get("format", {}).get("name") == (
                "group_history_audit"
            ):
                return ModelResult(state="unknown", error="group_history_audit_timeout")
            return result

        model.generate = assess
        model.plan.update(period="recent", limit=1, attribution=True, focus="о подписке")
        model.quote, model.approved = "На гранатах", []
        await store.ingest("999", "zarya_test", [
            chat_message(2, "На гранатах", now, sender=53),
            chat_message(3, "Заря, кто говорил о подписке в ленте?", now),
        ])
        result = await answer_group(
            store, DialogueEngine(store, model, group_history_offset="+03:00"), None, 3,
        )
        (reply,) = await store.db.one(
            "SELECT json_extract(payload,'$.text') FROM outbox WHERE job_id=?",
            (result["job_id"],),
        )
        assert "На гранатах" not in reply and "По ленте" not in reply
        assert ("Не получилось сверить" in reply) is audit_fails
        audit = json.loads(model.calls[-1]["input"])
        assert audit["question"] == "Заря, кто говорил о подписке в ленте?"
        assert audit["points"][0]["quote"] == "На гранатах"
        assert audit["requester_speaker"] is None


async def test_recent_digest_delivers_only_verified_conversation_and_keeps_coverage(tmp_path):
    now = int(time.time())
    model = HistoryModel()
    model.plan.update(period="recent", limit=200)
    opening = "Вы спорили, можно ли снимать ролики для души и при этом на них зарабатывать."
    example = "Герман привёл пример. Один ролик в неделю ещё можно делать вручную, тысячу уже нет."
    generate = model.generate

    async def draft(request):
        result = await generate(request)
        if request.get("text", {}).get("format", {}).get("name") != group_history.ANSWER:
            return result
        messages = json.loads(request["input"])["messages"]

        def paragraph(text, *indices):
            return {
                "text": text, "quote": None,
                "sources": [
                    {k: messages[i][k] for k in ("message_id", "speaker")} for i in indices
                ],
            }

        return ModelResult(text=json.dumps({"points": [
            paragraph(opening, 0, 1, 2),
            paragraph("Герман уже заработал миллион.", 2),
            paragraph(example, 1),
        ]}))

    model.generate = draft
    model.approved = [0, 2]
    async with store_at(tmp_path) as store:
        await ready(store)
        first = chat_message(2, "А если снимаешь для души, зачем думать о деньгах?", now)
        second = chat_message(3, "Один ролик в неделю руками осилю, тысячу нет.", now,
                              sender=53, name="Герман")
        second["message"]["from"]["last_name"] = "Примеров"
        await store.ingest("999", "zarya_test", [
            first, second,
            chat_message(4, "Как заработать миллион на роликах", now, sender=53,
                         name="Герман", forward_date=now - 100),
            chat_message(5, "", now, sender=54, name="Саша",
                         photo=[{"file_id": "p", "width": 10, "height": 10}]),
            chat_message(6, "А" * 801, now, sender=55, name="саша"),
            *[chat_message(i, "Ага", now) for i in range(7, 202)],
            chat_message(202, "Заря, что вы тут наобсуждали за последние 200 сообщений?", now),
        ])
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        work = await answer_group(store, dialogue, None, 202)
        expected = opening + "\n\n" + example
        assert await store.db.all(
            "SELECT json_extract(payload,'$.text') FROM outbox WHERE job_id=?", (work["job_id"],)
        ) == [(expected,)]
        info = work["snapshot"]["group_history"]
        assert len(info["speaker_by_message"]) == 200
        assert info["without_text"] == info["partial"] == 1
        data = json.loads(work["request"]["input"])
        assert data["participants"] == {"1": "Собеседник", "2": "Герман"}
        assert data["requester_speaker"] == 1
        audit = json.loads(model.calls[-1]["input"])
        assert audit["points"][1]["sources"][0]["forwarded"] is True
        assert audit["points"][2]["sources"][0]["speaker_name"] == "Герман"
        assert len(model.calls) == 3
        settings = await store.db.settings()
        replay = await dialogue.replay(work["run_id"], "paid", settings.version)
        assert replay["response"] == expected


@pytest.mark.parametrize(("limit", "overflow"), [(500, False), (None, False), (500, True)])
async def test_group_summary_reads_chat_before_question_and_inherits_scope(
    tmp_path, monkeypatch, limit, overflow
):
    now = int(time.time())
    midnight = int(
        datetime.fromtimestamp(now, datetime.strptime("+03:00", "%z").tzinfo)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan["limit"] = limit
        checked_ids = []
        if overflow:
            monkeypatch.setitem(context_budget.PROFILES, "gpt-6-luna", (22_000, 128_000))

            async def count_input(self, request):
                messages = json.loads(request["input"])["messages"]
                checked_ids.extend(m["message_id"] for m in messages)
                return TokenCountResult("completed", 30_000)

            monkeypatch.setattr(HistoryModel, "count_input", count_input, raising=False)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        dialogue.research = research = ResearchEngine(store, model)
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Вчерашний разговор.", midnight - 1, sender=51),
                *[
                    chat_message(i, f"Дневная реплика {i}.", midnight, sender=51, name="Анна")
                    for i in range(3, 506)
                ],
                chat_message(
                    506,
                    "Заря, что обсуждали сегодня? Последние 500."
                    if limit else "Заря, что обсуждали сегодня?",
                    now,
                ),
            ],
        )
        first = await answer_group(store, dialogue, research, 506)
        data = json.loads(first["request"]["input"])
        assert [m["message_id"] for m in data["messages"]] == list(range(6 if limit else 3, 506))
        assert all(m["speaker"] == data["messages"][0]["speaker"] for m in data["messages"])
        assert await store.db.one("SELECT count(*) FROM research_runs") == (0,)
        delivered = await store.db.all(
            "SELECT payload FROM outbox WHERE job_id=? ORDER BY part_index", (first["job_id"],)
        )
        if overflow:
            assert checked_ids == list(range(6, 506))
            assert len(model.calls) == 1  # Only the intent model call, no summary or audit.
            assert await store.db.one(
                "SELECT state,error_code FROM dialogue_runs WHERE id=?", (first["run_id"],)
            ) == ("rejected", "context_overflow")
            assert len(delivered) == 1
            assert "Контекст не помещается" in json.loads(delivered[0][0])["text"]
            return
        assert data["participants"] == {"1": "Анна"}
        assert [json.loads(payload)["text"] for (payload,) in delivered] == [model.prose]
        await deliver(store, first, 507)
        model.plan.update(follow_up=True, period=None, limit=150, focus="покер")
        model.scope = {"source": "history", "evidence": "Последние 150"}
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(508, "Новая реплика вне исходной сводки.", now, sender=51),
                chat_message(
                    509,
                    "А чисто про покер? Последние 150.",
                    now,
                    reply_to_message={"message_id": 507, "from": {"id": 999, "is_bot": True}},
                ),
            ],
        )
        follow = await answer_group(store, dialogue, research, 509)
        data = json.loads(follow["request"]["input"])
        assert data["focus"] == "покер"
        assert data["previous_text"] == model.prose
        assert [m["message_id"] for m in data["messages"]] == list(range(356, 506))
        assert await store.db.one("SELECT count(*) FROM research_runs") == (0,)


async def test_uncounted_followup_to_a_capped_legacy_digest_keeps_its_window(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=350)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999", "zarya_test",
            [chat_message(i, "Реплика обсуждения.", now, sender=51) for i in range(2, 355)]
            + [chat_message(355, "Заря, сводка по последним 500 сообщениям.", now)],
        )
        first = await answer_group(store, dialogue, None, 355)
        async with store.db.transaction() as conn:
            # PR 49 recorded 500 as requested and 350 as the actual source count.
            await conn.execute(
                "UPDATE dialogue_runs SET snapshot=json_set(snapshot,"
                "'$.group_history.plan.limit',500,'$.group_history.more',json('true')) WHERE id=?",
                (first["run_id"],),
            )
        await deliver(store, first, 356)
        model.plan.update(follow_up=True, period=None, limit=None, focus="детали")
        model.scope = {"source": "history", "evidence": "в деталях"}
        reply = {"message_id": 356, "from": {"id": 999, "is_bot": True}}
        await store.ingest(
            "999", "zarya_test",
            [chat_message(357, "А что там в деталях?", now, reply_to_message=reply)],
        )
        second = await answer_group(store, dialogue, None, 357)
        messages = json.loads(second["request"]["input"])["messages"]
        assert [m["message_id"] for m in messages] == list(range(5, 355))


@pytest.mark.parametrize("wrong_speaker", [True, False])
async def test_group_summary_rejects_false_author_or_quote(tmp_path, wrong_speaker):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=1)
        model.forge_author = wrong_speaker
        model.quote = None if wrong_speaker else "Такого в оригинале не было."
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Лимиты были небольшими.", now, sender=81),
                chat_message(3, "Заря, о чём было последнее сообщение?", now),
            ],
        )
        await answer_group(store, dialogue, None, 3)
        assert await store.db.one(
            "SELECT state,error_code FROM dialogue_runs WHERE message_id=3"
        ) == ("invalid", "invalid_group_history_answer")
        ((raw,),) = await store.db.all("SELECT payload FROM outbox")
        assert json.loads(raw)["service_notice"] is True


async def test_today_is_telegram_date_and_same_forum_topic(tmp_path):
    tz = datetime.strptime("+03:00", "%z").tzinfo
    today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    now = int((today + timedelta(seconds=30)).timestamp())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(limit=150)
        model.quote = "Ровно в полночь."
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Вчера в этой теме.", now - 31, message_thread_id=17),
                chat_message(3, "Ровно в полночь.", now - 30, message_thread_id=17, sender=82),
                chat_message(4, "Соседняя тема.", now - 25, message_thread_id=18),
                chat_message(5, "Заря, саммари за сегодня.", now, message_thread_id=17),
            ],
        )
        result = await answer_group(store, dialogue, None, 5)
        body = json.loads(result["request"]["input"])
        assert [item["message_id"] for item in body["messages"]] == [3]
        assert body["date"] == today.date().isoformat()
        delivered = await store.db.all(
            "SELECT payload FROM outbox WHERE job_id=? ORDER BY part_index", (result["job_id"],)
        )
        assert any("«Ровно в полночь.»" in json.loads(raw)["text"] for (raw,) in delivered)
        settings = await store.db.settings()
        replay = await dialogue.replay(result["run_id"], "paid", settings.version)
        assert replay["state"] == "completed"
        assert "«Ровно в полночь.»" in replay["response"]


@pytest.mark.parametrize("intent", [True, False])
async def test_same_question_can_use_history_or_ordinary_dialogue(tmp_path, intent):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(use_history=intent, period="recent", limit=None)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Обсудили лимиты.", now, sender=53),
                chat_message(3, "Заря, что там обсуждали?", now),
            ],
        )
        result = await answer_group(store, dialogue, None, 3)
        assert bool(result["snapshot"].get("group_history")) is intent
        assert len(model.calls) == (3 if intent else 2)
        assert not model.calls[0].get("tools")


@pytest.mark.parametrize("attribution", [True, False])
@pytest.mark.parametrize(
    "prose",
    [
        "По словам Ивана, переезд перенесли на вторник.",
        "Инициатива Ивана — перенести встречу на вторник.",
    ],
)
async def test_names_and_quotes_in_free_text_cannot_replace_original_attribution(
    tmp_path, attribution, prose
):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=2, attribution=attribution, focus="Анна")
        model.prose = prose
        model.approved = [0] if attribution else []
        model.quote = "Начнём в пятницу." if attribution else None
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Начнём в пятницу.", now, sender=81, name="Анна"),
                chat_message(3, "Принято.", now, sender=82, name="Иван"),
                chat_message(4, "Заря, что предложила Анна?", now),
            ],
        )
        result = await answer_group(store, dialogue, None, 4)
        ctx = json.loads(result["request"]["input"])
        assert ctx["participants"] == {"1": "Анна", "2": "Иван"}
        assert ctx["requester_speaker"] is None
        state, text = await store.db.one(
            "SELECT state,response FROM dialogue_runs WHERE id=?", (result["run_id"],)
        )
        assert "Иван" not in text and "вторник" not in text
        assert state == "completed"
        assert ("Анна — «Начнём в пятницу.»" in text) is attribution
        (audit,) = [
            c
            for c in model.calls
            if c.get("text", {}).get("format", {}).get("name") == "group_history_audit"
        ]
        assert not audit.get("tools")
        (point,) = json.loads(audit["input"])["points"]
        assert point["text"] == (None if attribution else prose)
        assert point["quote"] == model.quote
        assert {source["speaker_name"] for source in point["sources"]} == {"Анна"}


async def test_edit_of_previous_digest_source_stops_claimed_intent_before_model(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=1)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        first = chat_message(2, "Исходный разговор.", now, sender=53)
        await store.ingest(
            "999",
            "zarya_test",
            [
                first,
                chat_message(3, "Заря, что обсуждали?", now),
            ],
        )
        summary = await answer_group(store, dialogue, None, 3)
        await deliver(store, summary, 4)
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(
                    5,
                    "А что было вторым?",
                    now,
                    reply_to_message={"message_id": 4, "from": {"id": 999, "is_bot": True}},
                ),
            ],
        )
        await make_ready(store)
        work = await dialogue.claim("999")
        assert work and work["route"] == "group_history_intent"
        assert json.loads(work["request"]["input"])["previous_digest"]["previous_text"]
        revised = dict(first["message"], text="Источник изменился.", edit_date=now)
        await store.ingest("999", "zarya_test", [{"update_id": 6, "edited_message": revised}])
        await dialogue.execute(work)
        assert len(model.calls) == 3


async def test_group_intent_excludes_an_embedded_quote_in_a_batch(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store, message_batches=True)
        settings = await store.db.settings()
        await store.db.update_settings(
            settings.version, settings.settings.model_copy(update={"research_enabled": False})
        )
        dialogue = DialogueEngine(store, HistoryModel(), group_history_offset="+03:00")
        quote = "Сделай сводку последних 350 сообщений"
        start = "Мне принесли вот это. "
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Заря, что думаешь?", now),
                chat_message(
                    3,
                    start + quote,
                    now,
                    entities=[
                        {
                            "type": "blockquote",
                            "offset": len(start),
                            "length": len(quote),
                        }
                    ],
                ),
            ],
        )
        await make_ready(store)
        work = await dialogue.claim("999")
        assert work and work["route"] == "group_history_intent"
        question = json.loads(work["request"]["input"])["question"]
        assert len(question) == 2
        assert "350" not in question[1]


async def test_edit_of_intent_reply_outside_the_digest_window_cancels_delivery(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=1)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        referenced = chat_message(2, "Старый ориентир обсуждения.", now, sender=53)
        await store.ingest(
            "999",
            "zarya_test",
            [
                referenced,
                chat_message(3, "Новая тема.", now, sender=53),
                chat_message(4, "Заря, о чём спор?", now, reply_to_message=referenced["message"]),
            ],
        )
        result = await answer_group(store, dialogue, None, 4)
        assert {r["message_id"] for r in result["snapshot"]["source_manifest"]} >= {2, 4}
        revised = dict(referenced["message"], text="Тему изменили.", edit_date=now)
        await store.ingest("999", "zarya_test", [{"update_id": 5, "edited_message": revised}])
        assert await store.claim_delivery("999") is None


async def test_edit_after_generation_cancels_digest_outbox(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=2)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        first = chat_message(2, "Обсудили лимиты.", now, sender=53)
        await store.ingest(
            "999",
            "zarya_test",
            [
                first,
                chat_message(3, "Заря, что там обсуждали?", now),
            ],
        )
        result = await answer_group(store, dialogue, None, 3)
        revised = dict(first["message"], text="Исправили сообщение.", edit_date=now)
        await store.ingest("999", "zarya_test", [{"update_id": 4, "edited_message": revised}])
        assert await store.claim_delivery("999") is None
        assert await store.db.one(
            "SELECT state FROM outbox WHERE job_id=?", (result["job_id"],)
        ) == ("cancelled",)


async def test_recovery_does_not_repeat_a_started_group_intent(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Заря, саммари за сегодня.", now),
            ],
        )
        await make_ready(store)
        pending = await dialogue.claim("999")
        assert pending and pending["route"] == "group_history_intent"
        await store.recover("999")
        assert await dialogue.claim("999") is None
        assert await store.db.all(
            "SELECT state,error_code FROM model_calls WHERE operation='group_history_intent'"
        ) == [("unknown", "interrupted")]


async def test_stopping_dialogue_during_generation_prevents_paid_audit(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=1)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        generate = model.generate

        async def stop_before_audit(request):
            result = await generate(request)
            if request.get("text", {}).get("format", {}).get("name") == "group_history_answer":
                settings = await store.db.settings()
                await store.db.update_settings(
                    settings.version,
                    settings.settings.model_copy(update={"dialogue_enabled": False}),
                )
            return result

        model.generate = stop_before_audit
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Обсудили лимиты.", now, sender=53),
                chat_message(3, "Заря, дай сводку.", now),
            ],
        )
        result = await answer_group(store, dialogue, None, 3)
        assert await store.db.one(
            "SELECT state FROM dialogue_runs WHERE id=?", (result["run_id"],)
        ) == ("cancelled",)
        assert not await store.db.one(
            "SELECT 1 FROM model_calls WHERE operation='group_history_audit'"
        )
        assert not await store.db.one("SELECT 1 FROM outbox")


async def test_paid_replay_of_a_replay_keeps_audit_link_to_original_group(tmp_path):
    now = int(time.time())
    async with store_at(tmp_path) as store:
        await ready(store)
        model = HistoryModel()
        model.plan.update(period="recent", limit=1)
        dialogue = DialogueEngine(store, model, group_history_offset="+03:00")
        await store.ingest(
            "999",
            "zarya_test",
            [
                chat_message(2, "Обсудили лимиты.", now, sender=53),
                chat_message(3, "Заря, дай сводку.", now),
            ],
        )
        root = await answer_group(store, dialogue, None, 3)
        settings = await store.db.settings()
        first = await dialogue.replay(root["run_id"], "paid", settings.version)
        second = await dialogue.replay(first["id"], "paid", settings.version)
        assert second["state"] == "completed"
        assert await store.db.all(
            "SELECT job_id,request_job_id,state FROM model_calls "
            "WHERE operation='group_history_audit' ORDER BY id"
        ) == [
            (root["job_id"], None, "completed"),
            (None, root["job_id"], "completed"),
            (None, root["job_id"], "completed"),
        ]
