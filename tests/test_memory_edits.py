"""Edits must not erase a causally earlier quote from a live conversation."""

import json

import pytest
from test_dialogue import FakeModel, drain
from test_memory import ready
from test_memory_context import finish_summary
from test_research import Fetch, ResearchModel
from test_source_material import answer, deliver
from test_telegram import event, store_at

from zarya.dialogue import DialogueEngine
from zarya.memory import MemoryEngine
from zarya.memory_logic import invalidate
from zarya.openai_adapter import ModelResult
from zarya.research import ResearchEngine

RATE = "Ранее было 91.20-92.30 рубля за USDT; свежий курс не подтверждён"


def edit(update, message, text):
    value = event(update, -100, text)
    value["edited_message"] = value.pop("message")
    value["edited_message"]["message_id"] = message
    return value


@pytest.mark.parametrize(
    ("claimed", "edit_target"),
    [(False, False), (False, True), (True, True)],
    ids=["unrelated-edit", "source-edit", "prepared-response"],
)
async def test_edit_by_another_group_member_preserves_unstarted_addressed_reply(
    tmp_path, claimed, edit_target
):
    old, new = "Устаревшая сумма 1000", "Исправленная сумма 2000"
    question = "Заря, объясни условия из этого сообщения."
    async with store_at(tmp_path) as s:
        await ready(s)
        model = FakeModel(ModelResult(text="Вот пояснение."))
        dialogue = DialogueEngine(s, model)
        dialogue.memory = MemoryEngine(s, model, tmp_path)
        other = {"id": 43, "first_name": "Другой участник", "is_bot": False}
        target = event(4, -100, old if edit_target else "Условия вынесены в примечание.")
        background = event(5, -100, "Фоновое сообщение." if edit_target else old)
        for update in (target, background):
            update["message"]["from"] = other
        await s.ingest("999", "zarya_test", [target, background])
        await drain(dialogue)
        request = event(6, -100, question, reply_to_message=target["message"])
        await s.ingest("999", "zarya_test", [request])
        (job_id,) = await s.db.one(
            "SELECT j.id FROM jobs j JOIN events e ON e.id=j.event_id WHERE e.update_id=6"
        )
        if claimed:
            work = await dialogue.claim("999")
            assert work and not work.get("skip") and work["job_id"] == job_id
            assert old in work["request"]["input"]
        revision = edit(7, 4 if edit_target else 5, new)
        revision["edited_message"]["from"] = other
        await s.ingest("999", "zarya_test", [revision])

        if claimed:
            assert await s.db.one("SELECT state FROM jobs WHERE id=?", (job_id,)) == ("cancelled",)
            await dialogue.execute(work)
            assert not model.calls
            assert not await s.db.one("SELECT 1 FROM outbox WHERE job_id=?", (job_id,))
            return

        assert await s.db.one("SELECT state,attempts FROM jobs WHERE id=?", (job_id,)) == (
            "pending",
            0,
        )
        reply = await answer(dialogue, None, 6)
        assert reply["job_id"] == job_id
        assert question in reply["request"]["input"]
        expected_source = new if edit_target else target["message"]["text"]
        assert expected_source in reply["request"]["input"]
        assert old not in reply["request"]["input"]
        assert len(model.calls) == 1
        assert await s.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE job_id=?", (job_id,)
        ) == [(6,)]


async def test_group_edit_does_not_preserve_a_retired_request_revision(tmp_path):
    async with store_at(tmp_path) as s:
        await ready(s)
        other = {"id": 43, "first_name": "Другой участник", "is_bot": False}
        background = event(4, -100, "Контекст группы.")
        background["message"]["from"] = other
        await s.ingest(
            "999", "zarya_test", [background, event(5, -100, "/план Заря, проверь 1000")]
        )
        await s.ingest("999", "zarya_test", [edit(6, 5, "/план Заря, проверь 2000")])
        job_id, state = await s.db.one(
            "SELECT j.id,j.state FROM jobs j JOIN events e ON e.id=j.event_id WHERE e.update_id=5"
        )
        assert state == "pending"
        revision = edit(7, 4, "Уточнённый контекст группы.")
        revision["edited_message"]["from"] = other
        await s.ingest("999", "zarya_test", [revision])
        assert await s.db.one("SELECT state FROM jobs WHERE id=?", (job_id,)) == ("cancelled",)
        await drain(DialogueEngine(s, FakeModel()))
        assert not await s.db.one("SELECT 1 FROM dialogue_runs WHERE job_id=?", (job_id,))


@pytest.mark.parametrize("edit_message", [6, 4, 5], ids=["background", "selected-post", "question"])
@pytest.mark.parametrize("claimed", [False, True], ids=["after-research", "during-preflight"])
async def test_edit_before_group_reply_generation_with_completed_research(
    tmp_path, edit_message, claimed
):
    async with store_at(tmp_path) as s:
        await ready(s)
        fetch, model = Fetch(), ResearchModel()
        model.intent = "read"
        research = ResearchEngine(s, model, fetch)
        dialogue = DialogueEngine(s, model)
        dialogue.memory = MemoryEngine(s, model, tmp_path)
        dialogue.research = research
        url = "https://github.com/example/synthetic-project"
        target = event(4, -100, f"Вот проект {url}", forward_origin={"type": "channel"})
        request = event(5, -100, "Заря, что делает эта штука?", reply_to_message=target["message"])
        background = event(6, -100, "Фоновая реплика до правки.")
        other = {"id": 43, "first_name": "Другой участник", "is_bot": False}
        background["message"]["from"] = other
        await s.ingest("999", "zarya_test", [target, request, background])

        stale_work = None
        for _ in range(12):
            work = await dialogue.claim("999")
            if work and not work.get("skip"):
                stale_work = work
                break
            pending = await research.claim("999")
            if pending and not pending.get("skip"):
                await research.execute(pending)
                if not claimed and await s.db.one(
                    "SELECT 1 FROM research_runs WHERE state='completed'"
                ):
                    break
        (job_id,) = await s.db.one("SELECT job_id FROM research_runs WHERE state='completed'")
        if claimed:
            assert stale_work and stale_work["reply_id"] == 5 and stale_work["job_id"] == job_id
        else:
            assert stale_work is None
        original = await s.db.one(
            "SELECT id,state,mode FROM research_runs WHERE job_id=?", (job_id,)
        )
        assert original and original[1:] == ("completed", "read")

        revision = edit(7, edit_message, "Текст после правки.")
        if edit_message == 6:
            revision["edited_message"]["from"] = other
        await s.ingest("999", "zarya_test", [revision])
        if edit_message != 6:
            if stale_work:
                await dialogue.execute(stale_work)
            assert not model.calls
            assert await s.db.one("SELECT state FROM jobs WHERE id=?", (job_id,)) == ("cancelled",)
            assert await s.db.one(
                "SELECT state,manifest FROM research_runs WHERE id=?", (original[0],)
            ) == ("cancelled", "[]")
            assert not await s.db.one("SELECT 1 FROM outbox WHERE job_id=?", (job_id,))
            return

        # Restart recovery must keep the durable retry. This test also lets the old
        # worker finish after the replacement claimed the same job.
        revision = edit(8, 6, "Ещё одна фоновая правка.")
        revision["edited_message"]["from"] = other
        await s.ingest("999", "zarya_test", [revision])
        await s.recover("999")
        retry = await dialogue.claim("999")
        assert retry and not retry.get("skip") and retry["job_id"] == job_id
        if stale_work:
            assert retry["run_id"] != stale_work["run_id"]
            await dialogue.execute(stale_work)
            assert not model.calls
        await dialogue.execute(retry)

        assert len(model.intent_calls) == len(model.calls) == 1
        assert fetch.calls == [url]
        assert await s.db.one(
            "SELECT id,state,mode FROM research_runs WHERE job_id=?", (job_id,)
        ) == original
        if stale_work:
            assert await s.db.all(
                "SELECT operation,state,request_json IS NULL,cost_usd FROM model_calls "
                "WHERE run_id=?", (stale_work["run_id"],)
            ) == [("preflight", "cancelled", 1, 0)]
        assert await s.db.all(
            "SELECT json_extract(payload,'$.reply_id') FROM outbox WHERE job_id=?", (job_id,)
        ) == [(5,)]


@pytest.mark.parametrize("retained", [True, False], ids=["edited-source", "unavailable-source"])
async def test_reply_retrieval_uses_only_the_current_source(tmp_path, retained):
    old, new = "Подробности про ипотеку", "Подробности про страховку"
    old_summary, new_summary = "Обсуждали ипотеку", "Обсуждали страховку"
    async with store_at(tmp_path) as s:
        await ready(s)
        model = FakeModel(ModelResult(text="Вот пояснение."))
        memory = MemoryEngine(s, model, tmp_path)
        dialogue = DialogueEngine(s, model)
        dialogue.memory = memory
        for number, summary in enumerate(
            (old_summary, new_summary, "Купили чай", "Встреча завтра"), 4
        ):
            await s.ingest("999", "zarya_test", [event(number, -100, summary)])
            work = await memory.claim("999", force=True)
            await finish_summary(memory, work, summary)

        target = event(8, -100, old)
        if retained:
            await s.ingest("999", "zarya_test", [target])
        await s.ingest(
            "999",
            "zarya_test",
            [event(9, -100, "Заря, поясни, пожалуйста", reply_to_message=target["message"])],
        )
        if retained:
            await s.ingest("999", "zarya_test", [edit(10, 8, new)])
        reply = await answer(dialogue, None, 9)
        summaries = json.loads(reply["request"]["input"])["memory"]["summaries"]
        texts = {summary["text"] for summary in summaries}
        assert old_summary not in texts
        assert (new_summary in texts) is retained


async def quote(s, tmp_path):
    await ready(s)
    model = FakeModel(ModelResult(text=RATE))
    dialogue = DialogueEngine(s, model)
    dialogue.memory = MemoryEngine(s, model, tmp_path)
    await s.ingest("999", "zarya_test", [event(4, -100, "Заря, какой курс?")])
    run = await answer(dialogue, None, 4)
    await deliver(s, run, 1000)
    return dialogue, run


async def test_edit_amount_keeps_prior_rate_but_scrubs_old_amount_response(tmp_path):
    async with store_at(tmp_path) as s:
        dialogue, first = await quote(s, tmp_path)
        await s.ingest(
            "999",
            "zarya_test",
            [
                event(
                    5,
                    -100,
                    "Посчитай 120",
                    reply_to_message={"message_id": 1000, "from": {"id": 999, "is_bot": True}},
                )
            ],
        )
        dialogue.adapter.result = ModelResult(text="Сколько чего?")
        second = await answer(dialogue, None, 5)
        await deliver(s, second, 1001)
        await s.ingest("999", "zarya_test", [edit(6, 5, "Посчитай 120 USDT в рублях")])
        kept = await dialogue.details(first["run_id"])
        assert kept["response"] == RATE
        assert kept["snapshot"]["context_event_watermark"]
        erased = await dialogue.details(second["run_id"])
        assert erased["snapshot"]["invalidated"] and erased["response"] is None
        assert (await s.db.one("SELECT text FROM recent_messages WHERE message_id=1000"))[0] == RATE
        assert not await s.db.one("SELECT text FROM recent_messages WHERE message_id=1001")
        await s.ingest(
            "999",
            "zarya_test",
            [
                event(
                    7,
                    -100,
                    "Заря, умножь на курс выше",
                    reply_to_message={
                        "message_id": 1001,
                        "from": {"id": 999, "is_bot": True},
                        "text": "НЕ ВОССТАНАВЛИВАТЬ УДАЛЁННЫЙ ОТВЕТ",
                    },
                )
            ],
        )
        followup = await answer(dialogue, None, 7)
        request = followup["request"]["input"]
        assert RATE in request and "120 USDT" in request
        assert "НЕ ВОССТАНАВЛИВАТЬ" not in request
        # A later edit to the quote's own source must erase the quote too.
        await s.ingest("999", "zarya_test", [edit(8, 4, "Другой вопрос")])
        assert not await s.db.one("SELECT 1 FROM recent_messages WHERE message_id=1000")


@pytest.mark.parametrize("kind", ["legacy", "shared", "delete", "late_snapshot", "undelivered"])
async def test_no_preservation_without_causal_and_delivery_proof(tmp_path, kind):
    async with store_at(tmp_path) as s:
        dialogue, first = await quote(s, tmp_path)
        await s.ingest("999", "zarya_test", [event(5, -100, "Заря, сумма 120")])
        source = await s.db.one("SELECT event_id FROM memory_sources WHERE message_id=5")
        async with s.db.transaction() as conn:
            if kind == "legacy":
                await conn.execute(
                    "UPDATE dialogue_runs SET snapshot="
                    "json_remove(snapshot,'$.context_event_watermark') "
                    "WHERE id=?",
                    (first["run_id"],),
                )
            if kind == "late_snapshot":
                await conn.execute(
                    "UPDATE dialogue_runs SET snapshot="
                    "json_set(snapshot,'$.context_event_watermark',?) "
                    "WHERE id=?",
                    (source[0], first["run_id"]),
                )
            if kind == "undelivered":
                await conn.execute(
                    "UPDATE outbox SET state='pending' WHERE job_id=?", (first["job_id"],)
                )
            if kind in {"shared", "delete"}:
                await invalidate(
                    conn,
                    "999",
                    "-100",
                    kind == "shared",
                    before_event=source[0] if kind == "shared" else None,
                )
        if kind not in {"shared", "delete"}:
            await s.ingest("999", "zarya_test", [edit(6, 5, "Сумма 120 USDT")])
        assert not await s.db.one("SELECT 1 FROM recent_messages WHERE message_id=1000")
        detail = await dialogue.details(first["run_id"])
        assert detail["snapshot"]["invalidated"] and detail["response"] is None


async def test_kept_quote_keeps_its_research_and_is_purged_on_later_forget(tmp_path):
    async with store_at(tmp_path) as s:
        dialogue, first = await quote(s, tmp_path)
        # Minimal retained research record attached to the already sent answer.
        async with s.db.transaction() as conn:
            await conn.execute(
                "INSERT INTO research_runs(bot_id,chat_id,scope,access_version,job_id,state,"
                "mode,question,material,manifest,sources,result,actions,model,reasoning,"
                "settings_version,created_at) VALUES "
                "('999','-100','group',2,?,'completed','live','rate','{}','[]','[]','{}','[]',"
                "'test','low',1,datetime('now'))",
                (first["job_id"],),
            )
            research = (await (await conn.execute("SELECT MAX(id) FROM research_runs")).fetchone())[
                0
            ]
            await conn.execute(
                "UPDATE dialogue_runs SET snapshot=json_set(snapshot,'$.research_id',?) WHERE id=?",
                (research, first["run_id"]),
            )
        await s.ingest("999", "zarya_test", [event(5, -100, "Заря, сумма 120")])
        await s.ingest("999", "zarya_test", [edit(6, 5, "Сумма 120 USDT")])
        assert (await s.db.one("SELECT state FROM research_runs WHERE id=?", (research,)))[
            0
        ] == "completed"
        assert not (await dialogue.details(first["run_id"]))["snapshot"].get("invalidated")
        async with s.db.transaction() as conn:
            await invalidate(conn, "999", "-100")
        assert (await s.db.one("SELECT state FROM research_runs WHERE id=?", (research,)))[
            0
        ] == "cancelled"
        assert json.loads(
            (await s.db.one("SELECT snapshot FROM dialogue_runs WHERE id=?", (first["run_id"],)))[0]
        )["invalidated"]
