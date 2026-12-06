import json
import time

import httpx
import pytest
from openai import APIStatusError
from test_dialogue import FakeModel, drain, private_ready
from test_photos import photo
from test_research import Fetch, ResearchModel
from test_rich_forwards import ForwardRelationModel, choose_forward_relation
from test_source_material import answer, deliver
from test_telegram import event, store_at

from zarya.dialogue import DialogueEngine
from zarya.openai_adapter import ModelResult, OpenAIAdapter
from zarya.research import ResearchEngine

PAGE = "https://example.org/evals/benchmark"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("insufficient_quota", "insufficient_quota"),
        ("rate_limit_exceeded", "rate_limit_exceeded"),
        ("unknown_provider_code", "http_429"),
    ],
)
async def test_responses_preserves_only_safe_429_diagnostics(code, expected):
    adapter = OpenAIAdapter("test")
    attempts = 0

    async def reject(**kwargs):
        nonlocal attempts
        attempts += 1
        raise APIStatusError(
            "PRIVATE_ERROR",
            response=httpx.Response(429, request=httpx.Request("POST", "https://api.openai.com")),
            body={"error": {"type": code, "message": "PRIVATE_ERROR"}},
        )

    adapter.client.responses.create = reject
    try:
        result = await adapter.generate({})
        assert (result.state, result.error, attempts) == ("rejected", expected, 1)
        assert "PRIVATE_ERROR" not in repr(result)
    finally:
        await adapter.close()


@pytest.mark.parametrize("reject_on", ["relation", "answer"])
async def test_forward_quota_failure_enqueues_one_notice_on_the_comment(tmp_path, reject_on):
    async with store_at(tmp_path) as s:
        await private_ready(s)
        rejected = FakeModel(ModelResult(state="rejected", error="insufficient_quota"))
        model = (
            rejected
            if reject_on == "relation"
            else ForwardRelationModel("together", adapter=rejected)
        )
        dialogue = DialogueEngine(s, model)
        now = int(time.time())
        await s.ingest("999", "zarya_test", [event(2, text="Это рабочая схема?", date=now)])
        await s.ingest(
            "999",
            "zarya_test",
            [
                event(
                    3, text="Пересланная инструкция.", date=now, forward_origin={"type": "channel"}
                )
            ],
        )
        await drain(dialogue)
        ((raw,),) = await s.db.all("SELECT payload FROM outbox")
        reply = json.loads(raw)
        assert reply["reply_id"] == 2 and "квот" in reply["text"].lower()
        assert len(rejected.calls) == 1
        assert not await s.db.one("SELECT 1 FROM jobs WHERE state='pending'")
        sent = await s.claim_delivery("999")
        assert sent and sent["reply_id"] == 2
        await s.delivery_result(sent["id"], "sent", message_id=4)
        assert not await s.db.one("SELECT 1 FROM recent_messages WHERE message_id=4")


@pytest.mark.parametrize("edited_id", [2, 3, 4])
async def test_forward_quota_notice_is_cancelled_by_source_edit(tmp_path, edited_id):
    async with store_at(tmp_path) as s:
        await private_ready(s)
        dialogue = DialogueEngine(
            s, FakeModel(ModelResult(state="rejected", error="insufficient_quota"))
        )
        now = int(time.time())
        comment = event(2, text="Что написано на фото?", date=now)
        first = photo(3, album="quota-album")
        second = photo(4, album="quota-album", caption="Описание схемы.", file="second")
        for post in (first, second):
            post["message"].update(date=now, forward_origin={"type": "channel"})
        incoming = [comment, first, second]
        await s.ingest("999", "zarya_test", incoming)
        await choose_forward_relation(dialogue)
        ((raw,),) = await s.db.all("SELECT payload FROM outbox WHERE state='pending'")
        assert [ref["message_id"] for ref in json.loads(raw)["source_manifest"]] == [2, 3, 4]
        edited = dict(incoming[edited_id - 2]["message"], edit_date=now)
        edited["text" if edited_id == 2 else "caption"] = "Исправлено."
        await s.ingest("999", "zarya_test", [{"update_id": 5, "edited_message": edited}])
        assert await s.claim_delivery("999") is None
        assert await s.db.one("SELECT state FROM outbox") == ("cancelled",)


@pytest.mark.parametrize("decision", ["read", "search"])
@pytest.mark.parametrize(
    "request_text",
    [
        "А че это за сайт {url}? Что на нем происходит?",
        "Открой {url} и объясни, что на ней показано",
        "Что проверяли в эксперименте на этой странице {url}?",
        "Проверь, какие метрики приведены на странице {url}",
    ],
)
async def test_public_page_explanation_considers_extracted_text_before_search(
    tmp_path, decision, request_text
):
    async with store_at(tmp_path) as s:
        await private_ready(s)
        model = ResearchModel()
        model.intent = decision
        dialogue = DialogueEngine(s, FakeModel(ModelResult(text="Описание эксперимента.")))
        fetch = Fetch()
        dialogue.research = research = ResearchEngine(s, model, fetch)
        question = request_text.format(url=PAGE)
        await s.ingest("999", "zarya_test", [event(2, text=question)])
        reply = await answer(dialogue, research, 2)
        assert fetch.calls == [PAGE]
        (intent,) = model.intent_calls
        assert not intent.get("tools")
        assert json.loads(intent["input"])["sources"][0]["text"]
        assert reply["snapshot"]["research"]["mode"] == decision
        assert reply["snapshot"]["research"]["state"] == "completed"
        assert [bool(call.get("tools")) for call in model.calls] == (
            [] if decision == "read" else [True]
        )


async def test_opening_the_given_page_does_not_complete_an_explicit_factcheck(tmp_path):
    async with store_at(tmp_path) as s:
        await private_ready(s)

        class OpenOnlyModel(ResearchModel):
            intent = "search"

            async def generate(self, request):
                if not request.get("tools"):
                    return await super().generate(request)
                self.calls.append(request)
                return ModelResult(
                    text='{"summary":"Сайт открыт","claims":[]}',
                    search_actions=[{"status": "completed", "type": "open_page", "url": PAGE}],
                )

        search_model = OpenOnlyModel()
        dialogue = DialogueEngine(s, FakeModel(ModelResult(text="Это данные самой страницы.")))
        dialogue.research = research = ResearchEngine(s, search_model, Fetch())
        question = f"Проверь результат эксперимента по независимым источникам. Вот страница {PAGE}"
        await s.ingest("999", "zarya_test", [event(2, text=question)])
        reply = await answer(dialogue, research, 2)
        (intent,) = search_model.intent_calls
        assert json.loads(intent["input"])["question"] == question
        (search,) = search_model.calls
        assert search["tools"] and search["tool_choice"] == "required"
        assert reply["snapshot"]["research"]["error"] == "invalid_evidence_no_completed_search"


async def test_malformed_page_url_does_not_stop_later_dialogue(tmp_path):
    async with store_at(tmp_path) as s:
        await private_ready(s)
        dialogue = DialogueEngine(s, FakeModel(ModelResult(text="На месте.")))
        dialogue.research = research = ResearchEngine(s, ResearchModel(), Fetch())
        await s.ingest(
            "999", "zarya_test", [event(2, text="Что на странице https://[broken.example/page?")]
        )
        assert await answer(dialogue, research, 2)
        await s.ingest("999", "zarya_test", [event(3, text="Заря, ты тут?")])
        assert await answer(dialogue, research, 3)


async def test_second_forward_is_the_first_material_in_the_prompt(tmp_path):
    async with store_at(tmp_path) as s:
        await private_ready(s)
        model = ForwardRelationModel("together", ModelResult(text="Объяснение."))
        dialogue = DialogueEngine(s, model)
        research_model = ResearchModel()
        research_model.intent = "read"
        dialogue.research = research = ResearchEngine(s, research_model, Fetch())
        now = int(time.time())
        await s.ingest(
            "999",
            "zarya_test",
            [
                event(2, text="О чём пост?", date=now),
                event(
                    3, text="Старый слух про P=BQP.", date=now, forward_origin={"type": "channel"}
                ),
            ],
        )
        first = await answer(dialogue, research, 2)
        await deliver(s, first, 4)
        await s.ingest(
            "999",
            "zarya_test",
            [
                event(5, text="Это что значит?", date=now),
                event(
                    6,
                    text="Автор прямо опроверг слух.",
                    date=now,
                    forward_origin={"type": "channel"},
                ),
            ],
        )
        reply = await answer(dialogue, research, 5)
        body = json.loads(reply["request"]["input"])
        assert body["selected_material"]["messages"][0]["message_id"] == 6
        assert list(body)[:2] == ["current_message", "selected_material"]
        assert "Начни с главного сообщения выбранного поста" in reply["request"]["instructions"]
        assert "P=BQP" in json.dumps(body["recent_chat"], ensure_ascii=False)
        assert "Автор прямо опроверг слух." in body["research"]["provided_post"]
        assert "Старый слух" not in body["research"]["provided_post"]
